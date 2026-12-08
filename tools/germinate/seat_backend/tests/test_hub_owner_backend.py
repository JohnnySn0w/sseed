"""T-6735: the literal-dark hub-owner mailbox backend (system scope), at injected tmp/fake boundaries.

Nothing here touches a live mailbox, a real hub or another account: roots are tmp_path, the
identity seams are fakes, and ``setfacl``/``getfacl`` run only over tmp directories.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import pwd
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import mailbox_onboard as MO
from tools._organ_lifecycle import CommandResult, SubprocessCommandRunner
from tools.germinate.components import mailbox as P
from tools.germinate.engine import privilege
from tools.germinate.engine.components import load_repo_op_registry
from tools.germinate.engine.context import InvocationContext
from tools.germinate.engine.executor import Engine, EngineRefusal
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.germinate.seat_backend import hub_owner_backend as HO
from tools.germinate.seat_backend import mailbox_handlers as MH
from tools.germinate.seat_backend import ports
from tools.germinate.seat_backend.tests.gates_support import use_tmp_shared_gates
from tools.germinate.seat_backend.tests.test_mailbox_handlers import _ctx, _op, _store
from tools.persona_installer import MutationRecord, OperationFailed

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE = REPO_ROOT / "tools" / "germinate" / "seat_backend" / "hub_owner_backend.py"
OWNER = pwd.getpwuid(os.geteuid()).pw_name
PROVISION, ACL = "mailbox.maildir-provision", "mailbox.maildir-acl-converge"


class Runner:
    """Real getfacl/setfacl over tmp dirs; a scripted systemctl; records every argv."""

    def __init__(self):
        self.calls = []
        self._real = SubprocessCommandRunner()

    def run(self, argv):
        call = tuple(argv)
        self.calls.append(call)
        if call[0] in ("getfacl", "/usr/bin/setfacl"):
            return self._real.run(argv)
        return CommandResult(1, "disabled\n", "")

    def acl_argvs(self):
        return [c for c in self.calls if c[0] == "/usr/bin/setfacl"]


class Spy:
    """Records every attribute call made on the wrapped object."""

    def __init__(self, inner):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "calls", [])

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if callable(value):
            def wrapped(*a, **k):
                self.calls.append(name)
                return value(*a, **k)
            return wrapped
        return value


def _world(tmp_path, *, others=("o1", "o2"), wake=False):
    """A hub-owner process (this uid, named OWNER) bound to ONE new seat; `others` already have boxes."""

    ctx, bindings = _ctx(tmp_path)
    ctx = dataclasses.replace(ctx, hub_owner=OWNER)
    seats = [b for b in bindings if b.account != OWNER]
    seat, rest = seats[0], seats[1:3]
    if wake:
        ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({seat.persona}))
    ctx.mailbox_hub.mkdir(exist_ok=True)
    for other in rest:  # pre-populated boxes of OTHER personas
        for sub in ("", "new", "tmp", "cur"):
            (ctx.mailbox_hub / other.persona / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(ctx.mailbox_hub / other.persona, 0o2770)
    home = tmp_path / "ho-home"
    state = home / ".local" / "state" / "pantheon"
    state.mkdir(parents=True)
    host = MO.FakeHostIdentity(
        users=[OWNER], groups=[ctx.mailbox_group],
        memberships={(a, ctx.mailbox_group): (True, "member") for a in (OWNER, seat.account)},
        members={ctx.mailbox_group: (OWNER, seat.account)},
    )
    identity = HO.resolve_hub_owner_identity(
        seat.persona,
        load_context=lambda: (ctx, bindings),
        binding=lambda p: {"account": seat.account} if p == seat.persona else {},
        pwnam=lambda a: SimpleNamespace(pw_uid=1001),
        getpwuid=lambda u: SimpleNamespace(pw_name=OWNER, pw_uid=u, pw_dir=str(home)),
    )
    runner = Runner()
    store = _store(tmp_path)
    registry = load_repo_op_registry(REPO_ROOT)
    core = MH._MailboxLifecycleCore(ctx, (identity.binding,), runner=runner, host_identity=host, store=store,
                                    current_account=OWNER, home=home)
    backend = HO._HubOwnerBackendCore(identity, core, op_registry=registry)
    return SimpleNamespace(ctx=ctx, bindings=bindings, seat=seat, others=rest, home=home, state=state, host=host,
                           identity=identity, runner=runner, store=store, registry=registry, backend=backend, core=core)


def _plan_ops(w):
    obs = w.backend.observe("mailbox", "system", frozenset(HO.ROUTED_KINDS))
    return [SimpleNamespace(**{**d, "privilege": "unprivileged"}) for d in P.plan_configure({"observed": obs})]


def _mutation(op):
    return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, {}, "x")


def _assert_refused_at_every_verb(backend, op, *, mutation_verbs=True):
    """Every op verb refuses; the two receipt verbs too, unless the op is wrong only in ``desired``
    (a receipt carries no desired state, so its target is all the backend can bind)."""

    assert backend.preflight(op).ok is False
    for verb in (backend.execute, backend.verify_operation, backend.rollback_intent):
        with pytest.raises(OperationFailed, match="refused"):
            verb(op)
    if not mutation_verbs:
        return
    assert backend.can_rollback(_mutation(op)).ok is False
    with pytest.raises(OperationFailed, match="refused"):
        backend.rollback_mutation(_mutation(op))


def _acl_op(w):
    """Provision the new seat's box, then return the one acl-converge op the planner emits."""

    prov = _plan_ops(w)
    assert [o.kind for o in prov] == [PROVISION]
    assert w.backend.execute(prov[0])[1].ok
    ops = _plan_ops(w)
    assert [o.kind for o in ops] == [ACL]
    return ops[0]


