#!/usr/bin/env python3
"""Interactive, receipt-gated handover for the manifest codex-only poller.

With no flags this command renders a bounded public plan.  Every operation that
can touch a unit, process, journal, or private account path is behind ``--execute``
and an exact current-account guard.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# Direct script execution prepends ``tools/`` rather than the repository root.
# Package imports already have the correct path and remain unchanged.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import codex_telegram_bridge as bridge
from tools.persona_installer import Manifest


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = REPO_ROOT / "instance.yaml"
PERSONA = "codex"
TICKET = "T-6532"
MAX_RECEIPT_BYTES = 64 * 1024
MAX_CMDLINE_BYTES = 16 * 1024
MAX_STAGE_AGE = timedelta(hours=2)
MAX_EXTERNAL_AGE = timedelta(minutes=30)
FUTURE_SKEW = timedelta(minutes=5)
CANDIDATE_SETTLE_TIMEOUT = 30.0
CANDIDATE_SETTLE_INTERVAL = 0.5
HEX32_RE = re.compile(r"[0-9a-f]{32}")
SHA_RE = re.compile(r"[0-9a-f]{40,64}")

SHOW_ARGV = (
    "systemctl", "--user", "show", "codex-telegram-poller.service",
    "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
    "-p", "ControlGroup", "-p", "ActiveEnterTimestamp",
)
PS_ARGV = ("ps", "-u", "codex", "-o", "pid=,ppid=,args=")
OLD_EXECSTART = "/usr/bin/python3 /home/codex/codex-telegram/run_poller.py"
OLD_UNIT_EXECSTARTS = (
    OLD_EXECSTART,
    "/usr/bin/python3 %h/codex-telegram/run_poller.py",
)


class HandoverError(RuntimeError):
    """Typed refusal safe to expose without private values."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class LocalRuntime:
    """Narrow live seam.  The read-only plan never constructs this class."""

    def identity(self) -> Mapping[str, Any]:
        return {
            "uid": os.geteuid(),
            "account": pwd.getpwuid(os.geteuid()).pw_name,
            "interactive": sys.stdin.isatty() and sys.stdout.isatty(),
        }

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def repo_evidence(self, repo_root: Path, reviewed_sha: str) -> Mapping[str, Any]:
        head = subprocess.run(
            ("git", "-C", str(repo_root), "rev-parse", "HEAD"),
            check=False, capture_output=True, text=True,
        )
        clean = subprocess.run(
            ("git", "-C", str(repo_root), "status", "--porcelain"),
            check=False, capture_output=True, text=True,
        )
        return {
            "head": head.stdout.strip() if head.returncode == 0 else "",
            "tracked_clean": clean.returncode == 0 and not clean.stdout.strip(),
            "reviewed_sha": reviewed_sha,
        }

    def run(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(tuple(argv), check=False, capture_output=True, text=True)

    def main_pid_argv(self, pid: int, *, max_bytes: int) -> tuple[str, ...]:
        if pid <= 0 or max_bytes <= 0 or max_bytes > MAX_CMDLINE_BYTES:
            raise HandoverError("candidate-health", "MainPID cmdline bound is invalid")
        try:
            with Path(f"/proc/{pid}/cmdline").open("rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError as exc:
            raise HandoverError("candidate-health", "MainPID cmdline is unavailable") from exc
        if not raw or len(raw) > max_bytes or not raw.endswith(b"\0"):
            raise HandoverError("candidate-health", "MainPID cmdline is empty, oversized, or malformed")
        parts = raw[:-1].split(b"\0")
        if not parts or any(not part for part in parts):
            raise HandoverError("candidate-health", "MainPID argv vector is malformed")
        try:
            return tuple(part.decode("utf-8") for part in parts)
        except UnicodeDecodeError as exc:
            raise HandoverError("candidate-health", "MainPID argv is not UTF-8") from exc

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def observe(self, event: str) -> None:
        del event


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise HandoverError("malformed-receipt", f"{field} must be a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HandoverError("malformed-receipt", f"{field} must be a UTC timestamp") from exc
    if parsed.tzinfo is None:
        raise HandoverError("malformed-receipt", f"{field} must include timezone")
    return parsed.astimezone(timezone.utc)


def _contained(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError:
        return False
    return True


def _load_receipt(path: Path, *, root: Path, uid: int) -> tuple[dict[str, Any], bytes]:
    if not _contained(path, root):
        raise HandoverError("receipt-containment", "receipt is outside its declared state root")
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise HandoverError("receipt-missing", "required receipt is missing") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise HandoverError("receipt-type", "receipt must be a regular non-symlink file")
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise HandoverError("receipt-permissions", "receipt owner/mode must match current account and 0600")
    parent = os.lstat(path.parent)
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != uid or stat.S_IMODE(parent.st_mode) != 0o700:
        raise HandoverError("receipt-permissions", "receipt directory must be current-account 0700")
    if info.st_size <= 1 or info.st_size > MAX_RECEIPT_BYTES:
        raise HandoverError("receipt-size", "receipt size is outside the bounded schema")
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HandoverError("malformed-receipt", "receipt is not valid JSON") from exc
    if not isinstance(value, dict):
        raise HandoverError("malformed-receipt", "receipt must contain one JSON object")
    return value, raw


def _atomic_write(
    path: Path, data: bytes, mode: int, *,
    uid: int | None = None, gid: int | None = None, private_parent: bool = True,
) -> None:
    # Only tool-owned receipt/transaction directories are forced to 0700; the
    # live systemd unit directory keeps whatever mode the account gave it.
    if private_parent:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(temporary)
    try:
        os.fchmod(fd, mode)
        if uid is not None and gid is not None:
            os.fchown(fd, uid, gid)
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write(path, _canonical(payload) + b"\n", 0o600)


@contextlib.contextmanager
def _transaction_lock(transaction_dir: Path, uid: int):
    """Serialize terminal state transitions across independent CLI processes."""

    path = transaction_dir / ".terminal.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise HandoverError("transaction-lock", "transaction lock cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise HandoverError(
                "transaction-lock", "transaction lock must be current-account regular 0600"
            )
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextlib.contextmanager
def _lifecycle_lock(binding: bridge.CodexTelegramBinding, uid: int):
    """Serialize all account/unit lifecycle actions across CLI processes."""

    path = binding.state_dir / ".poller-lifecycle.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise HandoverError("lifecycle-lock", "poller lifecycle lock cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise HandoverError(
                "lifecycle-lock", "poller lifecycle lock must be current-account regular 0600"
            )
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def staged_unit_path(binding: bridge.CodexTelegramBinding) -> Path:
    return bridge.codex_only_staged_unit_path(binding)


def _live_unit_path(binding: bridge.CodexTelegramBinding) -> Path:
    return binding.account_home / ".config" / "systemd" / "user" / binding.codex_receiver_unit


def verify_pinned_current(binding: bridge.CodexTelegramBinding) -> dict[str, Any]:
    """Prove ``current`` is the exact manifest-pinned release, not mutable text."""

    expected_release = binding.release_root / "releases" / binding.source.revision
    current = binding.current_release
    if not current.is_symlink() or current.resolve(strict=False) != expected_release.resolve(strict=False):
        raise HandoverError("pinned-release-mismatch", "current symlink does not name the pinned release")
    actual_files: set[str] = set()
    if not expected_release.is_dir():
        raise HandoverError("pinned-release-mismatch", "pinned release directory is unavailable")
    for candidate in expected_release.rglob("*"):
        if candidate.is_file():
            actual_files.add(candidate.relative_to(expected_release).as_posix())
    if actual_files != set(binding.source.paths):
        raise HandoverError("pinned-release-mismatch", "pinned release path set does not match manifest")
    observed: dict[str, str] = {}
    for relative in binding.source.paths:
        path = expected_release / relative
        if path.is_symlink() or not path.is_file():
            raise HandoverError("pinned-release-mismatch", "pinned release contains a non-regular source path")
        observed[relative] = _sha(path.read_bytes())
    if observed != dict(binding.source.sha256):
        raise HandoverError("pinned-release-mismatch", "pinned release file digest does not match manifest")
    entrypoint = bridge.approved_entrypoint(binding, "poller")
    return {
        "source_revision": binding.source.revision,
        "release_path": str(expected_release),
        "current_symlink": str(current),
        "file_sha256": observed,
        "entrypoint": str(entrypoint),
        "entrypoint_sha256": observed["run_poller.py"],
    }


def _binding(manifest_path: Path, filesystem_root: Path) -> bridge.CodexTelegramBinding:
    manifest = Manifest.load(manifest_path, strict_flip_keys=False)
    binding = bridge.binding_from_manifest(manifest, PERSONA, root=filesystem_root)
    if binding.persona != PERSONA or binding.account != PERSONA or not binding.codex_only:
        raise HandoverError("manifest-binding", "handover requires the manifest codex-only codex binding")
    return binding


def _plan(binding: bridge.CodexTelegramBinding) -> dict[str, Any]:
    unit = bridge.render_unit(binding).encode("utf-8")
    return {
        "schema": "pantheon-codex-telegram-poller-handover-plan/v1",
        "mode": "read-only-plan",
        "persona": binding.persona,
        "account": binding.account,
        "source_revision": binding.source.revision,
        "candidate_unit": {
            "staged": str(staged_unit_path(binding)),
            "target": str(_live_unit_path(binding)),
            "sha256": _sha(unit),
        },
        "transaction": [
            "preflight",
            "backup",
            "stop-old-unit",
            "prove-old-and-candidate-absent",
            "atomic-unit-install",
            "daemon-reload",
            "reset-failed",
            "start-candidate",
            "prove-one-service-cgroup-poller-and-no-conflict",
            "write-pending-external-acceptance-receipt",
            "finalize-after-independent-roundtrip-and-verify-startup-evidence",
        ],
        "activation": "forbidden-without---execute",
        "retirement": "separate-post-acceptance-action",
    }


def _verify_identity(runtime: Any, binding: bridge.CodexTelegramBinding) -> int:
    identity = runtime.identity()
    uid = identity.get("uid")
    if identity.get("account") != binding.account or uid != os.getuid():
        raise HandoverError("wrong-account", "execute is fixed to the current manifest codex account")
    if not identity.get("interactive"):
        raise HandoverError("not-interactive", "execute requires an interactive terminal")
    return int(uid)


def _require_fields(value: Mapping[str, Any], expected: Mapping[str, Any]) -> None:
    for key, wanted in expected.items():
        if value.get(key) != wanted:
            raise HandoverError("receipt-mismatch", f"receipt field {key} does not match transaction")


def _validate_preflight_receipts(
    binding: bridge.CodexTelegramBinding,
    *,
    stage_path: Path,
    d15_path: Path,
    reviewed_sha: str,
    uid: int,
    now: datetime,
    repo_root: Path,
    runtime: Any,
) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    if not SHA_RE.fullmatch(reviewed_sha):
        raise HandoverError("reviewed-sha", "reviewed SHA has invalid syntax")
    _verify_repository(runtime, repo_root, reviewed_sha)
    stage, stage_raw = _load_receipt(stage_path, root=binding.state_dir, uid=uid)
    candidate = staged_unit_path(binding)
    candidate_bytes = bridge.render_unit(binding).encode("utf-8")
    release = binding.release_root / "releases" / binding.source.revision
    _require_fields(stage, {
        "schema": "pantheon-codex-telegram-codex-only-stage/v1",
        "persona": binding.persona,
        "account": binding.account,
        "topology": "codex-only",
        "ok": True,
        "source_revision": binding.source.revision,
        "file_sha256": dict(binding.source.sha256),
        "source_manifest_sha256": _sha(_canonical(dict(binding.source.sha256))),
        "current_release": str(release),
        "staged_unit_path": str(candidate),
        "staged_unit_sha256": _sha(candidate_bytes),
        "live_unit_target": str(_live_unit_path(binding)),
        "unit_name": binding.codex_receiver_unit,
    })
    receipt_id = stage.get("receipt_id")
    if not isinstance(receipt_id, str) or not HEX32_RE.fullmatch(receipt_id):
        raise HandoverError("malformed-receipt", "stage receipt id is invalid")
    created = _parse_stamp(stage.get("created_at"), "created_at")
    if created > now + FUTURE_SKEW or now - created > MAX_STAGE_AGE:
        raise HandoverError("stale-receipt", "stage receipt is outside freshness bound")
    if candidate.is_symlink() or not candidate.is_file() or candidate.read_bytes() != candidate_bytes:
        raise HandoverError("candidate-unit", "staged candidate unit is not the exact bridge unit")
    verify_pinned_current(binding)

    d15, _d15_raw = _load_receipt(d15_path, root=binding.state_dir, uid=uid)
    _require_fields(d15, {
        "schema": "pantheon-codex-telegram-poller-d15-acceptance/v1",
        "ticket": TICKET,
        "decision": "accepted",
        "reviewer": "recovery",
        "persona": binding.persona,
        "account": binding.account,
        "reviewed_pantheon_sha": reviewed_sha,
        "source_revision": binding.source.revision,
        "stage_receipt_sha256": _sha(stage_raw),
        "unit_name": binding.codex_receiver_unit,
        "unit_sha256": _sha(candidate_bytes),
    })
    acceptance_id = d15.get("acceptance_id")
    if not isinstance(acceptance_id, str) or not HEX32_RE.fullmatch(acceptance_id):
        raise HandoverError("malformed-receipt", "D15 acceptance id is invalid")
    issued = _parse_stamp(d15.get("issued_at"), "issued_at")
    expires = _parse_stamp(d15.get("expires_at"), "expires_at")
    if issued > now + FUTURE_SKEW or expires <= now or expires <= issued:
        raise HandoverError("stale-receipt", "D15 acceptance is stale or malformed")
    return stage, d15, candidate_bytes


def _verify_repository(runtime: Any, repo_root: Path, reviewed_sha: str) -> None:
    repository = runtime.repo_evidence(repo_root, reviewed_sha)
    if repository.get("head") != reviewed_sha or not repository.get("tracked_clean"):
        raise HandoverError("reviewed-sha", "working tree does not equal the reviewed clean SHA")


def _show(runtime: Any, unit: str) -> dict[str, str]:
    argv = list(SHOW_ARGV)
    argv[3] = unit
    result = runtime.run(argv)
    if result.returncode != 0:
        raise HandoverError("systemd-query", "systemd unit query failed")
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key] = value
    for key in ("ActiveState", "SubState", "MainPID", "ControlGroup", "ActiveEnterTimestamp"):
        if key not in fields:
            raise HandoverError("systemd-query", "systemd query omitted a required property")
    return fields


def _poller_processes(runtime: Any, account: str) -> list[tuple[int, str]]:
    argv = list(PS_ARGV)
    argv[2] = account
    result = runtime.run(argv)
    if result.returncode != 0:
        raise HandoverError("process-query", "account process query failed")
    found: list[tuple[int, str]] = []
    for raw in result.stdout.splitlines():
        fields = raw.strip().split(maxsplit=2)
        if len(fields) != 3 or not fields[0].isdigit():
            continue
        command = fields[2]
        if command.endswith("/codex-telegram/run_poller.py") or "/codex-telegram/current/run_poller.py" in command:
            found.append((int(fields[0]), command))
    return found


def _journal_has_conflict(runtime: Any, binding: bridge.CodexTelegramBinding, since: str) -> bool:
    journal = runtime.run((
        "journalctl", "--user", "-u", binding.codex_receiver_unit,
        "--since", since, "-o", "cat", "-n", "200", "--no-pager",
    ))
    if journal.returncode != 0:
        raise HandoverError("candidate-health", "receiver journal health query failed")
    return "409" in journal.stdout or "Conflict" in journal.stdout


def _preflight_owner(
    runtime: Any, binding: bridge.CodexTelegramBinding, live: Path,
) -> None:
    state = _show(runtime, binding.codex_receiver_unit)
    owners = _poller_processes(runtime, binding.account)
    if state["ActiveState"] != "active" or state["MainPID"] in {"", "0"}:
        raise HandoverError("old-unit-health", "old receiver is not one active service owner")
    if len(owners) != 1 or owners[0][0] != int(state["MainPID"]):
        raise HandoverError("poller-owner-conflict", "poller owner count or service PID is inconsistent")
    if owners[0][1] != OLD_EXECSTART:
        raise HandoverError("poller-owner-conflict", "running owner is not the reviewed home-local poller")
    if live.is_symlink() or not live.is_file():
        raise HandoverError("old-unit", "installed old unit must be a regular file")
    exec_lines = [
        line.split("=", 1)[1]
        for line in live.read_text(encoding="utf-8").splitlines()
        if line.startswith("ExecStart=")
    ]
    if len(exec_lines) != 1 or exec_lines[0] not in OLD_UNIT_EXECSTARTS:
        raise HandoverError("old-unit", "installed old unit ExecStart is not the reviewed home-local poller")
    if _journal_has_conflict(runtime, binding, state["ActiveEnterTimestamp"]):
        raise HandoverError("telegram-conflict", "old receiver already has an exact conflict marker")


def _prove_absent(runtime: Any, binding: bridge.CodexTelegramBinding) -> None:
    state = _show(runtime, binding.codex_receiver_unit)
    owners = _poller_processes(runtime, binding.account)
    if state["ActiveState"] not in {"inactive", "failed"} or state["MainPID"] not in {"", "0"} or owners:
        raise HandoverError("absence-proof", "old and candidate pollers are not both absent")
    runtime.observe("prove-absence")


def _systemctl(runtime: Any, action: str, unit: str | None = None) -> None:
    argv = ["systemctl", "--user", action]
    if unit is not None:
        argv.append(unit)
    result = runtime.run(argv)
    if result.returncode != 0:
        raise HandoverError("systemd-action", f"systemd {action} failed")


def _systemctl_best_effort(runtime: Any, action: str, unit: str) -> None:
    """Run a systemctl action whose failure must never abort the transaction."""
    try:
        result = runtime.run(["systemctl", "--user", action, unit])
        ok = result.returncode == 0
    except Exception:
        ok = False
    if not ok:
        print(f"warning: systemctl {action} {unit} failed; continuing", file=sys.stderr)


class _CandidateStarting(HandoverError):
    """Candidate MainPID is still the bridge wrapper, before its execvpe."""

    def __init__(self) -> None:
        super().__init__("candidate-starting", "candidate is still in the bridge wrapper")


def _wrapper_argv(binding: bridge.CodexTelegramBinding) -> tuple[str, ...]:
    return (
        "/usr/bin/python3",
        str(binding.account_home / "pantheon-config/tools/codex_telegram_bridge.py"),
        "exec", "--mode", "poller",
    )


def _settle_candidate(runtime: Any, binding: bridge.CodexTelegramBinding) -> None:
    """Wait (bounded) for the bridge wrapper to exec into the pinned poller."""
    sleep = getattr(runtime, "sleep", time.sleep)
    clock = getattr(runtime, "monotonic", time.monotonic)
    deadline = clock() + CANDIDATE_SETTLE_TIMEOUT
    while True:
        try:
            _prove_candidate(runtime, binding, settling=True)
            return
        except _CandidateStarting:
            if clock() >= deadline:
                raise HandoverError(
                    "candidate-health",
                    "candidate stayed in the bridge wrapper past the settle deadline",
                ) from None
            sleep(CANDIDATE_SETTLE_INTERVAL)


def _prove_candidate(
    runtime: Any, binding: bridge.CodexTelegramBinding, *, settling: bool = False,
) -> None:
    state = _show(runtime, binding.codex_receiver_unit)
    owners = _poller_processes(runtime, binding.account)
    wrapper = _wrapper_argv(binding)
    if (
        settling
        and state["ActiveState"] == "active"
        and state["SubState"] == "running"
        and state["MainPID"] not in {"", "0"}
        and not owners  # the wrapper is not a recognised poller process yet
        and runtime.main_pid_argv(int(state["MainPID"]), max_bytes=MAX_CMDLINE_BYTES) == wrapper
    ):
        raise _CandidateStarting()
    if (
        state["ActiveState"] != "active"
        or state["SubState"] != "running"
        or state["MainPID"] in {"", "0"}
        or not state["ControlGroup"].endswith("/" + binding.codex_receiver_unit)
        or len(owners) != 1
        or owners[0][0] != int(state["MainPID"])
        or "/codex-telegram/current/run_poller.py" not in owners[0][1]
    ):
        raise HandoverError("candidate-health", "candidate is not the sole service-cgroup poller")
    expected_argv = (
        "/usr/bin/python3",
        str(binding.current_release / "run_poller.py"),
    )
    if runtime.main_pid_argv(int(state["MainPID"]), max_bytes=MAX_CMDLINE_BYTES) != expected_argv:
        raise HandoverError("candidate-health", "MainPID argv is not the exact pinned poller vector")
    if _journal_has_conflict(runtime, binding, state["ActiveEnterTimestamp"]):
        raise HandoverError("telegram-conflict", "candidate journal contains a getUpdates conflict marker")
    runtime.observe("prove-candidate")


def _candidate_unit_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HandoverError("candidate-unit", "candidate unit metadata is missing")
    digest = value.get("sha256")
    mode = value.get("mode")
    uid = value.get("uid")
    gid = value.get("gid")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or mode != 0o644
        or isinstance(uid, bool)
        or not isinstance(uid, int)
        or uid < 0
        or isinstance(gid, bool)
        or not isinstance(gid, int)
        or gid < 0
        or set(value) != {"sha256", "mode", "uid", "gid"}
    ):
        raise HandoverError("candidate-unit", "candidate unit metadata is malformed")
    return {"sha256": digest, "mode": mode, "uid": uid, "gid": gid}


def _prove_candidate_unit(
    binding: bridge.CodexTelegramBinding, expected: Mapping[str, Any],
) -> None:
    wanted = _candidate_unit_metadata(dict(expected))
    live = _live_unit_path(binding)
    try:
        info = os.lstat(live)
    except FileNotFoundError as exc:
        raise HandoverError("candidate-unit", "live candidate unit is missing") from exc
    canonical = bridge.render_unit(binding).encode("utf-8")
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or live.read_bytes() != canonical
        or _sha(canonical) != wanted["sha256"]
        or stat.S_IMODE(info.st_mode) != wanted["mode"]
        or info.st_uid != wanted["uid"]
        or info.st_gid != wanted["gid"]
    ):
        raise HandoverError("candidate-unit", "live unit bytes or metadata drifted")


def _backup_unit(
    live: Path, transaction_dir: Path, runtime: Any,
) -> tuple[Path, dict[str, Any]]:
    if live.is_symlink() or not live.is_file():
        raise HandoverError("old-unit", "installed old unit must be a regular file")
    info = live.stat()
    content = live.read_bytes()
    backup = transaction_dir / "unit.before"
    _atomic_write(backup, content, 0o600)
    exec_lines = [
        line.split("=", 1)[1]
        for line in content.decode("utf-8", errors="replace").splitlines()
        if line.startswith("ExecStart=")
    ]
    metadata = {
        "path": str(live),
        "backup_path": str(backup),
        "sha256": _sha(content),
        "mode": stat.S_IMODE(info.st_mode),
        "uid": info.st_uid,
        "gid": info.st_gid,
        "exec_start": exec_lines,
    }
    _write_json(transaction_dir / "unit.before.json", metadata)
    runtime.observe("backup")
    return backup, metadata


def _install_candidate(live: Path, candidate: bytes, metadata: Mapping[str, Any], runtime: Any) -> None:
    _atomic_write(
        live, candidate, 0o644,
        uid=int(metadata["uid"]), gid=int(metadata["gid"]), private_parent=False,
    )
    runtime.observe("atomic-install")


def _restore_old(
    runtime: Any,
    binding: bridge.CodexTelegramBinding,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        _systemctl(runtime, "stop", binding.codex_receiver_unit)
        _prove_absent(runtime, binding)
        backup = Path(str(metadata["backup_path"]))
        content = backup.read_bytes()
        if _sha(content) != metadata["sha256"]:
            raise HandoverError("rollback-backup", "old unit backup digest changed")
        _atomic_write(
            Path(str(metadata["path"])), content, int(metadata["mode"]),
            uid=int(metadata["uid"]), gid=int(metadata["gid"]), private_parent=False,
        )
        restored = Path(str(metadata["path"]))
        restored_info = restored.stat()
        if (
            restored.read_bytes() != content
            or _sha(restored.read_bytes()) != metadata["sha256"]
            or stat.S_IMODE(restored_info.st_mode) != int(metadata["mode"])
            or restored_info.st_uid != int(metadata["uid"])
            or restored_info.st_gid != int(metadata["gid"])
        ):
            raise HandoverError("rollback-restore", "restored unit bytes or metadata do not match backup")
        runtime.observe("atomic-restore")
        _systemctl(runtime, "daemon-reload")
        _systemctl_best_effort(runtime, "reset-failed", binding.codex_receiver_unit)
        _systemctl(runtime, "start", binding.codex_receiver_unit)
        state = _show(runtime, binding.codex_receiver_unit)
        owners = _poller_processes(runtime, binding.account)
        if (
            state["ActiveState"] != "active"
            or state["MainPID"] in {"", "0"}
            or len(owners) != 1
            or owners[0][0] != int(state["MainPID"])
            or owners[0][1] != OLD_EXECSTART
        ):
            raise HandoverError("rollback-health", "restored old service did not become healthy")
        if _journal_has_conflict(runtime, binding, state["ActiveEnterTimestamp"]):
            raise HandoverError("rollback-health", "restored old service has a conflict marker")
        return {"attempted": True, "ok": True, "error": None}
    except Exception as exc:  # rollback fact must survive any secondary failure
        return {"attempted": True, "ok": False, "error": str(exc)}


INTENT_SCHEMA = "pantheon-codex-telegram-poller-intent/v1"


_GUARDED_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)


@contextlib.contextmanager
def _interrupt_guard():
    """Turn SIGHUP/SIGTERM into KeyboardInterrupt so the critical section rolls back.

    SIGINT keeps its default KeyboardInterrupt behaviour inside the guard, but
    `_ignore_interrupts` may set all three to SIG_IGN during rollback, so all
    three handlers are saved up front and restored on exit.
    """
    previous: dict[int, Any] = {}

    def _raise(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    try:
        for sig in _GUARDED_SIGNALS:
            handler = signal.getsignal(sig)
            if handler is not None:  # None = non-Python handler; cannot be restored
                previous[sig] = handler
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, _raise)
    except ValueError:  # not the main thread; KeyboardInterrupt handling still applies
        previous.clear()
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _ignore_interrupts() -> None:
    """Rollback itself must not be interruptible by a second signal."""
    with contextlib.suppress(ValueError):
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)


