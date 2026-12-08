from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.germinate.cli import main
from tools.germinate.engine import cli as engine_cli
from tools.germinate.engine.backend import SimulatedHostBackend, SimulatedKill
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator

# owner alice: test_context_flag_... invokes as account alice, and C6 requires a seat op's owner to match it
OPS = {"install": [H.dir_op("op-1", "/srv/c", owner="alice"), H.file_op("op-2", "/srv/c/a.conf", "hi\n", owner="alice")]}


@pytest.fixture
def setup(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, digest = H.write_contract(repo, "comp-a", ops=OPS)
    H.make_checkout(repo, [H.row("comp-a", digest)])
    sim_root = tmp_path / "sim"
    SimulatedHostBackend(sim_root).simulate_postboot()
    return ["--repo-root", str(repo), "--simulated-host-root", str(sim_root)], sim_root


def _result(out: str):
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line["result"] for line in lines if "result" in line][-1]


def test_plan_apply_status_verify_round_trip(setup, capsys):
    common, sim_root = setup
    assert main(["plan", "install", "--system", "comp-a", *common]) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert main(["apply", "install", "--system", "comp-a", "--plan-digest", digest, *common]) == 0
    [outcome] = _result(capsys.readouterr().out)
    assert outcome["state"] == "SATISFIED"
    assert main(["status", *common]) == 0
    assert _result(capsys.readouterr().out)[0]["runs"]["system/install"]["run_id"] == outcome["run_id"]
    assert main(["verify", "--system", "comp-a", *common]) == 0
    SimulatedHostBackend(sim_root).seed_file("/srv/c/a.conf", "drift\n")
    capsys.readouterr()
    assert main(["verify", "--system", "comp-a", *common]) == 1


def _verify_args(system="host-substrate"):
    return argparse.Namespace(seat=None, system=system)


def _verify_result(report_marker=False, *, component="host-substrate", ok=True):
    invariants = {"ok": ok, "state": "ready", "results": []}
    if report_marker is not False:
        invariants["identity_report"] = report_marker
    return {"component": component, "run_id": "run-1", "ok": ok,
            "checks": [], "invariants": invariants}


def test_verify_cli_emits_one_host_identity_summary_and_preserves_json_and_exit(capsys):
    report = {"drift": [{}, {}, {}, {}], "could_not_ask": [],
              "could_not_ask_count": {"a": 0, "b": 0, "c": 0, "d": 0}}
    result = _verify_result(report)
    engine = SimpleNamespace(verify=lambda scope, system: [result])
    assert engine_cli._verify(engine, _verify_args()) == 0
    captured = capsys.readouterr()
    assert captured.err == "HS-identity: drift=4 could_not_ask=0 seats=4\n"
    assert _result(captured.out) == [result]


def test_verify_cli_does_not_consult_informational_rows_for_authority_or_summary(capsys):
    base_report = {"drift": [], "could_not_ask": [], "could_not_ask_count": {"seat": 0}}

    def invoke(report):
        result = _verify_result(report)
        engine = SimpleNamespace(verify=lambda scope, system: [result])
        rc = engine_cli._verify(engine, _verify_args())
        captured = capsys.readouterr()
        [emitted] = _result(captured.out)
        authority = (emitted["ok"], emitted["invariants"]["ok"],
                     emitted["invariants"]["state"], emitted["invariants"]["results"])
        return rc, captured.err, authority, emitted

    baseline = invoke(base_report)
    info_report = dict(base_report, informational=[
        {"role": "role-seat", "account": "seat", "code": "exempt-by-design",
         "field": "groups", "detail": "access is real through the primary gid"}])
    with_info = invoke(info_report)
    assert with_info[:3] == baseline[:3] == (
        0, "HS-identity: drift=0 could_not_ask=0 seats=1\n", (True, True, "ready", []))
    assert with_info[3]["invariants"]["identity_report"] == info_report


@pytest.mark.parametrize(
    "report",
    [None, {}, {"drift": {}, "could_not_ask": [], "could_not_ask_count": {}},
     {"drift": [], "could_not_ask": {}, "could_not_ask_count": {}},
     {"drift": [], "could_not_ask": [], "could_not_ask_count": []}],
)
def test_verify_cli_marks_the_whole_informational_report_malformed(report, capsys):
    result = _verify_result(report)
    engine = SimpleNamespace(verify=lambda scope, system: [result])
    assert engine_cli._verify(engine, _verify_args()) == 0
    captured = capsys.readouterr()
    assert captured.err == "HS-identity: malformed\n"
    assert _result(captured.out) == [result]


