"""T-5975: literal-dark mailbox lifecycle effects at injected tmp/fake boundaries."""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import pwd
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import mailbox_onboard as MO
from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools._organ_lifecycle import SubprocessCommandRunner
from tools.germinate.components import mailbox as P
from tools.germinate.engine.backend import SimulatedKill
from tools.germinate.engine.receipts import mutation_from_json_obj, mutation_to_json_obj
from tools.germinate.op_registry import load_op_registry
from tools.germinate.seat_backend import backend as B

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE = REPO_ROOT / "tools" / "germinate" / "seat_backend" / "mailbox_handlers.py"


class JsonStore:
    """TEST-OWNED durable store; production code receives only its protocol."""

    def __init__(self, path: Path):
        self.path = path
        self.reads = 0
        self.writes = 0

    def load(self):
        self.reads += 1
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, value):
        self.writes += 1
        self.path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _ctx(tmp_path: Path, *, wake=()):
    ctx = MO.load_mailbox_context(REPO_ROOT / "instance.yaml", REPO_ROOT)
    bindings = MO._all_persona_bindings(ctx.manifest)
    ctx = dataclasses.replace(
        ctx,
        mailbox_hub=tmp_path / "hub",
        wake_timer_personas=frozenset(wake),
        wake_timer_secondary_personas=frozenset(),
    )
    return ctx, bindings


def _store(tmp_path: Path):
    path = tmp_path / "mailbox-state.json"
    path.write_text(json.dumps({"schema": 1, "installed": [], "managed_wake": [], "attestation": None}), encoding="utf-8")
    return JsonStore(path)


def _op(kind, persona, owner, *, mode="2770", gate=None, desired=None, precondition=None, inverse=None):
    value = {
        "operation_id": f"test-{kind.rsplit('.', 1)[-1]}-{persona}",
        "layer": 0,
        "kind": kind,
        "target": P.ATTEST_TARGET if "attest" in kind else f"{'wake-unit' if 'wake-unit' in kind else 'maildir'}:{persona}",
        "owner": owner,
        "desired": desired or ({"persona": persona, "mode": mode} if "maildir" in kind else {"persona": persona, "enabled": "true"}),
        "precondition": precondition if precondition is not None else (
            {"present": "false"} if kind == "mailbox.maildir-provision" else {}
        ),
        "inverse": inverse or {},
        "gate": gate,
    }
    return SimpleNamespace(**value)


def _runner_for(persona, *, enabled=False):
    unit = f"{MO.WAKE_UNIT_STEM}@{persona}.timer"
    scripted = {
        ("systemctl", "--user", "is-enabled", unit): CommandResult(0 if enabled else 1, "enabled\n" if enabled else "disabled\n", ""),
        ("systemctl", "--user", "daemon-reload"): CommandResult(0, "", ""),
        ("systemctl", "--user", "enable", "--now", unit): CommandResult(0, "", ""),
        ("systemctl", "--user", "disable", "--now", unit): CommandResult(0, "", ""),
    }
    return FakeCommandRunner(scripted)


class StatefulWakeRunner:
    """Test-owned user-manager fake with command failures and observable state."""

    def __init__(self, persona, *, enabled=False, daemon_rc=0, enable_rc=0, disable_rc=0,
                 enable_on_failure=False, disable_on_failure=False, report_enabled=None):
        self.unit = f"{MO.WAKE_UNIT_STEM}@{persona}.timer"
        self.enabled = enabled
        self.daemon_rc = daemon_rc
        self.enable_rc = enable_rc
        self.disable_rc = disable_rc
        self.enable_on_failure = enable_on_failure
        self.disable_on_failure = disable_on_failure
        self.report_enabled = report_enabled
        self.calls = []

    def run(self, argv):
        call = tuple(argv)
        self.calls.append(call)
        if call == ("systemctl", "--user", "is-enabled", self.unit):
            observed = self.enabled if self.report_enabled is None else self.report_enabled
            return CommandResult(0, "enabled\n", "") if observed else CommandResult(1, "disabled\n", "")
        if call == ("systemctl", "--user", "daemon-reload"):
            return CommandResult(self.daemon_rc, "", "daemon failed" if self.daemon_rc else "")
        if call == ("systemctl", "--user", "enable", "--now", self.unit):
            if not self.enable_rc or self.enable_on_failure:
                self.enabled = True
            return CommandResult(self.enable_rc, "", "enable failed" if self.enable_rc else "")
        if call == ("systemctl", "--user", "disable", "--now", self.unit):
            if not self.disable_rc or self.disable_on_failure:
                self.enabled = False
            return CommandResult(self.disable_rc, "", "disable failed" if self.disable_rc else "")
        return CommandResult(0, "", "")


