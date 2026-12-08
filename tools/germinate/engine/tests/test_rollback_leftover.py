"""T-6805: a rollback that deliberately leaves an effect behind states it (P4: no hidden deviation).

A handler's rollback_intent may carry a ``leftover`` marker in ``before`` (a canonical-JSON string,
like every other ``before`` value): the declared effect its no-op inverse leaves on the host. The
engine, generically, validates the marker BEFORE actuating the inverse (malformed fails closed to
ROLLBACK_INCOMPLETE), and after the inverse succeeds states it in the transcript:
``op.rolled_back`` carries ``preimage_restored: false`` + the leftover, and ``rollback.complete``
carries ``leftovers``. A run with no marker emits exactly the events it always did. The terminal
state stays ROLLED_BACK (a never-delete inverse can never be finished by a retry)."""

from __future__ import annotations

import json

import pytest

from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.planner_sandbox.admission import coordinator

HANDLERS_SRC = '''
import json
from tools.persona_installer import MutationRecord, OperationEvidence, OperationFailed, PreflightResult

LEFTOVER = {"path": "/p", "owner": "o", "group": "g", "mode": "0750", "reason": "persistent, E34"}
GROUP_LEFTOVER = {"group": "g", "gid": "3001", "reason": "persistent, E34"}
VARIANTS = {
    "valid": json.dumps(LEFTOVER, sort_keys=True),
    "valid-obs-symlink": json.dumps(LEFTOVER, sort_keys=True),  # + the inverse RETURNS an observation (T-6850)
    "valid-obs-missing": json.dumps(LEFTOVER, sort_keys=True),
    "valid-obs-not-a-dir": json.dumps(LEFTOVER, sort_keys=True),
    "valid-obs-unobservable": json.dumps(LEFTOVER, sort_keys=True),
    "valid-obs-rogue": json.dumps(LEFTOVER, sort_keys=True),  # an out-of-set observation is dropped, never emitted
    "valid-obs-nonstr": json.dumps(LEFTOVER, sort_keys=True),
    "valid-group-obs-symlink": json.dumps(GROUP_LEFTOVER, sort_keys=True),
    "none-obs-symlink": None,  # no marker: nothing to qualify, the observation is dropped
    "valid-group": json.dumps(GROUP_LEFTOVER, sort_keys=True),
    # T-6841: the engine's contract is GENERIC (a string dict with a reason); the component owns exact shapes
    "generic-other-keys": json.dumps({"reason": "kept", "thing": "x", "n": "3"}),
    "generic-reason-only": json.dumps({"reason": "kept"}),
    "valid-detail": json.dumps(LEFTOVER, sort_keys=True),  # + can_rollback returns a detail (rollback_detail)
    "valid-detail-long": json.dumps(LEFTOVER, sort_keys=True),
    "valid-detail-empty": json.dumps(LEFTOVER, sort_keys=True),
    "none-detail": None,
    "group-nonstr-gid": json.dumps({**GROUP_LEFTOVER, "gid": 3001}),
    "empty-dict": json.dumps({}),
    "empty-reason": json.dumps({**LEFTOVER, "reason": ""}),
    "too-many-keys": json.dumps({"reason": "r", **{f"k{i}": "v" for i in range(16)}}),
    "max-keys": json.dumps({"reason": "r", **{f"k{i}": "v" for i in range(15)}}),
    "long-key": json.dumps({"reason": "r", "k" * 65: "v"}),
    "long-value": json.dumps({"reason": "r", "k": "v" * 513}),
    "max-value": json.dumps({"reason": "r", "k": "v" * 512}),
    "reserved-observed": json.dumps({**LEFTOVER, "observed": "symlink"}),
    "nonstr-value": LEFTOVER,
    "bad-json": "{not json",
    "non-dict": json.dumps(["a", "b"]),
    "missing-key": json.dumps({k: v for k, v in LEFTOVER.items() if k != "reason"}),
    "nonstr-field": json.dumps({**LEFTOVER, "mode": 750}),
}


class FlagHandler:
    name = "flag-sim"
    kinds = frozenset({"flag.set"})

    def __init__(self):
        self.flag = "off"

    def observe(self, component, scope):
        return {"flag": self.flag}

    def preflight(self, op):
        return PreflightResult(True, "ok", "simulated flag")

    def rollback_intent(self, op):
        variant = op.desired["variant"]
        before = {"flag": self.flag, "variant": variant}
        marker = VARIANTS.get(variant.removesuffix("@idle"))
        if variant != "none" and marker is not None:
            before["leftover"] = marker
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, "on")

    def execute(self, op):
        mutation = self.rollback_intent(op)
        if not op.desired["variant"].endswith("@idle"):
            self.flag = "on"
        raise OperationFailed("flag stuck")

    def verify_operation(self, op):
        return OperationEvidence(op.operation_id, op.layer, op.kind, self.flag == "on", "flag check")

    DETAIL = {"valid-detail": "observed owner=o group=g mode=0700", "valid-detail-long": "d" * 600,
              "none-detail": "ignored: no leftover", "valid-detail-empty": ""}

    def can_rollback(self, m):
        if self.flag == m.before["flag"]:
            return PreflightResult(True, "not-applied", "at preimage")
        return PreflightResult(True, "owned-drifted" if m.before["variant"] in self.DETAIL else "owned",
                               self.DETAIL.get(m.before["variant"], ""))

    OBS = {"valid-obs-symlink": "symlink", "valid-obs-missing": "missing", "valid-obs-not-a-dir": "not-a-dir",
           "valid-obs-unobservable": "unobservable", "valid-obs-rogue": "totally-fine",
           "valid-obs-nonstr": 7, "valid-group-obs-symlink": "symlink", "none-obs-symlink": "symlink"}

    def rollback_mutation(self, m):
        self.flag = m.before["flag"]
        return self.OBS.get(m.before["variant"])

    def dump_state(self):
        return {"flag": self.flag}

    def load_state(self, state):
        self.flag = state.get("flag", "off")


HANDLERS = [FlagHandler()]
OP_KINDS = {"flag.set": ("repo.local", "seat")}
'''