def test_verify_cli_emits_no_summary_for_other_components_or_absent_report(capsys):
    results = [_verify_result(component="mailbox"), _verify_result()]
    engine = SimpleNamespace(verify=lambda scope, system: results)
    assert engine_cli._verify(engine, _verify_args(system=None)) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert _result(captured.out) == results


def test_apply_with_a_stale_digest_is_refused(setup, capsys):
    common, _ = setup
    assert main(["apply", "install", "--all", "--plan-digest", "sha256:" + "0" * 64, *common]) == 1
    assert "plan-digest-mismatch" in capsys.readouterr().err


def test_rollback_via_cli(setup, capsys):
    common, sim_root = setup
    main(["plan", "install", "--system", "comp-a", *common])
    digest = _result(capsys.readouterr().out)["plan_digest"]
    backend = SimulatedHostBackend(sim_root)
    # inject the failure through the persisted-state-free path: a conflicting unmanaged file
    backend.seed_file("/srv/c/a.conf", "someone else's file\n")
    assert main(["apply", "install", "--system", "comp-a", "--plan-digest", digest, *common]) == 1
    err = capsys.readouterr().err
    run_id = err.split("run ")[1].split(" ")[0]
    assert main(["rollback", "--run", run_id, *common]) == 0
    assert _result(capsys.readouterr().out)["state"] == "ROLLED_BACK"
    assert SimulatedHostBackend(sim_root).entry("/srv/c") is None


def _wedged_rolling_back(setup):
    common, sim_root = setup
    eng = Engine.from_checkout(sim_root, repo_root=Path(common[1]))
    eng.backend.faults.fail = {"op-2"}
    plan = eng.plan("install", "system", "comp-a")
    with pytest.raises(EngineRefusal, match="halted"):
        eng.apply("install", "system", "comp-a", plan_digest=plan.digest)
    claim = coordinator.read_claim(eng.backend.gates_root, "sim", "comp-a")
    run_id = claim["run_id"]

    def die(_mutation):
        raise SimulatedKill("executor died during rollback")

    eng.backend.rollback_mutation = die
    with pytest.raises(SimulatedKill):
        eng.rollback(run_id)
    eng.backend.save()
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        assert handle.read_record()["state"] == "ROLLING_BACK"
    return common, sim_root, run_id, claim


def test_reconcile_via_cli_settles_a_genuine_rolling_back_run_then_rollback_finishes(setup, capsys):
    common, sim_root, run_id, _claim = _wedged_rolling_back(setup)
    assert main(["reconcile", "--run", run_id, "--executor-dead", *common]) == 0
    assert _result(capsys.readouterr().out)["state"] == "ROLLBACK_INCOMPLETE"
    assert main(["rollback", "--run", run_id, *common]) == 0
    assert _result(capsys.readouterr().out)["state"] == "ROLLED_BACK"
    assert SimulatedHostBackend(sim_root).entry("/srv/c") is None


def test_reconcile_via_cli_non_operator_is_typed_refused_without_moving_record_or_claim(setup, capsys):
    common, sim_root, run_id, claim = _wedged_rolling_back(setup)
    assert main(["reconcile", "--run", run_id, "--executor-dead", *common, "--context", "scheduled"]) == 1
    assert "refused: context-refused:" in capsys.readouterr().err
    fresh = Engine.from_checkout(sim_root, repo_root=Path(common[1]))
    store, tup = fresh._find_run(run_id)
    with store.open(tup) as handle:
        assert handle.read_record()["state"] == "ROLLING_BACK"
    assert coordinator.read_claim(fresh.backend.gates_root, "sim", "comp-a") == claim


def test_reconcile_via_cli_requires_executor_dead_acknowledgement(setup, capsys):
    common, _sim_root = setup
    with pytest.raises(SystemExit) as info:
        main(["reconcile", "--run", "run-1", *common])
    assert info.value.code == 2
    assert "--executor-dead" in capsys.readouterr().err


def test_reconcile_handler_forwards_a_false_executor_dead_acknowledgement(setup):
    common, sim_root = setup
    eng = Engine.from_checkout(sim_root, repo_root=Path(common[1]))
    args = argparse.Namespace(run="run-1", executor_dead=False)
    with pytest.raises(EngineRefusal) as info:
        engine_cli._reconcile(eng, args)
    assert info.value.code == "liveness-unknown"


def test_simulated_host_root_is_required(capsys):
    with pytest.raises(SystemExit) as info:
        main(["plan", "install", "--all"])
    assert info.value.code == 2