def test_live_mailbox_handler_is_registered_dark_and_literal_pin_refuses_before_io(tmp_path, monkeypatch):
    from tools.germinate.seat_backend import mailbox_handlers as L

    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    pins = [node for node in tree.body if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "MAILBOX_EFFECTS_ENABLED"]
    assert len(pins) == 1 and isinstance(pins[0].value, ast.Constant) and pins[0].value.value is False
    touched = []
    monkeypatch.setattr(L.MO, "load_mailbox_context", lambda *_a, **_k: touched.append("context"))
    store = SimpleNamespace(load=lambda: touched.append("store"), save=lambda _v: touched.append("save"))
    runner = SimpleNamespace(run=lambda _argv: touched.append("runner"))
    with pytest.raises(L.LiveMailboxDisabled, match="literal dark pin"):
        L.live_mailbox_handlers(REPO_ROOT / "instance.yaml", REPO_ROOT, runner=runner, host_identity=object(), store=store)
    assert touched == []
    assert L.LIVE_KINDS >= {"mailbox.maildir-provision", "mailbox.maildir-acl-converge",
                            "mailbox.wake-unit-retire", "mailbox.maildir-mode-repair"}
    factory = B.live_seat_factory("artisan", runner, ())
    with pytest.raises(Exception, match="disabled"):
        factory(SimpleNamespace(digest="x"), ())


def test_live_factory_injection_registers_mailbox_kinds_but_refuses_system_scope(tmp_path, monkeypatch):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=_runner_for(binding.persona), host_identity=object(),
        store=_store(tmp_path), current_account=binding.account, home=tmp_path,
    )
    state_root = tmp_path / "state"
    state_root.mkdir()
    identity = B.SeatIdentity("artisan", binding.account, 1009, state_root)
    monkeypatch.setattr(B, "is_live", lambda persona: persona == "artisan")
    monkeypatch.setattr(B, "resolve_identity", lambda persona: identity)
    monkeypatch.setattr(B, "LiveSeatPort", lambda *_args, **_kwargs: object())
    registry = load_op_registry({kind: ("mailbox.lifecycle", "seat") for kind in L.LIVE_KINDS})

    backend = B.live_seat_factory("artisan", object(), (core,))(registry, ())
    assert all(backend.handles(kind) for kind in L.LIVE_KINDS)
    with pytest.raises(B.SeatBackendRefused, match="serves only 'seat-"):
        backend.observe("mailbox", "system", L.LIVE_KINDS)


