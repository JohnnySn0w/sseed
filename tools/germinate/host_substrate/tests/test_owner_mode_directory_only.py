"""T-6806: owner_mode.set converges only a real DIRECTORY at a declared path.

A regular file (or any non-directory) there was chowned, chmodded and passed verify, and could
never reach ``install -d``. It is now refused on observe (``ObservationError``) and by the
RootHelper guard (``NotDirectorySubjectRefused``) in apply, verify and rollback, before any
mutating argv. A symlink keeps its own refusal; a directory and a missing path converge as before.
"""

from __future__ import annotations

import pytest

from tools._organ_lifecycle import CommandResult
from tools.germinate.host_substrate import helper as Hp
from tools.germinate.host_substrate import ports as P
from tools.germinate.host_substrate.tests.sandbox import port as sandbox_port

from .test_host_port_observe import _DIR, _MUTATORS, _row4_walk
from .test_owner_mode_create import AFTER, M, PATH, SUBJECT, _helper, _step, _symlink

_FILE = {"type": "regular file", "owner": "bob", "group": "bob", "mode": "644", "acl": None}
_OTHER = ["fifo", "socket", "block special file", "character special file"]


def test_parse_refuses_a_non_directory_owner_mode_subject():
    for ftype in ("regular file", "regular empty file", "symbolic link"):
        res = CommandResult(0, f"{ftype}:root:root:644\n", "")
        with pytest.raises(P.ObservationError, match="not a directory|symbolic link"):
            P.parse_observation(SUBJECT, [res])


def test_parse_still_accepts_a_directory():
    res = CommandResult(0, "directory:root:pantheon-health:2750\n", "")
    assert P.parse_observation(SUBJECT, [res]) == AFTER


@pytest.mark.parametrize("ftype", ["regular file", "regular empty file"])
def test_apply_refuses_a_non_directory_before_any_mutating_argv(ftype):
    host, h = _helper()
    host.files[PATH] = {**_FILE, "type": ftype}
    step = _step(h)
    mark = len(host.log)
    with pytest.raises(Hp.NotDirectorySubjectRefused):
        h.apply(step)
    assert not {a[0] for a in host.log[mark:]} & _MUTATORS
    assert host.files[PATH]["owner"] == "bob" and host.files[PATH]["mode"] == "644"  # untouched


@pytest.mark.parametrize("ftype", _OTHER)
def test_other_types_are_refused_fail_closed_by_the_type_allowlist(ftype):
    host, h = _helper()
    host.files[PATH] = {**_FILE, "type": ftype}
    mark = len(host.log)
    with pytest.raises(Hp.PreflightRefused, match="unrecognised file type"):
        h.apply(_step(h))
    assert not {a[0] for a in host.log[mark:]} & _MUTATORS


def test_verify_refuses_a_non_directory_even_when_owner_group_mode_match():
    host, h = _helper()
    host.files[PATH] = {**_FILE, "owner": "root", "group": "pantheon-health", "mode": "2750"}
    ev = h.verify(_step(h))
    assert not ev.ok and ev.data.get("code") == Hp.NotDirectorySubjectRefused.code


def test_restore_and_restoring_rollback_refuse_a_non_directory_but_the_noop_create_inverse_states_it():
    host, h = _helper()
    host.files[PATH] = dict(_FILE)
    step = _step(h)
    with pytest.raises(Hp.NotDirectorySubjectRefused):
        h.restore(step, AFTER)
    with pytest.raises(Hp.NotDirectorySubjectRefused):
        h.rollback(SUBJECT, AFTER, stated=False)  # a RESTORING inverse keeps the full guard
    # T-6850 (Recovery D15 ruling (a)): the no-op CREATE inverse writes nothing, so it states, never refuses
    assert h.rollback(SUBJECT, None, stated=True) == "not-a-dir"


def test_symlink_keeps_its_own_refusal_code():
    host, h = _helper()
    _symlink(host)
    with pytest.raises(Hp.SymlinkSubjectRefused):
        h.apply(_step(h))


def test_directory_still_converges_and_missing_still_creates():
    host, h = _helper()
    host.files[PATH] = _DIR("bob", "bob", "700")
    step = _step(h)
    h.apply(step)
    assert h.verify(step).ok
    host2, h2 = _helper()
    step2 = _step(h2)
    assert h2.apply(step2) is None and h2.verify(step2).ok
    assert host2.files[PATH]["type"] == "directory"


def test_simulated_port_verify_refuses_a_modelled_file():
    from tools.germinate.host_substrate.ports import SimulatedSubstratePort
    sim = SimulatedSubstratePort({"subjects": {SUBJECT: AFTER}, "path_types": {PATH: "regular file"}})
    h = Hp.RootHelper(sim, M, Hp.BOOTSTRAP)
    ev = h.verify(h.admit("owner_mode.set", {"path": PATH}, Hp.ACTIVATE))
    assert not ev.ok and ev.data.get("code") == Hp.NotDirectorySubjectRefused.code


def test_stage_phase_apply_then_verify_passes_for_a_correct_directory_on_the_fake_host():
    """T-6806 fix round B1: the staged-cutover leg (update plans every converge step STAGE) must
    not be typed against the live path; its subject carries the ``staged:`` prefix."""
    host, h = _helper()
    host.files[PATH] = _DIR("root", "pantheon-health", "2750")
    step = h.admit("owner_mode.set", {"path": PATH}, Hp.STAGE)
    assert step.subject.startswith(Hp.STAGED_PREFIX)
    h.apply(step)
    assert h.verify(step).ok


def test_stage_phase_apply_then_verify_passes_on_the_simulated_port():
    sim = P.SimulatedSubstratePort({"path_types": {PATH: "directory"}})
    h = Hp.RootHelper(sim, M, Hp.BOOTSTRAP)
    step = h.admit("owner_mode.set", {"path": PATH}, Hp.STAGE)
    h.apply(step)
    assert h.verify(step).ok


def test_activate_phase_still_types_the_real_path_on_verify():
    host, h = _helper()
    host.files[PATH] = _DIR("root", "pantheon-health", "2750")
    step = _step(h)
    assert not step.subject.startswith(Hp.STAGED_PREFIX)
    h.apply(step)
    typed = []
    orig = h.port.path_type
    h.port.path_type = lambda path: (typed.append(path), orig(path))[1]
    assert h.verify(step).ok
    assert typed == [PATH]


def test_sandbox_port_get_refuses_a_regular_file_with_the_host_parse():
    """Behavioural: the sandbox port's get is the exact host parse over its runner (a FakeHost
    stands in for the userns sandbox, so no sandbox is needed)."""
    host, _h = _helper()
    host.files[PATH] = dict(_FILE)
    port = object.__new__(sandbox_port.SandboxSubstratePort)
    port.runner, port.manifest, port.staged = host, M, {}
    with pytest.raises(P.ObservationError, match="not a directory"):
        port.get(SUBJECT)
    host.files[PATH] = _DIR("root", "pantheon-health", "2750")
    assert port.get(SUBJECT) == AFTER