@pytest.mark.parametrize("root", ["/var/lib/pantheon/germinate", "/var/lib/pantheon-germinate/standing", "/run/pantheon/germinate", "/etc/sim"])
def test_production_roots_are_refused(root, capsys):
    assert main(["status", "--simulated-host-root", root]) == 1
    assert "production prefix" in capsys.readouterr().err


def test_no_postboot_refuses(tmp_path, capsys):
    assert main(["status", "--simulated-host-root", str(tmp_path / "fresh")]) == 1
    assert "postboot-unmet" in capsys.readouterr().err


def test_seat_scope_flag(setup, capsys):
    common, _ = setup
    with pytest.raises(SystemExit) as info:
        main(["plan", "install", "--seat", "orchestrator", "--system", "comp-a", *common])
    assert info.value.code == 2  # scopes are mutually exclusive
    capsys.readouterr()
    assert main(["plan", "install", "--seat", "orchestrator", *common]) == 0
    assert _result(capsys.readouterr().out)["nodes"] == ["comp-a"]
    assert main(["plan", "install", "--seat", "Not/A/Seat", *common]) == 1


def test_registry_group_is_unchanged(setup, capsys):
    common, _ = setup
    repo = common[1]
    assert main(["registry", "validate", "--repo-root", repo, "--today", "2026-10-17"]) == 0


def test_sim_init_then_end_to_end(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    _p, digest = H.write_contract(repo, "comp-a", ops=OPS, desired_schema={"channel": {"enum": ["stable", "edge"]}})
    H.make_checkout(repo, [H.row("comp-a", digest)])
    sim_root = tmp_path / "e2e"
    common = ["--repo-root", str(repo), "--simulated-host-root", str(sim_root)]
    assert main(["sim", "init", "--simulated-host-root", str(sim_root)]) == 0
    assert _result(capsys.readouterr().out)["postboot"] == "simulated"
    assert main(["plan", "install", "--system", "comp-a", "--set", "channel=edge", *common]) == 0
    digest = _result(capsys.readouterr().out)["plan_digest"]
    assert main(["apply", "install", "--system", "comp-a", "--set", "channel=edge", "--plan-digest", digest, *common]) == 0
    assert _result(capsys.readouterr().out)[0]["state"] == "SATISFIED"
    assert main(["verify", "--all", *common]) == 0
    capsys.readouterr()
    assert main(["plan", "install", "--system", "comp-a", "--set", "channel=nightly", *common]) == 1
    assert "inputs-refused" in capsys.readouterr().err
    assert main(["plan", "install", "--system", "comp-a", "--from-rev", "a", *common]) == 1
    assert "go together" in capsys.readouterr().err


def test_sim_init_refuses_production_roots(capsys):
    assert main(["sim", "init", "--simulated-host-root", "/run/pantheon/sim"]) == 1
    assert "production prefix" in capsys.readouterr().err


def test_corrupt_run_record_is_a_typed_refusal(setup, capsys):
    common, sim_root = setup
    main(["plan", "install", "--system", "comp-a", *common])
    digest = _result(capsys.readouterr().out)["plan_digest"]
    main(["apply", "install", "--system", "comp-a", "--plan-digest", digest, *common])
    capsys.readouterr()
    [record] = list((sim_root / "run-state").rglob("record.json"))
    record.write_bytes(record.read_bytes().replace(b'"SATISFIED"', b'"BOGUS"'))
    assert main(["status", *common]) == 1
    assert "run-state-refused" in capsys.readouterr().err


def test_context_flag_defaults_to_operator_and_parses(setup, monkeypatch):
    from tools.germinate.engine import cli as engine_cli

    seen = []
    real = engine_cli._engine

    def spy(args):
        eng = real(args)
        seen.append((eng.context.kind, eng.context.account))
        return eng

    monkeypatch.setattr(engine_cli, "_engine", spy)
    common, _ = setup
    assert main(["plan", "install", "--system", "comp-a", *common]) == 0
    assert main(["plan", "install", "--system", "comp-a", *common, "--context", "scheduled", "--invoking-account", "alice"]) == 0
    assert seen == [("operator", None), ("scheduled", "alice")]


def test_invalid_context_value_exits_non_zero(setup, capsys):
    common, _ = setup
    with pytest.raises(SystemExit) as exc:
        main(["plan", "install", "--system", "comp-a", *common, "--context", "cron"])
    assert exc.value.code != 0
    assert "--context" in capsys.readouterr().err