def _snapshot(paths):
    out = {}
    for path in paths:
        for p in (path, path / "new", path / "tmp", path / "cur"):
            st = p.lstat()
            out[str(p)] = (st.st_ino, stat.S_IMODE(st.st_mode), st.st_uid, st.st_mtime_ns)
    return out


# --- 1, 2: the dark pins ----------------------------------------------------------------------


def _tripwires(monkeypatch):
    touched = []
    monkeypatch.setattr(HO, "resolve_hub_owner_identity", lambda *a, **k: touched.append("resolve"))
    monkeypatch.setattr(HO.LEGACY, "load_context", lambda *a, **k: touched.append("load_context"))
    monkeypatch.setattr(MH, "_MailboxLifecycleCore", lambda *a, **k: touched.append("core"))
    store, runner, host = SimpleNamespace(), Spy(Runner()), Spy(MO.FakeHostIdentity())
    return touched, store, runner, host


def test_hub_owner_pin_is_literal_false_and_refuses_before_io(tmp_path, monkeypatch):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    pins = [n for n in tree.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "HUB_OWNER_PROVISION_ENABLED"]
    assert len(pins) == 1 and isinstance(pins[0].value, ast.Constant) and pins[0].value.value is False
    # structural: the gate is the constructor's FIRST statement, and it is the only production subclass
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LiveHubOwnerBackend")
    init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    first = init.body[0]
    assert isinstance(first, ast.If) and "HUB_OWNER_PROVISION_ENABLED" in ast.dump(first.test)
    subclasses = [n.name for n in tree.body if isinstance(n, ast.ClassDef)
                  and any(getattr(b, "id", None) == "_HubOwnerBackendCore" for b in n.bases)]
    assert subclasses == ["LiveHubOwnerBackend"]
    touched, store, runner, host = _tripwires(monkeypatch)
    registry = SimpleNamespace(digest="x")
    kwargs = dict(op_registry=registry, host_identity=host, store=store,
                  manifest_path=REPO_ROOT / "instance.yaml", repo_root=REPO_ROOT)
    with pytest.raises(HO.HubOwnerProvisionDisabled, match="disabled"):
        HO.LiveHubOwnerBackend("artisan", runner, **kwargs)
    factory = HO.live_hub_owner_factory("artisan", runner, host_identity=host, store=store,
                                        manifest_path=REPO_ROOT / "instance.yaml", repo_root=REPO_ROOT)
    with pytest.raises(HO.HubOwnerProvisionDisabled, match="disabled"):
        factory(registry, ())
    assert touched == [] and runner.calls == [] and host.calls == []


def test_mailbox_effects_pin_also_required(monkeypatch):
    touched, store, runner, host = _tripwires(monkeypatch)
    monkeypatch.setattr(HO, "HUB_OWNER_PROVISION_ENABLED", True)
    monkeypatch.setattr(MH, "MAILBOX_EFFECTS_ENABLED", False)
    with pytest.raises(HO.HubOwnerProvisionDisabled, match="MAILBOX_EFFECTS_ENABLED"):
        HO.LiveHubOwnerBackend("artisan", runner, op_registry=SimpleNamespace(digest="x"), host_identity=host,
                               store=store, manifest_path=REPO_ROOT / "instance.yaml", repo_root=REPO_ROOT)
    assert touched == [] and runner.calls == [] and host.calls == []


