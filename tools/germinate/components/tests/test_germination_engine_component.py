"""T-5106 T1-T3: the germination-engine component's install leg (``install --bootstrap``), configure leg and self-health (verify).

Every test runs on a tmp_path stand-in: a temporary checkout holding COPIES of the component
files and a registry, over a simulated host. Only ``test_real_*`` read the real repo (read-only).
Nothing here touches a live host: the handler binds only to the simulated backend.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine import bootstrap as B
from tools.germinate.engine.backend import KILL_POINTS, SimulatedHostBackend, SimulatedKill
from tools.germinate.engine.contract import load_contract
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import families as F
from tools.germinate.op_registry import ENGINE_KINDS, SUBSTRATE_CLASS, load_op_registry
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.planner_sandbox.state_machine.states import State
from tools.germinate.planner_sandbox.postboot import marker as MK
from tools.germinate.registry.contract_digest import compute_contract_digest
from tools.germinate.registry.tests.open_ticket import assert_open_ticket

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = (
    "germination-engine.yaml", "germination-engine.py", "germination-engine_handlers.py",
    "germination_engine_model.py", "germination_engine_marker.py", "germination_engine_observation.py",
    "germination_engine_operations.py", "germination-engine.invariants.yaml",
)
CID = "germination-engine"
OTHER = "comp-a"
BOOT_A = "00000000-0000-4000-8000-00000000000a"
BOOT_B = "00000000-0000-4000-8000-00000000000b"


def fixture_repo(tmp_path):
    """A tmp checkout: the real engine component files, one ordinary component, and a registry over both."""

    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    _p, other_digest = H.write_contract(repo, OTHER, ops={"install": [H.dir_op("op-1", "/srv/k", owner="sim")]})
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp / "germination-engine.yaml")), H.row(OTHER, other_digest)])
    write_instance(repo)
    return repo


SEATS = {"role-a": ("alice", 1000), "role-b": ("bob", 1001)}


def write_instance(repo, seats=None, *, instance_id="inst-0", raw=None):
    """The fixture's instance.yaml: the planner's roster input (T2). ``raw`` writes it verbatim."""

    if raw is not None:
        (repo / "instance.yaml").write_text(raw, encoding="utf-8")
        return
    roles = {role: {"account": acct, "identity": {"uid": uid}} for role, (acct, uid) in (seats or SEATS).items()}
    (repo / "instance.yaml").write_text(yaml.safe_dump({"instance": {"id": instance_id}, "roles": roles}), encoding="utf-8")


def add_component(repo, cid="comp-b"):
    """Register one more ordinary component in the fixture registry (a post-bootstrap addition)."""

    _p, digest = H.write_contract(repo, cid, ops={"install": [H.dir_op("op-2", "/srv/k2", owner="sim")]})
    doc = yaml.safe_load((repo / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(repo / "tools/germinate/components/germination-engine.yaml")),
                           H.row(OTHER, next(r for r in doc["systems"] if r["id"] == OTHER)["contract"]["digest"]), H.row(cid, digest)])


def warm_engine(tmp_path, repo=None):
    """A bootstrapped host (C3 met by the engine's own install): where configure starts."""

    eng = cold_engine(tmp_path, repo)
    bootstrap_install(eng)
    return eng


def configure(eng, **desired):
    plan = eng.plan("configure", "system", CID, desired=desired or None)
    outcomes = eng.apply("configure", "system", CID, plan_digest=plan.digest, desired=desired or None)
    return plan, outcomes


def observed(eng):
    return eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS))[CID]


def load_planner(path=None):
    import importlib.util

    path = path or COMPONENTS / "germination-engine.py"
    spec = importlib.util.spec_from_file_location("_t2_planner_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cold_engine(tmp_path, repo=None, *, boot=BOOT_A, **kwargs):
    """A booted simulated host whose postboot is NOT met (no marker): the cold-host starting point."""

    repo = repo or fixture_repo(tmp_path)
    eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, **kwargs)
    eng.backend.simulate_boot(boot)
    return eng


def bootstrap_install(eng):
    plan = eng.plan("install", "system", CID, bootstrap=True)
    outcomes = eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return plan, outcomes


def _ops(plan):
    return plan.nodes[0].operations


def _marker_path(eng):
    return eng.backend.postboot_marker_path


# --- contract, registry row, discovery -------------------------------------------


def test_real_contract_loads_with_its_pinned_digests():
    path = COMPONENTS / "germination-engine.yaml"
    contract = load_contract(path, load_op_registry())
    assert contract.privilege["bootstrap_root"] == frozenset(ENGINE_KINDS)
    # T4: the ONLY seat kind is the staged-unit atomic-write (no engine kind is ever seat); the one gate is operator-class
    assert contract.privilege["seat"] == frozenset({"atomic-write"}) and not contract.privilege.get("broker_runtime")
    assert not (contract.privilege["seat"] & set(ENGINE_KINDS))
    assert contract.scopes == frozenset({"system"}) and contract.depends_on == ()
    assert set(contract.legs) == {"install", "configure", "update", "remove", "repair", "verify"}
    # T5 adds the independent-agent decommission gate (answered only by a grant; see test_germination_engine_remove.py)
    assert {g.id: g.approval_class for g in contract.gates.values()} == {"engine-update-cutover": "operator", "decommission": "independent-agent"}
    assert contract.desired_schema["update_trigger"].enum == ("operator", "scheduled")
    assert contract.desired_schema["update_trigger"].default == "operator"
    assert contract.desired_schema["update_policy"].enum == ("auto", "manual")
    assert contract.desired_schema["update_policy"].default == "auto"
    body = yaml.safe_load(path.read_text())["component"]
    assert body["contract_digest"] == compute_contract_digest(path)
    assert body["emitter"]["interface"] == "org.pantheon.Health1"
    assert body["emitter"]["bus"] == "system"
    assert body["invariant_list_id"] == "org.pantheon.germination-engine/v1" and "invariant_list_digest" in body


def test_real_registry_row_validates_pinned_and_partial_with_install_and_configure_moved():
    from tools.germinate.registry.validate import EXTERNAL_UNRESOLVED_WARN, errors, validate_repo

    # The echo row is an external pin with no resolver here: warn mode downgrades ONLY that
    # unresolved finding (pin checks stay errors), so this asserts this row, not the fetch (T-6577).
    assert errors(validate_repo(REPO_ROOT, external_unresolved=EXTERNAL_UNRESOLVED_WARN)) == []
    doc = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in doc["systems"] if r.get("id") == CID]
    assert row["contract_adoption"] == "partial"
    assert row["contract"]["digest"] == compute_contract_digest(COMPONENTS / "germination-engine.yaml")
    assert row["legacy_coverage"]["install"]["status"] == "partial"
    assert row["legacy_coverage"]["configure"]["status"] == "partial"
    live_owner = assert_open_ticket(REPO_ROOT, row["legs"]["configure"]["ticket"])
    assert row["legs"]["configure"] == {
        "status": "partial", "ticket": live_owner, "gap": row["legs"]["configure"]["gap"],
    } and "simulated only; live path T-6376" in row["legs"]["configure"]["gap"]
    assert "plan_configure" not in row.get("adoption_gaps", {})
    for leg in ("update", "remove"):  # T4 / T5: simulated only; the live path is T-6376
        for cell in (row["legacy_coverage"][leg], row["legs"][leg]):
            assert cell["status"] == "partial" and cell["ticket"] == live_owner, leg
            assert "simulated only; live path T-6376" in cell["gap"], leg
    assert "plan_update" not in row["adoption_gaps"]
    assert "adoption_evidence.gates" not in row["adoption_gaps"]  # T5: both gates (operator + independent-agent decommission) are evidenced
    assert "test_accept_gates_cannot_answer_the_decommission_gate" in row["adoption_evidence"]["gates"]
    assert "plan_remove" not in row["adoption_gaps"] and set(row["adoption_gaps"]) == {"adoption_evidence.emitter"}
    assert "plan_repair" not in row["adoption_gaps"]  # T-6466: the repair leg is shipped
    health_owners: set[str] = set()
    for health in (row["legs"]["health"], row["legacy_coverage"]["health"]):  # T3: partial, residual T-7191 (live exporter + alert delivery; T-6385 landed the dark emitter)
        assert health["status"] == "partial"
        health_owners.add(assert_open_ticket(REPO_ROOT, health["ticket"]))
        assert "CURRENT (Recovery-signed 2026-11-10) invariant list" in health["gap"] and "SIMULATED" in health["gap"] and "dark Health1 emitter" in health["gap"]
    assert "verify_contract" not in row["adoption_gaps"]  # a bound list closes it
    assert len(health_owners) == 1, health_owners  # legs.health == legacy_coverage.health (same owner)
    assert row["adoption_gaps"]["adoption_evidence.emitter"]["ticket"] in health_owners


def test_exemption_owner_constant_matches_the_contract_check():
    from tools.germinate.engine import contract as C

    assert C.ENGINE_KINDS_OWNER == B.ENGINE_COMPONENT == CID


def test_discovery_serves_exactly_the_engine_kinds_as_root_substrate_never_broker_admitted(tmp_path):
    eng = cold_engine(tmp_path)
    for kind in ENGINE_KINDS:
        entry = eng.backend.op_registry.get(kind)
        assert (entry.capability_class, entry.privilege, entry.substrate, entry.broker_admitted) == (SUBSTRATE_CLASS, "root", True, False)
        assert eng.backend.handles(kind)
    assert eng.backend.op_registry.digest == load_op_registry().digest  # OP_KINDS adds nothing beyond ENGINE_KINDS


# --- install --bootstrap -----------------------------------------------------------


