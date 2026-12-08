"""T-6098: literal-dark real pantheon-config local handler."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from tools._organ_lifecycle import SubprocessCommandRunner
from tools.checkout_spec import CheckoutEntry, CheckoutMode, CheckoutSpec
from tools.germinate.seat_backend import pantheon_config_handlers as L
from tools.persona_installer import InstallOperation, OperationFailed

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE = REPO_ROOT / "tools/germinate/seat_backend/pantheon_config_handlers.py"
CID = "pantheon-config-test"
OWNER = "role:engineering_orchestrator-2"


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.reads = 0
        self.writes = 0
        self.fail_save = False

    def load(self):
        self.reads += 1
        return json.loads(self.path.read_text(encoding="utf-8"))

    def compare_and_swap(self, expected, value):
        self.writes += 1
        if self.fail_save:
            raise OSError("injected store failure")
        if self.load() != expected:
            return False
        self.path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        return True


def _git(path: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(("git", "-C", str(path), *args), text=True, capture_output=True, env=env, check=False)
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout.strip()


class World:
    def __init__(self, tmp_path: Path):
        self.sandbox = tmp_path / "sandbox"
        self.store = JsonStore(tmp_path / "state.json")
        self.store.path.write_text(json.dumps({
            "schema": 1, "attestations": {}, "manifest_attestations": {}, "hook_activations": {},
        }), encoding="utf-8")
        self.target = self.sandbox / "checkout"
        self.entry = CheckoutEntry(
            checkout_id=CID, logical_repo="pantheon-config", remote_ref="manifest",
            target_account=OWNER, target_path=str(self.target), mode=CheckoutMode(tracking="main"),
            update_policy="ff-only",
        )
        self.spec = CheckoutSpec({CID: self.entry})
        self.handler = L._PantheonConfigLocalCore(self.spec, sandbox_root=self.sandbox, store=self.store,
                                             runner=SubprocessCommandRunner())
        self.target.mkdir()
        _git(self.target, "init", "-b", "main")
        _git(self.target, "config", "user.name", "Test")
        _git(self.target, "config", "user.email", "test@example.invalid")
        _git(self.target, "config", "core.fileMode", "false")
        _git(self.target, "remote", "add", "origin", "ssh://example.invalid/pantheon-config.git")
        hooks = self.target / ".githooks"
        hooks.mkdir()
        for name in L.HOOK_NAMES:
            path = hooks / name
            path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            path.chmod(0o644)
        (self.target / "instance.yaml").write_bytes((REPO_ROOT / "instance.yaml").read_bytes())
        _git(self.target, "add", ".")
        _git(self.target, "commit", "-m", "fixture")

    def op(self, kind: str, *, pre=None, desired=None, owner=OWNER):
        desired = dict(desired or {}, target_path=str(self.target), update_policy="ff-only")
        return InstallOperation(
            f"test-{kind}", 1, kind, CID, pre or {}, desired, None,
            "seat", owner, {},
        )

    def activate(self):
        op = self.op("repo.hooks-activate", pre={"hooks_path": "unset"}, desired={"hooks_path": L.HOOKS_PATH})
        assert self.handler.preflight(op).ok
        mutation, evidence = self.handler.execute(op)
        assert evidence.ok and self.handler.verify_operation(op).ok
        return op, mutation


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_factory_is_literal_dark_and_refuses_before_any_io(monkeypatch, tmp_path):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    pins = [node for node in tree.body if isinstance(node, ast.AnnAssign)
            and getattr(node.target, "id", None) == "PANTHEON_CONFIG_LOCAL_EFFECTS_ENABLED"]
    assert len(pins) == 1 and isinstance(pins[0].value, ast.Constant) and pins[0].value.value is False
    touched = []
    monkeypatch.setattr(L, "load_checkout_spec", lambda *_args: touched.append("spec"))
    store = type("Store", (), {"load": lambda self: touched.append("store")})()
    with pytest.raises(L.LivePantheonConfigLocalDisabled, match="literal dark pin"):
        L.live_pantheon_config_local_handlers(tmp_path, store=store)
    assert touched == []


def test_real_hooks_activation_sets_local_config_modes_and_rolls_back(world):
    _op, mutation = world.activate()
    assert _git(world.target, "config", "--local", "--get", "core.hooksPath") == ".githooks"
    assert all(stat.S_IMODE((world.target / ".githooks" / name).stat().st_mode) & 0o111 for name in L.HOOK_NAMES)
    observed = world.handler.observe("pantheon-config", "seat-x")["checkouts"][CID]
    assert observed["hooks_active"] is True and observed["engine_hooks"] is True
    assert world.handler.can_rollback(mutation).classification == "owned"
    world.handler.rollback_mutation(mutation)
    result = subprocess.run(("git", "-C", str(world.target), "config", "--local", "--get", "core.hooksPath"), capture_output=True)
    assert result.returncode == 1
    assert all(not (stat.S_IMODE((world.target / ".githooks" / name).stat().st_mode) & 0o111) for name in L.HOOK_NAMES)


def test_hook_rollback_refuses_external_postimage_drift(world):
    _op, mutation = world.activate()
    _git(world.target, "config", "--local", "core.hooksPath", "/tmp/operator-hooks")
    assert world.handler.can_rollback(mutation).classification == "drifted"
    with pytest.raises(OperationFailed, match="rollback refused"):
        world.handler.rollback_mutation(mutation)
    assert _git(world.target, "config", "--local", "--get", "core.hooksPath") == "/tmp/operator-hooks"


def test_hook_rollback_requires_exact_durable_receipt_and_is_idempotent(world):
    _op, mutation = world.activate()
    state = world.store.load()
    state["hook_activations"][CID]["fingerprint"] = "foreign"
    world.store.path.write_text(json.dumps(state), encoding="utf-8")
    assert world.handler.can_rollback(mutation).classification == "drifted"
    state["hook_activations"][CID]["fingerprint"] = mutation.after_fingerprint
    world.store.path.write_text(json.dumps(state), encoding="utf-8")
    world.handler.rollback_mutation(mutation)
    assert world.handler.can_rollback(mutation).classification == "not-applied"
    world.handler.rollback_mutation(mutation)


def test_hook_rollback_cas_conflict_restores_the_owned_postimage(world, monkeypatch):
    _op, mutation = world.activate()

    def conflict(_expected, _value):
        current = world.store.load()
        current["hook_activations"][CID]["fingerprint"] = "concurrent-writer"
        world.store.path.write_text(json.dumps(current), encoding="utf-8")
        return False

    monkeypatch.setattr(world.store, "compare_and_swap", conflict)
    with pytest.raises(OperationFailed, match="state moved"):
        world.handler.rollback_mutation(mutation)
    assert _git(world.target, "config", "--local", "--get", "core.hooksPath") == L.HOOKS_PATH
    assert all((world.target / ".githooks" / name).stat().st_mode & 0o111 for name in L.HOOK_NAMES)
    assert world.handler.can_rollback(mutation).classification == "drifted"


def test_process_death_after_hook_effect_before_receipt_cas_is_wal_recoverable(world, monkeypatch):
    class SimulatedProcessDeath(BaseException):
        pass

    op = world.op("repo.hooks-activate", pre={"hooks_path": "unset"}, desired={"hooks_path": L.HOOKS_PATH})
    wal_intent = world.handler.rollback_intent(op)

    def die_before_cas(_entry, _fd):
        raise SimulatedProcessDeath("killed after host effect")

    monkeypatch.setattr(world.handler, "_path_still_names_fd", die_before_cas)
    with pytest.raises(SimulatedProcessDeath):
        world.handler.execute(op)
    monkeypatch.undo()
    verdict = world.handler.can_rollback(wal_intent)
    assert verdict.classification == "owned" and "interrupted before receipt CAS" in verdict.detail
    world.handler.rollback_mutation(wal_intent)
    assert world.handler.can_rollback(wal_intent).classification == "not-applied"


def test_real_adopt_and_manifest_attestations_survive_reload_and_rollback(world):
    world.activate()
    observed = world.handler.observe("pantheon-config", "seat-x")["checkouts"][CID]
    adopt = world.op("pantheon-config.adopt-attest", pre={"attestation": "none"}, desired={
        "evidence": json.dumps({key: observed["evidence"][key] for key in L.STABLE}, sort_keys=True, separators=(",", ":")),
        "observed_head": observed["evidence"]["observed_head"], "basis": "observed-legacy",
    })
    manifest = world.op("pantheon-config.manifest-attest", pre={"attestation": "none"}, desired={"digest": observed["manifest"]["digest"]})
    adopt_mutation, _ = world.handler.execute(adopt)
    manifest_mutation, _ = world.handler.execute(manifest)
    reloaded = L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=world.store,
                                          runner=SubprocessCommandRunner())
    after = reloaded.observe("pantheon-config", "seat-x")["checkouts"][CID]
    assert after["attestation"]["basis"] == "observed-legacy"
    assert after["manifest_attestation"] == {"digest": observed["manifest"]["digest"]}
    assert reloaded.verify_operation(adopt).ok and reloaded.verify_operation(manifest).ok
    reloaded.rollback_mutation(manifest_mutation)
    reloaded.rollback_mutation(adopt_mutation)
    restored = reloaded.observe("pantheon-config", "seat-x")["checkouts"][CID]
    assert restored["attestation"] is None and restored["manifest_attestation"] is None


def test_store_failure_after_hook_mutation_is_compensated(world):
    world.store.fail_save = True
    op = world.op("repo.hooks-activate", pre={"hooks_path": "unset"}, desired={"hooks_path": L.HOOKS_PATH})
    with pytest.raises(OperationFailed, match="compensated"):
        world.handler.execute(op)
    result = subprocess.run(("git", "-C", str(world.target), "config", "--local", "--get", "core.hooksPath"), capture_output=True)
    assert result.returncode == 1
    assert all(not ((world.target / ".githooks" / name).stat().st_mode & 0o111) for name in L.HOOK_NAMES)


def test_checkout_replacement_during_effect_is_rejected_and_neither_tree_keeps_effect(world, monkeypatch):
    replacement = world.target.with_name("replacement")
    subprocess.run(("cp", "-a", str(world.target), str(replacement)), check=True)
    displaced = world.target.with_name("displaced")
    original = world.handler._apply_hooks

    def swap_after_bound_effect(root_fd):
        original(root_fd)
        world.target.rename(displaced)
        replacement.rename(world.target)

    monkeypatch.setattr(world.handler, "_apply_hooks", swap_after_bound_effect)
    op = world.op("repo.hooks-activate", pre={"hooks_path": "unset"}, desired={"hooks_path": L.HOOKS_PATH})
    with pytest.raises(OperationFailed, match="compensated: checkout identity moved"):
        world.handler.execute(op)
    for checkout in (world.target, displaced):
        result = subprocess.run(("git", "-C", str(checkout), "config", "--local", "--get", "core.hooksPath"), capture_output=True)
        assert result.returncode == 1


def test_manifest_symlink_swap_at_open_is_rejected_without_reading_outside(world, monkeypatch, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_bytes((REPO_ROOT / "instance.yaml").read_bytes())
    manifest = world.target / "instance.yaml"
    saved = world.target / "instance.saved"
    real_open = L.os.open
    swapped = False

    def raced_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "instance.yaml" and kwargs.get("dir_fd") is not None and not swapped:
            manifest.rename(saved)
            manifest.symlink_to(outside)
            swapped = True
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(L.os, "open", raced_open)
    with pytest.raises(OperationFailed, match="instance.yaml: open failed"):
        world.handler.observe("pantheon-config", "seat-x")
    assert swapped and outside.read_bytes() == (REPO_ROOT / "instance.yaml").read_bytes()


def test_foreign_hooks_dirty_tree_missing_hook_and_wrong_owner_refuse(world):
    _git(world.target, "config", "--local", "core.hooksPath", "/tmp/foreign-hooks")
    op = world.op("repo.hooks-activate", pre={"hooks_path": "/tmp/foreign-hooks"})
    assert not world.handler.preflight(op).ok
    _git(world.target, "config", "--local", "--unset-all", "core.hooksPath")
    (world.target / "dirty").write_text("x", encoding="utf-8")
    assert not world.handler.preflight(world.op("repo.hooks-activate", pre={"hooks_path": "unset"})).ok
    (world.target / "dirty").unlink()
    (world.target / ".githooks" / "pre-push").unlink()
    _git(world.target, "add", "-u")
    _git(world.target, "commit", "-m", "remove hook")
    assert "missing" in world.handler.preflight(world.op("repo.hooks-activate", pre={"hooks_path": "unset"})).detail
    assert not world.handler.preflight(world.op("repo.hooks-activate", pre={"hooks_path": "unset"}, owner="someone-else")).ok


def test_manifest_change_and_invalid_durable_state_fail_closed(world):
    observed = world.handler.observe("pantheon-config", "seat-x")["checkouts"][CID]
    op = world.op("pantheon-config.manifest-attest", pre={"attestation": "none"}, desired={"digest": observed["manifest"]["digest"]})
    (world.target / "instance.yaml").write_text("not: [valid", encoding="utf-8")
    assert not world.handler.preflight(op).ok
    world.store.path.write_text(json.dumps({"schema": 1, "attestations": []}), encoding="utf-8")
    with pytest.raises(OperationFailed, match="malformed"):
        world.handler.observe("pantheon-config", "seat-x")


def test_attestations_do_not_attach_to_replacement_checkout_identity(world):
    world.activate()
    observed = world.handler.observe("pantheon-config", "seat-x")["checkouts"][CID]
    op = world.op("pantheon-config.adopt-attest", pre={"attestation": "none"}, desired={
        "evidence": json.dumps({key: observed["evidence"][key] for key in L.STABLE}, sort_keys=True, separators=(",", ":")),
        "observed_head": observed["evidence"]["observed_head"], "basis": "observed-legacy",
    })
    mutation, _ = world.handler.execute(op)
    old = world.target.with_name("checkout-old")
    world.target.rename(old)
    subprocess.run(("cp", "-a", str(old), str(world.target)), check=True)
    after = world.handler.observe("pantheon-config", "seat-x")["checkouts"][CID]
    assert after["attestation"] is None and after["engine_hooks"] is False
    assert world.handler.can_rollback(mutation).classification == "drifted"


def test_symlinked_checkout_and_git_redirect_environment_cannot_escape(world, monkeypatch):
    real = world.target.with_name("real")
    world.target.rename(real)
    world.target.symlink_to(real, target_is_directory=True)
    with pytest.raises(OperationFailed, match="checkout root is a symlink|toplevel"):
        world.handler.observe("pantheon-config", "seat-x")
    world.target.unlink()
    real.rename(world.target)
    monkeypatch.setenv("GIT_DIR", str(world.target / ".git"))
    # The handler strips redirecting variables and still observes the named checkout.
    assert CID in world.handler.observe("pantheon-config", "seat-x")["checkouts"]


def test_git_redirect_environment_set_covers_installed_git_contract():
    result = subprocess.run(("git", "rev-parse", "--local-env-vars"), text=True, capture_output=True, check=True)
    assert set(result.stdout.split()) <= set(L._REPO_REDIRECT_ENV)


def test_no_production_discovery_or_component_handler_imports_dark_module():
    needle = "seat_backend.pantheon_config_handlers"
    hits = []
    for path in (REPO_ROOT / "tools").rglob("*.py"):
        if path == SOURCE or "tests" in path.parts or path.name.startswith("test_"):
            continue
        if needle in path.read_text(encoding="utf-8"):
            hits.append(str(path.relative_to(REPO_ROOT)))
    assert hits == []


# --- T-6098: git runs through the CommandRunner port ---------------------------------


class _RecordingRunner:
    """Delegates to the real runner and records every call's argv + kwargs."""

    def __init__(self, inner=None, raises=None):
        from tools._organ_lifecycle import SubprocessCommandRunner
        self.inner, self.raises, self.calls = inner or SubprocessCommandRunner(), raises, []

    def run(self, argv, *, env=None, timeout=None, pass_fds=()):
        self.calls.append((tuple(argv), env, timeout, tuple(pass_fds)))
        if self.raises is not None:
            raise self.raises
        return self.inner.run(argv, env=env, timeout=timeout, pass_fds=pass_fds)