PLANNER_SRC = '''
def plan_install(request):
    return [{
        "operation_id": "flag-1", "layer": 1, "kind": "flag.set", "target": "flag",
        "precondition": {}, "desired": {"variant": request["desired"].get("variant", "none")},
        "inverse": None, "privilege": "seat", "owner": "owner-1", "provenance": {},
        "crash_contract": "write-ahead-inverse-durable", "side_effect_free": False,
    }]
'''

CID = "comp-l"
LEFTOVER = {"path": "/p", "owner": "o", "group": "g", "mode": "0750", "reason": "persistent, E34"}
GROUP_LEFTOVER = {"group": "g", "gid": "3001", "reason": "persistent, E34"}
BAD = ["nonstr-value", "bad-json", "non-dict", "missing-key", "nonstr-field", "group-nonstr-gid", "empty-dict",
       "empty-reason", "too-many-keys", "long-key", "long-value", "reserved-observed"]
GENERIC_OK = ["generic-other-keys", "generic-reason-only", "max-keys", "max-value"]
DETAIL = ["valid-detail", "valid-detail-long", "valid-detail-empty", "none-detail"]
OBSERVED = ["valid-obs-symlink", "valid-obs-missing", "valid-obs-not-a-dir", "valid-obs-unobservable",
            "valid-obs-rogue", "valid-obs-nonstr", "valid-group-obs-symlink", "none-obs-symlink"]
STANDARD_KEYS = {"event", "op_id"}  # plus whatever the Transcript stamps (checked as a subset below)