def test_gated_constructor_builds_one_seat_backend_only_when_both_pins_flipped(tmp_path, monkeypatch):
    w = _world(tmp_path)
    monkeypatch.setattr(HO, "HUB_OWNER_PROVISION_ENABLED", True)
    monkeypatch.setattr(MH, "MAILBOX_EFFECTS_ENABLED", True)
    monkeypatch.setattr(HO.LEGACY, "load_context", lambda *a, **k: (w.ctx, w.bindings))
    monkeypatch.setattr(HO, "resolve_hub_owner_identity", lambda persona, **k: w.identity)
    backend = HO.live_hub_owner_factory(
        w.seat.persona, w.runner, host_identity=w.host, store=w.store,
        manifest_path=REPO_ROOT / "instance.yaml", repo_root=REPO_ROOT)(w.registry, ())
    assert isinstance(backend, HO.LiveHubOwnerBackend)
    assert set(backend.core.bindings) == {w.seat.persona}
    assert backend.core.current_account == OWNER


# --- 3-6: identity and binding ------------------------------------------------------------------


def _resolve(w_seat, ctx, bindings, **over):
    seams = dict(
        load_context=lambda: (ctx, bindings),
        binding=lambda p: {"account": w_seat.account},
        pwnam=lambda a: SimpleNamespace(pw_uid=1001),
        getpwuid=lambda u: SimpleNamespace(pw_name=OWNER, pw_uid=u, pw_dir="/nonexistent-home"),
    )
    seams.update(over)
    return HO.resolve_hub_owner_identity(w_seat.persona, **seams)


def test_refuses_root_process(tmp_path):
    ctx, bindings = _ctx(tmp_path)
    touched = []
    with pytest.raises(HO.HubOwnerBackendRefused, match="never runs as root"):
        HO.resolve_hub_owner_identity("artisan", load_context=lambda: touched.append("ctx"),
                                      binding=lambda p: touched.append("binding"), euid=lambda: 0)
    assert touched == []


def test_refuses_process_not_hub_owner(tmp_path):
    w = _world(tmp_path)
    ctx = dataclasses.replace(w.ctx, hub_owner="the-real-hub-owner")
    with pytest.raises(HO.HubOwnerBackendRefused, match="the-real-hub-owner"):
        _resolve(w.seat, ctx, w.bindings)
    seat_proc = dict(getpwuid=lambda u: SimpleNamespace(pw_name=w.seat.account, pw_uid=u, pw_dir=str(w.home)))
    with pytest.raises(HO.HubOwnerBackendRefused, match="never setuid"):
        _resolve(w.seat, w.ctx, w.bindings, **seat_proc)


def test_refuses_non_instance_persona(tmp_path):
    w = _world(tmp_path)
    touched = []
    with pytest.raises(HO.HubOwnerBackendRefused, match="no instance.yaml account binding"):
        HO.resolve_hub_owner_identity(
            "not-a-seat", binding=lambda p: {},
            load_context=lambda: touched.append("ctx"),
            pwnam=lambda a: touched.append("pwnam"), state_root=lambda d: touched.append("root"),
        )
    assert touched == []
    other = dataclasses.replace(w.seat, persona="ghost")  # in instance.yaml but not in the manifest
    with pytest.raises(HO.HubOwnerBackendRefused, match="not manifest-bound"):
        _resolve(other, w.ctx, w.bindings)


@pytest.mark.parametrize("case", ["empty", "missing", "no-passwd", "uid-999", "uid-above-fleet", "hub-owner"])
def test_refuses_non_instance_or_system_account(tmp_path, case):
    w = _world(tmp_path)
    binding, pwnam, ctx = (lambda p: {"account": w.seat.account}), (lambda a: SimpleNamespace(pw_uid=1001)), w.ctx
    if case == "empty":
        binding = lambda p: {"account": ""}
    elif case == "missing":
        binding = lambda p: {}
    elif case == "no-passwd":
        def pwnam(a):
            raise KeyError(a)
    elif case == "uid-999":
        pwnam = lambda a: SimpleNamespace(pw_uid=999)
    elif case == "uid-above-fleet":
        pwnam = lambda a: SimpleNamespace(pw_uid=HO.MAX_FLEET_UID + 1)
    else:
        ctx = dataclasses.replace(w.ctx, hub_owner=w.seat.account)
    with pytest.raises(HO.HubOwnerBackendRefused):
        _resolve(w.seat, ctx, w.bindings, binding=binding, pwnam=pwnam)


def test_fleet_uid_bounds_match_the_component_pins():
    from tools.germinate.components import harness_manager_root as HR

    assert (HO.MIN_FLEET_UID, HO.MAX_FLEET_UID) == (HR.MIN_FLEET_UID, HR.MAX_FLEET_UID)


# --- 7, 8: scope, component and kind routing ------------------------------------------------------