def test_git_goes_through_the_runner_with_fd_pin_clean_env_and_timeout(world, monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/nonexistent-redirect")
    runner = _RecordingRunner()
    handler = L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=world.store,
                                         timeout=7, runner=runner)
    _path, fd = handler._open_checkout(world.entry)
    try:
        out = handler._git(fd, "rev-parse", "--show-toplevel").stdout.strip()
    finally:
        os.close(fd)
    assert os.path.realpath(out) == os.path.realpath(world.target)  # the fd pin resolved the real checkout
    ((argv, env, timeout, pass_fds),) = runner.calls
    assert argv == ("git", "-C", f"/proc/self/fd/{fd}", "rev-parse", "--show-toplevel")
    assert timeout == 7 and pass_fds == (fd,)
    assert not (set(env) & L._REPO_REDIRECT_ENV) and "PATH" in env


def test_git_timeout_and_oserror_map_to_refused(world):
    import subprocess as sp
    for exc in (sp.TimeoutExpired(("git",), 1), FileNotFoundError("git")):
        handler = L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=world.store,
                                             runner=_RecordingRunner(raises=exc))
        _path, fd = handler._open_checkout(world.entry)
        try:
            with pytest.raises(L.PantheonConfigLocalRefused, match=type(exc).__name__):
                handler._git(fd, "status")
        finally:
            os.close(fd)