def test_configure_live_converges_new_persona_and_wake_allowlist_idempotently(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    base, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(base, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    runner = StatefulWakeRunner(binding.persona)
    hub_core = L._MailboxLifecycleCore(ctx, bindings, runner=runner, host_identity=object(), store=store,
                                       current_account=ctx.hub_owner, home=tmp_path / "hub-home")
    seat_core = L._MailboxLifecycleCore(ctx, bindings, runner=runner, host_identity=object(), store=store,
                                        current_account=binding.account, home=tmp_path / "seat-home")
    hub_core.execute(_op("mailbox.maildir-provision", binding.persona, ctx.hub_owner))
    seat_core.execute(_op("mailbox.wake-unit-install", binding.persona, binding.account))
    maildir_op = _op("mailbox.maildir-provision", binding.persona, ctx.hub_owner)
    wake_op = _op("mailbox.wake-unit-install", binding.persona, binding.account)
    assert hub_core.verify_operation(maildir_op).ok
    assert seat_core.verify_operation(wake_op).ok
    tampered = store.load()
    tampered["installed"].remove(f"maildir:{binding.persona}")
    store.save(tampered)
    assert not hub_core.verify_operation(maildir_op).ok
    tampered["installed"].append(f"maildir:{binding.persona}")
    tampered["managed_wake"].remove(binding.persona)
    store.save(tampered)
    assert not seat_core.verify_operation(wake_op).ok
    tampered["managed_wake"].append(binding.persona)
    store.save(tampered)
    assert all((ctx.mailbox_hub / binding.persona / sub).is_dir() for sub in MO.MAILBOX_SUBDIRS)
    state = store.load()
    assert f"maildir:{binding.persona}" in state["installed"]
    assert binding.persona in state["managed_wake"]
    leaf = ctx.mailbox_hub / binding.persona
    os.chmod(leaf, 0o700)
    repair = _op(
        "mailbox.maildir-mode-repair", binding.persona, ctx.hub_owner,
        precondition={"present": "true", "kind": "directory", "owned": "true", "mode": "700"},
    )
    mutation, evidence = hub_core.execute(repair)
    assert evidence.ok and oct(leaf.stat().st_mode & 0o7777) == "0o2770"
    assert hub_core.can_rollback(mutation).ok
    hub_core.rollback_mutation(mutation)
    assert oct(leaf.stat().st_mode & 0o7777) == "0o700"
    hub_core.execute(repair)
    foreign_owner = L._MailboxLifecycleCore(
        ctx, bindings, runner=runner, host_identity=object(), store=store,
        current_account=ctx.hub_owner, home=tmp_path, euid=lambda: leaf.stat().st_uid + 1,
    )
    with pytest.raises(Exception, match="owned by the effective uid"):
        foreign_owner.execute(repair)
    non_wake_ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset())
    non_wake = L._MailboxLifecycleCore(non_wake_ctx, bindings, runner=runner, host_identity=object(), store=store,
                                        current_account=binding.account, home=tmp_path)
    with pytest.raises(Exception, match="sole-wake allowlist"):
        non_wake.execute(wake_op)
    writes = store.writes
    hub_core.execute(_op("mailbox.maildir-provision", binding.persona, ctx.hub_owner))
    seat_core.execute(_op("mailbox.wake-unit-install", binding.persona, binding.account))
    assert store.load() == state and store.writes == writes


def test_live_acl_convergence_and_receipt_rollback_use_exact_manifest_paths(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    base, bindings = _ctx(tmp_path)
    binding = bindings[0]
    owner = pwd.getpwuid(os.geteuid()).pw_name
    ctx = dataclasses.replace(base, hub_owner=owner)
    paths = (ctx.mailbox_hub / binding.persona,
             ctx.mailbox_hub / binding.persona / "new",
             ctx.mailbox_hub / binding.persona / "tmp")
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o2770)
    real = SubprocessCommandRunner()
    initial = "user::rwx,group::---,mask::---,other::---,default:user::rwx,default:group::---,default:mask::---,default:other::---"
    for path in paths:
        assert real.run(("/usr/bin/setfacl", "--physical", "--set", initial, str(path))).returncode == 0

    class RecordingRunner:
        def __init__(self):
            self.calls = []

        def run(self, argv):
            self.calls.append(tuple(argv))
            return real.run(argv)

    runner = RecordingRunner()
    identity = MO.FakeHostIdentity(
        users=[owner], groups=[ctx.mailbox_group],
        members={ctx.mailbox_group: (owner, binding.account)},
    )
    core = L._MailboxLifecycleCore(
        ctx, (binding,), runner=runner, host_identity=identity,
        store=_store(tmp_path), current_account=owner, home=tmp_path,
    )
    before_raw, _before_state = core._acl_snapshot(binding.persona)
    members = core._members()
    desired = {
        "persona": binding.persona,
        "members": json.dumps(members, separators=(",", ":")),
        "entries": P._acl_entries(members, owner),
    }
    op = _op(
        "mailbox.maildir-acl-converge", binding.persona, owner,
        desired=desired,
        precondition={"present": "true", "kind": "directory", "owned": "true",
                      "acl_sha256": L._acl_digest(before_raw)},
        inverse={"acl_sha256": L._acl_digest(before_raw), "acl_snapshot": before_raw},
    )
    mutation, evidence = core.execute(op)
    assert evidence.ok and core.verify_operation(op).ok
    assert core.can_rollback(mutation).ok
    assert [call[:3] for call in runner.calls if call and call[0] == "/usr/bin/setfacl"].count(
        ("/usr/bin/setfacl", "--physical", "--set")
    ) == 3
    core.rollback_mutation(mutation)
    restored, _restored_state = core._acl_snapshot(binding.persona)
    assert L._acl_digest(restored) == L._acl_digest(before_raw)
    assert any(call[:1] == ("/usr/bin/setfacl",) and call[1].startswith("--restore=") for call in runner.calls)


def test_live_acl_kill_after_first_path_restores_from_the_durable_declared_inverse(tmp_path):
    """Recovery D15: the WAL-ready inverse alone restores a partially applied three-path ACL."""

    from tools.germinate.seat_backend import mailbox_handlers as L

    base, bindings = _ctx(tmp_path)
    binding = bindings[0]
    owner = pwd.getpwuid(os.geteuid()).pw_name
    ctx = dataclasses.replace(base, hub_owner=owner)
    paths = (ctx.mailbox_hub / binding.persona,
             ctx.mailbox_hub / binding.persona / "new",
             ctx.mailbox_hub / binding.persona / "tmp")
    real = SubprocessCommandRunner()
    initial = "user::rwx,group::---,mask::---,other::---,default:user::rwx,default:group::---,default:mask::---,default:other::---"
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o2770)
        assert real.run(("/usr/bin/setfacl", "--physical", "--set", initial, str(path))).returncode == 0

    class KillAfterFirstPath:
        def __init__(self):
            self.killed = False

        def run(self, argv):
            result = real.run(argv)
            if argv[:3] == ("/usr/bin/setfacl", "--physical", "--set") and not self.killed:
                self.killed = True
                raise SimulatedKill("after-first-acl-path")
            return result

    identity = MO.FakeHostIdentity(
        users=[owner], groups=[ctx.mailbox_group],
        members={ctx.mailbox_group: (owner, binding.account)},
    )
    core = L._MailboxLifecycleCore(
        ctx, (binding,), runner=KillAfterFirstPath(), host_identity=identity,
        store=_store(tmp_path), current_account=owner, home=tmp_path,
    )
    before_raw, _before_state = core._acl_snapshot(binding.persona)
    members = core._members()
    op = _op(
        P.ACL_CONVERGE_KIND, binding.persona, owner,
        desired={"persona": binding.persona,
                 "members": json.dumps(members, separators=(",", ":")),
                 "entries": P._acl_entries(members, owner)},
        precondition={"present": "true", "kind": "directory", "owned": "true",
                      "acl_sha256": L._acl_digest(before_raw)},
        inverse={"acl_sha256": L._acl_digest(before_raw), "acl_snapshot": before_raw},
    )
    durable = mutation_from_json_obj(json.loads(json.dumps(mutation_to_json_obj(core.rollback_intent(op)))))

    with pytest.raises(SimulatedKill, match="after-first-acl-path"):
        core.execute(op)

    restarted_root = tmp_path / "restarted"
    restarted_root.mkdir()
    restarted = L._MailboxLifecycleCore(
        ctx, (binding,), runner=real, host_identity=identity,
        store=_store(restarted_root), current_account=owner, home=tmp_path,
    )
    assert restarted.can_rollback(durable).ok
    restarted.rollback_mutation(durable)
    restored, _restored_state = restarted._acl_snapshot(binding.persona)
    assert restored == before_raw


