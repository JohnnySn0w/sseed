"""T-7712: an unreadable declared path refuses the PLAN with the typed ``observation-refused`` refusal (T-7693 review
LOW 1). Before, ``HostSubstratePort.get`` raised ``ObservationError`` out of ``Engine.plan`` and ``germinate plan`` died
with a traceback. It already failed closed (no plan, nothing actuated); this pins the error surface.

Engine-level (``eng.plan``) on FakeBackedPort over FakeHost, with a symlink at a declared path."""

from __future__ import annotations

import pytest

from tools.germinate.components.tests import test_host_substrate_component as C
from tools.germinate.components.tests import test_host_substrate_preexisting_observe as PO
from tools.germinate.engine import cli as engine_cli
from tools.germinate.cli import main
from tools.germinate.engine.backend import BackendRefused, ObservationRefused
from tools.germinate.engine.executor import EngineRefusal
from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import ports as P
from tools.germinate.planner_sandbox.admission import coordinator

SHARED = PO.SHARED


def _symlinked(tmp_path):
    eng, host = PO._engine(tmp_path, "owner", mode="750")
    host.files[SHARED] = {"type": "symbolic link", "owner": "root", "group": "root", "mode": "777", "acl": None}
    return eng, host


def test_plan_refuses_an_unreadable_declared_path_with_a_typed_refusal(tmp_path):
    eng, host = _symlinked(tmp_path)
    before = H.tree_snapshot(eng.backend.root)
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", "system", C.CID)
    assert info.value.code == "observation-refused"
    msg = info.value.message
    assert msg.startswith(f"{C.CID}: owner_mode:{SHARED}:") and "symbolic link" in msg  # component, subject, reason
    assert not [a for a in host.log if a[0] == P.SETFACL]  # nothing actuated
    assert H.tree_snapshot(eng.backend.root) == before  # no plan or run record written
    assert coordinator.read_claim(eng.backend.gates_root, "system", C.CID) is None  # no claim held
    with pytest.raises(EngineRefusal) as second:  # repeatable: nothing was left held, a retry refuses the same way
        eng.plan("install", "system", C.CID)
    assert second.value.code == "observation-refused"


def test_plan_refuses_when_the_snapshot_read_fails_too(tmp_path):
    eng, host = PO._engine(tmp_path, "owner", mode="750")

    class _BadSnapshot(PO._DumpPort):
        def snapshot(self):
            raise P.ObservationError("passwd: malformed entry 'x'")

    handler = eng.backend.handler("account.ensure")
    handler.port = _BadSnapshot(host, handler.port._manifest, {})
    with pytest.raises(EngineRefusal) as info:
        eng.plan("install", "system", C.CID)
    assert info.value.code == "observation-refused" and "malformed entry" in info.value.message


def test_the_bridge_error_is_both_an_engine_refusal_base_and_an_observation_error(tmp_path):
    eng, _host = _symlinked(tmp_path)
    with pytest.raises(P.ObservationError, match=rf"{SHARED}.*symbolic link") as info:
        eng.backend.handler("account.ensure").observe(C.CID, "system")
    assert isinstance(info.value, ObservationRefused) and isinstance(info.value, BackendRefused)


def test_verify_still_alarms_not_refuses_on_an_unreadable_path(tmp_path):
    eng, _host = _symlinked(tmp_path)
    result = eng._invariant_check(C.CID, "system")  # verify() reaches it once a run is SATISFIED
    assert result["ok"] is False  # could not ask: never a pass, never a refusal
    [row] = result["results"]
    assert row["status"] == "alarm" and "EngineRefusal" in row["detail"] and "observation-refused" in row["detail"]


def test_cli_plan_prints_the_typed_refusal_and_exits_1(tmp_path, monkeypatch, capsys):
    eng, _host = _symlinked(tmp_path)
    monkeypatch.setattr(engine_cli, "_engine", lambda args: eng)
    code = main(["plan", "install", "--system", C.CID, "--repo-root", str(tmp_path / "repo"),
                     "--simulated-host-root", str(tmp_path / "sim")])
    err = capsys.readouterr().err
    assert code == 1
    assert f"refused: observation-refused: {C.CID}: owner_mode:{SHARED}:" in err and "symbolic link" in err
    assert "Traceback" not in err


def test_the_apply_time_snapshot_read_gets_the_same_typed_refusal(tmp_path, monkeypatch):
    """``_observation_snapshot`` (apply/rollback of a handler with ``*_with_observation`` hooks) shares the choke point."""

    eng, _host = PO._engine(tmp_path, "owner", mode="750")

    def refuse(component, scope, kinds):
        raise ObservationRefused("owner_mode:/x: is a symbolic link; refused")

    monkeypatch.setattr(eng.backend, "observe", refuse)
    with pytest.raises(EngineRefusal) as info:
        eng._observation_snapshot(C.CID, "system", "owner_mode.set", "op-1")
    assert info.value.code == "observation-refused" and info.value.__cause__ is None


def test_an_observation_refusal_never_escapes_the_engine_as_a_backend_refused(tmp_path):
    """The wrapper CLIs (seat_child, kino_operator) catch ``BackendRefused`` broadly and relabel it; the engine's own
    typed refusal reaches them as an ``EngineRefusal`` (no ``backend-refused`` cause), so it keeps its code."""

    eng, _host = _symlinked(tmp_path)
    with pytest.raises(EngineRefusal) as info:  # a plan that wrongly succeeds, or leaks a BackendRefused, fails here
        eng.plan("install", "system", C.CID)
    assert info.value.code == "observation-refused"
    assert not isinstance(info.value, BackendRefused) and not isinstance(info.value.__cause__, BackendRefused)