def _execute_handover(
    args: argparse.Namespace,
    *,
    binding: bridge.CodexTelegramBinding,
    repo_root: Path,
    runtime: Any,
    uid: int,
    now: datetime,
) -> tuple[int, dict[str, Any]]:
    stage, d15, candidate = _validate_preflight_receipts(
        binding,
        stage_path=Path(args.stage_receipt),
        d15_path=Path(args.d15_receipt),
        reviewed_sha=args.reviewed_sha,
        uid=uid,
        now=now,
        repo_root=repo_root,
        runtime=runtime,
    )
    runtime.observe("preflight")
    live = _live_unit_path(binding)
    _preflight_owner(runtime, binding, live)
    transaction_id = secrets.token_hex(16)
    transaction_dir = binding.state_dir / "transactions" / transaction_id
    transaction_dir.mkdir(parents=True, mode=0o700)
    transaction_dir.chmod(0o700)
    _supersede_older_transactions(binding, transaction_dir, now)
    backup, metadata = _backup_unit(live, transaction_dir, runtime)
    candidate_unit = {
        "sha256": _sha(candidate),
        "mode": 0o644,
        "uid": int(metadata["uid"]),
        "gid": int(metadata["gid"]),
    }
    intent_path = transaction_dir / "intent.json"
    intent = {
        "schema": INTENT_SCHEMA,
        "outcome": "handover-in-progress",
        "transaction_id": transaction_id,
        "persona": binding.persona,
        "account": binding.account,
        "unit_name": binding.codex_receiver_unit,
        "source_revision": binding.source.revision,
        "transaction_dir": str(transaction_dir),
        "backup_path": str(backup),
        "backup": metadata,
        "receipt_path": str(intent_path),
    }
    # Durable before the old poller is touched: rollback-pending accepts it.
    _write_json(intent_path, intent)
    with _interrupt_guard():
        try:
            _systemctl(runtime, "stop", binding.codex_receiver_unit)
            _prove_absent(runtime, binding)
            _install_candidate(live, candidate, metadata, runtime)
            _systemctl(runtime, "daemon-reload")
            _systemctl_best_effort(runtime, "reset-failed", binding.codex_receiver_unit)
            _systemctl(runtime, "start", binding.codex_receiver_unit)
            _settle_candidate(runtime, binding)
            _prove_candidate_unit(binding, candidate_unit)
            candidate_started_at = runtime.now().astimezone(timezone.utc)
        except BaseException as primary:
            _ignore_interrupts()
            rollback = _restore_old(runtime, binding, metadata)
            payload = {
                "schema": "pantheon-codex-telegram-poller-terminal-failure/v1",
                "success": False,
                "code": (
                    primary.code if isinstance(primary, HandoverError)
                    else "handover-failed" if isinstance(primary, Exception)
                    else "interrupted"
                ),
                "primary_error": str(primary) or type(primary).__name__,
                "transaction_id": transaction_id,
                "rollback": rollback,
                "intent_receipt": str(intent_path),
            }
            try:
                _write_json(transaction_dir / "terminal-failure.json", payload)
            except Exception as terminal_error:
                payload["terminal_receipt_error"] = str(terminal_error)
            if rollback["ok"]:
                intent_path.unlink(missing_ok=True)
            return 1, payload

        pending_path = transaction_dir / "pending.json"
        stage_of_failure = "pending-receipt-build"
        try:
            nonce = secrets.token_hex(16)
            payload = {
                "schema": "pantheon-codex-telegram-poller-pending/v1",
                "success": True,
                "outcome": "pending-external-acceptance",
                "transaction_id": transaction_id,
                "acceptance_nonce": nonce,
                "persona": binding.persona,
                "account": binding.account,
                "unit_name": binding.codex_receiver_unit,
                "source_revision": binding.source.revision,
                "reviewed_pantheon_sha": args.reviewed_sha,
                "stage_receipt_sha256": _sha(Path(args.stage_receipt).read_bytes()),
                "d15_receipt_sha256": _sha(Path(args.d15_receipt).read_bytes()),
                "candidate_unit_sha256": _sha(candidate),
                "candidate_unit": candidate_unit,
                "candidate_started_at": _stamp(candidate_started_at),
                "created_at": _stamp(candidate_started_at),
                "expires_at": _stamp(candidate_started_at + MAX_EXTERNAL_AGE),
                "transaction_dir": str(transaction_dir),
                "backup_path": str(backup),
                "backup": metadata,
                "receipt_path": str(pending_path),
                "rollback_available": True,
                "external_label": f"{TICKET}:{transaction_id}:{nonce}",
                "stage_receipt_id": stage["receipt_id"],
                "d15_acceptance_id": d15["acceptance_id"],
            }
            stage_of_failure = "pending-receipt-write"
            _write_json(pending_path, payload)
        except BaseException as primary:
            _ignore_interrupts()
            rollback = _restore_old(runtime, binding, metadata)
            failure = {
                "schema": "pantheon-codex-telegram-poller-terminal-failure/v1",
                "success": False,
                "code": stage_of_failure,
                "primary_error": str(primary),
                "transaction_id": transaction_id,
                "rollback": rollback,
                "intent_receipt": str(intent_path),
            }
            try:
                _write_json(transaction_dir / "terminal-failure.json", failure)
            except Exception as terminal_error:
                failure["terminal_receipt_error"] = str(terminal_error)
            if rollback["ok"]:
                intent_path.unlink(missing_ok=True)
            return 1, failure
        intent_path.unlink(missing_ok=True)  # pending.json supersedes the intent record
        runtime.observe("write-pending-receipt")
        return 0, payload