def _engine(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    H.write_contract(repo, CID, planner_src=PLANNER_SRC, privilege={"seat": ["flag.set"]}, legs={"install": "plan_install"},
                     desired_schema={"variant": {"enum": ["none", "valid", "valid-group", "valid@idle", "bad-json@idle", *BAD, *OBSERVED, *GENERIC_OK, *DETAIL], "default": "none"}})
    digest = H.write_handlers(repo, CID, HANDLERS_SRC)
    H.make_checkout(repo, [H.row(CID, digest)])
    return H.engine(tmp_path, repo)


def _halt(eng, variant):
    desired = {"variant": variant}
    plan = eng.plan("install", "system", CID, desired=desired)
    with pytest.raises(EngineRefusal) as info:
        eng.apply("install", "system", CID, plan_digest=plan.digest, desired=desired)
    assert info.value.code == "halted"
    return coordinator.read_claim(eng.backend.gates_root, "sim", CID)["run_id"]


def _events(eng, run_id):
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        return [e for e in (json.loads(line) for line in handle.read_transcript()) if isinstance(e, dict)]


def _flag(eng):
    return eng.backend.handler("flag.set").flag


def test_rollback_states_a_declared_leftover_in_the_transcript(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert rolled["op_id"] == "flag-1" and rolled["preimage_restored"] is False and rolled["leftover"] == LEFTOVER
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert done["leftovers"] == [{"op_id": "flag-1", **LEFTOVER}]
    assert _flag(eng) == "off"  # the inverse itself still ran


def test_a_rollback_with_no_leftover_emits_exactly_the_events_it_always_did(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "none")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert "leftover" not in rolled and "preimage_restored" not in rolled
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert "leftovers" not in done


@pytest.mark.parametrize("variant", BAD)
def test_malformed_leftover_fails_closed(tmp_path, variant):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    with pytest.raises(EngineRefusal, match="rollback-incomplete"):
        eng.rollback(run_id)
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.failed"]
    assert not [e for e in events if e["event"] == "op.rolled_back"]
    assert not [e for e in events if e["event"] == "rollback.complete"]
    assert _flag(eng) == "on"  # validated BEFORE actuation: the inverse never ran
    store, tup = eng._find_run(run_id)
    with store.open(tup) as handle:
        assert handle.read_record()["state"] == "ROLLBACK_INCOMPLETE"


def test_a_malformed_marker_on_an_op_still_at_its_preimage_is_skipped_not_failed(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "bad-json@idle")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.skipped"]
    assert not [e for e in events if e["event"] in ("op.rollback.failed", "op.rolled_back")]


def test_a_not_applied_op_does_not_claim_its_leftover(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid@idle")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    assert [e for e in events if e["event"] == "op.rollback.skipped"]
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert "leftovers" not in done


@pytest.mark.parametrize("variant, leftover", [("valid-group", GROUP_LEFTOVER)])
def test_each_declared_leftover_shape_is_stated(tmp_path, variant, leftover):
    """T-6842: the group shape is stated exactly like the owner_mode/dir one (an ACL has no shape: it is never a leftover)."""

    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == leftover
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert done["leftovers"] == [{"op_id": "flag-1", **leftover}]


# --- T-6850: a rollback-time observation qualifies the stated leftover (Recovery D15 ruling (a)) -------------------


@pytest.mark.parametrize("variant, observed", [("valid-obs-symlink", "symlink"), ("valid-obs-missing", "missing"),
                                               ("valid-obs-not-a-dir", "not-a-dir"),
                                               ("valid-obs-unobservable", "unobservable")])
def test_an_observation_from_the_inverse_is_stated_with_the_leftover(tmp_path, variant, observed):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    assert eng.rollback(run_id).state == "ROLLED_BACK"  # an observation never refuses
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert rolled["preimage_restored"] is False and rolled["leftover"] == {**LEFTOVER, "observed": observed}
    [done] = [e for e in events if e["event"] == "rollback.complete"]
    assert done["leftovers"] == [{"op_id": "flag-1", **LEFTOVER, "observed": observed}]


@pytest.mark.parametrize("variant", ["valid-obs-rogue", "valid-obs-nonstr"])
def test_an_out_of_set_observation_is_dropped_never_emitted(tmp_path, variant):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    events = _events(eng, run_id)
    [rolled] = [e for e in events if e["event"] == "op.rolled_back"]
    assert rolled["leftover"] == LEFTOVER  # no "observed" key at all
    assert "totally-fine" not in json.dumps(events)


def test_an_observation_without_a_marker_is_dropped(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "none-obs-symlink")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    [rolled] = [e for e in _events(eng, run_id) if e["event"] == "op.rolled_back"]
    assert "leftover" not in rolled and "observed" not in rolled


def test_the_group_shape_takes_no_observation(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid-group-obs-symlink")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    [rolled] = [e for e in _events(eng, run_id) if e["event"] == "op.rolled_back"]
    assert rolled["leftover"] == GROUP_LEFTOVER


# --- T-6841: the engine's leftover contract is generic; the component owns its exact shapes -----------------------


@pytest.mark.parametrize("variant", GENERIC_OK)
def test_any_generic_valid_leftover_is_stated_the_engine_does_not_know_the_keys(tmp_path, variant):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    [rolled] = [e for e in _events(eng, run_id) if e["event"] == "op.rolled_back"]
    assert rolled["preimage_restored"] is False and set(rolled["leftover"]) >= {"reason"}


# --- T-6841: the component's check.detail is copied opaquely, bounded, only when a leftover is stated -------------


def _rolled(eng, run_id):
    [rolled] = [e for e in _events(eng, run_id) if e["event"] == "op.rolled_back"]
    return rolled


def test_the_check_detail_is_copied_into_the_rolled_back_record(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid-detail")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert _rolled(eng, run_id)["rollback_detail"] == "observed owner=o group=g mode=0700"


def test_a_long_detail_is_truncated_with_a_marker_to_512(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "valid-detail-long")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    detail = _rolled(eng, run_id)["rollback_detail"]
    assert len(detail) == 512 and detail.endswith("[truncated]") and detail.startswith("d" * 100)


@pytest.mark.parametrize("variant", ["valid", "valid-detail-empty"])
def test_no_detail_or_an_empty_one_adds_no_key(tmp_path, variant):
    eng = _engine(tmp_path)
    run_id = _halt(eng, variant)
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    assert "rollback_detail" not in _rolled(eng, run_id)


def test_a_detail_without_a_stated_leftover_is_not_emitted(tmp_path):
    eng = _engine(tmp_path)
    run_id = _halt(eng, "none-detail")
    assert eng.rollback(run_id).state == "ROLLED_BACK"
    rolled = _rolled(eng, run_id)
    assert "leftover" not in rolled and "rollback_detail" not in rolled