def test_bootstrap_converges_then_reruns_empty(tmp_path):
    eng = cold_engine(tmp_path)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("install", "system", CID)  # C3 is intact without the flag
    plan, [outcome] = bootstrap_install(eng)
    ops = _ops(plan)
    kinds = [op.kind for op in ops]
    assert kinds[0] == "engine.component-locks.ensure" and kinds[-1] == "engine.postboot-marker.write"  # marker LAST
    assert kinds.count("engine.gates-tree.ensure") == 1 and kinds.index("engine.gates-tree.ensure") == len(kinds) - 2
    assert [op.layer for op in ops] == sorted(op.layer for op in ops)
    assert ops[0].target == "locks:dir"
    assert {op.target for op in ops if op.target.startswith("locks:component:")} == {
        "locks:component:" + c for c in (CID, OTHER)
    }
    assert {op.privilege for op in ops} == {"root"} and {op.owner for op in ops} == {"root"}
    assert {op.crash_contract for op in ops} == {"write-ahead-inverse-durable"}
    assert {op.inverse["restore"] for op in ops} == {"preimage"}
    assert {op.provenance["planner"] for op in ops} == {CID}
    assert outcome.state == "SATISFIED"
    marker = MK.read_marker(_marker_path(eng))
    assert isinstance(marker, MK.MarkerPresent) and marker.boot_id == BOOT_A
    # an identical rerun plans nothing, in bootstrap mode and in plain mode (C3 is now met)
    assert _ops(eng.plan("install", "system", CID, bootstrap=True)) == ()
    assert _ops(eng.plan("install", "system", CID)) == ()


def test_plan_remove_is_gated_and_plans_the_retirement_t5(tmp_path):
    """T5 replaces the T1 placeholder: remove now plans (the engine-only host), behind the decommission gate; the full
    matrix is in test_germination_engine_remove.py."""

    eng = cold_engine(tmp_path)
    bootstrap_install(eng)
    plan = eng.plan("remove", "system", CID)
    ops = _ops(plan)
    assert ops[0].gate == "decommission" and ops[-1].kind == "engine.postboot-marker.write"
    assert dict(ops[-1].desired)["state"] == "retired"
    with pytest.raises(EngineRefusal, match="grant-required"):
        eng.apply("remove", "system", CID, plan_digest=plan.digest, accept_gates=frozenset())  # no grant consumer wired


def test_reboot_recover_replans_locks_and_marker(tmp_path):
    eng = cold_engine(tmp_path)
    bootstrap_install(eng)
    obs = eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS))[CID]
    assert obs["locks"] == {"dir": True, "components": sorted([CID, OTHER])} and obs["gates_tree"] is True
    eng.backend.simulate_boot(BOOT_B)  # a reboot: tmpfs locks and the run-dir marker are gone / stale
    obs = eng.backend.observe(CID, "system", frozenset(ENGINE_KINDS))[CID]
    assert obs["locks"] is None and obs["marker"]["state"] == "stale" and obs["gates_tree"] is True  # boot-bound
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("install", "system", CID)
    plan, [outcome] = bootstrap_install(eng)
    kinds = [op.kind for op in _ops(plan)]
    assert "engine.gates-tree.ensure" not in kinds  # the persistent tree is left alone
    assert kinds[0] == "engine.component-locks.ensure" and kinds[-1] == "engine.postboot-marker.write"
    assert outcome.state == "SATISFIED"
    assert MK.read_marker(_marker_path(eng)) == MK.MarkerPresent(BOOT_B)
    assert _ops(eng.plan("install", "system", CID)) == ()


def test_bootstrap_unlocks_c3_for_a_normal_install(tmp_path):
    eng = cold_engine(tmp_path)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("install", "system", OTHER)
    bootstrap_install(eng)
    plan = eng.plan("install", "system", OTHER)  # no flag
    [outcome] = eng.apply("install", "system", OTHER, plan_digest=plan.digest)
    assert outcome.state == "SATISFIED" and eng.backend.entry("/srv/k") is not None


def test_planning_is_a_pure_read(tmp_path):
    eng = cold_engine(tmp_path)
    before = H.tree_snapshot(eng.backend.root)
    eng.plan("install", "system", CID, bootstrap=True)
    assert H.tree_snapshot(eng.backend.root) == before  # plan writes nothing, claims nothing


def test_scheduled_and_daemon_contexts_refuse_an_engine_root_op(tmp_path):
    """Engine half of (iii): a root engine op is admitted in the operator context only."""

    from tools.germinate.engine.context import InvocationContext

    repo = fixture_repo(tmp_path)
    warm = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    warm.backend.simulate_postboot()  # postboot met, nothing else laid down: the plain plan has root engine ops
    assert _ops(warm.plan("install", "system", CID))
    for kind in ("scheduled", "daemon"):
        eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, context=InvocationContext(kind))
        with pytest.raises(EngineRefusal, match="context-refused"):
            eng.plan("install", "system", CID)


def test_ops_are_refused_by_a_handler_for_a_foreign_subject(tmp_path):
    eng = cold_engine(tmp_path)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    from dataclasses import replace

    op = _ops(plan)[0]
    handler = eng.backend.handler(op.kind)
    bad = replace(op, target="locks:elsewhere").to_install_operation()
    assert handler.preflight(bad).ok is False
    gates_op = next(o for o in _ops(plan) if o.kind == "engine.gates-tree.ensure")
    assert handler.preflight(replace(gates_op, target="gates:other").to_install_operation()).ok is False


def test_receipts_record_root_ops_with_simulated_evidence_scope(tmp_path):
    eng = cold_engine(tmp_path)
    _plan, [outcome] = bootstrap_install(eng)
    store = RunStore(eng.backend.run_state_root("system"))
    with store.open(store.find(outcome.run_id)) as handle:
        record = handle.read_record()
    assert record["receipts"] and {o["crash_contract"] for o in record["operations"]} == {"write-ahead-inverse-durable"}
    assert eng.backend.evidence_scope == "simulated"


# --- failure, kill and rollback ------------------------------------------------------


