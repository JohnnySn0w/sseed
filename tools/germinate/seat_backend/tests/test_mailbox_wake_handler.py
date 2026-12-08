"""T-6743: the literal-dark SEAT-scope wake-unit handler (``LiveSeatWakeUnitHandler``), at injected tmp/fake boundaries.

It is served by the existing ``LiveSeatBackend`` (injected through ``live_handlers``), runs as the seat's
own uid, and serves only ``mailbox.wake-unit-install`` / ``mailbox.wake-unit-retire`` for ONE manifest
sole-wake persona. Nothing here touches a real unit, hub, account or systemd: the user manager is a
test-owned fake runner, the store is a tmp JSON file, and the hub path never exists.
"""

from __future__ import annotations

import ast
import dataclasses
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.germinate.engine import privilege
from tools.germinate.seat_backend.tests.gates_support import use_tmp_shared_gates
from tools.germinate.engine.components import load_repo_op_registry
from tools.germinate.engine.context import InvocationContext
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.germinate.seat_backend import backend as B
from tools.germinate.seat_backend import mailbox_handlers as MH
from tools.germinate.seat_backend import ports as PORTS
from tools.germinate.seat_backend.tests.test_mailbox_handlers import StatefulWakeRunner, _ctx, _op, _store
from tools.persona_installer import MutationRecord, OperationFailed

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE = REPO_ROOT / "tools" / "germinate" / "seat_backend" / "mailbox_handlers.py"
INSTALL, RETIRE = "mailbox.wake-unit-install", "mailbox.wake-unit-retire"
HUB_KINDS = (
    "mailbox.maildir-provision", "mailbox.maildir-acl-converge", "mailbox.maildir-mode-repair",
    "mailbox.adopt-attest", "mailbox.attest-retire", "mailbox.hub-update",
)


class CountingStore:
    """Wraps the tmp store; counts reads and writes so read-only claims are checkable."""

    def __init__(self, inner):
        self.inner, self.reads, self.writes = inner, 0, 0

    def load(self):
        self.reads += 1
        return self.inner.load()

    def save(self, value):
        self.writes += 1
        self.inner.save(value)