def test_serves_only_system_scope_and_mailbox_component(tmp_path):
    w = _world(tmp_path)
    b = w.backend
    assert set(b.observe("mailbox", "system", frozenset(HO.ROUTED_KINDS))) == {P.HANDLER}
    for scope in ("seat-x", f"seat-{w.seat.account}"):
        with pytest.raises(HO.HubOwnerBackendRefused, match="serves only 'system'"):
            b.observe("mailbox", scope, frozenset(HO.ROUTED_KINDS))
        with pytest.raises(HO.HubOwnerBackendRefused):
            b.validate_scope(scope)
        with pytest.raises(HO.HubOwnerBackendRefused):
            b.ensure_run_state_root(scope)
        with pytest.raises(HO.HubOwnerBackendRefused):
            b.run_state_root(scope)
    with pytest.raises(HO.HubOwnerBackendRefused, match="serves only 'mailbox'"):
        b.observe("harness-manager", "system", frozenset(HO.ROUTED_KINDS))
    assert b.observe("mailbox", "system", frozenset({"mailbox.wake-unit-install"})) == {}


def test_routes_only_hub_owner_maildir_kinds(tmp_path):
    w = _world(tmp_path)
    spy = Spy(w.core)
    w.backend.core = spy
    assert {k for k in MH.LIVE_KINDS if w.backend.handles(k)} == {PROVISION, ACL}
    assert not w.backend.handles("repo.ff-update")
    for kind in sorted(MH.LIVE_KINDS - {PROVISION, ACL}) + ["unknown.kind"]:
        persona = w.seat.persona
        op = _op(kind, persona, OWNER)
        _assert_refused_at_every_verb(w.backend, op)
    assert spy.calls == []


def test_refuses_op_owner_not_hub_owner(tmp_path):
    w = _world(tmp_path)
    spy = Spy(w.core)
    w.backend.core = spy
    for kind in (PROVISION, ACL):
        op = _op(kind, w.seat.persona, w.seat.account)  # owned by the seat account
        op.target = ("maildir-acl:" if kind == ACL else "maildir:") + w.seat.persona
        _assert_refused_at_every_verb(w.backend, op)
    assert spy.calls == []


def test_refuses_op_with_non_seat_installer_privilege(tmp_path):
    w = _world(tmp_path)
    op = _op(PROVISION, w.seat.persona, OWNER)
    op.privilege = "root"
    assert w.backend.preflight(op).ok is False


# --- 9-13: one seat's box only -----------------------------------------------------------------------


def test_refuses_op_targeting_another_persona_box(tmp_path):
    w = _world(tmp_path)
    spy = Spy(w.core)
    w.backend.core = spy
    other = w.others[0].persona
    seat = w.seat.persona
    for kind, prefix in ((PROVISION, "maildir:"), (ACL, "maildir-acl:")):
        hostile = _op(kind, other, OWNER)
        hostile.target = prefix + other
        mismatch_desired = _op(kind, seat, OWNER)  # target is the seat's but desired names another box
        mismatch_desired.desired = {**mismatch_desired.desired, "persona": other}
        mismatch_target = _op(kind, seat, OWNER)  # desired is the seat's but the target is another box
        mismatch_target.target = prefix + other
        wrong_prefix = _op(kind, seat, OWNER)  # the other kind's target prefix
        wrong_prefix.target = ("maildir-acl:" if prefix == "maildir:" else "maildir:") + seat
        for op in (hostile, mismatch_target, wrong_prefix):
            _assert_refused_at_every_verb(w.backend, op)
        _assert_refused_at_every_verb(w.backend, mismatch_desired, mutation_verbs=False)
    assert spy.calls == []
    assert not any(other in " ".join(c) for c in w.runner.calls)


def test_provision_touches_only_named_seat_box(tmp_path):
    w = _world(tmp_path)
    before = _snapshot([w.ctx.mailbox_hub / o.persona for o in w.others])
    obs = w.backend.observe("mailbox", "system", frozenset(HO.ROUTED_KINDS))[P.HANDLER]
    assert set(obs["maildirs"]) == {w.seat.persona}
    (op,) = _plan_ops(w)
    assert op.kind == PROVISION and op.target == f"maildir:{w.seat.persona}"
    assert w.backend.preflight(op).ok
    assert w.backend.rollback_intent(op).changed
    mutation, evidence = w.backend.execute(op)
    assert evidence.ok and w.backend.verify_operation(op).ok
    assert w.backend.can_rollback(mutation).ok is False  # provision is non-deleting
    box = w.ctx.mailbox_hub / w.seat.persona
    assert all((box / sub).is_dir() for sub in MO.MAILBOX_SUBDIRS)
    assert _snapshot([w.ctx.mailbox_hub / o.persona for o in w.others]) == before
    assert not any(o.persona in " ".join(c) for o in w.others for c in w.runner.calls)
    assert sorted(p.name for p in w.ctx.mailbox_hub.iterdir()) == sorted([w.seat.persona] + [o.persona for o in w.others])


