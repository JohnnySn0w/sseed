#!/usr/bin/env python3
"""Stage the inert, key-holding DeepSeek egress boundary transactionally.

The tool renders files only.  It never reloads a firewall or starts a service.
The separate T-6193 live gate owns those privileged actions.

Runtime prerequisite: the deployed Linux host must provide /usr/bin/openssl.
Certificate preflight refuses with a typed operator error when it is absent.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping

from tools.deepseek_egress_firewall import BEGIN, END, render_firewall
from tools.deepseek_egress_proxy import ProxyPolicy, load_policy
from tools.deepseek_runtime_contract import PYTHON_RUNTIME
RECEIPT_SCHEMA = "pantheon-deepseek-egress-install/v2"
RUNTIME_RECEIPT_SCHEMA = "pantheon-deepseek-runtime-install/v2"
_CAP = 8 * 1024 * 1024
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_SOURCE_UNIT_FILES = (
    "tools/deepseek_egress_proxy.py",
    "tools/deepseek_egress_firewall_verify.py",
    "tools/deepseek_seat_watcher.py",
    "instance.yaml",
    "harness/hermes/config.defaults.yaml",
)


class InstallError(RuntimeError):
    """The artifact transaction is unsafe or incomplete."""


@dataclasses.dataclass(frozen=True)
class InstallReceipt:
    policy_digest: str
    files: Mapping[str, Mapping[str, object]]


@dataclasses.dataclass(frozen=True)
class _Snapshot:
    kind: str
    mode: int
    uid: int
    gid: int
    data: bytes = b""
    target: str = ""


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"


_OPENSSL = "/usr/bin/openssl"


def _certificate_memfd(label: str, raw: bytes) -> int:
    try:
        fd = os.memfd_create(label, getattr(os, "MFD_CLOEXEC", 0))
    except (AttributeError, OSError):
        raise InstallError("certificate validator unavailable") from None
    try:
        offset = 0
        while offset < len(raw):
            try:
                written = os.write(fd, raw[offset:])
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError("short certificate write")
            offset += written
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except OSError:
        os.close(fd)
        raise InstallError("certificate validator unavailable") from None


def _openssl(args: list[str], pass_fds: tuple[int, ...]) -> bytes:
    try:
        result = subprocess.run(
            [_OPENSSL, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
            pass_fds=pass_fds,
        )
    except (OSError, subprocess.SubprocessError):
        raise InstallError("certificate validator unavailable") from None
    if result.returncode != 0 or len(result.stdout) > _CAP:
        raise InstallError("certificate bundle invalid") from None
    return result.stdout


def _validate_certificate_bundle(certs: Mapping[str, bytes], hostname: str) -> None:
    try:
        ca_raw = certs["ca.pem"]
        leaf_raw = certs["proxy-cert.pem"]
        key_raw = certs["proxy-key.pem"]
    except (KeyError, TypeError):
        raise InstallError("certificate bundle invalid") from None
    fds: list[int] = []
    try:
        fds.append(_certificate_memfd("deepseek-ca", ca_raw))
        fds.append(_certificate_memfd("deepseek-leaf", leaf_raw))
        fds.append(_certificate_memfd("deepseek-key", key_raw))
        inherited = tuple(fds)
        ca_path, leaf_path, key_path = (f"/proc/self/fd/{fd}" for fd in fds)
        constraints = _openssl(["x509", "-in", ca_path, "-noout", "-ext", "basicConstraints"], inherited)
        if b"CA:TRUE" not in constraints.replace(b" ", b""):
            raise InstallError("certificate bundle invalid")
        sans = _openssl(["x509", "-in", leaf_path, "-noout", "-ext", "subjectAltName"], inherited)
        if re.findall(rb"DNS:([^,\s]+)", sans) != [hostname.encode("ascii")]:
            raise InstallError("certificate bundle invalid")
        leaf_public = _openssl(["x509", "-in", leaf_path, "-pubkey", "-noout"], inherited)
        key_public = _openssl(["pkey", "-in", key_path, "-pubout"], inherited)
        if leaf_public != key_public:
            raise InstallError("certificate bundle invalid")
        _openssl(
            [
                "verify",
                "-x509_strict",
                "-purpose",
                "sslserver",
                "-verify_hostname",
                hostname,
                "-CAfile",
                ca_path,
                leaf_path,
            ],
            inherited,
        )
    except (UnicodeEncodeError, TypeError):
        raise InstallError("certificate bundle invalid") from None
    finally:
        for fd in fds:
            os.close(fd)


def _service_unit() -> bytes:
    return (
        "[Unit]\nDescription=Pantheon DeepSeek key-holding egress proxy\nAfter=network-online.target pantheon-deepseek-egress-firewall-verify.service\n"
        "Requires=pantheon-deepseek-egress-firewall-verify.service\n"
        "StartLimitIntervalSec=3600\nStartLimitBurst=30\n"  # T-6352 bound
        "[Service]\nType=simple\nUser=pantheon-deepseek-proxy\nGroup=pantheon-deepseek-proxy\n"
        "LoadCredential=provider-key:/etc/pantheon/deepseek-egress/provider-key\n"
        "LoadCredential=proxy-cert:/etc/pantheon/deepseek-egress/proxy-cert.pem\n"
        "LoadCredential=proxy-key:/etc/pantheon/deepseek-egress/proxy-key.pem\n"
        "ExecStart=/usr/bin/python3 /opt/pantheon/deepseek-seat/source/current/tools/deepseek_egress_proxy.py serve "
        "--policy /etc/pantheon/deepseek-egress/policy.json "
        "--credential ${CREDENTIALS_DIRECTORY}/provider-key "
        "--cert ${CREDENTIALS_DIRECTORY}/proxy-cert "
        "--cert-key ${CREDENTIALS_DIRECTORY}/proxy-key\n"
        "Restart=on-failure\nRestartSec=5s\nRestartSteps=5\nRestartMaxDelaySec=120\nUMask=0077\n"  # T-6352 backoff
        "NoNewPrivileges=yes\nPrivateTmp=yes\nPrivateDevices=yes\nProtectSystem=strict\nProtectHome=yes\n"
        "ProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectControlGroups=yes\n"
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\nLockPersonality=yes\nMemoryDenyWriteExecute=yes\n"
        "[Install]\nWantedBy=multi-user.target\n"
    ).encode()


def _runtime_dropin(policy: ProxyPolicy) -> bytes:
    return (
        "[Service]\n"
        "ExecStartPre=/usr/bin/python3 /opt/pantheon/deepseek-seat/source/current/tools/deepseek_egress_proxy.py gate "
        "--policy /etc/pantheon/deepseek-egress/policy.json "
        "--ca /etc/pantheon/deepseek-egress/ca.pem "
        "--manifest /etc/pantheon/deepseek-egress/launch-gate.json\n"
        f"Environment=DEEPSEEK_BASE_URL=https://{policy.local_authority}/v1\n"
        "Environment=DEEPSEEK_API_KEY=proxy-held-dummy\n"
        "Environment=SSL_CERT_FILE=/etc/pantheon/deepseek-egress/ca.pem\n"
        "Environment=DEEPSEEK_EGRESS_POLICY=/etc/pantheon/deepseek-egress/policy.json\n"
    ).encode()


def _verify_unit() -> bytes:
    return (
        "[Unit]\nDescription=Verify active DeepSeek egress firewall boundary\nAfter=ufw.service\n"
        "[Service]\nType=oneshot\nUser=root\nGroup=root\nUMask=0027\n"
        "ExecStart=/usr/bin/python3 /opt/pantheon/deepseek-seat/source/current/tools/deepseek_egress_firewall_verify.py --verify "
        "--manifest /etc/pantheon/deepseek-egress/launch-gate.json "
        "--source-v4 /etc/ufw/before.rules --source-v6 /etc/ufw/before6.rules "
        "--output /run/pantheon-deepseek-egress/firewall.json\n"
        "RuntimeDirectory=pantheon-deepseek-egress\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\n"
        "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\nProtectHome=yes\n"
    ).encode()


def _verify_timer() -> bytes:
    return (
        "[Unit]\nDescription=Refresh DeepSeek egress firewall health\n"
        "[Timer]\nOnBootSec=15s\nOnUnitActiveSec=5s\nAccuracySec=1s\nUnit=pantheon-deepseek-egress-firewall-verify.service\n"
        "[Install]\nWantedBy=timers.target\n"
    ).encode()


def _watcher_service_unit() -> bytes:
    return (
        "[Unit]\nDescription=Pantheon DeepSeek seat watcher for account %i\n"
        "After=network-online.target pantheon-deepseek-egress-proxy.service pantheon-deepseek-egress-firewall-verify.service\n"
        "Requires=pantheon-deepseek-egress-proxy.service pantheon-deepseek-egress-firewall-verify.service\n\n"
        "[Service]\nType=oneshot\nUser=%i\nGroup=%i\nUMask=0027\n"
        "ExecStart=/usr/bin/python3 /opt/pantheon/deepseek-seat/source/current/tools/deepseek_seat_watcher.py "
        "--dry-run --account %i --manifest /opt/pantheon/deepseek-seat/source/current/instance.yaml "
        "--repo-root /opt/pantheon/deepseek-seat/source/current "
        "--defaults /opt/pantheon/deepseek-seat/source/current/harness/hermes/config.defaults.yaml "
        "--seat-home /home/%i --out-dir /run/deepseek-fallback-health "
        "--state-file /home/%i/.local/state/pantheon/deepseek_seat_watcher.json "
        "--egress-policy /etc/pantheon/deepseek-egress/policy.json "
        "--egress-ca /etc/pantheon/deepseek-egress/ca.pem "
        "--egress-manifest /etc/pantheon/deepseek-egress/watcher-gate.json\n"
        "NoNewPrivileges=yes\nPrivateTmp=yes\nPrivateDevices=yes\nProtectSystem=strict\n"
        "ProtectHome=read-only\nReadWritePaths=/run/deepseek-fallback-health /home/%i/.local/state/pantheon\n"
        "ProtectKernelTunables=yes\nProtectKernelModules=yes\nProtectControlGroups=yes\n"
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\nLockPersonality=yes\nMemoryDenyWriteExecute=yes\n"
    ).encode()


def _watcher_timer_unit() -> bytes:
    return (
        "[Unit]\nDescription=Run the Pantheon DeepSeek seat watcher for account %i\n\n"
        "[Timer]\nOnBootSec=2min\nOnUnitInactiveSec=5min\nRandomizedDelaySec=30s\n"
        "AccuracySec=30s\nPersistent=true\nUnit=pantheon-deepseek-seat-watcher@%i.service\n\n"
        "[Install]\nWantedBy=timers.target\n"
    ).encode()


_TMPFILES = b"d /run/deepseek-fallback-health 2750 deepseek-fallback pantheon-health -\n"


def _strip_owned_block(raw: bytes, label: str) -> bytes:
    begin = (BEGIN + "\n").encode()
    end = (END + "\n").encode()
    if begin not in raw and end not in raw:
        return raw
    if raw.count(begin) != 1 or raw.count(end) != 1:
        raise InstallError(f"foreign {label} marker")
    start = raw.index(begin)
    finish = raw.index(end, start) + len(end)
    return raw[:start] + raw[finish:]


def _owned_block(raw: bytes, label: str) -> bytes:
    begin = (BEGIN + "\n").encode()
    end = (END + "\n").encode()
    if raw.count(begin) != 1 or raw.count(end) != 1:
        raise InstallError(f"{label} marker mismatch")
    start = raw.index(begin)
    finish = raw.index(end, start) + len(end)
    return raw[start:finish]


def _insert_ufw(raw: bytes, fragment: bytes, *, family: str, receipted: bool) -> bytes:
    if BEGIN.encode() in raw or END.encode() in raw:
        if not receipted:
            raise InstallError(f"foreign {family} firewall marker")
        raw = _strip_owned_block(raw, f"{family} firewall")
    prefix = b"-A ufw-before-output" if family == "v4" else b"-A ufw6-before-output"
    loopback = prefix + b" -o lo -j ACCEPT\n"
    established_prefix = prefix + b" -m conntrack --ctstate RELATED,ESTABLISHED"
    if raw.count(loopback) != 1 or raw.count(established_prefix) != 1:
        raise InstallError(f"{family} firewall insertion anchors mismatch")
    first_rule = raw.find(prefix + b" ")
    if first_rule < 0:
        raise InstallError(f"{family} firewall output chain missing")
    insertion = first_rule
    return raw[:insertion] + fragment + raw[insertion:]


class Installer:
    _RECEIPT = "var/lib/pantheon-deepseek-egress/install-receipt.json"
    _RUNTIME_RECEIPT = "var/lib/pantheon-deepseek-runtime/install-receipt.json"
    _CURRENT = "opt/pantheon/deepseek-seat/source/current"
    _BLOCK_TARGETS = {"etc/hosts", "etc/ufw/before.rules", "etc/ufw/before6.rules"}
    _MODES = {
        "etc/pantheon/deepseek-egress/policy.json": 0o444,
        "etc/pantheon/deepseek-egress/ca.pem": 0o444,
        "etc/pantheon/deepseek-egress/proxy-cert.pem": 0o400,
        "etc/pantheon/deepseek-egress/proxy-key.pem": 0o400,
        "etc/systemd/system/pantheon-deepseek-egress-proxy.service": 0o444,
        "etc/systemd/system/pantheon-deepseek-egress-firewall-verify.service": 0o444,
        "etc/systemd/system/pantheon-deepseek-egress-firewall-verify.timer": 0o444,
        "etc/systemd/system/pantheon-deepseek-seat-watcher@.service": 0o444,
        "etc/systemd/system/pantheon-deepseek-seat-watcher@.timer": 0o444,
        "etc/tmpfiles.d/pantheon-deepseek-seat.conf": 0o444,
        "home/deepseek-fallback/.config/systemd/user/pantheon-runtime-controller@.service.d/egress.conf": 0o444,
        "etc/pantheon/deepseek-egress/launch-gate.json": 0o444,
        "etc/pantheon/deepseek-egress/watcher-gate.json": 0o444,
        "etc/hosts": 0o644,
        "etc/ufw/before.rules": 0o640,
        "etc/ufw/before6.rules": 0o640,
        _RECEIPT: 0o400,
    }

    def __init__(
        self,
        root: Path,
        policy: ProxyPolicy,
        *,
        source_commit: str,
        uid_lookup: Callable[[str], int],
        certificate_factory: Callable[[], Mapping[str, bytes]],
        allow_live_root: bool = False,
    ):
        self.root = Path(root)
        if self.root == Path("/") and not allow_live_root:
            raise InstallError("live root requires the separate explicit flag")
        if self.root == Path("/") and allow_live_root and os.geteuid() != 0:
            raise InstallError("live root mode requires euid 0")
        if not isinstance(source_commit, str) or not _HEX40.fullmatch(source_commit):
            raise InstallError("source commit must be exact lowercase 40-hex")
        self.source_commit = source_commit
        self.policy = policy
        self.uid_lookup = uid_lookup
        self.certificate_factory = certificate_factory
        self.owner_uid = os.geteuid()
        self.owner_gid = os.getegid()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        try:
            self._root_fd = os.open(self.root, flags)
        except OSError as exc:
            raise InstallError(f"target root unavailable:{type(exc).__name__}") from None

    def close(self) -> None:
        if self._root_fd >= 0:
            os.close(self._root_fd)
            self._root_fd = -1

    def __del__(self):
        fd = getattr(self, "_root_fd", -1)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
            self._root_fd = -1

    def __enter__(self) -> "Installer":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    @staticmethod
    def _parts(relative: str) -> tuple[str, ...]:
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise InstallError("managed path invalid")
        return path.parts

    def _parent_fd(self, relative: str, *, create: bool, created: list[str] | None = None) -> tuple[int, str]:
        parts = self._parts(relative)
        current = os.dup(self._root_fd)
        walked: list[str] = []
        try:
            for part in parts[:-1]:
                walked.append(part)
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o755, dir_fd=current)
                    if created is not None:
                        created.append("/".join(walked))
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=current)
                except OSError as exc:
                    raise InstallError(f"unsafe managed parent: /{'/'.join(walked)}:{type(exc).__name__}") from None
                st = os.fstat(child)
                if not stat.S_ISDIR(st.st_mode) or not self._parent_owner_allowed("/".join(walked), st.st_uid):
                    os.close(child)
                    raise InstallError(f"managed parent owner/type mismatch: /{'/'.join(walked)}")
                os.close(current)
                current = child
            return current, parts[-1]
        except Exception:
            os.close(current)
            raise

    def _seat_uid(self) -> int:
        try:
            value = self.uid_lookup(self.policy.seat_account)
        except Exception:
            raise InstallError("seat uid unavailable") from None
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    def _parent_owner_allowed(self, relative: str, uid: int) -> bool:
        if uid == self.owner_uid:
            return True
        return uid == self._seat_uid() and (
            relative == "home/deepseek-fallback" or relative.startswith("home/deepseek-fallback/")
        )

    def _uids(self) -> tuple[int, int]:
        seat = self._seat_uid()
        try:
            proxy = self.uid_lookup(self.policy.proxy_account)
        except Exception:
            raise InstallError("proxy uid unavailable") from None
        if any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in (seat, proxy)) or seat == proxy:
            raise InstallError("seat/proxy UIDs must be positive, non-root and distinct")
        return seat, proxy

    def _snapshot(self, relative: str) -> _Snapshot | None:
        try:
            parent, leaf = self._parent_fd(relative, create=False)
        except FileNotFoundError:
            return None
        try:
            try:
                info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise InstallError(f"owned target unavailable: /{relative}:{type(exc).__name__}") from None
            if info.st_uid != self.owner_uid:
                raise InstallError(f"owned target owner/type mismatch: /{relative}")
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                try:
                    target = os.readlink(leaf, dir_fd=parent)
                except OSError as exc:
                    raise InstallError(f"owned link unavailable: /{relative}:{type(exc).__name__}") from None
                return _Snapshot("symlink", mode, info.st_uid, info.st_gid, target=target)
            if stat.S_ISDIR(info.st_mode):
                return _Snapshot("directory", mode, info.st_uid, info.st_gid)
            if not stat.S_ISREG(info.st_mode):
                raise InstallError(f"owned target owner/type mismatch: /{relative}")
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=parent)
            except OSError as exc:
                raise InstallError(f"owned target unavailable: /{relative}:{type(exc).__name__}") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != self.owner_uid or (st.st_dev, st.st_ino) != (info.st_dev, info.st_ino):
                    raise InstallError(f"owned target owner/type mismatch: /{relative}")
                chunks: list[bytes] = []
                total = 0
                while total <= _CAP:
                    chunk = os.read(fd, min(65536, _CAP + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > _CAP:
                    raise InstallError(f"owned target oversize: /{relative}")
                return _Snapshot("regular", stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, data=b"".join(chunks))
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def _regular_or_none(self, relative: str) -> _Snapshot | None:
        value = self._snapshot(relative)
        if value is not None and value.kind != "regular":
            raise InstallError(f"managed target type mismatch: /{relative}")
        return value

    def _atomic_write(self, relative: str, data: bytes, mode: int, *, uid: int | None = None, gid: int | None = None, created: list[str] | None = None) -> None:
        parent, leaf = self._parent_fd(relative, create=True, created=created)
        tmp = f".{leaf}.{secrets.token_hex(8)}.tmp"
        fd = -1
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode, dir_fd=parent)
            os.fchmod(fd, mode)
            os.fchown(fd, self.owner_uid if uid is None else uid, self.owner_gid if gid is None else gid)
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError("short write")
                offset += written
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)

    def _atomic_symlink(self, relative: str, target: str, *, uid: int | None = None,
                        gid: int | None = None, created: list[str] | None = None) -> None:
        parent, leaf = self._parent_fd(relative, create=True, created=created)
        tmp = f".{leaf}.{secrets.token_hex(8)}.tmp"
        try:
            os.symlink(target, tmp, dir_fd=parent)
            os.chown(
                tmp,
                self.owner_uid if uid is None else uid,
                self.owner_gid if gid is None else gid,
                dir_fd=parent,
                follow_symlinks=False,
            )
            os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)

    def _unlink(self, relative: str) -> None:
        parent, leaf = self._parent_fd(relative, create=False)
        try:
            os.unlink(leaf, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def _restore(self, relative: str, prior: _Snapshot | None, *, created: list[str] | None = None) -> None:
        current = self._snapshot(relative)
        if prior is None:
            if current is not None:
                self._unlink(relative)
            return
        if prior.kind == "regular":
            self._atomic_write(relative, prior.data, prior.mode, uid=prior.uid, gid=prior.gid, created=created)
            return
        if prior.kind == "symlink":
            self._atomic_symlink(relative, prior.target, uid=prior.uid, gid=prior.gid, created=created)
            return
        raise InstallError(f"cannot restore managed directory: /{relative}")

    @property
    def _owner_label(self) -> str:
        return "root" if self.root == Path("/") else "target-root-owner"

    @staticmethod
    def _read_open_file(fd: int, label: str) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while total <= _CAP:
            chunk = os.read(fd, min(65536, _CAP + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _CAP:
            raise InstallError(f"source file oversize: {label}")
        return b"".join(chunks)

    def _source_references(self) -> tuple[dict[str, dict[str, object]], str]:
        receipt = self._regular_or_none(self._RUNTIME_RECEIPT)
        if receipt is None or receipt.mode != 0o400:
            raise InstallError("G1 runtime receipt missing or drifted")
        try:
            document = json.loads(receipt.data.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InstallError("G1 runtime receipt malformed") from None
        keys = {"schema", "manifest_sha256", "source_commit", "skills_digest",
                "python_runtime", "files", "directories"}
        if (
            not isinstance(document, dict)
            or set(document) != keys
            or document.get("schema") != RUNTIME_RECEIPT_SCHEMA
            or document.get("source_commit") != self.source_commit
            or not isinstance(document.get("manifest_sha256"), str)
            or not _HEX64.fullmatch(document["manifest_sha256"])
            or not isinstance(document.get("skills_digest"), str)
            or not _HEX64.fullmatch(document["skills_digest"])
            or document.get("python_runtime") != PYTHON_RUNTIME
            or not isinstance(document.get("files"), list)
            or not isinstance(document.get("directories"), list)
        ):
            raise InstallError("G1 runtime receipt shape mismatch")
        entries: dict[str, dict[str, str]] = {}
        for value in document["files"]:
            if not isinstance(value, dict) or set(value) != {"target", "sha256", "mode"}:
                raise InstallError("G1 runtime receipt file malformed")
            target, digest, mode = value["target"], value["sha256"], value["mode"]
            if (
                not isinstance(target, str)
                or not isinstance(digest, str)
                or not isinstance(mode, str)
                or not _HEX64.fullmatch(digest)
                or mode not in {"0444", "0555"}
                or target in entries
            ):
                raise InstallError("G1 runtime receipt file malformed")
            entries[target] = value

        source_relative = f"opt/pantheon/deepseek-seat/source/{self.source_commit}"
        prefix = "/" + source_relative + "/"
        receipted_source = {target: value for target, value in entries.items() if target.startswith(prefix)}
        if not receipted_source:
            raise InstallError("G1 source inventory missing")
        source_fd = os.dup(self._root_fd)
        try:
            for part in self._parts(source_relative):
                info = os.fstat(source_fd)
                if info.st_uid != self.owner_uid or stat.S_IMODE(info.st_mode) & 0o022:
                    raise InstallError("G1 source ancestor owner/mode mismatch")
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=source_fd,
                )
                os.close(source_fd)
                source_fd = child
                info = os.fstat(source_fd)
                if info.st_uid != self.owner_uid or stat.S_IMODE(info.st_mode) & 0o022:
                    raise InstallError("G1 source ancestor owner/mode mismatch")
        except InstallError:
            os.close(source_fd)
            raise
        except (FileNotFoundError, OSError):
            os.close(source_fd)
            raise InstallError("G1 source directory unavailable") from None

        discovered: dict[str, tuple[str, int]] = {}

        def walk(directory_fd: int, suffix: str) -> None:
            info = os.fstat(directory_fd)
            if info.st_uid != self.owner_uid or stat.S_IMODE(info.st_mode) & 0o022:
                raise InstallError("G1 source directory owner/mode mismatch")
            try:
                names = sorted(os.listdir(directory_fd))
            except OSError:
                raise InstallError("G1 source directory unreadable") from None
            for name in names:
                if name in {"", ".", ".."} or "/" in name:
                    raise InstallError("G1 source inventory name invalid")
                relative = f"{suffix}/{name}" if suffix else name
                try:
                    item = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError:
                    raise InstallError("G1 source inventory unreadable") from None
                if item.st_uid != self.owner_uid:
                    raise InstallError("G1 source inventory owner mismatch")
                if stat.S_ISDIR(item.st_mode):
                    if stat.S_IMODE(item.st_mode) & 0o022:
                        raise InstallError("G1 source directory owner/mode mismatch")
                    child = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=directory_fd,
                    )
                    try:
                        walk(child, relative)
                    finally:
                        os.close(child)
                    continue
                if not stat.S_ISREG(item.st_mode):
                    raise InstallError("G1 source inventory type mismatch")
                mode = stat.S_IMODE(item.st_mode)
                if mode not in {0o444, 0o555}:
                    raise InstallError("G1 source file mode mismatch")
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=directory_fd,
                )
                try:
                    opened = os.fstat(fd)
                    if (opened.st_dev, opened.st_ino) != (item.st_dev, item.st_ino):
                        raise InstallError("G1 source inventory changed")
                    data = self._read_open_file(fd, relative)
                finally:
                    os.close(fd)
                discovered[prefix + relative] = (hashlib.sha256(data).hexdigest(), mode)

        try:
            source_info = os.fstat(source_fd)
            walk(source_fd, "")
        finally:
            os.close(source_fd)
        if set(discovered) != set(receipted_source):
            raise InstallError("G1 source inventory is not closed")
        for target, (digest, mode) in discovered.items():
            entry = receipted_source[target]
            if entry["sha256"] != digest or entry["mode"] != format(mode, "04o"):
                raise InstallError(f"G1 source file drift: {target}")
        for relative in _SOURCE_UNIT_FILES:
            if prefix + relative not in receipted_source:
                raise InstallError(f"unit source is not G1-receipted: {relative}")

        runtime_digest = hashlib.sha256(receipt.data).hexdigest()
        references: dict[str, dict[str, object]] = {
            "/" + self._RUNTIME_RECEIPT: {
                "action": "reference", "type": "regular", "sha256": runtime_digest,
                "mode": format(receipt.mode, "04o"), "owner": self._owner_label,
            },
            "/" + source_relative: {
                "action": "reference", "type": "directory", "mode": format(stat.S_IMODE(source_info.st_mode), "04o"),
                "owner": self._owner_label,
            },
        }
        for relative in _SOURCE_UNIT_FILES:
            entry = receipted_source[prefix + relative]
            references[prefix + relative] = {
                "action": "reference", "type": "regular", "sha256": entry["sha256"],
                "mode": entry["mode"], "owner": self._owner_label,
            }
        return references, runtime_digest

    def _parse_receipt(self, *, expected_policy: bool,
                       references: dict[str, dict[str, object]], runtime_digest: str) -> dict[str, object] | None:
        snap = self._regular_or_none(self._RECEIPT)
        if snap is None:
            return None
        if snap.mode != self._MODES[self._RECEIPT]:
            raise InstallError("install receipt mode mismatch")
        try:
            value = json.loads(snap.data.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InstallError("install receipt malformed") from None
        keys = {"schema", "policy_digest", "source_commit", "runtime_receipt_sha256", "objects"}
        if not isinstance(value, dict) or set(value) != keys or value.get("schema") != RECEIPT_SCHEMA or not isinstance(value.get("objects"), dict):
            raise InstallError("install receipt shape mismatch")
        if expected_policy and value["policy_digest"] != self.policy.digest:
            raise InstallError("install receipt policy mismatch")
        if value["source_commit"] != self.source_commit or value["runtime_receipt_sha256"] != runtime_digest:
            raise InstallError("install receipt source mismatch")
        objects = value["objects"]
        managed = set(self._MODES) - {self._RECEIPT}
        expected_paths = {f"/{relative}" for relative in managed} | {"/" + self._CURRENT} | set(references)
        if set(objects) != expected_paths:
            raise InstallError("install receipt inventory mismatch")
        for absolute, metadata in objects.items():
            if not isinstance(absolute, str) or not absolute.startswith("/") or not isinstance(metadata, dict):
                raise InstallError("install receipt entry malformed")
            if absolute in references:
                if metadata != references[absolute]:
                    raise InstallError(f"source reference drift: {absolute}")
                continue
            relative = absolute[1:]
            current = self._snapshot(relative)
            if current is None:
                raise InstallError(f"managed object drift: {absolute}")
            action = metadata.get("action")
            if action == "symlink":
                if set(metadata) != {"action", "type", "target", "owner"} or metadata.get("type") != "symlink" or current.kind != "symlink" or metadata.get("target") != current.target or metadata.get("owner") != self._owner_label:
                    raise InstallError(f"managed link drift: {absolute}")
                continue
            expected_action = "block" if relative in self._BLOCK_TARGETS else "file"
            if current.kind != "regular" or action != expected_action or set(metadata) != {"action", "type", "sha256", "mode", "owner"} or metadata.get("type") != "regular":
                raise InstallError(f"managed file drift: {absolute}")
            material = _owned_block(current.data, relative) if action == "block" else current.data
            if metadata.get("sha256") != hashlib.sha256(material).hexdigest() or metadata.get("mode") != format(current.mode, "04o") or metadata.get("owner") != self._owner_label:
                raise InstallError(f"managed file drift: {absolute}")
        return value

    def _host_bytes(self, *, receipted: bool) -> bytes:
        snap = self._regular_or_none("etc/hosts")
        raw = b"" if snap is None else snap.data
        if BEGIN.encode() in raw or END.encode() in raw:
            if not receipted:
                raise InstallError("foreign hosts marker")
            raw = _strip_owned_block(raw, "hosts")
        if raw and not raw.endswith(b"\n"):
            raw += b"\n"
        return raw + f"{BEGIN}\n127.0.0.1 {self.policy.local_hostname}\n{END}\n".encode()

    def _desired(self) -> tuple[dict[str, bytes], bool, dict[str, dict[str, object]], str]:
        seat_uid, proxy_uid = self._uids()
        references, runtime_digest = self._source_references()
        receipt = self._parse_receipt(expected_policy=False, references=references, runtime_digest=runtime_digest)
        receipted = receipt is not None
        cert_paths = {
            "ca.pem": "etc/pantheon/deepseek-egress/ca.pem",
            "proxy-cert.pem": "etc/pantheon/deepseek-egress/proxy-cert.pem",
            "proxy-key.pem": "etc/pantheon/deepseek-egress/proxy-key.pem",
        }
        existing = {name: self._regular_or_none(rel) for name, rel in cert_paths.items()}
        if all(value is None for value in existing.values()):
            certs = dict(self.certificate_factory())
            if set(certs) != set(cert_paths) or any(not isinstance(v, bytes) or not v for v in certs.values()):
                raise InstallError("certificate factory shape mismatch")
        elif any(value is None for value in existing.values()):
            raise InstallError("partial certificate set")
        else:
            certs = {name: value.data for name, value in existing.items() if value is not None}
        _validate_certificate_bundle(certs, self.policy.local_hostname)
        firewall = render_firewall(self.policy, seat_uid=seat_uid, proxy_uid=proxy_uid)
        ufw4 = self._regular_or_none("etc/ufw/before.rules")
        ufw6 = self._regular_or_none("etc/ufw/before6.rules")
        if ufw4 is None or ufw6 is None:
            raise InstallError("target UFW files are required")
        v4_fragment = firewall["v4"].encode()
        v6_fragment = firewall["v6"].encode()
        gate = _canonical_json({
            "schema": "pantheon-deepseek-egress-gate/v1",
            "policy_digest": self.policy.digest,
            "required": "enforced",
            "v4_block_sha256": hashlib.sha256(v4_fragment).hexdigest(),
            "v6_block_sha256": hashlib.sha256(v6_fragment).hexdigest(),
            "firewall_health": "/run/pantheon-deepseek-egress/firewall.json",
            "client_auth": "proxy-held-dummy",
        })
        desired = {
            "etc/pantheon/deepseek-egress/policy.json": _canonical_json(self.policy.as_mapping()),
            **{rel: certs[name] for name, rel in cert_paths.items()},
            "etc/systemd/system/pantheon-deepseek-egress-proxy.service": _service_unit(),
            "etc/systemd/system/pantheon-deepseek-egress-firewall-verify.service": _verify_unit(),
            "etc/systemd/system/pantheon-deepseek-egress-firewall-verify.timer": _verify_timer(),
            "etc/systemd/system/pantheon-deepseek-seat-watcher@.service": _watcher_service_unit(),
            "etc/systemd/system/pantheon-deepseek-seat-watcher@.timer": _watcher_timer_unit(),
            "etc/tmpfiles.d/pantheon-deepseek-seat.conf": _TMPFILES,
            "home/deepseek-fallback/.config/systemd/user/pantheon-runtime-controller@.service.d/egress.conf": _runtime_dropin(self.policy),
            "etc/pantheon/deepseek-egress/launch-gate.json": gate,
            "etc/pantheon/deepseek-egress/watcher-gate.json": gate,
            "etc/hosts": self._host_bytes(receipted=receipted),
            "etc/ufw/before.rules": _insert_ufw(ufw4.data, v4_fragment, family="v4", receipted=receipted),
            "etc/ufw/before6.rules": _insert_ufw(ufw6.data, v6_fragment, family="v6", receipted=receipted),
        }
        if not receipted:
            for relative in desired:
                if relative not in self._BLOCK_TARGETS and self._snapshot(relative) is not None:
                    raise InstallError(f"unreceipted managed target: /{relative}")
            if self._snapshot(self._CURRENT) is not None:
                raise InstallError(f"unreceipted managed target: /{self._CURRENT}")
        return desired, receipted, references, runtime_digest

    def install(self, *, fail_after_write: int | None = None) -> InstallReceipt:
        desired, _, references, runtime_digest = self._desired()
        tracked = [*desired, self._CURRENT, self._RECEIPT]
        snapshots = {relative: self._snapshot(relative) for relative in tracked}
        created_dirs: list[str] = []
        writes = 0
        try:
            for relative, data in desired.items():
                prior = snapshots[relative]
                mode = self._MODES[relative]
                if prior is not None and prior.kind == "regular" and prior.data == data and prior.mode == mode:
                    continue
                if prior is not None and prior.kind != "regular":
                    raise InstallError(f"managed target type mismatch: /{relative}")
                writes += 1
                if fail_after_write == writes:
                    raise OSError("injected write fault")
                self._atomic_write(relative, data, mode, created=created_dirs)
            current_link = snapshots[self._CURRENT]
            if current_link is None or current_link.kind != "symlink" or current_link.target != self.source_commit:
                if current_link is not None and current_link.kind != "symlink":
                    raise InstallError(f"managed target type mismatch: /{self._CURRENT}")
                writes += 1
                if fail_after_write == writes:
                    raise OSError("injected write fault")
                self._atomic_symlink(self._CURRENT, self.source_commit, created=created_dirs)
            objects: dict[str, dict[str, object]] = {}
            for relative in desired:
                current = self._regular_or_none(relative)
                assert current is not None
                material = _owned_block(current.data, relative) if relative in self._BLOCK_TARGETS else current.data
                objects[f"/{relative}"] = {
                    "action": "block" if relative in self._BLOCK_TARGETS else "file",
                    "type": "regular",
                    "sha256": hashlib.sha256(material).hexdigest(),
                    "mode": format(current.mode, "04o"),
                    "owner": self._owner_label,
                }
            objects["/" + self._CURRENT] = {
                "action": "symlink", "type": "symlink", "target": self.source_commit,
                "owner": self._owner_label,
            }
            objects.update(references)
            receipt_bytes = _canonical_json({
                "schema": RECEIPT_SCHEMA,
                "policy_digest": self.policy.digest,
                "source_commit": self.source_commit,
                "runtime_receipt_sha256": runtime_digest,
                "objects": objects,
            })
            if snapshots[self._RECEIPT] is None or snapshots[self._RECEIPT].data != receipt_bytes:
                writes += 1
                if fail_after_write == writes:
                    raise OSError("injected write fault")
                self._atomic_write(self._RECEIPT, receipt_bytes, self._MODES[self._RECEIPT], created=created_dirs)
            return InstallReceipt(self.policy.digest, objects)
        except Exception as original:
            failures: list[str] = []
            for relative in reversed(tracked):
                prior = snapshots[relative]
                try:
                    self._restore(relative, prior)
                except Exception as exc:  # rollback failures are surfaced, never swallowed
                    failures.append(f"/{relative}:{type(exc).__name__}")
            for relative in reversed(created_dirs):
                try:
                    parent, leaf = self._parent_fd(relative, create=False)
                    try:
                        os.rmdir(leaf, dir_fd=parent)
                    finally:
                        os.close(parent)
                except OSError:
                    pass
            if failures:
                raise InstallError("rollback failed " + ",".join(failures)) from original
            if isinstance(original, InstallError):
                raise
            raise InstallError(f"install transaction rolled back:{type(original).__name__}") from None

    def remove(self, *, fail_after_write: int | None = None) -> bool:
        references, runtime_digest = self._source_references()
        receipt = self._parse_receipt(expected_policy=True, references=references, runtime_digest=runtime_digest)
        if receipt is None:
            return False
        objects = receipt["objects"]
        assert isinstance(objects, dict)
        managed = {absolute: metadata for absolute, metadata in objects.items() if isinstance(metadata, dict) and metadata.get("action") in {"file", "block", "symlink"}}
        tracked = [absolute[1:] for absolute in managed] + [self._RECEIPT]
        snapshots = {relative: self._snapshot(relative) for relative in tracked}
        writes = 0
        try:
            for absolute, metadata in sorted(managed.items(), reverse=True):
                relative = absolute[1:]
                snap = snapshots[relative]
                assert snap is not None
                writes += 1
                if fail_after_write == writes:
                    raise OSError("injected remove fault")
                if isinstance(metadata, dict) and metadata.get("action") == "block":
                    assert snap.kind == "regular"
                    cleaned = _strip_owned_block(snap.data, relative)
                    self._atomic_write(relative, cleaned, snap.mode, uid=snap.uid, gid=snap.gid)
                else:
                    self._unlink(relative)
            writes += 1
            if fail_after_write == writes:
                raise OSError("injected remove fault")
            self._unlink(self._RECEIPT)
            return True
        except Exception as original:
            failures: list[str] = []
            for relative in reversed(tracked):
                snap = snapshots[relative]
                try:
                    self._restore(relative, snap)
                except Exception as exc:
                    failures.append(f"/{relative}:{type(exc).__name__}")
            if failures:
                raise InstallError("remove rollback failed " + ",".join(failures)) from original
            raise InstallError(f"remove transaction rolled back:{type(original).__name__}") from None


def _cert_source(directory: Path) -> Callable[[], Mapping[str, bytes]]:
    def read() -> Mapping[str, bytes]:
        out: dict[str, bytes] = {}
        for name in ("ca.pem", "proxy-cert.pem", "proxy-key.pem"):
            path = directory / name
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
            except OSError as exc:
                raise InstallError(f"certificate source unavailable:{type(exc).__name__}") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) not in {0o400, 0o440, 0o444} or st.st_size > _CAP:
                    raise InstallError("certificate source owner/type/mode mismatch")
                chunks = []
                total = 0
                while total <= _CAP:
                    chunk = os.read(fd, min(65536, _CAP + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > _CAP:
                    raise InstallError("certificate source oversize")
                out[name] = b"".join(chunks)
            finally:
                os.close(fd)
        return out
    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("install", "remove"), nargs="?")
    parser.add_argument("--target-root", type=Path)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--cert-source", type=Path)
    parser.add_argument("--source-commit")
    parser.add_argument("--allow-live-root", action="store_true")
    args = parser.parse_args(argv)
    if args.mode is None or args.target_root is None or args.policy is None or args.source_commit is None or (args.mode == "install" and args.cert_source is None):
        return 64
    try:
        policy = load_policy(args.policy, expected_owner=os.geteuid())
        installer = Installer(
            args.target_root,
            policy,
            source_commit=args.source_commit,
            uid_lookup=lambda name: pwd.getpwnam(name).pw_uid,
            certificate_factory=_cert_source(args.cert_source or Path(".")),
            allow_live_root=args.allow_live_root,
        )
        installer.install() if args.mode == "install" else installer.remove()
    except (InstallError, OSError, KeyError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