def _verify_fixed_backup(fixed_backup: Path, backup: Mapping[str, Any], uid: int) -> None:
    try:
        backup_info = os.lstat(fixed_backup)
    except FileNotFoundError as exc:
        raise HandoverError("rollback-backup", "fixed old unit backup is missing") from exc
    if (
        not stat.S_ISREG(backup_info.st_mode)
        or stat.S_ISLNK(backup_info.st_mode)
        or backup_info.st_uid != uid
        or stat.S_IMODE(backup_info.st_mode) != 0o600
        or _sha(fixed_backup.read_bytes()) != backup.get("sha256")
    ):
        raise HandoverError("rollback-backup", "fixed old unit backup is not exact")


def _load_intent(
    path: Path, binding: bridge.CodexTelegramBinding, uid: int,
) -> tuple[dict[str, Any], Path]:
    """Validate the pre-stop intent record that rollback-pending also accepts."""
    intent, _raw = _load_receipt(path, root=binding.state_dir / "transactions", uid=uid)
    _require_fields(intent, {
        "schema": INTENT_SCHEMA,
        "outcome": "handover-in-progress",
        "persona": binding.persona,
        "account": binding.account,
        "unit_name": binding.codex_receiver_unit,
        "source_revision": binding.source.revision,
    })
    transaction_id = intent.get("transaction_id")
    if not isinstance(transaction_id, str) or not HEX32_RE.fullmatch(transaction_id):
        raise HandoverError("malformed-receipt", "intent transaction id is invalid")
    transaction_dir = binding.state_dir / "transactions" / transaction_id
    if path.resolve() != (transaction_dir / "intent.json").resolve():
        raise HandoverError("receipt-containment", "intent receipt path does not match transaction id")
    fixed_backup = transaction_dir / "unit.before"
    backup = intent.get("backup")
    if not isinstance(backup, dict):
        raise HandoverError("malformed-receipt", "intent backup metadata is missing")
    _require_fields(intent, {
        "transaction_dir": str(transaction_dir),
        "receipt_path": str(transaction_dir / "intent.json"),
        "backup_path": str(fixed_backup),
    })
    _require_fields(backup, {
        "path": str(_live_unit_path(binding)),
        "backup_path": str(fixed_backup),
    })
    _verify_fixed_backup(fixed_backup, backup, uid)
    return intent, transaction_dir