def test_live_acl_second_path_failure_compensates_and_hostile_paths_refuse(tmp_path, monkeypatch):
    from tools.germinate.seat_backend import mailbox_handlers as L

    base, bindings = _ctx(tmp_path)
    binding = bindings[0]
    owner = pwd.getpwuid(os.geteuid()).pw_name
    ctx = dataclasses.replace(base, hub_owner=owner)
    paths = (ctx.mailbox_hub / binding.persona,
             ctx.mailbox_hub / binding.persona / "new",
             ctx.mailbox_hub / binding.persona / "tmp")
    real = SubprocessCommandRunner()
    initial = "user::rwx,group::---,mask::---,other::---,default:user::rwx,default:group::---,default:mask::---,default:other::---"
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o2770)
        assert real.run(("/usr/bin/setfacl", "--physical", "--set", initial, str(path))).returncode == 0

    class FailSecondSet:
        def __init__(self):
            self.set_calls = 0

        def run(self, argv):
            if argv[:3] == ("/usr/bin/setfacl", "--physical", "--set"):
                self.set_calls += 1
                if self.set_calls == 2:
                    return CommandResult(1, "", "injected second-path failure")
            return real.run(argv)

    runner = FailSecondSet()
    identity = MO.FakeHostIdentity(
        users=[owner], groups=[ctx.mailbox_group],
        members={ctx.mailbox_group: (owner, binding.account)},
    )
    core = L._MailboxLifecycleCore(
        ctx, (binding,), runner=runner, host_identity=identity,
        store=_store(tmp_path), current_account=owner, home=tmp_path,
    )
    before_raw, _before_state = core._acl_snapshot(binding.persona)
    members = core._members()
    op = _op(
        P.ACL_CONVERGE_KIND, binding.persona, owner,
        desired={"persona": binding.persona,
                 "members": json.dumps(members, separators=(",", ":")),
                 "entries": P._acl_entries(members, owner)},
        precondition={"present": "true", "kind": "directory", "owned": "true",
                      "acl_sha256": L._acl_digest(before_raw)},
        inverse={"acl_sha256": L._acl_digest(before_raw), "acl_snapshot": before_raw},
    )
    named_temp = L.tempfile.NamedTemporaryFile
    monkeypatch.setattr(L.tempfile, "NamedTemporaryFile", lambda *a, **kw: named_temp(*a, dir=tmp_path, **kw))
    with pytest.raises(L.MailboxLifecycleRefused, match="injected second-path failure"):
        core.execute(op)
    restored, _restored_state = core._acl_snapshot(binding.persona)
    assert restored == before_raw and list(tmp_path.glob(".mailbox-acl-*")) == []

    paths[-1].rmdir()
    paths[-1].symlink_to(paths[1], target_is_directory=True)
    refused = core.preflight(op)
    assert not refused.ok and "not an ordinary directory" in refused.detail
    foreign_root = tmp_path / "foreign"
    foreign_root.mkdir()
    foreign = L._MailboxLifecycleCore(
        ctx, (binding,), runner=runner, host_identity=identity,
        store=_store(foreign_root), current_account=owner, home=tmp_path,
        euid=lambda: os.geteuid() + 1,
    )
    # The symlink refusal runs before ownership; restore an ordinary path to
    # exercise the distinct foreign-owner boundary.
    paths[-1].unlink()
    paths[-1].mkdir()
    foreign_refused = foreign.preflight(op)
    assert not foreign_refused.ok and "not owned by the effective uid" in foreign_refused.detail


