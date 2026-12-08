"""T-5966: the kino component, install / configure / verify / remove / pins (Recovery D15 K1, K4-K6).

Every test is sim-only on a tmp checkout (copies of the four component files and a
fixture registry) over a simulated host. Nothing touches production kino, systemctl, sudo,
/opt, /home/claude or the real autodeploy lock: an autouse fixture points the deploy
flock and the state dir at tmp_path. ``_seed_running`` is a TEST HELPER that writes a
running kino into the simulated host; no lifecycle verb does that (K5: the engine never
provisions kino).
"""

from __future__ import annotations

import ast
import os
import shutil
from pathlib import Path

import pytest
import yaml

from tools.germinate.engine import invariant_digest as ID
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.registry.contract_digest import compute_contract_digest
from tools.germinate.registry.tests.open_ticket import assert_open_ticket
from tools.germinate.registry.repin import repin

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPONENTS = REPO_ROOT / "tools" / "germinate" / "components"
FILES = ("kino.yaml", "kino.py", "kino_handlers.py", "kino.invariants.yaml")
CID = "kino"
SCOPE = "system"
KIND = "kino.adopt-attest"
GATE = "kino-adopt"
A, B = "a" * 40, "b" * 40
UNIT = (
    "[Service]\n"
    "WorkingDirectory=/opt/pantheon-pwa\n"
    "ExecStart=/home/claude/.bun/bin/bun run src/daemon/main.ts\n"
    "User=claude\n"
    "Environment=KINO_PORT=1\n"
)
KI_IDS = ["KI1-service-active", "KI2-deploy-dir-present", "KI3-unit-config", "KI4-deployed-current", "KI5-attestation-current"]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """No test may take the real /tmp lock, write the real state dir or read a live reconcile channel."""

    monkeypatch.setenv("PANTHEON_PWA_AUTODEPLOY_LOCKFILE", str(tmp_path / "deploy.lock"))
    monkeypatch.setenv("PANTHEON_STATE_DIR", str(tmp_path / "state"))
    for name in ("PANTHEON_REPO_RECONCILE_AUTHORIZATION", "PANTHEON_REPO_RECONCILE_RECEIPT_OUT", "PANTHEON_PWA_AUTODEPLOY_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def test_the_isolation_fixture_is_active(tmp_path):
    from tools import kino_pwa_autodeploy as AD

    assert AD._lockfile() == str(tmp_path / "deploy.lock") != AD._DEFAULT_LOCKFILE
    assert os.environ["PANTHEON_STATE_DIR"] == str(tmp_path / "state")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    directory = repo / "tools" / "germinate" / "components"
    directory.mkdir(parents=True)
    for name in FILES:
        shutil.copy(COMPONENTS / name, directory / name)
    H.make_checkout(repo, [H.row(CID, compute_contract_digest(directory / "kino.yaml"))])
    return repo


def _handler(eng):
    return eng.backend.handler(KIND)


def _state(eng):
    return _handler(eng).dump_state()


def _write(eng, mutate) -> None:
    """TEST HELPER: edit the simulated organ in place and persist it."""

    state = _state(eng)
    mutate(state)
    _handler(eng).load_state(state)
    eng.backend.save()


def _seed_running(state) -> None:
    """TEST HELPER (labelled): a running kino, as the hand-run bringup leaves it."""

    state["service"].update(active=True, unit_text=UNIT)
    state["deploy"].update(present=True, sha=A, tree=A)
    state["checkout"]["head"] = A
    state["known_shas"] = [A, B]
    state["timer_state_sha"] = A


@pytest.fixture
def running(tmp_path):
    eng = H.engine(tmp_path, _repo(tmp_path))
    _write(eng, _seed_running)
    return eng


def _ops(plan):
    [node] = plan.nodes
    return node.operations


def _apply(eng, leg):
    plan = eng.plan(leg, SCOPE, CID)
    [outcome] = eng.apply(leg, SCOPE, CID, plan_digest=plan.digest, accept_gates=frozenset({GATE}))
    return plan, outcome


# --- install (K5: observe-and-attest only) -------------------------------------------


def test_unhealthy_service_refuses_install(running):
    _write(running, lambda s: s["service"].update(active=False))
    with pytest.raises(EngineRefusal, match="kino.service is not active.*never provisions") as info:
        running.plan("install", SCOPE, CID)
    assert info.value.code == "plan-refused"


def test_missing_deploy_dir_refuses_install(running):
    _write(running, lambda s: s["deploy"].update(present=False))
    with pytest.raises(EngineRefusal, match="deployment copy /opt/pantheon-pwa is absent") as info:
        running.plan("install", SCOPE, CID)
    assert info.value.code == "plan-refused"


def test_an_empty_host_is_refused_not_provisioned(tmp_path):
    eng = H.engine(tmp_path, _repo(tmp_path))
    with pytest.raises(EngineRefusal, match="never provisions"):
        eng.plan("install", SCOPE, CID)
    assert _state(eng)["deploy"]["present"] is False


def test_healthy_unattested_plans_one_adopt_attest(running):
    [op] = _ops(running.plan("install", SCOPE, CID))
    assert (op.kind, op.gate, op.privilege, op.rollback_on_halt) == (KIND, GATE, "seat", False)
    assert sorted(op.desired) == sorted(["service", "deploy_dir", "unit_sha256", "working_directory", "exec_start", "user", "environment_sha256"])
    assert op.desired["service"] == "active" and op.desired["working_directory"] == "/opt/pantheon-pwa"
    assert "KINO_PORT" not in "".join(op.desired.values())  # the environment is hashed whole, no values leak


def test_install_never_provisions(running):
    kinds = {op.kind for op in _ops(running.plan("install", SCOPE, CID))}
    assert kinds == {KIND}


def test_install_without_the_gate_is_unanswered(running):
    plan = running.plan("install", SCOPE, CID)
    with pytest.raises(EngineRefusal) as info:
        running.apply("install", SCOPE, CID, plan_digest=plan.digest)
    assert info.value.code == "gate-unanswered" and _state(running)["attestation"] is None


def test_attest_apply_then_rerun_plans_nothing(running):
    _plan, outcome = _apply(running, "install")
    assert outcome.state == "SATISFIED"
    assert _ops(running.plan("install", SCOPE, CID)) == ()
    assert running.verify(SCOPE, CID)[0]["ok"]


def test_attest_mutates_only_the_attestation_entry(running):
    before = _state(running)
    _apply(running, "install")
    after = _state(running)
    assert after["attestation"] is not None
    assert {k: v for k, v in after.items() if k != "attestation"} == {k: v for k, v in before.items() if k != "attestation"}


def test_receipt_records_attested_evidence(running):
    plan, outcome = _apply(running, "install")
    [op] = _ops(plan)
    from tools.germinate.engine.run_state import RunStore

    store = RunStore(running.backend.run_state_root(SCOPE))
    with store.open(store.find(outcome.run_id)) as handle:
        wal = handle.wal()
        ref = wal.classify_prefix(op_id=op.operation_id).receipt_ref
        receipt, _ = wal.read_receipt_by_ref(ref)
    assert op.desired["unit_sha256"] in str(receipt.receipt_payload) or op.desired["unit_sha256"][:12] in str(receipt.receipt_payload)
    assert _state(running)["attestation"] == dict(op.desired)


def test_healthy_drift_re_attests_with_the_prior_digest_as_precondition(running):
    plan, _outcome = _apply(running, "install")
    prior = _ops(plan)[0].desired["unit_sha256"]
    _write(running, lambda s: s["service"].update(unit_text=UNIT + "Restart=always\n"))
    [op] = _ops(running.plan("install", SCOPE, CID))
    assert op.provenance["re_attest"] == "true" and op.precondition["attested_unit_sha256"] == prior
    assert op.desired["unit_sha256"] != prior


def test_unhealthy_attested_organ_is_never_re_attested(running):
    _apply(running, "install")
    attested = _state(running)["attestation"]
    _write(running, lambda s: s["service"].update(active=False))
    with pytest.raises(EngineRefusal, match="not active") as info:
        running.plan("install", SCOPE, CID)
    assert info.value.code == "plan-refused" and _state(running)["attestation"] == attested


# --- configure ---------------------------------------------------------------------


def test_configure_without_attestation_refuses(running):
    with pytest.raises(EngineRefusal, match="install \\(attest\\) first") as info:
        running.plan("configure", SCOPE, CID)
    assert info.value.code == "plan-refused"


def test_configure_re_attests_config_drift_only(running):
    _apply(running, "install")
    assert _ops(running.plan("configure", SCOPE, CID)) == ()
    _write(running, lambda s: s["service"].update(unit_text=UNIT.replace("User=claude", "User=other")))
    [op] = _ops(running.plan("configure", SCOPE, CID))
    assert op.kind == KIND and op.provenance["leg"] == "configure" and op.desired["user"] == "other"


def test_configure_refuses_on_unhealthy(running):
    _apply(running, "install")
    _write(running, lambda s: s["deploy"].update(present=False))
    with pytest.raises(EngineRefusal, match="absent"):
        running.plan("configure", SCOPE, CID)


# --- verify (K6: the DRAFT list, KI1-KI5) ------------------------------------------------


def _inv(eng):
    [result] = eng.verify(SCOPE, CID)
    return result, {r["id"]: r for r in result["invariants"]["results"]}, result["invariants"]["state"]


def test_healthy_attested_organ_passes_every_invariant_and_is_ready(running):
    _apply(running, "install")
    result, by_id, state = _inv(running)
    assert list(by_id) == KI_IDS and {r["status"] for r in by_id.values()} == {"pass"}
    assert state == "ready" and result["ok"]


def test_ki1_inactive_service_is_failed(running):
    _apply(running, "install")
    _write(running, lambda s: s["service"].update(active=False))
    result, by_id, state = _inv(running)
    assert by_id["KI1-service-active"]["status"] == "fail" and state == "unhealthy" and not result["ok"]


def test_ki2_absent_deploy_dir_is_failed(running):
    _apply(running, "install")
    _write(running, lambda s: s["deploy"].update(present=False))
    _result, by_id, state = _inv(running)
    assert by_id["KI2-deploy-dir-present"]["status"] == "fail" and state == "unhealthy"


@pytest.mark.parametrize("old,new,named", [
    ("WorkingDirectory=/opt/pantheon-pwa", "WorkingDirectory=/srv/elsewhere", "WorkingDirectory"),
    ("ExecStart=/home/claude/.bun/bin/bun run src/daemon/main.ts", "", "ExecStart"),
    ("User=claude", "", "User"),
])
def test_ki3_wrong_unit_config_is_failed_and_named(running, old, new, named):
    _apply(running, "install")
    _write(running, lambda s: s["service"].update(unit_text=UNIT.replace(old, new)))
    _result, by_id, state = _inv(running)
    assert by_id["KI3-unit-config"]["status"] == "fail" and named in by_id["KI3-unit-config"]["detail"] and state == "unhealthy"


def test_ki4_a_lagging_deployment_is_degraded_and_named(running):
    _apply(running, "install")
    _write(running, lambda s: s["checkout"].update(head=B))
    result, by_id, state = _inv(running)
    detail = by_id["KI4-deployed-current"]["detail"]
    assert by_id["KI4-deployed-current"]["status"] == "fail" and A in detail and B in detail
    assert state == "degraded" and not result["ok"]


def test_ki4_unknown_deployed_sha_is_degraded(running):
    _apply(running, "install")
    _write(running, lambda s: s["deploy"].update(sha=None))
    _result, by_id, state = _inv(running)
    assert "unknown" in by_id["KI4-deployed-current"]["detail"] and state == "degraded"


@pytest.mark.parametrize("edit,key", [
    (lambda s: s["service"].update(unit_text=UNIT + "Restart=always\n"), "unit_sha256"),
    (lambda s: s["service"].update(unit_text=UNIT.replace("User=claude", "User=x")), "user"),
    (lambda s: s["service"].update(unit_text=UNIT.replace("/opt/pantheon-pwa", "/opt/other")), "working_directory"),
    (lambda s: s["service"].update(unit_text=UNIT.replace("main.ts", "other.ts")), "exec_start"),
    (lambda s: s["service"].update(unit_text=UNIT.replace("KINO_PORT=1", "KINO_PORT=2")), "environment_sha256"),
])
def test_verify_names_each_drifted_key(running, edit, key):
    _apply(running, "install")
    _write(running, edit)
    _result, by_id, _state_ = _inv(running)
    ki5 = by_id["KI5-attestation-current"]
    assert ki5["status"] == "fail" and key in ki5["detail"], ki5


def test_verify_without_an_observation_is_an_alarm_never_a_pass():
    from tools.germinate.components import kino_handlers as KH

    with pytest.raises(ValueError, match="could not ask"):
        KH.VERIFY({"invariants": [{"id": "KI1-service-active"}]}, {}, SCOPE)
    out = KH.VERIFY({"invariants": [{"id": "KI99-unknown"}]}, {"kino-organ": {"evidence": {}}}, SCOPE)
    assert out["results"][0]["status"] == "alarm" and out["state"] == "unhealthy"


# --- remove (K4: a typed refusal, no new privilege) -----------------------------------------


def test_remove_refuses_with_the_disable_token_text(running):
    with pytest.raises(EngineRefusal) as info:
        running.plan("remove", SCOPE, CID)
    msg = str(info.value)
    assert info.value.code == "plan-refused"
    for text in ("disable token", "new sudo surface", "KINO_SVC", "notes/2026-06-03-bringup-substrate-ground-truth.md:93-99"):
        assert text in msg, (text, msg)


def test_remove_refuses_in_any_state(tmp_path):
    eng = H.engine(tmp_path, _repo(tmp_path))
    with pytest.raises(EngineRefusal) as empty:
        eng.plan("remove", SCOPE, CID)
    _write(eng, _seed_running)
    _apply(eng, "install")
    with pytest.raises(EngineRefusal) as attested:
        eng.plan("remove", SCOPE, CID)
    assert empty.value.code == attested.value.code == "plan-refused"


def test_the_cited_notes_lines_still_show_a_kino_svc_alias_with_no_disable():
    lines = (REPO_ROOT / "notes" / "2026-06-03-bringup-substrate-ground-truth.md").read_text(encoding="utf-8").splitlines()[92:99]
    block = "\n".join(lines)
    assert "Cmnd_Alias KINO_SVC" in block and "restart kino" in block and "disable" not in block
    assert not (REPO_ROOT / "tools" / "sudoers.d" / "kino").exists()  # K4: no sudoers file is added


def test_repair_leg_is_declared_and_refuses_without_a_receipt(running):
    """T-6588: the repair leg exists; on a fresh organ there is no completed update receipt to repair."""

    with pytest.raises(EngineRefusal, match="no completed kino update receipt") as info:
        running.plan("repair", SCOPE, CID)
    assert info.value.code == "plan-refused"


# --- registration, digests, the registry -----------------------------------------------------


def test_op_kinds_are_seat_privilege_in_their_own_class(running):
    for kind in ("kino.adopt-attest", "kino.update-advance", "kino.update-gate", "kino.update-deploy", "kino.repair-gate", "kino.repair-deploy"):
        entry = running.backend.op_registry.get(kind)
        assert (entry.capability_class, entry.privilege, entry.read_only) == ("kino.organ", "seat", False)


def test_a_handlers_edit_refuses_until_repinned(tmp_path):
    repo = _repo(tmp_path)
    handlers = repo / "tools" / "germinate" / "components" / "kino_handlers.py"
    handlers.write_text(handlers.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
    with pytest.raises(EngineRefusal) as info:
        H.engine(tmp_path, repo)
    assert info.value.code == "component-registration-refused"
    digest = H.repin_contract(repo, CID)
    H.make_checkout(repo, [H.row(CID, digest)])
    assert H.engine(tmp_path, repo)


def test_real_repo_pins_are_current():
    result = repin(REPO_ROOT, REPO_ROOT / "registry" / "systems.yaml", CID)
    assert result.drift == []


def test_real_list_is_draft_and_bound_to_the_verify_leg():
    doc = yaml.safe_load((COMPONENTS / "kino.invariants.yaml").read_text(encoding="utf-8"))
    assert doc["status"] == "DRAFT" and doc["co_author"] == "recovery" and doc["signoff"] == "pending"
    assert [i["id"] for i in doc["invariants"]] == KI_IDS
    body = yaml.safe_load((COMPONENTS / "kino.yaml").read_text(encoding="utf-8"))["component"]
    digest, list_id = ID.compute(COMPONENTS / "kino.yaml")
    assert list_id == "org.pantheon.kino/v1" == body["invariant_list_id"]
    assert body["invariant_list_digest"] == digest
    assert body["legs"]["verify"] == {"invariant_list_ref": f"{list_id}@{digest}"}
    assert "emitter" not in body and body["depends_on"] == []
    assert sorted(body["privilege"]) == ["seat"] and "root" not in str(body["privilege"])  # K4: seat kinds only
    assert [g["id"] for g in body["gates"]] == ["kino-adopt", "kino-redeploy"]
    reg = yaml.safe_load((REPO_ROOT / "registry" / "systems.yaml").read_text(encoding="utf-8"))
    [row] = [r for r in reg["systems"] if r.get("id") == CID]
    assert row["contract"]["repo"] == "pantheon-config" and row["contract"]["module"] == "tools/germinate/components/kino.yaml"
    assert row["contract_adoption"] == "not_adopted"
    cov = row["legacy_coverage"]
    assert cov["health"]["status"] == "partial"
    assert_open_ticket(REPO_ROOT, cov["health"]["ticket"])
    assert cov["remove"]["status"] == "missing" and "disable" in cov["remove"]["gap"]
    lifecycle = {assert_open_ticket(REPO_ROOT, cov[leg]["ticket"]) for leg in ("install", "configure", "update", "remove")}
    assert len(lifecycle) == 1  # one shared owner (T-6804: property, not a literal id)


def test_no_new_sudo_surface_in_the_component_files():
    """K4: the component files name no sudo, sudoers or systemctl invocation (the shared autodeploy module keeps its own)."""

    for name in ("kino.py", "kino_handlers.py"):
        tree = ast.parse((COMPONENTS / name).read_text(encoding="utf-8"))
        strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        assert not any("sudo " in s and "systemctl" in s for s in strings if name == "kino_handlers.py"), name
        imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert "subprocess" not in imports, name
