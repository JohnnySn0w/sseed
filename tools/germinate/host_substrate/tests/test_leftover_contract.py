"""T-6841: the engine's leftover contract is generic; the COMPONENT owns its exact shapes, and a created
dir / group / declared path that DRIFTED after apply still settles with its leftover.

* ``helper.validate_leftover`` accepts exactly the owner/dir shape and the group shape (every value a string,
  ``reason`` == ``LEFTOVER_REASON``, no engine-reserved ``observed`` key). It runs at intent time and again at
  rollback time (``can_rollback`` / ``rollback_mutation``), so a marker the engine's generic check lets through
  but that is not this component's shape fails closed before any inverse runs.
* A CREATE_NOOP kind (owner_mode, dir, group) with a None preimage and a valid marker whose subject is now at some
  OTHER value returns ``owned-drifted`` from ``can_rollback``: the inverse is a no-op, so the run settles; the
  engine states the leftover with ``observed="drifted"`` (path leftovers) and the component's detail (the observed
  owner/group/mode, or gid) as ``rollback_detail``. A correction, a markerless or malformed create, and an acl
  still refuse. Driven through the real handler functions on the Sim AND FakeBackedPort.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate import helper as Hp
from tools.germinate.host_substrate import ports as P
from tools.persona_installer import MutationRecord

from .test_create_leftover_families import (ACL, ACL_AFTER, ACL_SUBJECT, DELETERS, DIR_AFTER, DOC, FAMILIES, MBOX, M,
                                            OWNER_AFTER, SHARED, _handlers_module)
from .test_host_port_observe import FakeBackedPort, FakeHost, _DIR

OWNER_SUBJECT = f"owner_mode:{SHARED}"
OWNER_LEFTOVER = Hp.create_leftover(OWNER_SUBJECT, OWNER_AFTER)
GOOD = {"owner/dir": OWNER_LEFTOVER, "group": FAMILIES["group"]["leftover"], "dir": FAMILIES["dir"]["leftover"]}
R = Hp.LEFTOVER_REASON


@pytest.mark.parametrize("name", sorted(GOOD))
def test_validate_leftover_accepts_the_component_shapes(name):
    assert Hp.validate_leftover(F.canonical(GOOD[name])) == GOOD[name]


@pytest.mark.parametrize(
    "raw",
    [
        None, 7, "{not json", json.dumps(["a"]), json.dumps({}),
        json.dumps({"reason": R}),  # generic-valid, not a component shape
        json.dumps({"reason": R, "foo": "bar"}),
        json.dumps({**GOOD["group"], "path": "/p"}),  # cross-shape
        json.dumps({**OWNER_LEFTOVER, "x": "y"}),  # extra key
        json.dumps({k: v for k, v in OWNER_LEFTOVER.items() if k != "mode"}),  # missing key
        json.dumps({**OWNER_LEFTOVER, "mode": 750}),  # non-string value
        json.dumps({**GOOD["group"], "gid": 3001}),
        json.dumps({**OWNER_LEFTOVER, "reason": "something else"}),  # not this component's reason
        json.dumps({**OWNER_LEFTOVER, "observed": "symlink"}),  # the engine's reserved key
    ],
    ids=["none", "int", "bad-json", "list", "empty", "reason-only", "foreign-keys", "cross-shape", "extra-key",
         "missing-key", "nonstr-mode", "nonstr-gid", "wrong-reason", "observed-key"],
)
def test_validate_leftover_refuses_anything_else(raw):
    with pytest.raises(Hp.HelperRefusal, match="leftover"):
        Hp.validate_leftover(raw)


def test_a_bad_leftover_is_refused_at_intent_time(monkeypatch):
    handler = _handlers_module().HostSubstrateSim(manifest_doc=DOC)
    h = handler._helper()  # noqa: SLF001
    step = h.admit("owner_mode.set", {"path": SHARED}, Hp.ACTIVATE)
    handler._step = lambda op: (h, step)  # noqa: SLF001
    monkeypatch.setattr(Hp.RootHelper, "leftover_for", lambda self, st: {"reason": R, "foo": "bar"})
    with pytest.raises(Hp.HelperRefusal, match="leftover"):
        handler.rollback_intent(type("Op", (), {"operation_id": "op", "kind": "owner_mode.set", "owner": "o", "provenance": {}})())


def _handler(port_kind, kind, *, value):
    """A handler whose port holds ``value`` for the created subject (None = nothing modelled)."""

    handler = _handlers_module().HostSubstrateSim(manifest_doc=DOC)
    if port_kind == "sim":
        if value is not None:
            handler.port.put(_subject(kind), value)
        return handler, None
    host = FakeHost({})
    if kind == "owner_mode":
        host.files[SHARED] = _DIR(value["owner"], value["group"], value["mode"].lstrip("0") or "0")
    elif kind == "dir":
        host.files[MBOX] = _DIR(value["owner"], value["group"], value["mode"])
    else:
        host.groups["pmail"] = {"gid": value["gid"], "members": []}
    handler.port = FakeBackedPort(host, M, {})
    return handler, host


def _subject(kind):
    return {"owner_mode": OWNER_SUBJECT, "dir": FAMILIES["dir"]["subject"], "group": FAMILIES["group"]["subject"]}[kind]


def _after(kind):
    return {"owner_mode": OWNER_AFTER, "dir": DIR_AFTER, "group": {"gid": 3001}}[kind]


def _leftover(kind):
    return {"owner_mode": OWNER_LEFTOVER, "dir": FAMILIES["dir"]["leftover"], "group": FAMILIES["group"]["leftover"]}[kind]


def _mutation(kind, *, marker="valid", snapshot=None):
    before = {"snapshot": F.canonical(snapshot)}
    if marker == "valid":
        before["leftover"] = F.canonical(_leftover(kind))
    elif marker is not None:
        before["leftover"] = marker
    family = {"owner_mode": "owner_mode.set", "dir": "mailbox_dir.ensure", "group": "group.ensure"}[kind]
    return MutationRecord("op-1", family, _subject(kind), "o", True, before, F.canonical(_after(kind)))


DRIFTED = {"owner_mode": {"owner": "root", "group": "pmail", "mode": "0700"},
           "dir": {"owner": "root", "group": "pmail", "mode": "0700"}, "group": {"gid": 3002}}
OBSERVED_TEXT = {"owner_mode": "owner=root group=pmail mode=0700", "dir": "owner=root group=pmail mode=0700",
                 "group": "gid=3002"}
KINDS = ["owner_mode", "dir", "group"]


def _drift_outcome(kind, port_kind):
    handler, host = _handler(port_kind, kind, value=DRIFTED[kind])
    mark = len(host.log) if host else 0
    check = handler.can_rollback(_mutation(kind))
    observed = handler.rollback_mutation(_mutation(kind))
    return {"check": (check.ok, check.classification, check.detail), "observed": observed,
            "state": handler.port.get(_subject(kind)),
            "deleters": sorted({a[0] for a in host.log[mark:]} & {P.UNLINK, "rm", "rmdir"}) if host else []}


@pytest.mark.parametrize("kind", KINDS)
def test_a_drifted_created_subject_settles_the_same_on_sim_and_fake(kind):
    sim, fake = _drift_outcome(kind, "sim"), _drift_outcome(kind, "fake")
    assert sim == fake
    ok, cls, detail = sim["check"]
    assert (ok, cls) == (True, "owned-drifted")
    assert OBSERVED_TEXT[kind] in detail  # the observed owner/group/mode (or gid) is in the audit detail
    assert "declared" in detail and sim["observed"] == "drifted"
    assert sim["state"] == DRIFTED[kind] and sim["deleters"] == []  # nothing was changed or deleted


def test_the_declared_values_are_in_the_detail_too():
    detail = _drift_outcome("owner_mode", "sim")["check"][2]
    assert "owner=root group=pmail mode=0750" in detail and OWNER_SUBJECT in detail


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
@pytest.mark.parametrize("kind", KINDS)
def test_drift_still_refuses_for_a_markerless_or_malformed_create(kind, port_kind):
    handler, _host = _handler(port_kind, kind, value=DRIFTED[kind])
    assert handler.can_rollback(_mutation(kind, marker=None)).classification == "drifted"
    bad = handler.can_rollback(_mutation(kind, marker=json.dumps({"reason": R, "foo": "bar"})))
    assert (bad.ok, bad.classification) == (False, "refused")


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
@pytest.mark.parametrize("kind", KINDS)
def test_drift_still_refuses_for_a_correction_non_none_preimage(kind, port_kind):
    handler, _host = _handler(port_kind, kind, value=DRIFTED[kind])
    other = {"owner_mode": {**OWNER_AFTER, "mode": "0640"}, "dir": {**DIR_AFTER, "mode": "0640"}, "group": {"gid": 3003}}[kind]
    check = handler.can_rollback(_mutation(kind, snapshot=other))  # a marker on a correction is ignored: still refused
    assert (check.ok, check.classification) == (False, "drifted")


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
def test_drift_still_refuses_for_an_acl(port_kind):
    handler = _handlers_module().HostSubstrateSim(manifest_doc=DOC)
    if port_kind == "sim":
        handler.port.put(ACL_SUBJECT, {"entries": ["user::rwx"]})
    else:
        host = FakeHost({})
        host.files[SHARED] = {**_DIR("root", "pmail", "750"), "acl": ["user::rwx", "group::r-x", "other::---"]}
        handler.port = FakeBackedPort(host, M, {})
    mutation = MutationRecord("op-1", "acl.converge", ACL_SUBJECT, "o", True,
                              {"snapshot": F.canonical(None), "leftover": F.canonical(OWNER_LEFTOVER)}, F.canonical(ACL_AFTER))
    assert handler.can_rollback(mutation).classification in ("drifted", "refused")
    assert not handler.can_rollback(mutation).ok


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_subject_at_its_declared_value_or_gone_is_unchanged(kind, port_kind):
    owned, _h = _handler(port_kind, kind, value=_after(kind))
    assert owned.can_rollback(_mutation(kind)).classification == "owned"
    assert owned.rollback_mutation(_mutation(kind)) in (None,)  # not drifted: no observation
    gone, _h = _handler("sim", kind, value=None)  # nothing modelled: still at its (None) preimage
    if kind != "owner_mode":  # the Sim default for owner_mode is None as well
        assert gone.can_rollback(_mutation(kind)).classification == "not-applied"


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_shape_invalid_marker_fails_closed_before_any_inverse(kind, port_kind, monkeypatch):
    handler, _host = _handler(port_kind, kind, value=_after(kind))
    bad = json.dumps({"reason": R, "foo": "bar"})  # generic-valid: the ENGINE would let it through
    calls = []
    monkeypatch.setattr(Hp.RootHelper, "rollback", lambda self, *a, **k: calls.append(a))
    check = handler.can_rollback(_mutation(kind, marker=bad))
    assert (check.ok, check.classification) == (False, "refused")
    with pytest.raises(Hp.HelperRefusal, match="leftover"):
        handler.rollback_mutation(_mutation(kind, marker=bad))
    assert calls == [] and handler.port.get(_subject(kind)) == _after(kind)