def test_live_maildir_apply_refuses_plan_to_apply_preimage_drift_before_side_effects(tmp_path, monkeypatch):
    from tools.germinate.components import mailbox_legacy as legacy
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    store = _store(tmp_path)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=_runner_for(binding.persona), host_identity=object(), store=store,
        current_account=ctx.hub_owner, home=tmp_path,
    )
    provision = _op("mailbox.maildir-provision", binding.persona, ctx.hub_owner)
    path = ctx.mailbox_hub / binding.persona
    path.mkdir(parents=True)
    marker = path / "keep"
    marker.write_text("untouched", encoding="utf-8")
    monkeypatch.setattr(legacy, "provision_binding", lambda *_a, **_k: pytest.fail("provision reached after drift"))
    with pytest.raises(L.MailboxLifecycleRefused, match="no longer absent"):
        core.execute(provision)
    assert marker.read_text(encoding="utf-8") == "untouched" and store.writes == 0

    os.chmod(path, 0o700)
    repair = _op(
        "mailbox.maildir-mode-repair", binding.persona, ctx.hub_owner,
        precondition={"present": "true", "kind": "directory", "owned": "true", "mode": "700"},
    )
    os.chmod(path, 0o750)
    with pytest.raises(L.MailboxLifecycleRefused, match="moved from planned 700 to 750"):
        core.execute(repair)
    assert oct(path.stat().st_mode & 0o7777) == "0o750" and store.writes == 0


def test_live_observe_reports_actual_substrate_and_planner_refuses_missing(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    ctx.mailbox_hub.mkdir()
    identity = MO.FakeHostIdentity(users=[ctx.hub_owner], groups=[])
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=_runner_for(bindings[0].persona), host_identity=identity,
        store=_store(tmp_path), current_account=ctx.hub_owner, home=tmp_path,
    )
    observed = core.observe("mailbox", "system")
    assert observed["substrate"] == {"group": False, "hub_owner": True, "hub_root": True}
    with pytest.raises(P.PlanRefused, match=r"hub substrate is absent \(group\)"):
        P.plan_configure({"observed": {P.HANDLER: observed}})

    missing_owner = MO.FakeHostIdentity(users=[], groups=[ctx.mailbox_group])
    owner_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=_runner_for(bindings[0].persona), host_identity=missing_owner,
        store=_store(tmp_path), current_account=ctx.hub_owner, home=tmp_path,
    )
    assert owner_core.observe("mailbox", "system")["substrate"]["hub_owner"] is False

    failing = SimpleNamespace(
        group_exists=lambda _group: (_ for _ in ()).throw(OSError("identity unavailable")),
        user_exists=lambda _user: True,
    )
    failing_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=_runner_for(bindings[0].persona), host_identity=failing,
        store=_store(tmp_path), current_account=ctx.hub_owner, home=tmp_path,
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="substrate observation failed: OSError"):
        failing_core.observe("mailbox", "system")