def test_acl_converge_never_widens(tmp_path):
    w = _world(tmp_path)
    op = _acl_op(w)
    exact = P._acl_entries(sorted(set(w.host.group_members(w.ctx.mailbox_group)) | {OWNER}), OWNER)
    assert op.desired["entries"] == exact
    members = json.loads(op.desired["members"])
    hostile_desired = {
        "extra-user": {"entries": exact + ",user:evil:rwx"},
        "group-rwx": {"entries": exact.replace("group::---", "group::rwx")},
        "other-readable": {"entries": exact.replace("other::---", "other::r--")},
        "members-altered": {"members": json.dumps(members + ["evil"], separators=(",", ":"))},
        "members-dropped": {"members": json.dumps(members[:-1], separators=(",", ":"))},
    }
    for name, change in hostile_desired.items():
        hostile = SimpleNamespace(**{**vars(op), "desired": {**op.desired, **change}})
        assert w.backend.preflight(hostile).ok is False, name
        with pytest.raises(OperationFailed):
            w.backend.execute(hostile)
    assert w.runner.acl_argvs() == []  # nothing reached setfacl
    mutation, evidence = w.backend.execute(op)
    assert evidence.ok and w.backend.verify_operation(op).ok
    applied = w.runner.acl_argvs()
    assert len(applied) == 3 and all(c[1:3] == ("--physical", "--set") and c[3] == exact for c in applied)
    assert {c[4] for c in applied} == {str(w.ctx.mailbox_hub / w.seat.persona / s) for s in ("", "new", "tmp")}
    raw, _ = w.core._acl_snapshot(w.seat.persona)
    assert MO.acl_is_exact(MO.parse_getfacl(raw), tuple(map(str, w.core._maildir_paths(w.seat.persona))),
                           sorted(set(members) | {OWNER}), OWNER)
    assert w.backend.can_rollback(mutation).ok


def test_t6836_sticky_maildir_rolls_back_like_main(tmp_path):
    # full drive over real getfacl/setfacl: the shared parser must add no sticky key, or can_rollback's dict
    # equality against the desired ACL state (which has none) raises "ACL path moved outside this op" on a sticky box
    w = _world(tmp_path)
    prov = _plan_ops(w)
    assert w.backend.execute(prov[0])[1].ok
    base = w.ctx.mailbox_hub / w.seat.persona
    for sub in ("", "new", "tmp", "cur"):
        os.chmod(base / sub if sub else base, 0o3770)  # setgid + sticky
    ops = _plan_ops(w)
    assert [o.kind for o in ops] == [ACL]  # real ACL drift (the new box has no named members yet)
    mutation, evidence = w.backend.execute(ops[0])
    assert evidence.ok
    raw, _ = w.core._acl_snapshot(w.seat.persona)
    assert "# flags: --t" in raw or "# flags: -st" in raw  # setfacl --set did not clear sticky
    assert w.backend.can_rollback(mutation).ok
    spec = MH._desired_acl_state(tuple(map(str, w.core._maildir_paths(w.seat.persona))),
                                 json.loads(ops[0].desired["members"]), OWNER)
    parsed = MO.parse_getfacl(raw)
    assert all("sticky" not in parsed[p] for p in spec)


def test_acl_plan_covers_only_named_seat_when_other_boxes_drift(tmp_path):
    w = _world(tmp_path)
    runner = SubprocessCommandRunner()
    for other in w.others:  # drifted (non-exact) ACLs on OTHER personas' boxes
        for sub in ("", "new", "tmp"):
            path = w.ctx.mailbox_hub / other.persona / sub
            assert runner.run(("/usr/bin/setfacl", "--physical", "--set", "user::rwx,group::---,mask::---,other::---", str(path))).returncode == 0
    drifted = _snapshot([w.ctx.mailbox_hub / o.persona for o in w.others])
    assert set(w.core.bindings) == {w.seat.persona} and set(w.backend.core.bindings) == {w.seat.persona}
    (prov,) = _plan_ops(w)
    assert prov.kind == PROVISION
    w.backend.execute(prov)
    ops = _plan_ops(w)
    assert {o.target for o in ops} <= {f"maildir-acl:{w.seat.persona}"} and len(ops) == 1
    assert all(w.seat.persona in " ".join(c) for c in w.runner.acl_argvs() + [c for c in w.runner.calls if c[0] == "getfacl"])
    assert _snapshot([w.ctx.mailbox_hub / o.persona for o in w.others]) == drifted


