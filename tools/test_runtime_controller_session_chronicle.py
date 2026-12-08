"""T-5016: runtime_controller's two session-end Chronicle hooks.

H1 runs in _start_runtime before any pane (re)start; H2 runs in controller_main
after the supervised runtime ends. Both are fail-open and bounded, and both are
no-ops under the suite default (tools/conftest.py turns the env gate off and
stubs the runner seam). These tests turn them back on with tmp_path stand-ins
and a fake runner; no real tmux, state dir or seat is touched."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from tools import runtime_controller as rc
from tools import chronicle
from tools import session_chronicle as sc
from tools.harness_adapter import integration as harness_integration
from tools.test_runtime_controller import (
    _Adapter,
    _binding,
    _stateless_binding,
    codex_adapter_module,
)


@pytest.fixture
def hooks_on(monkeypatch):
    monkeypatch.setenv(rc.SESSION_CHRONICLE_HOOKS_ENV, "on")
    calls: list[tuple[list[str], float]] = []
    replies: list[dict] = []

    def runner(argv, *, timeout):
        calls.append((list(argv), timeout))
        return replies.pop(0) if replies else {"status": "ok", "results": [], "closed_pipe": False}

    monkeypatch.setattr(rc, "_SESSION_CHRONICLE_RUNNER", runner)
    return calls, replies


def _evidence(root: Path, persona: str = "recovery") -> list[dict]:
    path = rc._persona_state(persona, root) / "controller-evidence.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ------------------------------------------------------------------ the hook itself
def test_suite_default_is_off_and_stubbed():
    binding = _binding(Path("/nonexistent-t5016"))
    assert rc._session_chronicle_end(binding, cause="death") == {"status": "disabled"}
    assert rc._SESSION_CHRONICLE_RUNNER(["x"], timeout=1) == {"status": "stubbed"}


def test_hook_runs_the_duty_bounded_with_the_binding_identity(tmp_path, hooks_on):
    calls, _ = hooks_on
    binding = _binding(tmp_path, harness="claude")
    result = rc._session_chronicle_end(binding, cause="death", state_root=tmp_path)
    assert result["status"] == "ok"
    (argv, timeout), = calls
    assert timeout == rc.SESSION_CHRONICLE_TIMEOUT_SECONDS
    assert argv[1:3] == [str(rc.SESSION_CHRONICLE_TOOL), "session-end"]
    joined = " ".join(argv)
    for expected in ("--persona recovery", "--cause death", f"--account-home {tmp_path}", "--harness claude",
                     "--tmux-target pantheon-recovery:harness.0", f"--persona-state-dir {tmp_path}", "--stage"):
        assert expected in joined
    assert "--tmux-socket" not in argv
    (event,) = _evidence(tmp_path)
    assert event["event"] == "chronicle_session_end" and event["cause"] == "death"


def test_runtime_controller_session_end_archives_idle_transcript_from_launch_boundary(
    tmp_path, monkeypatch
):
    binding = _binding(tmp_path, harness="claude")
    observed = datetime.now(timezone.utc) - timedelta(minutes=1)
    boundary = observed - timedelta(minutes=2)
    state = tmp_path / binding.persona / "runtime-controller" / "runtime.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({
        "persona": binding.persona,
        "harness": "claude",
        "profile": binding.launch.profile,
        "model": None,
        "tmux_target": "pantheon-recovery:harness.0",
        "started_at": sc._iso(observed),
        "runtime_start_boundary_at": sc._iso(boundary),
        "runtime_start_observed_at": sc._iso(observed),
    }))
    transcript = (
        tmp_path / ".claude" / "projects"
        / harness_integration.claude_project_slug(binding.launch_cwd)
        / "controller-idle.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    stamp = (boundary + timedelta(minutes=1)).timestamp()
    os.utime(transcript, (stamp, stamp))
    chronicle_root = tmp_path / "chronicle"
    monkeypatch.setenv(rc.SESSION_CHRONICLE_HOOKS_ENV, "on")
    monkeypatch.setenv("PANTHEON_CHRONICLE_ROOT", str(chronicle_root))
    monkeypatch.setenv("PANTHEON_CHRONICLE_EXPORT_ROOT", str(tmp_path / "export"))
    monkeypatch.setenv("PANE_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(sc, "_group_for_export", lambda _req: (None, None))
    monkeypatch.setattr(sc, "close_pane_pipe", lambda _target, _socket: False)

    def same_process_runner(argv, *, timeout):
        assert timeout == rc.SESSION_CHRONICLE_TIMEOUT_SECONDS
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = sc.main(argv[2:])
        assert exit_code == 0
        return json.loads(stdout.getvalue().splitlines()[-1])

    monkeypatch.setattr(rc, "_SESSION_CHRONICLE_RUNNER", same_process_runner)

    result = rc._session_chronicle_end(binding, cause="death", state_root=tmp_path)

    assert result["status"] == "ok"
    agent = chronicle.agent_dir_name(binding.persona)
    meta_path, = (chronicle_root / agent).glob("*/*.session.json")
    meta = json.loads(meta_path.read_text())
    assert meta["native_transcript"]["source_path"] == str(transcript)
    assert meta["native_transcript"]["session_id"] == "controller-idle"
    assert len(list((chronicle_root / agent).glob("*/*.transcript.jsonl.gz"))) == 1


def test_hook_passes_a_private_socket(tmp_path, hooks_on):
    calls, _ = hooks_on
    context = rc.TmuxRuntimeContext(socket="t5016", scope_unit="x.scope")
    rc._session_chronicle_end(_binding(tmp_path), cause="start", context=context, state_root=tmp_path)
    assert calls[0][0][-2:] == ["--tmux-socket", "t5016"]


@pytest.mark.parametrize("status", ["timeout", "runner-error"])
def test_timeout_or_runner_error_alerts_recovery_via_the_cooldown_gate(tmp_path, hooks_on, status):
    _, replies = hooks_on
    replies.append({"status": status})
    with mock.patch.object(rc, "_route_failure_alert") as route:
        first = rc._session_chronicle_end(_binding(tmp_path), cause="death", state_root=tmp_path)
        replies.append({"status": status})
        second = rc._session_chronicle_end(_binding(tmp_path), cause="death", state_root=tmp_path)
    assert first["alert"]["alert_routed"] is True
    assert second["alert"]["alert_suppressed"] == "cooldown"
    route.assert_called_once()
    persona, _msg, vocab = route.call_args.args
    assert (persona, vocab) == ("recovery", "chronicle-archive-failed")


def test_hook_never_raises(tmp_path, hooks_on, monkeypatch):
    monkeypatch.setattr(rc, "_SESSION_CHRONICLE_RUNNER", mock.Mock(side_effect=OSError("no python")))
    assert rc._session_chronicle_end(_binding(tmp_path), cause="death", state_root=tmp_path) == {
        "status": "hook-error"}
    monkeypatch.setattr(rc, "_SESSION_CHRONICLE_RUNNER", lambda argv, timeout: "not a dict")
    with mock.patch.object(rc, "_route_failure_alert"):
        assert rc._session_chronicle_end(_binding(tmp_path), cause="death", state_root=tmp_path)["status"] == "runner-error"


def test_real_runner_bounds_and_parses(tmp_path):
    fast = rc._session_chronicle_runner(["python3", "-c", "print('noise'); print('{\"status\": \"ok\"}')"], timeout=30)
    assert fast == {"status": "ok"}
    slow = rc._session_chronicle_runner(["python3", "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert slow["status"] == "timeout"
    garbage = rc._session_chronicle_runner(["python3", "-c", "print('nope')"], timeout=30)
    assert garbage["status"] == "runner-error"


def test_chronicle_group_command_is_direct_when_live_process_has_group(monkeypatch):
    monkeypatch.setattr(rc.os, "geteuid", lambda: 1003)
    monkeypatch.setattr(rc.os, "getegid", lambda: 1004)
    monkeypatch.setattr(rc.os, "getgroups", lambda: [1003])
    monkeypatch.setattr(rc.grp, "getgrnam", lambda _name: mock.Mock(gr_gid=1003))
    monkeypatch.setattr(rc.pwd, "getpwuid", lambda _uid: mock.Mock(pw_name="seat", pw_gid=1004))
    monkeypatch.setattr(rc.os, "getgrouplist", lambda _name, _gid: [1003, 1004])
    assert rc._session_chronicle_group_command(["python3", "tool.py"]) == ["python3", "tool.py"]


def test_chronicle_group_command_wraps_configured_member_with_stale_live_groups(monkeypatch):
    monkeypatch.setattr(rc.os, "geteuid", lambda: 1003)
    monkeypatch.setattr(rc.os, "getegid", lambda: 1004)
    monkeypatch.setattr(rc.os, "getgroups", lambda: [1004])
    monkeypatch.setattr(rc.grp, "getgrnam", lambda _name: mock.Mock(gr_gid=1003))
    monkeypatch.setattr(rc.pwd, "getpwuid", lambda _uid: mock.Mock(pw_name="seat", pw_gid=1004))
    monkeypatch.setattr(rc.os, "getgrouplist", lambda _name, _gid: [1003, 1004])
    assert rc._session_chronicle_group_command(["python3", "tool with space.py"]) == [
        "/usr/bin/sg", "pantheon-shared", "-c", "python3 'tool with space.py'"
    ]


def test_chronicle_group_command_does_not_wrap_unconfigured_account(monkeypatch):
    monkeypatch.setattr(rc.os, "geteuid", lambda: 1003)
    monkeypatch.setattr(rc.os, "getegid", lambda: 1004)
    monkeypatch.setattr(rc.os, "getgroups", lambda: [1004])
    monkeypatch.setattr(rc.grp, "getgrnam", lambda _name: mock.Mock(gr_gid=1003))
    monkeypatch.setattr(rc.pwd, "getpwuid", lambda _uid: mock.Mock(pw_name="seat", pw_gid=1004))
    monkeypatch.setattr(rc.os, "getgrouplist", lambda _name, _gid: [1004])
    argv = ["python3", "tool.py"]
    assert rc._session_chronicle_group_command(argv) == argv


def test_rearm_only_after_a_closed_tap(tmp_path):
    binding = _binding(tmp_path)
    with mock.patch.object(rc, "_run_submit_helper") as helper:
        rc._session_chronicle_rearm(binding, {"closed_pipe": False})
        rc._session_chronicle_rearm(binding, None)
        rc._session_chronicle_rearm(binding, {"closed_pipe": True},
                                    context=rc.TmuxRuntimeContext(socket="s", scope_unit="x.scope"))
        helper.assert_not_called()
        rc._session_chronicle_rearm(binding, {"closed_pipe": True})
        (argv,), kwargs = helper.call_args
        assert argv == ["bash", str(rc.ARM_PANE_LOG_TOOL), "pantheon-recovery:harness.0", "recovery"]
        assert kwargs["timeout"] == rc.SESSION_CHRONICLE_REARM_TIMEOUT_SECONDS
    with mock.patch.object(rc, "_run_submit_helper", side_effect=subprocess.TimeoutExpired("arm", 20)):
        rc._session_chronicle_rearm(binding, {"closed_pipe": True})  # swallowed


# ------------------------------------------------------------------ H1 placement
def _start(binding, *, replace: bool, server_pid=123):
    order: list[str] = []
    completed = mock.Mock(returncode=0, stdout="", stderr="")

    def hook(b, *, cause, context=None, state_root=None, stage_if_dead=False, incoming=False):
        order.append(f"hook:{cause}")
        return {"status": "ok", "closed_pipe": True}

    def tmux(*args, **kw):
        order.append(f"tmux:{args[0]}")
        return completed

    with mock.patch.object(rc, "_target_known", return_value=True), mock.patch.object(
        rc, "_default_tmux_server_pid", return_value=server_pid
    ), mock.patch.object(rc, "_pid_in_scope", return_value=True), mock.patch.object(
        rc, "_run_tmux", side_effect=tmux
    ), mock.patch.object(rc, "_session_chronicle_end", side_effect=hook), mock.patch.object(
        rc, "_session_chronicle_rearm", side_effect=lambda b, end, context=None: order.append(f"rearm:{end['closed_pipe']}")
    ), mock.patch.object(codex_adapter_module, "ensure_project_trusted"), mock.patch.object(
        codex_adapter_module, "ensure_update_check_disabled"
    ), mock.patch.object(codex_adapter_module, "ensure_model_migration_prompts_hidden"), mock.patch.object(
        codex_adapter_module, "ensure_worker_guard_hook"
    ):
        rc._start_runtime(binding, _Adapter(binding), replace=replace)
    return order


@pytest.mark.parametrize("replace", [True, False])
def test_h1_archives_before_the_respawn_and_rearms_after(tmp_path, replace):
    order = _start(_binding(tmp_path), replace=replace)
    # T-7639: one read-only pane probe (is a live codex wrapper there to stop first?) precedes the archive
    assert order == ["tmux:display-message", "hook:start", "tmux:respawn-pane", "rearm:True"]


def test_h1_is_byte_identical_tmux_when_hooks_are_off(tmp_path):
    binding = _binding(tmp_path)
    completed = mock.Mock(returncode=0, stdout="", stderr="")
    with mock.patch.object(rc, "_target_known", return_value=True), mock.patch.object(
        rc, "_default_tmux_server_pid", return_value=123
    ), mock.patch.object(rc, "_pid_in_scope", return_value=True), mock.patch.object(
        rc, "_run_tmux", return_value=completed
    ) as run, mock.patch.object(rc, "_run_submit_helper") as helper, mock.patch.object(
        codex_adapter_module, "ensure_project_trusted"
    ), mock.patch.object(codex_adapter_module, "ensure_update_check_disabled"), mock.patch.object(
        codex_adapter_module, "ensure_model_migration_prompts_hidden"
    ), mock.patch.object(codex_adapter_module, "ensure_worker_guard_hook"):
        rc._start_runtime(binding, _Adapter(binding), replace=False)
    # T-7639: plus the one read-only pane probe; the hooks still add no tmux traffic
    assert [c.args[0] for c in run.call_args_list] == ["display-message", "respawn-pane"]
    helper.assert_not_called()


# ------------------------------------------------------------------ H2 placement
class _Outcome:
    pass


@pytest.mark.parametrize(
    "outcome,cause",
    [
        (None, "death"),
        (rc.MidSessionCapSwapOutcome(modal_kind="x", cooldown_until=rc._utc_now(), cooldown_source="t"), "cap-swap"),
        (rc.FallbackReturnOutcome(target_ref="claude/x"), "fallback-return"),
        (rc.OperatorSwapOutcome(destination_ref="claude/x"), None),  # review M1: skipped
        # T-5622: an ORG-106 deep-sleep drain end is "sleep", not a death.
        (rc.SeatSleepOutcome(drain_outcome="drained"), "sleep"),
    ],
)
def test_h2_archives_after_the_supervised_session_ends(tmp_path, outcome, cause):
    binding = _stateless_binding(tmp_path, harness="claude", profile="anthropic-code")
    seen: list[tuple] = []

    def fake_start(b):
        return (rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False),
                rc.RuntimeHandle(b.launch, b.controller.tmux, None, rc._utc_now()))

    def block(b):
        seen.append(("block",))
        return outcome

    def hook(b, *, cause, context=None, state_root=None, stage_if_dead=False, incoming=False):
        seen.append(("hook", cause, stage_if_dead))

    with mock.patch.object(rc, "_session_chronicle_end", side_effect=hook):
        result = rc.controller_main(
            "orchestrator", candidates=[binding], state_root=tmp_path, sleep=lambda s: None,
            start_runtime_fn=fake_start, block_until_death_fn=block,
            persist_record_fn=lambda *a, **k: "persisted",
        )
    assert result == 0
    expected = [("block",)] if cause is None else [("block",), ("hook", cause, True)]
    assert seen == expected
    assert rc.read_active_runtime("orchestrator", state_root=tmp_path) == {}  # bookkeeping unchanged


def test_h2_passes_stage_if_dead_to_the_duty(tmp_path, hooks_on):
    calls, _ = hooks_on
    rc._session_chronicle_end(_binding(tmp_path), cause="death", state_root=tmp_path, stage_if_dead=True)
    assert "--stage-if-dead" in calls[0][0]
    rc._session_chronicle_end(_binding(tmp_path), cause="start", state_root=tmp_path)
    assert "--stage-if-dead" not in calls[1][0]
    assert calls[1][0][calls[1][0].index("--cwd") + 1] == str(tmp_path)


# ------------------------------------------------------------------ M2: preflight + failed launch
def _start_with(binding, *, pid_in_scope=True, server_pid=123, returncode=0, replace=False):
    order: list[str] = []
    completed = mock.Mock(returncode=returncode, stdout="", stderr="respawn failed")

    def hook(b, *, cause, context=None, state_root=None, stage_if_dead=False, incoming=False):
        order.append(f"hook:{cause}")
        return {"status": "ok", "closed_pipe": True}

    def tmux(*args, **kw):
        order.append(f"tmux:{args[0]}")
        return completed

    error = None
    with mock.patch.object(rc, "_target_known", return_value=True), mock.patch.object(
        rc, "_default_tmux_server_pid", return_value=server_pid
    ), mock.patch.object(rc, "_pid_in_scope", return_value=pid_in_scope), mock.patch.object(
        rc, "_run_tmux", side_effect=tmux
    ), mock.patch.object(rc, "_session_chronicle_end", side_effect=hook), mock.patch.object(
        rc, "_session_chronicle_rearm",
        side_effect=lambda b, end, context=None: order.append(f"rearm:{bool(end and end.get('closed_pipe'))}"),
    ), mock.patch.object(codex_adapter_module, "ensure_project_trusted"), mock.patch.object(
        codex_adapter_module, "ensure_update_check_disabled"
    ), mock.patch.object(codex_adapter_module, "ensure_model_migration_prompts_hidden"), mock.patch.object(
        codex_adapter_module, "ensure_worker_guard_hook"
    ):
        try:
            rc._start_runtime(binding, _Adapter(binding), replace=replace)
        except RuntimeError as exc:
            error = exc
    return order, error


def test_m2_a_refused_preflight_never_touches_the_old_session(tmp_path):
    order, error = _start_with(_binding(tmp_path), pid_in_scope=False)
    assert error is not None and order == []
    order, error = _start_with(_binding(tmp_path), server_pid=None, replace=True)
    assert error is not None and order == []


def test_m2_a_failed_respawn_gives_the_old_session_its_tap_back(tmp_path):
    order, error = _start_with(_binding(tmp_path), returncode=1)
    assert error is not None
    assert order == ["tmux:display-message", "hook:start", "tmux:respawn-pane", "rearm:True"]  # T-7639 probe first


def test_m2_no_server_reconciles_after_its_preflight(tmp_path):
    binding = _binding(tmp_path)
    with mock.patch.object(rc, "_default_tmux_server_pid", return_value=None), mock.patch.object(
        rc, "_session_chronicle_end", return_value={"status": "ok"}
    ) as hook, mock.patch.object(rc, "_prepare_runtime_scope"), mock.patch.object(
        rc, "_start_new_server_in_scope", return_value=mock.Mock(returncode=0, stdout="", stderr="")
    ), mock.patch.object(codex_adapter_module, "ensure_project_trusted"), mock.patch.object(
        codex_adapter_module, "ensure_update_check_disabled"
    ), mock.patch.object(codex_adapter_module, "ensure_model_migration_prompts_hidden"), mock.patch.object(
        codex_adapter_module, "ensure_worker_guard_hook"
    ):
        rc._start_runtime(binding, _Adapter(binding), replace=False)
    assert hook.call_args.kwargs["cause"] == "start"


def test_h2_failure_does_not_change_the_attempt_record(tmp_path, monkeypatch):
    monkeypatch.setenv(rc.SESSION_CHRONICLE_HOOKS_ENV, "on")
    monkeypatch.setattr(rc, "_SESSION_CHRONICLE_RUNNER", mock.Mock(side_effect=RuntimeError("boom")))
    binding = _stateless_binding(tmp_path, harness="claude", profile="anthropic-code")

    def fake_start(b):
        return (rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False),
                rc.RuntimeHandle(b.launch, b.controller.tmux, None, rc._utc_now()))

    result = rc.controller_main(
        "orchestrator", candidates=[binding], state_root=tmp_path, sleep=lambda s: None,
        start_runtime_fn=fake_start, block_until_death_fn=lambda b: None,
        persist_record_fn=lambda *a, **k: "persisted",
    )
    assert result == 0
    attempt = rc.load_last_attempt("orchestrator", "claude--anthropic-code", state_root=tmp_path)
    assert attempt["failure_class"] == "process_death"


def test_session_chronicle_is_in_the_runtime_source_manifest():
    assert "tools/session_chronicle.py" in rc.RUNTIME_SOURCE_HASH_PATHS
    assert "tools/chronicle.py" in rc.RUNTIME_SOURCE_HASH_PATHS
    assert "tools/chronicle_export.py" in rc.RUNTIME_SOURCE_HASH_PATHS  # T-6118: imported at session end
    assert "tools/appserver_seats.py" in rc.RUNTIME_SOURCE_HASH_PATHS
    # T-6155: session end resolves the native transcript through integration.py's resolvers.
    assert "tools/harness_adapter/integration.py" in rc.RUNTIME_SOURCE_HASH_PATHS


def test_t5622_sleep_is_an_accepted_chronicle_cause_and_not_a_death():
    from tools import session_chronicle
    assert "sleep" in session_chronicle.CAUSES
    assert rc._SESSION_END_CAUSE_BY_OUTCOME["SeatSleepOutcome"] == "sleep"
    # only a drain outcome relabels; a bare death (None) and unknown outcomes stay death
    assert rc._SESSION_END_CAUSE_BY_OUTCOME.get("NoneType", "death") == "death"


def test_t5622_sleep_end_is_not_counted_as_a_respawn_loop_death(tmp_path, monkeypatch):
    from tools import channel_liveness_monitor as clm
    recs = [
        {"event": "chronicle_session_end", "cause": "sleep", "recorded_at": "2026-11-04T00:00:00Z", "transition_id": "a"},
        {"event": "chronicle_session_end", "cause": "death", "recorded_at": "2026-11-04T00:00:01Z", "transition_id": "b"},
    ]
    monkeypatch.setattr(clm, "_respawn_evidence_records", lambda *a, **k: recs)
    monkeypatch.setattr(clm, "_runtime_state_path_for_agent", lambda *a, **k: None)
    now = clm._iso_epoch("2026-11-04T00:00:10Z")
    assert clm._session_deaths_in_window("orchestrator", now, 3600) == 1


# ------------------------------------------------------------------ T-6158: a death inside a drain
_T6158_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _t6158_plant_deep_sleep(root: Path, persona: str = "recovery") -> None:
    from tools import harness_state as hs
    now = datetime.now(timezone.utc)
    ts = now.strftime(_T6158_FMT)
    hs.write_seat_state(persona, {
        "schema": hs.SCHEMA_SEAT_STATE, "persona": persona, "state": "deep-sleep", "phase": "draining",
        "phase_ts": ts, "set_ts": ts, "set_by": "operator:t", "owner": "operator", "reason": "t6158",
        "ticket": None, "expires": (now + timedelta(hours=5)).strftime(_T6158_FMT),
        "indefinite": False, "telegram_dark_ack": False, "pre_expiry_notified": False,
        "ledger_entry": "e", "drain_started_ts": ts,
    }, root=root)


def _t6158_one_cycle(tmp_path, monkeypatch, *, block_result, plant_during_start):
    from tools import seat_state
    root = tmp_path / "state"
    personas = root / "personas"
    (personas / "recovery").mkdir(parents=True)
    monkeypatch.setattr(seat_state, "DEFAULT_OOM_HOLDS", tmp_path / "no-oom-holds.json")
    monkeypatch.setattr(rc, "_seat_sleep_session_alive", lambda *a, **k: False)
    binding = _binding(personas, harness="claude", profile="primary")
    causes: list[str] = []

    def start(b):
        if plant_during_start:  # the record lands after the sleep gate, while the session runs
            _t6158_plant_deep_sleep(root)
        return (rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False),
                rc.RuntimeHandle(b.launch, b.controller.tmux, None, rc._utc_now()))

    def hook(b, *, cause, context=None, state_root=None, stage_if_dead=False, incoming=False):
        causes.append(cause)

    with mock.patch.object(rc, "_session_chronicle_end", side_effect=hook):
        result = rc.controller_main(
            "recovery", candidates=[binding], state_root=personas, sleep=lambda s: None,
            start_runtime_fn=start, block_until_death_fn=lambda b: block_result,
            persist_record_fn=lambda *a, **k: "persisted",
        )
    assert result == 0
    attempt = rc.load_last_attempt("recovery", rc._binding_runtime_slug(binding), state_root=personas)
    log = rc._evidence_log_path("recovery", personas)
    events = [json.loads(line)["event"] for line in log.read_text().splitlines()] if log.exists() else []
    return causes, attempt, events


def test_t6158_a_death_after_the_sleep_record_but_before_the_check_chronicles_sleep(tmp_path, monkeypatch):
    causes, attempt, events = _t6158_one_cycle(tmp_path, monkeypatch, block_result=None, plant_during_start=True)
    assert causes == ["sleep"]
    # the success record is unchanged: the same classification still makes it a success
    assert attempt["outcome"] == "success" and not attempt.get("failure_class")
    assert "sleep_end_observed" in events


def test_t6158_a_real_crash_with_no_sleep_record_still_chronicles_death(tmp_path, monkeypatch):
    causes, attempt, events = _t6158_one_cycle(tmp_path, monkeypatch, block_result=None, plant_during_start=False)
    assert causes == ["death"]
    assert attempt["outcome"] == "failed" and attempt["failure_class"] == "process_death"
    assert "sleep_end_observed" not in events


def test_t6158_the_seat_sleep_outcome_path_still_chronicles_sleep(tmp_path, monkeypatch):
    causes, attempt, events = _t6158_one_cycle(
        tmp_path, monkeypatch, block_result=rc.SeatSleepOutcome(drain_outcome="handoff"), plant_during_start=False)
    assert causes == ["sleep"]
    assert attempt["outcome"] == "success" and not attempt.get("failure_class")
    assert "controller_observed_seat_sleep" in events


# ------------------------------------------------------------------ T-7917: the OUTGOING identity
def _write_runtime_record(root: Path, **doc) -> Path:
    path = rc._persona_state("recovery", root) / "runtime.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"persona": "recovery", **doc}))
    return path


def _h1_argv(binding, root, hooks_on_calls, *, incoming=True) -> list[str]:
    rc._session_chronicle_end(binding, cause="start", state_root=root, incoming=incoming)
    return hooks_on_calls[-1][0]


def _flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def test_h1_claude_to_codex_passes_the_outgoing_claude_identity_not_the_incoming_codex(tmp_path, hooks_on):
    calls, _ = hooks_on
    _write_runtime_record(tmp_path, harness="claude", launch_cwd="/home/x/pantheon-config",
                          native_session_ids=["7c1e7d1e-0a5c-4d6e-9d2a-0c1a2b3c4d5e"])
    argv = _h1_argv(_binding(tmp_path, harness="codex"), tmp_path, calls)
    assert _flag(argv, "--harness") == "claude"
    assert _flag(argv, "--cwd") == "/home/x/pantheon-config"
    assert str(tmp_path) not in (_flag(argv, "--cwd"),)


def test_h1_codex_to_claude_passes_the_outgoing_codex_identity(tmp_path, hooks_on):
    calls, _ = hooks_on
    _write_runtime_record(tmp_path, harness="codex", launch_cwd="/home/x/codex-cwd",
                          native_session_ids=["019b0000-1111-7222-8333-444455556666"])
    argv = _h1_argv(_binding(tmp_path, harness="claude"), tmp_path, calls)
    assert _flag(argv, "--harness") == "codex" and _flag(argv, "--cwd") == "/home/x/codex-cwd"


def test_h1_legacy_record_keeps_the_incoming_cwd_only_when_the_harness_is_unchanged(tmp_path, hooks_on):
    calls, _ = hooks_on
    _write_runtime_record(tmp_path, harness="claude")  # a record from before T-7917: no launch_cwd
    same = _h1_argv(_binding(tmp_path, harness="claude"), tmp_path, calls)
    assert _flag(same, "--harness") == "claude" and _flag(same, "--cwd") == str(tmp_path)
    across = _h1_argv(_binding(tmp_path, harness="codex"), tmp_path, calls)
    assert _flag(across, "--harness") == "claude" and "--cwd" not in across


def test_h1_without_any_record_names_no_harness_or_cwd(tmp_path, hooks_on):
    calls, _ = hooks_on
    argv = _h1_argv(_binding(tmp_path, harness="codex"), tmp_path, calls)
    assert "--harness" not in argv and "--cwd" not in argv


def test_h2_still_passes_the_ending_binding_identity(tmp_path, hooks_on):
    calls, _ = hooks_on
    _write_runtime_record(tmp_path, harness="codex", launch_cwd="/elsewhere")  # possibly stale: H2 ignores it
    argv = _h1_argv(_binding(tmp_path, harness="claude"), tmp_path, calls, incoming=False)
    assert _flag(argv, "--harness") == "claude" and _flag(argv, "--cwd") == str(tmp_path)


# ------------------------------------------------------------------ T-7917: the id recorded at start
def _launch_claude_argv(binding) -> tuple[tuple[str, ...], "rc.RuntimeStart"]:
    seen: dict[str, tuple[str, ...]] = {}

    def start_new_server(target, *, cwd, command_argv, scope_unit, account_home, context=None):
        seen["argv"] = tuple(command_argv)
        return mock.Mock(returncode=0, stderr="", stdout="")

    with mock.patch.object(rc, "_default_tmux_server_pid", return_value=None), mock.patch.object(
        rc, "_prepare_runtime_scope"
    ), mock.patch.object(rc, "_start_new_server_in_scope", side_effect=start_new_server):
        started = rc._start_runtime(binding, _Adapter(binding), replace=False)
    return seen["argv"], started


def test_claude_launch_argv_session_id_equals_the_recorded_id(tmp_path):
    import uuid as _uuid

    binding = _binding(tmp_path, harness="claude")
    argv, started = _launch_claude_argv(binding)
    sid = argv[argv.index("--session-id") + 1]
    assert str(_uuid.UUID(sid)) == sid and started.native_session_id == sid
    boundary = rc._utc_now()
    prov = rc.RuntimeSourceProvenance("rev", {}, "sha", boundary, boundary)
    handle = rc.RuntimeHandle(binding.launch, binding.controller.tmux, None, boundary)
    assert rc._persist_runtime_record_on_launch(
        binding, started, handle, boundary_at=boundary, state_root=tmp_path,
        provenance_fn=lambda **kw: prov) == "persisted"
    record = json.loads((rc._persona_state("recovery", tmp_path) / "runtime.json").read_text())
    assert record["native_session_ids"] == [sid] and record["launch_cwd"] == str(tmp_path)


def test_every_launch_mints_a_fresh_session_id(tmp_path):
    """claude refuses an id that already has a transcript: a respawn, a retry after a failed readiness
    check and a fallback return all launch through _start_runtime, which mints per call."""
    binding = _binding(tmp_path, harness="claude")
    ids = {_launch_claude_argv(binding)[1].native_session_id for _ in range(3)}
    assert len(ids) == 3 and None not in ids


def test_codex_launch_carries_no_session_id_flag_and_no_minted_id(tmp_path):
    binding = _binding(tmp_path, harness="codex")
    argv, started = _launch_claude_argv(binding)
    assert "--session-id" not in argv and started.native_session_id is None


def test_codex_appserver_thread_id_is_recorded_once_ready(tmp_path):
    binding = _binding(tmp_path, harness="codex")
    adapter = mock.Mock()
    adapter.appserver_ready_thread_id.return_value = "019b0000-1111-7222-8333-444455556666"
    start = rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False)
    assert rc._native_session_ids_for_record(
        binding, start, state_root=tmp_path, adapter=adapter) == ["019b0000-1111-7222-8333-444455556666"]
    assert rc._with_ready_native_session_id(start, adapter).native_session_id == "019b0000-1111-7222-8333-444455556666"
    adapter.appserver_ready_thread_id.return_value = None  # TUI codex / receipt not valid
    assert rc._native_session_ids_for_record(binding, start, state_root=tmp_path, adapter=adapter) == []


def test_attach_carries_the_prior_records_ids_only_for_the_same_runtime(tmp_path):
    binding = _binding(tmp_path, harness="claude")
    attached = rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False, attached=True)
    boundary = rc._utc_now()
    prov = rc.RuntimeSourceProvenance("rev", {}, "sha", boundary, boundary)
    handle = rc.RuntimeHandle(binding.launch, binding.controller.tmux, None, boundary)
    argv, started = _launch_claude_argv(binding)
    rc._persist_runtime_record_on_launch(binding, started, handle, boundary_at=boundary,
                                         state_root=tmp_path, provenance_fn=lambda **kw: prov)
    assert rc._native_session_ids_for_record(binding, attached, state_root=tmp_path) == [started.native_session_id]
    other = _binding(tmp_path, harness="codex")  # the record is another runtime's: nothing carried
    assert rc._native_session_ids_for_record(other, attached, state_root=tmp_path) == []


# ------------------------------------------------------------------ T-7917: reconcile
def test_reconcile_ids_come_from_the_live_process_argv_first():
    sid = "7c1e7d1e-0a5c-4d6e-9d2a-0c1a2b3c4d5e"
    binding = _binding(Path("/nonexistent-t7917"), harness="claude")
    assert rc._reconciled_native_session_ids(
        binding, {}, ["claude", "--session-id", sid], 1, proc_root=Path("/nonexistent")) == [sid]
    assert rc._reconciled_native_session_ids(
        binding, {}, ["claude", f"--session-id={sid}"], 1, proc_root=Path("/nonexistent")) == [sid]
    assert rc._argv_session_id(["claude", "--", "--session-id", sid]) is None
    assert rc._argv_session_id(["claude", "--session-id", "not-a-uuid"]) is None


def _fake_proc(root: Path, pid: int, *, started_at: datetime, btime: int = 1_000_000) -> None:
    ticks = int((started_at.timestamp() - btime) * os.sysconf("SC_CLK_TCK"))
    (root / str(pid)).mkdir(parents=True)
    fields = ["S"] + ["0"] * 18 + [str(ticks)] + ["0"] * 5
    (root / str(pid) / "stat").write_text(f"{pid} (claude) " + " ".join(fields) + "\n")
    (root / "stat").write_text(f"cpu 0 0 0\nbtime {btime}\n")


def test_reconcile_carries_prior_ids_only_when_the_record_postdates_the_process(tmp_path):
    binding = _binding(tmp_path, harness="claude")
    target = rc._target_text(binding.controller.tmux)
    proc_started = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    _fake_proc(tmp_path, 4242, started_at=proc_started)
    prior = {"harness": "claude", "tmux_target": target, "native_session_ids": ["abcd-1234"],
             "started_at": rc._iso(proc_started + timedelta(seconds=3))}
    # same runtime (config drift): the record was written after this process started
    assert rc._reconciled_native_session_ids(binding, prior, ["claude"], 4242, proc_root=tmp_path) == ["abcd-1234"]
    # an EARLIER process's record predates it: unproven
    old = {**prior, "started_at": rc._iso(proc_started - timedelta(hours=2))}
    assert rc._reconciled_native_session_ids(binding, old, ["claude"], 4242, proc_root=tmp_path) is None
    # another harness, another target, no ids, or an unreadable process start prove nothing
    assert rc._reconciled_native_session_ids(binding, {**prior, "harness": "codex"}, ["claude"], 4242,
                                             proc_root=tmp_path) is None
    assert rc._reconciled_native_session_ids(binding, {**prior, "tmux_target": "x:y.0"}, ["claude"], 4242,
                                             proc_root=tmp_path) is None
    assert rc._reconciled_native_session_ids(binding, {**prior, "native_session_ids": []}, ["claude"], 4242,
                                             proc_root=tmp_path) is None
    assert rc._reconciled_native_session_ids(binding, prior, ["claude"], 9999, proc_root=tmp_path) is None