def test_configure_sim_and_live_share_mailbox_onboard_provision_contract(tmp_path, monkeypatch):
    from tools.germinate.components import mailbox_legacy as legacy
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    calls = []
    real = legacy.MO.provision

    def spy(*args, **kwargs):
        calls.append((args[1][0].persona, kwargs["execute"], kwargs["current_account"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(legacy.MO, "provision", spy)
    legacy.provision_binding(ctx, binding, _runner_for(binding.persona), execute=False,
                             current_account=ctx.hub_owner, home=tmp_path)
    core = L._MailboxLifecycleCore(ctx, bindings, runner=_runner_for(binding.persona), host_identity=object(),
                                   store=_store(tmp_path), current_account=ctx.hub_owner, home=tmp_path)
    evidence = core.execute(_op("mailbox.maildir-provision", binding.persona, ctx.hub_owner))[1]
    assert evidence.ok
    assert calls == [(binding.persona, False, ctx.hub_owner), (binding.persona, True, ctx.hub_owner)]


def test_remove_live_requires_mailbox_retire_and_only_retires_wake_and_attestation(tmp_path, monkeypatch):
    from tools.germinate.seat_backend import mailbox_handlers as L
    from tools.germinate.components import mailbox_legacy as legacy

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    seeded = store.load()
    seeded["managed_wake"] = [binding.persona]
    seeded["installed"] = [f"wake-unit:{binding.persona}"]
    seeded["attestation"] = {"report_sha256": "a" * 64}
    store.save(seeded)
    teardown_calls = []
    real_teardown = legacy.teardown_binding

    def teardown_spy(*args, **kwargs):
        teardown_calls.append((kwargs.get("execute"), kwargs.get("current_account")))
        return real_teardown(*args, **kwargs)

    monkeypatch.setattr(legacy, "teardown_binding", teardown_spy)
    runner = StatefulWakeRunner(binding.persona, enabled=True)
    core = L._MailboxLifecycleCore(ctx, bindings, runner=runner, host_identity=object(),
                                   store=store, current_account=binding.account, home=tmp_path)
    retire = _op("mailbox.wake-unit-retire", binding.persona, binding.account, gate="mailbox-retire",
                 desired={"persona": binding.persona, "enabled": "false"})
    with pytest.raises(Exception, match="mailbox-retire"):
        core.execute(dataclasses.replace(retire, gate=None) if dataclasses.is_dataclass(retire) else SimpleNamespace(**{**vars(retire), "gate": None}))
    core.execute(retire)
    assert teardown_calls == [(True, binding.account)]
    assert core.verify_operation(retire).ok
    retired = store.load()
    retired["managed_wake"] = [binding.persona]
    store.save(retired)
    assert not core.verify_operation(retire).ok
    retired["managed_wake"] = []
    store.save(retired)
    hub_core = L._MailboxLifecycleCore(ctx, bindings, runner=_runner_for(binding.persona), host_identity=object(),
                                       store=store, current_account=ctx.hub_owner, home=tmp_path)
    wrong_account = L._MailboxLifecycleCore(ctx, bindings, runner=_runner_for(binding.persona), host_identity=object(),
                                            store=store, current_account=binding.account, home=tmp_path)
    attest_retire = _op("mailbox.attest-retire", binding.persona, ctx.hub_owner, gate="mailbox-retire",
                        desired={"attested": "false"})
    with pytest.raises(Exception, match="current account"):
        wrong_account.execute(attest_retire)
    hub_core.execute(attest_retire)
    assert hub_core.verify_operation(attest_retire).ok
    reappeared = store.load()
    reappeared["attestation"] = {"report_sha256": "b" * 64}
    store.save(reappeared)
    assert not hub_core.verify_operation(attest_retire).ok
    reappeared["attestation"] = None
    store.save(reappeared)
    state = store.load()
    assert state["managed_wake"] == [] and state["attestation"] is None


def test_live_wake_command_failures_never_commit_durable_success(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    install = _op("mailbox.wake-unit-install", binding.persona, binding.account)
    failed_enable = StatefulWakeRunner(binding.persona, enable_rc=1)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=failed_enable, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="enable.*rc 1"):
        core.execute(install)
    assert store.load()["installed"] == [] and store.load()["managed_wake"] == []
    assert not core.verify_operation(install).ok

    daemon_runner = StatefulWakeRunner(binding.persona, daemon_rc=1)
    daemon_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=daemon_runner, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="daemon-reload.*rc 1"):
        daemon_core.execute(install)
    assert store.load()["installed"] == [] and store.load()["managed_wake"] == []
    assert not daemon_runner.enabled

    seeded = store.load()
    seeded["installed"] = [install.target]
    seeded["managed_wake"] = [binding.persona]
    store.save(seeded)
    retire = _op(
        "mailbox.wake-unit-retire", binding.persona, binding.account,
        gate="mailbox-retire", desired={"persona": binding.persona, "enabled": "false"},
    )
    failed_disable = StatefulWakeRunner(binding.persona, enabled=True, disable_rc=1)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=failed_disable, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    before = store.load()
    with pytest.raises(L.MailboxLifecycleRefused, match="disable.*rc 1"):
        core.execute(retire)
    assert store.load() == before and not core.verify_operation(retire).ok


def test_live_wake_failed_install_compensates_partial_external_state_before_refusal(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    install = _op("mailbox.wake-unit-install", binding.persona, binding.account)

    partial = StatefulWakeRunner(binding.persona, enable_rc=1, enable_on_failure=True)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=partial, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="enable.*rc 1"):
        core.execute(install)
    assert not partial.enabled
    assert partial.calls == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", partial.unit),
        ("systemctl", "--user", "disable", "--now", partial.unit),
        ("systemctl", "--user", "is-enabled", partial.unit),
    ]
    assert store.load()["installed"] == [] and store.load()["managed_wake"] == []

    cleanup_fails = StatefulWakeRunner(
        binding.persona, enable_rc=1, disable_rc=1, enable_on_failure=True,
    )
    failed_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=cleanup_fails, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="cleanup.*disable.*rc 1"):
        failed_core.execute(install)
    assert cleanup_fails.enabled
    assert store.load()["installed"] == [] and store.load()["managed_wake"] == []

    false_postcondition = StatefulWakeRunner(binding.persona, report_enabled=False)
    postcondition_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=false_postcondition, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="not enabled"):
        postcondition_core.execute(install)
    assert not false_postcondition.enabled
    assert false_postcondition.calls[-2:] == [
        ("systemctl", "--user", "disable", "--now", false_postcondition.unit),
        ("systemctl", "--user", "is-enabled", false_postcondition.unit),
    ]
    assert store.load()["installed"] == [] and store.load()["managed_wake"] == []


