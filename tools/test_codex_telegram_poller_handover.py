"""T-6532 regression tests for the interactive Codex poller handover."""

from __future__ import annotations

import importlib
import hashlib
import contextlib
import io
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tools import codex_telegram_bridge as bridge
from tools.persona_installer import Manifest


REPO_ROOT = Path(__file__).resolve().parent.parent
INSTANCE = REPO_ROOT / "instance.yaml"
NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
OLD_UNIT = (
    "[Unit]\nDescription=Consultant home-local poller\n\n[Service]\nType=simple\n"
    "ExecStart=/usr/bin/python3 /home/codex/codex-telegram/run_poller.py\n"
    "Restart=always\n\n[Install]\nWantedBy=default.target\n"
).encode()
OLD_UNIT_PERCENT_H = OLD_UNIT.replace(
    b"/home/codex/codex-telegram/run_poller.py",
    b"%h/codex-telegram/run_poller.py",
)


_SIGNALS = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)


@pytest.fixture(autouse=True)
def _signal_handlers_unchanged():
    """Any test that leaks a changed signal disposition fails loudly."""
    before = {sig: signal.getsignal(sig) for sig in _SIGNALS}
    yield
    after = {sig: signal.getsignal(sig) for sig in _SIGNALS}
    try:
        assert after == before
    finally:
        for sig, handler in before.items():
            if handler is not None:
                signal.signal(sig, handler)


def _module():
    return importlib.import_module("tools.codex_telegram_poller_handover")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.write_bytes(_canonical(payload) + b"\n")
    path.chmod(0o600)