class _OneArgRunner:
    def run(self, argv):
        raise AssertionError("never called")


class _KwargsRunner:
    def run(self, argv, **kwargs):
        raise AssertionError("never called")


class _KwOnlyRunner:
    def run(self, argv, *, env, timeout, pass_fds):
        raise AssertionError("never called")


class _NoRunMethod:
    run = None


def _build(world, runner):
    return L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=world.store, runner=runner)


def test_runner_none_is_refused(world):
    with pytest.raises(L.PantheonConfigLocalRefused, match="runner"):
        _build(world, None)


def test_runner_is_a_required_keyword(world):
    with pytest.raises(TypeError):
        L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=world.store)


def test_one_arg_runner_refused_at_construction(world):
    with pytest.raises(L.PantheonConfigLocalRefused, match="env.*timeout.*pass_fds"):
        _build(world, _OneArgRunner())


def test_runner_without_callable_run_refused(world):
    with pytest.raises(L.PantheonConfigLocalRefused, match="run"):
        _build(world, _NoRunMethod())


@pytest.mark.parametrize("runner", [_RecordingRunner(), _KwargsRunner(), _KwOnlyRunner(), SubprocessCommandRunner()])
def test_conforming_runners_accepted(world, runner):
    assert _build(world, runner).runner is runner


class _ExplodingStore:
    def __getattribute__(self, name):
        if name.startswith("__"):  # pytest/object introspection only; every real attribute raises
            return object.__getattribute__(self, name)
        raise AssertionError(f"store touched before the runner check: {name}")


@pytest.mark.parametrize("store", [None, _ExplodingStore()], ids=["store-none", "store-raises"])
def test_bad_runner_refused_before_store_and_sandbox_checks(world, monkeypatch, store):
    def _sandbox_boom(*_a, **_k):
        raise AssertionError("sandbox checked before the runner check")

    monkeypatch.setattr(L, "guard_sim_root", _sandbox_boom)
    with pytest.raises(L.PantheonConfigLocalRefused, match="env, timeout and pass_fds"):
        L._PantheonConfigLocalCore(world.spec, sandbox_root=world.sandbox, store=store, runner=_OneArgRunner())
