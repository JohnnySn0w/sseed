"""T-5084 (germination GE): the host-substrate component through the GB seam.

Every test runs on tmp_path stand-ins: a temporary checkout holding copies of
the component files, a FIXTURE manifest and unit/policy sources, and a registry,
over a simulated host. Only ``test_real_*`` reads the real repo (read-only).
Nothing here touches a live host: the handler is the simulated port, and the
host port refuses to construct.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine.backend import KILL_POINTS, SimulatedKill
from tools.germinate.engine.contract import ContractError, load_contract
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.run_state import RunStore
from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate import gate32a
from tools.germinate.host_substrate.helper import HelperRefusal
from tools.germinate.host_substrate import invariants as I
from tools.germinate.op_registry import load_op_registry
from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.registry.contract_digest import compute_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = ("host-substrate.yaml", "host-substrate.py", "host-substrate_handlers.py", "host-substrate.invariants.yaml",
         "harness_manager_root.py")  # T-5827: a component-local helper the handlers digest covers
CID = "host-substrate"
UNIT_BODY = "[Unit]\nDescription=fixture\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\n"
POLICY_BODY = "<busconfig/>\n"


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fixture_manifest(*, sudoers=False, home=False):
    doc = {
        "schema": F.MANIFEST_SCHEMA,
        "status": "CURRENT",
        "co_author": "recovery",
        "signoff": "approved",
        "groups": {"pmail": {"gid": 3001}},
        "accounts": {"alice": {"uid": 3101, "home": "/home/alice", "shell": "/bin/bash", "linger": True, "groups": ["pmail"]}},
        "installer_roots": ["/srv/pantheon"],
        "paths": {"/srv/pantheon/shared": {"owner": "alice", "group": "pmail", "mode": "0750", "acl": ["user::rwx", "group::r-x", "other::---", "group:pmail:r-x", "mask::r-x"]}},
        "mailbox_dirs": {"alice": {"path": "/srv/pantheon/mailbox-alice", "owner": "alice", "group": "pmail", "mode": "2770"}},
        "units": {"fixture.service": {"path": "/etc/systemd/system/fixture.service", "source": "fixture/fixture.service", "sha256": _sha(UNIT_BODY), "enable": True}},
        "dbus_policies": {"org.fixture": {"path": "/etc/dbus-1/system.d/org.fixture.conf", "source": "fixture/org.fixture.conf", "sha256": _sha(POLICY_BODY)}},
        "sudoers_templates": {},
        "legacy_requirements": [],
    }
    if sudoers:
        doc["sudoers_templates"] = {
            "alice-probe": {"id": "alice-probe", "path": "/etc/sudoers.d/pantheon-alice-probe", "grantee": "alice", "runas": "root",
                            "commands": ["/usr/local/sbin/pantheon-probe status"], "ticket": "T-5084", "expiry": "2026-12-31"}
        }
    if home:  # T-7730: a fresh account's home needs a declared mode; scoped so other importers keep the old fixture
        doc["installer_roots"] = [*doc["installer_roots"], "/home/alice"]
        doc["paths"] = {"/home/alice": {"owner": "alice", "group": "alice", "mode": "0750"}, **doc["paths"]}
    return doc


def _home_manifest(**kw):
    """The shared fixture (alice has no declared home: no checked home, today's useradd argv). Only the T-7730 tests
    below ask for ``home=True``."""

    return fixture_manifest(**kw)


def _repo(tmp_path, manifest=None):
    repo = tmp_path / "repo"
    comp = repo / "tools" / "germinate" / "components"
    comp.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, comp / name)
    (repo / "tools/systemd/system").mkdir(parents=True)
    (repo / "tools/dbus/system.d").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "tools/systemd/system/pantheon-host-substrate-health.service",
                repo / "tools/systemd/system/pantheon-host-substrate-health.service")
    shutil.copy(REPO_ROOT / "tools/dbus/system.d/org.pantheon.HostSubstrate1.conf",
                repo / "tools/dbus/system.d/org.pantheon.HostSubstrate1.conf")
    (comp / "host-substrate.manifest.yaml").write_text(yaml.safe_dump(manifest or _home_manifest(), sort_keys=False), encoding="utf-8")
    (repo / "fixture").mkdir()
    (repo / "fixture" / "fixture.service").write_text(UNIT_BODY, encoding="utf-8")
    (repo / "fixture" / "org.fixture.conf").write_text(POLICY_BODY, encoding="utf-8")
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(comp / "host-substrate.yaml"))])
    return repo


def _subjects(eng):
    return eng.backend.handler("account.ensure").dump_state()["subjects"]


def _seed(eng, subjects):
    """TEST HELPER: write simulated substrate state into the simulated host."""

    eng.backend.handler("account.ensure").load_state({"subjects": subjects})
    eng.backend.save()


@pytest.fixture
def setup(tmp_path):
    repo = _repo(tmp_path)
    return repo, H.engine(tmp_path, repo)


def _install(eng, leg="install", accept=frozenset()):
    plan = eng.plan(leg, "system", CID)
    return plan, eng.apply(leg, "system", CID, plan_digest=plan.digest, accept_gates=accept)


# --- contract and discovery ---------------------------------------------------


def test_real_contract_loads_with_its_pinned_digest():
    path = COMPONENTS / "host-substrate.yaml"
    contract = load_contract(path, load_op_registry())
    assert contract.privilege["bootstrap_root"] == F.FAMILIES
    assert not contract.privilege.get("seat") and not contract.privilege.get("broker_runtime")
    body = yaml.safe_load(path.read_text())["component"]
    assert body["contract_digest"] == compute_contract_digest(path)


def test_discovery_serves_exactly_the_substrate_families_and_adds_no_kinds(setup):
    _repo_, eng = setup
    for kind in F.FAMILIES:
        entry = eng.backend.op_registry.get(kind)
        assert (entry.privilege, entry.substrate, entry.broker_admitted) == ("root", True, False)
        assert eng.backend.handles(kind)
    assert eng.backend.op_registry.digest == load_op_registry().digest  # OP_KINDS adds nothing


@pytest.mark.parametrize("where", ["seat", "broker_runtime"])
def test_a_substrate_family_outside_bootstrap_root_is_refused(tmp_path, where):
    path = tmp_path / "host-substrate.yaml"
    body = yaml.safe_load((COMPONENTS / "host-substrate.yaml").read_text())
    body["component"]["privilege"][where] = ["account.ensure"]
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    shutil.copy(COMPONENTS / "host-substrate.py", tmp_path / "host-substrate.py")
    body["component"]["contract_digest"] = compute_contract_digest(path)
    path.write_text(yaml.safe_dump(body), encoding="utf-8")
    with pytest.raises(ContractError, match="substrate|ORG-082"):
        load_contract(path, load_op_registry())


def test_invariant_list_digest_is_recomputed_not_trusted():
    doc = yaml.safe_load((COMPONENTS / "host-substrate.invariants.yaml").read_text())
    I.check_list(doc)
    body = yaml.safe_load((COMPONENTS / "host-substrate.yaml").read_text())["component"]
    assert body["invariant_list_digest"] == I.list_digest(doc)
    assert body["legs"]["verify"]["invariant_list_ref"] == f"{doc['id']}@{I.list_digest(doc)}"
    assert (doc["status"], doc["co_author"], doc["signoff"]) == ("CURRENT", "recovery", "approved")


def test_real_manifest_validates_and_pins_the_oom_unit_bytes():
    doc = yaml.safe_load((COMPONENTS / "host-substrate.manifest.yaml").read_text())
    m = F.load_manifest(doc, repo_root=REPO_ROOT)
    assert (doc["status"], doc["co_author"], doc["signoff"]) == ("CURRENT", "recovery", "approved")
    assert m.section("groups") == {
        "pantheon-shared": {"gid": 1003},
        "pantheon-mailbox": {"gid": 1006},
        "pantheon-health": {"gid": 1013},
        "pantheon-credproxy-clients": {"gid": 984, "external": "credential-broker"},  # T-7648: reference-only
    }
    assert set(m.section("units")) == {"pantheon-oom-shield.service", "pantheon-oom-shield.timer", "user-slice-oomd-dropin",
                                         "user-account-slice-oomd-dropin", "germinate-postboot.service",
                                         "pantheon-health-rundir.service", "recovery-seat-rundir.service",
                                         "pantheon-claude-exe-sync.service", "pantheon-claude-exe-sync.timer"}  # + T-5106 T1 (dark pin), T-5844, T-7649
    assert {r["path"] for r in doc["legacy_requirements"]} == {
        "/usr/local/sbin/pantheon_oom_shield.sh", "/etc/systemd/oomd.conf.d/50-pantheon.conf", "/usr/lib/systemd/systemd-oomd",
        "/etc/default/earlyoom", "/usr/bin/earlyoom",
        "/usr/local/sbin/pantheon-claude-exe-sync"}  # T-7742: the exe-sync ExecStart, pinned; T-6548: tmpfiles conf retired; T-6011: the persistent dir is a paths entry
    assert m.section("paths") == {"/var/lib/codex-recovery-public": {"owner": "root", "group": "pantheon-health", "mode": "2750"}}
    assert m.section("installer_roots") == ["/var/lib/codex-recovery-public"]
    doc["units"]["pantheon-oom-shield.timer"]["sha256"] = "0" * 64
    with pytest.raises(F.ManifestError, match="pinned sha256"):
        F.load_manifest(doc, repo_root=REPO_ROOT)


def test_real_registry_row_validates_with_the_pinned_digest():
    from tools.germinate.registry.validate import EXTERNAL_UNRESOLVED_WARN, errors, validate_repo

    # The echo row is an external pin with no resolver here: warn mode downgrades ONLY that
    # unresolved finding (pin checks stay errors), so this asserts this row, not the fetch (T-6577).
    assert errors(validate_repo(REPO_ROOT, external_unresolved=EXTERNAL_UNRESOLVED_WARN)) == []
    doc = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in doc["systems"] if r.get("id") == CID]
    assert row["contract_adoption"] == "partial"
    assert row["contract"]["digest"] == compute_contract_digest(COMPONENTS / "host-substrate.yaml")
    assert "adoption_evidence.emitter" in row["adoption_gaps"]
    assert "CURRENT (co-author recovery, approved)" in row["legs"]["health"]["gap"]


@pytest.mark.parametrize(
    "section, key, typo",
    [("accounts", "alice", "lingre"), ("units", "fixture.service", "enablee")],
)
def test_hostile_manifest_unknown_fields_refuse_plan_without_mutation(tmp_path, section, key, typo):
    doc = _home_manifest()
    doc[section][key][typo] = True
    repo = _repo(tmp_path, doc)
    eng = H.engine(tmp_path, repo)
    with pytest.raises(EngineRefusal, match=rf"plan-refused:.*PlanRefused:.*{section}.*unknown fields.*{typo}"):
        eng.plan("install", "system", CID)
    assert _subjects(eng) == {}


def test_hostile_manifest_legacy_string_refuses_plan_without_mutation(tmp_path):
    doc = _home_manifest()
    doc["legacy_requirements"] = ["/usr/local/sbin/legacy"]
    repo = _repo(tmp_path, doc)
    eng = H.engine(tmp_path, repo)
    with pytest.raises(EngineRefusal, match=r"plan-refused:.*PlanRefused:.*legacy_requirements\[0\]: must be a mapping"):
        eng.plan("install", "system", CID)
    assert _subjects(eng) == {}


@pytest.mark.parametrize(
    "section, key, field",
    [("accounts", "alice", "shell"), ("units", "fixture.service", "sha256")],
)
def test_hostile_manifest_missing_fields_refuse_plan_without_mutation(tmp_path, section, key, field):
    doc = _home_manifest()
    doc[section][key].pop(field)
    repo = _repo(tmp_path, doc)
    eng = H.engine(tmp_path, repo)
    with pytest.raises(EngineRefusal, match=rf"plan-refused:.*PlanRefused:.*{section}.*missing fields.*{field}"):
        eng.plan("install", "system", CID)
    assert _subjects(eng) == {}


# --- planning, apply, idempotent rerun, verify --------------------------------


def test_install_converges_every_family_from_the_manifest_then_reruns_empty(setup):
    _repo_, eng = setup
    plan, [outcome] = _install(eng)
    ops = plan.nodes[0].operations
    assert {op.privilege for op in ops} == {"root"} and {op.crash_contract for op in ops} == {"write-ahead-inverse-durable"}
    assert [op.kind for op in ops][:3] == ["group.ensure", "account.ensure", "group.member"]
    assert outcome.state == "SATISFIED"
    subjects = _subjects(eng)
    assert subjects["passwd:alice"] == {"uid": 3101, "gid": 3101, "home": "/home/alice", "shell": "/bin/bash", "locked": False}
    assert subjects["member:pmail:alice"] is True and subjects["linger:alice"] is True
    assert subjects["enabled:fixture.service"] is True
    assert all(r["ok"] for r in I.evaluate(F.load_manifest(_home_manifest()), subjects))
    # gate 35 (simulated): an identical rerun plans nothing
    assert eng.plan("install", "system", CID).nodes[0].operations == ()
    [result] = eng.verify("system", CID)
    assert result["ok"] and result["checks"]


def test_verify_evaluates_the_invariant_list_and_flags_drift_by_invariant_id(setup):
    """T-5135 S1: the engine verify leg evaluates the ONE list (ORG-080 A-6)."""

    _repo_, eng = setup
    _install(eng)
    [result] = eng.verify("system", CID)
    inv = result["invariants"]
    assert inv["ok"] and inv["state"] == "ready"
    assert [r["id"] for r in inv["results"]] == list(I.CHECKS)
    subjects = _subjects(eng)
    subjects["owner_mode:/srv/pantheon/shared"]["mode"] = "0777"
    _seed(eng, subjects)
    [result] = eng.verify("system", CID)
    inv = result["invariants"]
    assert not inv["ok"] and not result["ok"] and inv["state"] == "unhealthy"
    assert [r["id"] for r in inv["results"] if r["status"] == "fail"] == ["HS5-owned-paths"]


def test_verify_reports_drift_and_repair_converges_it(setup):
    _repo_, eng = setup
    _install(eng)
    subjects = _subjects(eng)
    subjects["owner_mode:/srv/pantheon/shared"]["mode"] = "0777"
    _seed(eng, subjects)
    [result] = eng.verify("system", CID)
    assert not result["ok"]
    bad = [r for r in I.evaluate(F.load_manifest(_home_manifest()), subjects) if not r["ok"]]
    assert [r["id"] for r in bad] == ["HS5-owned-paths"]
    plan = eng.plan("repair", "system", CID)
    [op] = plan.nodes[0].operations
    assert op.kind == "owner_mode.set"
    eng.apply("repair", "system", CID, plan_digest=plan.digest)
    assert _subjects(eng)["owner_mode:/srv/pantheon/shared"]["mode"] == "0750"


def test_account_conflict_is_never_clobbered(setup):
    _repo_, eng = setup
    _seed(eng, {"passwd:mallory": {"uid": 3101, "gid": 3101, "home": "/home/mallory", "shell": "/bin/bash", "locked": False}})
    plan = eng.plan("install", "system", CID)
    with pytest.raises(EngineRefusal, match="HALTED|preflight"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
    assert "passwd:alice" not in _subjects(eng)


def test_update_only_stages_and_never_activates(setup):
    _repo_, eng = setup
    plan = eng.plan("update", "system", CID, source_revs=("a" * 40, "b" * 40))
    ops = plan.nodes[0].operations
    assert ops and {op.execution_scope for op in ops} == {"staged-cutover"}
    assert all(op.target.startswith("staged:") for op in ops)
    eng.apply("update", "system", CID, plan_digest=plan.digest, source_revs=("a" * 40, "b" * 40))
    assert all(k.startswith("staged:") for k in _subjects(eng))  # no live subject changed


def test_remove_retires_and_never_deletes(setup):
    _repo_, eng = setup
    _install(eng)
    plan = eng.plan("remove", "system", CID)
    with pytest.raises(EngineRefusal, match="gate-unanswered"):
        eng.apply("remove", "system", CID, plan_digest=plan.digest)
    eng.apply("remove", "system", CID, plan_digest=plan.digest, accept_gates=frozenset())
    subjects = _subjects(eng)
    assert subjects["passwd:alice"]["locked"] is True  # retired, still present (gate 34)
    assert subjects["dir:/srv/pantheon/mailbox-alice"]["mode"] == "0000"  # locked, not removed
    assert "linger:alice" not in subjects and "member:pmail:alice" not in subjects


def test_sudoers_apply_through_the_engine_refuses_until_grant_consumption(tmp_path):
    repo = _repo(tmp_path, _home_manifest(sudoers=True))
    eng = H.engine(tmp_path, repo)
    plan = eng.plan("install", "system", CID)
    assert any(op.gate == "sudoers-self-lockout" for op in plan.nodes[0].operations)
    with pytest.raises(EngineRefusal, match="grant-required|independent-agent"):  # T-5135 S2
        eng.apply("install", "system", CID, plan_digest=plan.digest, accept_gates=frozenset())
    assert _subjects(eng) == {}


def test_a_manifest_change_after_plan_refuses_apply(setup):
    repo, eng = setup
    plan = eng.plan("install", "system", CID)
    doc = _home_manifest()
    doc["accounts"]["alice"]["shell"] = "/usr/sbin/nologin"
    (repo / "tools/germinate/components/host-substrate.manifest.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(EngineRefusal, match="plan-digest-mismatch"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)


def _first_op_and_handler(eng):
    op = eng.plan("install", "system", CID).nodes[0].operations[0]
    return op, eng.backend.handler(op.kind)


def test_handler_refuses_a_target_that_disagrees_with_manifest_resolution(setup):
    _repo_, eng = setup
    op, handler = _first_op_and_handler(eng)
    bad = replace(op, target="group:not-pmail")
    result = handler.preflight(bad)
    assert (result.ok, result.classification, result.detail) == (
        False,
        "refused",
        f"{op.operation_id}: target 'group:not-pmail' != resolved subject 'group:pmail'",
    )


def test_handler_refuses_manifest_provenance_mismatch_with_stable_reason(setup):
    _repo_, eng = setup
    op, handler = _first_op_and_handler(eng)
    bad = replace(op, provenance={"planner": "host-substrate", "manifest_sha256": "0" * 64})
    result = handler.preflight(bad)
    assert (result.ok, result.classification, result.detail) == (
        False,
        "refused",
        f"{op.operation_id}: the manifest changed since plan",
    )


def test_handler_classifies_malformed_operation_as_refused(setup):
    _repo_, eng = setup
    op, handler = _first_op_and_handler(eng)
    bad = replace(op, desired={"group": "pmail", "gid": "0"})
    result = handler.preflight(bad)
    assert not result.ok and result.classification == "refused"
    assert result.detail == "group.ensure: parameters must be exactly ['group'], got ['gid', 'group']"


def test_handler_classifies_precondition_drift_with_resolved_subject(setup):
    _repo_, eng = setup
    op, handler = _first_op_and_handler(eng)
    handler.port.put("group:pmail", {"gid": 3999})
    result = handler.preflight(op)
    assert (result.ok, result.classification, result.detail) == (
        False,
        "drifted",
        "group:pmail changed since plan",
    )


#: T-6850: the families whose no-op CREATE inverse only observes the path (the kinds in helper.OBSERVED_NOOP)
NOOP_OBSERVED_KINDS = frozenset({"owner_mode.set"})  # dir: states missing/not-a-dir but REFUSES a symlink (Recovery D15)


@pytest.mark.parametrize("kind", ["acl.converge", "owner_mode.set", "mailbox_dir.ensure"])
def test_handler_refuses_a_symlink_subject_loudly_and_never_skips(setup, kind):
    """T-5653 (Recovery, D15): a symlink subject is REFUSED with a named reason, never skipped,
    both in preflight and on the rollback write (guard ALL path-taking actuation)."""
    _repo_, eng = setup
    ops = [o for n in eng.plan("install", "system", CID).nodes for o in n.operations
           if o.kind == kind and o.target != "owner_mode:/home/alice"]  # T-7730: the home op is not this test's subject
    assert ops, kind
    op = ops[0]
    handler = eng.backend.handler(kind)
    path = op.target.split(":", 1)[1]
    handler.port.state["path_types"][path] = "symbolic link"
    if kind == "acl.converge":  # T-7640: this acl op's path is created earlier in the plan; its create has landed
        [owner] = [o for o in eng.plan("install", "system", CID).nodes[0].operations
                   if o.kind == "owner_mode.set" and o.target != "owner_mode:/home/alice"]
        handler.port.put(owner.target, {"owner": "alice", "group": "pmail", "mode": "0750"})
    result = handler.preflight(op)
    assert not result.ok and result.classification == "refused"
    assert result.detail.startswith(f"SYMLINK_SUBJECT_REFUSED: {path} is a symbolic link")
    mutation = handler.rollback_intent(op)
    before = handler.port.dump()
    if kind in NOOP_OBSERVED_KINDS:  # T-6850 (Recovery D15 ruling (a)): a no-op create inverse states, never refuses
        assert handler.rollback_mutation(mutation) == "symlink"
    else:
        with pytest.raises(HelperRefusal, match="symbolic link"):
            handler.rollback_mutation(mutation)
    assert handler.port.dump() == before


# --- kill injection (ORG-080 D-X), every family the engine path actuates -------
#
# Each case seeds the simulated host so exactly ONE op is pending (the rest
# already converged / retired), so the matrix exercises that family alone.

#: T-6805 / T-6842: the families whose rollback of a CREATE is a stated never-delete leftover.
CREATING_KINDS = frozenset({"owner_mode.set", "group.ensure", "mailbox_dir.ensure"})  # NOT acl.converge: never a leftover
FORWARD_KINDS = ["group.ensure", "account.ensure", "group.member", "linger.enable", "mailbox_dir.ensure",
                 "owner_mode.set", "acl.converge", "unit.system.install", "unit.system.enable", "dbus_policy.install"]
RETIRE_KINDS = {  # remove-leg family -> the params its (retired) value resolves from
    "account.retire": {"account": "alice"},
    "mailbox_dir.retire": {"mailbox": "alice"},
    "linger.disable": {"account": "alice"},
    "group.member": {"group": "pmail", "account": "alice", "state": "absent"},
    "unit.system.enable": {"unit": "fixture.service", "state": "disabled"},
    "unit.system.install": {"unit": "fixture.service", "state": "absent", "sha256": _sha(UNIT_BODY)},
    "dbus_policy.retire": {"policy": "org.fixture"},
}


def _converged():
    return {r.subject: r.after for _cid, r in I._expect(F.load_manifest(_home_manifest()))}


def _retired():
    m = F.load_manifest(_home_manifest())
    state = _converged()
    for family, params in RETIRE_KINDS.items():
        r = F.resolve(family, params, m)
        if r.after is None:
            state.pop(r.subject, None)
        else:
            state[r.subject] = r.after
    return state


def _run_events(eng, run_id):
    """The run's transcript events from its LAST rollback.started on (the converging attempt)."""

    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        events = [e for e in (json.loads(line) for line in handle.read_transcript()) if isinstance(e, dict)]
    starts = [i for i, e in enumerate(events) if e["event"] == "rollback.started"]
    return events[starts[-1]:] if starts else events


def _op_before(eng, run_id, op):
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        return eng._mutation_for_rollback(handle.wal(), op).before


def _kill_case(tmp_path, leg, seed, kind, point):
    repo = _repo(tmp_path)
    eng = H.engine(tmp_path, repo)
    _seed(eng, seed)
    accept = frozenset() if leg == "remove" else None
    plan = eng.plan(leg, "system", CID)
    [op] = plan.nodes[0].operations
    assert op.kind == kind
    eng.backend.faults.kill = (op.operation_id, point)
    with pytest.raises(SimulatedKill):
        eng.apply(leg, "system", CID, plan_digest=plan.digest, accept_gates=accept)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    restarted = H.engine(tmp_path, repo)  # a fresh process over the same simulated host
    outcome = restarted.reconcile_run(run_id, executor_dead=True)
    if point in ("after-manifest", "after-record"):
        assert outcome.state == "SATISFIED"  # the receipt is committed: the op stands
        assert restarted.verify("system", CID)[0]["ok"]
        return
    assert outcome.state == "HALTED"
    assert restarted.rollback(run_id).state == "ROLLED_BACK"
    expected = seed
    if kind in CREATING_KINDS and point != "after-intent":  # after-intent: the op never executed, nothing was created
        # T-6011 / T-6842: a create of a declared dir, a mailbox dir or a group is persistent and no approved argv
        # deletes it, so the rollback of a create leaves it (the model matches the host).
        [(subject, after)] = [(r.subject, r.after) for _c, r in I._expect(F.load_manifest(_home_manifest())) if r.family == kind and r.subject != "owner_mode:/home/alice"]
        expected = seed | {subject: after}
    if kind == "acl.converge" and point != "after-intent":
        # T-6842: the acl's preimage is the BASE ACL of the existing declared dir (getfacl); the rollback re-sets it
        # for real (setfacl --set), so the subject now holds it; no leftover is stated for an ACL.
        expected = seed | {f"acl:{SHARED}": BASE_ACL}
    assert _subjects(restarted) == expected  # the exact preimage (a created declared dir stays)
    assert coordinator.read_claim(restarted.backend.gates_root, "sim", CID) is None
    # T-6805: a rollback that left an effect behind says so; nothing else carries a leftover. after-intent: the
    # op never executed (skipped as not-applied), so it claims nothing. after-execute (WAL-intent inverse, no
    # receipt) and after-receipt: the create landed, so the leftover is claimed. (after-manifest / after-record
    # returned SATISFIED above: the op stands and nothing is rolled back.)
    events = _run_events(restarted, run_id)
    claimed = [e for e in events if e["event"] == "op.rolled_back" and "leftover" in e]
    if kind in CREATING_KINDS and point != "after-intent":
        [one] = claimed
        assert one["preimage_restored"] is False and one["leftover"]["reason"] == "persistent, E34"
        [done] = [e for e in events if e["event"] == "rollback.complete"]
        assert [x["op_id"] for x in done["leftovers"]] == [one["op_id"]]
    else:
        assert not claimed
        assert not [e for e in events if e["event"] == "rollback.complete" and "leftovers" in e]
    if kind in CREATING_KINDS and point == "after-intent":
        assert [e for e in events if e["event"] == "op.rollback.skipped"]


@pytest.mark.parametrize("point", KILL_POINTS)
@pytest.mark.parametrize("kind", FORWARD_KINDS)
def test_kill_then_reconcile_then_rollback_restores_preimage(tmp_path, kind, point):
    m = F.load_manifest(_home_manifest())
    [(subject, _after)] = [(r.subject, r.after) for _c, r in I._expect(m) if r.family == kind and r.subject != "owner_mode:/home/alice"]
    seed = {k: v for k, v in _converged().items() if k != subject}
    _kill_case(tmp_path, "install", seed, kind, point)


@pytest.mark.parametrize("point", KILL_POINTS)
@pytest.mark.parametrize("kind", sorted(RETIRE_KINDS))
def test_kill_mid_remove_then_rollback_restores_the_installed_state(tmp_path, kind, point):
    m = F.load_manifest(_home_manifest())
    r = F.resolve(kind, RETIRE_KINDS[kind], m)
    seed = _retired()
    seed[r.subject] = _converged()[r.subject]  # only this one still to retire
    _kill_case(tmp_path, "remove", seed, kind, point)


def test_rollback_of_a_created_declared_dir_never_deletes_it(tmp_path):
    """T-6011: owner_mode.set may create its declared dir; a later halt rolls the run back, but a
    declared path is persistent (data may live there; no approved argv deletes it), so the dir stays."""
    repo = _repo(tmp_path)
    eng = H.engine(tmp_path, repo)
    plan = eng.plan("install", "system", CID)
    subject = "owner_mode:/srv/pantheon/shared"
    ops = plan.nodes[0].operations
    [owner_op] = [op for op in ops if op.target == subject]
    last = ops[-1]
    assert last is not owner_op
    eng.backend.faults.fail = {last.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert _subjects(eng)[subject] == {"owner": "alice", "group": "pmail", "mode": "0750"}  # still its declared value
    assert not [op for op in eng.plan("install", "system", CID).nodes[0].operations if op.kind == "owner_mode.set"]


DECLARED_DIR = {"owner": "alice", "group": "pmail", "mode": "0750"}
SHARED = "/srv/pantheon/shared"


BASE_ACL = {"entries": ["group::r-x", "other::---", "user::rwx"]}  # getfacl of the 0750 declared dir (T-6842)
MBOX_DIR = "/srv/pantheon/mailbox-alice"
GROUP_LEFTOVER = {"group": "pmail", "gid": "3001", "reason": "persistent, E34"}
DIR_LEFTOVER = {"path": MBOX_DIR, "owner": "alice", "group": "pmail", "mode": "2770", "reason": "persistent, E34"}


def _halted_run(eng):
    """Halt the install at its last op; return ({kind: op}, run_id)."""
    plan = eng.plan("install", "system", CID)
    ops = {op.kind: op for op in plan.nodes[0].operations}
    eng.backend.faults.fail = {plan.nodes[0].operations[-1].operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
    return ops, coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def _halted_owner_run(eng):
    ops, run_id = _halted_run(eng)
    return ops["owner_mode.set"], run_id


def test_rollback_of_a_create_converges_after_the_path_left_the_manifest(tmp_path):
    """T-6805 REBOUND: the inverse of a CREATE never re-admits its subject, so a declared path that
    left the repo manifest between the create and the rollback still ends ROLLED_BACK (it must
    not wedge on a PreflightRefused retried identically forever) and the intent-time leftover is stated."""
    repo = _repo(tmp_path)
    eng = H.engine(tmp_path, repo)
    owner_op, run_id = _halted_owner_run(eng)
    doc = _home_manifest()
    doc["paths"] = {}
    manifest = repo / "tools" / "germinate" / "components" / "host-substrate.manifest.yaml"
    manifest.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    leftover = {"path": SHARED, **DECLARED_DIR, "reason": "persistent, E34"}
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == leftover
    assert _subjects(eng)[f"owner_mode:{SHARED}"] == DECLARED_DIR


EXTRA = "/srv/pantheon/extra"  # T-6850: a second declared dir (no ACL), so only IT leaves the manifest
EXTRA_LEFTOVER = {"path": EXTRA, **DECLARED_DIR, "reason": "persistent, E34"}


def _halted_extra_run(tmp_path):
    """An install whose owner_mode:EXTRA create has completed, then halted; EXTRA then leaves the manifest.
    Every other op stays declared, so its (restoring) guard is unchanged and is not what is under test."""

    doc = _home_manifest()
    doc["paths"][EXTRA] = dict(DECLARED_DIR)
    repo = _repo(tmp_path, doc)
    eng = H.engine(tmp_path, repo)
    plan = eng.plan("install", "system", CID)
    ops = [op for op in plan.nodes[0].operations]
    extra_op = next(op for op in ops if op.target == f"owner_mode:{EXTRA}")
    assert extra_op is not ops[-1]  # it completes before the halt
    eng.backend.faults.fail = {ops[-1].operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    del doc["paths"][EXTRA]  # the path left the manifest between the create and the rollback
    (repo / "tools" / "germinate" / "components" / "host-substrate.manifest.yaml").write_text(
        yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return eng, run_id, extra_op


def test_a_left_manifest_create_under_a_non_root_parent_rolls_back_through_the_engine(tmp_path):
    """T-6850 (Recovery D15 ruling (a); Fable F1): /srv/pantheon is alice-owned and EXTRA left the manifest, so the
    designated owner is unknown. The no-op create inverse must not walk ancestors: the run ends ROLLED_BACK
    (it used to wedge at ROLLBACK_INCOMPLETE on every retry) with the leftover stated."""

    eng, run_id, extra_op = _halted_extra_run(tmp_path)
    handler = eng.backend.handler("owner_mode.set")
    handler.port.state["path_stats"]["/srv/pantheon"] = ["directory", "alice", "alice", "0755"]
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == extra_op.operation_id]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == EXTRA_LEFTOVER  # a directory: no `observed`
    assert not [e for e in events if e["event"] == "op.rollback.failed"]
    assert _subjects(eng)[f"owner_mode:{EXTRA}"] == DECLARED_DIR  # never deleted


def test_a_symlinked_leaf_is_stated_not_refused_through_the_engine(tmp_path):
    """T-6850: a symlink where the created directory was is stated (observed == 'symlink'), never refused,
    and never followed or touched; the run still ends ROLLED_BACK."""

    eng, run_id, extra_op = _halted_extra_run(tmp_path)
    handler = eng.backend.handler("owner_mode.set")
    handler.port.state["path_types"][EXTRA] = "symbolic link"
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == extra_op.operation_id]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == {**EXTRA_LEFTOVER, "observed": "symlink"}
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert {"op_id": extra_op.operation_id, **EXTRA_LEFTOVER, "observed": "symlink"} in done["leftovers"]
    assert not [e for e in events if e["event"] == "op.rollback.failed"]


def test_a_symlinked_dir_leaf_refuses_the_rollback_through_the_engine(tmp_path):
    """T-6850 (Recovery D15 narrowing): unlike owner_mode:, a dir: (mailbox) symlink leaf REFUSES on the no-op
    create inverse (possible redirect, no operator-visible leftover yet), so the real engine path ends
    ROLLBACK_INCOMPLETE with an op.rollback.failed event rather than ROLLED_BACK."""

    eng = H.engine(tmp_path, _repo(tmp_path))
    ops, run_id = _halted_run(eng)
    dir_op = ops["mailbox_dir.ensure"]
    eng.backend.handler("mailbox_dir.ensure").port.state["path_types"]["/srv/pantheon/mailbox-alice"] = "symbolic link"
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    events = _run_events(eng, run_id)
    [failed] = [e for e in events if e["event"] == "op.rollback.failed" and e["op_id"] == dir_op.operation_id]
    assert "SymlinkSubjectRefused" in failed["reason"]
    assert [e for e in events if e["event"] == "rollback.incomplete"]


def test_rollback_of_a_create_records_the_explicit_leftover(tmp_path):
    """T-6805: rolling back a CREATE of a declared dir leaves the dir (E34); that is stated, never silent."""
    eng = H.engine(tmp_path, _repo(tmp_path))
    ops, run_id = _halted_run(eng)
    owner_op = ops["owner_mode.set"]
    leftover = {"path": SHARED, **DECLARED_DIR, "reason": "persistent, E34"}
    assert json.loads(_op_before(eng, run_id, owner_op)["leftover"]) == leftover  # durable in the WAL inverse / receipt
    assert "leftover" not in _op_before(eng, run_id, ops["acl.converge"])  # an ACL states none
    assert eng.rollback(run_id).state == "ROLLED_BACK"  # not ROLLBACK_INCOMPLETE: a never-delete inverse is never outstanding
    events = _run_events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == leftover
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    # T-6842: the install's other creates (group, mailbox dir) state theirs too; an ACL states none
    assert sorted(done["leftovers"], key=lambda x: x["op_id"]) == sorted(
        [{"op_id": owner_op.operation_id, **leftover}, {"op_id": ops["group.ensure"].operation_id, **GROUP_LEFTOVER},
         {"op_id": ops["mailbox_dir.ensure"].operation_id, **DIR_LEFTOVER}], key=lambda x: x["op_id"])
    assert _subjects(eng)[f"owner_mode:{SHARED}"] == DECLARED_DIR  # still its declared value


def test_a_halted_install_rolls_back_every_create_with_a_stated_leftover(tmp_path):
    """T-6842: group, mailbox dir and declared dir are created by the install; the rollback leaves each,
    states each (preimage_restored=false), and still ends ROLLED_BACK (never ROLLBACK_INCOMPLETE). The acl is
    NOT a create: its preimage is the base ACL of the existing dir, restored for real, with no leftover."""
    eng = H.engine(tmp_path, _repo(tmp_path))
    ops, run_id = _halted_run(eng)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(eng, run_id)
    claimed = {e["op_id"]: e for e in events if e["event"] == "op.rolled_back" and "leftover" in e}
    assert set(claimed) == {ops[k].operation_id for k in ("group.ensure", "mailbox_dir.ensure", "owner_mode.set")}
    assert all(e["preimage_restored"] is False for e in claimed.values())
    assert claimed[ops["group.ensure"].operation_id]["leftover"] == GROUP_LEFTOVER
    assert claimed[ops["mailbox_dir.ensure"].operation_id]["leftover"] == DIR_LEFTOVER
    [acl_rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == ops["acl.converge"].operation_id]
    assert "leftover" not in acl_rolled and "preimage_restored" not in acl_rolled
    assert _subjects(eng)[f"acl:{SHARED}"] == BASE_ACL  # really re-set to the base ACL
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert {x["op_id"] for x in done["leftovers"]} == set(claimed)


def test_rollback_of_a_correction_restores_the_preimage_with_no_leftover(tmp_path):
    """T-6805 (L7): an EXISTING drifted dir is restored exactly; nothing is left over, nothing is claimed."""
    eng = H.engine(tmp_path, _repo(tmp_path))
    drifted = {**DECLARED_DIR, "mode": "0700"}
    _seed(eng, {f"owner_mode:{SHARED}": drifted})
    ops, run_id = _halted_run(eng)
    owner_op = ops["owner_mode.set"]
    assert "leftover" not in _op_before(eng, run_id, owner_op)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert _subjects(eng)[f"owner_mode:{SHARED}"] == drifted  # the exact preimage
    events = _run_events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id]
    # T-6842: the OTHER ops of the install are creates and state their own leftovers; this correction states none
    assert not [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id
                and ({"leftover", "preimage_restored"} & set(e))]
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    # EXACT: the other creates (group, mailbox dir) state theirs; the correction and the acl state none
    assert sorted(x["op_id"] for x in done["leftovers"]) == sorted(
        ops[k].operation_id for k in ("group.ensure", "mailbox_dir.ensure"))


@pytest.mark.parametrize("how", ["rollback_fail", "die"])
def test_kill_mid_rollback_then_retry_still_states_the_leftover(tmp_path, how):
    """T-6805: an interrupted rollback of a create converges ROLLED_BACK on retry and the converging
    attempt states the leftover. The retry re-states it idempotently (the stating attempt is the one
    that completed the inverse); the leftover is durable in the WAL intent, so every attempt can."""
    repo = _repo(tmp_path)
    eng = H.engine(tmp_path, repo)
    ops, run_id = _halted_run(eng)
    owner_op = ops["owner_mode.set"]
    if how == "rollback_fail":
        eng.backend.faults.rollback_fail = {owner_op.operation_id}
        with pytest.raises(EngineRefusal, match="rollback-incomplete"):
            eng.rollback(run_id)
        eng.backend.faults.rollback_fail = set()
        retry = eng
    else:
        real = eng.backend.rollback_mutation

        def die(mutation):
            if mutation.operation_id == owner_op.operation_id:
                raise SimulatedKill("killed during the rollback of the owner_mode create")
            return real(mutation)

        eng.backend.rollback_mutation = die
        with pytest.raises(SimulatedKill):
            eng.rollback(run_id)
        retry = H.engine(tmp_path, repo)
        retry.reconcile_run(run_id, executor_dead=True)
    assert not [e for e in _run_events(retry, run_id) if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id]
    assert retry.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(retry, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back" and e["op_id"] == owner_op.operation_id]
    assert rolled["preimage_restored"] is False and rolled["leftover"]["path"] == SHARED
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert sorted(x["op_id"] for x in done["leftovers"]) == sorted(  # T-6842: exactly the three creates
        ops[k].operation_id for k in ("group.ensure", "mailbox_dir.ensure", "owner_mode.set"))


def test_kill_mid_rollback_leaves_rollback_incomplete_then_retry_clears(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    eng = H.engine(tmp_path, repo)
    plan = eng.plan("install", "system", CID)
    last = plan.nodes[0].operations[-1]
    eng.backend.faults.fail = {last.operation_id}
    with pytest.raises(EngineRefusal, match="HALTED"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
    run_id = coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]
    first = plan.nodes[0].operations[0]
    eng.backend.faults.rollback_fail = {first.operation_id}
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    eng.backend.faults.rollback_fail = set()
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    # T-6011 / T-6842: the creates of the declared dir, the group, the mailbox dir and the acl are not undone (persistent)
    assert set(_subjects(eng)) == {"owner_mode:/srv/pantheon/shared", "group:pmail", "dir:/srv/pantheon/mailbox-alice",
                                   "acl:/srv/pantheon/shared"}
    assert _subjects(eng)["acl:/srv/pantheon/shared"] == BASE_ACL  # restored (the preimage), not a leftover


def test_receipts_record_root_ops_with_simulated_evidence_scope(setup):
    _repo_, eng = setup
    _plan, [outcome] = _install(eng)
    store = RunStore(eng.backend.run_state_root("system"))
    with store.open(store.find(outcome.run_id)) as handle:
        record = handle.read_record()
    assert record["receipts"] and {o["crash_contract"] for o in record["operations"]} == {"write-ahead-inverse-durable"}
    assert eng.backend.evidence_scope == "simulated"


# --- ORG-082 gate 32a, simulated tier -------------------------------------------


def test_gate_32a_digest_equality_projection_and_substrate_absence(setup):
    repo, eng = setup
    root_registry = eng.backend.op_registry  # the in-process root context's load
    # The broker daemon context: its REAL load path (ORG-082 step 3, T-2918),
    # which captures the digest and asserts the substrate-free dispatch table.
    from tools.host_control.runtime_table import load_checkout_op_registry, load_daemon_runtime

    daemon = load_daemon_runtime(host_operation_families={"persona.install"},
                                 registry_loader=lambda: load_checkout_op_registry(repo))  # the same checkout
    daemon_registry = daemon.op_registry
    assert daemon.loaded_op_registry_digest == root_registry.digest
    projection = daemon.dispatch_table
    assert projection == gate32a.daemon_projection(daemon_registry)
    union = frozenset(daemon_registry.broker_admitted_kinds)  # fixture components' broker_runtime union
    expected = gate32a.runtime_subset_digest(union)
    assert gate32a.check(root_registry=root_registry, daemon_registry=daemon_registry, projection=projection,
                         expected_union=union, expected_digest=expected) == []
    assert not projection & F.FAMILIES
    plan = eng.plan("install", "system", CID)
    # the engine's own §2a digest over the REAL union (host-substrate adds no broker_runtime)
    assert plan.expected_runtime_subset_digest == gate32a.runtime_subset_digest(())


def test_gate_32a_refuses_a_skewed_registry_and_a_leaked_family():
    root = load_op_registry()
    skewed = load_op_registry({"extra.kind": ("operator.extra", "seat")})
    projection = gate32a.daemon_projection(root)
    expected = gate32a.runtime_subset_digest(projection)
    failures = gate32a.check(root_registry=root, daemon_registry=skewed, projection=projection, expected_union=projection, expected_digest=expected)
    assert any(f.startswith("REGISTRY_DIGEST_MISMATCH") for f in failures)
    leaked = projection | {"account.ensure"}
    failures = gate32a.check(root_registry=root, daemon_registry=root, projection=leaked, expected_union=projection, expected_digest=expected)
    assert any("RUNTIME_SUBSET_MISMATCH" in f for f in failures) and any("SUBSTRATE_FAMILY_NOT_EXPOSED" in f for f in failures)


def test_gate_32a_projection_union_mismatch_is_independently_discriminated():
    registry = load_op_registry()
    projection = gate32a.daemon_projection(registry)
    union = projection | {"fixture.extra-runtime-kind"}
    failures = gate32a.check(root_registry=registry, daemon_registry=registry, projection=projection,
                             expected_union=union, expected_digest=gate32a.runtime_subset_digest(projection))
    assert failures == ["RUNTIME_SUBSET_MISMATCH: extra [], missing ['fixture.extra-runtime-kind']"]


def test_gate_32a_projection_digest_mismatch_is_independently_discriminated():
    registry = load_op_registry()
    projection = gate32a.daemon_projection(registry)
    wrong_digest = gate32a.runtime_subset_digest(projection | {"fixture.extra-runtime-kind"})
    failures = gate32a.check(root_registry=registry, daemon_registry=registry, projection=projection,
                             expected_union=projection, expected_digest=wrong_digest)
    assert failures == ["RUNTIME_SUBSET_MISMATCH: projection digest != expected-runtime-subset digest"]


# --- T-6841: a created subject that drifted settles with its leftover and the observed values; markers fail closed -----


def _drift(eng, **subjects):
    state = _subjects(eng)
    state.update(subjects)
    _seed(eng, state)


def test_a_drifted_created_dir_settles_with_its_leftover_and_the_observed_values(tmp_path):
    """T-6841: the install CREATED the declared dir, group and mailbox dir; afterwards each moved (a chmod / a gid
    change). Their inverse is a no-op, so the run ends ROLLED_BACK (not ROLLBACK_INCOMPLETE forever), each leftover
    is stated, path leftovers say ``observed=drifted``, and the audit detail carries the observed values."""
    eng = H.engine(tmp_path, _repo(tmp_path))
    ops, run_id = _halted_run(eng)
    _drift(eng, **{f"owner_mode:{SHARED}": {**DECLARED_DIR, "mode": "0700"},
                   f"dir:{MBOX_DIR}": {"owner": "alice", "group": "pmail", "mode": "0700"}, "group:pmail": {"gid": 3002}})
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _run_events(eng, run_id)
    rolled = {e["op_id"]: e for e in events if e["event"] == "op.rolled_back" and "leftover" in e}
    owner = rolled[ops["owner_mode.set"].operation_id]
    assert owner["leftover"] == {"path": SHARED, **DECLARED_DIR, "reason": "persistent, E34", "observed": "drifted"}
    assert "owner=alice group=pmail mode=0700" in owner["rollback_detail"] and "mode=0750" in owner["rollback_detail"]
    mailbox = rolled[ops["mailbox_dir.ensure"].operation_id]
    assert mailbox["leftover"]["observed"] == "drifted" and "mode=0700" in mailbox["rollback_detail"]
    group = rolled[ops["group.ensure"].operation_id]
    assert group["leftover"] == GROUP_LEFTOVER and "gid=3002" in group["rollback_detail"] and "gid=3001" in group["rollback_detail"]
    assert _subjects(eng)[f"owner_mode:{SHARED}"]["mode"] == "0700"  # nothing was changed back or deleted
    assert _subjects(eng)["group:pmail"] == {"gid": 3002}


def test_a_drifted_correction_still_refuses(tmp_path):
    """T-6841: a CORRECTION (non-None preimage) that drifted again is NOT a no-op inverse: still ROLLBACK_INCOMPLETE."""
    eng = H.engine(tmp_path, _repo(tmp_path))
    _seed(eng, {f"owner_mode:{SHARED}": {**DECLARED_DIR, "mode": "0640"}})
    ops, run_id = _halted_run(eng)
    _drift(eng, **{f"owner_mode:{SHARED}": {**DECLARED_DIR, "mode": "0600"}})
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    failed = [e for e in _run_events(eng, run_id) if e["event"] == "op.rollback.failed"]
    assert any(ops["owner_mode.set"].operation_id == e["op_id"] and "drifted" in e["reason"] for e in failed)


def test_a_marker_the_engine_accepts_but_the_component_does_not_fails_closed_before_the_inverse(tmp_path, monkeypatch):
    """T-6841: the engine's leftover check is generic, so a string dict with a reason passes it; the component's own
    shape check must stop it BEFORE any inverse: ROLLBACK_INCOMPLETE and RootHelper.rollback is never reached."""
    from tools.germinate.host_substrate import helper as Hp

    eng = H.engine(tmp_path, _repo(tmp_path))
    handler = eng.backend.handler("owner_mode.set")
    real = handler.rollback_intent

    def tampered(op):
        rec = real(op)
        if op.kind == "owner_mode.set":
            return replace(rec, before={**rec.before, "leftover": json.dumps({"reason": "persistent, E34", "foo": "bar"})})
        return rec

    handler.rollback_intent = tampered
    ops, run_id = _halted_run(eng)
    calls = []
    real_rollback = Hp.RootHelper.rollback
    monkeypatch.setattr(Hp.RootHelper, "rollback",
                        lambda self, subject, *a, **k: (calls.append(subject), real_rollback(self, subject, *a, **k))[1])
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    events = _run_events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.failed" and e["op_id"] == ops["owner_mode.set"].operation_id]
    assert f"owner_mode:{SHARED}" not in calls  # the inverse never ran for the tampered op
    assert _subjects(eng)[f"owner_mode:{SHARED}"] == DECLARED_DIR


# --- T-7730: the same-plan home of a fresh account (useradd --create-home, mode pinned to the declared one) ----------


def _home_group_doc():
    doc = fixture_manifest(home=True)
    doc["paths"]["/home/alice"] = {"owner": "alice", "group": "pmail", "mode": "0750"}  # group differs: an op stays planned
    return doc


def test_fresh_account_home_op_expects_exactly_the_useradd_created_home(tmp_path):
    eng = H.engine(tmp_path, _repo(tmp_path, _home_group_doc()))
    plan = eng.plan("install", "system", CID)
    [op] = [o for o in plan.nodes[0].operations if o.target == "owner_mode:/home/alice"]
    fresh = {"owner": "alice", "group": "alice", "mode": "0750"}
    assert op.precondition["observed_sha256"] == F.sha256_text(F.canonical(fresh))
    eng.apply("install", "system", CID, plan_digest=plan.digest)
    assert _subjects(eng)["owner_mode:/home/alice"] == {"owner": "alice", "group": "pmail", "mode": "0750"}


@pytest.mark.parametrize("tamper", [{"mode": "0755"}, {"owner": "root"}])
def test_fresh_account_home_that_is_not_what_useradd_was_pinned_to_make_halts(tmp_path, tamper):
    eng = H.engine(tmp_path, _repo(tmp_path, _home_group_doc()))
    plan = eng.plan("install", "system", CID)
    port = eng.backend.handler("account.ensure").port
    orig, seen = port.put, []

    def put(subject, value):
        if subject == "owner_mode:/home/alice" and not seen:  # the modelled useradd home: an old shadow ignoring -K
            seen.append(1)
            value = {**value, **tamper}
        orig(subject, value)

    port.put = put
    with pytest.raises(Exception, match="changed since plan"):
        eng.apply("install", "system", CID, plan_digest=plan.digest)