def _load_pending(
    path: Path, binding: bridge.CodexTelegramBinding, uid: int, now: datetime,
    *, enforce_acceptance_window: bool = True,
) -> tuple[dict[str, Any], Path]:
    pending, _raw = _load_receipt(path, root=binding.state_dir / "transactions", uid=uid)
    _require_fields(pending, {
        "schema": "pantheon-codex-telegram-poller-pending/v1",
        "outcome": "pending-external-acceptance",
        "persona": binding.persona,
        "account": binding.account,
        "unit_name": binding.codex_receiver_unit,
        "source_revision": binding.source.revision,
    })
    transaction_id = pending.get("transaction_id")
    nonce = pending.get("acceptance_nonce")
    if not isinstance(transaction_id, str) or not HEX32_RE.fullmatch(transaction_id):
        raise HandoverError("malformed-receipt", "pending transaction id is invalid")
    if not isinstance(nonce, str) or not HEX32_RE.fullmatch(nonce):
        raise HandoverError("malformed-receipt", "pending nonce is invalid")
    transaction_dir = binding.state_dir / "transactions" / transaction_id
    if path.resolve() != (transaction_dir / "pending.json").resolve():
        raise HandoverError("receipt-containment", "pending receipt path does not match transaction id")
    fixed_live = _live_unit_path(binding)
    fixed_backup = transaction_dir / "unit.before"
    backup = pending.get("backup")
    if not isinstance(backup, dict):
        raise HandoverError("malformed-receipt", "pending backup metadata is missing")
    _require_fields(pending, {
        "transaction_dir": str(transaction_dir),
        "receipt_path": str(transaction_dir / "pending.json"),
        "backup_path": str(fixed_backup),
    })
    _require_fields(backup, {
        "path": str(fixed_live),
        "backup_path": str(fixed_backup),
    })
    candidate_unit = _candidate_unit_metadata(pending.get("candidate_unit"))
    if pending.get("candidate_unit_sha256") != candidate_unit["sha256"]:
        raise HandoverError("candidate-unit", "pending candidate unit digest is inconsistent")
    _verify_fixed_backup(fixed_backup, backup, uid)
    created = _parse_stamp(pending.get("created_at"), "created_at")
    expires = _parse_stamp(pending.get("expires_at"), "expires_at")
    if expires - created != MAX_EXTERNAL_AGE:
        raise HandoverError("stale-receipt", "pending acceptance window is malformed")
    if enforce_acceptance_window and (created > now + FUTURE_SKEW or expires <= now):
        raise HandoverError("stale-receipt", "pending acceptance window is stale")
    return pending, transaction_dir