def test_wake_persona_system_plan_no_longer_carries_the_seat_leg(tmp_path, monkeypatch):
    """T-6743: the sole-wake unit moved to the mailbox-wake component (seat scope, the seat's own backend). The hub
    plan for a sole-wake seat now holds ONLY hub kinds, so this backend serves it whole instead of the executor
    refusing the plan; this backend still serves (and refuses) no wake kind."""

    w = _world(tmp_path, wake=True)
    plan = P.plan_configure({"observed": w.backend.observe("mailbox", "system", frozenset(HO.ROUTED_KINDS))})
    kinds = {d["kind"] for d in plan}
    assert kinds == {PROVISION}  # the planner no longer emits mailbox.wake-unit-install in the system scope
    assert not w.backend.handles("mailbox.wake-unit-install")  # and this backend would still not serve it
    wake = SimpleNamespace(**{**vars(_op("mailbox.wake-unit-install", w.seat.persona, w.seat.account)), "privilege": "unprivileged"})
    _assert_refused_at_every_verb(w.backend, wake)
    eng = _engine(w, tmp_path, monkeypatch)  # the engine accepts the whole plan now
    hub_plan = eng.plan("configure", "system", "mailbox")
    assert [(o.kind, o.target) for o in hub_plan.node("mailbox").operations] == [(PROVISION, f"maildir:{w.seat.persona}")]
    assert not any(c[:3] == ("systemctl", "--user", "enable") for c in w.runner.calls)  # nothing wake-side ran


# --- 14: planner -> backend seam, through the real Engine ---------------------------------------------------


class _ShiftedOS:
    """standing_fs sees every fd owned by this uid as owned by uid+1: an unprivileged stand-in for 'written by root'."""

    def __init__(self, real, uid):
        self._real, self._uid = real, uid

    def __getattr__(self, name):
        return getattr(self._real, name)

    def fstat(self, fd):
        st = self._real.fstat(fd)
        uid = st.st_uid + 1 if st.st_uid == self._uid else st.st_uid
        return SimpleNamespace(st_mode=st.st_mode, st_nlink=st.st_nlink, st_uid=uid)


def _publish_root_host_substrate_standing(eng, tmp_path, monkeypatch):
    from tools.germinate.engine import standing as ST
    from tools.germinate.engine import standing_fs as SFS
    from tools.germinate.planner_sandbox.wal import canonical_json_bytes

    me, other = os.getuid(), os.getuid() + 1
    base = tmp_path / "var-lib"
    base.mkdir()
    os.chmod(base, 0o755)
    cfg = ST.StandingConfig(
        root=base / "standing",
        resolve=lambda comp, scope: ST.Writer(other, "root") if comp == "host-substrate" else None,
        walk_from=base, anchor_uid=other,
    )
    SFS.ensure_leaf(S_CFG(cfg, me), eng.instance, "system", "host-substrate", me)
    rows = eng._component_rows(eng._registry()[0])
    digest = eng._load_row_contract(rows["host-substrate"]).digest
    body = {
        "schema": ST.SCHEMA, "instance": eng.instance, "component": "host-substrate", "scope": "system", "standing": "ok",
        "detail": "", "install_run_id": "01HZZZZZZZZZZZZZZZZZZZZZZZ", "contract_digest": digest, "plan_sha256": "b" * 64,
        "record_state": "SATISFIED", "writer_uid": other, "writer_account": "root", "bound": {}, "published_at": "2026-12-01T00:00:00Z",
    }
    path = cfg.root / eng.instance / "system" / "host-substrate" / "standing.json"
    path.write_bytes(canonical_json_bytes(body))
    os.chmod(path, 0o644)
    monkeypatch.setattr(SFS, "os", _ShiftedOS(os, me))
    monkeypatch.setattr(ST, "STANDING_READ_ENABLED", True)
    eng.standing_config = cfg


def S_CFG(cfg, me):
    """The same tree as the writer lays it (anchor = this uid), for ensure_leaf only."""

    from tools.germinate.engine import standing as ST

    return ST.StandingConfig(root=cfg.root, resolve=cfg.resolve, walk_from=cfg.walk_from, anchor_uid=me)


def _engine(w, tmp_path, monkeypatch):
    """The real Engine over this backend (both pins flipped in-test only, postboot and boot id in tmp)."""

    boot_id = tmp_path / "boot_id"
    boot_id.write_text("boot-1\n", encoding="utf-8")
    marker = tmp_path / "run" / "postboot-complete.marker"
    monkeypatch.setattr(_marker, "BOOT_ID_PATH", boot_id)
    monkeypatch.setattr(_marker, "MARKER_PATH", marker)
    _marker.write_marker("boot-1", marker)
    monkeypatch.setattr(HO, "HUB_OWNER_PROVISION_ENABLED", True)
    monkeypatch.setattr(MH, "MAILBOX_EFFECTS_ENABLED", True)
    monkeypatch.setattr(HO.LEGACY, "load_context", lambda *a, **k: (w.ctx, w.bindings))
    monkeypatch.setattr(HO, "resolve_hub_owner_identity", lambda persona, **k: w.identity)
    factory = HO.live_hub_owner_factory(w.seat.persona, w.runner, host_identity=w.host, store=w.store,
                                        manifest_path=REPO_ROOT / "instance.yaml", repo_root=REPO_ROOT)
    # T-6738 (F5): NO stubbed engine seam. mailbox depends_on host-substrate, whose SATISFIED install is a root-written
    # record this leg cannot read; it reads root's PUBLISHED standing projection instead (a real tmp standing tree).
    eng = Engine.from_checkout(None, repo_root=REPO_ROOT, backend_factory=factory)
    _publish_root_host_substrate_standing(eng, tmp_path, monkeypatch)
    # T-6808: the shared gate tree, laid by the test. The standing helper shifts every SFS fstat uid by one (a stand-in for
    # root), and the gate chain check runs through SFS, so the stand-in anchor is this uid + 1 too.
    use_tmp_shared_gates(eng, tmp_path, anchor_uid=os.getuid() + 1)
    return eng


