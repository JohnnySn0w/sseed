"""T-6011: owner_mode.set creates a MISSING declared directory (``install -d``), so a fresh
host converges /var/lib/codex-recovery-public through the germination engine.

The create reuses the already-ruled mailbox_dir.ensure ``install -d`` template (no new argv
template); an EXISTING directory still takes chown -h + chmod; a declared path is persistent
and is never deleted (put_argv refuses, the rollback is a guarded no-op). Everything runs over
the in-memory FakeHost; nothing touches the real filesystem.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate import helper as Hp
from tools.germinate.host_substrate import ports as P
from tools import host_broker_rehearsal_live as L
from tools.persona_installer import MutationRecord

from .test_host_port_observe import FakeBackedPort, FakeHost, _DIR, _MUTATORS, _row4_walk

PATH = "/var/lib/codex-recovery-public"
SUBJECT = f"owner_mode:{PATH}"
AFTER = {"owner": "root", "group": "pantheon-health", "mode": "2750"}
DOC = {
    "schema": F.MANIFEST_SCHEMA,
    "groups": {"pantheon-health": {"gid": 1013}},
    "accounts": {},
    "installer_roots": [PATH],
    "paths": {PATH: {"owner": "root", "group": "pantheon-health", "mode": "2750"}},
}
M = F.load_manifest(DOC)
INSTALL_D = [P.INSTALL, "-d", "-o", "root", "-g", "pantheon-health", "-m", "2750", PATH]


def _host():
    host = FakeHost({})
    for p in ("/var", "/var/lib"):
        host.files[p] = _DIR("root", "root", "755")
    return host


def _helper(host=None):
    host = host or _host()
    return host, Hp.RootHelper(FakeBackedPort(host, M, {}), M, Hp.BOOTSTRAP)


def _step(h):
    return h.admit("owner_mode.set", {"path": PATH}, Hp.ACTIVATE)


def test_put_argv_creates_a_missing_declared_dir_with_install_d():
    assert P.put_argv(SUBJECT, None, AFTER, M, {}) == [INSTALL_D]


def test_fake_host_converges_a_missing_dir_then_verifies():
    host, h = _helper()
    step = _step(h)
    mark = len(host.log)
    assert h.apply(step) is None
    mutators = [a for a in host.log[mark:] if a[0] in _MUTATORS]
    assert mutators == [tuple(INSTALL_D)]
    assert host.files[PATH] == {"type": "directory", "owner": "root", "group": "pantheon-health", "mode": "2750", "acl": None}
    assert h.verify(step).ok
    assert h.port.get(SUBJECT) == AFTER
    # converged: the planner's own no-op check (current == after) means a re-plan emits nothing
    assert h.verify(step).ok and h.port.get(SUBJECT) == step.resolved.after


def test_create_argv_is_the_ruled_mailbox_install_d_template():
    before = [tuple(t.tokens) for t in L.ruled_templates()]
    r = F.Resolved("owner_mode.set", SUBJECT, AFTER, {})
    create = P.apply_argv(r, create=True)
    mailbox = P.apply_argv(F.Resolved("mailbox_dir.ensure", f"dir:{PATH}", AFTER, {}))
    assert create == mailbox == [INSTALL_D]
    assert [tuple(t.tokens) for t in L.ruled_templates()] == before  # no new template
    assert P.apply_argv(r) == [[P.CHOWN, "-h", "root:pantheon-health", PATH], [P.CHMOD, "02750", PATH]]
    with pytest.raises(ValueError):
        P.apply_argv(F.Resolved("acl.converge", f"acl:{PATH}", {"entries": ["user::rwx"]}, {}), create=True)


@pytest.mark.parametrize("drift", [{"mode": "0700"}, {"owner": "bob"}, {"group": "root"}], ids=["mode", "owner", "group"])
def test_existing_dir_drift_is_corrected_with_chown_chmod_not_install(drift):
    current = {**AFTER, **drift}
    argvs = P.put_argv(SUBJECT, current, AFTER, M, {})
    assert argvs == [[P.CHOWN, "-h", "root:pantheon-health", PATH], [P.CHMOD, "02750", PATH]]
    assert not any(a[0] == P.INSTALL for a in argvs)


def _symlink(host):
    host.files[PATH] = {"type": "symbolic link", "owner": "root", "group": "root", "mode": "777", "acl": None}


_LIB = "/var/lib"
_REFUSALS = [
    ("subject-symlink", _symlink, Hp.SymlinkSubjectRefused),
    ("ancestor-symlink", lambda h: h.files.__setitem__(_LIB, {"type": "symbolic link", "owner": "root", "group": "root", "mode": "777", "acl": None}), Hp.AncestorRefused),
    ("ancestor-absent", lambda h: h.files.pop(_LIB), Hp.AncestorRefused),
    ("ancestor-g+w", lambda h: h.files.__setitem__(_LIB, _DIR("root", "root", "775")), Hp.AncestorRefused),
    ("ancestor-o+w", lambda h: h.files.__setitem__(_LIB, _DIR("root", "root", "757")), Hp.AncestorRefused),
    ("ancestor-not-root", lambda h: h.files.__setitem__(_LIB, _DIR("bob", "root", "755")), Hp.AncestorRefused),
]


@pytest.mark.parametrize("mutate, exc", [(m, e) for _i, m, e in _REFUSALS], ids=[i for i, _m, _e in _REFUSALS])
def test_refusals_precede_every_mutating_argv_including_create(mutate, exc):
    host, h = _helper()
    mutate(host)
    pre_existing = PATH in host.files
    step = _step(h)
    mark = len(host.log)
    with pytest.raises(exc):
        h.apply(step)
    emitted = host.log[mark:]
    assert not {a[0] for a in emitted} & _MUTATORS
    assert set(emitted) <= _row4_walk(PATH)
    if not pre_existing:
        assert PATH not in host.files


def test_install_d_can_never_create_a_parent():
    host, h = _helper()
    del host.files[_LIB]
    mark = len(host.log)
    with pytest.raises(Hp.AncestorRefused):
        h.apply(_step(h))
    assert not {a[0] for a in host.log[mark:]} & _MUTATORS
    assert _LIB not in host.files and PATH not in host.files


@pytest.mark.parametrize("current", [None, AFTER], ids=["absent", "present"])
def test_put_argv_refuses_to_remove_a_declared_path(current):
    with pytest.raises(P.ArgvGap, match="never deleted"):
        P.put_argv(SUBJECT, current, None, M, {})
    host, h = _helper()
    if current is not None:
        host.files[PATH] = _DIR("root", "pantheon-health", "2750")
    mark = len(host.log)
    with pytest.raises(P.ArgvGap, match="never deleted"):
        h.restore(_step(h), None)
    assert not {a[0] for a in host.log[mark:]} & {P.UNLINK, "rm", "rmdir"}
    assert (PATH in host.files) == (current is not None)  # nothing created or removed


# --- T-6805: the rollback of a create states its leftover; one rule over every port --------------------------

HANDLERS_PATH = Path(__file__).resolve().parents[2] / "components" / "host-substrate_handlers.py"


def _sim_helper():
    port = P.SimulatedSubstratePort()
    port.put(SUBJECT, AFTER)
    return port, Hp.RootHelper(port, M, Hp.BOOTSTRAP)


def _handlers_module():
    spec = importlib.util.spec_from_file_location("host_substrate_handlers_t6805", HANDLERS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _created_mutation():
    return MutationRecord("op-1", "owner_mode.set", SUBJECT, "o", True, {"snapshot": F.canonical(None)}, F.canonical(AFTER))


def test_sim_and_host_ports_give_the_same_rollback_outcome():
    expected = Hp.create_leftover(SUBJECT, AFTER)
    assert expected == {"path": PATH, **AFTER, "reason": "persistent, E34"}
    # tier 1: the RootHelper inverse is a guarded no-op returning None; the leftover's single source
    # is the intent-time leftover_for (recorded in the WAL inverse, stated by the engine)
    port, sim_h = _sim_helper()
    assert sim_h.rollback(SUBJECT, None, stated=True) is None
    assert port.get(SUBJECT) == AFTER  # not popped: nothing modelled as a deletion
    host, host_h = _helper()
    host.files[PATH] = _DIR("root", "pantheon-health", "2750")
    mark = len(host.log)
    assert host_h.rollback(SUBJECT, None, stated=True) is None
    assert not {a[0] for a in host.log[mark:]} & (_MUTATORS | {P.UNLINK, "rm", "rmdir"})
    assert host.files[PATH] == _DIR("root", "pantheon-health", "2750")
    assert host_h.port.get(SUBJECT) == AFTER
    assert sim_h.leftover_for(_step(sim_h)) == host_h.leftover_for(_step(host_h)) == expected
    # tier 2: the handler's rollback_mutation, port swapped
    mod = _handlers_module()
    sim = mod.HostSubstrateSim(manifest_doc=DOC)
    sim.port.put(SUBJECT, AFTER)
    sim.rollback_mutation(_created_mutation())
    assert sim.port.get(SUBJECT) == AFTER
    host2 = _host()
    host2.files[PATH] = _DIR("root", "pantheon-health", "2750")
    sim.port = FakeBackedPort(host2, M, {})
    mark = len(host2.log)
    sim.rollback_mutation(_created_mutation())
    assert not {a[0] for a in host2.log[mark:]} & (_MUTATORS | {P.UNLINK, "rm", "rmdir"})
    assert sim.port.get(SUBJECT) == AFTER


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
def test_rollback_of_a_create_converges_after_the_path_left_the_manifest(port_kind):
    """The inverse must not re-admit the subject: a path that left the manifest between the create
    and the rollback would otherwise raise PreflightRefused on every retry (a permanent wedge)."""

    doc = {**DOC, "installer_roots": [], "paths": {}}
    m2 = F.load_manifest(doc)
    if port_kind == "sim":
        port = P.SimulatedSubstratePort()
        port.put(SUBJECT, AFTER)
        h = Hp.RootHelper(port, m2, Hp.BOOTSTRAP)
        host = None
    else:
        host = _host()
        host.files[PATH] = _DIR("root", "pantheon-health", "2750")
        port = FakeBackedPort(host, m2, {})
        h = Hp.RootHelper(port, m2, Hp.BOOTSTRAP)
    mark = len(host.log) if host else 0
    assert h.rollback(SUBJECT, None, stated=True) is None
    if host:
        assert not {a[0] for a in host.log[mark:]} & (_MUTATORS | {P.UNLINK, "rm", "rmdir"})
        assert host.files[PATH] == _DIR("root", "pantheon-health", "2750")
    else:
        # (the fake port's own get() refuses a subject the manifest no longer names, so only the
        # simulated port can read it back; the fake tier asserts on the host tree above)
        assert port.get(SUBJECT) == AFTER


def test_handler_rollback_of_a_create_converges_after_the_path_left_the_manifest():
    mod = _handlers_module()
    sim = mod.HostSubstrateSim(manifest_doc={**DOC, "installer_roots": [], "paths": {}})
    sim.port.put(SUBJECT, AFTER)
    sim.rollback_mutation(_created_mutation())
    assert sim.port.get(SUBJECT) == AFTER


@pytest.mark.parametrize("port_kind", ["sim", "fake"])
def test_restore_of_none_refuses_on_every_port(port_kind):
    if port_kind == "sim":
        port, h = _sim_helper()
        read = lambda: port.get(SUBJECT)  # noqa: E731
    else:
        host, h = _helper()
        host.files[PATH] = _DIR("root", "pantheon-health", "2750")
        read = lambda: h.port.get(SUBJECT)  # noqa: E731
    with pytest.raises(P.ArgvGap, match="never deleted"):
        h.restore(_step(h), None)
    assert read() == AFTER
    with pytest.raises(P.ArgvGap, match="never deleted"):
        h.guarded_put(SUBJECT, None)
    assert read() == AFTER  # the simulated subject is NOT popped