def _validate_external(
    receipt: Mapping[str, Any],
    *,
    pending: Mapping[str, Any],
    kind: str,
    now: datetime,
    repo_root: Path,
) -> None:
    common = {
        "transaction_id": pending["transaction_id"],
        "nonce": pending["acceptance_nonce"],
        "persona": pending["persona"],
        "account": pending["account"],
        "unit_name": pending["unit_name"],
        "source_revision": pending["source_revision"],
        "reviewed_pantheon_sha": pending["reviewed_pantheon_sha"],
    }
    _require_fields(receipt, common)
    evidence_id = receipt.get("evidence_id")
    if not isinstance(evidence_id, str) or not HEX32_RE.fullmatch(evidence_id):
        raise HandoverError("malformed-receipt", "external evidence id is invalid")
    observed = _parse_stamp(receipt.get("observed_at"), "observed_at")
    started = _parse_stamp(pending.get("candidate_started_at"), "candidate_started_at")
    if observed <= started or observed > now + FUTURE_SKEW or now - observed > MAX_EXTERNAL_AGE:
        raise HandoverError("stale-external-evidence", "external evidence is not after candidate start")
    if kind == "roundtrip":
        _require_fields(receipt, {
            "schema": "pantheon-codex-telegram-poller-roundtrip/v1",
            "label": pending["external_label"],
            "matching_updates": 1,
            "delivery_tool": "reply",
            "result": "success",
        })
        message_id = receipt.get("message_id")
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            raise HandoverError("receipt-mismatch", "roundtrip message_id must be a positive integer")
    else:
        _require_fields(receipt, {
            "schema": "pantheon-codex-telegram-poller-verify-startup/v1",
            "command": [
                str(repo_root / "tools/verify_startup.sh"),
                "--agent", PERSONA, "--no-dewedge",
            ],
            "exit_code": 0,
            "result": "healthy",
        })