class FakeRuntime:
    """Same-process systemd/process/journal seam; files remain under tmp_path."""

    def __init__(
        self, live_unit: Path, *, account: str = "codex",
        now_values: list[datetime] | None = None,
        candidate_unit_drift_on_start: str | None = None,
        materialize_bytecode_on_start: bool = False,
    ) -> None:
        self.live_unit = live_unit
        self.account = account
        self.active = True
        self.events: list[tuple[str, ...]] = []
        self.process_override: str | None = None
        self.conflict = False
        self.preflight_conflict = False
        self.old_conflict_after_rollback = False
        self.rollback_old_process_override: str | None = None
        self.candidate_health_failure = False
        self.fail_old_start = False
        self.stop_after_effect_error = False
        self._candidate_started = False
        self._candidate_ever_started = False
        self.now_values = list(now_values or [])
        self.repo_evidence_override: dict | None = None
        self.main_pid_argv_override: tuple[str, ...] | None = None
        self.candidate_argv: tuple[str, ...] | None = (
            "/usr/bin/python3",
            str(live_unit.parents[3] / ".local/lib/codex-telegram/current/run_poller.py"),
        )
        self.candidate_unit_drift_on_start = candidate_unit_drift_on_start
        self.materialize_bytecode_on_start = materialize_bytecode_on_start
        self.candidate_release: Path | None = None
        # Pre-exec window: number of candidate probes that still see the bridge
        # wrapper (MainPID argv) before it execs into the pinned poller.
        self.preexec_probes = 0
        self._preexec_remaining = 0
        self.mono = 1000.0
        self.reset_failed_returncode = 0
        self.start_interrupt: BaseException | None = None

    def monotonic(self):
        return self.mono

    def sleep(self, seconds: float):
        self.events.append(("sleep", str(seconds)))
        self.mono += seconds

    def _wrapper_argv(self):
        return (
            "/usr/bin/python3",
            str(self.live_unit.parents[3] / "pantheon-config/tools/codex_telegram_bridge.py"),
            "exec", "--mode", "poller",
        )

    def identity(self):
        return {"uid": os.getuid(), "account": self.account, "interactive": True}

    def now(self):
        return self.now_values.pop(0) if self.now_values else NOW

    def repo_evidence(self, repo_root: Path, reviewed_sha: str):
        if self.repo_evidence_override is not None:
            return self.repo_evidence_override
        return {"head": reviewed_sha, "tracked_clean": True}

    def observe(self, event: str):
        self.events.append((event,))

    def run(self, argv):
        argv = tuple(str(item) for item in argv)
        self.events.append(argv)
        if argv == ("systemctl", "--user", "stop", "codex-telegram-poller.service"):
            self.active = False
            if self.stop_after_effect_error:
                self.stop_after_effect_error = False
                return subprocess.CompletedProcess(argv, 1, "", "stop reported failure")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv == ("systemctl", "--user", "daemon-reload"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv == ("systemctl", "--user", "reset-failed", "codex-telegram-poller.service"):
            return subprocess.CompletedProcess(argv, self.reset_failed_returncode, "", "")
        if argv == ("systemctl", "--user", "start", "codex-telegram-poller.service"):
            candidate = self.live_unit.exists() and b"codex_telegram_bridge.py" in self.live_unit.read_bytes()
            if self.fail_old_start and not candidate:
                return subprocess.CompletedProcess(argv, 1, "", "old start failed")
            if candidate and self.start_interrupt is not None:
                self.active = True
                raise self.start_interrupt
            self.active = True
            self._candidate_started = candidate
            if candidate:
                self._preexec_remaining = self.preexec_probes
            self._candidate_ever_started = self._candidate_ever_started or candidate
            if candidate and self.candidate_unit_drift_on_start == "bytes":
                self.live_unit.write_bytes(self.live_unit.read_bytes() + b"# drift\n")
            elif candidate and self.candidate_unit_drift_on_start == "mode":
                self.live_unit.chmod(0o600)
            if candidate and self.materialize_bytecode_on_start:
                assert self.candidate_release is not None
                environment = os.environ.copy()
                environment.pop("PYTHONDONTWRITEBYTECODE", None)
                environment["PYTHONPATH"] = str(self.candidate_release)
                if b"Environment=PYTHONDONTWRITEBYTECODE=1" in self.live_unit.read_bytes():
                    environment["PYTHONDONTWRITEBYTECODE"] = "1"
                subprocess.run(
                    (sys.executable, "-c", "import codex_telegram"),
                    cwd=self.candidate_release,
                    env=environment,
                    check=True,
                    capture_output=True,
                )
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv == (
            "systemctl", "--user", "show", "codex-telegram-poller.service",
            "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
            "-p", "ControlGroup", "-p", "ActiveEnterTimestamp",
        ):
            failed = self._candidate_started and self.candidate_health_failure
            active = self.active and not failed
            stdout = (
                f"ActiveState={'active' if active else ('failed' if failed else 'inactive')}\n"
                f"SubState={'running' if active else ('failed' if failed else 'dead')}\n"
                f"MainPID={4242 if active else 0}\n"
                "ControlGroup=/user.slice/user-1003.slice/user@1003.service/app.slice/"
                "codex-telegram-poller.service\n"
                "ActiveEnterTimestamp=Sun 2026-11-23 12:00:00 UTC\n"
            )
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        if argv == ("ps", "-u", "codex", "-o", "pid=,ppid=,args="):
            if self.process_override is not None:
                return subprocess.CompletedProcess(argv, 0, self.process_override, "")
            if not self.active or (self._candidate_started and self.candidate_health_failure):
                return subprocess.CompletedProcess(argv, 0, "", "")
            if self._candidate_started and self._preexec_remaining > 0:
                return subprocess.CompletedProcess(
                    argv, 0, "4242 1 " + " ".join(self._wrapper_argv()) + "\n", "",
                )
            if (
                not self._candidate_started
                and self._candidate_ever_started
                and self.rollback_old_process_override is not None
            ):
                return subprocess.CompletedProcess(
                    argv, 0, self.rollback_old_process_override, "",
                )
            if self._candidate_started:
                args = "/usr/bin/python3 /home/codex/.local/lib/codex-telegram/current/run_poller.py"
            else:
                args = "/usr/bin/python3 /home/codex/codex-telegram/run_poller.py"
            return subprocess.CompletedProcess(argv, 0, f"4242 1 {args}\n", "")
        if argv == (
            "journalctl", "--user", "-u", "codex-telegram-poller.service",
            "--since", "Sun 2026-11-23 12:00:00 UTC", "-o", "cat", "-n", "200", "--no-pager",
        ):
            conflict = (
                (self._candidate_started and self.conflict)
                or (not self._candidate_ever_started and self.preflight_conflict)
                or (
                    not self._candidate_started
                    and self._candidate_ever_started
                    and self.old_conflict_after_rollback
                )
            )
            text = "409 Conflict — another getUpdates poller holds the token\n" if conflict else "healthy\n"
            return subprocess.CompletedProcess(argv, 0, text, "")
        raise AssertionError(f"unexpected argv: {argv!r}")

    def main_pid_argv(self, pid: int, *, max_bytes: int):
        assert pid == 4242
        assert max_bytes > 0
        self.events.append(("proc-cmdline", str(pid), str(max_bytes)))
        if self.main_pid_argv_override is not None:
            return self.main_pid_argv_override
        if self._candidate_started and self._preexec_remaining > 0:
            self._preexec_remaining -= 1
            return self._wrapper_argv()
        if self._candidate_started:
            assert self.candidate_argv is not None
            return self.candidate_argv
        return ("/usr/bin/python3", "/home/codex/codex-telegram/run_poller.py")


def _rig(tmp_path: Path, handover, **runtime_options):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    root = tmp_path / "root"
    binding = bridge.binding_from_manifest(manifest, "codex", root=root)
    live_unit = binding.account_home / ".config/systemd/user" / binding.codex_receiver_unit
    live_unit.parent.mkdir(parents=True, mode=0o700)
    live_unit.write_bytes(OLD_UNIT)
    live_unit.chmod(0o644)
    candidate = handover.staged_unit_path(binding)
    candidate.parent.mkdir(parents=True, mode=0o700)
    candidate.parent.chmod(0o700)
    candidate_bytes = bridge.render_unit(binding).encode()
    candidate.write_bytes(candidate_bytes)
    candidate.chmod(0o644)
    release = binding.release_root / "releases" / binding.source.revision
    release.mkdir(parents=True, mode=0o755)
    for relative in binding.source.paths:
        path = release / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(subprocess.run(
            (
                "git", "-C", str(REPO_ROOT), "show",
                f"{binding.source.revision}:{binding.source.object_path(relative)}",
            ),
            check=True, capture_output=True,
        ).stdout)
    binding.current_release.parent.mkdir(parents=True, exist_ok=True)
    binding.current_release.symlink_to(release)
    head = subprocess.run(
        ("git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"),
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    stage = {
        "schema": "pantheon-codex-telegram-codex-only-stage/v1",
        "receipt_id": "a" * 32,
        "persona": "codex",
        "account": "codex",
        "topology": "codex-only",
        "ok": True,
        "created_at": "2026-11-23T11:30:00Z",
        "source_revision": binding.source.revision,
        "file_sha256": dict(binding.source.sha256),
        "source_manifest_sha256": _sha(_canonical(dict(binding.source.sha256))),
        "current_release": str(release),
        "staged_unit_path": str(candidate),
        "staged_unit_sha256": _sha(candidate_bytes),
        "live_unit_target": str(live_unit),
        "unit_name": binding.codex_receiver_unit,
    }
    receipts = binding.state_dir / "receipts"
    stage_path = receipts / "stage.json"
    _write_json(stage_path, stage)
    d15 = {
        "schema": "pantheon-codex-telegram-poller-d15-acceptance/v1",
        "acceptance_id": "b" * 32,
        "ticket": "T-6532",
        "decision": "accepted",
        "reviewer": "recovery",
        "persona": "codex",
        "account": "codex",
        "reviewed_pantheon_sha": head,
        "source_revision": binding.source.revision,
        "stage_receipt_sha256": _sha(stage_path.read_bytes()),
        "unit_name": binding.codex_receiver_unit,
        "unit_sha256": _sha(candidate_bytes),
        "issued_at": "2026-11-23T11:45:00Z",
        "expires_at": "2026-11-23T13:00:00Z",
    }
    d15_path = receipts / "d15.json"
    _write_json(d15_path, d15)
    runtime = FakeRuntime(live_unit, **runtime_options)
    runtime.candidate_release = release
    runtime.candidate_argv = (
        "/usr/bin/python3", str(binding.current_release / "run_poller.py"),
    )
    return {
        "root": root,
        "binding": binding,
        "live": live_unit,
        "candidate": candidate,
        "candidate_bytes": candidate_bytes,
        "head": head,
        "stage": stage_path,
        "d15": d15_path,
        "runtime": runtime,
    }


def _execute_args(rig):
    return [
        "--execute", "--reviewed-sha", rig["head"],
        "--stage-receipt", str(rig["stage"]),
        "--d15-receipt", str(rig["d15"]),
    ]


def _run_execute(handover, rig, capsys):
    code = handover.main(
        _execute_args(rig), manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def _external_evidence(rig, pending: dict) -> tuple[Path, Path]:
    evidence_dir = Path(pending["transaction_dir"]) / "external-evidence"
    common = {
        "transaction_id": pending["transaction_id"],
        "nonce": pending["acceptance_nonce"],
        "persona": "codex",
        "account": "codex",
        "unit_name": rig["binding"].codex_receiver_unit,
        "source_revision": rig["binding"].source.revision,
        "reviewed_pantheon_sha": rig["head"],
    }
    roundtrip = {
        **common,
        "schema": "pantheon-codex-telegram-poller-roundtrip/v1",
        "evidence_id": "c" * 32,
        "label": f'T-6532:{pending["transaction_id"]}:{pending["acceptance_nonce"]}',
        "matching_updates": 1,
        "message_id": 6532,
        "delivery_tool": "reply",
        "result": "success",
        "observed_at": "2026-11-23T12:00:10Z",
    }
    health = {
        **common,
        "schema": "pantheon-codex-telegram-poller-verify-startup/v1",
        "evidence_id": "d" * 32,
        "command": [
            str(REPO_ROOT / "tools/verify_startup.sh"),
            "--agent", "codex", "--no-dewedge",
        ],
        "exit_code": 0,
        "result": "healthy",
        "observed_at": "2026-11-23T12:00:20Z",
    }
    roundtrip_path = evidence_dir / "roundtrip.json"
    health_path = evidence_dir / "health.json"
    _write_json(roundtrip_path, roundtrip)
    _write_json(health_path, health)
    return roundtrip_path, health_path


def _run_finalize(handover, rig, pending: dict, roundtrip: Path, health: Path, capsys):
    code = handover.main(
        [
            "--execute", "--action", "finalize",
            "--pending-receipt", pending["receipt_path"],
            "--roundtrip-receipt", str(roundtrip),
            "--health-receipt", str(health),
        ],
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    return code, json.loads(capsys.readouterr().out)


def _nonexact_candidate_argv(rig, fault: str) -> tuple[str, ...]:
    entrypoint = str(rig["binding"].current_release / "run_poller.py")
    if fault == "wrapper":
        return ("/usr/bin/env", "/usr/bin/python3", entrypoint)
    if fault == "extra":
        return ("/usr/bin/python3", entrypoint, "--debug")
    return ("/usr/bin/python3", entrypoint + "-substring-only")


def _process_cli_worker(
    *,
    action: str,
    root: str,
    live: str,
    pending: str,
    roundtrip: str,
    health: str,
    result: str,
    pause_marker: str = "",
    release_marker: str = "",
) -> None:
    """Separate-process CLI driver used to prove terminal-state serialization."""

    handover = _module()
    runtime = FakeRuntime(Path(live))
    runtime._candidate_started = True
    runtime._candidate_ever_started = True
    if pause_marker:
        original_prove = handover._prove_candidate

        def prove_then_pause(fake_runtime, binding):
            original_prove(fake_runtime, binding)
            Path(pause_marker).write_text("candidate-proved\n", encoding="utf-8")
            deadline = time.monotonic() + 15
            while not Path(release_marker).exists():
                if time.monotonic() >= deadline:
                    raise AssertionError("race release marker was not written")
                time.sleep(0.01)

        handover._prove_candidate = prove_then_pause
    if action == "finalize":
        argv = [
            "--execute", "--action", "finalize",
            "--pending-receipt", pending,
            "--roundtrip-receipt", roundtrip,
            "--health-receipt", health,
        ]
    else:
        argv = [
            "--execute", "--action", "rollback-pending",
            "--pending-receipt", pending,
        ]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = handover.main(
            argv, manifest_path=INSTANCE, repo_root=REPO_ROOT,
            filesystem_root=Path(root), runtime_factory=lambda: runtime,
        )
    Path(result).write_bytes(_canonical({
        "code": code,
        "payload": json.loads(output.getvalue()),
    }) + b"\n")


def _handover_process_worker(
    *, root: str, live: str, reviewed_sha: str, stage: str, d15: str,
    result: str, pause_marker: str = "", release_marker: str = "",
) -> None:
    """Separate-process initial-handover driver for the lifecycle-lock race."""

    handover = _module()
    runtime = FakeRuntime(Path(live))
    if pause_marker:
        original_backup = handover._backup_unit

        def backup_then_pause(candidate_live, transaction_dir, fake_runtime):
            receipt = original_backup(candidate_live, transaction_dir, fake_runtime)
            Path(pause_marker).write_text("backup-complete\n", encoding="utf-8")
            deadline = time.monotonic() + 15
            while not Path(release_marker).exists():
                if time.monotonic() >= deadline:
                    raise AssertionError("handover race release marker was not written")
                time.sleep(0.01)
            return receipt

        handover._backup_unit = backup_then_pause
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = handover.main(
            [
                "--execute", "--reviewed-sha", reviewed_sha,
                "--stage-receipt", stage, "--d15-receipt", d15,
            ],
            manifest_path=INSTANCE, repo_root=REPO_ROOT,
            filesystem_root=Path(root), runtime_factory=lambda: runtime,
        )
    Path(result).write_bytes(_canonical({
        "code": code,
        "payload": json.loads(output.getvalue()),
    }) + b"\n")


def _retirement_process_worker(
    *, action: str, root: str, live: str, receipt: str, result: str,
    pause_marker: str = "", release_marker: str = "",
) -> None:
    """Separate-process retirement driver for lifecycle serialization."""

    handover = _module()
    runtime = FakeRuntime(Path(live))
    runtime._candidate_started = True
    runtime._candidate_ever_started = True
    if pause_marker:
        original_write = handover._write_json

        def write_then_pause(path, payload):
            if Path(path).parent.name == "retirements" and Path(path).name != "restore.json":
                Path(pause_marker).write_text("retirement-renamed\n", encoding="utf-8")
                deadline = time.monotonic() + 15
                while not Path(release_marker).exists():
                    if time.monotonic() >= deadline:
                        raise AssertionError("retirement race release marker was not written")
                    time.sleep(0.01)
            return original_write(path, payload)

        handover._write_json = write_then_pause
    if action == "retire":
        argv = ["--execute", "--action", "retire", "--handover-receipt", receipt]
    else:
        argv = [
            "--execute", "--action", "restore-retirement",
            "--retirement-receipt", receipt,
        ]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = handover.main(
            argv, manifest_path=INSTANCE, repo_root=REPO_ROOT,
            filesystem_root=Path(root), runtime_factory=lambda: runtime,
        )
    Path(result).write_bytes(_canonical({
        "code": code,
        "payload": json.loads(output.getvalue()),
    }) + b"\n")


def _lifecycle_lock_holder(*, root: str, acquired: str, release: str) -> None:
    handover = _module()
    binding = handover._binding(INSTANCE, Path(root))
    with handover._lifecycle_lock(binding, os.getuid()):
        Path(acquired).write_text("locked\n", encoding="utf-8")
        deadline = time.monotonic() + 15
        while not Path(release).exists():
            if time.monotonic() >= deadline:
                raise AssertionError("lifecycle lock release marker was not written")
            time.sleep(0.01)


def _blocked_clock_process_worker(
    *, action: str, root: str, live: str, result: str, advanced: str,
    lock_attempt: str, clock_observed: str, expired_stamp: str,
    reviewed_sha: str = "", stage: str = "", d15: str = "",
    pending: str = "", roundtrip: str = "", health: str = "",
) -> None:
    """Action process whose clock advances only while lifecycle-lock-blocked."""

    handover = _module()
    expired = datetime.fromisoformat(expired_stamp)

    class ControlledClockRuntime(FakeRuntime):
        def now(self):
            observed = expired if Path(advanced).exists() else NOW
            with Path(clock_observed).open("a", encoding="utf-8") as handle:
                handle.write(observed.isoformat() + "\n")
            return observed

    runtime = ControlledClockRuntime(Path(live))
    if action == "finalize":
        runtime._candidate_started = True
        runtime._candidate_ever_started = True
    original_lock = handover._lifecycle_lock

    @contextlib.contextmanager
    def observed_lock(binding, uid):
        Path(lock_attempt).write_text("attempted\n", encoding="utf-8")
        with original_lock(binding, uid):
            yield

    handover._lifecycle_lock = observed_lock
    if action == "handover":
        argv = [
            "--execute", "--reviewed-sha", reviewed_sha,
            "--stage-receipt", stage, "--d15-receipt", d15,
        ]
    else:
        argv = [
            "--execute", "--action", "finalize",
            "--pending-receipt", pending,
            "--roundtrip-receipt", roundtrip,
            "--health-receipt", health,
        ]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = handover.main(
            argv, manifest_path=INSTANCE, repo_root=REPO_ROOT,
            filesystem_root=Path(root), runtime_factory=lambda: runtime,
        )
    Path(result).write_bytes(_canonical({
        "code": code,
        "payload": json.loads(output.getvalue()),
    }) + b"\n")


def _terminal_process_race(tmp_path: Path, capsys, opponent: str) -> list[dict]:
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    race = tmp_path / "race"
    race.mkdir()
    pause_marker = race / "finalizer-paused"
    release_marker = race / "release-finalizer"
    first_result = race / "first.json"
    second_result = race / "second.json"
    common = {
        "root": str(rig["root"]),
        "live": str(rig["live"]),
        "pending": pending["receipt_path"],
        "roundtrip": str(roundtrip),
        "health": str(health),
    }
    context = multiprocessing.get_context("fork")
    first = context.Process(
        target=_process_cli_worker,
        kwargs={
            **common,
            "action": "finalize",
            "result": str(first_result),
            "pause_marker": str(pause_marker),
            "release_marker": str(release_marker),
        },
    )
    first.start()
    deadline = time.monotonic() + 10
    while not pause_marker.exists():
        assert first.is_alive(), "paused finalizer exited before race point"
        assert time.monotonic() < deadline, "paused finalizer never reached race point"
        time.sleep(0.01)
    second = context.Process(
        target=_process_cli_worker,
        kwargs={
            **common,
            "action": opponent,
            "result": str(second_result),
        },
    )
    second.start()
    # Without a transaction lock the opponent completes while the first writer is
    # paused; with the lock it remains blocked. Release either way, then judge only
    # the externally observable terminal outcomes.
    second.join(timeout=2)
    release_marker.write_text("release\n", encoding="utf-8")
    first.join(timeout=15)
    second.join(timeout=15)
    assert not first.is_alive() and not second.is_alive()
    assert first.exitcode == 0 and second.exitcode == 0
    return [json.loads(first_result.read_text()), json.loads(second_result.read_text())]


def test_default_plan_is_strictly_read_only(capsys):
    """The no-argument surface must not even construct a live-operation backend."""

    handover = _module()
    runtime_factory_calls: list[str] = []

    def forbidden_runtime_factory():
        runtime_factory_calls.append("constructed")
        raise AssertionError("default plan constructed a mutating/private runtime")

    code = handover.main(
        [],
        manifest_path=INSTANCE,
        repo_root=REPO_ROOT,
        runtime_factory=forbidden_runtime_factory,
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert code == 0
    assert captured.err == ""
    assert runtime_factory_calls == []
    assert payload["schema"] == "pantheon-codex-telegram-poller-handover-plan/v1"
    assert payload["mode"] == "read-only-plan"
    assert payload["persona"] == payload["account"] == "codex"
    assert payload["source_revision"]
    assert payload["candidate_unit"]["sha256"]
    assert payload["candidate_unit"]["target"].endswith(
        "/.config/systemd/user/codex-telegram-poller.service"
    )
    assert payload["transaction"] == [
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
    ]
    assert len(captured.out.encode("utf-8")) <= 65536


def test_direct_repo_root_cli_emits_read_only_plan_without_mutation(tmp_path):
    script = REPO_ROOT / "tools/codex_telegram_poller_handover.py"
    isolated = tmp_path / "isolated-environment"
    isolated.mkdir()
    environment = os.environ.copy()
    environment.update({
        "HOME": str(isolated / "home"),
        "XDG_CACHE_HOME": str(isolated / "cache"),
        "XDG_CONFIG_HOME": str(isolated / "config"),
        "XDG_STATE_HOME": str(isolated / "state"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })

    def repo_status():
        return subprocess.run(
            ("git", "status", "--porcelain=v1", "--untracked-files=all"),
            cwd=REPO_ROOT, check=True, capture_output=True, text=True,
        ).stdout

    before_status = repo_status()
    before_isolated = sorted(path.relative_to(isolated) for path in isolated.rglob("*"))
    result = subprocess.run(
        ("python3", str(script)), cwd=REPO_ROOT, env=environment,
        check=False, capture_output=True, text=True,
    )
    after_status = repo_status()
    after_isolated = sorted(path.relative_to(isolated) for path in isolated.rglob("*"))

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema"] == "pantheon-codex-telegram-poller-handover-plan/v1"
    assert payload["mode"] == "read-only-plan"
    assert payload["persona"] == payload["account"] == "codex"
    assert after_status == before_status
    assert after_isolated == before_isolated


def test_execute_refuses_wrong_account_before_any_mutation(tmp_path, capsys):
    handover = _module()
    runtime = FakeRuntime(tmp_path / "unit", account="not-codex")
    code = handover.main(
        ["--execute", "--reviewed-sha", "a" * 40,
         "--stage-receipt", str(tmp_path / "missing-stage"),
         "--d15-receipt", str(tmp_path / "missing-d15")],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=tmp_path,
        runtime_factory=lambda: runtime,
    )
    payload = json.loads(capsys.readouterr().out)
    assert code != 0
    assert payload["code"] == "wrong-account"
    assert payload["success"] is False
    assert runtime.events == []


def test_execute_refuses_missing_stale_or_mismatched_receipts_before_stop(tmp_path, capsys):
    handover = _module()
    cases = []

    missing = _rig(tmp_path / "missing", handover)
    missing["stage"].unlink()
    cases.append(missing)

    stale = _rig(tmp_path / "stale", handover)
    payload = json.loads(stale["stage"].read_text())
    payload["created_at"] = "2026-11-20T00:00:00Z"
    _write_json(stale["stage"], payload)
    cases.append(stale)

    mismatch = _rig(tmp_path / "mismatch", handover)
    payload = json.loads(mismatch["d15"].read_text())
    payload["source_revision"] = "0" * 40
    _write_json(mismatch["d15"], payload)
    cases.append(mismatch)

    for rig in cases:
        code, result = _run_execute(handover, rig, capsys)
        assert code != 0 and result["success"] is False
        assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events


@pytest.mark.parametrize("fault", ["d15-reviewer", "message-id", "delivery-tool"])
def test_d15_requires_recovery_and_roundtrip_requires_reply_message(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    if fault == "d15-reviewer":
        d15 = json.loads(rig["d15"].read_text())
        d15["reviewer"] = "artisan"
        _write_json(rig["d15"], d15)
        code, rejected = _run_execute(handover, rig, capsys)
        assert code != 0
        assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events
    else:
        code, pending = _run_execute(handover, rig, capsys)
        assert code == 0
        roundtrip, health = _external_evidence(rig, pending)
        evidence = json.loads(roundtrip.read_text())
        if fault == "message-id":
            evidence["message_id"] = 0
        else:
            evidence["delivery_tool"] = "send"
        _write_json(roundtrip, evidence)
        code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
        assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"


@pytest.mark.parametrize("fault", ["unknown-execstart", "existing-conflict"])
def test_preflight_refuses_unknown_execstart_or_existing_conflict_before_stop(
    tmp_path, capsys, fault,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    if fault == "unknown-execstart":
        rig["live"].write_bytes(OLD_UNIT.replace(
            b"/home/codex/codex-telegram/run_poller.py",
            b"/home/codex/other/run_poller.py",
        ))
    else:
        rig["runtime"].preflight_conflict = True
    code, rejected = _run_execute(handover, rig, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events


def test_preflight_accepts_exact_legacy_percent_h_with_expanded_runtime_owner(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["live"].write_bytes(OLD_UNIT_PERCENT_H)

    code, pending = _run_execute(handover, rig, capsys)

    assert code == 0
    assert pending["outcome"] == "pending-external-acceptance"
    assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") in rig["runtime"].events


@pytest.mark.parametrize(
    "execstart",
    [
        "/usr/bin/python3 %u/codex-telegram/run_poller.py",
        "/usr/bin/python3 %H/codex-telegram/run_poller.py",
        "/usr/bin/python3 $HOME/codex-telegram/run_poller.py",
        "/usr/bin/python3 %h/codex-telegram/other.py",
        "/usr/bin/python3 %h/../codex-telegram/run_poller.py",
        "/usr/bin/python3 /home/codex/other/run_poller.py",
    ],
)
def test_preflight_rejects_other_legacy_specifiers_and_paths_before_stop(
    tmp_path, capsys, execstart,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["live"].write_bytes(OLD_UNIT.replace(
        b"/usr/bin/python3 /home/codex/codex-telegram/run_poller.py",
        execstart.encode(),
    ))

    code, rejected = _run_execute(handover, rig, capsys)

    assert code != 0
    assert rejected["code"] == "old-unit"
    assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events


def test_percent_h_unit_still_requires_exact_expanded_runtime_owner(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["live"].write_bytes(OLD_UNIT_PERCENT_H)
    rig["runtime"].process_override = (
        "4242 1 /usr/bin/python3 /home/codex/other/run_poller.py\n"
    )

    code, rejected = _run_execute(handover, rig, capsys)

    assert code != 0
    assert rejected["code"] == "poller-owner-conflict"
    assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events


def test_handover_stops_old_and_proves_absence_before_install_or_start(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, receipt = _run_execute(handover, rig, capsys)
    assert code == 0 and receipt["outcome"] == "pending-external-acceptance"
    assert receipt["rollback_available"] is True
    events = rig["runtime"].events
    stop = events.index(("systemctl", "--user", "stop", "codex-telegram-poller.service"))
    absence = events.index(("prove-absence",))
    install = events.index(("atomic-install",))
    start = events.index(("systemctl", "--user", "start", "codex-telegram-poller.service"))
    assert stop < absence < install < start
    assert events == [
        ("preflight",),
        ("systemctl", "--user", "show", "codex-telegram-poller.service", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "ControlGroup", "-p", "ActiveEnterTimestamp"),
        ("ps", "-u", "codex", "-o", "pid=,ppid=,args="),
        ("journalctl", "--user", "-u", "codex-telegram-poller.service", "--since", "Sun 2026-11-23 12:00:00 UTC", "-o", "cat", "-n", "200", "--no-pager"),
        ("backup",),
        ("systemctl", "--user", "stop", "codex-telegram-poller.service"),
        ("systemctl", "--user", "show", "codex-telegram-poller.service", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "ControlGroup", "-p", "ActiveEnterTimestamp"),
        ("ps", "-u", "codex", "-o", "pid=,ppid=,args="),
        ("prove-absence",),
        ("atomic-install",),
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "reset-failed", "codex-telegram-poller.service"),
        ("systemctl", "--user", "start", "codex-telegram-poller.service"),
        ("systemctl", "--user", "show", "codex-telegram-poller.service", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "ControlGroup", "-p", "ActiveEnterTimestamp"),
        ("ps", "-u", "codex", "-o", "pid=,ppid=,args="),
        ("proc-cmdline", "4242", str(handover.MAX_CMDLINE_BYTES)),
        ("journalctl", "--user", "-u", "codex-telegram-poller.service", "--since", "Sun 2026-11-23 12:00:00 UTC", "-o", "cat", "-n", "200", "--no-pager"),
        ("prove-candidate",),
        ("write-pending-receipt",),
    ]
    assert rig["live"].read_bytes() == rig["candidate_bytes"]


def test_candidate_start_rollback_and_repreflight_preserve_exact_release_path_set(
    tmp_path, capsys,
):
    handover = _module()
    rig = _rig(tmp_path, handover, materialize_bytecode_on_start=True)
    release = rig["binding"].release_root / "releases" / rig["binding"].source.revision
    expected_paths = set(rig["binding"].source.paths)

    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    assert {
        path.relative_to(release).as_posix()
        for path in release.rglob("*")
        if path.is_file()
    } == expected_paths

    rollback_code = handover.main(
        [
            "--execute", "--action", "rollback-pending",
            "--pending-receipt", pending["receipt_path"],
        ],
        manifest_path=INSTANCE,
        repo_root=REPO_ROOT,
        filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    rolled_back = json.loads(capsys.readouterr().out)
    assert rollback_code == 0, rolled_back
    assert rolled_back["rollback"]["ok"] is True
    assert handover.verify_pinned_current(rig["binding"])["source_revision"] == (
        rig["binding"].source.revision
    )
    retry_code, retry_pending = _run_execute(handover, rig, capsys)
    assert retry_code == 0, retry_pending
    assert retry_pending["outcome"] == "pending-external-acceptance"
    assert {
        path.relative_to(release).as_posix()
        for path in release.rglob("*")
        if path.is_file()
    } == expected_paths


def test_successful_candidate_is_pending_until_external_evidence_finalizes(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    assert pending["outcome"] == "pending-external-acceptance"
    assert pending.get("outcome") != "accepted"
    assert pending["candidate_started_at"] == "2026-11-23T12:00:00Z"
    assert Path(pending["backup_path"]).is_file()

    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    assert accepted["outcome"] == "accepted"
    assert accepted["transaction_id"] == pending["transaction_id"]
    assert accepted["roundtrip_evidence_sha256"] == _sha(roundtrip.read_bytes())
    assert accepted["verify_startup_evidence_sha256"] == _sha(health.read_bytes())

    code, replay = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert replay["code"] == "external-evidence-replayed"
    assert replay.get("outcome") != "accepted"


def test_candidate_started_at_is_captured_after_candidate_health(tmp_path, capsys):
    handover = _module()
    started = NOW + timedelta(seconds=5)
    rig = _rig(tmp_path, handover, now_values=[NOW, started])
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    assert pending["candidate_started_at"] == "2026-11-23T12:00:05Z"


@pytest.mark.parametrize("fault", ["missing", "stale", "mismatched", "duplicate"])
def test_finalize_refuses_missing_stale_mismatched_or_duplicate_roundtrip(
    tmp_path, capsys, fault,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    if fault == "missing":
        roundtrip.unlink()
    else:
        payload = json.loads(roundtrip.read_text())
        if fault == "stale":
            payload["observed_at"] = "2026-11-23T11:59:59Z"
        elif fault == "mismatched":
            payload["nonce"] = "e" * 32
        else:
            payload["matching_updates"] = 2
        _write_json(roundtrip, payload)

    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"
    assert rig["runtime"].active is True
    assert Path(pending["backup_path"]).is_file()


@pytest.mark.parametrize("fault", ["stale", "failed", "mismatched"])
def test_finalize_refuses_failed_stale_or_mismatched_verify_startup(
    tmp_path, capsys, fault,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    payload = json.loads(health.read_text())
    if fault == "stale":
        payload["observed_at"] = "2026-11-23T11:59:59Z"
    elif fault == "failed":
        payload["exit_code"] = 1
        payload["result"] = "failed"
    else:
        payload["source_revision"] = "0" * 40
    _write_json(health, payload)

    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"
    assert rig["runtime"].active is True
    assert Path(pending["backup_path"]).is_file()


@pytest.mark.parametrize("drift", ["bytes", "mode"])
def test_finalize_rejects_live_candidate_unit_drift(tmp_path, capsys, drift):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    if drift == "bytes":
        rig["live"].write_bytes(rig["live"].read_bytes() + b"# drift\n")
    else:
        rig["live"].chmod(0o600)
    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"
    assert not (Path(pending["transaction_dir"]) / "handover.json").exists()


@pytest.mark.parametrize("fault", ["wrapper", "extra", "substring"])
def test_finalize_rejects_nonexact_main_pid_argv(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    rig["runtime"].main_pid_argv_override = _nonexact_candidate_argv(rig, fault)
    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"
    assert not (Path(pending["transaction_dir"]) / "handover.json").exists()


def test_candidate_unit_owner_metadata_is_bound_into_pending_and_accepted(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    live_info = os.lstat(rig["live"])
    assert pending["candidate_unit"] == {
        "sha256": _sha(rig["candidate_bytes"]),
        "mode": 0o644,
        "uid": live_info.st_uid,
        "gid": live_info.st_gid,
    }
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    assert accepted["candidate_unit"] == pending["candidate_unit"]


def test_pending_external_acceptance_retains_explicit_rollback(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0 and pending["outcome"] == "pending-external-acceptance"
    code = handover.main(
        [
            "--execute", "--action", "rollback-pending",
            "--pending-receipt", pending["receipt_path"],
        ],
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    rolled_back = json.loads(capsys.readouterr().out)
    assert code == 0
    assert rolled_back["outcome"] == "rolled-back"
    assert rolled_back["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT


def test_pending_rollback_is_terminal_for_finalize_and_single_use(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    rollback_args = [
        "--execute", "--action", "rollback-pending",
        "--pending-receipt", pending["receipt_path"],
    ]
    code = handover.main(
        rollback_args, manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    assert code == 0
    capsys.readouterr()

    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["code"] == "transaction-terminal"
    assert rejected.get("outcome") != "accepted"

    code = handover.main(
        rollback_args, manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    second = json.loads(capsys.readouterr().out)
    assert code != 0
    assert second["code"] == "transaction-terminal"


def test_expired_pending_finalize_refuses_but_rollback_succeeds_once(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    expired = NOW + handover.MAX_EXTERNAL_AGE + timedelta(seconds=1)

    rig["runtime"].now_values = [expired]
    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["code"] == "stale-receipt"
    assert rejected.get("outcome") != "accepted"

    rollback_args = [
        "--execute", "--action", "rollback-pending",
        "--pending-receipt", pending["receipt_path"],
    ]
    rig["runtime"].now_values = [expired]
    code = handover.main(
        rollback_args, manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    rolled_back = json.loads(capsys.readouterr().out)
    assert code == 0
    assert rolled_back["outcome"] == "rolled-back"
    assert rolled_back["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT

    rig["runtime"].now_values = [expired]
    code = handover.main(
        rollback_args, manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    second = json.loads(capsys.readouterr().out)
    assert code != 0
    assert second["code"] == "transaction-terminal"


def test_concurrent_finalize_vs_rollback_has_exactly_one_terminal_winner(tmp_path, capsys):
    results = _terminal_process_race(tmp_path, capsys, "rollback-pending")
    assert sorted(item["code"] for item in results) == [0, 1]
    winners = [
        item["payload"]["outcome"]
        for item in results
        if item["code"] == 0
    ]
    assert winners == ["accepted"]
    assert sum(
        item["payload"].get("outcome") in {"accepted", "rolled-back"}
        for item in results
    ) == 1


def test_lifecycle_lock_allows_only_one_cross_process_initial_handover(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    race = tmp_path / "race"
    race.mkdir()
    pause_marker = race / "first-backed-up"
    release_marker = race / "release-first"
    first_result = race / "first.json"
    second_result = race / "second.json"
    common = {
        "root": str(rig["root"]),
        "live": str(rig["live"]),
        "reviewed_sha": rig["head"],
        "stage": str(rig["stage"]),
        "d15": str(rig["d15"]),
    }
    context = multiprocessing.get_context("fork")
    first = context.Process(
        target=_handover_process_worker,
        kwargs={
            **common, "result": str(first_result),
            "pause_marker": str(pause_marker),
            "release_marker": str(release_marker),
        },
    )
    first.start()
    deadline = time.monotonic() + 10
    while not pause_marker.exists():
        assert first.is_alive(), "first handover exited before lifecycle race point"
        assert time.monotonic() < deadline, "first handover never reached lifecycle race point"
        time.sleep(0.01)
    second = context.Process(
        target=_handover_process_worker,
        kwargs={**common, "result": str(second_result)},
    )
    second.start()
    second.join(timeout=2)
    release_marker.write_text("release\n", encoding="utf-8")
    first.join(timeout=15)
    second.join(timeout=15)
    assert not first.is_alive() and not second.is_alive()
    assert first.exitcode == 0 and second.exitcode == 0
    results = [json.loads(first_result.read_text()), json.loads(second_result.read_text())]
    assert sorted(item["code"] for item in results) == [0, 1]
    winners = [item["payload"] for item in results if item["code"] == 0]
    assert len(winners) == 1
    pending = winners[0]
    assert pending["outcome"] == "pending-external-acceptance"
    pending_paths = list((rig["binding"].state_dir / "transactions").glob("*/pending.json"))
    assert pending_paths == [Path(pending["receipt_path"])]
    assert all(
        item["payload"].get("outcome") != "pending-external-acceptance"
        for item in results if item["code"] != 0
    )

    rig["runtime"]._candidate_started = True
    rig["runtime"]._candidate_ever_started = True
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    assert accepted["outcome"] == "accepted"


def test_initial_handover_uses_fresh_time_after_waiting_for_lifecycle_lock(tmp_path):
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    race = tmp_path / "race"
    race.mkdir()
    acquired = race / "holder-acquired"
    release = race / "release-holder"
    advanced = race / "clock-advanced"
    lock_attempt = race / "worker-lock-attempt"
    clock_observed = race / "clock-observed"
    result = race / "result.json"
    expired = NOW + timedelta(hours=2, minutes=1)
    context = multiprocessing.get_context("fork")
    holder = context.Process(
        target=_lifecycle_lock_holder,
        kwargs={"root": str(rig["root"]), "acquired": str(acquired), "release": str(release)},
    )
    holder.start()
    deadline = time.monotonic() + 10
    while not acquired.exists():
        assert holder.is_alive(), "lifecycle holder exited before acquiring lock"
        assert time.monotonic() < deadline, "lifecycle holder did not acquire lock"
        time.sleep(0.01)
    worker = context.Process(
        target=_blocked_clock_process_worker,
        kwargs={
            "action": "handover", "root": str(rig["root"]), "live": str(rig["live"]),
            "result": str(result), "advanced": str(advanced),
            "lock_attempt": str(lock_attempt), "clock_observed": str(clock_observed),
            "expired_stamp": expired.isoformat(), "reviewed_sha": rig["head"],
            "stage": str(rig["stage"]), "d15": str(rig["d15"]),
        },
    )
    worker.start()
    deadline = time.monotonic() + 10
    while not lock_attempt.exists():
        assert worker.is_alive(), "handover worker exited before lock attempt"
        assert time.monotonic() < deadline, "handover worker did not attempt lifecycle lock"
        time.sleep(0.01)
    advanced.write_text("advanced\n", encoding="utf-8")
    release.write_text("release\n", encoding="utf-8")
    holder.join(timeout=15)
    worker.join(timeout=15)
    assert not holder.is_alive() and not worker.is_alive()
    assert holder.exitcode == 0 and worker.exitcode == 0
    observed = clock_observed.read_text(encoding="utf-8").splitlines()
    assert observed == [expired.isoformat()]
    outcome = json.loads(result.read_text())
    assert outcome["code"] == 1
    assert outcome["payload"]["code"] == "stale-receipt"
    assert rig["live"].read_bytes() == OLD_UNIT
    assert not list((rig["binding"].state_dir / "transactions").glob("*/pending.json"))


def test_finalize_uses_fresh_time_after_waiting_for_lifecycle_lock(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    race = tmp_path / "race"
    race.mkdir()
    acquired = race / "holder-acquired"
    release = race / "release-holder"
    advanced = race / "clock-advanced"
    lock_attempt = race / "worker-lock-attempt"
    clock_observed = race / "clock-observed"
    result = race / "result.json"
    expired = NOW + handover.MAX_EXTERNAL_AGE + timedelta(seconds=1)
    context = multiprocessing.get_context("fork")
    holder = context.Process(
        target=_lifecycle_lock_holder,
        kwargs={"root": str(rig["root"]), "acquired": str(acquired), "release": str(release)},
    )
    holder.start()
    deadline = time.monotonic() + 10
    while not acquired.exists():
        assert holder.is_alive(), "lifecycle holder exited before acquiring lock"
        assert time.monotonic() < deadline, "lifecycle holder did not acquire lock"
        time.sleep(0.01)
    worker = context.Process(
        target=_blocked_clock_process_worker,
        kwargs={
            "action": "finalize", "root": str(rig["root"]), "live": str(rig["live"]),
            "result": str(result), "advanced": str(advanced),
            "lock_attempt": str(lock_attempt), "clock_observed": str(clock_observed),
            "expired_stamp": expired.isoformat(), "pending": pending["receipt_path"],
            "roundtrip": str(roundtrip), "health": str(health),
        },
    )
    worker.start()
    deadline = time.monotonic() + 10
    while not lock_attempt.exists():
        assert worker.is_alive(), "finalize worker exited before lock attempt"
        assert time.monotonic() < deadline, "finalize worker did not attempt lifecycle lock"
        time.sleep(0.01)
    advanced.write_text("advanced\n", encoding="utf-8")
    release.write_text("release\n", encoding="utf-8")
    holder.join(timeout=15)
    worker.join(timeout=15)
    assert not holder.is_alive() and not worker.is_alive()
    assert holder.exitcode == 0 and worker.exitcode == 0
    observed = clock_observed.read_text(encoding="utf-8").splitlines()
    assert observed == [expired.isoformat()]
    outcome = json.loads(result.read_text())
    assert outcome["code"] == 1
    assert outcome["payload"]["code"] == "stale-receipt"
    assert not (Path(pending["transaction_dir"]) / "handover.json").exists()


def test_concurrent_duplicate_finalize_has_exactly_one_terminal_winner(tmp_path, capsys):
    results = _terminal_process_race(tmp_path, capsys, "finalize")
    assert sorted(item["code"] for item in results) == [0, 1]
    assert sum(
        item["payload"].get("outcome") == "accepted"
        for item in results
    ) == 1


@pytest.mark.parametrize("fault", ["candidate-down", "current-symlink-tamper"])
def test_finalize_reproves_candidate_and_pinned_current_before_acceptance(
    tmp_path, capsys, fault,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    if fault == "candidate-down":
        rig["runtime"].active = False
    else:
        rig["binding"].current_release.unlink()
        impostor = rig["binding"].release_root / "releases" / ("0" * 40)
        impostor.mkdir(parents=True)
        rig["binding"].current_release.symlink_to(impostor)

    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"


@pytest.mark.parametrize("fault", ["candidate-down", "current-symlink-tamper"])
def test_retirement_reproves_candidate_and_pinned_current(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    if fault == "candidate-down":
        rig["runtime"].active = False
    else:
        rig["binding"].current_release.unlink()
        impostor = rig["binding"].release_root / "releases" / ("0" * 40)
        impostor.mkdir(parents=True)
        rig["binding"].current_release.symlink_to(impostor)

    code = handover.main(
        [
            "--execute", "--action", "retire",
            "--handover-receipt", accepted["receipt_path"],
        ],
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    rejected = json.loads(capsys.readouterr().out)
    assert code != 0
    assert rejected["success"] is False
    assert source.is_dir()


@pytest.mark.parametrize("repository", ["wrong-head", "dirty", "untracked-importable"])
def test_retire_rechecks_reviewed_repository_before_source_mutation(
    tmp_path, capsys, repository,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    child = source / "keep.py"
    child.write_text("preserve me\n", encoding="utf-8")
    source_inode = source.stat().st_ino
    child_inode = child.stat().st_ino
    rig["runtime"].repo_evidence_override = {
        "head": "0" * 40 if repository == "wrong-head" else rig["head"],
        "tracked_clean": repository == "wrong-head",
        "fault": repository,
    }
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    rejected = json.loads(capsys.readouterr().out)
    retirement = (
        rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    )
    assert code != 0
    assert rejected["schema"] == "pantheon-codex-telegram-poller-refusal/v1"
    assert rejected["success"] is False and rejected["code"] == "reviewed-sha"
    assert source.is_dir() and source.stat().st_ino == source_inode
    assert child.is_file() and child.stat().st_ino == child_inode
    assert child.read_text() == "preserve me\n"
    assert not list(rig["binding"].account_home.glob("codex-telegram.quarantine-*"))
    assert not retirement.exists()


def test_handover_refuses_multiple_or_stale_poller_owners(tmp_path, capsys):
    handover = _module()
    samples = (
        (
            "4242 1 /usr/bin/python3 /home/codex/codex-telegram/run_poller.py\n"
            "4243 1 /usr/bin/python3 /home/codex/.local/lib/codex-telegram/current/run_poller.py\n"
        ),
        "4999 1 /usr/bin/python3 /home/codex/codex-telegram/run_poller.py\n",
    )
    for index, sample in enumerate(samples):
        rig = _rig(tmp_path / str(index), handover)
        rig["runtime"].process_override = sample
        code, payload = _run_execute(handover, rig, capsys)
        assert code != 0 and payload["code"] == "poller-owner-conflict"
        assert ("systemctl", "--user", "stop", "codex-telegram-poller.service") not in rig["runtime"].events


@pytest.mark.parametrize("failure", ["409", "health"])
def test_409_or_failed_health_rolls_back_exact_unit_and_old_service(tmp_path, capsys, failure):
    handover = _module()
    rig = _rig(tmp_path, handover)
    before = (rig["live"].read_bytes(), rig["live"].stat().st_mode & 0o777,
              rig["live"].stat().st_uid, rig["live"].stat().st_gid)
    rig["runtime"].conflict = failure == "409"
    rig["runtime"].candidate_health_failure = failure == "health"
    code, payload = _run_execute(handover, rig, capsys)
    after = (rig["live"].read_bytes(), rig["live"].stat().st_mode & 0o777,
             rig["live"].stat().st_uid, rig["live"].stat().st_gid)
    assert code != 0 and payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is True
    assert after == before
    assert ("atomic-restore",) in rig["runtime"].events
    assert rig["runtime"].events.count(
        ("systemctl", "--user", "start", "codex-telegram-poller.service")
    ) == 2


@pytest.mark.parametrize("drift", ["bytes", "mode"])
def test_initial_candidate_proof_rejects_live_unit_drift(tmp_path, capsys, drift):
    handover = _module()
    rig = _rig(tmp_path, handover, candidate_unit_drift_on_start=drift)
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0
    assert payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    assert rig["live"].stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("fault", ["wrapper", "extra", "substring"])
def test_initial_candidate_rejects_nonexact_main_pid_argv(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].main_pid_argv_override = _nonexact_candidate_argv(rig, fault)
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0
    assert payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT


def test_stop_after_effect_nonzero_rolls_back_exact_old_service(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    before = (
        rig["live"].read_bytes(),
        rig["live"].stat().st_mode & 0o777,
        rig["live"].stat().st_uid,
        rig["live"].stat().st_gid,
    )
    rig["runtime"].stop_after_effect_error = True
    code, payload = _run_execute(handover, rig, capsys)
    after = (
        rig["live"].read_bytes(),
        rig["live"].stat().st_mode & 0o777,
        rig["live"].stat().st_uid,
        rig["live"].stat().st_gid,
    )
    assert code != 0
    assert payload["schema"] == "pantheon-codex-telegram-poller-terminal-failure/v1"
    assert payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is True
    assert after == before
    assert rig["runtime"].active is True
    assert rig["runtime"]._candidate_started is False
    assert not rig["runtime"].old_conflict_after_rollback


def test_rollback_failure_is_typed_and_never_success(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].conflict = True
    rig["runtime"].fail_old_start = True
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0
    assert payload["schema"] == "pantheon-codex-telegram-poller-terminal-failure/v1"
    assert payload["success"] is False
    assert payload["primary_error"]
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is False
    assert payload["rollback"]["error"]
    assert payload.get("outcome") != "accepted"


def test_pending_receipt_write_failure_restores_exact_old_service(
    tmp_path, capsys, monkeypatch,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    before = (
        rig["live"].read_bytes(),
        rig["live"].stat().st_mode & 0o777,
        rig["live"].stat().st_uid,
        rig["live"].stat().st_gid,
    )
    original_write_json = handover._write_json

    def fail_pending(path, payload):
        if Path(path).name == "pending.json":
            raise OSError("injected pending receipt write failure")
        return original_write_json(path, payload)

    monkeypatch.setattr(handover, "_write_json", fail_pending)
    code, payload = _run_execute(handover, rig, capsys)
    after = (
        rig["live"].read_bytes(),
        rig["live"].stat().st_mode & 0o777,
        rig["live"].stat().st_uid,
        rig["live"].stat().st_gid,
    )

    assert code != 0
    assert payload["schema"] == "pantheon-codex-telegram-poller-terminal-failure/v1"
    assert payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is True
    assert after == before
    assert rig["runtime"].active is True
    assert rig["runtime"]._candidate_started is False
    transaction_dir = rig["binding"].state_dir / "transactions" / payload["transaction_id"]
    assert (transaction_dir / "terminal-failure.json").is_file()
    assert not (transaction_dir / "pending.json").exists()


@pytest.mark.parametrize("fault", ["wrong-old-argv", "old-409"])
def test_rollback_refuses_wrong_old_argv_or_old_conflict(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].conflict = True
    if fault == "wrong-old-argv":
        rig["runtime"].rollback_old_process_override = (
            "4242 1 /usr/bin/python3 /home/codex/.local/lib/"
            "codex-telegram/current/run_poller.py\n"
        )
    else:
        rig["runtime"].old_conflict_after_rollback = True
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0
    assert payload["success"] is False
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is False
    assert payload.get("outcome") != "accepted"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("transaction_dir", "/tmp/not-the-transaction"),
        ("receipt_path", "/tmp/not-pending.json"),
        ("backup.backup_path", "/tmp/not-unit.before"),
        ("backup.path", "/tmp/not-live-unit"),
    ],
)
def test_tampered_pending_transaction_paths_are_rejected(tmp_path, capsys, field, value):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    document = json.loads(Path(pending["receipt_path"]).read_text())
    if field.startswith("backup."):
        document["backup"][field.split(".", 1)[1]] = value
    else:
        document[field] = value
    _write_json(Path(pending["receipt_path"]), document)
    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"


def test_accepted_receipt_requires_fixed_transaction_path(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    alias = Path(accepted["receipt_path"]).with_name("accepted-copy.json")
    _write_json(alias, accepted)
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", str(alias)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    rejected = json.loads(capsys.readouterr().out)
    assert code != 0
    assert rejected["success"] is False
    assert source.is_dir()


@pytest.mark.parametrize("repository", ["wrong-sha", "dirty"])
def test_finalize_rechecks_reviewed_repository_state(tmp_path, capsys, repository):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    rig["runtime"].repo_evidence_override = {
        "head": "0" * 40 if repository == "wrong-sha" else rig["head"],
        "tracked_clean": repository != "dirty",
    }
    code, rejected = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code != 0
    assert rejected["success"] is False
    assert rejected.get("outcome") != "accepted"


def test_local_repository_evidence_accepts_clean_and_rejects_untracked_tools(tmp_path):
    handover = _module()
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(("git", "init", "-q", str(repository)), check=True)
    subprocess.run(
        ("git", "-C", str(repository), "config", "user.email", "test@example.invalid"),
        check=True,
    )
    subprocess.run(
        ("git", "-C", str(repository), "config", "user.name", "T-6532 Test"),
        check=True,
    )
    tools_dir = repository / "tools"
    tools_dir.mkdir()
    (tools_dir / "__init__.py").write_text("# reviewed\n", encoding="utf-8")
    subprocess.run(("git", "-C", str(repository), "add", "tools/__init__.py"), check=True)
    subprocess.run(
        ("git", "-C", str(repository), "-c", "commit.gpgsign=false", "commit", "-qm", "base"),
        check=True,
    )
    reviewed_sha = subprocess.run(
        ("git", "-C", str(repository), "rev-parse", "HEAD"),
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    runtime = handover.LocalRuntime()

    clean = runtime.repo_evidence(repository, reviewed_sha)
    assert clean["head"] == reviewed_sha
    assert clean["tracked_clean"] is True
    handover._verify_repository(runtime, repository, reviewed_sha)

    (tools_dir / "unreviewed_importable.py").write_text(
        "raise RuntimeError('unreviewed')\n", encoding="utf-8",
    )
    dirty = runtime.repo_evidence(repository, reviewed_sha)
    assert dirty["tracked_clean"] is False
    with pytest.raises(handover.HandoverError) as failure:
        handover._verify_repository(runtime, repository, reviewed_sha)
    assert failure.value.code == "reviewed-sha"


def test_local_runtime_reads_bounded_kernel_main_pid_argv():
    handover = _module()
    raw = Path(f"/proc/{os.getpid()}/cmdline").read_bytes()
    expected = tuple(part.decode("utf-8") for part in raw.split(b"\0") if part)
    runtime = handover.LocalRuntime()
    assert runtime.main_pid_argv(os.getpid(), max_bytes=len(raw) + 1) == expected
    with pytest.raises(handover.HandoverError) as failure:
        runtime.main_pid_argv(os.getpid(), max_bytes=max(1, len(raw) - 1))
    assert failure.value.code == "candidate-health"


def test_lifecycle_lock_serializes_finalize_before_retire(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    accepted_path = Path(pending["transaction_dir"]) / "handover.json"
    race = tmp_path / "race"
    race.mkdir()
    pause_marker = race / "finalizer-paused"
    release_marker = race / "release-finalizer"
    finalize_result = race / "finalize.json"
    retire_result = race / "retire.json"
    context = multiprocessing.get_context("fork")
    finalizer = context.Process(
        target=_process_cli_worker,
        kwargs={
            "action": "finalize", "root": str(rig["root"]),
            "live": str(rig["live"]), "pending": pending["receipt_path"],
            "roundtrip": str(roundtrip), "health": str(health),
            "result": str(finalize_result), "pause_marker": str(pause_marker),
            "release_marker": str(release_marker),
        },
    )
    finalizer.start()
    deadline = time.monotonic() + 10
    while not pause_marker.exists():
        assert finalizer.is_alive(), "finalizer exited before lifecycle race point"
        assert time.monotonic() < deadline, "finalizer never reached lifecycle race point"
        time.sleep(0.01)
    retire = context.Process(
        target=_retirement_process_worker,
        kwargs={
            "action": "retire", "root": str(rig["root"]),
            "live": str(rig["live"]), "receipt": str(accepted_path),
            "result": str(retire_result),
        },
    )
    retire.start()
    retire.join(timeout=2)
    release_marker.write_text("release\n", encoding="utf-8")
    finalizer.join(timeout=15)
    retire.join(timeout=15)
    assert not finalizer.is_alive() and not retire.is_alive()
    results = [json.loads(finalize_result.read_text()), json.loads(retire_result.read_text())]
    assert [item["code"] for item in results] == [0, 0]
    assert results[0]["payload"]["outcome"] == "accepted"
    assert results[1]["payload"]["success"] is True
    assert not source.exists()


def test_lifecycle_lock_serializes_retire_before_restore(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path / "rig", handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    retirement_receipt = (
        rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    )
    race = tmp_path / "race"
    race.mkdir()
    pause_marker = race / "retirement-paused"
    release_marker = race / "release-retirement"
    retire_result = race / "retire.json"
    restore_result = race / "restore.json"
    context = multiprocessing.get_context("fork")
    retire = context.Process(
        target=_retirement_process_worker,
        kwargs={
            "action": "retire", "root": str(rig["root"]),
            "live": str(rig["live"]), "receipt": accepted["receipt_path"],
            "result": str(retire_result), "pause_marker": str(pause_marker),
            "release_marker": str(release_marker),
        },
    )
    retire.start()
    deadline = time.monotonic() + 10
    while not pause_marker.exists():
        assert retire.is_alive(), "retirement exited before lifecycle race point"
        assert time.monotonic() < deadline, "retirement never reached lifecycle race point"
        time.sleep(0.01)
    restore = context.Process(
        target=_retirement_process_worker,
        kwargs={
            "action": "restore", "root": str(rig["root"]),
            "live": str(rig["live"]), "receipt": str(retirement_receipt),
            "result": str(restore_result),
        },
    )
    restore.start()
    restore.join(timeout=2)
    release_marker.write_text("release\n", encoding="utf-8")
    retire.join(timeout=15)
    restore.join(timeout=15)
    assert not retire.is_alive() and not restore.is_alive()
    results = [json.loads(retire_result.read_text()), json.loads(restore_result.read_text())]
    assert [item["code"] for item in results] == [0, 0]
    assert results[0]["payload"]["success"] is True
    assert results[1]["payload"]["outcome"] == "restored"
    assert source.is_dir()
    assert (source / "keep.py").read_text() == "preserve me\n"


def test_retirement_requires_accepted_handover_and_is_reversible_quarantine(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    rig["runtime"]._candidate_started = True
    rig["live"].write_bytes(rig["candidate_bytes"])
    receipt_path = rig["binding"].state_dir / "transactions" / ("b" * 32) / "handover.json"
    accepted = {
        "schema": "pantheon-codex-telegram-poller-handover/v1",
        "transaction_id": "b" * 32,
        "persona": "codex",
        "account": "codex",
        "outcome": "accepted",
        "reviewed_pantheon_sha": rig["head"],
        "source_revision": rig["binding"].source.revision,
        "candidate_unit_sha256": _sha(rig["candidate_bytes"]),
        "candidate_unit": {
            "sha256": _sha(rig["candidate_bytes"]),
            "mode": 0o644,
            "uid": rig["live"].stat().st_uid,
            "gid": rig["live"].stat().st_gid,
        },
        "completed_at": "2026-11-23T11:55:00Z",
        "receipt_path": str(receipt_path),
    }
    _write_json(receipt_path, accepted)

    rejected = dict(accepted, outcome="failed")
    rejected_path = receipt_path.with_name("rejected.json")
    _write_json(rejected_path, rejected)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", str(rejected_path)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    assert code != 0 and source.is_dir()
    capsys.readouterr()

    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", str(receipt_path)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    quarantine = Path(payload["quarantine_path"])
    assert code == 0 and not source.exists() and quarantine.is_dir()
    assert quarantine.stat().st_mode & 0o777 == 0o700
    assert (quarantine / "keep.py").read_text() == "preserve me\n"

    retirement_receipt = Path(payload["receipt_path"])
    code = handover.main(
        ["--execute", "--action", "restore-retirement",
         "--retirement-receipt", str(retirement_receipt)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    assert code == 0 and source.is_dir() and not quarantine.exists()
    assert (source / "keep.py").read_text() == "preserve me\n"
    assert not any(event[0] in {"unlink", "delete"} for event in rig["runtime"].events)


@pytest.mark.parametrize("drift", ["bytes", "mode"])
def test_retire_rejects_live_candidate_unit_drift_without_quarantine(tmp_path, capsys, drift):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    if drift == "bytes":
        rig["live"].write_bytes(rig["live"].read_bytes() + b"# drift\n")
    else:
        rig["live"].chmod(0o600)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    rejected = json.loads(capsys.readouterr().out)
    retirement = rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    assert code != 0
    assert rejected["success"] is False
    assert source.is_dir()
    assert not retirement.exists()


@pytest.mark.parametrize("fault", ["wrapper", "extra", "substring"])
def test_retire_rejects_nonexact_main_pid_argv_without_quarantine(tmp_path, capsys, fault):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    rig["runtime"].main_pid_argv_override = _nonexact_candidate_argv(rig, fault)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    rejected = json.loads(capsys.readouterr().out)
    retirement = rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    assert code != 0
    assert rejected["success"] is False
    assert source.is_dir()
    assert not retirement.exists()


def test_exact_main_pid_argv_remains_accepted_through_retirement(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    retired = json.loads(capsys.readouterr().out)
    assert code == 0
    assert retired["success"] is True
    proc_events = [event for event in rig["runtime"].events if event[0] == "proc-cmdline"]
    assert len(proc_events) == 3


@pytest.mark.parametrize("rename_back_fails", [False, True])
def test_retirement_receipt_write_failure_is_typed_and_rolls_rename_back(
    tmp_path, capsys, monkeypatch, rename_back_fails,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    source_mode = source.stat().st_mode & 0o777
    rig["runtime"]._candidate_started = True
    rig["runtime"]._candidate_ever_started = True
    rig["live"].write_bytes(rig["candidate_bytes"])
    transaction_id = "e" * 32
    accepted_path = (
        rig["binding"].state_dir / "transactions" / transaction_id / "handover.json"
    )
    accepted = {
        "schema": "pantheon-codex-telegram-poller-handover/v1",
        "transaction_id": transaction_id,
        "persona": "codex",
        "account": "codex",
        "outcome": "accepted",
        "reviewed_pantheon_sha": rig["head"],
        "source_revision": rig["binding"].source.revision,
        "candidate_unit_sha256": _sha(rig["candidate_bytes"]),
        "candidate_unit": {
            "sha256": _sha(rig["candidate_bytes"]),
            "mode": 0o644,
            "uid": rig["live"].stat().st_uid,
            "gid": rig["live"].stat().st_gid,
        },
        "completed_at": "2026-11-23T11:55:00Z",
        "receipt_path": str(accepted_path),
    }
    _write_json(accepted_path, accepted)
    retirement_path = rig["binding"].state_dir / "retirements" / f"{transaction_id}.json"
    original_write = handover._write_json

    def fail_retirement_receipt(path, payload):
        if Path(path) == retirement_path:
            raise OSError("injected retirement receipt write failure")
        return original_write(path, payload)

    monkeypatch.setattr(handover, "_write_json", fail_retirement_receipt)
    original_rename = handover.os.rename
    rename_calls = 0

    def maybe_fail_rename(old, new):
        nonlocal rename_calls
        rename_calls += 1
        if rename_back_fails and rename_calls == 2:
            raise OSError("injected retirement rename-back failure")
        return original_rename(old, new)

    monkeypatch.setattr(handover.os, "rename", maybe_fail_rename)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", str(accepted_path)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    quarantine = source.with_name(
        f"codex-telegram.quarantine-20261123T120000Z-{transaction_id[:8]}"
    )
    assert code != 0
    assert payload["schema"] == "pantheon-codex-telegram-poller-terminal-failure/v1"
    assert payload["success"] is False
    assert payload["code"] == "retirement-receipt-write"
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is (not rename_back_fails)
    assert payload.get("outcome") != "retired"
    if rename_back_fails:
        assert payload["rollback"]["error"]
        assert not source.exists()
        assert quarantine.is_dir()
    else:
        assert payload["rollback"]["error"] is None
        assert source.is_dir()
        assert not quarantine.exists()
        assert source.stat().st_mode & 0o777 == source_mode
        assert (source / "keep.py").read_text() == "preserve me\n"


def _successful_retirement(handover, rig, capsys, *, source_mode=0o755):
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=source_mode)
    source.chmod(source_mode)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    retired = json.loads(capsys.readouterr().out)
    assert code == 0 and retired["success"] is True
    return source, Path(retired["quarantine_path"]), Path(retired["receipt_path"]), retired


def test_retire_quarantine_chmod_failure_restores_exact_source_tree_and_mode(
    tmp_path, capsys, monkeypatch,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    source.chmod(0o755)
    child = source / "keep.py"
    child.write_text("preserve me\n", encoding="utf-8")
    source_inode = source.stat().st_ino
    child_inode = child.stat().st_ino
    quarantine = source.with_name(
        f'codex-telegram.quarantine-20261123T120000Z-{accepted["transaction_id"][:8]}'
    )
    retirement = rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    original_chmod = Path.chmod

    def fail_quarantine_chmod(path, mode, *args, **kwargs):
        if path == quarantine and mode == 0o700:
            raise OSError("injected quarantine chmod failure")
        return original_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", fail_quarantine_chmod)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    assert code != 0 and payload["success"] is False
    assert payload["schema"] == "pantheon-codex-telegram-poller-terminal-failure/v1"
    assert payload["source_path"] == str(source)
    assert payload["quarantine_path"] == str(quarantine)
    assert payload["rollback"] == {"attempted": True, "ok": True, "error": None}
    assert source.is_dir() and not quarantine.exists() and not retirement.exists()
    assert source.stat().st_ino == source_inode
    assert child.stat().st_ino == child_inode
    assert source.stat().st_mode & 0o777 == 0o755
    assert child.read_text() == "preserve me\n"


def test_retire_postrename_compensation_failure_preserves_discoverable_quarantine(
    tmp_path, capsys, monkeypatch,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0
    source = rig["binding"].account_home / "codex-telegram"
    source.mkdir(mode=0o755)
    source.chmod(0o755)
    (source / "keep.py").write_text("preserve me\n", encoding="utf-8")
    quarantine = source.with_name(
        f'codex-telegram.quarantine-20261123T120000Z-{accepted["transaction_id"][:8]}'
    )
    retirement = rig["binding"].state_dir / "retirements" / f'{accepted["transaction_id"]}.json'
    original_chmod = Path.chmod
    original_rename = handover.os.rename

    def fail_quarantine_chmod(path, mode, *args, **kwargs):
        if path == quarantine and mode == 0o700:
            raise OSError("injected quarantine chmod failure")
        return original_chmod(path, mode, *args, **kwargs)

    def fail_rename_back(old, new):
        if Path(old) == quarantine and Path(new) == source:
            raise OSError("injected retirement compensation failure")
        return original_rename(old, new)

    monkeypatch.setattr(Path, "chmod", fail_quarantine_chmod)
    monkeypatch.setattr(handover.os, "rename", fail_rename_back)
    code = handover.main(
        ["--execute", "--action", "retire", "--handover-receipt", accepted["receipt_path"]],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    assert code != 0 and payload["success"] is False
    assert payload["source_path"] == str(source)
    assert payload["quarantine_path"] == str(quarantine)
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is False
    assert "injected retirement compensation failure" in payload["rollback"]["error"]
    assert not source.exists() and quarantine.is_dir() and not retirement.exists()
    assert (quarantine / "keep.py").read_text() == "preserve me\n"


def test_retire_restore_roundtrip_restores_exact_original_mode(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, retired = _successful_retirement(
        handover, rig, capsys, source_mode=0o755,
    )
    assert retired["source_mode"] == 0o755
    assert quarantine.stat().st_mode & 0o777 == 0o700
    code = handover.main(
        ["--execute", "--action", "restore-retirement", "--retirement-receipt", str(retirement)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    restored = json.loads(capsys.readouterr().out)
    assert code == 0 and restored["outcome"] == "restored"
    assert source.is_dir() and not quarantine.exists()
    assert source.stat().st_mode & 0o777 == 0o755
    assert retirement.is_file()


@pytest.mark.parametrize("fault", ["chmod", "receipt"])
@pytest.mark.parametrize("compensation_fails", [False, True])
def test_restore_failure_is_typed_and_retryable_with_durable_retirement_receipt(
    tmp_path, capsys, monkeypatch, fault, compensation_fails,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, _retired = _successful_retirement(
        handover, rig, capsys, source_mode=0o755,
    )
    retirement_bytes = retirement.read_bytes()
    restore_receipt = retirement.with_name("restore.json")
    original_chmod = Path.chmod
    original_write = handover._write_json
    original_rename = handover.os.rename

    def maybe_fail_source_chmod(path, mode, *args, **kwargs):
        if fault == "chmod" and path == source and mode == 0o755:
            raise OSError("injected restore chmod failure")
        return original_chmod(path, mode, *args, **kwargs)

    def maybe_fail_restore_receipt(path, payload):
        if fault == "receipt" and Path(path) == restore_receipt:
            raise OSError("injected restore receipt failure")
        return original_write(path, payload)

    def maybe_fail_compensation(old, new):
        if compensation_fails and Path(old) == source and Path(new) == quarantine:
            raise OSError("injected restore compensation failure")
        return original_rename(old, new)

    monkeypatch.setattr(Path, "chmod", maybe_fail_source_chmod)
    monkeypatch.setattr(handover, "_write_json", maybe_fail_restore_receipt)
    monkeypatch.setattr(handover.os, "rename", maybe_fail_compensation)
    code = handover.main(
        ["--execute", "--action", "restore-retirement", "--retirement-receipt", str(retirement)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    assert code != 0 and payload["success"] is False
    assert payload.get("outcome") != "restored"
    assert payload["source_path"] == str(source)
    assert payload["quarantine_path"] == str(quarantine)
    assert payload["rollback"]["attempted"] is True
    assert payload["rollback"]["ok"] is (not compensation_fails)
    assert retirement.read_bytes() == retirement_bytes
    assert retirement.is_file() and not restore_receipt.exists()
    if compensation_fails:
        assert "injected restore compensation failure" in payload["rollback"]["error"]
        assert source.is_dir() and not quarantine.exists()
    else:
        assert payload["rollback"]["error"] is None
        assert not source.exists() and quarantine.is_dir()
        assert quarantine.stat().st_mode & 0o777 == 0o700
        assert (quarantine / "keep.py").read_text() == "preserve me\n"


def _assert_restore_refused_without_mutation(
    handover, rig, capsys, *, receipt: Path, source: Path, quarantine: Path,
):
    receipt_bytes = receipt.read_bytes()
    quarantine_inode = quarantine.stat().st_ino
    code = handover.main(
        ["--execute", "--action", "restore-retirement", "--retirement-receipt", str(receipt)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT, filesystem_root=rig["root"],
        runtime_factory=lambda: rig["runtime"],
    )
    payload = json.loads(capsys.readouterr().out)
    assert code != 0 and payload["success"] is False
    assert payload["schema"] == "pantheon-codex-telegram-poller-refusal/v1"
    assert not source.exists()
    assert quarantine.is_dir() and quarantine.stat().st_ino == quarantine_inode
    assert receipt.read_bytes() == receipt_bytes
    return payload


def test_restore_refuses_missing_transaction_id_before_rename(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, _retired = _successful_retirement(handover, rig, capsys)
    receipt = json.loads(retirement.read_text())
    del receipt["transaction_id"]
    _write_json(retirement, receipt)
    payload = _assert_restore_refused_without_mutation(
        handover, rig, capsys, receipt=retirement, source=source, quarantine=quarantine,
    )
    assert payload["code"] == "malformed-receipt"


@pytest.mark.parametrize("transaction_id", [7, "not-hex", "g" * 32, "a" * 31])
def test_restore_refuses_malformed_transaction_id_before_rename(
    tmp_path, capsys, transaction_id,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, _retired = _successful_retirement(handover, rig, capsys)
    receipt = json.loads(retirement.read_text())
    receipt["transaction_id"] = transaction_id
    _write_json(retirement, receipt)
    payload = _assert_restore_refused_without_mutation(
        handover, rig, capsys, receipt=retirement, source=source, quarantine=quarantine,
    )
    assert payload["code"] == "malformed-receipt"


@pytest.mark.parametrize("tamper", ["supplied-path", "embedded-path"])
def test_restore_refuses_retirement_receipt_path_tampering_before_rename(
    tmp_path, capsys, tamper,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, _retired = _successful_retirement(handover, rig, capsys)
    receipt = json.loads(retirement.read_text())
    alias = retirement.with_name("alias.json")
    if tamper == "supplied-path":
        _write_json(alias, receipt)
        supplied = alias
    else:
        receipt["receipt_path"] = str(alias)
        _write_json(retirement, receipt)
        supplied = retirement
    payload = _assert_restore_refused_without_mutation(
        handover, rig, capsys, receipt=supplied, source=source, quarantine=quarantine,
    )
    assert payload["code"] == "retirement-containment"
    assert retirement.is_file()


@pytest.mark.parametrize("tamper", ["source", "quarantine-shape", "source-mode"])
def test_restore_refuses_retirement_state_metadata_tampering_before_rename(
    tmp_path, capsys, tamper,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    source, quarantine, retirement, _retired = _successful_retirement(handover, rig, capsys)
    receipt = json.loads(retirement.read_text())
    observed_quarantine = quarantine
    if tamper == "source":
        receipt["source_path"] = str(source.with_name("other-source"))
    elif tamper == "quarantine-shape":
        observed_quarantine = quarantine.with_name("codex-telegram.quarantine-malformed")
        os.rename(quarantine, observed_quarantine)
        receipt["quarantine_path"] = str(observed_quarantine)
    else:
        receipt["source_mode"] = 0o10000
    _write_json(retirement, receipt)
    payload = _assert_restore_refused_without_mutation(
        handover, rig, capsys, receipt=retirement, source=source,
        quarantine=observed_quarantine,
    )
    assert payload["code"] in {"malformed-receipt", "retirement-containment"}


# ---- T-6532 fix round: settle wait, retryable/interruptible rollback, no dir chmod ----

START = ("systemctl", "--user", "start", "codex-telegram-poller.service")


def test_candidate_settles_through_bridge_wrapper_preexec_window(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].preexec_probes = 3
    code, payload = _run_execute(handover, rig, capsys)
    assert code == 0, payload
    assert payload["outcome"] == "pending-external-acceptance"
    assert [e for e in rig["runtime"].events if e[0] == "sleep"] == [("sleep", "0.5")] * 3
    assert rig["runtime"].events.count(START) == 1


def test_candidate_stuck_in_wrapper_past_deadline_fails_and_rolls_back(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].preexec_probes = 10**9
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["success"] is False
    assert payload["code"] == "candidate-health"
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    # bounded: virtual time advanced to the deadline, no further
    assert 1000.0 + handover.CANDIDATE_SETTLE_TIMEOUT <= rig["runtime"].mono
    assert rig["runtime"].mono <= 1000.0 + handover.CANDIDATE_SETTLE_TIMEOUT + 1.0


def test_wrapper_argv_that_is_not_the_staged_wrapper_does_not_settle(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].main_pid_argv_override = ("/usr/bin/python3", "/tmp/evil.py", "exec", "--mode", "poller")
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["rollback"]["ok"] is True
    assert not [e for e in rig["runtime"].events if e[0] == "sleep"]


def test_failed_rollback_pending_is_retryable_then_terminal_on_success(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    args = ["--execute", "--action", "rollback-pending", "--pending-receipt", pending["receipt_path"]]
    kwargs = dict(
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    rig["runtime"].fail_old_start = True
    code = handover.main(args, **kwargs)
    first = json.loads(capsys.readouterr().out)
    transaction_dir = Path(pending["transaction_dir"])
    assert code != 0 and first["outcome"] == "rollback-failed"
    assert not (transaction_dir / "pending-rollback.json").exists()
    assert (transaction_dir / "rollback-attempts.jsonl").is_file()

    rig["runtime"].fail_old_start = False
    code = handover.main(args, **kwargs)
    second = json.loads(capsys.readouterr().out)
    assert code == 0 and second["outcome"] == "rolled-back"
    assert rig["runtime"].active is True and rig["runtime"]._candidate_started is False
    assert rig["live"].read_bytes() == OLD_UNIT
    assert (transaction_dir / "pending-rollback.json").is_file()


def test_keyboard_interrupt_after_stop_restores_old_unit(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].start_interrupt = KeyboardInterrupt()
    before = {sig: signal.getsignal(sig) for sig in _SIGNALS}
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "interrupted"
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    assert rig["runtime"].active is True and rig["runtime"]._candidate_started is False
    assert {sig: signal.getsignal(sig) for sig in _SIGNALS} == before
    assert signal.getsignal(signal.SIGINT) is not signal.SIG_IGN


def test_hard_interrupt_leaves_intent_record_that_rollback_pending_accepts(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].start_interrupt = KeyboardInterrupt()
    rig["runtime"].fail_old_start = True  # the in-process rollback cannot finish either
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "interrupted"
    assert payload["rollback"]["ok"] is False
    intent = Path(payload["intent_receipt"])
    assert intent.is_file() and intent.name == "intent.json"
    assert rig["live"].read_bytes() == OLD_UNIT  # unit already restored; service down

    rig["runtime"].start_interrupt = None
    rig["runtime"].fail_old_start = False
    rig["runtime"].active = False
    code = handover.main(
        ["--execute", "--action", "rollback-pending", "--pending-receipt", str(intent)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["outcome"] == "rolled-back"
    assert rig["runtime"].active is True


def test_intent_record_exists_before_old_poller_is_stopped(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    seen = []
    original = rig["runtime"].run

    def run(argv):
        if tuple(argv) == ("systemctl", "--user", "stop", "codex-telegram-poller.service"):
            seen.append(sorted((rig["binding"].state_dir / "transactions").glob("*/intent.json")))
        return original(argv)

    rig["runtime"].run = run
    code, _payload = _run_execute(handover, rig, capsys)
    assert code == 0
    assert len(seen[0]) == 1
    # a completed handover retires the intent: pending.json supersedes it
    assert not (seen[0][0]).exists()


def test_sigterm_during_critical_section_is_converted_to_rollback(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    before = signal.getsignal(signal.SIGTERM)
    all_before = {sig: signal.getsignal(sig) for sig in _SIGNALS}
    original = rig["runtime"].run

    def run(argv):
        if tuple(argv) == START and rig["live"].read_bytes() != OLD_UNIT:
            os.kill(os.getpid(), signal.SIGTERM)
        return original(argv)

    rig["runtime"].run = run
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "interrupted"
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    assert signal.getsignal(signal.SIGTERM) is before  # guard restored the handler
    assert {sig: signal.getsignal(sig) for sig in _SIGNALS} == all_before


def test_live_unit_directory_mode_is_not_changed(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    unit_dir = rig["live"].parent
    unit_dir.chmod(0o755)
    code, payload = _run_execute(handover, rig, capsys)
    assert code == 0, payload
    assert unit_dir.stat().st_mode & 0o777 == 0o755
    # rollback path restores into the same directory without touching it
    rollback = ["--execute", "--action", "rollback-pending", "--pending-receipt", payload["receipt_path"]]
    code = handover.main(
        rollback, manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    assert code == 0
    assert unit_dir.stat().st_mode & 0o777 == 0o755
    # tool-owned directories stay private
    assert Path(payload["transaction_dir"]).stat().st_mode & 0o777 == 0o700


def test_reset_failed_failure_does_not_abort_forward_or_rollback(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].reset_failed_returncode = 5
    rig["runtime"].candidate_health_failure = True  # force the rollback path too
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "candidate-health"
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    resets = [e for e in rig["runtime"].events if e[:3] == ("systemctl", "--user", "reset-failed")]
    assert len(resets) == 2  # forward path and rollback both ran it and carried on


def test_reset_failed_failure_success_path_still_hands_over(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].reset_failed_returncode = 5
    code, payload = _run_execute(handover, rig, capsys)
    assert code == 0 and payload["outcome"] == "pending-external-acceptance"


def _rollback_pending_main(handover, rig, receipt: Path, capsys):
    code = handover.main(
        ["--execute", "--action", "rollback-pending", "--pending-receipt", str(receipt)],
        manifest_path=INSTANCE, repo_root=REPO_ROOT,
        filesystem_root=rig["root"], runtime_factory=lambda: rig["runtime"],
    )
    return code, json.loads(capsys.readouterr().out)


def _failed_transaction_leaving_intent(handover, rig, capsys) -> Path:
    rig["runtime"].start_interrupt = KeyboardInterrupt()
    rig["runtime"].fail_old_start = True
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["rollback"]["ok"] is False
    intent = Path(payload["intent_receipt"])
    assert intent.is_file()
    rig["runtime"].start_interrupt = None
    rig["runtime"].fail_old_start = False
    rig["runtime"].active = True
    return intent


def test_stale_intent_cannot_roll_back_a_later_accepted_handover(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    intent_a = _failed_transaction_leaving_intent(handover, rig, capsys)

    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0 and accepted["outcome"] == "accepted"
    candidate_live = rig["live"].read_bytes()
    assert candidate_live == rig["candidate_bytes"]

    # The new handover marked the older intent superseded.
    assert (intent_a.parent / "superseded.json").is_file()
    code, refused = _rollback_pending_main(handover, rig, intent_a, capsys)
    assert code != 0 and refused["code"] == "superseded"
    assert rig["live"].read_bytes() == candidate_live
    assert rig["runtime"]._candidate_started is True

    # Independently of the marker, the accepted sibling alone refuses it.
    (intent_a.parent / "superseded.json").unlink()
    code, refused = _rollback_pending_main(handover, rig, intent_a, capsys)
    assert code != 0 and refused["code"] == "superseded"
    assert rig["live"].read_bytes() == candidate_live


def _accept_then_revert_out_of_band(handover, rig, capsys) -> bytes:
    """Accept handover C, then revert the poller out of band; return old bytes."""
    old_bytes = rig["live"].read_bytes()
    code, pending = _run_execute(handover, rig, capsys)
    assert code == 0
    roundtrip, health = _external_evidence(rig, pending)
    code, accepted = _run_finalize(handover, rig, pending, roundtrip, health, capsys)
    assert code == 0 and accepted["outcome"] == "accepted"
    rig["live"].write_bytes(old_bytes)
    rig["runtime"]._candidate_started = False
    rig["runtime"].active = True
    return old_bytes


def test_pending_rollback_works_after_accepted_revert_and_rehandover(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    old_bytes = _accept_then_revert_out_of_band(handover, rig, capsys)

    code, pending_d = _run_execute(handover, rig, capsys)
    assert code == 0
    assert rig["live"].read_bytes() == rig["candidate_bytes"]
    code, out = _rollback_pending_main(handover, rig, Path(pending_d["receipt_path"]), capsys)
    assert code == 0 and out["outcome"] == "rolled-back"
    assert rig["live"].read_bytes() == old_bytes


def test_intent_rollback_works_after_accepted_revert_and_stuck_rehandover(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    old_bytes = _accept_then_revert_out_of_band(handover, rig, capsys)

    intent_d = _failed_transaction_leaving_intent(handover, rig, capsys)
    code, out = _rollback_pending_main(handover, rig, intent_d, capsys)
    assert code == 0 and out["outcome"] == "rolled-back"
    assert rig["live"].read_bytes() == old_bytes


def test_older_accepted_sibling_is_marked_superseded_by_newer_handover(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    _accept_then_revert_out_of_band(handover, rig, capsys)
    accepted_dirs = [
        d for d in (rig["root"].rglob("handover.json")) if d.parent.name != "transactions"
    ]
    assert len(accepted_dirs) == 1
    assert not (accepted_dirs[0].parent / "superseded.json").exists()
    code, _pending = _run_execute(handover, rig, capsys)
    assert code == 0
    assert (accepted_dirs[0].parent / "superseded.json").is_file()


def test_older_pending_cannot_roll_back_over_a_newer_pending(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    code, pending_a = _run_execute(handover, rig, capsys)
    assert code == 0
    # Roll A back out-of-band so a second handover can start, then keep A's
    # pending receipt as the stale one under test.
    code, _out = _rollback_pending_main(handover, rig, Path(pending_a["receipt_path"]), capsys)
    assert code == 0
    pending_a_dir = Path(pending_a["transaction_dir"])
    (pending_a_dir / "pending-rollback.json").unlink()

    code, pending_b = _run_execute(handover, rig, capsys)
    assert code == 0
    older = Path(pending_a["receipt_path"])
    newer = Path(pending_b["receipt_path"])
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    os.utime(newer, ns=(2_000_000_000, 2_000_000_000))
    (pending_a_dir / "superseded.json").unlink(missing_ok=True)
    candidate_live = rig["live"].read_bytes()

    code, refused = _rollback_pending_main(handover, rig, older, capsys)
    assert code != 0 and refused["code"] == "superseded"
    assert rig["live"].read_bytes() == candidate_live
    assert rig["runtime"]._candidate_started is True

    # The newest pending is still rollback-able.
    code, ok = _rollback_pending_main(handover, rig, newer, capsys)
    assert code == 0 and ok["outcome"] == "rolled-back"


def test_new_handover_marks_older_unresolved_transactions_superseded(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    intent_a = _failed_transaction_leaving_intent(handover, rig, capsys)
    code, _pending = _run_execute(handover, rig, capsys)
    assert code == 0
    marker = json.loads((intent_a.parent / "superseded.json").read_text())
    assert marker["superseded_by"] == _pending["transaction_id"]


def test_wrapper_argv_matches_rendered_unit_execstart(tmp_path):
    handover = _module()
    rig = _rig(tmp_path, handover)
    binding = rig["binding"]
    lines = [
        line for line in bridge.render_unit(binding).splitlines()
        if line.startswith("ExecStart=")
    ]
    assert len(lines) == 1
    expanded = lines[0][len("ExecStart="):].replace("%h", str(binding.account_home))
    assert tuple(expanded.split()) == handover._wrapper_argv(binding)


def test_receipt_read_failure_while_building_pending_rolls_back(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    original = rig["runtime"].run

    def run(argv):
        result = original(argv)
        if tuple(argv) == START and rig["live"].read_bytes() != OLD_UNIT:
            rig["stage"].unlink()  # preflight already read it; the pending build re-reads it
        return result

    rig["runtime"].run = run
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "pending-receipt-build"
    assert payload["rollback"]["ok"] is True
    assert rig["live"].read_bytes() == OLD_UNIT
    assert rig["runtime"].active is True and rig["runtime"]._candidate_started is False


def test_pending_build_failure_with_failed_rollback_names_intent(tmp_path, capsys):
    handover = _module()
    rig = _rig(tmp_path, handover)
    original = rig["runtime"].run

    def run(argv):
        result = original(argv)
        if tuple(argv) == START and rig["live"].read_bytes() != OLD_UNIT:
            rig["stage"].unlink()
            rig["runtime"].fail_old_start = True
        return result

    rig["runtime"].run = run
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "pending-receipt-build"
    assert payload["rollback"]["ok"] is False
    intent = Path(payload["intent_receipt"])
    assert intent.name == "intent.json" and intent.is_file()


def test_terminal_failure_receipt_write_failure_does_not_mask_rollback(
    tmp_path, capsys, monkeypatch,
):
    handover = _module()
    rig = _rig(tmp_path, handover)
    rig["runtime"].start_interrupt = KeyboardInterrupt()
    original_write_json = handover._write_json

    def fail_terminal(path, payload):
        if Path(path).name == "terminal-failure.json":
            raise OSError("injected terminal write failure")
        return original_write_json(path, payload)

    monkeypatch.setattr(handover, "_write_json", fail_terminal)
    code, payload = _run_execute(handover, rig, capsys)
    assert code != 0 and payload["code"] == "interrupted"
    assert payload["rollback"]["ok"] is True
    assert "injected terminal write failure" in payload["terminal_receipt_error"]
    assert rig["live"].read_bytes() == OLD_UNIT