def _world(tmp_path, *, enabled=False, maildir=True, managed=False):
    """A seat-uid process (current account == the seat's account) bound to ONE sole-wake persona."""

    base, bindings = _ctx(tmp_path)
    seats = [b for b in bindings if b.account != base.hub_owner and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", b.account)]
    seat, other = seats[0], seats[1]
    ctx = dataclasses.replace(base, wake_timer_personas=frozenset({seat.persona, other.persona}))
    inner = _store(tmp_path)
    seeded = inner.load()
    if maildir:
        seeded["installed"] = [f"maildir:{seat.persona}"]
    if managed:
        seeded["managed_wake"] = [seat.persona]
        seeded["installed"] = sorted(set(seeded["installed"]) | {f"wake-unit:{seat.persona}"})
    inner.save(seeded)
    store = CountingStore(inner)
    runner = StatefulWakeRunner(seat.persona, enabled=enabled)
    core = MH._MailboxLifecycleCore(ctx, (seat,), runner=runner, host_identity=object(), store=store,
                                    current_account=seat.account, home=tmp_path / "seat-home")
    handler = MH.LiveSeatWakeUnitHandler(core)
    state_root = tmp_path / "state"
    state_root.mkdir()
    identity = B.SeatIdentity("seat-under-test", seat.account, 1009, state_root)
    registry = load_repo_op_registry(REPO_ROOT)
    backend = B._SeatBackendCore(identity, object(), op_registry=registry, handlers=(handler,))
    return SimpleNamespace(ctx=ctx, seat=seat, other=other, bindings=bindings, store=store, runner=runner,
                           core=core, handler=handler, identity=identity, registry=registry, backend=backend,
                           tmp=tmp_path)


def _install(w, **kw):
    value = _op(INSTALL, w.seat.persona, w.seat.account, **kw)
    return SimpleNamespace(**{**vars(value), "privilege": "unprivileged"})


def _retire(w, **kw):
    kw.setdefault("gate", "mailbox-retire")
    kw.setdefault("desired", {"persona": w.seat.persona, "enabled": "false"})
    value = _op(RETIRE, w.seat.persona, w.seat.account, **kw)
    return SimpleNamespace(**{**vars(value), "privilege": "unprivileged"})


def _mutation(op, **over):
    fields = dict(operation_id=op.operation_id, kind=op.kind, target=op.target, owner=op.owner, changed=True,
                  before={}, after_fingerprint="x")
    fields.update(over)
    return MutationRecord(**fields)


def _untouched(w):
    """No command was run and nothing was written: the refusal came BEFORE any effect."""

    assert w.runner.calls == [], w.runner.calls
    assert w.store.writes == 0


def _refused_everywhere(w, op):
    assert w.backend.preflight(op).ok is False
    for verb in (w.backend.execute, w.backend.verify_operation, w.backend.rollback_intent):
        with pytest.raises(OperationFailed, match="refused"):
            verb(op)
    _untouched(w)


# --- construction: one binding, the seat's own uid, a sole-wake persona ------------------------------------


def test_handler_serves_exactly_the_two_wake_kinds_and_the_backend_routes_nothing_else(tmp_path):
    w = _world(tmp_path)
    assert w.handler.kinds == frozenset({INSTALL, RETIRE}) == MH.WAKE_SEAT_KINDS
    assert w.handler.tier == B.HANDLER_TIER and w.handler.name == "mailbox-organ"
    assert w.backend.handles(INSTALL) and w.backend.handles(RETIRE)
    for kind in HUB_KINDS:
        assert not w.backend.handles(kind), kind
    assert w.backend.bound_account == w.seat.account and w.backend.privilege_ceiling == frozenset({"none", "seat"})


def test_construction_refuses_a_core_that_is_not_exactly_one_seat_binding_on_its_own_uid(tmp_path):
    w = _world(tmp_path)
    common = dict(runner=w.runner, host_identity=object(), store=w.store, home=tmp_path)

    def core(bindings, account, ctx=w.ctx):
        return MH._MailboxLifecycleCore(ctx, bindings, current_account=account, **common)

    for bad in (core((), w.seat.account),  # unbound: no binding at all
                core((w.seat, w.other), w.seat.account),  # two seats
                core((w.seat,), w.ctx.hub_owner),  # the hub owner's uid
                core((w.seat,), w.other.account),  # another seat's uid
                core((w.seat,), "someone-else")):  # wrong uid
        with pytest.raises(MH.MailboxLifecycleRefused):
            MH.LiveSeatWakeUnitHandler(bad)
    not_wake = dataclasses.replace(w.ctx, wake_timer_personas=frozenset({w.other.persona}))
    with pytest.raises(MH.MailboxLifecycleRefused, match="sole-wake"):
        MH.LiveSeatWakeUnitHandler(core((w.seat,), w.seat.account, not_wake))
    hub_bound = dataclasses.replace(w.ctx, hub_owner=w.seat.account)
    with pytest.raises(MH.MailboxLifecycleRefused, match="hub owner"):
        MH.LiveSeatWakeUnitHandler(core((w.seat,), w.seat.account, hub_bound))
    with pytest.raises(MH.MailboxLifecycleRefused):
        MH.LiveSeatWakeUnitHandler(object())
    assert w.runner.calls == []


def test_backend_refuses_a_second_handler_for_a_served_kind(tmp_path):
    w = _world(tmp_path)
    liar = SimpleNamespace(name="liar", tier=B.HANDLER_TIER, kinds=frozenset({"mailbox.maildir-provision", INSTALL}))
    with pytest.raises(B.SeatBackendRefused, match="already has a handler"):
        w.backend.register_handler(liar)


# --- the dark pins ----------------------------------------------------------------------------------------------


def test_pins_stay_false_and_the_factory_refuses_before_any_io(monkeypatch):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    pins = [n for n in tree.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "MAILBOX_EFFECTS_ENABLED"]
    assert len(pins) == 1 and pins[0].value.value is False
    assert set(PORTS.LIVE_ACTUATION_ENABLED.values()) == {False}
    touched = []
    monkeypatch.setattr(MH.MO, "load_mailbox_context", lambda *a, **k: touched.append("context"))
    monkeypatch.setattr(MH.LEGACY, "load_context", lambda *a, **k: touched.append("load_context"))
    monkeypatch.setattr(MH.MO, "_current_account", lambda: touched.append("account"))
    monkeypatch.setattr(MH, "_MailboxLifecycleCore", lambda *a, **k: touched.append("core"))
    store = SimpleNamespace(load=lambda: touched.append("store"), save=lambda _v: touched.append("save"))
    runner = SimpleNamespace(run=lambda _argv: touched.append("runner"))
    with pytest.raises(MH.LiveMailboxDisabled, match="literal dark pin"):
        MH.live_seat_wake_handler("artisan", REPO_ROOT / "instance.yaml", REPO_ROOT, runner=runner,
                                  host_identity=object(), store=store)
    assert touched == []
    factory = B.live_seat_factory("artisan", runner, ())
    with pytest.raises(Exception, match="disabled"):
        factory(SimpleNamespace(digest="x"), ())
    assert touched == []


def test_the_handler_is_wired_nowhere_in_production_source():
    """Code references only (a docstring may name it): no production module imports or calls it."""

    names = {"LiveSeatWakeUnitHandler", "live_seat_wake_handler"}
    users = []
    for path in (REPO_ROOT / "tools").rglob("*.py"):
        if "/tests/" in str(path) or path.name.startswith("test_") or path == SOURCE:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(name in text for name in names):
            continue
        for node in ast.walk(ast.parse(text)):
            hit = (isinstance(node, ast.Name) and node.id in names) or (isinstance(node, ast.Attribute) and node.attr in names) \
                or (isinstance(node, ast.alias) and node.name in names)
            if hit:
                users.append(str(path.relative_to(REPO_ROOT)))
                break
    assert users == [], users


# --- observation: narrow and read-only ----------------------------------------------------------------------------


def test_observe_reads_the_seats_own_unit_and_the_store_only(tmp_path):
    w = _world(tmp_path, enabled=True, managed=True)
    observed = w.backend.observe("mailbox-wake", f"seat-{w.seat.account}", frozenset({INSTALL}))
    assert list(observed) == ["mailbox-organ"]
    obs = observed["mailbox-organ"]
    assert obs["context"]["personas"] == {w.seat.persona: {"account": w.seat.account, "wake": "sole"}}
    assert obs["maildirs"] == {w.seat.persona: {"present": True}}
    assert obs["units"] == {w.seat.persona: {"file": True, "managed": True, "enabled": True}}
    unit = f"{MH.MO.WAKE_UNIT_STEM}@{w.seat.persona}.timer"
    assert w.runner.calls == [("systemctl", "--user", "is-enabled", unit)]  # no getfacl, no hub read, no mutation
    assert w.store.writes == 0 and not w.ctx.mailbox_hub.exists()


def test_observe_reports_an_unprovisioned_maildir_and_a_disabled_unit(tmp_path):
    w = _world(tmp_path, maildir=False)
    obs = w.backend.observe("mailbox-wake", f"seat-{w.seat.account}", frozenset({INSTALL}))["mailbox-organ"]
    assert obs["maildirs"] == {w.seat.persona: {"present": False}}
    assert obs["units"][w.seat.persona]["enabled"] is False


def test_observe_refuses_another_component_scope_or_other_seat(tmp_path):
    w = _world(tmp_path)
    for component, scope in (("mailbox", f"seat-{w.seat.account}"), ("mailbox-wake", "system"),
                             ("mailbox-wake", f"seat-{w.other.account}")):
        with pytest.raises((B.SeatBackendRefused, MH.MailboxLifecycleRefused)):
            w.backend.observe(component, scope, frozenset({INSTALL}))
    with pytest.raises(MH.MailboxLifecycleRefused):
        w.handler.observe("mailbox", f"seat-{w.seat.account}")
    with pytest.raises(MH.MailboxLifecycleRefused):
        w.handler.observe("mailbox-wake", f"seat-{w.other.account}")
    assert w.runner.calls == []


# --- the happy path, through the backend ----------------------------------------------------------------------------


def test_install_then_retire_and_rollback_through_the_seat_backend(tmp_path):
    w = _world(tmp_path)
    op = _install(w)
    assert w.backend.preflight(op).ok
    mutation, evidence = w.backend.execute(op)
    assert mutation.changed and evidence.ok and w.runner.enabled is True
    assert w.store.inner.load()["managed_wake"] == [w.seat.persona]
    assert w.backend.verify_operation(op).ok
    assert w.backend.can_rollback(mutation).ok
    retire = _retire(w)
    r_mut, r_evidence = w.backend.execute(retire)
    assert r_mut.changed and r_evidence.ok and w.runner.enabled is False
    assert w.store.inner.load()["managed_wake"] == []
    assert w.backend.can_rollback(r_mut).ok
    w.backend.rollback_mutation(r_mut)  # re-enables
    assert w.runner.enabled is True
    assert all(call[0] == "systemctl" and call[1] == "--user" for call in w.runner.calls)  # never the hub, never root


# --- adversarial: wrong uid, other seat, ops not owned, traversal ---------------------------------------------------------


def test_other_seats_op_is_refused_before_any_command(tmp_path):
    w = _world(tmp_path)
    other_install = SimpleNamespace(**{**vars(_op(INSTALL, w.other.persona, w.other.account)), "privilege": "unprivileged"})
    _refused_everywhere(w, other_install)
    crossed_owner = SimpleNamespace(**{**vars(_install(w)), "owner": w.other.account})
    _refused_everywhere(w, crossed_owner)
    hub_owned = SimpleNamespace(**{**vars(_install(w)), "owner": w.ctx.hub_owner})
    _refused_everywhere(w, hub_owned)
    wrong_desired = _install(w, desired={"persona": w.other.persona, "enabled": "true"})
    _refused_everywhere(w, wrong_desired)
    for mutation in (_mutation(other_install), _mutation(crossed_owner), _mutation(hub_owned)):
        assert w.backend.can_rollback(mutation).ok is False
        with pytest.raises(OperationFailed, match="refused"):
            w.backend.rollback_mutation(mutation)
    _untouched(w)


@pytest.mark.parametrize("kind", HUB_KINDS)
def test_ops_the_seat_does_not_own_are_refused_before_any_command(tmp_path, kind):
    w = _world(tmp_path)
    op = SimpleNamespace(**{**vars(_op(kind, w.seat.persona, w.seat.account)), "privilege": "unprivileged"})
    _refused_everywhere(w, op)
    hub = SimpleNamespace(**{**vars(op), "owner": w.ctx.hub_owner})
    _refused_everywhere(w, hub)
    with pytest.raises(OperationFailed, match="refused"):
        w.backend.rollback_mutation(_mutation(op))
    with pytest.raises(MH.MailboxLifecycleRefused):  # the handler itself, not just the backend's routing
        w.handler.execute(op)
    _untouched(w)


def test_non_seat_installer_privilege_and_unknown_kinds_are_refused(tmp_path):
    w = _world(tmp_path)
    for label in ("privileged-helper", "operator-required", "root", ""):
        _refused_everywhere(w, SimpleNamespace(**{**vars(_install(w)), "privilege": label}))
    _refused_everywhere(w, SimpleNamespace(**{**vars(_install(w)), "kind": "mailbox.wake-unit-enable-all"}))
    _untouched(w)


@pytest.mark.parametrize("persona", ["../x", "../../etc/passwd", "a/b", "a b", "-x", "A", "x\nenable", "", "a;b", "a" * 80,
                                     "x@y", "%n", "..", "."])
def test_path_traversal_and_hostile_unit_names_never_reach_the_runner(tmp_path, persona):
    w = _world(tmp_path)
    for kind, gate in ((INSTALL, None), (RETIRE, "mailbox-retire")):
        op = SimpleNamespace(**{**vars(_op(kind, w.seat.persona, w.seat.account, gate=gate)),
                                "target": f"wake-unit:{persona}", "privilege": "unprivileged",
                                "desired": {"persona": persona, "enabled": "true"}})
        _refused_everywhere(w, op)
        with pytest.raises(MH.MailboxLifecycleRefused):
            w.handler.execute(op)
        mutation = _mutation(op)
        assert w.backend.can_rollback(mutation).ok is False
        with pytest.raises(OperationFailed, match="refused"):
            w.backend.rollback_mutation(mutation)
    for target in (f"wake-unit:{persona}", f"wake-unit:{w.seat.persona}:{persona}", "wake-unit", f"maildir:{w.seat.persona}",
                   f"wake-unit:{w.seat.persona}/../{persona}"):
        op = SimpleNamespace(**{**vars(_install(w)), "target": target})
        _refused_everywhere(w, op)
    _untouched(w)


def test_retire_without_its_gate_is_refused_and_never_runs_a_command(tmp_path):
    w = _world(tmp_path, enabled=True, managed=True)
    for gate in (None, "", "mailbox-hub-update", "some-other-gate"):
        op = _retire(w, gate=gate)
        assert w.backend.preflight(op).ok is False
        with pytest.raises(OperationFailed):
            w.backend.execute(op)
    assert [c for c in w.runner.calls if c[2] in {"disable", "enable"}] == []
    assert w.runner.enabled is True and w.store.writes == 0


def test_the_engine_privilege_check_and_backend_binding_hold_together(tmp_path):
    w = _world(tmp_path)
    ctx = InvocationContext()
    scope = f"seat-{w.seat.account}"
    mine = SimpleNamespace(operation_id="m", privilege="seat", owner=w.seat.account)
    other_owner = SimpleNamespace(operation_id="o", privilege="seat", owner=w.other.account)
    root_op = SimpleNamespace(operation_id="r", privilege="root", owner=w.seat.account)
    assert privilege.refusal(w.backend, ctx, scope, mine, "mailbox-wake") is None
    assert "bound" in privilege.refusal(w.backend, ctx, scope, other_owner, "mailbox-wake")
    assert "ceiling" in privilege.refusal(w.backend, ctx, scope, root_op, "mailbox-wake")
    assert "cannot actuate scope" in privilege.refusal(w.backend, ctx, f"seat-{w.other.account}", mine, "mailbox-wake")
    assert "system scope" in privilege.refusal(w.backend, ctx, "system", mine, "mailbox-wake")


# --- the planner -> backend seam through the real Engine --------------------------------------------------------------


def _engine(w, monkeypatch):
    boot_id = w.tmp / "boot_id"
    boot_id.write_text("boot-1\n", encoding="utf-8")
    marker = w.tmp / "run" / "postboot-complete.marker"
    monkeypatch.setattr(_marker, "BOOT_ID_PATH", boot_id)
    monkeypatch.setattr(_marker, "MARKER_PATH", marker)
    _marker.write_marker("boot-1", marker)
    real_standing = Engine._dependency_standing  # the ONLY stubbed seam: the mailbox system install is a hub-side run record
    monkeypatch.setattr(
        Engine, "_dependency_standing",
        lambda self, comp, scope, digest: ("ok", "") if comp == "mailbox" else real_standing(self, comp, scope, digest),
    )
    eng = Engine.from_checkout(None, repo_root=REPO_ROOT, backend_factory=lambda registry, _sim: B._SeatBackendCore(
        w.identity, object(), op_registry=registry, handlers=(w.handler,)))
    use_tmp_shared_gates(eng, w.tmp)  # T-6808: the shared gate tree, laid by the test
    return eng


def test_engine_plans_and_applies_the_seat_leg_through_the_seat_backend(tmp_path, monkeypatch):
    w = _world(tmp_path)
    eng = _engine(w, monkeypatch)
    scope = f"seat-{w.seat.account}"
    plan = eng.plan("configure", scope, "mailbox-wake")
    [op] = plan.node("mailbox-wake").operations
    assert (op.kind, op.target, op.owner) == (INSTALL, f"wake-unit:{w.seat.persona}", w.seat.account)
    [outcome] = eng.apply("configure", scope, "mailbox-wake", plan_digest=plan.digest)
    assert outcome.state == "SATISFIED" and w.runner.enabled is True
    assert eng.plan("configure", scope, "mailbox-wake").node("mailbox-wake").operations == ()
    assert (w.identity.state_root / "germinate" / "seat-state" / scope / "run-state").is_dir()


def test_engine_refuses_the_seat_leg_until_the_hub_maildir_is_provisioned(tmp_path, monkeypatch):
    w = _world(tmp_path, maildir=False)
    eng = _engine(w, monkeypatch)
    with pytest.raises(EngineRefusal) as caught:
        eng.plan("configure", f"seat-{w.seat.account}", "mailbox-wake")
    assert caught.value.code == "plan-refused" and "hub maildir not provisioned" in caught.value.message
    assert w.runner.enabled is False


def test_engine_refuses_other_scopes_on_this_backend(tmp_path, monkeypatch):
    w = _world(tmp_path)
    eng = _engine(w, monkeypatch)
    for scope in ("system", f"seat-{w.other.account}"):
        with pytest.raises(Exception):  # scope-refused (contract) or the backend's own scope refusal
            eng.plan("configure", scope, "mailbox-wake")
    assert [c for c in w.runner.calls if c[2] in {"enable", "disable"}] == []


# --- T-6743 rebound: crossed owner pinned on the handler itself ---------------------------------------------------


def test_handler_direct_owner_check_stands_on_its_own(tmp_path):
    """The backend refuses a crossed owner first; this pins the handler's own check (a backend bug must not widen it)."""

    w = _world(tmp_path)
    for owner in (w.other.account, w.ctx.hub_owner, ""):
        op = SimpleNamespace(**{**vars(_install(w)), "owner": owner})
        result = w.handler.preflight(op)
        assert result.ok is False and "owner" in result.detail
        for verb in (w.handler.execute, w.handler.verify_operation, w.handler.rollback_intent):
            with pytest.raises(MH.MailboxLifecycleRefused, match="owner"):
                verb(op)
        crossed = _mutation(op)
        assert w.handler.can_rollback(crossed).ok is False
        with pytest.raises(MH.MailboxLifecycleRefused, match="owner"):
            w.handler.rollback_mutation(crossed)
    _untouched(w)


# --- T-6743 rebound: a managed-but-disabled seat is not stranded ----------------------------------------------------------


class _Killed(BaseException):
    """A simulated process death (BaseException so no ``except Exception`` in the code under test absorbs it)."""


def _wake_planner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_mw_planner", REPO_ROOT / "tools/germinate/components/mailbox-wake.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _plan(w, leg):
    obs = w.backend.observe("mailbox-wake", f"seat-{w.seat.account}", frozenset({INSTALL}))
    ops = getattr(_wake_planner(), leg)({"scope": f"seat-{w.seat.account}", "observed": obs})
    return [SimpleNamespace(**{**d, "privilege": "unprivileged", "gate": d.get("gate")}) for d in ops]


def _die_on_next_save(w):
    real = w.store.inner.save

    def save(value):
        w.store.inner.save = real
        raise _Killed()

    w.store.inner.save = save


def test_kill_between_enable_and_save_in_install_then_replan_converges(tmp_path):
    w = _world(tmp_path)
    [op] = _plan(w, "plan_configure")
    _die_on_next_save(w)
    with pytest.raises(_Killed):
        w.backend.execute(op)
    assert w.runner.enabled is True and w.store.inner.load()["managed_wake"] == []  # effect done, durable save lost
    [again] = _plan(w, "plan_configure")  # {managed: False, enabled: True} -> install again, and it can verify
    mutation, evidence = w.backend.execute(again)
    assert evidence.ok and w.backend.verify_operation(again).ok
    assert w.store.inner.load()["managed_wake"] == [w.seat.persona]
    assert _plan(w, "plan_configure") == []


def test_kill_between_disable_and_save_in_retire_then_both_legs_converge(tmp_path):
    w = _world(tmp_path, enabled=True, managed=True)
    [retire] = _plan(w, "plan_remove")
    _die_on_next_save(w)
    with pytest.raises(_Killed):
        w.backend.execute(retire)
    assert w.runner.enabled is False and w.store.inner.load()["managed_wake"] == [w.seat.persona]  # the stranded state
    obs = w.backend.observe("mailbox-wake", f"seat-{w.seat.account}", frozenset({INSTALL}))["mailbox-organ"]
    assert obs["units"][w.seat.persona] == {"file": True, "managed": True, "enabled": False}
    # remove still plans (keyed on managed, not enabled) and retires
    [again] = _plan(w, "plan_remove")
    assert w.backend.execute(again)[1].ok and w.backend.verify_operation(again).ok
    assert w.store.inner.load()["managed_wake"] == [] and w.runner.enabled is False
    assert _plan(w, "plan_remove") == []


def test_managed_but_disabled_configure_reenables_and_verifies(tmp_path):
    w = _world(tmp_path, enabled=False, managed=True)  # out-of-band disable, or the stranded post-kill state
    [op] = _plan(w, "plan_configure")
    assert op.kind == INSTALL
    mutation, evidence = w.backend.execute(op)
    assert mutation.changed is True and evidence.ok  # never the "already managed" no-op
    assert w.runner.enabled is True
    assert w.backend.verify_operation(op).ok
    assert _plan(w, "plan_configure") == []
    assert w.backend.can_rollback(mutation).ok  # the receipt's postimage still holds


def test_managed_and_enabled_install_stays_a_no_op(tmp_path):
    w = _world(tmp_path, enabled=True, managed=True)
    assert _plan(w, "plan_configure") == []
    op = _install(w)
    mutation, evidence = w.backend.execute(op)
    assert mutation.changed is False and evidence.detail == "already managed"
    assert [c for c in w.runner.calls if c[2] in {"enable", "disable"}] == []


def test_managed_but_disabled_remove_retires(tmp_path):
    w = _world(tmp_path, enabled=False, managed=True)
    [op] = _plan(w, "plan_remove")
    assert op.kind == RETIRE
    assert w.backend.execute(op)[1].ok and w.backend.verify_operation(op).ok
    assert w.store.inner.load()["managed_wake"] == []


def test_engine_converges_a_stranded_managed_but_disabled_seat(tmp_path, monkeypatch):
    w = _world(tmp_path, enabled=False, managed=True)
    eng = _engine(w, monkeypatch)
    scope = f"seat-{w.seat.account}"
    plan = eng.plan("configure", scope, "mailbox-wake")
    [outcome] = eng.apply("configure", scope, "mailbox-wake", plan_digest=plan.digest)
    assert outcome.state == "SATISFIED" and w.runner.enabled is True
    assert eng.plan("configure", scope, "mailbox-wake").node("mailbox-wake").operations == ()