def test_live_wake_failed_retire_compensates_partial_external_state_before_refusal(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    seeded = store.load()
    seeded["installed"] = [f"wake-unit:{binding.persona}"]
    seeded["managed_wake"] = [binding.persona]
    store.save(seeded)
    retire = _op(
        "mailbox.wake-unit-retire", binding.persona, binding.account,
        gate="mailbox-retire", desired={"persona": binding.persona, "enabled": "false"},
    )

    partial = StatefulWakeRunner(
        binding.persona, enabled=True, disable_rc=1, disable_on_failure=True,
    )
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=partial, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="disable.*rc 1"):
        core.execute(retire)
    assert partial.enabled
    assert partial.calls == [
        ("systemctl", "--user", "disable", "--now", partial.unit),
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", partial.unit),
        ("systemctl", "--user", "is-enabled", partial.unit),
    ]
    assert store.load() == seeded

    cleanup_fails = StatefulWakeRunner(
        binding.persona, enabled=True, disable_rc=1, enable_rc=1, disable_on_failure=True,
    )
    failed_core = L._MailboxLifecycleCore(
        ctx, bindings, runner=cleanup_fails, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    with pytest.raises(L.MailboxLifecycleRefused, match="cleanup.*enable.*rc 1"):
        failed_core.execute(retire)
    assert not cleanup_fails.enabled
    assert store.load() == seeded


def test_live_wake_rollback_compensates_external_state_before_restoring_preimage(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    runner = StatefulWakeRunner(binding.persona)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=runner, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    install = _op("mailbox.wake-unit-install", binding.persona, binding.account)
    install_mutation, _ = core.execute(install)
    assert runner.enabled and core.can_rollback(install_mutation).ok
    core.rollback_mutation(install_mutation)
    assert not runner.enabled and store.load()["managed_wake"] == []
    assert ("systemctl", "--user", "disable", "--now", runner.unit) in runner.calls

    seeded = store.load()
    seeded["installed"] = [install.target]
    seeded["managed_wake"] = [binding.persona]
    store.save(seeded)
    runner.enabled = True
    retire = _op(
        "mailbox.wake-unit-retire", binding.persona, binding.account,
        gate="mailbox-retire", desired={"persona": binding.persona, "enabled": "false"},
    )
    retire_mutation, _ = core.execute(retire)
    assert not runner.enabled and core.can_rollback(retire_mutation).ok
    core.rollback_mutation(retire_mutation)
    assert runner.enabled and store.load()["managed_wake"] == [binding.persona]
    assert runner.calls[-3:] == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", "--now", runner.unit),
        ("systemctl", "--user", "is-enabled", runner.unit),
    ]


def test_live_wake_rollback_compensation_failure_keeps_postimage_visible(tmp_path):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    store = _store(tmp_path)
    runner = StatefulWakeRunner(binding.persona)
    core = L._MailboxLifecycleCore(
        ctx, bindings, runner=runner, host_identity=object(), store=store,
        current_account=binding.account, home=tmp_path / "seat-home",
    )
    install = _op("mailbox.wake-unit-install", binding.persona, binding.account)
    install_mutation, _ = core.execute(install)
    installed_postimage = store.load()
    runner.disable_rc = 1
    with pytest.raises(L.MailboxLifecycleRefused, match="disable.*rc 1"):
        core.rollback_mutation(install_mutation)
    assert runner.enabled and store.load() == installed_postimage

    runner.disable_rc = 0
    retire = _op(
        "mailbox.wake-unit-retire", binding.persona, binding.account,
        gate="mailbox-retire", desired={"persona": binding.persona, "enabled": "false"},
    )
    retire_mutation, _ = core.execute(retire)
    retired_postimage = store.load()
    runner.enable_rc = 1
    with pytest.raises(L.MailboxLifecycleRefused, match="enable.*rc 1"):
        core.rollback_mutation(retire_mutation)
    assert not runner.enabled and store.load() == retired_postimage


def test_remove_live_never_deletes_maildir_or_hub_even_under_hostile_desired(tmp_path, monkeypatch):
    from tools.germinate.seat_backend import mailbox_handlers as L

    ctx, bindings = _ctx(tmp_path)
    binding = bindings[0]
    ctx = dataclasses.replace(ctx, wake_timer_personas=frozenset({binding.persona}))
    leaf = ctx.mailbox_hub / binding.persona
    for sub in MO.MAILBOX_SUBDIRS:
        (leaf / sub).mkdir(parents=True, exist_ok=True)
    marker = leaf / "new" / "keep"
    marker.write_text("keep", encoding="utf-8")
    before = sorted(str(path.relative_to(ctx.mailbox_hub)) for path in ctx.mailbox_hub.rglob("*"))
    store = _store(tmp_path)
    state = store.load()
    state["managed_wake"] = [binding.persona]
    store.save(state)
    core = L._MailboxLifecycleCore(ctx, bindings, runner=_runner_for(binding.persona, enabled=True), host_identity=object(),
                                   store=store, current_account=binding.account, home=tmp_path)
    hostile = _op("mailbox.wake-unit-retire", binding.persona, binding.account, gate="mailbox-retire",
                  desired={"persona": binding.persona, "purge_hub": True, "remove_hub_root": True})
    with pytest.raises(Exception, match="desired"):
        core.execute(hostile)
    assert marker.read_text(encoding="utf-8") == "keep"
    assert sorted(str(path.relative_to(ctx.mailbox_hub)) for path in ctx.mailbox_hub.rglob("*")) == before


def test_mailbox_lifecycle_static_forbidden_operations_and_dark_pin():
    source = SOURCE.read_text(encoding="utf-8")
    legacy = (REPO_ROOT / "tools" / "germinate" / "components" / "mailbox_legacy.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "os.environ" not in source and "getenv(" not in source
    assert "purge_hub=True" not in source + legacy and "remove_hub_root=True" not in source + legacy
    assert "purge_hub=False" in legacy and "remove_hub_root=False" in legacy
    assert "seat_child" not in source and "live_run" not in source
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    forbidden = {"unlink", "rmdir", "remove"}
    assert not [call for call in calls if isinstance(call.func, ast.Attribute) and call.func.attr in forbidden]
    planner = (REPO_ROOT / "tools" / "germinate" / "components" / "mailbox.py").read_text(encoding="utf-8")
    assert 'gate="mailbox-retire"' in planner