def _finalize(
    args: argparse.Namespace,
    *,
    binding: bridge.CodexTelegramBinding,
    repo_root: Path,
    runtime: Any,
    uid: int,
    now: datetime,
) -> tuple[int, dict[str, Any]]:
    pending, transaction_dir = _load_pending(Path(args.pending_receipt), binding, uid, now)
    with _transaction_lock(transaction_dir, uid):
        accepted_path = transaction_dir / "handover.json"
        if accepted_path.exists():
            raise HandoverError("external-evidence-replayed", "transaction was already finalized")
        if (transaction_dir / "pending-rollback.json").exists():
            raise HandoverError("transaction-terminal", "rolled-back transaction cannot be finalized")
        if (transaction_dir / SUPERSEDED_MARKER).exists():
            raise HandoverError("superseded", "superseded transaction cannot be finalized")
        _verify_repository(runtime, repo_root, str(pending["reviewed_pantheon_sha"]))
        roundtrip, roundtrip_raw = _load_receipt(
            Path(args.roundtrip_receipt), root=transaction_dir / "external-evidence", uid=uid,
        )
        health, health_raw = _load_receipt(
            Path(args.health_receipt), root=transaction_dir / "external-evidence", uid=uid,
        )
        _validate_external(
            roundtrip, pending=pending, kind="roundtrip", now=now, repo_root=repo_root,
        )
        _validate_external(
            health, pending=pending, kind="health", now=now, repo_root=repo_root,
        )
        if roundtrip["evidence_id"] == health["evidence_id"]:
            raise HandoverError("external-evidence-replayed", "independent evidence ids must differ")
        _prove_candidate(runtime, binding)
        _prove_candidate_unit(binding, pending["candidate_unit"])
        verify_pinned_current(binding)
        payload = {
            "schema": "pantheon-codex-telegram-poller-handover/v1",
            "success": True,
            "outcome": "accepted",
            "transaction_id": pending["transaction_id"],
            "persona": binding.persona,
            "account": binding.account,
            "unit_name": binding.codex_receiver_unit,
            "reviewed_pantheon_sha": pending["reviewed_pantheon_sha"],
            "source_revision": binding.source.revision,
            "candidate_unit_sha256": pending["candidate_unit_sha256"],
            "candidate_unit": pending["candidate_unit"],
            "candidate_started_at": pending["candidate_started_at"],
            "completed_at": _stamp(now),
            "roundtrip_evidence_sha256": _sha(roundtrip_raw),
            "verify_startup_evidence_sha256": _sha(health_raw),
            "receipt_path": str(accepted_path),
        }
        _write_json(accepted_path, payload)
    return 0, payload


SUPERSEDED_MARKER = "superseded.json"
_TERMINAL_MARKERS = ("pending-rollback.json", SUPERSEDED_MARKER)


def _receipt_mtime_ns(directory: Path) -> int | None:
    """Newest receipt mtime in a transaction dir, or None if it holds no intent/pending."""
    times = []
    for name in ("intent.json", "pending.json"):
        with contextlib.suppress(OSError):
            times.append((directory / name).stat().st_mtime_ns)
    return max(times) if times else None


def _other_transactions(binding: bridge.CodexTelegramBinding, own: Path) -> list[Path]:
    root = binding.state_dir / "transactions"
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    own_resolved = own.resolve()
    return [
        entry for entry in entries
        if entry.is_dir() and not entry.is_symlink()
        and HEX32_RE.fullmatch(entry.name) and entry.resolve() != own_resolved
    ]


def _refuse_if_superseded(binding: bridge.CodexTelegramBinding, transaction_dir: Path) -> None:
    """A stale receipt must never roll back a later accepted or newer handover."""
    if (transaction_dir / SUPERSEDED_MARKER).exists():
        raise HandoverError("superseded", "this transaction was superseded by a newer handover")
    own = _receipt_mtime_ns(transaction_dir)
    for other in _other_transactions(binding, transaction_dir):
        if any((other / marker).exists() for marker in _TERMINAL_MARKERS):
            continue
        theirs = _receipt_mtime_ns(other)
        if (other / "handover.json").exists():
            # An accepted sibling refuses only when it is newer than this
            # receipt; one marked superseded-by-newer was skipped above.
            if theirs is None or own is None or theirs > own:
                raise HandoverError(
                    "superseded", f"transaction {other.name} holds a newer accepted handover",
                )
            continue
        if theirs is not None and (own is None or theirs > own):
            raise HandoverError(
                "superseded", f"transaction {other.name} is newer than this receipt",
            )


