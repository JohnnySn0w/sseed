#!/usr/bin/env python3
"""Install or remove a frozen offline Hermes runtime bundle transactionally.

This tool never downloads, builds, starts, reloads, or enables anything. The
operator supplies an offline bundle whose strict manifest binds every installed
byte. Live-root use is a separate explicit mode owned by the attended T-6193
window.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path, PurePosixPath

from tools.deepseek_runtime_contract import (
    HERMES_ARCHIVE_SHA256,
    HERMES_COMMIT,
    HERMES_LAUNCHER,
    HERMES_VERSION,
    PYTHON_RUNTIME,
    RUNTIME_PROVENANCE,
)


MANIFEST_SCHEMA = "pantheon-deepseek-runtime-bundle/v2"
RECEIPT_SCHEMA = "pantheon-deepseek-runtime-install/v2"
RECEIPT_PATH = "var/lib/pantheon-deepseek-runtime/install-receipt.json"
# Recomputed from the committed defaults after locking external-login adoption.
OVERLAY_SHA256 = "c6cf08a46976db7f173ab2a2ab429e4feefc8696dacc4e91df1c19d12698190f"
NEUTRAL_BOOTSTRAP_SHA256 = "f1dd46dc6f15363251b37a960d28d9b285c2288b67d729712fe08e4c98f61f57"
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX_MANIFEST = 8 * 1024 * 1024
# The pinned non-stripped standalone interpreter carries a 132 MiB libpython.
# Keep a bounded per-file ceiling while admitting that exact reviewed artifact.
_MAX_FILE = 192 * 1024 * 1024
_MAX_TOTAL = 768 * 1024 * 1024
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class InstallError(RuntimeError):
    """The transaction cannot preserve the installer contract."""


@dataclasses.dataclass(frozen=True)
class BundleEntry:
    role: str
    source: str
    target: str
    sha256: str
    mode: int
    data: bytes


@dataclasses.dataclass(frozen=True)
class RuntimeReceipt:
    manifest_sha256: str
    changed: bool


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"


def skills_tree_digest(items: list[tuple[str, str, str]]) -> str:
    """Digest the ordered logical skill tree independently of staging paths."""
    normalized = [{"path": path, "sha256": digest, "mode": mode}
                  for path, digest, mode in sorted(items)]
    return hashlib.sha256(_canonical(normalized)).hexdigest()


def _safe_parts(value: str, *, absolute: bool) -> tuple[str, ...]:
    path = PurePosixPath(value)
    if path.is_absolute() != absolute or not path.parts or ".." in path.parts:
        raise InstallError("managed path invalid")
    parts = path.parts[1:] if absolute else path.parts
    if not parts or any(part in ("", ".") for part in parts):
        raise InstallError("managed path invalid")
    return tuple(parts)


def _read_fd(fd: int, cap: int, label: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= cap:
        try:
            chunk = os.read(fd, min(65536, cap + 1 - total))
        except InterruptedError:
            continue
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > cap:
        raise InstallError(f"{label} oversize")
    return b"".join(chunks)


def _enforce_total_capacity(current: int, payload_size: int) -> int:
    """Return the accepted aggregate payload size or refuse over-cap input."""
    total = current + payload_size
    if total > _MAX_TOTAL:
        raise InstallError("bundle total oversize")
    return total


class RuntimeInstaller:
    def __init__(self, root: Path, bundle: Path, manifest: Path, *, allow_live_root: bool = False):
        self.root = Path(root)
        self.bundle = Path(bundle)
        if self.root == Path("/") and not allow_live_root:
            raise InstallError("live root requires explicit flag")
        if self.root == Path("/") and os.geteuid() != 0:
            raise InstallError("live root requires euid 0")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
        self._root_fd = self._bundle_fd = -1
        try:
            self._root_fd = os.open(self.root, flags)
            self._bundle_fd = os.open(self.bundle, flags)
        except OSError as exc:
            self.close()
            raise InstallError(f"root unavailable:{type(exc).__name__}") from None
        try:
            for fd, label in ((self._root_fd, "target root"), (self._bundle_fd, "bundle root")):
                info = os.fstat(fd)
                if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022):
                    raise InstallError(f"{label} owner/mode mismatch")
            if manifest.parent.absolute() != self.bundle.absolute() or manifest.name in ("", ".", ".."):
                raise InstallError("manifest must be a direct bundle child")
            raw = self._read_bundle(manifest.name, _MAX_MANIFEST, "manifest")
            self.manifest_sha256 = hashlib.sha256(raw).hexdigest()
            self.document, self.entries = self._validate_manifest(raw)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        for name in ("_bundle_fd", "_root_fd"):
            fd = getattr(self, name, -1)
            if fd >= 0:
                os.close(fd)
                setattr(self, name, -1)

    def __del__(self):
        try:
            self.close()
        except OSError:
            pass

    def _walk(self, base_fd: int, parts: tuple[str, ...], *, create: bool = False,
              created: list[str] | None = None) -> tuple[int, str]:
        current = os.dup(base_fd)
        walked: list[str] = []
        try:
            for part in parts[:-1]:
                walked.append(part)
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                                    dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o755, dir_fd=current)
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                                    dir_fd=current)
                    os.fchmod(child, 0o755)
                    if created is not None:
                        created.append("/".join(walked))
                except OSError as exc:
                    raise InstallError(f"unsafe parent:{type(exc).__name__}") from None
                info = os.fstat(child)
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o022):
                    os.close(child)
                    raise InstallError("managed parent owner/mode mismatch")
                os.close(current)
                current = child
            return current, parts[-1]
        except Exception:
            os.close(current)
            raise

    def _read_bundle(self, relative: str, cap: int, label: str) -> bytes:
        parts = _safe_parts(relative, absolute=False)
        try:
            parent, leaf = self._walk(self._bundle_fd, parts)
        except FileNotFoundError:
            raise InstallError(f"{label} missing") from None
        try:
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                             dir_fd=parent)
            except OSError as exc:
                raise InstallError(f"{label} source unavailable:{type(exc).__name__}") from None
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) & 0o022):
                    raise InstallError(f"{label} source is not regular")
                return _read_fd(fd, cap, label)
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def _validate_manifest(self, raw: bytes) -> tuple[dict, tuple[BundleEntry, ...]]:
        try:
            doc = json.loads(raw.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InstallError("manifest malformed") from None
        keys = {"schema", "hermes_version", "hermes_commit", "hermes_archive_sha256",
                "python_runtime", "source_commit", "skills_digest", "files"}
        if not isinstance(doc, dict) or set(doc) != keys or doc.get("schema") != MANIFEST_SCHEMA:
            raise InstallError("manifest shape mismatch")
        if (doc["hermes_version"] != HERMES_VERSION or doc["hermes_commit"] != HERMES_COMMIT
                or doc["hermes_archive_sha256"] != HERMES_ARCHIVE_SHA256):
            raise InstallError("Hermes pin mismatch")
        if doc["python_runtime"] != PYTHON_RUNTIME:
            raise InstallError("interpreter pin mismatch")
        if not isinstance(doc["source_commit"], str) or not _HEX40.fullmatch(doc["source_commit"]):
            raise InstallError("source pin mismatch")
        if not isinstance(doc["skills_digest"], str) or not _HEX64.fullmatch(doc["skills_digest"]):
            raise InstallError("skills pin mismatch")
        files = doc["files"]
        if not isinstance(files, list) or not files or len(files) > 100000:
            raise InstallError("manifest files invalid")
        fixed = {"python", "hermes", "lock", "provenance", "source-marker", "overlay",
                 "skills-index", "neutral-bootstrap", "secret-helper"}
        roles: set[str] = set()
        sources: set[str] = set()
        targets: set[str] = set()
        entries: list[BundleEntry] = []
        total = 0
        for value in files:
            if not isinstance(value, dict) or set(value) != {"role", "source", "target", "sha256", "mode"}:
                raise InstallError("manifest entry shape mismatch")
            role, source, target, digest, mode_text = (value[k] for k in ("role", "source", "target", "sha256", "mode"))
            if not all(isinstance(v, str) for v in (role, source, target, digest, mode_text)):
                raise InstallError("manifest entry type mismatch")
            if role in roles or source in sources or target in targets:
                raise InstallError("manifest duplicate")
            if (role not in fixed and not role.startswith("runtime-file:")
                    and not role.startswith("source-file:") and not role.startswith("skill-file:")):
                raise InstallError("manifest roles mismatch")
            try:
                mode = int(mode_text, 8)
            except ValueError:
                raise InstallError("manifest mode invalid") from None
            if mode not in (0o444, 0o555) or not _HEX64.fullmatch(digest):
                raise InstallError("manifest file metadata invalid")
            self._validate_target(role, target, doc)
            data = self._read_bundle(source, _MAX_FILE, role)
            total = _enforce_total_capacity(total, len(data))
            if hashlib.sha256(data).hexdigest() != digest:
                raise InstallError("bundle digest mismatch")
            self._validate_payload(role, data, doc, digest)
            entries.append(BundleEntry(role, source, target, digest, mode, data))
            roles.add(role); sources.add(source); targets.add(target)
        if (not fixed.issubset(roles)
                or not any(role.startswith("runtime-file:") for role in roles)
                or not any(role.startswith("skill-file:") for role in roles)
                or "source-file:tools/seat_secret_set.py" not in roles):
            raise InstallError("manifest roles mismatch")
        skill_items = [(entry.role.removeprefix("skill-file:"), entry.sha256,
                        format(entry.mode, "04o")) for entry in entries
                       if entry.role.startswith("skill-file:")]
        if skills_tree_digest(skill_items) != doc["skills_digest"]:
            raise InstallError("skills tree digest mismatch")
        index_entry = next(entry for entry in entries if entry.role == "skills-index")
        index_value = json.loads(index_entry.data)
        if index_value["skills"] != sorted(path for path, _digest, _mode in skill_items):
            raise InstallError("skills index mismatch")
        return doc, tuple(entries)

    @staticmethod
    def _validate_payload(role: str, data: bytes, doc: dict, digest: str) -> None:
        if role == "python" and not data.startswith(b"\x7fELF"):
            raise InstallError("interpreter payload invalid")
        if role == "hermes" and data != HERMES_LAUNCHER:
            raise InstallError("Hermes entrypoint invalid")
        if role == "overlay" and digest != OVERLAY_SHA256:
            raise InstallError("overlay pin mismatch")
        if role == "neutral-bootstrap" and digest != NEUTRAL_BOOTSTRAP_SHA256:
            raise InstallError("neutral bootstrap pin mismatch")
        if role == "lock" and b"--hash=sha256:" not in data:
            raise InstallError("dependency lock is not hash pinned")
        if role == "provenance":
            try:
                value = json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise InstallError("runtime provenance invalid") from None
            if value != RUNTIME_PROVENANCE:
                raise InstallError("runtime provenance invalid")
        if role == "source-marker":
            try:
                value = json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise InstallError("sparse source marker invalid") from None
            excluded = {"CLAUDE.md", "AGENTS.md", ("HER" + "MES") + ".md"}
            if (not isinstance(value, dict) or value.get("commit") != doc["source_commit"]
                    or value.get("sparse") is not True
                    or set(value.get("excluded", [])) != excluded):
                raise InstallError("sparse source marker invalid")
        if role == "skills-index":
            try:
                value = json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise InstallError("skills index invalid") from None
            if not isinstance(value, dict) or not isinstance(value.get("skills"), list):
                raise InstallError("skills index invalid")
        if role == "secret-helper":
            expected = (
                f"#!/bin/sh\nexec /opt/pantheon/hermes-agent/{HERMES_VERSION}/bin/python3 "
                f"/opt/pantheon/deepseek-seat/source/{doc['source_commit']}/tools/seat_secret_set.py \"$@\"\n"
            ).encode()
            if data != expected:
                raise InstallError("secret helper invalid")

    @staticmethod
    def _validate_target(role: str, target: str, doc: dict) -> None:
        parts = _safe_parts(target, absolute=True)
        forbidden = {"CLAUDE.md", "AGENTS.md", ("HER" + "MES") + ".md"}
        if any(part in forbidden for part in parts):
            raise InstallError("forbidden project context target")
        runtime = f"/opt/pantheon/hermes-agent/{HERMES_VERSION}"
        source = f"/opt/pantheon/deepseek-seat/source/{doc['source_commit']}"
        skills = f"/opt/pantheon/hermes-skills/{doc['skills_digest']}"
        exact = {
            "python": runtime + "/bin/python3", "hermes": runtime + "/bin/hermes",
            "lock": runtime + "/requirements.lock", "provenance": runtime + "/PROVENANCE.json",
            "source-marker": source + "/.pantheon-sparse-source.json",
            "overlay": "/etc/hermes/config.yaml", "skills-index": skills + "/INDEX.json",
            "neutral-bootstrap": "/opt/pantheon/deepseek-seat/bootstrap/orientation.md",
            "secret-helper": "/usr/local/sbin/seat-secret-set",
        }
        valid = target == exact.get(role)
        if role.startswith("runtime-file:"):
            suffix = role.removeprefix("runtime-file:")
            valid = bool(suffix) and target == runtime + "/" + suffix
        if role.startswith("source-file:"):
            suffix = role.removeprefix("source-file:")
            valid = bool(suffix) and target == source + "/" + suffix
        if role.startswith("skill-file:"):
            suffix = role.removeprefix("skill-file:")
            valid = bool(suffix) and target == skills + "/" + suffix
        if not valid:
            raise InstallError("manifest role target mismatch")

    def _snapshot(self, target: str) -> tuple[bytes, int] | None:
        parts = _safe_parts(target, absolute=True)
        try:
            parent, leaf = self._walk(self._root_fd, parts)
        except FileNotFoundError:
            return None
        try:
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                             dir_fd=parent)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise InstallError(f"managed target unavailable:{type(exc).__name__}") from None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    raise InstallError("managed target owner/type mismatch")
                return _read_fd(fd, _MAX_FILE, "managed target"), stat.S_IMODE(info.st_mode)
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def _write(self, target: str, data: bytes, mode: int, created: list[str]) -> None:
        parent, leaf = self._walk(self._root_fd, _safe_parts(target, absolute=True), create=True, created=created)
        tmp = f".{leaf}.{secrets.token_hex(12)}.tmp"
        fd = -1
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                         mode, dir_fd=parent)
            os.fchmod(fd, mode); os.fchown(fd, os.geteuid(), os.getegid())
            offset = 0
            while offset < len(data):
                try:
                    wrote = os.write(fd, data[offset:])
                except InterruptedError:
                    continue
                if wrote <= 0:
                    raise OSError("short write")
                offset += wrote
            os.fsync(fd); os.close(fd); fd = -1
            os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent); os.fsync(parent)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)

    def _unlink(self, target: str) -> None:
        parent, leaf = self._walk(self._root_fd, _safe_parts(target, absolute=True))
        try:
            os.unlink(leaf, dir_fd=parent); os.fsync(parent)
        finally:
            os.close(parent)

    def _receipt(self) -> dict | None:
        snap = self._snapshot("/" + RECEIPT_PATH)
        if snap is None:
            return None
        raw, mode = snap
        if mode != 0o400:
            raise InstallError("install receipt drift")
        try:
            value = json.loads(raw.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InstallError("install receipt malformed") from None
        keys = {"schema", "manifest_sha256", "source_commit", "skills_digest",
                "python_runtime", "files", "directories"}
        if not isinstance(value, dict) or set(value) != keys or value.get("schema") != RECEIPT_SCHEMA:
            raise InstallError("install receipt shape mismatch")
        if value["manifest_sha256"] != self.manifest_sha256:
            raise InstallError("install receipt manifest drift")
        if (
            value.get("source_commit") != self.document["source_commit"]
            or value.get("skills_digest") != self.document["skills_digest"]
            or value.get("python_runtime") != self.document["python_runtime"]
        ):
            raise InstallError("install receipt provenance drift")
        expected = [{"target": e.target, "sha256": e.sha256, "mode": format(e.mode, "04o")} for e in self.entries]
        if value.get("files") != expected or not isinstance(value.get("directories"), list):
            raise InstallError("install receipt file drift")
        for entry in self.entries:
            current = self._snapshot(entry.target)
            if (current is None or hashlib.sha256(current[0]).hexdigest() != entry.sha256
                    or current[1] != entry.mode):
                raise InstallError(f"managed file drift: {entry.target}")
        return value

    def install(self, *, fail_after_write: int | None = None) -> RuntimeReceipt:
        receipt = self._receipt()
        if receipt is not None:
            return RuntimeReceipt(self.manifest_sha256, False)
        for entry in self.entries:
            if self._snapshot(entry.target) is not None:
                raise InstallError(f"foreign managed target: {entry.target}")
        created_dirs: list[str] = []
        written: list[str] = []
        try:
            for count, entry in enumerate(self.entries, 1):
                if fail_after_write == count:
                    raise OSError("injected write fault")
                self._write(entry.target, entry.data, entry.mode, created_dirs)
                written.append(entry.target)
            receipt_parent, _ = self._walk(
                self._root_fd, _safe_parts("/" + RECEIPT_PATH, absolute=True),
                create=True, created=created_dirs,
            )
            os.close(receipt_parent)
            receipt_doc = {
                "schema": RECEIPT_SCHEMA, "manifest_sha256": self.manifest_sha256,
                "source_commit": self.document["source_commit"], "skills_digest": self.document["skills_digest"],
                "python_runtime": self.document["python_runtime"],
                "files": [{"target": e.target, "sha256": e.sha256, "mode": format(e.mode, "04o")} for e in self.entries],
                "directories": ["/" + value for value in created_dirs],
            }
            if fail_after_write == len(self.entries) + 1:
                raise OSError("injected receipt fault")
            self._write("/" + RECEIPT_PATH, _canonical(receipt_doc), 0o400, created_dirs)
            return RuntimeReceipt(self.manifest_sha256, True)
        except Exception as original:
            for target in reversed(written):
                try:
                    self._unlink(target)
                except Exception:
                    pass
            try:
                self._unlink("/" + RECEIPT_PATH)
            except Exception:
                pass
            for relative in reversed(created_dirs):
                try:
                    parent, leaf = self._walk(self._root_fd, _safe_parts(relative, absolute=False))
                    try:
                        os.rmdir(leaf, dir_fd=parent)
                    finally:
                        os.close(parent)
                except OSError:
                    pass
            if isinstance(original, InstallError):
                raise
            raise InstallError(f"install transaction rolled back:{type(original).__name__}") from None

    def remove(self, *, fail_after_remove: int | None = None) -> bool:
        receipt = self._receipt()
        if receipt is None:
            return False
        snapshots = {entry.target: self._snapshot(entry.target) for entry in self.entries}
        receipt_snap = self._snapshot("/" + RECEIPT_PATH)
        removed: list[str] = []
        try:
            for count, entry in enumerate(reversed(self.entries), 1):
                if fail_after_remove == count:
                    raise OSError("injected remove fault")
                self._unlink(entry.target); removed.append(entry.target)
            if fail_after_remove == len(self.entries) + 1:
                raise OSError("injected remove fault")
            self._unlink("/" + RECEIPT_PATH)
            for directory in reversed(receipt["directories"]):
                try:
                    parent, leaf = self._walk(self._root_fd, _safe_parts(directory, absolute=True))
                    try:
                        os.rmdir(leaf, dir_fd=parent)
                    finally:
                        os.close(parent)
                except OSError:
                    pass
            return True
        except Exception as original:
            failures = []
            for entry in self.entries:
                if entry.target in removed:
                    try:
                        snap = snapshots[entry.target]; assert snap is not None
                        self._write(entry.target, snap[0], snap[1], [])
                    except Exception:
                        failures.append(entry.target)
            if receipt_snap is not None and self._snapshot("/" + RECEIPT_PATH) is None:
                try:
                    self._write("/" + RECEIPT_PATH, receipt_snap[0], receipt_snap[1], [])
                except Exception:
                    failures.append("receipt")
            if failures:
                raise InstallError("remove rollback failed") from original
            raise InstallError(f"remove transaction rolled back:{type(original).__name__}") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=("install", "remove"))
    parser.add_argument("--target-root", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--allow-live-root", action="store_true")
    args = parser.parse_args(argv)
    if args.mode is None or args.target_root is None or args.bundle is None or args.manifest is None:
        return 64
    try:
        installer = RuntimeInstaller(args.target_root, args.bundle, args.manifest,
                                     allow_live_root=args.allow_live_root)
        installer.install() if args.mode == "install" else installer.remove()
        installer.close()
    except (InstallError, OSError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