def test_hub_owner_without_the_published_standing_refuses_host_substrate_not_installed(tmp_path, monkeypatch):
    """T-6738: with no root-published projection the real engine refuses (what the stub used to hide)."""

    w = _world(tmp_path)
    eng = _engine(w, tmp_path, monkeypatch)
    from tools.germinate.engine import standing as ST

    (eng.standing_config.root / eng.instance / "system" / "host-substrate" / "standing.json").unlink()
    with pytest.raises(EngineRefusal) as info:
        eng.plan("configure", "system", "mailbox")
    assert info.value.code == "dependency-not-installed" and "host-substrate" in info.value.message
    assert ST.STANDING_READ_ENABLED is True  # (monkeypatched for this test only)


def test_planner_to_backend_seam_new_seat_provision_then_acl(tmp_path, monkeypatch):
    w = _world(tmp_path)
    eng = _engine(w, tmp_path, monkeypatch)
    assert isinstance(eng.backend, HO.LiveHubOwnerBackend)
    plan = eng.plan("configure", "system", "mailbox")
    assert [(o.kind, o.target) for o in plan.node('mailbox').operations] == [(PROVISION, f"maildir:{w.seat.persona}")]
    outcomes = eng.apply("configure", "system", "mailbox", plan_digest=plan.digest)
    assert [o.state for o in outcomes] == ["SATISFIED"]
    plan2 = eng.plan("configure", "system", "mailbox")
    assert [(o.kind, o.target) for o in plan2.node('mailbox').operations] == [(ACL, f"maildir-acl:{w.seat.persona}")]
    outcomes2 = eng.apply("configure", "system", "mailbox", plan_digest=plan2.digest)
    assert [o.state for o in outcomes2] == ["SATISFIED"]
    raw, _ = w.core._acl_snapshot(w.seat.persona)
    assert MO.acl_is_exact(MO.parse_getfacl(raw), tuple(map(str, w.core._maildir_paths(w.seat.persona))),
                           w.core._members(), OWNER)
    assert eng.plan("configure", "system", "mailbox").node("mailbox").operations == ()
    # the run-state is under the hub owner's own home, and nothing escaped the tmp roots
    assert (w.state / "germinate" / "run-state").is_dir()


# --- 15: the engine privilege check (central, T-6758) vs the backend's own restriction ----------------------------------------


def test_engine_privilege_check_admits_hub_owner_op_and_centrally_refuses_others(tmp_path):
    """T-6758: the owner restriction is the ENGINE's (C4/C7 via service_account), not only the backend's."""

    w = _world(tmp_path)
    b = w.backend
    assert b.bound_account is None and b.service_account == OWNER and b.privilege_ceiling == frozenset({"seat"})
    ctx = InvocationContext()
    mine = SimpleNamespace(operation_id="m", privilege="seat", owner=OWNER)
    seat_owned = SimpleNamespace(operation_id="s", privilege="seat", owner=w.seat.account)
    none_op = SimpleNamespace(operation_id="n", privilege="none", owner=OWNER)
    root_op = SimpleNamespace(operation_id="r", privilege="root", owner=OWNER)
    assert privilege.refusal(b, ctx, "system", mine, "mailbox") is None
    assert "service account" in privilege.refusal(b, ctx, "system", seat_owned, "mailbox")
    assert "service account" in privilege.refusal(b, ctx, f"seat-{w.seat.account}", mine, "mailbox")
    assert "ceiling" in privilege.refusal(b, ctx, "system", none_op, "mailbox")
    assert "ceiling" in privilege.refusal(b, ctx, "system", root_op, "mailbox")
    assert "bound" in privilege.refusal(SimpleNamespace(privilege_ceiling=b.privilege_ceiling, bound_account=OWNER),
                                        ctx, "system", mine, "mailbox")