def _supersede_older_transactions(
    binding: bridge.CodexTelegramBinding, transaction_dir: Path, now: datetime,
) -> None:
    """Mark older unresolved AND accepted transactions superseded-by-newer.

    Accepted ones are marked so a later rollback of this newer handover is not
    refused by an older accepted sibling (revert-out-of-band then re-handover)."""
    for other in _other_transactions(binding, transaction_dir):
        if (
            _receipt_mtime_ns(other) is None
            or any((other / marker).exists() for marker in _TERMINAL_MARKERS)
        ):
            continue
        _write_json(other / SUPERSEDED_MARKER, {
            "schema": "pantheon-codex-telegram-poller-superseded/v1",
            "superseded_by": transaction_dir.name,
            "superseded_at": _stamp(now),
        })


def _rollback_pending(
    args: argparse.Namespace,
    *,
    binding: bridge.CodexTelegramBinding,
    runtime: Any,
    uid: int,
    now: datetime,
) -> tuple[int, dict[str, Any]]:
    if Path(args.pending_receipt).name == "intent.json":
        pending, transaction_dir = _load_intent(Path(args.pending_receipt), binding, uid)
    else:
        pending, transaction_dir = _load_pending(
            Path(args.pending_receipt), binding, uid, now, enforce_acceptance_window=False,
        )
    with _transaction_lock(transaction_dir, uid):
        if (transaction_dir / "pending-rollback.json").exists():
            raise HandoverError("transaction-terminal", "pending rollback is single-use")
        if (transaction_dir / "handover.json").exists():
            raise HandoverError("already-accepted", "an accepted handover cannot use pending rollback")
        _refuse_if_superseded(binding, transaction_dir)
        rollback = _restore_old(runtime, binding, pending["backup"])
        if not rollback["ok"]:
            # A failed attempt is not terminal: record it separately so the
            # operator can clear the fault and rerun rollback-pending.
            attempts = transaction_dir / "rollback-attempts.jsonl"
            previous = attempts.read_bytes() if attempts.exists() else b""
            _atomic_write(
                attempts,
                previous + _canonical({"completed_at": _stamp(now), "rollback": rollback}) + b"\n",
                0o600,
            )
            return 1, {
                "schema": "pantheon-codex-telegram-poller-pending-rollback/v1",
                "success": False,
                "outcome": "rollback-failed",
                "transaction_id": pending["transaction_id"],
                "rollback": rollback,
                "completed_at": _stamp(now),
                "retryable": True,
            }
        payload = {
            "schema": "pantheon-codex-telegram-poller-pending-rollback/v1",
            "success": rollback["ok"],
            "outcome": "rolled-back" if rollback["ok"] else "rollback-failed",
            "transaction_id": pending["transaction_id"],
            "rollback": rollback,
            "completed_at": _stamp(now),
        }
        _write_json(transaction_dir / "pending-rollback.json", payload)
    return (0 if rollback["ok"] else 1), payload


def _validate_accepted(
    path: Path, binding: bridge.CodexTelegramBinding, uid: int,
) -> dict[str, Any]:
    receipt, _raw = _load_receipt(path, root=binding.state_dir / "transactions", uid=uid)
    _require_fields(receipt, {
        "schema": "pantheon-codex-telegram-poller-handover/v1",
        "outcome": "accepted",
        "persona": binding.persona,
        "account": binding.account,
        "source_revision": binding.source.revision,
    })
    transaction_id = receipt.get("transaction_id")
    if not isinstance(transaction_id, str) or not HEX32_RE.fullmatch(transaction_id):
        raise HandoverError("malformed-receipt", "accepted transaction id is invalid")
    fixed_path = binding.state_dir / "transactions" / transaction_id / "handover.json"
    if path.resolve() != fixed_path.resolve() or receipt.get("receipt_path") != str(fixed_path):
        raise HandoverError("receipt-containment", "accepted receipt is not at its fixed transaction path")
    candidate_unit = _candidate_unit_metadata(receipt.get("candidate_unit"))
    if receipt.get("candidate_unit_sha256") != candidate_unit["sha256"]:
        raise HandoverError("candidate-unit", "accepted candidate unit digest is inconsistent")
    return receipt


def _retire(
    args: argparse.Namespace,
    *,
    binding: bridge.CodexTelegramBinding,
    repo_root: Path,
    runtime: Any,
    uid: int,
    now: datetime,
) -> tuple[int, dict[str, Any]]:
    accepted = _validate_accepted(Path(args.handover_receipt), binding, uid)
    _verify_repository(runtime, repo_root, str(accepted["reviewed_pantheon_sha"]))
    _prove_candidate(runtime, binding)
    _prove_candidate_unit(binding, accepted["candidate_unit"])
    verify_pinned_current(binding)
    source = binding.account_home / "codex-telegram"
    if source.is_symlink() or not source.is_dir():
        raise HandoverError("retirement-source", "home-local source is not a real directory")
    quarantine = source.with_name(
        f"codex-telegram.quarantine-{now.strftime('%Y%m%dT%H%M%SZ')}-{accepted['transaction_id'][:8]}"
    )
    source_info = source.stat()
    source_mode = stat.S_IMODE(source_info.st_mode)
    if quarantine.exists() or source_info.st_dev != source.parent.stat().st_dev:
        raise HandoverError("retirement-filesystem", "retirement requires an unused same-filesystem path")
    os.rename(source, quarantine)
    receipt_path = binding.state_dir / "retirements" / f"{accepted['transaction_id']}.json"
    payload = {
        "schema": "pantheon-codex-telegram-poller-retirement/v1",
        "success": True,
        "transaction_id": accepted["transaction_id"],
        "persona": binding.persona,
        "account": binding.account,
        "source_path": str(source),
        "quarantine_path": str(quarantine),
        "source_mode": source_mode,
        "retired_at": _stamp(now),
        "receipt_path": str(receipt_path),
    }
    phase = "retirement-quarantine-chmod"
    try:
        quarantine.chmod(0o700)
        phase = "retirement-receipt-write"
        _write_json(receipt_path, payload)
    except Exception as primary:
        rollback = {"attempted": True, "ok": False, "error": None}
        try:
            os.rename(quarantine, source)
            source.chmod(source_mode)
            if (
                source.is_symlink()
                or not source.is_dir()
                or quarantine.exists()
                or stat.S_IMODE(source.stat().st_mode) != source_mode
            ):
                raise HandoverError(
                    "retirement-rollback", "retirement source was not restored exactly"
                )
            rollback["ok"] = True
        except Exception as rollback_error:
            rollback["error"] = str(rollback_error)
        return 1, {
            "schema": "pantheon-codex-telegram-poller-terminal-failure/v1",
            "success": False,
            "code": phase,
            "primary_error": str(primary),
            "transaction_id": accepted["transaction_id"],
            "source_path": str(source),
            "quarantine_path": str(quarantine),
            "retirement_receipt_path": str(receipt_path),
            "source_mode": source_mode,
            "rollback": rollback,
        }
    return 0, payload


