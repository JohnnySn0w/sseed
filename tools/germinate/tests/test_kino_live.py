"""T-6587 PR-2: the live kino leg's unit, parity, guard and engine tests (no prod kino, ever).

* A ``FakeKinoPort`` (the real ``AutodeployPort`` with every host operation replaced by an
  in-memory fake; the flock, the marker and the last-sha file stay REAL but point at tmp paths) drives
  ``KinoOrganLive`` for the per-leg unit tests and a PARITY table against ``KinoOrganSim``.
* The dark structure (pin literal False, nothing imports ``kino_live``/``kino_operator``, no
  subprocess import, HANDLERS unchanged, digests unchanged), the lock/state environment rules, and the
  backend's structural refusals.
* The ENGINE route over the real backend (``World.live_engine``): plan, apply, halt, ``rollback_on_halt``,
  remove refusal. The sandbox keeps every command inside the tmp root (see kino_live_harness.py).

An autouse fixture points the deploy lock and the state dir at tmp paths and clears the reconcile channel
and the autodeploy flag, so no test takes /tmp/kino_pwa_autodeploy.lock or touches ~/.local/state/pantheon.
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import kino_pwa_autodeploy as AD
from tools.germinate import kino_live as KL
from tools.germinate.components import kino as planner
from tools.germinate.components.kino_handlers import HANDLERS, KinoOrganSim
from tools.germinate.engine.components import discover, load_repo_op_registry
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.registry.validate import REGISTRY_REL
from tools.germinate.tests.kino_live_harness import REPO_ROOT, UNIT, World, install_op
from tools.persona_installer import InstallOperation, OperationFailed

A, B, C = "a" * 40, "b" * 40, "c" * 40
GERMINATE = REPO_ROOT / "tools" / "germinate"
agent_recovery = SimpleNamespace(pw_name="agent-recovery", pw_dir="/nonexistent-home")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "deploy.lock"))
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def _registry():
    return load_repo_op_registry(REPO_ROOT)


class _NoRunner:
    """A runner that must never be called."""

    def __init__(self):
        self.calls = []

    def run(self, argv, **_kw):
        self.calls.append(list(argv))
        raise AssertionError(f"no command may run here: {argv}")


# =======================================================================================================
# FakeKinoPort: the real port, host operations in memory
# =======================================================================================================


class FakeKinoPort(KL.AutodeployPort):
    """Host operations in memory, with counted faults (fail N times). Flock, marker and last-sha are REAL (tmp)."""

    def __init__(self, lockfile: str) -> None:
        super().__init__(_NoRunner(), lockfile=lockfile, source_dir="/fake/checkout", deploy_dir="/fake/opt", stage_root="/fake/stage")
        self.active, self.present, self.head, self.tree = True, True, A, A
        self.known = [A, B, C]
        self.reconcile = {"authorized_sha": B, "consumed": False}
        self.faults = {"build": 0, "smoke": 0, "rsync": 0, "restart": 0, "is_active": 0, "rollback_smoke": 0, "floor": 0, "install": 0}
        self.restarts = 0
        self.built: str | None = None
        self.stage_tree: dict[str, str] = {}
        self.stages: set[str] = set()
        self.calls: list[str] = []

    def _trip(self, name: str) -> bool:
        if self.faults.get(name):
            self.faults[name] -= 1
            return True
        return False

    # observation
    def service_active(self): return self.active
    def unit_text(self): return UNIT
    def deploy_present(self): return self.present
    def checkout_head(self): return self.head
    def known_shas(self): return list(self.known)
    def reconcile_state(self): return dict(self.reconcile)

    # advance
    def advance(self, target):
        self.calls.append("advance")
        rec = self.reconcile
        if rec["authorized_sha"] != target:
            return False, f"authorization is {rec['authorized_sha']}"
        if rec["consumed"]:
            return False, "receipt consumed"
        self.head, rec["consumed"] = target, True
        return True, ""

    # gated stages
    def build(self, directory=None):
        self.calls.append("build" if directory is None else "stage-build")
        if directory is None:
            if self._trip("build"):
                return False, "fake build failed (rc=1)"
            self.built = self.head
        return True, ""

    def smoke(self, directory=None):
        self.calls.append("smoke" if directory is None else "stage-smoke")
        if directory is None:
            if self._trip("smoke") or self.built != self.head:
                return False, "fake smoke:build failed"
        elif self._trip("rollback_smoke"):
            return False, "fake smoke:build failed on the rollback build"
        return True, ""

    def rsync(self, directory=None):
        self.calls.append("rsync" if directory is None else "stage-rsync")
        if self._trip("rsync"):
            return False, "fake rsync failed (rc=23)"
        self.tree = self.built if directory is None else self.stage_tree[directory]
        return True, ""

    def restart(self):
        self.calls.append("restart")
        if self._trip("restart"):
            self.active = False
            return False, "fake systemctl restart kino failed (rc=1)"
        self.restarts += 1
        return True, ""

    def verify_active(self):
        self.calls.append("verify_active")
        if self._trip("is_active"):
            return False, "fake is-active timeout"
        self.active = True
        return True, "active"

    # the flock and the marker stay REAL (tmp); they are only logged, so the ordering is provable
    @contextlib.contextmanager
    def lock(self):
        with super().lock():
            self.calls.append("lock-acquire")
            try:
                yield
            finally:
                self.calls.append("lock-release")

    def write_hold(self, bad_sha, to_sha):
        self.calls.append("write_hold")
        super().write_hold(bad_sha, to_sha)

    # the stage
    def new_stage(self, prev):
        self.calls.append("new_stage")
        if self._trip("floor"):
            raise KL.StageError("free space is below the floor (fake)")
        stage = KL.Stage(f"/fake/stage/{prev[:12]}-feedc0de", prev)
        self.stages.add(stage.path)
        return stage

    def fill_stage(self, stage):
        self.calls.append("fill_stage")
        if self._trip("install"):
            raise KL.StageError("bun install --frozen-lockfile failed (fake)")
        self.stage_tree[stage.path] = stage.prev

    def remove_stage(self, stage):
        self.calls.append("remove_stage")
        self.stages.discard(stage.path)
        return True, ""


def _live(tmp_path):
    port = FakeKinoPort(str(tmp_path / "deploy.lock"))
    handler = KL.KinoOrganLive(port, KL.JsonStore(tmp_path / "organ-state.json"))
    handler.state["tree"] = A
    AD._write_last_sha(A)
    return handler, port


# =======================================================================================================
# Parity with the simulated organ on a shared scenario table
# =======================================================================================================


class SimRig:
    def __init__(self, _tmp_path):
        self.h = KinoOrganSim()
        state = self.h.dump_state()
        state["service"].update(active=True, unit_text=UNIT)
        state["deploy"].update(present=True, sha=A, tree=A)
        state["checkout"]["head"] = A
        state["known_shas"] = [A, B, C]
        state["timer_state_sha"] = A
        state["reconcile"].update(authorized_sha=B, consumed=False)
        self.h.load_state(state)
        self.mutation = None

    def fault(self, **faults):
        state = self.h.dump_state()
        state["faults"].update(faults)
        self.h.load_state(state)

    def consume(self):
        state = self.h.dump_state()
        state["reconcile"]["consumed"] = True
        self.h.load_state(state)

    def project(self):
        st = self.h.state
        hold = st["rollback_hold"]
        return {
            "deploy": st["deploy"]["sha"], "timer": st["timer_state_sha"], "hold": hold and {"from": hold["from"], "to": hold["to"]},
            "active": st["service"]["active"], "restarts": st["service"]["restarts"], "txn": bool(st["txn"]),
            "head": st["checkout"]["head"], "consumed": st["reconcile"]["consumed"],
        }


class LiveRig:
    def __init__(self, tmp_path):
        self.h, self.port = _live(tmp_path)
        self.mutation = None

    def fault(self, **faults):
        self.port.faults.update(faults)

    def consume(self):
        self.port.reconcile["consumed"] = True

    def project(self):
        hold = AD.read_rollback_hold()
        deployed = AD._read_last_sha()
        return {
            "deploy": deployed, "timer": deployed, "hold": {"from": hold.bad_sha, "to": hold.to_sha} if hold.status == "held" else None,
            "active": self.port.active, "restarts": self.port.restarts, "txn": bool(self.h.state["txn"]),
            "head": self.port.head, "consumed": self.port.reconcile["consumed"],
        }


def _exit_code(exc):
    match = re.search(r"\(exit (\d+)\)", str(exc))
    return int(match.group(1)) if match else None


def _plan(rig, leg, frm=A, to=B):
    request = {"source_rev_from": frm, "source_rev_to": to, "observed": {"kino-organ": rig.h.observe("kino", "system")}}
    fn = {"update": planner.plan_update, "install": planner.plan_install}[leg]
    return [install_op(op) for op in fn(request)]


def _run_ops(rig, ops):
    verified = []
    for op in ops:
        pre = rig.h.preflight(op)
        if not pre.ok:
            return ("preflight-refused", op.kind)
        mutation = rig.h.rollback_intent(op)
        if op.kind == "kino.update-deploy":
            rig.mutation = mutation
        try:
            rig.h.execute(op)
        except RuntimeError as exc:
            return ("failed", op.kind, _exit_code(exc))
        verified.append(rig.h.verify_operation(op).ok)
    return ("ok", verified)


def _rollback(rig):
    can = rig.h.can_rollback(rig.mutation)
    try:
        rig.h.rollback_mutation(rig.mutation)
    except RuntimeError as exc:
        return ("rollback-failed", can.ok, can.classification, _exit_code(exc))
    return ("rolled-back", can.ok, can.classification)


def _drive(rig, steps):
    results = []
    for step in steps:
        kind = step[0]
        if kind == "fault":
            rig.fault(**step[1])
        elif kind == "consume":
            rig.consume()
        elif kind == "rollback":
            results.append(_rollback(rig))
        else:
            try:
                results.append(_run_ops(rig, _plan(rig, "install" if kind == "attest" else "update", *step[1:])))
            except planner.PlanRefused as exc:
                results.append(("plan-refused", str(exc)[:30]))
    return results, rig.project()


SCENARIOS = {
    "update-ok": [("update", A, B)],
    "update-then-rollback-of-the-completed-run": [("update", A, B), ("rollback",)],
    "gate-build-fails": [("fault", {"build": 1}), ("update", A, B)],
    "gate-smoke-fails": [("fault", {"smoke": 1}), ("update", A, B)],
    "deploy-rsync-fails-then-rollback": [("fault", {"rsync": 1}), ("update", A, B), ("rollback",)],
    "deploy-restart-fails-then-rollback": [("fault", {"restart": 1}), ("update", A, B), ("rollback",)],
    "deploy-is-active-fails-then-rollback": [("fault", {"is_active": 1}), ("update", A, B), ("rollback",)],
    "rollback-smoke-fails": [("fault", {"restart": 1, "rollback_smoke": 1}), ("update", A, B), ("rollback",)],
    "rollback-rsync-fails": [("fault", {"restart": 1}), ("update", A, B), ("fault", {"rsync": 1}), ("rollback",)],
    "consumed-receipt-refuses-at-plan": [("consume",), ("update", A, B)],
    "update-wrong-from-refuses": [("update", B, C)],
    "attest-then-reattest-nothing-to-do": [("attest",), ("attest",)],
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_live_handler_has_parity_with_the_sim_on_the_shared_scenarios(tmp_path, name):
    sim_results, sim_final = _drive(SimRig(tmp_path), SCENARIOS[name])
    AD._hold_file().unlink(missing_ok=True)
    live_results, live_final = _drive(LiveRig(tmp_path), SCENARIOS[name])
    assert live_results == sim_results
    assert live_final == sim_final


def test_live_observation_has_the_sims_shape_and_the_planner_accepts_it(tmp_path):
    sim, live = SimRig(tmp_path).h.observe("kino", "system"), LiveRig(tmp_path).h.observe("kino", "system")
    assert set(live) == set(sim)
    for key in ("service", "checkout", "reconcile", "known_shas", "rollback_hold", "attestation", "problems", "evidence"):
        assert live[key] == sim[key], key
    assert live["deploy"] == {"present": True, "sha": A, "tree": A} == sim["deploy"]
    assert live["lock"]["held"] is False and live["lock"]["lockfile"] == str(tmp_path / "deploy.lock")
    assert [o["kind"] for o in planner.plan_update({"source_rev_from": A, "source_rev_to": B, "observed": {"kino-organ": live}})] == [
        "kino.update-advance", "kino.update-gate", "kino.update-deploy",
    ]


def test_the_observed_hold_blocks_an_update_to_the_held_sha_and_a_malformed_one_is_unhealthy(tmp_path):
    handler, _port = _live(tmp_path)
    AD.write_rollback_hold(B, A)
    observed = handler.observe("kino", "system")
    assert observed["rollback_hold"] == {"from": B, "to": A}
    with pytest.raises(planner.PlanRefused, match="rolled-back-from hold"):
        planner.plan_update({"source_rev_from": A, "source_rev_to": B, "observed": {"kino-organ": observed}})
    AD._hold_file().write_text("garbage\n")
    broken = handler.observe("kino", "system")
    assert any("malformed" in p for p in broken["problems"])
    with pytest.raises(planner.PlanRefused, match="unhealthy"):
        planner.plan_update({"source_rev_from": A, "source_rev_to": B, "observed": {"kino-organ": broken}})


# =======================================================================================================
# Per-leg refusals
# =======================================================================================================


def _hold_lock(tmp_path):
    fd = open(tmp_path / "deploy.lock", "w")  # noqa: SIM115 -- the test holds another deployer's flock
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


@pytest.mark.parametrize("index", [0, 1, 2])
def test_every_actuating_op_preflight_refuses_a_held_lock(tmp_path, index):
    handler, port = _live(tmp_path)
    op = _plan(SimpleNamespace(h=handler), "update")[index]
    port.head = B if index else A
    handler.state["gate_passed_sha"] = B
    assert handler.preflight(op).ok
    fd = _hold_lock(tmp_path)
    try:
        result = handler.preflight(op)
    finally:
        fd.close()
    assert not result.ok and "deploy lock" in result.detail and "K2" in result.detail


def test_a_lock_held_at_execute_halts_the_op_and_changes_nothing(tmp_path):
    handler, port = _live(tmp_path)
    advance = _plan(SimpleNamespace(h=handler), "update")[0]
    fd = _hold_lock(tmp_path)
    try:
        with pytest.raises(AD.DeployLockHeld):
            handler.execute(advance)
    finally:
        fd.close()
    assert port.head == A and port.reconcile["consumed"] is False


def test_advance_refuses_without_authorization_and_a_stale_receipt_and_a_non_ff(tmp_path):
    handler, port = _live(tmp_path)
    advance = _plan(SimpleNamespace(h=handler), "update")[0]
    port.reconcile.update(authorized_sha=None)
    assert "authorization" in handler.preflight(advance).detail and not handler.preflight(advance).ok
    port.reconcile.update(authorized_sha=B, consumed=True)
    assert "already consumed" in handler.preflight(advance).detail
    port.reconcile.update(consumed=False)
    port.known, port.head = [B, A, C], C  # B is not a fast-forward of C
    assert "not a fast-forward" in handler.preflight(advance).detail
    with pytest.raises(RuntimeError, match="reconcile refused"):
        port.reconcile.update(authorized_sha=None)
        handler.execute(advance)


def test_deploy_preflight_needs_the_gate_for_the_target_and_the_planned_previous_sha(tmp_path):
    handler, port = _live(tmp_path)
    deploy = _plan(SimpleNamespace(h=handler), "update")[2]
    assert not handler.preflight(deploy).ok  # gate not passed, checkout not at the target
    port.head, handler.state["gate_passed_sha"] = B, B
    assert handler.preflight(deploy).ok
    AD._write_last_sha(C)  # the deployment moved since the plan
    assert not handler.preflight(deploy).ok


def test_a_failed_gate_leaves_deploy_and_service_untouched_and_keeps_the_hold(tmp_path):
    handler, port = _live(tmp_path)
    AD.write_rollback_hold(C, A)
    port.faults["smoke"] = 1
    advance, gate, _deploy = _plan_with_hold(handler)
    handler.execute(advance)
    with pytest.raises(RuntimeError, match=r"gate failed \(exit 6\)"):
        handler.execute(gate)
    assert port.tree == A and port.restarts == 0 and AD._read_last_sha() == A
    assert AD.read_rollback_hold().bad_sha == C and handler.state["gate_passed_sha"] is None


def _plan_with_hold(handler):
    observed = handler.observe("kino", "system")
    return [install_op(op) for op in planner.plan_update({"source_rev_from": A, "source_rev_to": B, "observed": {"kino-organ": observed}})]


def test_rollback_without_a_valid_previous_sha_refuses_before_touching_anything(tmp_path):
    handler, port = _live(tmp_path)
    mutation = handler.rollback_intent(_plan(SimpleNamespace(h=handler), "update")[2])
    bad = SimpleNamespace(**{**mutation.__dict__, "before": {"slot": json.dumps({"sha": None, "tree": None, "timer_state_sha": None})}})
    with pytest.raises(RuntimeError, match="not a full 40-hex"):
        handler.rollback_mutation(bad)
    assert [c for c in port.calls if not c.startswith("lock-")] == [] and AD.read_rollback_hold().status == "none"


@pytest.mark.parametrize("fault", ["floor", "install", "rollback_smoke", "rsync"])
def test_rollback_failures_keep_the_hold_remove_the_stage_and_do_not_record_the_previous_sha(tmp_path, fault):
    handler, port = _live(tmp_path)
    ops = _plan(SimpleNamespace(h=handler), "update")
    port.faults["restart"] = 1
    for op in ops[:2]:
        handler.execute(op)
    mutation = handler.rollback_intent(ops[2])
    with pytest.raises(RuntimeError):
        handler.execute(ops[2])
    port.faults[fault] = 1
    port.calls.clear()
    with pytest.raises(RuntimeError):
        handler.rollback_mutation(mutation)
    assert AD.read_rollback_hold().bad_sha == B and AD.read_rollback_hold().to_sha == A
    assert port.stages == set()
    assert AD._read_last_sha() == A and handler.state["txn"] is not None
    if fault in ("floor", "install", "rollback_smoke"):
        assert "rsync" not in port.calls and "stage-rsync" not in port.calls and "restart" not in port.calls


def test_rollback_orders_hold_then_stage_then_gate_then_deploy_then_cleanup(tmp_path):
    handler, port = _live(tmp_path)
    ops = _plan(SimpleNamespace(h=handler), "update")
    port.faults["restart"] = 1
    for op in ops[:2]:
        handler.execute(op)
    mutation = handler.rollback_intent(ops[2])
    with pytest.raises(RuntimeError):
        handler.execute(ops[2])
    port.calls.clear()
    handler.rollback_mutation(mutation)
    assert port.calls == [
        "lock-acquire", "write_hold", "new_stage", "fill_stage", "stage-build", "stage-smoke", "stage-rsync", "restart", "verify_active",
        "remove_stage", "lock-release",
    ]
    order = ["lock-acquire", "write_hold", "new_stage", "fill_stage", "stage-rsync", "lock-release"]
    assert [port.calls.index(name) for name in order] == sorted(port.calls.index(name) for name in order)
    assert AD._read_last_sha() == A and AD.read_rollback_hold().bad_sha == B  # the rollback KEEPS the hold
    assert handler.state["txn"] is None and handler.state["tree"] == A
    assert handler.state["last_rollback"]["rolled_back_to"] == A and handler.state["last_rollback"]["stage"] == "stage removed"


def test_the_durable_store_round_trips_across_a_new_handler(tmp_path):
    handler, _port = _live(tmp_path)
    ops = _plan(SimpleNamespace(h=handler), "update")
    for op in ops:
        handler.execute(op)
    again = KL.KinoOrganLive(FakeKinoPort(str(tmp_path / "deploy.lock")), KL.JsonStore(tmp_path / "organ-state.json"))
    assert again.state["tree"] == B and again.state["last_update"]["new_sha"] == B and again.state["txn"]["new"] == B
    assert (tmp_path / "organ-state.json").stat().st_mode & 0o777 == 0o600


def test_a_corrupt_store_refuses_rather_than_guessing(tmp_path):
    (tmp_path / "organ-state.json").write_text("{not json")
    with pytest.raises(KL.StoreError, match="not JSON"):
        KL.KinoOrganLive(FakeKinoPort(str(tmp_path / "deploy.lock")), KL.JsonStore(tmp_path / "organ-state.json"))


def test_attest_writes_only_the_operator_store_and_runs_no_host_command(tmp_path):
    handler, port = _live(tmp_path)
    [op] = _plan(SimpleNamespace(h=handler), "install")
    assert handler.preflight(op).ok
    handler.execute(op)
    assert handler.verify_operation(op).ok and handler.state["attestation"]["user"] == "kino"
    assert [c for c in port.calls if not c.startswith("lock-")] == [] and (tmp_path / "organ-state.json").exists()


# =======================================================================================================
# remove stays a typed refusal (L3)
# =======================================================================================================


def test_remove_is_refused_naming_the_disable_token_and_no_remove_path_exists():
    with pytest.raises(planner.PlanRefused, match="disable token"):
        planner.plan_remove({})
    assert not any("remove" in kind for kind in KL.ALLOWED_KINDS)
    from tools.germinate import kino_operator

    assert "remove" not in kino_operator.LEGS
    assert not [name for name in dir(KL.KinoOrganLive) if "remove" in name.lower()]
    assert not [name for name in dir(KL.AutodeployPort) if "remove" in name.lower() and name != "remove_stage"]


# =======================================================================================================
# Lock and state environment rules (L8, L9)
# =======================================================================================================


def test_resolve_lockfile_live_returns_the_default_and_refuses_when_the_override_is_set():
    assert KL.resolve_lockfile(True, {}) == AD._DEFAULT_LOCKFILE
    assert KL.resolve_lockfile(True, {KL.LOCK_ENV: ""}) == AD._DEFAULT_LOCKFILE  # empty = unset, as AD reads it
    with pytest.raises(KL.KinoBackendRefused, match="live operator takes the production lock only"):
        KL.resolve_lockfile(True, {KL.LOCK_ENV: "/tmp/other.lock"})


def test_resolve_lockfile_non_live_requires_a_private_override():
    for env in ({}, {KL.LOCK_ENV: ""}):
        with pytest.raises(KL.KinoBackendRefused, match="requires"):
            KL.resolve_lockfile(False, env)
    with pytest.raises(KL.KinoBackendRefused, match="production lockfile"):
        KL.resolve_lockfile(False, {KL.LOCK_ENV: AD._DEFAULT_LOCKFILE})
    assert KL.resolve_lockfile(False, {KL.LOCK_ENV: "/tmp/private.lock"}) == "/tmp/private.lock"


def test_a_port_needs_an_explicit_lockfile_and_never_resolves_one_itself():
    with pytest.raises(TypeError):
        KL.AutodeployPort(_NoRunner())  # lockfile is a required argument
    with pytest.raises(ValueError, match="explicit lockfile"):
        KL.AutodeployPort(_NoRunner(), lockfile="")
    with pytest.raises(TypeError):
        KL.KinoOrganLive()  # type: ignore[call-arg]


def test_the_default_lockfile_cannot_be_taken_under_pytest_even_through_the_port(tmp_path):
    port = KL.AutodeployPort(_NoRunner(), lockfile=AD._DEFAULT_LOCKFILE)
    with pytest.raises(AD.DeployLockUnavailable, match="refusing the default lockfile under pytest"):
        with port.lock():
            pass
    assert port.probe_lock()["held"] is True  # fail closed: an unavailable lockfile reads as held


def test_live_state_env_rules(monkeypatch, tmp_path):
    home = tmp_path / "home"
    expected = home / ".local" / "state" / "pantheon"
    expected.mkdir(parents=True)
    monkeypatch.delenv("PANTHEON_STATE_DIR")
    monkeypatch.setattr(AD, "_DEFAULT_STATE_DIR", expected)
    assert KL.resolve_state_env(True, home, {}) == expected.resolve()
    with pytest.raises(KL.KinoBackendRefused, match="PANTHEON_STATE_DIR is set"):
        KL.resolve_state_env(True, home, {KL.STATE_ENV: str(tmp_path / "x")})
    monkeypatch.setattr(AD, "_DEFAULT_STATE_DIR", tmp_path / "wrong-home" / ".local" / "state" / "pantheon")
    with pytest.raises(KL.KinoBackendRefused, match="split the hold marker"):
        KL.resolve_state_env(True, home, {})
    with pytest.raises(KL.KinoBackendRefused, match="requires PANTHEON_STATE_DIR"):
        KL.resolve_state_env(False, home, {})
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "x"))
    assert KL.resolve_state_env(False, home, {KL.STATE_ENV: str(tmp_path / "x")}) == (tmp_path / "x").resolve()


def test_the_live_writer_and_the_timer_resolve_the_same_marker_and_state_paths_from_one_env(tmp_path, monkeypatch):
    handler, port = _live(tmp_path)
    port.write_hold(B, A)
    assert AD._hold_file() == tmp_path / "state" / "kino_pwa_autodeploy_rolled_back_from.txt"
    assert AD._hold_file().read_text().startswith(f"rolled-back-from={B} to={A} at=")
    port.record_deployed(C, clear_hold=True)
    assert AD._state_file().read_text().strip() == C and not AD._hold_file().exists()  # a forward deploy of ANOTHER sha clears
    moved = tmp_path / "moved"  # one env var moves BOTH, for the writer and the timer alike
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(moved))
    port.write_hold(B, A)
    port.record_deployed(A, clear_hold=False)
    assert (moved / "kino_pwa_autodeploy_rolled_back_from.txt").exists() and (moved / "kino_pwa_autodeploy_last_sha.txt").read_text().strip() == A
    assert AD.read_rollback_hold().bad_sha == B


def test_kino_live_never_spells_the_lock_state_or_marker_paths():
    source = (GERMINATE / "kino_live.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for value in strings:
        assert "kino_pwa_autodeploy.lock" not in value and not value.startswith("/tmp/"), value
        assert "rolled_back_from" not in value and "last_sha" not in value, value
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "_lockfile" not in attrs  # never AD._lockfile(): the lockfile is an explicit argument (K2)
    assert not {"_STATE_FILENAME", "_HOLD_FILENAME"} & attrs and "_DEFAULT_STATE_DIR" not in attrs


# =======================================================================================================
# The dark structure (L1, L4, L7, L10)
# =======================================================================================================


def test_the_pin_is_the_literal_false():
    tree = ast.parse((GERMINATE / "kino_live.py").read_text(encoding="utf-8"))
    pins = [n for n in tree.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "KINO_LIVE_ENABLED"]
    assert len(pins) == 1 and isinstance(pins[0].value, ast.Constant) and pins[0].value.value is False
    assert KL.KINO_LIVE_ENABLED is False


def test_the_constructor_refuses_while_dark_before_any_io(tmp_path):
    runner = _NoRunner()

    def boom(*_a):
        raise AssertionError("the dark gate must refuse before the account, the lock or the state are read")

    with pytest.raises(KL.KinoLiveDisabled, match="disabled"):
        KL.KinoOperatorBackend(runner, op_registry=_registry(), getuid=boom, getpwuid=boom, env=_Boom())
    factory = KL.kino_operator_factory(runner, live=True, getuid=boom, getpwuid=boom, env=_Boom())
    with pytest.raises(KL.KinoLiveDisabled):
        factory(_registry(), ())
    assert runner.calls == [] and not (tmp_path / "organ-state.json").exists()


class _Boom(dict):
    def get(self, *_a, **_k):
        raise AssertionError("the environment must not be read while dark")


def _flipped(monkeypatch, **kw):
    monkeypatch.setattr(KL, "KINO_LIVE_ENABLED", True)
    base = dict(getuid=lambda: 4242, getpwuid=lambda _uid: agent_recovery, env={KL.LOCK_ENV: "/tmp/private.lock", KL.STATE_ENV: "/x"}, live=False)
    base.update(kw)
    return KL.KinoOperatorBackend(_NoRunner(), op_registry=_registry(), **base)


def test_when_flipped_the_account_must_be_agent_recovery_and_not_root(monkeypatch):
    other = SimpleNamespace(pw_name="recovery", pw_dir="/nonexistent-home")
    with pytest.raises(KL.KinoBackendRefused, match="agent-recovery"):
        _flipped(monkeypatch, getpwuid=lambda _u: other)
    with pytest.raises(KL.KinoBackendRefused, match="never runs as root"):
        _flipped(monkeypatch, getuid=lambda: 0)  # a root uid whose passwd name was forged to agent-recovery
    with pytest.raises(KL.KinoBackendRefused, match="no passwd entry"):
        def gone(_uid):
            raise KeyError(_uid)
        _flipped(monkeypatch, getpwuid=gone)


def test_when_flipped_live_mode_applies_the_lock_and_state_rules(monkeypatch, tmp_path):
    home = tmp_path / "home"
    state = home / ".local" / "state" / "pantheon"
    state.mkdir(parents=True)
    me = SimpleNamespace(pw_name="agent-recovery", pw_dir=str(home))
    with pytest.raises(KL.KinoBackendRefused, match="live operator takes the production lock only"):
        _flipped(monkeypatch, live=True, getpwuid=lambda _u: me, env={KL.LOCK_ENV: "/tmp/other.lock"})
    with pytest.raises(KL.KinoBackendRefused, match="PANTHEON_STATE_DIR is set"):
        _flipped(monkeypatch, live=True, getpwuid=lambda _u: me, env={KL.STATE_ENV: "/x"})
    monkeypatch.delenv("PANTHEON_STATE_DIR")
    monkeypatch.setattr(AD, "_DEFAULT_STATE_DIR", state)
    backend = _flipped(monkeypatch, live=True, getpwuid=lambda _u: me, env={})
    handler = backend._by_kind["kino.update-deploy"]
    assert handler.port.lockfile == AD._DEFAULT_LOCKFILE and backend.root == state.resolve() / "germinate-kino"
    assert handler.store.path == backend.root / "organ-state.json"  # G1
    assert backend.run_state_root("system") == backend.root / "run-state" and backend.gates_root == backend.root / "gates"


def test_non_live_construction_with_the_default_or_no_lockfile_refuses(monkeypatch):
    with pytest.raises(KL.KinoBackendRefused, match="requires"):
        _flipped(monkeypatch, env={KL.STATE_ENV: "/x"})
    with pytest.raises(KL.KinoBackendRefused, match="production lockfile"):
        _flipped(monkeypatch, env={KL.LOCK_ENV: AD._DEFAULT_LOCKFILE, KL.STATE_ENV: "/x"})


def test_the_factory_discards_the_discovered_sim_handlers(monkeypatch):
    monkeypatch.setattr(KL, "KINO_LIVE_ENABLED", True)
    factory = KL.kino_operator_factory(
        _NoRunner(), live=False, getuid=lambda: 4242, getpwuid=lambda _u: agent_recovery, env={KL.LOCK_ENV: "/tmp/private.lock", KL.STATE_ENV: "/x"}
    )
    backend = factory(_registry(), (KinoOrganSim(),))
    assert {type(h) for h in backend._by_kind.values()} == {KL.KinoOrganLive}
    assert backend.privilege_ceiling == frozenset({"seat"}) and backend.evidence_scope == "live-operator"


def test_handlers_stay_the_sim_only_and_discover_never_loads_the_live_module():
    assert len(HANDLERS) == 1 and type(HANDLERS[0]) is KinoOrganSim
    registrations = discover(REPO_ROOT, REPO_ROOT / REGISTRY_REL)
    kino = [h for reg in registrations for h in reg.handlers if getattr(h, "name", "") == "kino-organ"]
    assert kino and all(type(h).__name__ == "KinoOrganSim" for h in kino)
    assert all(getattr(h, "tier", None) != KL.HANDLER_TIER for reg in registrations for h in reg.handlers)


def test_the_kino_pins_are_unchanged_by_pr2():
    from tools.germinate.engine.handlers_digest import compute as handlers_digest
    from tools.germinate.engine.planner_digest import compute as planner_digest
    from tools.germinate.registry.contract_digest import compute_contract_digest

    yaml_path = REPO_ROOT / "tools" / "germinate" / "components" / "kino.yaml"
    text = yaml_path.read_text(encoding="utf-8")
    pins = dict(re.findall(r"^\s+(contract_digest|handlers_digest|planner_digest): (sha256:[0-9a-f]{64})", text, re.M))
    assert compute_contract_digest(yaml_path) == pins["contract_digest"]
    assert handlers_digest(yaml_path.parent / "kino_handlers.py").digest == pins["handlers_digest"]
    assert planner_digest(yaml_path.parent / "kino.py").digest == pins["planner_digest"]


def _imports(path: Path) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.add(node.module or "")
    return out


def test_kino_live_and_kino_operator_import_no_subprocess_and_make_no_process_calls():
    for name in ("kino_live.py", "kino_operator.py"):
        path = GERMINATE / name
        assert not {m for m in _imports(path) if m.split(".")[0] in ("subprocess", "pty", "shlex")}, name
        calls = {
            f"{n.func.value.id}.{n.func.attr}" for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
        }
        assert not {c for c in calls if c.startswith(("os.system", "os.popen", "os.exec", "os.spawn", "os.fork"))}, (name, calls)


def test_nothing_in_engine_components_systemd_or_cron_names_the_live_modules():
    needles = ("kino_live", "kino_operator")  # tests/ are excluded: they are not engine or component code (one lint test names kino_live)
    roots = [GERMINATE / "engine", GERMINATE / "components", REPO_ROOT / "tools" / "systemd"]
    hits = []
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in (".py", ".service", ".timer", ".sh", ".yaml", ".yml", ".conf", ".cron", "") and not {"__pycache__", "tests"} & set(path.parts):
                text = path.read_text(encoding="utf-8", errors="replace")
                hits += [str(path) for needle in needles if needle in text]
    cron = [p for pattern in ("*.cron", "crontab*", "cron.d/*") for p in (REPO_ROOT / "tools").rglob(pattern)]
    for path in cron:
        hits += [str(path) for needle in needles if needle in path.read_text(encoding="utf-8", errors="replace")]
    assert hits == []
    # the germinate CLI's live path stays seat-install-only: it names neither module
    for name in ("cli.py", "seat_child.py", "live_run.py"):
        text = (GERMINATE / name).read_text(encoding="utf-8")
        assert "kino_live" not in text and "kino_operator" not in text, name


def test_the_lock_path_lint_covers_the_live_modules():
    for name in ("kino_live.py", "kino_operator.py"):
        tree = ast.parse((GERMINATE / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "kino_pwa_autodeploy.lock" not in node.value and not node.value.startswith("/tmp/"), (name, node.value)


# =======================================================================================================
# The backend's structural refusals (L7)
# =======================================================================================================


class _StubRegistry:
    digest = "sha256:stub"

    def get(self, kind):
        raise AssertionError(f"the registry must not be consulted for {kind!r}: the allowlist refuses first")


def _core(tmp_path, registry=None):
    handler, _port = _live(tmp_path)
    identity = KL.KinoIdentity("agent-recovery", 4242, tmp_path / "home", tmp_path / "home" / "germinate-kino")
    core = KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(handler,))
    if registry is not None:  # registered against the real registry; every later lookup hits the stub
        core.op_registry = registry
    return core, handler


def _op(kind="kino.update-gate", owner="agent-recovery", privilege="unprivileged"):
    return InstallOperation(
        operation_id="x-1", layer=1, kind=kind, target="t", precondition={}, desired={"target_sha": A},
        inverse=None, privilege=privilege, owner=owner, provenance={},
    )


def test_a_non_kino_kind_is_refused_before_the_registry_or_a_handler_is_touched(tmp_path):
    core, _handler = _core(tmp_path, registry=_StubRegistry())
    for kind in ("mkdir", "atomic-write", "kino.remove", "harness-check", "kino.update-deploy2"):
        op = _op(kind)
        assert "kino allowlist" in core.preflight(op).detail and not core.preflight(op).ok
        for call in (core.execute, core.verify_operation, core.rollback_intent):
            with pytest.raises(OperationFailed, match="kino allowlist"):
                call(op)


def test_owner_and_installer_privilege_are_enforced(tmp_path):
    core, _handler = _core(tmp_path)
    assert not core.preflight(_op(owner="artisan")).ok and "agent-recovery" in core.preflight(_op(owner="artisan")).detail
    for privilege in ("root", "none", "seat"):  # the installer privilege for a registry-seat op is "unprivileged"
        refused = core.preflight(_op(privilege=privilege))
        assert not refused.ok and refused.classification == "refused" and "installer privilege" in refused.detail
    with pytest.raises(OperationFailed, match="agent-recovery"):
        core.execute(_op(owner="orchestrator"))
    assert core.preflight(_op()).classification != "refused"  # admissible: the handler then decides


def test_can_rollback_and_rollback_mutation_refuse_a_foreign_owner_or_kind(tmp_path):
    core, handler = _core(tmp_path)
    mutation = handler.rollback_intent(_plan(SimpleNamespace(h=handler), "update")[1])
    foreign = SimpleNamespace(**{**mutation.__dict__, "owner": "artisan"})
    assert core.can_rollback(foreign).classification == "refused"
    with pytest.raises(OperationFailed, match="refused"):
        core.rollback_mutation(foreign)
    other_kind = SimpleNamespace(**{**mutation.__dict__, "kind": "mkdir"})
    assert core.can_rollback(other_kind).classification == "refused"


def test_only_the_system_scope_the_kino_component_and_kino_kinds_are_served(tmp_path):
    core, _handler = _core(tmp_path)
    assert core.validate_scope("system") == "system"
    for scope in ("seat-agent-recovery", "seat-x", "root", ""):
        with pytest.raises(KL.KinoBackendRefused, match="only 'system'"):
            core.validate_scope(scope)
        with pytest.raises(KL.KinoBackendRefused):
            core.run_state_root(scope)
        with pytest.raises(KL.KinoBackendRefused):
            core.observe("kino", scope, frozenset(KL.ALLOWED_KINDS))
    with pytest.raises(KL.KinoBackendRefused, match="only 'kino'"):
        core.observe("mailbox", "system", frozenset(KL.ALLOWED_KINDS))
    with pytest.raises(KL.KinoBackendRefused, match="kino allowlist"):
        core.observe("kino", "system", frozenset({"mkdir"}))
    observed = core.observe("kino", "system", frozenset(KL.ALLOWED_KINDS))
    assert list(observed) == ["kino-organ"] and observed["kino-organ"]["lock"]["held"] is False


def test_handler_registration_requires_the_live_tier_and_only_kino_kinds(tmp_path):
    identity = KL.KinoIdentity("agent-recovery", 4242, tmp_path, tmp_path / "germinate-kino")
    with pytest.raises(KL.KinoBackendRefused, match="not a 'live-operator' handler"):
        KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(KinoOrganSim(),))
    stray = SimpleNamespace(name="stray", tier=KL.HANDLER_TIER, kinds=frozenset({"mkdir"}))
    with pytest.raises(KL.KinoBackendRefused, match="kino allowlist"):
        KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(stray,))
    handler, _port = _live(tmp_path)
    with pytest.raises(KL.KinoBackendRefused, match="already has a handler"):
        KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(handler, handler))
    assert KL.KinoOrganLive.tier == "live-operator"
    op_kinds = frozenset(__import__("tools.germinate.components.kino_handlers", fromlist=["OP_KINDS"]).OP_KINDS)
    live_four = {"kino.adopt-attest", "kino.update-advance", "kino.update-gate", "kino.update-deploy"}
    assert KL.KinoOrganLive.kinds == live_four and KL.KinoOrganLive.kinds < KL.ALLOWED_KINDS  # its own four, a PROPER subset of the six
    assert op_kinds == KL.ALLOWED_KINDS  # the sim (T-6588) serves all six; the live handler deliberately does not
    assert KL.ALLOWED_KINDS - KL.KinoOrganLive.kinds == {"kino.repair-gate", "kino.repair-deploy"}
    over = SimpleNamespace(name="over", tier=KL.HANDLER_TIER, kinds=frozenset({"kino.remove"}))
    with pytest.raises(KL.KinoBackendRefused, match="kino allowlist"):  # a handler claiming a kind outside the six
        KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(over,))
    # T-6588 registered the repair kinds (seat) in the op registry, so the registry check no longer refuses them: what keeps
    # them dark is that the live handler does not claim them, so the backend has no handler for either.
    registry = _registry()
    assert registry.get("kino.repair-gate") is not None and registry.get("kino.repair-deploy") is not None
    served = KL._KinoBackendCore(identity, op_registry=registry, handlers=(handler,))
    assert not served.handles("kino.repair-gate") and not served.handles("kino.repair-deploy")
    assert all(served.handles(k) for k in KL.KinoOrganLive.kinds)


def test_ensure_run_state_root_creates_only_under_the_operator_root_and_refuses_symlinks(tmp_path):
    core, _handler = _core(tmp_path)
    with pytest.raises(KL.KinoBackendRefused, match="does not exist"):
        core.ensure_run_state_root("system")  # the parent state dir is never created here
    core.root.parent.mkdir(parents=True)
    created = core.ensure_run_state_root("system")
    assert created == core.root / "run-state" and created.stat().st_mode & 0o777 == 0o700
    created.rmdir()
    created.symlink_to(tmp_path)
    with pytest.raises(KL.KinoBackendRefused, match="symlink"):
        core.ensure_run_state_root("system")


# =======================================================================================================
# The port: stage safety, the floor, the clock (no real sleep)
# =======================================================================================================


def test_stage_constants_and_paths_are_the_documented_ones():
    assert KL.STAGE_MIN_FREE_BYTES == 5 * 1024**3
    assert KL.STAGE_ROOT == "/home/claude/.cache/pantheon/kino-stage"
    assert "UNMEASURED" in KL.__doc__ and "1 GB" in KL.__doc__


class _Scripted:
    def __init__(self, result):
        self.result, self.calls = result, []

    def run(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _port(runner, **kw):
    return KL.AutodeployPort(runner, lockfile="/tmp/x.lock", source_dir="/s", deploy_dir="/d", stage_root="/r/stage", nonce=lambda: "abcd1234", **kw)


@pytest.mark.parametrize(
    ("stdout", "rc", "why"),
    [("", 0, "unparseable"), ("garbage\n", 0, "unparseable"), ("Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 1 2 notanint 4% /\n", 0, "unparseable"),
     ("df: cannot access\n", 1, "unparseable"), ("hdr\n/dev/x 100 1 5242879 1% /\n", 0, "below")],
)
def test_the_free_space_floor_fails_closed_on_unparseable_or_low_space(stdout, rc, why):
    from tools._organ_lifecycle import CommandResult

    port = _port(_Scripted(CommandResult(rc, stdout, "")))
    with pytest.raises(KL.StageError, match=why):
        port.new_stage(A)
    assert len(port.runner.calls) == 1  # only the probe ran; no stage was created


def test_the_free_space_probe_runs_as_claude_and_enough_space_creates_a_0700_stage_as_claude():
    from tools._organ_lifecycle import CommandResult

    runner = _Scripted(CommandResult(0, "hdr\n/dev/x 100 1 5242880 1% /\n", ""))
    port = _port(runner)
    stage = port.new_stage(A)
    probe, create = (argv for argv, _kw in runner.calls)
    assert probe[:5] == ["sudo", "-nu", "claude", "bash", "-c"] and "df -Pk" in probe[5]
    assert create[:5] == ["sudo", "-nu", "claude", "bash", "-c"] and create[5] == f"umask 077; mkdir -p /r/stage && mkdir {stage.path}"
    assert stage.path == f"/r/stage/{A[:12]}-abcd1234"


def test_remove_stage_revalidates_the_exact_path_and_refuses_anything_else():
    from tools._organ_lifecycle import CommandResult

    runner = _Scripted(CommandResult(0, "", ""))
    port = _port(runner)
    good = KL.Stage(f"/r/stage/{A[:12]}-abcd1234", A)
    assert port.remove_stage(good) == (True, "")
    assert runner.calls[-1][0][-1] == f"rm -rf -- {good.path}"
    n = len(runner.calls)
    for bad in (
        "/r/stage", "/r/stage/", f"/r/stage/{A[:12]}-abcd1234/..", f"/r/stage/../{A[:12]}-abcd1234", f"/r/other/{A[:12]}-abcd1234",
        f"/r/stage/{B[:12]}-abcd1234", "/r/stage/aaaaaaaaaaaa-XYZ", f"/r/stage/{A[:12]}-abcd1234/sub", "/", "/home/claude", "relative",
        f"/r/stage/{A[:12]}-abcd1234 ; rm", f"/r/stage/{A[:12]}-abcd1234\nrm",
    ):
        ok, why = port.remove_stage(KL.Stage(bad, A))
        assert not ok and "refusing to remove" in why, bad
    assert len(runner.calls) == n  # not one refused path reached the runner
    assert port.remove_stage(KL.Stage(good.path, B))[0] is False  # a stage for another prev


def test_a_stage_for_a_bad_sha_or_an_unsafe_root_is_refused_up_front():
    from tools._organ_lifecycle import CommandResult

    port = _port(_Scripted(CommandResult(0, "", "")))
    for sha in ("", "abc", "A" * 40, A + "0"):
        with pytest.raises(KL.StageError, match="40-hex"):
            port.new_stage(sha)
    for bad_root in ("relative", "/a/../b", "/a b", ""):
        with pytest.raises(ValueError, match="stage_root"):
            KL.AutodeployPort(_NoRunner(), lockfile="/x", stage_root=bad_root)
    assert port.runner.calls == []


@pytest.mark.parametrize(("result", "present"), [(("ok", 0), True), (("no", 1), False), (("timeout", None), False)])
def test_deploy_present_is_probed_as_claude_and_fails_closed(result, present):
    from tools._organ_lifecycle import CommandResult

    kind, rc = result
    runner = _Scripted(KL.CommandTimeout(["x"], 1) if kind == "timeout" else CommandResult(rc, "", ""))
    assert _port(runner).deploy_present() is present
    argv = runner.calls[0][0]
    assert argv[:5] == ["sudo", "-nu", "claude", "bash", "-c"] and argv[5] == "test -d /d && test ! -L /d"


def test_is_active_polling_uses_the_injected_clock_and_never_really_sleeps():
    from tools._organ_lifecycle import CommandResult

    clock = {"t": 0.0}
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        clock["t"] += seconds

    port = _port(_Scripted(CommandResult(3, "activating\n", "")), now=lambda: clock["t"], sleep=sleep)
    ok, detail = port.verify_active()
    assert not ok and "timeout" in detail and naps and clock["t"] >= AD.ISACTIVE_TIMEOUT


def test_production_reconcile_state_is_none_without_a_complete_channel(tmp_path):
    none = {"authorized_sha": None, "consumed": False}
    assert KL.production_reconcile_state({}) == none
    assert KL.production_reconcile_state({"PANTHEON_REPO_RECONCILE_AUTHORIZATION": str(tmp_path / "a")}) == none  # half-set
    assert KL.production_reconcile_state(
        {"PANTHEON_REPO_RECONCILE_AUTHORIZATION": str(tmp_path / "missing"), "PANTHEON_REPO_RECONCILE_RECEIPT_OUT": str(tmp_path / "r")}
    ) == none  # unreadable
    assert _port(_NoRunner()).reconcile_state() == none


# =======================================================================================================
# The ENGINE route over the real backend (sandboxed)
# =======================================================================================================


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path / "w", monkeypatch)
    yield w
    w.assert_clean()


def test_engine_update_through_the_live_backend_applies_and_records_receipts(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    plan = eng.plan("update", "system", "kino", source_revs=(a, b))
    assert [(op.kind, op.gate) for op in plan.nodes[0].operations] == [
        ("kino.update-advance", None), ("kino.update-gate", None), ("kino.update-deploy", "kino-redeploy"),
    ]
    with pytest.raises(EngineRefusal) as info:  # the operator gate needs --accept-gates
        eng.apply("update", "system", "kino", plan_digest=plan.digest, source_revs=(a, b))
    assert info.value.code == "gate-unanswered" and world.head() == a
    [outcome] = eng.apply("update", "system", "kino", plan_digest=plan.digest, accept_gates=frozenset(), source_revs=(a, b))
    assert outcome.state == "SATISFIED"
    assert world.deployed_version() == "B" and world.last_sha() == b and world.head() == b and world.service.restarts == 1
    assert world.marker() is None and world.stage_dirs() == []
    # the K3 rsync argv is the timer's, byte for byte (no --delay-updates), with only the two paths substituted
    assert AD.rsync_argv(str(world.repo), str(world.opt))[-1] in world.runner.inner_calls
    assert all(argv[:5] == ["sudo", "-nu", "claude", "bash", "-c"] or argv[0] in ("systemctl", "sudo") for argv in world.runner.calls)
    store = json.loads((world.root / "home" / ".local" / "state" / "pantheon" / "germinate-kino" / "organ-state.json").read_text())
    assert store["last_update"]["new_sha"] == b and store["tree"] == b


def test_engine_plan_digest_must_match_a_fresh_plan(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    with pytest.raises(EngineRefusal) as info:
        eng.apply("update", "system", "kino", plan_digest="sha256:" + "0" * 64, accept_gates=frozenset(), source_revs=(a, b))
    assert info.value.code == "plan-digest-mismatch" or "digest" in info.value.code or "digest" in info.value.message
    assert world.head() == a and world.last_sha() == a


def test_engine_halted_deploy_rolls_back_on_halt_through_the_stage_and_holds(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    plan = eng.plan("update", "system", "kino", source_revs=(a, b))
    world.service.restart_fails = {1}
    with pytest.raises(EngineRefusal) as info:
        eng.apply("update", "system", "kino", plan_digest=plan.digest, accept_gates=frozenset(), source_revs=(a, b))
    assert info.value.code == "halted" and "ROLLED_BACK" in info.value.message
    assert world.marker().startswith(f"rolled-back-from={b} to={a} at=")
    assert world.deployed_version() == "A" and world.last_sha() == a and world.head() == b
    assert world.service.active and world.stage_dirs() == []
    log = world.runner.bun_log()
    assert f"install 1 {world.stage_root}/{a[:12]}-feedc0de" in log and f"install 2 {world.stage_root}/{a[:12]}-feedc0de/web" in log
    assert any(entry.startswith("build 2 ") and str(world.stage_root) in entry for entry in log)  # the rollback's build ran IN the stage


def test_the_planner_refuses_an_update_to_the_held_sha_after_a_live_rollback(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    a, b, _c = world.shas
    world.adapter.authorized = b
    plan = eng.plan("update", "system", "kino", source_revs=(a, b))
    world.service.restart_fails = {1}
    with pytest.raises(EngineRefusal):
        eng.apply("update", "system", "kino", plan_digest=plan.digest, accept_gates=frozenset(), source_revs=(a, b))
    world.adapter.consumed = False
    with pytest.raises(EngineRefusal, match="rolled-back-from hold") as info:
        eng.plan("update", "system", "kino", source_revs=(a, b))
    assert info.value.code == "plan-refused"


def test_engine_attest_records_the_attestation_without_any_host_command(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    a = world.shas[0]
    plan = eng.plan("install", "system", "kino")
    [op] = plan.nodes[0].operations
    assert op.kind == "kino.adopt-attest" and op.gate == "kino-adopt"
    before = len(world.runner.inner_calls)
    [outcome] = eng.apply("install", "system", "kino", plan_digest=plan.digest, accept_gates=frozenset({"kino-adopt"}))
    assert outcome.state == "SATISFIED"
    ran = world.runner.inner_calls[before:]
    assert ran and all(c.startswith("test -d ") or " rev-parse HEAD" in c or " rev-list --topo-order" in c for c in ran), ran  # reads only
    assert world.last_sha() == a and world.service.restart_calls == 0 and world.runner.bun_log() == []
    assert eng.plan("install", "system", "kino").nodes[0].operations == ()  # attested: nothing further to do


def test_engine_remove_is_a_typed_refusal_naming_the_disable_token(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    with pytest.raises(EngineRefusal, match="disable token") as info:
        eng.plan("remove", "system", "kino")
    assert info.value.code == "plan-refused"
    with pytest.raises(KL.KinoBackendRefused):
        eng.backend.validate_scope("seat-agent-recovery")


def test_engine_verify_and_status_are_read_only_and_run_no_host_mutation(world, monkeypatch):
    eng = world.live_engine(monkeypatch)
    before = len(world.runner.inner_calls)
    eng.verify("system", "kino")
    ran = world.runner.inner_calls[before:]
    assert all(c.startswith("test -d ") or " rev-parse HEAD" in c or " rev-list --topo-order" in c for c in ran), ran  # reads only
    assert world.service.restart_calls == 0 and world.runner.bun_log() == []


# =======================================================================================================
# Recovery D15 condition A1: the allowlist is EXACTLY six literal kinds, no prefix matching
# =======================================================================================================

SIX_KINDS = frozenset({
    "kino.adopt-attest", "kino.update-advance", "kino.update-gate", "kino.update-deploy", "kino.repair-gate", "kino.repair-deploy",
})


def test_the_allowlist_is_exactly_the_six_literal_kinds():
    assert KL.ALLOWED_KINDS == SIX_KINDS and isinstance(KL.ALLOWED_KINDS, frozenset) and len(KL.ALLOWED_KINDS) == 6


@pytest.mark.parametrize("kind", ["kino.remove", "kino.update-deployx", "kino.repair", "kino.", "kino", "KINO.update-gate"])
def test_a_kino_kind_outside_the_six_is_refused_by_the_backend_before_any_io(tmp_path, kind):
    handler, port = _live(tmp_path)
    runner = _NoRunner()
    port.runner = runner  # the recording runner: it must see no call
    identity = KL.KinoIdentity("agent-recovery", 4242, tmp_path / "home", tmp_path / "home" / "germinate-kino")
    core = KL._KinoBackendCore(identity, op_registry=_registry(), handlers=(handler,))
    core.op_registry = _StubRegistry()  # registered against the real registry; every later lookup hits the stub
    touched = []
    for name in ("observe", "preflight", "execute", "verify_operation", "rollback_intent", "rollback_mutation"):
        setattr(handler, name, lambda *a, _n=name, **k: touched.append(_n))
    op = _op(kind)
    refused = core.preflight(op)
    assert not refused.ok and refused.classification == "refused" and "kino allowlist" in refused.detail
    for call in (core.execute, core.verify_operation, core.rollback_intent):
        with pytest.raises(OperationFailed, match="kino allowlist"):
            call(op)
    with pytest.raises(KL.KinoBackendRefused, match="kino allowlist"):
        core.observe("kino", "system", frozenset({kind}))
    assert runner.calls == [] and touched == [] and port.calls == []


def test_a_repair_kind_is_in_the_allowlist_but_still_refused_because_no_live_handler_serves_it(tmp_path):
    core, _handler = _core(tmp_path)
    for kind in ("kino.repair-gate", "kino.repair-deploy"):
        refused = core.preflight(_op(kind))
        assert not refused.ok and refused.classification == "refused" and "kino allowlist" not in refused.detail
        assert "no live handler serves" in refused.detail  # refused by the missing handler: live repair is a later D15
        with pytest.raises(OperationFailed, match="refused"):
            core.execute(_op(kind))


def test_kino_live_has_no_prefix_match_on_kino_and_imports_no_fnmatch_or_glob():
    tree = ast.parse((GERMINATE / "kino_live.py").read_text(encoding="utf-8"))
    assert not {m.split(".")[0] for m in _imports(GERMINATE / "kino_live.py")} & {"fnmatch", "glob"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("startswith", "fnmatch", "glob", "match", "fullmatch", "compile", "search"):
            for arg in node.args:
                literals = [n.value for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
                assert not any(v.lower().lstrip("^").startswith("kino") for v in literals), ast.dump(node)


# =======================================================================================================
# Fix round 2 (B1): the live handler serves its own four kinds and refuses every other, typed, before any I/O
# =======================================================================================================

LIVE_FOUR = frozenset({"kino.adopt-attest", "kino.update-advance", "kino.update-gate", "kino.update-deploy"})
REPAIR_TWO = ("kino.repair-gate", "kino.repair-deploy")


def _repair_op(kind):
    return InstallOperation(
        operation_id="r-1", layer=1, kind=kind, target="t", precondition={},
        desired={"target_sha": A, "from_sha": B, "receipt_new_sha": B, "receipt_prev_sha": A, "materialized": "x"},
        inverse=None, privilege="unprivileged", owner="agent-recovery", provenance={},
    )


def _repair_mutation(kind):
    from tools.persona_installer import MutationRecord

    return MutationRecord("r-1", kind, "t", "agent-recovery", True, {"slot": json.dumps({"sha": A})}, "{}")


def test_the_live_handler_kinds_are_its_own_literal_four_not_the_sims():
    assert KL.KinoOrganLive.kinds == LIVE_FOUR and isinstance(KL.KinoOrganLive.kinds, frozenset)
    assert not set(REPAIR_TWO) & KL.KinoOrganLive.kinds
    assert KL.ALLOWED_KINDS == SIX_KINDS  # Recovery A1: the allowlist stays the six literals
    tree = ast.parse((GERMINATE / "kino_live.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):  # the handler's kinds must not be derived from the sim's OP_KINDS
        if isinstance(node, ast.ClassDef) and node.name == "KinoOrganLive":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and any(getattr(t, "id", "") == "kinds" for t in stmt.targets):
                    assert "OP_KINDS" not in ast.dump(stmt)


@pytest.mark.parametrize("kind", REPAIR_TWO)
def test_the_live_handler_refuses_a_repair_kind_on_every_surface_before_any_io(tmp_path, kind):
    handler, port = _live(tmp_path)
    op, mutation = _repair_op(kind), _repair_mutation(kind)
    pre = handler.preflight(op)
    assert not pre.ok and "no live handler serves" in pre.detail
    for call, arg in ((handler.execute, op), (handler.verify_operation, op), (handler.rollback_intent, op), (handler.rollback_mutation, mutation)):
        with pytest.raises(OperationFailed, match="no live handler serves"):
            call(arg)
    can = handler.can_rollback(mutation)
    assert not can.ok and can.classification == "refused" and "no live handler serves" in can.detail
    assert port.calls == [] and port.runner.calls == []  # not one lock, probe or command
    assert not (tmp_path / "organ-state.json").exists() and handler.state["txn"] is None
    assert AD._read_last_sha() == A and AD.read_rollback_hold().status == "none"


def test_an_unknown_kind_does_not_fall_through_to_the_deploy_leg(tmp_path):
    handler, port = _live(tmp_path)
    stray = _repair_op("kino.not-a-kind")
    assert not handler.preflight(stray).ok
    with pytest.raises(OperationFailed):
        handler.execute(stray)
    assert port.calls == [] and handler.state["txn"] is None


@pytest.mark.parametrize("kind", REPAIR_TWO)
def test_a_repair_op_through_the_backend_is_refused_with_zero_runner_calls(tmp_path, kind):
    core, handler = _core(tmp_path)
    runner = _NoRunner()
    handler.port.runner = runner
    op, mutation = _repair_op(kind), _repair_mutation(kind)
    pre = core.preflight(op)
    assert not pre.ok and pre.classification == "refused" and "no live handler serves" in pre.detail
    for call in (core.execute, core.verify_operation, core.rollback_intent):
        with pytest.raises(OperationFailed, match="no live handler serves"):
            call(op)
    assert not core.can_rollback(mutation).ok
    with pytest.raises(OperationFailed, match="no live handler serves"):
        core.rollback_mutation(mutation)
    assert runner.calls == [] and handler.port.calls == []


def test_the_live_observation_carries_the_merged_sims_keys_and_says_what_it_cannot_know(tmp_path):
    sim, live = SimRig(tmp_path).h.observe("kino", "system"), LiveRig(tmp_path).h.observe("kino", "system")
    assert set(live) == set(sim)
    assert live["last_repair"] is None and live["last_update"] is None and live["txn"] is None and live["failed_invariants"] == sim["failed_invariants"] == []
    rig = LiveRig(tmp_path)
    rig.h.state["txn"] = {"op": "o", "prev": A, "new": B}
    rig.h.state["last_update"] = {"new_sha": B}
    obs = rig.h.observe("kino", "system")
    assert obs["txn"] == {"op": "o", "prev": A, "new": B} and obs["last_update"] == {"new_sha": B}
    rig.port.present = False  # an unhealthy host reports its failed invariants, as the sim does
    unhealthy = rig.h.observe("kino", "system")
    assert unhealthy["problems"] and unhealthy["failed_invariants"]
    sim_rig = SimRig(tmp_path)
    state = sim_rig.h.dump_state()
    state["deploy"]["present"] = False
    sim_rig.h.load_state(state)
    assert unhealthy["failed_invariants"] == sim_rig.h.observe("kino", "system")["failed_invariants"]


# =======================================================================================================
# Fix round 2 (B2): the in-flock re-check, nothing written when a deployer ran in the preflight gap
# =======================================================================================================


def _to_deploy_preflight_ok(tmp_path):
    handler, port = _live(tmp_path)
    advance, gate, deploy = _plan(SimpleNamespace(h=handler), "update")
    handler.execute(advance)
    handler.execute(gate)
    assert handler.preflight(deploy).ok
    port.calls.clear()
    return handler, port, deploy


def _marker_bytes():
    path = AD._hold_file()
    return path.read_bytes() if path.exists() else None


def _gap_deployer_moved_the_deployed_sha():
    AD._write_last_sha(C)


def _gap_deployer_held_the_new_sha():
    AD.write_rollback_hold(B, A)


def _gap_deployer_left_a_garbage_marker():
    AD._state_dir().mkdir(parents=True, exist_ok=True)
    AD._hold_file().write_text("garbage not a marker\n", encoding="utf-8")


GAPS = {"moved-deployed-sha": _gap_deployer_moved_the_deployed_sha, "hold-for-new": _gap_deployer_held_the_new_sha, "garbage-marker": _gap_deployer_left_a_garbage_marker}


@pytest.mark.parametrize("gap", sorted(GAPS))
def test_a_deployer_in_the_preflight_gap_halts_the_deploy_with_nothing_written(tmp_path, gap):
    handler, port, deploy = _to_deploy_preflight_ok(tmp_path)
    GAPS[gap]()
    last_before, marker_before = AD._read_last_sha(), _marker_bytes()
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(deploy)
    ran = [c for c in port.calls if not c.startswith("lock-")]
    assert ran == [], ran  # no rsync, no restart, no stage, no hold write
    assert AD._read_last_sha() == last_before and _marker_bytes() == marker_before
    assert handler.state["txn"] is None and handler.state["tree"] == A


def test_a_moved_checkout_in_the_gap_halts_the_deploy_too(tmp_path):
    handler, port, deploy = _to_deploy_preflight_ok(tmp_path)
    port.head = C
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(deploy)
    assert [c for c in port.calls if not c.startswith("lock-")] == [] and handler.state["txn"] is None


def test_the_deploy_recheck_passes_when_nothing_moved(tmp_path):
    handler, port, deploy = _to_deploy_preflight_ok(tmp_path)
    handler.execute(deploy)
    assert AD._read_last_sha() == B and "rsync" in port.calls


def test_a_moved_checkout_or_a_bad_marker_in_the_gap_halts_the_gate_before_any_build(tmp_path):
    handler, port = _live(tmp_path)
    advance, gate, _deploy = _plan(SimpleNamespace(h=handler), "update")
    handler.execute(advance)
    assert handler.preflight(gate).ok
    port.calls.clear()
    port.head = C
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(gate)
    port.head = B
    AD._state_dir().mkdir(parents=True, exist_ok=True)
    AD._hold_file().write_text("garbage\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(gate)
    AD._hold_file().unlink()
    AD.write_rollback_hold(B, A)
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(gate)
    assert [c for c in port.calls if not c.startswith("lock-")] == [] and handler.state["gate_passed_sha"] is None and handler.state["build_sha"] is None


def test_a_bad_marker_in_the_gap_halts_the_advance_before_the_reconcile_channel(tmp_path):
    handler, port = _live(tmp_path)
    advance = _plan(SimpleNamespace(h=handler), "update")[0]
    assert handler.preflight(advance).ok
    port.calls.clear()
    _gap_deployer_left_a_garbage_marker()
    with pytest.raises(RuntimeError, match="deployer ran in the preflight gap"):
        handler.execute(advance)
    assert "advance" not in port.calls and port.reconcile["consumed"] is False and port.head == A


# =======================================================================================================
# Fix round 2 (D1): the rollback over the one-slot marker
# =======================================================================================================


def _halt_deploy_for_rollback(handler, port):
    ops = _plan(SimpleNamespace(h=handler), "update")
    port.faults["restart"] = 1
    for op in ops[:2]:
        handler.execute(op)
    mutation = handler.rollback_intent(ops[2])
    with pytest.raises(RuntimeError):
        handler.execute(ops[2])
    port.calls.clear()
    return mutation


def test_rollback_with_no_prior_hold_records_no_replaced_hold(tmp_path):
    handler, port = _live(tmp_path)
    AD._hold_file().unlink(missing_ok=True)
    mutation = _halt_deploy_for_rollback(handler, port)
    handler.rollback_mutation(mutation)
    assert "replaced_hold" not in handler.state["last_rollback"] and AD.read_rollback_hold().bad_sha == B


def test_rollback_over_the_same_hold_is_unchanged_and_records_no_replaced_hold(tmp_path):
    handler, port = _live(tmp_path)
    mutation = _halt_deploy_for_rollback(handler, port)  # the failed deploy itself wrote nothing; seed the same hold
    AD.write_rollback_hold(B, A, at=1700000000)
    handler.rollback_mutation(mutation)
    assert "replaced_hold" not in handler.state["last_rollback"] and AD.read_rollback_hold().bad_sha == B


def test_rollback_over_a_valid_hold_for_another_revision_replaces_it_and_says_so(tmp_path, capsys):
    handler, port = _live(tmp_path)
    mutation = _halt_deploy_for_rollback(handler, port)
    AD.write_rollback_hold(C, A, at=1700000000)  # a valid hold for a DIFFERENT bad sha
    handler.rollback_mutation(mutation)
    hold = AD.read_rollback_hold()
    assert (hold.bad_sha, hold.to_sha) == (B, A)  # parity with the sim: the one slot now guards this rollback
    assert handler.state["last_rollback"]["replaced_hold"] == {"from": C, "to": A, "at": 1700000000}
    err = capsys.readouterr().err
    assert f"rollback replaced the rolled-back-from hold for {C} with {B}" in err and "one-slot marker" in err and "@f1915a60e9" in err
    assert AD._read_last_sha() == A and "stage-rsync" in port.calls  # the rollback still completed


def test_rollback_over_an_invalid_marker_refuses_before_writing_or_touching_anything(tmp_path):
    handler, port = _live(tmp_path)
    mutation = _halt_deploy_for_rollback(handler, port)
    AD._hold_file().write_text("garbage\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Inspect the marker"):
        handler.rollback_mutation(mutation)
    assert [c for c in port.calls if not c.startswith("lock-")] == []  # no hold write, stage, rsync or restart
    assert AD._hold_file().read_text(encoding="utf-8") == "garbage\n" and AD._read_last_sha() == A
    assert handler.state["txn"] is not None  # still unreversed: the operator inspects and retries


# =======================================================================================================
# Fix round 2 (A4, A5)
# =======================================================================================================


def test_advance_surfaces_a_refused_reconcile_adapter_with_a_clear_message(tmp_path, monkeypatch):
    port = _port(_NoRunner())

    def refuse():
        raise AD.DeployRefused("no supervisor reconcile authorization in the environment")

    monkeypatch.setattr(AD, "reconcile_adapter_or_refuse", refuse)
    ok, detail = port.advance(B)
    assert ok is False and "reconcile adapter refused" in detail and "no supervisor reconcile authorization" in detail


@pytest.mark.parametrize("failure", ["rc", "timeout", "oserror"])
def test_a_failed_or_timed_out_stage_creation_still_removes_the_exact_validated_path(failure):
    from tools._organ_lifecycle import CommandResult, CommandTimeout

    calls = []

    class Runner:
        def run(self, argv, **_kw):
            inner = argv[-1]
            calls.append(inner)
            if inner.startswith("p="):
                return CommandResult(0, "hdr\n/dev/x 100 1 5242880 1% /\n", "")
            if "mkdir" in inner:
                if failure == "rc":
                    return CommandResult(1, "", "mkdir: cannot create directory: Input/output error")
                raise (CommandTimeout("x", 1) if failure == "timeout" else OSError("boom"))
            return CommandResult(0, "", "")

    port = _port(Runner())
    with pytest.raises(KL.StageError):
        port.new_stage(A)
    assert calls[-1] == f"rm -rf -- /r/stage/{A[:12]}-abcd1234"


def test_a_stage_dir_that_already_exists_is_never_removed_by_the_failed_create():
    from tools._organ_lifecycle import CommandResult

    calls = []

    class Runner:
        def run(self, argv, **_kw):
            calls.append(argv[-1])
            if argv[-1].startswith("p="):
                return CommandResult(0, "hdr\n/dev/x 100 1 5242880 1% /\n", "")
            return CommandResult(1, "", "mkdir: cannot create directory: File exists")

    port = _port(Runner())
    with pytest.raises(KL.StageError):
        port.new_stage(A)
    assert not any(c.startswith("rm ") for c in calls)