def test_central_owner_refusal_holds_with_the_backend_local_check_disabled(tmp_path, monkeypatch):
    w = _world(tmp_path)
    monkeypatch.setattr(type(w.backend), "_refusal", lambda self, *a, **k: None)  # local owner check off
    seat_owned = SimpleNamespace(operation_id="s", privilege="seat", owner=w.seat.account)
    assert w.backend._refusal("x", w.seat.account, "t", None) is None  # the local check really is off
    why = privilege.refusal(w.backend, InvocationContext(), "system", seat_owned, "mailbox")
    assert why is not None and "service account" in why


def test_backend_local_owner_check_still_refuses_what_the_engine_would_admit(tmp_path):
    """Defense in depth: the backend's own refusal stands alone (engine check not involved)."""

    w = _world(tmp_path)
    _assert_refused_at_every_verb(w.backend, _op(PROVISION, w.seat.persona, w.seat.account))


# --- 16: the run-state root -----------------------------------------------------------------------------------


def test_run_state_root_contained_in_hub_owner_home(tmp_path):
    w = _world(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(HO.HubOwnerBackendRefused, match="outside the hub owner's home"):
        _resolve(w.seat, w.ctx, w.bindings,
                 getpwuid=lambda u: SimpleNamespace(pw_name=OWNER, pw_uid=u, pw_dir=str(w.home)),
                 state_root=lambda default: outside)
    link = tmp_path / "linked-home"
    link.symlink_to(w.home)
    with pytest.raises(HO.HubOwnerBackendRefused, match="outside the hub owner's home"):
        _resolve(w.seat, w.ctx, w.bindings,
                 getpwuid=lambda u: SimpleNamespace(pw_name=OWNER, pw_uid=u, pw_dir=str(w.home)),
                 state_root=lambda default: link / ".." / "elsewhere")
    root = w.backend.ensure_run_state_root("system")
    assert root == w.state / "germinate" / "run-state"
    for path in (w.state / "germinate", root):
        assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    assert sorted(p.name for p in (w.state / "germinate").iterdir()) == ["run-state"]  # system only
    # a symlink anywhere in the chain is refused
    victim = w.state / "germinate" / "run-state"
    victim.rmdir()
    victim.symlink_to(outside)
    with pytest.raises(HO.HubOwnerBackendRefused, match="symlink"):
        w.backend.ensure_run_state_root("system")
    # a symlinked / missing state root is refused
    for bad in (w.state.parent / "elsewhere-link", w.state / "absent"):
        if not bad.exists():
            if "link" in bad.name:
                bad.symlink_to(outside)
        backend = HO._HubOwnerBackendCore(dataclasses.replace(w.identity, state_root=bad), w.core, op_registry=w.registry)
        with pytest.raises(HO.HubOwnerBackendRefused, match="does not exist or is not a directory"):
            backend.ensure_run_state_root("system")


def test_misc_surface(tmp_path):
    w = _world(tmp_path)
    b = w.backend
    assert b.checkpoint("after-intent", "op") is None
    assert b.gates_root == ports.GATES_ROOT  # T-6808: the shared tree, not the hub owner home
    assert b.postboot_marker_path == _marker.MARKER_PATH and b.boot_id_path == _marker.BOOT_ID_PATH
    assert b.evidence_scope == "live-hub-owner" and b.loaded_op_registry_digest == w.registry.digest
    other_core = SimpleNamespace(bindings={"a": 1, "b": 2})
    with pytest.raises(HO.HubOwnerBackendRefused, match="exactly the one named seat"):
        HO._HubOwnerBackendCore(w.identity, other_core, op_registry=w.registry)
    bad_registry = SimpleNamespace(get=lambda kind: None, digest="x")
    with pytest.raises(HO.HubOwnerBackendRefused, match="seat-privilege"):
        HO._HubOwnerBackendCore(w.identity, w.core, op_registry=bad_registry)


# --- 17: not reachable from any production entrypoint -------------------------------------------------------


def test_hub_owner_backend_not_reachable_from_production_entrypoints():
    germinate = REPO_ROOT / "tools" / "germinate"
    files = [germinate / "cli.py", germinate / "live_run.py", germinate / "seat_child.py",
             germinate / "host_substrate" / "root_launcher.py"]
    files += sorted((germinate / "host_substrate").glob("*.py")) + sorted((germinate / "engine").glob("*.py"))
    files += sorted((germinate / "components").glob("*.py")) + sorted((germinate / "components").glob("*.yaml"))
    files += sorted((germinate / "seat_backend").glob("*.py"))
    files = [f for f in dict.fromkeys(files) if f != SOURCE]
    assert files and all(f.is_file() for f in files)
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "hub_owner_backend" not in text and "live_hub_owner_factory" not in text, path
        if path.suffix == ".py":
            ast.parse(text)