def _restore_retirement(
    args: argparse.Namespace,
    *,
    binding: bridge.CodexTelegramBinding,
    runtime: Any,
    uid: int,
    now: datetime,
) -> tuple[int, dict[str, Any]]:
    supplied_path = Path(args.retirement_receipt)
    receipt, _raw = _load_receipt(
        supplied_path, root=binding.state_dir / "retirements", uid=uid,
    )
    _require_fields(receipt, {
        "schema": "pantheon-codex-telegram-poller-retirement/v1",
        "persona": binding.persona,
        "account": binding.account,
        "success": True,
    })
    transaction_id = receipt.get("transaction_id")
    if not isinstance(transaction_id, str) or not HEX32_RE.fullmatch(transaction_id):
        raise HandoverError("malformed-receipt", "retirement transaction id is invalid")
    fixed_receipt = binding.state_dir / "retirements" / f"{transaction_id}.json"
    if (
        supplied_path.resolve() != fixed_receipt.resolve()
        or receipt.get("receipt_path") != str(fixed_receipt)
    ):
        raise HandoverError(
            "retirement-containment", "retirement receipt is not at its fixed transaction path"
        )
    source_value = receipt.get("source_path")
    quarantine_value = receipt.get("quarantine_path")
    if not isinstance(source_value, str) or not isinstance(quarantine_value, str):
        raise HandoverError("malformed-receipt", "retirement source paths are invalid")
    source = Path(source_value)
    quarantine = Path(quarantine_value)
    source_mode = receipt.get("source_mode")
    if (
        isinstance(source_mode, bool)
        or not isinstance(source_mode, int)
        or source_mode < 0
        or source_mode > 0o7777
    ):
        raise HandoverError("malformed-receipt", "retirement source_mode is invalid")
    expected_quarantine = re.compile(
        rf"codex-telegram\.quarantine-\d{{8}}T\d{{6}}Z-{transaction_id[:8]}"
    )
    if (
        source != binding.account_home / "codex-telegram"
        or quarantine.parent != binding.account_home
        or not _contained(quarantine, binding.account_home)
        or not expected_quarantine.fullmatch(quarantine.name)
    ):
        raise HandoverError("retirement-containment", "retirement paths do not match account home")
    if source.exists() or quarantine.is_symlink() or not quarantine.is_dir():
        raise HandoverError("retirement-state", "retirement cannot be restored in its current state")
    restore_path = fixed_receipt.with_name("restore.json")
    payload = {
        "schema": "pantheon-codex-telegram-poller-retirement-restore/v1",
        "success": True,
        "outcome": "restored",
        "transaction_id": transaction_id,
        "source_path": str(source),
        "source_mode": source_mode,
        "restored_at": _stamp(now),
    }
    renamed = False
    try:
        os.rename(quarantine, source)
        renamed = True
        source.chmod(source_mode)
        _write_json(restore_path, payload)
    except Exception as primary:
        moved = renamed or (source.exists() and not quarantine.exists())
        rollback = {"attempted": moved, "ok": not moved, "error": None}
        if moved:
            try:
                os.rename(source, quarantine)
                quarantine.chmod(0o700)
                if (
                    source.exists()
                    or quarantine.is_symlink()
                    or not quarantine.is_dir()
                    or stat.S_IMODE(quarantine.stat().st_mode) != 0o700
                ):
                    raise HandoverError(
                        "retirement-restore-rollback",
                        "retirement quarantine was not restored exactly",
                    )
                rollback["ok"] = True
            except Exception as rollback_error:
                rollback["error"] = str(rollback_error)
        return 1, {
            "schema": "pantheon-codex-telegram-poller-terminal-failure/v1",
            "success": False,
            "code": "retirement-restore",
            "primary_error": str(primary),
            "transaction_id": transaction_id,
            "source_path": str(source),
            "quarantine_path": str(quarantine),
            "retirement_receipt_path": str(fixed_receipt),
            "restore_receipt_path": str(restore_path),
            "source_mode": source_mode,
            "rollback": rollback,
        }
    return 0, payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument(
        "--action", choices=("handover", "finalize", "rollback-pending", "retire", "restore-retirement"),
        default="handover",
    )
    parser.add_argument("--reviewed-sha")
    parser.add_argument("--stage-receipt")
    parser.add_argument("--d15-receipt")
    parser.add_argument("--pending-receipt")
    parser.add_argument("--roundtrip-receipt")
    parser.add_argument("--health-receipt")
    parser.add_argument("--handover-receipt")
    parser.add_argument("--retirement-receipt")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    manifest_path: Path = DEFAULT_MANIFEST,
    repo_root: Path = REPO_ROOT,
    filesystem_root: Path = Path("/"),
    runtime_factory: Callable[[], Any] = LocalRuntime,
) -> int:
    args = _parser().parse_args(argv)
    try:
        binding = _binding(Path(manifest_path), Path(filesystem_root))
        if not args.execute:
            payload = _plan(binding)
            print(json.dumps(payload, sort_keys=True))
            return 0
        runtime = runtime_factory()
        uid = _verify_identity(runtime, binding)
        with _lifecycle_lock(binding, uid):
            now = runtime.now().astimezone(timezone.utc)
            if args.action == "handover":
                if not all((args.reviewed_sha, args.stage_receipt, args.d15_receipt)):
                    raise HandoverError(
                        "missing-argument", "handover requires reviewed SHA and both receipts"
                    )
                code, payload = _execute_handover(
                    args, binding=binding, repo_root=Path(repo_root), runtime=runtime,
                    uid=uid, now=now,
                )
            elif args.action == "finalize":
                if not all((args.pending_receipt, args.roundtrip_receipt, args.health_receipt)):
                    raise HandoverError(
                        "missing-argument", "finalize requires pending and two evidence receipts"
                    )
                code, payload = _finalize(
                    args, binding=binding, repo_root=Path(repo_root), runtime=runtime,
                    uid=uid, now=now,
                )
            elif args.action == "rollback-pending":
                if not args.pending_receipt:
                    raise HandoverError("missing-argument", "pending rollback requires its receipt")
                code, payload = _rollback_pending(
                    args, binding=binding, runtime=runtime, uid=uid, now=now,
                )
            elif args.action == "retire":
                if not args.handover_receipt:
                    raise HandoverError(
                        "missing-argument", "retirement requires accepted handover receipt"
                    )
                code, payload = _retire(
                    args, binding=binding, repo_root=Path(repo_root), runtime=runtime,
                    uid=uid, now=now,
                )
            else:
                if not args.retirement_receipt:
                    raise HandoverError("missing-argument", "restore requires retirement receipt")
                code, payload = _restore_retirement(
                    args, binding=binding, runtime=runtime, uid=uid, now=now,
                )
    except HandoverError as exc:
        code = 1
        payload = {
            "schema": "pantheon-codex-telegram-poller-refusal/v1",
            "success": False,
            "code": exc.code,
            "error": str(exc),
        }
    except Exception as exc:  # never turn an unexpected fault into a success claim
        code = 1
        payload = {
            "schema": "pantheon-codex-telegram-poller-terminal-failure/v1",
            "success": False,
            "code": "unexpected-failure",
            "error": str(exc),
        }
    print(json.dumps(payload, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