def test_halted_bootstrap_rollback_is_postboot_unmet(tmp_path):
    """The Q1 residual, pinned: rollback is NOT covered by the exemption, so a bootstrap run that halts
    before the marker (postboot still unmet) cannot be rolled back through the engine."""

    eng = cold_engine(tmp_path)
    plan = eng.plan("install", "system", CID, bootstrap=True)
    gates = next(o for o in _ops(plan) if o.kind == "engine.gates-tree.ensure")
    eng.backend.faults.fail = {gates.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    assert not _marker_path(eng).exists()  # the marker op never ran
    holder = coordinator.read_claim(eng.backend.gates_root, "sim", CID)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.rollback(holder["run_id"])
    assert coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"] == holder["run_id"]  # still held, still HALTED
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.verify("system", CID)


def _killed_run(tmp_path, point, *, seed_stale_marker=False):
    repo = fixture_repo(tmp_path)
    eng = cold_engine(tmp_path, repo)
    if seed_stale_marker:
        eng.backend.postboot_marker_path.parent.mkdir(mode=0o700)
        MK.write_marker(BOOT_B, eng.backend.postboot_marker_path)  # a marker from another boot
    plan = eng.plan("install", "system", CID, bootstrap=True)
    marker_op = _ops(plan)[-1]
    assert marker_op.kind == "engine.postboot-marker.write"
    eng.backend.faults.kill = (marker_op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("install", "system", CID, plan_digest=plan.digest, bootstrap=True)
    return repo, plan


@pytest.mark.parametrize("point", KILL_POINTS)
def test_kill_then_reconcile_then_rollback_restores_preimage(tmp_path, point):
    repo, plan = _killed_run(tmp_path, point)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    holder = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)
    run_id = holder["run_id"]
    marker_present = _marker_path(eng2).exists()
    if not marker_present:
        # killed before the marker landed: C3 is still unmet, so the engine cannot reconcile or roll back (Q1 residual)
        with pytest.raises(EngineRefusal, match="postboot-unmet"):
            eng2.reconcile_run(run_id, executor_dead=True)
        return
    settled = eng2.reconcile_run(run_id, executor_dead=True)
    if settled.state == "SATISFIED":
        # killed after the receipt was durable: reconcile completes the run, rollback is closed (absorbing), the install stands
        with pytest.raises(EngineRefusal, match="rollback-refused"):
            eng2.rollback(run_id)
        assert MK.read_marker(_marker_path(eng2)) == MK.MarkerPresent(BOOT_A)
        return
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert not _marker_path(eng2).exists()  # the preimage was "no marker": rollback unlinks it
    obs = eng2.backend.observe(CID, "system", frozenset(ENGINE_KINDS))[CID]
    assert obs["locks"] is None or obs["locks"]["dir"] is False  # the whole engine install is undone
    assert obs["gates_tree"] is False


def test_marker_rollback_restores_the_preimage(tmp_path):
    """Q7: the marker is the only real-file effect; a rollback restores the previous bytes (a stale marker)."""

    repo, plan = _killed_run(tmp_path, "after-execute", seed_stale_marker=True)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    path = _marker_path(eng2)
    assert MK.read_marker(path) == MK.MarkerPresent(BOOT_A)  # the killed run had replaced the stale marker
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    eng2.reconcile_run(run_id, executor_dead=True)
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    assert MK.read_marker(path) == MK.MarkerPresent(BOOT_B)  # the stale preimage is back, byte for byte
    assert json.loads(path.read_text(encoding="utf-8")) == {"marker_version": 1, "boot_id": BOOT_B}


# --- the dark surface -----------------------------------------------------------------


def test_planner_refuses_an_unreadable_boot_id(tmp_path):
    eng = cold_engine(tmp_path)
    eng.backend.boot_id_path.unlink()
    with pytest.raises(EngineRefusal, match=r"plan-refused:.*boot id unreadable"):
        eng.plan("install", "system", CID, bootstrap=True)


def test_handler_binds_only_to_a_simulated_backend(tmp_path):
    eng = cold_engine(tmp_path)
    handler = eng.backend.handler("engine.gates-tree.ensure")
    handler.bind_backend(eng.backend)  # the simulated backend binds

    class NotSimulated:
        evidence_scope = "simulated"

    for bad in (object(), NotSimulated()):
        with pytest.raises(ValueError, match="simulated backend"):
            handler.bind_backend(bad)
    spoof = SimulatedHostBackend(tmp_path / "spoof")
    spoof.evidence_scope = "live"
    with pytest.raises(ValueError, match="simulated backend"):
        handler.bind_backend(spoof)
    # an unbound handler does nothing: it cannot be driven without a backend
    unbound = type(handler)()
    with pytest.raises(Exception, match="not bound"):
        unbound.observe(CID, "system")


def test_a_non_simulated_backend_cannot_register_the_handler(tmp_path):
    """The chain: a backend factory that binds handlers (as register_handler does) fails closed at wiring."""

    repo = fixture_repo(tmp_path)

    class Live:
        def __init__(self, registry, handlers):
            for handler in handlers:
                bind = getattr(handler, "bind_backend", None)
                if bind is not None:
                    bind(self)

    with pytest.raises(EngineRefusal, match="component-registration-refused:.*simulated backend"):
        Engine.from_checkout(None, repo_root=repo, backend_factory=lambda reg, handlers: Live(reg, handlers))


def test_register_handler_calls_bind_backend_before_serving_kinds(tmp_path):
    calls = []

    class Probe:
        name = "probe"
        kinds = frozenset({"mkdir_probe"})

        def bind_backend(self, backend):
            calls.append(backend)
            raise ValueError("refused")

    backend = SimulatedHostBackend(tmp_path / "sim")
    with pytest.raises(ValueError, match="refused"):
        backend.register_handler(Probe())
    assert calls == [backend] and not backend.handles("mkdir_probe")  # nothing half-registered


def test_germinate_postboot_unit_sha_pin_and_shape():
    unit = REPO_ROOT / "tools" / "systemd" / "system" / "germinate-postboot.service"
    doc = yaml.safe_load((COMPONENTS / "host-substrate.manifest.yaml").read_text(encoding="utf-8"))
    entry = doc["units"]["germinate-postboot.service"]
    assert entry["sha256"] == hashlib.sha256(unit.read_bytes()).hexdigest()  # (a) sha == the committed source
    assert entry["source"] == "tools/systemd/system/germinate-postboot.service"
    assert entry["path"] == "/etc/systemd/system/germinate-postboot.service"
    assert entry["enable"] is False  # (b) dark
    assert set(entry) == {"path", "source", "sha256", "enable"}  # same shape as pantheon-oom-shield.service
    assert set(doc["units"]["pantheon-oom-shield.service"]) == set(entry)
    text = unit.read_text(encoding="utf-8")
    body = [line for line in text.splitlines() if line and not line.startswith("#")]
    for line in ("After=local-fs.target", "Before=multi-user.target", "Type=oneshot", "RemainAfterExit=yes",
                 "ExecStart=/usr/local/sbin/germinate-postboot", "ConditionPathExists=/usr/local/sbin/germinate-postboot"):
        assert line in body, line
    assert "[Install]" not in text  # nothing here can be enabled by this change
    header = text.split("[Unit]")[0].lower()
    for words in ("install --bootstrap --system germination-engine", "t-6376", "dark", "never enabled", "idempotent"):
        assert words in header, words
    # (c) the existing entries and legacy requirements are untouched
    assert doc["units"]["pantheon-oom-shield.service"]["sha256"] == "71f66def55fbff43c77b367f54dacf7bf55fde9cb23d9027a0700f641c5c0cd2"
    assert doc["units"]["pantheon-oom-shield.timer"]["sha256"] == "94336407574efc5499d454f2ee47b8205be32c7e8b81cdec992c8f5fe8c414f7"
    assert len(doc["legacy_requirements"]) == 6  # T-7742: + the pinned exe-sync executable; T-6011: the persistent codex-recovery-public dir became a paths entry
    assert F.load_manifest(doc, repo_root=REPO_ROOT).section("units")["germinate-postboot.service"]["enable"] is False


# --- T2: configure -----------------------------------------------------------------------


def test_configure_converges_then_reruns_empty(tmp_path):
    eng = warm_engine(tmp_path)
    plan, [outcome] = configure(eng)
    ops = _ops(plan)
    assert outcome.state == "SATISFIED"
    assert [op.layer for op in ops] == sorted(op.layer for op in ops)
    assert [op.target for op in ops if op.kind == "engine.gates-tree.ensure"] == [
        "gates:subtree:system", "gates:subtree:seat-1000", "gates:subtree:seat-1001"]  # system first, then uid order
    assert ops[-1].kind == "engine.config-record.write" and ops[-1].target == "config:record"
    assert not [op for op in ops if op.kind == "engine.postboot-marker.write"]
    assert {op.privilege for op in ops} == {"root"} and {op.owner for op in ops} == {"root"}
    assert {op.crash_contract for op in ops} == {"write-ahead-inverse-durable"}
    assert {op.inverse["restore"] for op in ops} == {"preimage"}
    sub = next(op for op in ops if op.target == "gates:subtree:seat-1001")
    assert dict(sub.desired) == {"tree": "subtree", "name": "seat-1001", "instance": "inst-0", "components": ",".join(sorted([CID, OTHER]))}
    obs = observed(eng)
    assert obs["gates_subtrees"] == {n: sorted([CID, OTHER]) for n in ("seat-1000", "seat-1001", "system")}
    assert obs["config"]["update_policy"] == "auto" and obs["config"]["instance_id"] == "inst-0"
    assert _ops(eng.plan("configure", "system", CID)) == ()
    assert _ops(eng.plan("install", "system", CID)) == ()  # the install leg is untouched by configure


def test_update_policy_defaults_auto_and_manual_via_set_and_bad_enum_refused(tmp_path):
    eng = warm_engine(tmp_path)
    configure(eng)
    assert observed(eng)["config"]["update_policy"] == "auto"
    plan = eng.plan("configure", "system", CID, desired={"update_policy": "manual"})
    [op] = _ops(plan)  # only the record op: nothing else moved
    assert op.kind == "engine.config-record.write" and op.desired["update_policy"] == "manual"
    eng.apply("configure", "system", CID, plan_digest=plan.digest, desired={"update_policy": "manual"})
    assert observed(eng)["config"]["update_policy"] == "manual"
    assert _ops(eng.plan("configure", "system", CID, desired={"update_policy": "manual"})) == ()
    assert [op.kind for op in _ops(eng.plan("configure", "system", CID))] == ["engine.config-record.write"]  # default auto again
    with pytest.raises(EngineRefusal, match="inputs-refused.*update_policy"):
        eng.plan("configure", "system", CID, desired={"update_policy": "sometimes"})
    with pytest.raises(EngineRefusal, match="inputs-refused.*not declared"):
        eng.plan("configure", "system", CID, desired={"other": "x"})


def test_config_record_tracks_roster_and_registry_digests(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    record = observed(eng)["config"]
    assert set(record) == {"schema", "update_policy", "instance_id", "roster_sha256", "components_sha256"}
    assert record["schema"] == "pantheon-germinate-engine-config/v1"
    # an unrelated instance.yaml edit (a comment, an extra key) does not replan: only (account, uid) pairs are hashed
    text = (repo / "instance.yaml").read_text(encoding="utf-8")
    (repo / "instance.yaml").write_text("# note\n" + text + "extra: 1\n", encoding="utf-8")
    assert _ops(eng.plan("configure", "system", CID)) == ()
    # a roster change moves the record digest (and lays the new seat); a renamed account moves only the digest
    write_instance(repo, {**SEATS, "role-c": ("carol", 1002)})
    assert [op.target for op in _ops(eng.plan("configure", "system", CID))] == ["gates:subtree:seat-1002", "config:record"]
    write_instance(repo, {"role-a": ("alice", 1000), "role-b": ("bobby", 1001)})
    assert [op.target for op in _ops(eng.plan("configure", "system", CID))] == ["config:record"]


def test_seat_added_to_roster_plans_new_subtree(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    write_instance(repo, {**SEATS, "role-c": ("carol", 1002)})
    plan, [outcome] = configure(eng)
    assert [op.target for op in _ops(plan)] == ["gates:subtree:seat-1002", "config:record"]
    assert outcome.state == "SATISFIED" and "seat-1002" in observed(eng)["gates_subtrees"]
    # a new component adds its lock leaf and its leaf in every subtree
    add_component(repo)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    plan = eng2.plan("configure", "system", CID)
    targets = [op.target for op in _ops(plan)]
    assert targets[0] == "locks:component:comp-b"
    assert [t for t in targets if t.startswith("gates:subtree:")] == [
        "gates:subtree:system", "gates:subtree:seat-1000", "gates:subtree:seat-1001", "gates:subtree:seat-1002"]
    eng2.apply("configure", "system", CID, plan_digest=plan.digest)
    assert all("comp-b" in leaves for leaves in observed(eng2)["gates_subtrees"].values())
    assert "comp-b" in observed(eng2)["locks"]["components"]
    assert _ops(eng2.plan("configure", "system", CID)) == ()


def test_configure_never_deletes_leaves(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    write_instance(repo, {"role-a": ("alice", 1000)})  # seat-1001 leaves the roster
    plan, _ = configure(eng)
    assert [op.target for op in _ops(plan)] == ["config:record"]  # only the digest moved
    assert "seat-1001" in observed(eng)["gates_subtrees"]  # its subtree stands
    # an extra leaf inside a subtree is neither pruned nor replanned (add-only)
    eng.backend.handler("engine.gates-tree.ensure")._subtrees["system"]["components"].append("zz-extra")
    assert _ops(eng.plan("configure", "system", CID)) == ()
    assert "zz-extra" in observed(eng)["gates_subtrees"]["system"]


@pytest.mark.parametrize(
    "raw, match",
    [
        (None, "instance.yaml unreadable"),
        ("- not a mapping\n", "not a mapping"),
        ("roles: {a: {account: x, identity: {uid: 5}}}\n", "no instance.id"),
        ("instance: {id: i}\n", "no roles"),
        ("instance: {id: i}\nroles: {}\n", "no roles"),
        ("instance: {id: i}\nroles: {a: {account: x, identity: {uid: '5'}}}\n", "positive integer"),
        ("instance: {id: i}\nroles: {a: {account: x, identity: {uid: 0}}}\n", "positive integer"),
        ("instance: {id: i}\nroles: {a: {account: x, identity: {uid: -3}}}\n", "positive integer"),
        ("instance: {id: i}\nroles: {a: {account: x, identity: {uid: true}}}\n", "positive integer"),
        ("instance: {id: i}\nroles: {a: {account: x}}\n", "positive integer"),
        ("instance: {id: i}\nroles: {a: {identity: {uid: 5}}}\n", "no account"),
        ("instance: {id: i}\nroles: {a: {account: x, identity: {uid: 5}}, b: {account: y, identity: {uid: 5}}}\n", "duplicate uid"),
    ],
)
def test_malformed_roster_refuses(tmp_path, raw, match):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    if raw is None:
        (repo / "instance.yaml").unlink()
    else:
        write_instance(repo, raw=raw)
    with pytest.raises(EngineRefusal, match=f"plan-refused:.*{match}"):
        eng.plan("configure", "system", CID)


def test_configure_rollback_restores_preimage(tmp_path):
    """A halted configure run is rolled back to the exact preimage: subtree leaf sets, lock leaves, config record."""

    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    before = observed(eng)
    add_component(repo)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    plan = eng2.plan("configure", "system", CID)
    record_op = _ops(plan)[-1]
    assert record_op.kind == "engine.config-record.write"
    eng2.backend.faults.fail = {record_op.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng2.apply("configure", "system", CID, plan_digest=plan.digest)
    mid = observed(eng2)
    assert all("comp-b" in leaves for leaves in mid["gates_subtrees"].values())  # the earlier ops landed
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    after = observed(eng2)
    keys = ("locks", "gates_tree", "gates_subtrees", "config")
    assert {k: after[k] for k in keys} == {k: before[k] for k in keys}
    assert MK.read_marker(_marker_path(eng2)) == MK.MarkerPresent(BOOT_A)  # the marker was never touched


def test_configure_rollback_from_nothing_removes_what_it_laid(tmp_path):
    eng = warm_engine(tmp_path)
    plan = eng.plan("configure", "system", CID)
    record_op = _ops(plan)[-1]
    eng.backend.faults.fail = {record_op.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    obs = observed(eng)
    assert obs["gates_subtrees"] == {} and obs["config"] is None and obs["gates_tree"] is True


@pytest.mark.parametrize("point", KILL_POINTS)
def test_configure_kill_then_reconcile_then_rollback(tmp_path, point):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    plan = eng.plan("configure", "system", CID)
    record_op = _ops(plan)[-1]
    eng.backend.faults.kill = (record_op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply("configure", "system", CID, plan_digest=plan.digest)
    eng2 = Engine.from_checkout(tmp_path / "sim", repo_root=repo)
    run_id = coordinator.read_claim(eng2.backend.gates_root, "sim", CID)["run_id"]
    settled = eng2.reconcile_run(run_id, executor_dead=True)
    if settled.state == "SATISFIED":
        with pytest.raises(EngineRefusal, match="rollback-refused"):
            eng2.rollback(run_id)
        assert observed(eng2)["config"]["update_policy"] == "auto"
        return
    assert eng2.rollback(run_id).state == "ROLLED_BACK"
    obs = observed(eng2)
    assert obs["config"] is None and obs["gates_subtrees"] == {}
    assert MK.read_marker(_marker_path(eng2)) == MK.MarkerPresent(BOOT_A)


def test_scheduled_and_daemon_configure_refused(tmp_path):
    from tools.germinate.engine.context import InvocationContext

    repo = fixture_repo(tmp_path)
    warm_engine(tmp_path, repo)
    for kind in ("scheduled", "daemon"):
        eng = Engine.from_checkout(tmp_path / "sim", repo_root=repo, context=InvocationContext(kind))
        with pytest.raises(EngineRefusal, match="context-refused"):
            eng.plan("configure", "system", CID)


@pytest.mark.parametrize("state", ["absent", "stale", "current"])
def test_plan_configure_never_emits_a_marker_op(state):
    planner = load_planner()
    marker = {"state": state, "boot_id": None if state == "absent" else "b"}
    for locks, gates in ((None, False), ({"dir": True, "components": [CID]}, True)):
        request = {"desired": {"update_policy": "auto"}, "observed": {CID: {
            "boot_id": BOOT_A, "marker": marker, "locks": locks, "gates_tree": gates, "gates_subtrees": {}, "config": None}}}
        ops = planner.plan_configure(request)
        assert ops and not [op for op in ops if op["kind"] == planner.MARKER_KIND or op["target"] == planner.MARKER_TARGET]
        assert {op["kind"] for op in ops} <= {planner.LOCKS_KIND, planner.GATES_KIND, planner.CONFIG_KIND}


def test_configure_on_unmet_host_refuses_postboot_unmet(tmp_path):
    eng = cold_engine(tmp_path)  # cold: no marker
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("configure", "system", CID)
    bootstrap_install(eng)
    eng.backend.simulate_boot(BOOT_B)  # stale marker: a new boot
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.plan("configure", "system", CID)


def test_configure_bootstrap_flag_still_refused(tmp_path):
    eng = warm_engine(tmp_path)
    with pytest.raises(EngineRefusal, match="bootstrap-refused"):
        eng.plan("configure", "system", CID, bootstrap=True)
    cold = cold_engine(tmp_path / "other")
    with pytest.raises(EngineRefusal, match="bootstrap-refused"):
        cold.plan("configure", "system", CID, bootstrap=True)


def test_install_plan_unchanged_by_desired_schema(tmp_path):
    """Declaring update_policy changes nothing for install: same ops, with or without the default in play."""

    eng = cold_engine(tmp_path)
    plain = eng.plan("install", "system", CID, bootstrap=True)
    again = eng.plan("install", "system", CID, desired={"update_policy": "auto"}, bootstrap=True)
    assert [op.to_json_obj() for op in _ops(plain)] == [op.to_json_obj() for op in _ops(again)]
    assert not [op for op in _ops(plain) if op.kind == "engine.config-record.write" or op.target.startswith("gates:subtree:")]
    layers = [(op.kind, op.layer, op.target) for op in _ops(plain)]
    assert [layer for _k, layer, _t in layers] == sorted(layer for _k, layer, _t in layers) and layers[-1][2] == "postboot:marker"
    assert [t for _k, _l, t in layers[:3]] == ["locks:dir", "locks:component:comp-a", "locks:component:germination-engine"]


def test_configure_does_not_widen_the_exemption():
    assert B.BOOTSTRAP_EXEMPTIONS == frozenset({("install", "system", CID, "operator")})  # ONE tuple, the T1 one
    for leg in ("configure", "update", "remove", "verify", "repair"):
        assert not B.is_exempt(leg, "system", CID, "operator"), leg
    assert B.is_exempt("install", "system", CID, "operator")


# --- T3: self-health (org.pantheon.germination-engine/v1, GE-1..GE-12) --------------------------

import copy  # noqa: E402
import inspect  # noqa: E402
import sys  # noqa: E402
import datetime as _dt  # noqa: E402
import os  # noqa: E402
import importlib.util  # noqa: E402
import re  # noqa: E402

LIST_ID = "org.pantheon.germination-engine/v1"
GE_IDS = [
    "GE-1-postboot-current", "GE-2-lock-dir", "GE-3-lock-leaves", "GE-4-gates-tree", "GE-5-gate-subtrees", "GE-6-config-record",
    "GE-7-config-coherent", "GE-8-run-state-modes", "GE-9-no-rollback-incomplete", "GE-10-no-stale-halt", "GE-11-op-registry-digest",
    "GE-12-no-stuck-rolling-back",
]
GE1, GE2, GE3, GE4, GE5, GE6, GE7, GE8, GE9, GE10, GE11, GE12 = GE_IDS


def load_handlers():
    spec = importlib.util.spec_from_file_location("_t3_handlers_probe", COMPONENTS / "germination-engine_handlers.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HV = load_handlers()


def real_list():
    return yaml.safe_load((COMPONENTS / "germination-engine.invariants.yaml").read_text(encoding="utf-8"))


def ge_verify(obs, list_doc=None):
    return HV.VERIFY(list_doc or real_list(), {CID: obs}, "system")


def by_id(out):
    return {r["id"]: r for r in out["results"]}


def converged(tmp_path):
    """A bootstrapped and configured simulated host: where the self-health starts all-pass."""

    eng = warm_engine(tmp_path)
    configure(eng)
    return eng


def base_obs(tmp_path):
    return copy.deepcopy(observed(converged(tmp_path)))


def test_d11b_verify_ref_equals_id_at_digest_and_matches_the_list_file():
    from tools.germinate.engine import invariant_digest as ID

    body = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]
    digest, list_id = ID.compute(COMPONENTS / "germination-engine.yaml")
    assert list_id == LIST_ID == body["invariant_list_id"]
    assert body["invariant_list_digest"] == digest
    assert body["legs"]["verify"] == {"invariant_list_ref": f"{LIST_ID}@{digest}"}
    assert body["handlers_digest"] == compute_handlers_digest()


def compute_handlers_digest():
    from tools.germinate.engine.handlers_digest import compute

    return compute(COMPONENTS / "germination-engine_handlers.py").digest


def test_real_list_is_current_with_ge12_recovery_signoff():
    text = (COMPONENTS / "germination-engine.invariants.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert doc["schema"] == "pantheon-invariant-list/v0" and doc["id"] == LIST_ID
    assert doc["status"] == "CURRENT" and doc["co_author"] == "recovery"
    assert "recovery 2026-11-22 FINAL APPROVE GE-1..GE-12 @ 8cbe4615bda3dd251eedaf04f8848fc2841090dc" in doc["signoff"]
    flat = " ".join(line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("#"))
    assert "2026-11-09" in flat and "D15" in flat and "T-6385" in flat and "T-6376" in flat and "GE-8..GE-12" in flat
    assert "NOT modelled" in flat and "STALE_HALT_SECONDS" in flat and "3600" in flat and "mismatch is failed" in flat
    assert "Health1" in flat and "DEGRADED" in flat and "flips to failed" in flat
    assert "FINAL APPROVE" in flat and "LABELLED PROXY" in flat and "T-6437" in flat and "GE-12" in flat
    assert "300" in flat and "3600" in flat and "8cbe4615bda3dd251eedaf04f8848fc2841090dc" in flat
    assert "revisited against paging on T-6385" in flat and "proxy-state tests" in flat
    assert [i["id"] for i in doc["invariants"]] == GE_IDS
    body = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]
    assert body["emitter"]["interface"] == "org.pantheon.Health1"


def test_every_invariant_has_an_evaluator_and_every_evaluator_an_invariant():
    ids = [i["id"] for i in real_list()["invariants"]]
    assert sorted(ids) == sorted(HV.GE_EVALUATORS) == sorted(HV._PASS_DETAIL)
    assert len(ids) == len(set(ids)) == 12
    assert all(i["check"] for i in real_list()["invariants"])


def test_d11c_health_subscriptions_derive_engine_from_contract_emitter():
    from tools import health_subscriptions as hs

    assert CID in hs.declared_emitters(COMPONENTS)
    subs = hs.derive([], COMPONENTS)
    engine = [s for s in subs if s.registry_component == CID]
    assert len(engine) == 1 and engine[0].interface == "org.pantheon.Health1"
    assert ".invariants.yaml" in hs.NON_CONTRACT_SUFFIXES  # the list file is not mistaken for a contract


def test_d11a_dark_health_unit_is_failure_wired_but_not_live_enabled():
    unit = (REPO_ROOT / "tools" / "systemd" / "germination-engine-health.service").read_text(encoding="utf-8")
    assert "OnFailure=pantheon-unit-failure-alert@%n.service" in unit
    assert "T-6376/T-3296" in unit and "not enabled or started" in unit
    assert "systemctl enable" not in unit and "systemctl start" not in unit


def test_converged_sim_host_verify_is_all_pass_and_ready(tmp_path):
    eng = converged(tmp_path)
    [result] = eng.verify("system", CID)
    inv = result["invariants"]
    assert inv["state"] == "ready" and inv["ok"] is True and result["ok"] is True
    assert [r["id"] for r in inv["results"]] == GE_IDS and {r["status"] for r in inv["results"]} == {"pass"}
    assert inv["list_ref"].startswith(LIST_ID + "@sha256:")


def test_bootstrap_only_host_is_degraded_configure_not_run(tmp_path):
    eng = warm_engine(tmp_path)  # install --bootstrap only
    [result] = eng.verify("system", CID)
    inv = result["invariants"]
    got = {r["id"]: r for r in inv["results"]}
    assert inv["state"] == "degraded" and inv["ok"] is False
    assert [i for i in GE_IDS if got[i]["status"] == "pass"] == [GE1, GE2, GE3, GE4, GE8, GE9, GE10, GE11, GE12]
    assert "configure has not run" in got[GE5]["detail"] and "configure has not run" in got[GE6]["detail"]
    assert got[GE7]["status"] == "fail" and "could not evaluate" in got[GE7]["detail"]


def test_d11c_sim_healthy_to_unhealthy_transition_at_the_operator_surface(tmp_path):
    eng = converged(tmp_path)
    assert eng.verify("system", CID)[0]["invariants"]["state"] == "ready"
    leaf_handler = eng.backend.handler("engine.component-locks.ensure")
    leaf_handler._locks["components"].remove(OTHER)  # a lock leaf removed under a gate subtree
    inv = eng.verify("system", CID)[0]["invariants"]
    assert inv["state"] == "unhealthy" and inv["ok"] is False
    got = by_id(inv)
    assert got[GE3]["status"] == "fail" and OTHER in got[GE3]["detail"]
    # recovery: configure replans the missing leaf and the host reads ready again
    configure(eng)
    assert eng.verify("system", CID)[0]["invariants"]["state"] == "ready"
    # a tampered config record names its own invariant
    eng.backend.handler("engine.config-record.write")._config["update_policy"] = "sometimes"
    inv = eng.verify("system", CID)[0]["invariants"]
    assert inv["state"] == "unhealthy" and by_id(inv)[GE6]["status"] == "fail" and "update_policy" in by_id(inv)[GE6]["detail"]


def test_cli_smoke_bootstrap_configure_verify_then_breach(tmp_path, capsys):
    from tools.germinate.cli import main

    def result(out):
        return [json.loads(line)["result"] for line in out.splitlines() if line.startswith('{"result"')][-1]

    root = tmp_path / "sim"
    common = ["--simulated-host-root", str(root)]
    assert main(["sim", "init", "--simulated-host-root", str(root), "--no-postboot"]) == 0
    capsys.readouterr()
    assert main(["plan", "install", "--bootstrap", "--system", CID, *common]) == 0
    digest = result(capsys.readouterr().out)["plan_digest"]
    assert main(["apply", "install", "--bootstrap", "--system", CID, "--plan-digest", digest, *common]) == 0
    capsys.readouterr()
    assert main(["verify", "--system", CID, *common]) == 1  # configure has not run: degraded
    [row] = result(capsys.readouterr().out)
    assert row["invariants"]["state"] == "degraded"
    assert main(["plan", "configure", "--system", CID, *common]) == 0
    digest = result(capsys.readouterr().out)["plan_digest"]
    assert main(["apply", "configure", "--system", CID, "--plan-digest", digest, *common]) == 0
    capsys.readouterr()
    assert main(["verify", "--system", CID, *common]) == 0
    [row] = result(capsys.readouterr().out)
    assert row["invariants"]["state"] == "ready" and {r["status"] for r in row["invariants"]["results"]} == {"pass"}
    # break a lock leaf through the sim state document, as an operator-visible drift
    state_path = root / "sim-host-state.json"
    doc = json.loads(state_path.read_text(encoding="utf-8"))
    doc["handlers"][CID]["locks"]["components"].remove(CID)
    state_path.write_text(json.dumps(doc), encoding="utf-8")
    assert main(["verify", "--system", CID, *common]) == 1
    [row] = result(capsys.readouterr().out)
    got = by_id(row["invariants"])
    assert row["invariants"]["state"] == "unhealthy" and got[GE3]["status"] == "fail" and CID in got[GE3]["detail"]
    # tamper the config record: its own id is named
    doc["handlers"][CID]["locks"]["components"].append(CID)
    doc["handlers"][CID]["locks"]["components"].sort()
    doc["handlers"][CID]["config"]["update_policy"] = "never"
    state_path.write_text(json.dumps(doc), encoding="utf-8")
    assert main(["verify", "--system", CID, *common]) == 1
    [row] = result(capsys.readouterr().out)
    assert by_id(row["invariants"])[GE6]["status"] == "fail" and row["invariants"]["state"] == "unhealthy"


def test_verify_on_unmet_host_refuses_postboot_unmet(tmp_path):
    eng = cold_engine(tmp_path)
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.verify("system", CID)  # require_postboot is kept: T3 does not weaken C3 for verify
    bootstrap_install(eng)
    eng.backend.simulate_boot(BOOT_B)  # a new boot: the marker is stale
    with pytest.raises(EngineRefusal, match="postboot-unmet"):
        eng.verify("system", CID)


def test_observe_is_read_only(tmp_path):
    eng = converged(tmp_path)
    handler = eng.backend.handler("engine.config-record.write")
    handler._clock = lambda: _dt.datetime(2026, 11, 10, 12, 0, 0, tzinfo=_dt.timezone.utc)  # observed_at is the one time-varying fact
    before_tree, before_state = H.tree_snapshot(eng.backend.root), copy.deepcopy(handler.dump_state())
    first = observed(eng)
    ge_verify(first)
    assert observed(eng) == first
    assert H.tree_snapshot(eng.backend.root) == before_tree and handler.dump_state() == before_state


def test_gates_subtree_instances_exposed(tmp_path):
    eng = warm_engine(tmp_path)
    assert observed(eng)["gates_subtree_instances"] == {}
    configure(eng)
    assert observed(eng)["gates_subtree_instances"] == {n: "inst-0" for n in ("seat-1000", "seat-1001", "system")}


# --- per-invariant breaches (each over the converged observation, one mutation each) -----------------------------------


def _set(*path, value):
    def mutate(obs):
        node = obs
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return mutate


def _drop(*path):
    def mutate(obs):
        node = obs
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return mutate


def _remove_leaf(obs):
    obs["locks"]["components"].remove(CID)


def _rename(old, new):
    def mutate(obs):
        obs["gates_subtrees"][new] = obs["gates_subtrees"].pop(old)
        obs["gates_subtree_instances"][new] = obs["gates_subtree_instances"].pop(old)
    return mutate


def _seat_missing_leaf(obs):
    obs["gates_subtrees"]["seat-1001"].remove(OTHER)


def _no_system(obs):
    del obs["gates_subtrees"]["system"]
    del obs["gates_subtree_instances"]["system"]


def _components_stale(obs):
    obs["config"]["components_sha256"] = "0" * 64


def _instance_mismatch(obs):
    obs["gates_subtree_instances"]["seat-1000"] = "other-instance"


def _extra_key(obs):
    obs["config"]["extra"] = "x"


def _config_none_with_subtrees(obs):
    obs["config"] = None


BREACHES = [
    # (case id, mutation, invariant, expected state, detail substring)
    ("ge1-stale", _set("marker", "state", value="stale"), GE1, "unhealthy", "stale"),
    ("ge1-absent", _set("marker", value={"state": "absent", "boot_id": None}), GE1, "unhealthy", "absent"),
    ("ge1-malformed", _set("marker", value={"state": "malformed", "boot_id": None}), GE1, "unhealthy", "malformed"),
    ("ge1-other-boot", _set("marker", "boot_id", value="some-other-boot"), GE1, "unhealthy", "current"),
    ("ge1-no-boot-id", _set("boot_id", value=None), GE1, "unhealthy", "not observed"),
    ("ge1-marker-mistyped", _set("marker", value="current"), GE1, "unhealthy", "not observed"),
    ("ge2-locks-none-after-reboot", _set("locks", value=None), GE2, "unhealthy", "not observed"),
    ("ge2-dir-false", _set("locks", "dir", value=False), GE2, "unhealthy", "does not exist"),
    ("ge2-dir-mistyped", _set("locks", "dir", value="yes"), GE2, "unhealthy", "does not exist"),
    ("ge3-engine-leaf-missing", _remove_leaf, GE3, "unhealthy", CID),
    ("ge3-subtree-leaf-without-lock-leaf", lambda o: o["locks"]["components"].remove(OTHER), GE3, "unhealthy", OTHER),
    ("ge3-empty", _set("locks", "components", value=[]), GE3, "unhealthy", "empty"),
    ("ge3-mistyped", _set("locks", "components", value=[CID, 3]), GE3, "unhealthy", "mistyped"),
    ("ge4-false", _set("gates_tree", value=False), GE4, "unhealthy", "does not exist"),
    ("ge4-mistyped", _set("gates_tree", value="true"), GE4, "unhealthy", "does not exist"),
    ("ge5-no-system-subtree", _no_system, GE5, "unhealthy", "no system gate subtree"),
    ("ge5-missing-seat-leaf", _seat_missing_leaf, GE5, "unhealthy", "seat-1001: missing leaf for comp-a"),
    ("ge5-bad-name-word", _rename("seat-1001", "weird"), GE5, "unhealthy", "bad gate subtree name: weird"),
    ("ge5-bad-name-seat-x", _rename("seat-1001", "seat-x"), GE5, "unhealthy", "seat-x"),
    ("ge5-bad-name-seat-zero", _rename("seat-1001", "seat-0"), GE5, "unhealthy", "seat-0"),
    ("ge5-subtrees-mistyped", _set("gates_subtrees", value=["system"]), GE5, "unhealthy", "mistyped"),
    ("ge5-subtree-leaves-mistyped", _set("gates_subtrees", "system", value="all"), GE5, "unhealthy", "mistyped"),
    ("ge6-key-schema-missing", _drop("config", "schema"), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-key-update-policy-missing", _drop("config", "update_policy"), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-key-instance-missing", _drop("config", "instance_id"), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-key-roster-missing", _drop("config", "roster_sha256"), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-key-components-missing", _drop("config", "components_sha256"), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-extra-key", _extra_key, GE6, "unhealthy", "exactly the five keys"),
    ("ge6-schema-wrong", _set("config", "schema", value="v0"), GE6, "unhealthy", "schema"),
    ("ge6-bad-update-policy", _set("config", "update_policy", value="sometimes"), GE6, "unhealthy", "update_policy"),
    ("ge6-update-policy-mistyped", _set("config", "update_policy", value=1), GE6, "unhealthy", "update_policy"),
    ("ge6-instance-empty", _set("config", "instance_id", value=""), GE6, "unhealthy", "instance_id"),
    ("ge6-instance-mistyped", _set("config", "instance_id", value=7), GE6, "unhealthy", "instance_id"),
    ("ge6-roster-not-hex", _set("config", "roster_sha256", value="abc"), GE6, "unhealthy", "roster_sha256"),
    ("ge6-components-upper-hex", _set("config", "components_sha256", value="A" * 64), GE6, "unhealthy", "components_sha256"),
    ("ge6-config-mistyped", _set("config", value=["x"]), GE6, "unhealthy", "exactly the five keys"),
    ("ge6-config-none-with-subtrees", _config_none_with_subtrees, GE6, "unhealthy", "no config record while gate subtrees exist"),
    ("ge7-stale-components-sha", _components_stale, GE7, "degraded", "stale"),
    ("ge7-instance-mismatch", _instance_mismatch, GE7, "degraded", "seat-1000"),
    ("ge7-instance-unobserved", _drop("gates_subtree_instances", "system"), GE7, "degraded", "system: instance not observed"),
    ("ge7-instances-mistyped", _set("gates_subtree_instances", value=[]), GE7, "degraded", "could not evaluate"),
    ("ge7-locks-none-could-not-evaluate", _set("locks", value=None), GE7, "unhealthy", "could not evaluate"),
]


@pytest.mark.parametrize("case, mutate, inv, state, text", BREACHES, ids=[b[0] for b in BREACHES])
def test_breach_names_its_invariant(tmp_path, case, mutate, inv, state, text):
    obs = base_obs(tmp_path)
    mutate(obs)
    out = ge_verify(obs)
    got = by_id(out)
    assert got[inv]["status"] == "fail", got[inv]
    assert text in got[inv]["detail"], got[inv]["detail"]
    assert out["state"] == state


@pytest.mark.parametrize("case", [b[0] for b in BREACHES if b[3] == "degraded"])
def test_degraded_only_breaches_fail_exactly_their_invariant(tmp_path, case):
    [(_c, mutate, inv, _s, _t)] = [b for b in BREACHES if b[0] == case]
    obs = base_obs(tmp_path)
    mutate(obs)
    out = ge_verify(obs)
    assert [r["id"] for r in out["results"] if r["status"] != "pass"] == [inv] and out["state"] == "degraded"


def test_failed_beats_degraded(tmp_path):
    obs = base_obs(tmp_path)
    _components_stale(obs)  # GE-7 degraded
    assert ge_verify(obs)["state"] == "degraded"
    obs["gates_tree"] = False  # GE-4 failed
    out = ge_verify(obs)
    assert out["state"] == "unhealthy" and by_id(out)[GE7]["status"] == "fail" and by_id(out)[GE4]["status"] == "fail"


def test_unknown_invariant_id_is_an_alarm(tmp_path):
    doc = real_list()
    doc["invariants"] = doc["invariants"] + [{"id": "GE-99-made-up", "check": "x"}]
    out = ge_verify(base_obs(tmp_path), doc)
    assert by_id(out)["GE-99-made-up"]["status"] == "alarm" and out["state"] == "unhealthy"
    assert all(by_id(out)[i]["status"] == "pass" for i in GE_IDS)


@pytest.mark.parametrize("observed_arg", [{}, {CID: None}, {CID: "x"}, {CID: []}, None, "x", {"other": {}}])
def test_verify_without_an_engine_observation_raises(observed_arg):
    with pytest.raises(ValueError, match="could not ask"):
        HV.VERIFY(real_list(), observed_arg, "system")


@pytest.mark.parametrize("key", [
    "boot_id", "locks", "gates_tree", "gates_subtrees", "gates_subtree_instances", "config", "marker", "observed_at", "engine_runs",
    "unreadable_runs", "run_store_error", "loaded_op_registry_digest", "bootstrap_op_registry_digest",
    "bootstrap_op_registry_digest_error", "run_state_modes",
])
@pytest.mark.parametrize("how", ["missing", "junk"])
def test_missing_or_mistyped_fact_never_passes(tmp_path, key, how):
    obs = base_obs(tmp_path)
    if how == "missing":
        del obs[key]
    else:
        obs[key] = 42
    out = ge_verify(obs)
    assert out["state"] != "ready" and any(r["status"] != "pass" for r in out["results"]), (key, how)


def test_engine_verify_with_a_removed_list_file_is_an_alarm_not_a_pass(tmp_path):
    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    (repo / "tools" / "germinate" / "components" / "germination-engine.invariants.yaml").unlink()
    with pytest.raises(Exception):  # the digest oracle refuses a missing list: never a silent pass
        eng.verify("system", CID)


def test_t3_leaves_the_install_and_configure_surface_unchanged():
    assert B.BOOTSTRAP_EXEMPTIONS == frozenset({("install", "system", CID, "operator")})
    assert not B.is_exempt("verify", "system", CID, "operator")
    assert re.search(r"\bemitter\b", (COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8").split("component:")[1])


# --- GE-8..GE-12 over the REAL run-state tree and run records of the simulated host -------------------------


def engine_handler(eng):
    return eng.backend.handler("engine.config-record.write")


def record_dir(eng):
    """One real run directory (the install run) under the simulated run-state root."""

    store = RunStore(eng.backend.run_state_root("system"))
    tup = next(t for t in store.all_tuples() if t.leg == "install")
    return store, tup, eng.backend.run_state_root("system") / tup.relpath()


def test_ge8_real_run_state_tree_passes_and_reports_aggregate_modes(tmp_path):
    eng = converged(tmp_path)
    modes = observed(eng)["run_state_modes"]
    assert modes["root"] == {"exists": True, "mode": "0o700", "uid": os.getuid()} and modes["expected_uid"] == os.getuid()
    assert set(modes["dirs"]) == {"0o700"} and set(modes["files"]) == {"0o600"} and modes["other"] == []
    assert modes["foreign_uid"]["count"] == 0 and modes["truncated"] is False and modes["error"] is None
    assert by_id(ge_verify(observed(eng)))[GE8]["status"] == "pass"


@pytest.mark.parametrize("what", ["dir-0755", "file-0644", "symlink", "root-0755"])
def test_ge8_wrong_mode_or_symlink_in_the_real_tree_is_failed_and_named(tmp_path, what):
    eng = converged(tmp_path)
    _store, _tup, rdir = record_dir(eng)
    root = eng.backend.run_state_root("system")
    link = rdir / "stray-link"
    try:
        if what == "dir-0755":
            os.chmod(rdir, 0o755)
        elif what == "file-0644":
            os.chmod(rdir / "record.json", 0o644)
        elif what == "symlink":
            os.symlink("record.json", link)
        else:
            os.chmod(root, 0o755)
        out = ge_verify(observed(eng))
        got = by_id(out)[GE8]
        assert got["status"] == "fail" and got["severity"] == "failed" and out["state"] == "unhealthy", got
        expect = {"dir-0755": ("0o755", rdir.name), "file-0644": ("0o644", "record.json"), "symlink": ("symlink or special", "stray-link"),
                  "root-0755": ("run-state root mode is 0o755", "")}[what]
        assert all(x in got["detail"] for x in expect), got["detail"]
    finally:
        if link.is_symlink():
            link.unlink()
        os.chmod(rdir, 0o700)
        os.chmod(rdir / "record.json", 0o600)
        os.chmod(root, 0o700)
    assert by_id(ge_verify(observed(eng)))[GE8]["status"] == "pass"  # restored


def test_ge8_absent_root_is_degraded_could_not_evaluate_never_a_pass(tmp_path):
    eng = converged(tmp_path)
    root = eng.backend.run_state_root("system")
    away = root.with_name("run-state-away")
    root.rename(away)
    try:
        modes = observed(eng)["run_state_modes"]
        assert modes["root"]["exists"] is False
        got = by_id(ge_verify(observed(eng)))[GE8]
    finally:
        away.rename(root)
    assert got["status"] == "fail" and got["severity"] == "degraded" and "could not evaluate" in got["detail"]


def test_ge8_walk_is_capped_and_marked_truncated(tmp_path, monkeypatch):
    eng = converged(tmp_path)
    monkeypatch.setattr(sys.modules[type(engine_handler(eng)).__module__], "_MODES_CAP", 5)
    modes = observed(eng)["run_state_modes"]
    assert modes["truncated"] is True
    got = by_id(ge_verify(observed(eng)))[GE8]
    assert got["status"] == "fail" and got["severity"] == "degraded" and "truncated" in got["detail"]


def test_ge8_foreign_owner_is_failed():
    obs = {"run_state_modes": {"root": {"exists": True, "mode": "0o700", "uid": 1}, "expected_uid": 2, "dirs": {"0o700": {"count": 1, "first": "x"}},
                               "files": {}, "other": [], "foreign_uid": {"count": 3, "first": "schema-v1/x"}, "truncated": False, "error": None}}
    [(sev, msg), (sev2, msg2)] = HV._ge8(obs)
    assert sev == sev2 == "failed" and "owner uid 1" in msg and "3 entries" in msg2 and "schema-v1/x" in msg2


def halted_configure_run(tmp_path):
    """A REAL halted run: a configure that adds a seat and fails at its first op (the sim's fault hook)."""

    repo = fixture_repo(tmp_path)
    eng = warm_engine(tmp_path, repo)
    configure(eng)
    write_instance(repo, seats={**SEATS, "role-c": ("carol", 1002)})
    plan = eng.plan("configure", "system", CID)
    assert plan.nodes[0].operations
    eng.backend.faults.fail = {plan.nodes[0].operations[0].operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("configure", "system", CID, plan_digest=plan.digest)
    eng.backend.faults.fail = set()
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    store = RunStore(eng.backend.run_state_root("system"))
    return eng, store, store.find(run_id)


def walk_state(store, tup, *chain, **fields):
    """Drive a run along legal C2 edges (RunHandle.update validates each); PROXY for states the sim does not reach by itself."""

    with store.open(tup) as handle:
        for st in chain:
            handle.update(state=st, halted=None, **(fields if st is chain[-1] else {}))
        return handle.read_record()


def test_ge10_halted_run_younger_is_degraded_older_is_failed(tmp_path):
    eng, store, tup = halted_configure_run(tmp_path)
    handler = engine_handler(eng)
    obs = observed(eng)
    assert [r for r in obs["engine_runs"] if r["state"] == "HALTED"][0]["run_id"] == tup.run_id
    young = by_id(ge_verify(obs))[GE10]
    assert young["status"] == "fail" and young["severity"] == "degraded" and tup.run_id in young["detail"] and "HALTED" in young["detail"]
    assert "operator rollback owed" in young["detail"]
    assert by_id(ge_verify(obs))[GE9]["status"] == "pass"
    now = _dt.datetime.now(_dt.timezone.utc)
    handler._clock = lambda: now + _dt.timedelta(seconds=HV.STALE_HALT_SECONDS - 60)
    assert by_id(ge_verify(observed(eng)))[GE10]["severity"] == "degraded"  # just under the threshold
    handler._clock = lambda: now + _dt.timedelta(seconds=HV.STALE_HALT_SECONDS + 60)
    old = by_id(ge_verify(observed(eng)))[GE10]
    assert old["status"] == "fail" and old["severity"] == "failed" and "overdue" in old["detail"] and tup.run_id in old["detail"]
    assert ge_verify(observed(eng))["state"] == "unhealthy"


def test_ge10_threshold_is_pinned():
    assert HV.STALE_HALT_SECONDS == 3600


def test_ge10_parking_failed_run_proxy(tmp_path):
    """PROXY: the sim never parks, so PARKING_FAILED is reached through legal C2 edges on a real halted run's record."""

    eng, store, tup = halted_configure_run(tmp_path)
    walk_state(store, tup, State.ACTIVE, State.PENDING_PARK, State.PARKING_FAILED)
    engine_handler(eng)._clock = lambda: _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=HV.STALE_HALT_SECONDS + 60)
    got = by_id(ge_verify(observed(eng)))[GE10]
    assert got["status"] == "fail" and got["severity"] == "failed" and "PARKING_FAILED" in got["detail"] and tup.run_id in got["detail"]


def test_ge10_unparseable_timestamps_are_degraded_never_a_pass(tmp_path):
    eng, _store, tup = halted_configure_run(tmp_path)
    obs = observed(eng)
    obs["observed_at"] = "yesterday"
    got = by_id(ge_verify(obs))[GE10]
    assert got["status"] == "fail" and got["severity"] == "degraded" and "could not evaluate" in got["detail"]
    obs = observed(eng)
    [run] = [r for r in obs["engine_runs"] if r["state"] == "HALTED"]
    run["updated_at"] = "soon"
    got = by_id(ge_verify(obs))[GE10]
    assert got["severity"] == "degraded" and "could not evaluate" in got["detail"]


def test_ge12_rolling_back_run_proxy_young_passes_stale_degraded_then_failed(tmp_path):
    """PROXY: the sim cannot pause mid-rollback, so a real halted run is moved through the legal C2 edge to ROLLING_BACK."""

    eng, store, tup = halted_configure_run(tmp_path)
    walk_state(store, tup, State.ROLLING_BACK)
    handler = engine_handler(eng)
    base = _dt.datetime.now(_dt.timezone.utc)

    handler._clock = lambda: base + _dt.timedelta(seconds=HV.ROLLING_BACK_DEGRADED_SECONDS - 1)
    young_obs = observed(eng)
    assert [r for r in young_obs["engine_runs"] if r["state"] == "ROLLING_BACK"][0]["run_id"] == tup.run_id
    assert by_id(ge_verify(young_obs))[GE12]["status"] == "pass"

    handler._clock = lambda: base + _dt.timedelta(seconds=HV.ROLLING_BACK_DEGRADED_SECONDS + 1)
    degraded = by_id(ge_verify(observed(eng)))[GE12]
    assert degraded["status"] == "fail" and degraded["severity"] == "degraded"
    assert tup.run_id in degraded["detail"] and "ROLLING_BACK" in degraded["detail"] and "stuck" in degraded["detail"]

    handler._clock = lambda: base + _dt.timedelta(seconds=HV.ROLLING_BACK_FAILED_SECONDS + 1)
    out = ge_verify(observed(eng))
    failed = by_id(out)[GE12]
    assert failed["status"] == "fail" and failed["severity"] == "failed"
    assert tup.run_id in failed["detail"] and "overdue" in failed["detail"] and out["state"] == "unhealthy"


def test_ge12_thresholds_and_retention_are_pinned():
    assert HV.ROLLING_BACK_DEGRADED_SECONDS == 300
    assert HV.ROLLING_BACK_FAILED_SECONDS == 3600
    assert "ROLLING_BACK" in HV._PROBLEM_STATES


def test_ge12_unparseable_timestamps_are_degraded_never_a_pass():
    obs = {
        "engine_runs": [{"run_id": "r1", "state": "ROLLING_BACK", "updated_at": "soon"}],
        "unreadable_runs": [],
        "run_store_error": None,
        "observed_at": "2026-11-22T11:00:00Z",
    }
    got = by_id(ge_verify(obs, {"invariants": [{"id": GE12}]}))[GE12]
    assert got["status"] == "fail" and got["severity"] == "degraded" and "could not evaluate" in got["detail"]
    obs["engine_runs"][0]["updated_at"] = "2026-11-22T10:00:00Z"
    obs["observed_at"] = "yesterday"
    got = by_id(ge_verify(obs, {"invariants": [{"id": GE12}]}))[GE12]
    assert got["severity"] == "degraded" and "could not evaluate" in got["detail"]


def test_ge12_future_timestamp_is_degraded_and_exact_boundaries_hold():
    obs = {
        "engine_runs": [{"run_id": "future-run", "state": "ROLLING_BACK", "updated_at": "2026-11-22T11:00:01Z"}],
        "unreadable_runs": [],
        "run_store_error": None,
        "observed_at": "2026-11-22T11:00:00Z",
    }
    future = by_id(ge_verify(obs, {"invariants": [{"id": GE12}]}))[GE12]
    assert future["status"] == "fail" and future["severity"] == "degraded"
    assert "future-run" in future["detail"] and "could not evaluate" in future["detail"]

    obs["engine_runs"][0]["updated_at"] = "2026-11-22T10:55:00Z"  # exactly 300s: pass
    assert by_id(ge_verify(obs, {"invariants": [{"id": GE12}]}))[GE12]["status"] == "pass"

    obs["engine_runs"][0]["updated_at"] = "2026-11-22T10:00:00Z"  # exactly 3600s: degraded
    boundary = by_id(ge_verify(obs, {"invariants": [{"id": GE12}]}))[GE12]
    assert boundary["status"] == "fail" and boundary["severity"] == "degraded"


def test_ge9_rollback_incomplete_run_is_failed_naming_the_run(tmp_path):
    """PROXY: the sim cannot make an undo fail partway, so ROLLBACK_INCOMPLETE is set through legal C2 edges
    (HALTED -> ROLLING_BACK -> ROLLBACK_INCOMPLETE) and the validated record field."""

    eng, store, tup = halted_configure_run(tmp_path)
    walk_state(store, tup, State.ROLLING_BACK, State.ROLLBACK_INCOMPLETE, rollback_incomplete={"proxy": "t5106-t3"})
    out = ge_verify(observed(eng))
    got = by_id(out)[GE9]
    assert got["status"] == "fail" and got["severity"] == "failed" and tup.run_id in got["detail"] and "ROLLBACK_INCOMPLETE" in got["detail"]
    assert out["state"] == "unhealthy"
    assert by_id(out)[GE10]["status"] == "pass"  # the run is no longer HALTED


def test_ge9_ge10_pass_on_an_empty_or_healthy_store(tmp_path):
    eng = converged(tmp_path)
    got = by_id(ge_verify(observed(eng)))
    assert got[GE9]["status"] == got[GE10]["status"] == "pass"
    assert {r["state"] for r in observed(eng)["engine_runs"]} == {"SATISFIED"}


def test_ge9_ge10_unreadable_record_is_degraded_naming_the_run(tmp_path):
    eng = converged(tmp_path)
    _store, tup, rdir = record_dir(eng)
    os.chmod(rdir / "record.json", 0o644)  # the store's read refuses a wrong-mode record
    try:
        obs = observed(eng)
        assert obs["unreadable_runs"] == [tup.run_id]
        got = by_id(ge_verify(obs))
    finally:
        os.chmod(rdir / "record.json", 0o600)
    for gid in (GE9, GE10):
        assert got[gid]["status"] == "fail" and got[gid]["severity"] == "degraded" and tup.run_id in got[gid]["detail"]


def test_ge9_unlistable_store_is_degraded(tmp_path):
    eng = converged(tmp_path)
    obs = observed(eng)
    obs["engine_runs"], obs["run_store_error"] = [], "RunStateError"
    for gid in (GE9, GE10):
        got = by_id(ge_verify(obs))[gid]
        assert got["status"] == "fail" and got["severity"] == "degraded" and "RunStateError" in got["detail"]


def test_run_facts_are_scoped_to_the_engine_component_and_capped(tmp_path):
    eng = converged(tmp_path)
    runs = observed(eng)["engine_runs"]
    assert {r["leg"] for r in runs} == {"install", "configure"} and all(set(r) == {"run_id", "leg", "state", "updated_at"} for r in runs)
    assert [r["run_id"] for r in runs] == sorted(r["run_id"] for r in runs)


def test_ge11_matches_after_bootstrap_and_the_recorded_digest_is_the_plan_digest(tmp_path):
    eng = warm_engine(tmp_path)
    obs = observed(eng)
    assert obs["loaded_op_registry_digest"] == eng.backend.loaded_op_registry_digest == obs["bootstrap_op_registry_digest"]
    assert obs["bootstrap_op_registry_digest_error"] is None
    assert by_id(ge_verify(obs))[GE11]["status"] == "pass"


def test_ge11_a_moved_loaded_digest_is_failed(tmp_path):
    eng = converged(tmp_path)
    eng.backend.loaded_op_registry_digest = "sha256:" + "0" * 64
    got = by_id(ge_verify(observed(eng)))[GE11]
    assert got["status"] == "fail" and got["severity"] == "failed" and "differs" in got["detail"] and "0" * 64 in got["detail"]
    assert ge_verify(observed(eng))["state"] == "unhealthy"


def test_ge11_no_bootstrap_run_observed_is_degraded_never_a_pass(tmp_path):
    eng = cold_engine(tmp_path)  # a sim host with no engine run at all
    obs = observed(eng)
    assert obs["engine_runs"] == [] and obs["bootstrap_op_registry_digest"] is None
    got = by_id(ge_verify(obs))[GE11]
    assert got["status"] == "fail" and got["severity"] == "degraded" and "could not evaluate" in got["detail"]


def test_ge11_unreadable_plan_is_degraded(tmp_path):
    eng = converged(tmp_path)
    _store, _tup, rdir = record_dir(eng)
    os.chmod(rdir / "plan.json", 0o644)
    try:
        obs = observed(eng)
        got = by_id(ge_verify(obs))[GE11]
    finally:
        os.chmod(rdir / "plan.json", 0o600)
    assert obs["bootstrap_op_registry_digest"] is None and obs["bootstrap_op_registry_digest_error"]
    assert got["status"] == "fail" and got["severity"] == "degraded" and "could not evaluate" in got["detail"]


def test_verify_results_carry_a_severity_only_when_not_passing(tmp_path):
    obs = base_obs(tmp_path)
    assert all("severity" not in r for r in ge_verify(obs)["results"])
    _components_stale(obs)  # GE-7: degraded
    obs["gates_tree"] = False  # GE-4: failed
    got = by_id(ge_verify(obs))
    assert got[GE7]["severity"] == "degraded" and got[GE4]["severity"] == "failed"
    doc = real_list()
    doc["invariants"] = doc["invariants"] + [{"id": "GE-99-made-up", "check": "x"}]
    assert by_id(ge_verify(obs, doc))["GE-99-made-up"]["severity"] == "failed"


def test_bootstrap_only_host_passes_the_run_store_invariants(tmp_path):
    eng = warm_engine(tmp_path)
    got = by_id(ge_verify(observed(eng)))
    assert [got[i]["status"] for i in (GE8, GE9, GE10, GE11)] == ["pass"] * 4


def test_recovery_residual_halted_prebootstrap_cannot_be_rolled_back_is_pinned_by_its_own_test():
    """The binding Recovery residual (halted pre-marker bootstrap on a never-bootstrapped host cannot roll back) stays pinned by
    test_halted_bootstrap_rollback_is_postboot_unmet and the kill-point test above, which T3 leaves unmodified."""

    assert "postboot-unmet" in inspect.getsource(test_halted_bootstrap_rollback_is_postboot_unmet)
    assert not B.is_exempt("rollback", "system", CID, "operator")


# --- D-11 (b): verify leg and emitter resolve the SAME invariant_list id@digest; D-11 (c) SIMULATED tier --------------------

BUS_NAME, OBJECT_PATH = "org.pantheon.GerminationEngine1", "/org/pantheon/GerminationEngine1"
EMITTER = {"interface": "org.pantheon.Health1", "endpoints": [{"component_id": CID, "bus_name": BUS_NAME, "object_path": OBJECT_PATH}]}


def emitter_components_dir(tmp_path):
    """FIXTURE components dir: a copy of the engine contract WITH an emitter block plus the list file. The real contract declares its own emitter block (T-6385)."""

    dest = tmp_path / "fixture-components"
    dest.mkdir()
    doc = yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))
    doc["component"]["emitter"] = copy.deepcopy(EMITTER)
    (dest / "germination-engine.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    shutil.copy(COMPONENTS / "germination-engine.invariants.yaml", dest / "germination-engine.invariants.yaml")
    return dest


class FakeReader:
    """The collector's reader contract (getall_system) over a property dict the test publishes from a sim engine verify."""

    def __init__(self):
        self.props = None
        self.calls = []

    def publish(self, eng):
        from tools.germinate.components import germination_engine_health as GH

        inv = eng.verify("system", CID)[0]["invariants"]
        self.props = GH.health1_properties(GH.snapshot_from_verify(inv, inv["list_ref"]), inv["list_ref"])
        return self.props

    def getall_system(self, bus_name, path, interface):
        self.calls.append((bus_name, path, interface))
        sigs = {"ContractRevision": "s", "Status": "s", "InvariantListRef": "s", "Subcomponents": "a{ss}", "Reasons": "a{ss}", "Revisions": "a{ss}"}
        cells = {name: {"type": sigs[name], "data": value} for name, value in self.props.items()}
        return "ok", json.dumps({"type": "a{sv}", "data": [cells]})


def collect_engine(reader, subs, now=1000.0):
    from tools import health_collector as hc

    doc = hc.collect([], reader=reader, now=now, subscriptions=subs)
    assert doc["collector"]["entry_count"] == 1
    return doc, doc["entries"][0]


def test_d11b_verify_provider_fixture_emitter_and_collector_resolve_the_same_list_ref(tmp_path):
    from tools import health_collector as hc, health_subscriptions as hs
    from tools.germinate.components import germination_engine_health as GH
    from tools.germinate.engine import invariant_digest as ID

    eng = converged(tmp_path)
    verify_ref = eng.verify("system", CID)[0]["invariants"]["list_ref"]
    fixture = emitter_components_dir(tmp_path)
    digest, list_id = ID.compute(fixture / "germination-engine.yaml")  # the fixture contract WITH the emitter block
    assert verify_ref == GH.invariant_list_ref() == f"{list_id}@{digest}" == f"{LIST_ID}@{digest}"
    # the emitter block does not move the pinned list digest: it is the real contract's digest
    assert digest == yaml.safe_load((COMPONENTS / "germination-engine.yaml").read_text(encoding="utf-8"))["component"]["invariant_list_digest"]
    reader = FakeReader()
    assert reader.publish(eng)["InvariantListRef"] == verify_ref  # the emitter publishes the same ref
    _doc, entry = collect_engine(reader, hs.derive([], fixture))
    # The collector round-trips the canonical namespaced id through its sanitizer.
    got = None if entry["invariant_list_id"] is None else f"{entry['invariant_list_id']}@{entry['invariant_list_digest']}"
    assert got == verify_ref
    assert hc._split_ref(verify_ref) == (list_id, digest)


def test_d11c_simulated_emitter_block_derives_exactly_one_host_service_subscription(tmp_path):
    from tools import health_subscriptions as hs

    fixture = emitter_components_dir(tmp_path)
    assert hs.declared_emitters(fixture) == {CID: EMITTER}  # the list file next to it is skipped (NON_CONTRACT_SUFFIXES)
    [sub] = hs.derive([], fixture)
    assert (sub.kind, sub.component_id, sub.registry_component, sub.bus_class, sub.interface, sub.bus_name, sub.object_path) == (
        "host_service", CID, CID, "system", "org.pantheon.Health1", BUS_NAME, OBJECT_PATH)
    # The real contract now carries the dark emitter declaration; no sidecar row is needed.
    real = [s for s in hs.derive([], COMPONENTS) if s.registry_component == CID]
    assert len(real) == 1 and real[0].object_path == OBJECT_PATH + "/Health"


def test_d11c_simulated_healthy_to_unhealthy_transition_reaches_the_collector(tmp_path):
    from tools import health_subscriptions as hs

    eng = converged(tmp_path)
    subs = hs.derive([], emitter_components_dir(tmp_path))
    reader = FakeReader()
    # healthy
    reader.publish(eng)
    doc, entry = collect_engine(reader, subs)
    assert reader.calls == [(BUS_NAME, OBJECT_PATH, "org.pantheon.Health1")]
    assert doc["collector"]["read_ok_count"] == 1
    assert (entry["component_id"], entry["kind"], entry["registry_component"], entry["bus_class"]) == (CID, "host_service", CID, "system")
    assert (entry["reachability"], entry["health_leg"], entry["contract_revision"]) == ("ok", "present", "pantheon-health/v1")
    assert entry["current_status"] == "ready" and entry["reasons"] == []
    assert entry["subcomponents"] == {i: "ready" for i in GE_IDS}
    # unhealthy: a lock leaf is removed under a gate subtree (GE-3 failed)
    eng.backend.handler("engine.component-locks.ensure")._locks["components"].remove(OTHER)
    reader.publish(eng)
    _doc, entry = collect_engine(reader, subs, now=1060.0)
    # the removed leaf also stales the config record's components digest, so GE-7 reads degraded alongside
    assert entry["current_status"] == "unhealthy" and entry["reasons"] == [GE3, GE7]
    assert entry["subcomponents"][GE3] == "unhealthy" and entry["subcomponents"][GE7] == "degraded"
    assert sum(1 for v in entry["subcomponents"].values() if v != "ready") == 2
    # repaired
    configure(eng)
    reader.publish(eng)
    _doc, entry = collect_engine(reader, subs, now=1120.0)
    assert entry["current_status"] == "ready" and entry["reasons"] == []
    # degraded-only breach (instance mismatch, GE-7)
    eng.backend.handler("engine.gates-tree.ensure")._subtrees["seat-1000"]["instance"] = "other-instance"
    reader.publish(eng)
    _doc, entry = collect_engine(reader, subs, now=1180.0)
    assert entry["current_status"] == "degraded" and entry["reasons"] == [GE7] and entry["subcomponents"][GE7] == "degraded"
