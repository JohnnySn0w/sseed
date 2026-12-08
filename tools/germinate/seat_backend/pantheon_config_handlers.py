"""Literal-dark real pantheon-config local effects (T-6098).

The handler owns only hook activation and the two attestations.  Repository
clone/advance/reclaim remain the separate ``pantheon-config-repo`` handler, so
T-3936 can cut over one handler at a time.  Nothing imports or registers this
module in production.  The public factory refuses before reading a spec, store,
checkout, or git process while the source-level pin is false.

The testable core is restricted to a ``guard_sim_root`` sandbox.  It operates on
real git checkouts and real mode bits there; attestations go through an injected
durable store.  Live construction is deliberately left to the supervised
T-3936/T-5083/D15 cutover.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Final, Protocol

from tools._organ_lifecycle import CommandResult, CommandRunner, CommandTimeout
from tools.checkout_spec import CheckoutEntry, CheckoutSpec, load_checkout_spec
from tools.germinate.engine.backend import guard_sim_root
from tools.persona_installer import MutationRecord, OperationEvidence, OperationFailed, PreflightResult

from .backend import HANDLER_TIER

PANTHEON_CONFIG_LOCAL_EFFECTS_ENABLED: Final = False

HANDLER_NAME = "pantheon-config-local"
LOGICAL_REPO = "pantheon-config"
LIVE_KINDS = frozenset({
    "repo.hooks-activate",
    "pantheon-config.adopt-attest",
    "pantheon-config.manifest-attest",
})
HOOKS_PATH = ".githooks"
HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push")
STABLE = ("checkout_id", "origin", "hooks_path", "hook_modes")
_SCHEMA = 1
_REPO_REDIRECT_ENV: Final = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_NO_REPLACE_OBJECTS", "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
})


class LivePantheonConfigLocalDisabled(RuntimeError):
    pass


class PantheonConfigLocalRefused(OperationFailed):
    pass


class PantheonConfigStateStore(Protocol):
    def load(self) -> dict[str, Any]: ...
    def compare_and_swap(self, expected: dict[str, Any], value: dict[str, Any]) -> bool: ...


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _norm(url: str | None) -> str:
    return (url or "").rstrip("/").removesuffix(".git")


def _manifest_validity(text: str) -> tuple[bool, str]:
    from tools import agent_role_map as role_map

    with tempfile.TemporaryDirectory(prefix="germinate-manifest-") as tmp:
        path = Path(tmp) / "instance.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            role_map._load_membership_projection(path)
        except role_map.MembershipSourceMissing as exc:
            return False, str(exc).replace(str(path), "instance.yaml")
        finally:
            role_map._MANIFEST_CACHE.pop(os.path.abspath(path), None)
    return True, ""


def _clean_git_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _REPO_REDIRECT_ENV}


def _identity(path: Path) -> dict[str, int]:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise PantheonConfigLocalRefused(f"{path}: checkout root is not a real directory")
    return {"device": st.st_dev, "inode": st.st_ino}


def _fd_identity(fd: int) -> dict[str, int]:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise PantheonConfigLocalRefused("checkout fd is not a directory")
    return {"device": st.st_dev, "inode": st.st_ino}


def _require_conforming_runner(runner: Any) -> Any:
    """Port contract: an INJECTED runner (no default) whose run() takes the kwargs _git passes."""

    if runner is None:
        raise PantheonConfigLocalRefused("an injected CommandRunner is required (no default runner)")
    run = getattr(runner, "run", None)
    if not callable(run):
        raise PantheonConfigLocalRefused("the injected runner has no callable run()")
    try:
        # Signature-only: cannot prove pass_fds is honoured, only that it is accepted.
        inspect.signature(run).bind(("git",), env={}, timeout=1, pass_fds=())
    except (TypeError, ValueError) as exc:
        raise PantheonConfigLocalRefused(
            f"the injected runner's run() must accept env, timeout and pass_fds: {exc}"
        ) from None
    return runner


class _PantheonConfigLocalCore:
    """Real-checkout core.  Direct construction is test-only while dark."""

    name = HANDLER_NAME
    tier = HANDLER_TIER
    kinds = LIVE_KINDS

    def __init__(self, spec: CheckoutSpec, *, sandbox_root: Path, store: PantheonConfigStateStore | None,
                 runner: CommandRunner, timeout: int = 20) -> None:
        self.runner: CommandRunner = _require_conforming_runner(runner)
        if store is None:
            raise PantheonConfigLocalRefused("a durable pantheon-config attestation store is required")
        self._sandbox = guard_sim_root(Path(sandbox_root))
        self._spec = CheckoutSpec({entry.checkout_id: entry for entry in spec.by_logical_repo(LOGICAL_REPO)})
        if not self._spec.checkouts:
            raise PantheonConfigLocalRefused("the spec has no pantheon-config checkout")
        self.store = store
        self.timeout = timeout
        for entry in self._spec.checkouts.values():
            self._require_sandboxed(entry)

    def _entry(self, checkout_id: str) -> CheckoutEntry:
        entry = self._spec.checkouts.get(checkout_id)
        if entry is None:
            raise PantheonConfigLocalRefused(f"{checkout_id}: not a pantheon-config checkout in the spec")
        self._require_sandboxed(entry)
        return entry

    def _require_sandboxed(self, entry: CheckoutEntry) -> Path:
        literal = Path(entry.target_path)
        try:
            if literal.is_symlink():
                raise PantheonConfigLocalRefused(f"{entry.checkout_id}: checkout root is a symlink")
        except OSError as exc:
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: checkout root is unreadable: {exc}") from None
        path = Path(os.path.realpath(literal))
        if not str(path).startswith(str(self._sandbox) + os.sep):
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: target is outside the vetted sandbox")
        return path

    def _open_checkout(self, entry: CheckoutEntry) -> tuple[Path, int]:
        path = self._require_sandboxed(entry)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(entry.target_path, flags)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: checkout open failed: {exc}") from None
        try:
            ident = _fd_identity(fd)
            if ident != _identity(Path(entry.target_path)):
                raise PantheonConfigLocalRefused(f"{entry.checkout_id}: checkout identity moved while opening")
        except Exception:
            os.close(fd)
            raise
        return path, fd

    def _path_still_names_fd(self, entry: CheckoutEntry, fd: int) -> bool:
        try:
            return _identity(Path(entry.target_path)) == _fd_identity(fd)
        except (OSError, PantheonConfigLocalRefused):
            return False

    def _git(self, checkout_fd: int, *args: str, check: bool = True) -> CommandResult:
        path = f"/proc/self/fd/{checkout_fd}"
        try:
            result = self.runner.run(
                ("git", "-C", path, *args),
                env=_clean_git_env(), timeout=self.timeout, pass_fds=(checkout_fd,),
            )
        except (OSError, CommandTimeout) as exc:
            raise PantheonConfigLocalRefused(f"git {' '.join(args)} failed: {type(exc).__name__}: {exc}") from None
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no command output"
            raise PantheonConfigLocalRefused(f"git {' '.join(args)} failed with rc {result.returncode}: {detail}")
        return result

    def _load(self) -> dict[str, Any]:
        try:
            raw = self.store.load()
        except Exception as exc:
            raise PantheonConfigLocalRefused(
                f"durable pantheon-config state unavailable: {type(exc).__name__}: {exc}"
            ) from None
        if not isinstance(raw, dict) or raw.get("schema") != _SCHEMA:
            raise PantheonConfigLocalRefused("durable pantheon-config state is missing or has an unsupported schema")
        out = {"schema": _SCHEMA}
        for key in ("attestations", "manifest_attestations", "hook_activations"):
            value = raw.get(key)
            if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, dict) for k, v in value.items()):
                raise PantheonConfigLocalRefused(f"durable pantheon-config {key} are malformed")
            for record in value.values():
                ident = record.get("identity")
                if not isinstance(ident, dict) or set(ident) != {"device", "inode"} or not all(
                    isinstance(ident[n], int) and not isinstance(ident[n], bool) for n in ident
                ):
                    raise PantheonConfigLocalRefused(f"durable pantheon-config {key} identity is malformed")
                if key == "hook_activations" and not isinstance(record.get("fingerprint"), str):
                    raise PantheonConfigLocalRefused("durable pantheon-config hook activation fingerprint is malformed")
                if key == "manifest_attestations" and not isinstance(record.get("digest"), str):
                    raise PantheonConfigLocalRefused("durable pantheon-config manifest attestation digest is malformed")
                if key == "attestations" and not all(name in record for name in STABLE):
                    raise PantheonConfigLocalRefused("durable pantheon-config adopt attestation is malformed")
            out[key] = json.loads(json.dumps(value))
        return out

    def _cas(self, expected: dict[str, Any], value: dict[str, Any]) -> None:
        try:
            changed = self.store.compare_and_swap(expected, value)
        except Exception as exc:
            raise PantheonConfigLocalRefused(
                f"durable pantheon-config state CAS failed: {type(exc).__name__}: {exc}"
            ) from None
        if changed is not True:
            raise PantheonConfigLocalRefused("durable pantheon-config state moved since observation")

    @staticmethod
    def _read_regular_at(root_fd: int, relative: str, *, limit: int = 1024 * 1024) -> bytes | None:
        flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(relative, flags, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PantheonConfigLocalRefused(f"{relative}: open failed: {exc}") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PantheonConfigLocalRefused(f"{relative}: not a regular file")
            if st.st_size > limit:
                raise PantheonConfigLocalRefused(f"{relative}: exceeds {limit} bytes")
            chunks, total = [], 0
            while total <= limit:
                chunk = os.read(fd, min(65536, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            data = b"".join(chunks)
            if len(data) > limit:
                raise PantheonConfigLocalRefused(f"{relative}: exceeds {limit} bytes")
            return data
        finally:
            os.close(fd)

    @staticmethod
    def _open_hooks_dir(root_fd: int) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
        try:
            return os.open(HOOKS_PATH, flags, dir_fd=root_fd)
        except OSError as exc:
            raise PantheonConfigLocalRefused(f"{HOOKS_PATH}: directory open failed: {exc}") from None

    def _hook_modes(self, root_fd: int) -> dict[str, str]:
        hooks_fd = self._open_hooks_dir(root_fd)
        try:
            modes = {}
            for name in HOOK_NAMES:
                try:
                    st = os.stat(name, dir_fd=hooks_fd, follow_symlinks=False)
                except FileNotFoundError:
                    modes[name] = "missing"
                    continue
                regular = stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)
                modes[name] = "exec" if regular and stat.S_IMODE(st.st_mode) & 0o111 else "noexec"
            return modes
        finally:
            os.close(hooks_fd)

    def _hooks_path_own(self, root_fd: int, value: str | None) -> tuple[bool | None, str]:
        if value is None:
            return None, "hooksPath unset"
        expected_fd = self._open_hooks_dir(root_fd)
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            if os.path.isabs(value):
                actual_fd = os.open(value, flags)
            else:
                actual_fd = os.open(value, flags, dir_fd=root_fd)
            try:
                own = _fd_identity(actual_fd) == _fd_identity(expected_fd)
                return own, "own" if own else "resolves to another directory"
            finally:
                os.close(actual_fd)
        except OSError as exc:
            return False, f"configured hooks directory is unreadable: {exc}"
        finally:
            os.close(expected_fd)

    def _snapshot(self, entry: CheckoutEntry, checkout_fd: int) -> dict[str, Any]:
        path = self._require_sandboxed(entry)
        ident = _fd_identity(checkout_fd)
        top = self._git(checkout_fd, "rev-parse", "--show-toplevel").stdout.strip()
        try:
            top_ident = _identity(Path(top))
        except OSError as exc:
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: git toplevel is unreadable: {exc}") from None
        if top_ident != ident:
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: git toplevel does not equal the checkout root")
        origin = self._git(checkout_fd, "config", "--get", "remote.origin.url", check=False)
        if origin.returncode not in (0, 1):
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: remote.origin.url is unreadable")
        head = self._git(checkout_fd, "rev-parse", "HEAD").stdout.strip()
        dirty = bool(self._git(checkout_fd, "status", "--porcelain=v1", "--untracked-files=normal").stdout)
        hooks_result = self._git(checkout_fd, "config", "--local", "--get", "core.hooksPath", check=False)
        if hooks_result.returncode not in (0, 1):
            raise PantheonConfigLocalRefused(f"{entry.checkout_id}: core.hooksPath is unreadable")
        hooks_path = hooks_result.stdout.strip() if hooks_result.returncode == 0 else None
        modes = self._hook_modes(checkout_fd)
        own, own_detail = self._hooks_path_own(checkout_fd, hooks_path)
        manifest = None
        raw = self._read_regular_at(checkout_fd, "instance.yaml")
        if raw is not None:
            try:
                text = raw.decode("utf-8")
                valid, detail = _manifest_validity(text)
            except UnicodeDecodeError:
                valid, detail = False, "instance.yaml is not UTF-8"
            manifest = {"digest": hashlib.sha256(raw).hexdigest(), "valid": valid, "detail": detail}
        return {
            "path": path, "identity": ident, "origin": _norm(origin.stdout.strip()) if origin.returncode == 0 else None,
            "head": head, "dirty": dirty, "hooks_path": hooks_path, "hook_modes": modes,
            "hooks_path_own": own, "hooks_path_detail": own_detail,
            "hooks_active": own is True and all(modes.get(name) == "exec" for name in HOOK_NAMES),
            "manifest": manifest,
        }

    def _snapshot_once(self, entry: CheckoutEntry) -> dict[str, Any]:
        _path, fd = self._open_checkout(entry)
        try:
            snap = self._snapshot(entry, fd)
            if not self._path_still_names_fd(entry, fd):
                raise PantheonConfigLocalRefused(f"{entry.checkout_id}: checkout identity moved during observation")
            return snap
        finally:
            os.close(fd)

    @staticmethod
    def _fresh(record: Any, ident: dict[str, int]) -> bool:
        return isinstance(record, dict) and record.get("identity") == ident

    def _visible_record(self, state: dict[str, Any], key: str, cid: str, ident: dict[str, int]) -> dict[str, Any] | None:
        record = state[key].get(cid)
        if not self._fresh(record, ident):
            return None
        return {k: v for k, v in record.items() if k != "identity"}

    def observe(self, component: str, scope: str):
        state = self._load()
        out = {}
        for cid, entry in sorted(self._spec.checkouts.items()):
            try:
                snap = self._snapshot_once(entry)
            except FileNotFoundError:
                continue
            attestation = self._visible_record(state, "attestations", cid, snap["identity"])
            manifest_attestation = self._visible_record(state, "manifest_attestations", cid, snap["identity"])
            activation = self._visible_record(state, "hook_activations", cid, snap["identity"])
            stable = {
                "checkout_id": cid, "origin": snap["origin"], "hooks_path": snap["hooks_path"],
                "hook_modes": snap["hook_modes"],
            }
            out[cid] = {
                "hooks_path": snap["hooks_path"], "hooks_path_own": snap["hooks_path_own"],
                "hooks_path_detail": snap["hooks_path_detail"], "hook_modes": snap["hook_modes"],
                "hooks_active": snap["hooks_active"], "engine_hooks": activation is not None,
                "attestation": attestation, "manifest": snap["manifest"],
                "manifest_attestation": manifest_attestation,
                "evidence": dict(stable, observed_head=snap["head"]),
            }
        return {"checkouts": out}

    def _validate_shape(self, op) -> CheckoutEntry:
        if op.kind not in LIVE_KINDS:
            raise PantheonConfigLocalRefused(f"unsupported operation kind {op.kind}")
        entry = self._entry(op.target)
        if op.owner != entry.target_account:
            raise PantheonConfigLocalRefused(f"{op.target}: owner does not match the checkout spec")
        if op.desired.get("target_path") != entry.target_path or op.desired.get("update_policy") != entry.update_policy:
            raise PantheonConfigLocalRefused(f"{op.target}: desired checkout binding does not match the spec")
        return entry

    def _validate_op(self, op) -> tuple[CheckoutEntry, dict[str, Any], dict[str, Any]]:
        entry = self._validate_shape(op)
        snap = self._snapshot_once(entry)
        state = self._load()
        return entry, snap, state

    def _check_preflight(self, op, snap: dict[str, Any], state: dict[str, Any]) -> None:
        if snap["dirty"]:
            raise PantheonConfigLocalRefused("checkout is dirty")
        if op.kind == "repo.hooks-activate":
            planned = None if op.precondition.get("hooks_path") == "unset" else op.precondition.get("hooks_path")
            if snap["hooks_path"] != planned:
                raise PantheonConfigLocalRefused("core.hooksPath moved since the plan")
            if snap["hooks_path"] not in (None, HOOKS_PATH):
                raise PantheonConfigLocalRefused("core.hooksPath is already set; refusing to overwrite")
            missing = [name for name in HOOK_NAMES if snap["hook_modes"].get(name) == "missing"]
            if missing:
                raise PantheonConfigLocalRefused(f"expected hooks are missing: {', '.join(missing)}")
        elif op.kind == "pantheon-config.manifest-attest":
            manifest = snap["manifest"]
            if not isinstance(manifest, dict) or manifest.get("valid") is not True:
                raise PantheonConfigLocalRefused("manifest is absent or invalid")
            if manifest.get("digest") != op.desired.get("digest"):
                raise PantheonConfigLocalRefused("manifest changed since the plan")
            current = self._visible_record(state, "manifest_attestations", op.target, snap["identity"])
            prior = current.get("digest") if current is not None else "none"
            if prior != op.precondition.get("attestation"):
                raise PantheonConfigLocalRefused("manifest attestation moved since the plan")
        else:
            try:
                want = json.loads(op.desired["evidence"])
            except (KeyError, TypeError, ValueError):
                raise PantheonConfigLocalRefused("adopt evidence is malformed") from None
            stable = {"checkout_id": op.target, "origin": snap["origin"],
                      "hooks_path": snap["hooks_path"], "hook_modes": snap["hook_modes"]}
            if want != stable:
                raise PantheonConfigLocalRefused("adopt evidence changed since the plan")
            if not snap["hooks_active"] or not snap["origin"]:
                raise PantheonConfigLocalRefused("hooks are inactive or the managed origin is absent")
            current = self._visible_record(state, "attestations", op.target, snap["identity"])
            prior = "present" if current is not None else "none"
            if prior != op.precondition.get("attestation"):
                raise PantheonConfigLocalRefused("adopt attestation moved since the plan")

    def preflight(self, op) -> PreflightResult:
        try:
            _entry, snap, state = self._validate_op(op)
            self._check_preflight(op, snap, state)
        except Exception as exc:
            return PreflightResult(False, "refused", str(exc))
        return PreflightResult(True, self.name, "real checkout and durable state match the plan")

    def _intent(self, op, snap: dict[str, Any], state: dict[str, Any]) -> MutationRecord:
        cid = op.target
        if op.kind == "repo.hooks-activate":
            before = {"hooks_path": snap["hooks_path"] or "unset", "modes": _canonical(snap["hook_modes"]),
                      "identity": _canonical(snap["identity"]),
                      "activation": _canonical(state["hook_activations"].get(cid)) if cid in state["hook_activations"] else "none"}
            after = {"hooks_path": HOOKS_PATH, "modes": {name: "exec" for name in HOOK_NAMES}, "identity": snap["identity"]}
        else:
            key = "attestations" if op.kind.endswith("adopt-attest") else "manifest_attestations"
            before = {"record": _canonical(state[key].get(cid)) if cid in state[key] else "none",
                      "identity": _canonical(snap["identity"])}
            if op.kind.endswith("adopt-attest"):
                after = dict(json.loads(op.desired["evidence"]), observed_head=op.desired.get("observed_head"),
                             basis=op.desired.get("basis"), identity=snap["identity"])
            else:
                after = {"digest": op.desired["digest"], "identity": snap["identity"]}
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, _fingerprint(after))

    def rollback_intent(self, op) -> MutationRecord:
        _entry, snap, state = self._validate_op(op)
        return self._intent(op, snap, state)

    def _set_hook_modes(self, root_fd: int, modes: dict[str, str]) -> None:
        hooks_fd = self._open_hooks_dir(root_fd)
        try:
            for name, value in modes.items():
                flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(name, flags, dir_fd=hooks_fd)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise PantheonConfigLocalRefused(f"{name}: hook is not a regular file")
                    mode = stat.S_IMODE(st.st_mode)
                    os.fchmod(fd, mode | 0o111 if value == "exec" else mode & ~0o111)
                finally:
                    os.close(fd)
        finally:
            os.close(hooks_fd)

    def _restore_hooks(self, root_fd: int, mutation: MutationRecord) -> None:
        old = mutation.before["hooks_path"]
        if old == "unset":
            result = self._git(root_fd, "config", "--local", "--unset-all", "core.hooksPath", check=False)
            if result.returncode not in (0, 5):
                raise PantheonConfigLocalRefused("failed to restore unset core.hooksPath")
        else:
            self._git(root_fd, "config", "--local", "core.hooksPath", old)
        self._set_hook_modes(root_fd, json.loads(mutation.before["modes"]))

    def _apply_hooks(self, root_fd: int) -> None:
        self._git(root_fd, "config", "--local", "core.hooksPath", HOOKS_PATH)
        self._set_hook_modes(root_fd, {name: "exec" for name in HOOK_NAMES})

    def execute(self, op):
        entry = self._validate_shape(op)
        _path, root_fd = self._open_checkout(entry)
        try:
            snap = self._snapshot(entry, root_fd)
            before_state = self._load()
            self._check_preflight(op, snap, before_state)
            mutation = self._intent(op, snap, before_state)
            state = json.loads(json.dumps(before_state))
            cid = op.target
            if op.kind == "repo.hooks-activate":
                try:
                    self._apply_hooks(root_fd)
                    if not self._path_still_names_fd(entry, root_fd):
                        raise PantheonConfigLocalRefused("checkout identity moved during hook activation")
                    state["hook_activations"][cid] = {
                        "identity": snap["identity"], "fingerprint": mutation.after_fingerprint,
                    }
                    self._cas(before_state, state)
                except Exception as exc:
                    try:
                        self._restore_hooks(root_fd, mutation)
                    except Exception as restore:
                        raise PantheonConfigLocalRefused(
                            f"hook activation failed ({exc}); compensation failed ({restore})"
                        ) from None
                    raise PantheonConfigLocalRefused(f"hook activation failed and was compensated: {exc}") from None
                detail = "activated core.hooksPath and executable hook modes"
            else:
                if not self._path_still_names_fd(entry, root_fd):
                    raise PantheonConfigLocalRefused("checkout identity moved before attestation")
                key = "attestations" if op.kind.endswith("adopt-attest") else "manifest_attestations"
                if op.kind.endswith("adopt-attest"):
                    record = dict(json.loads(op.desired["evidence"]), observed_head=op.desired.get("observed_head"),
                                  basis=op.desired.get("basis"), identity=snap["identity"])
                    detail = "recorded real checkout adoption attestation"
                else:
                    record = {"digest": op.desired["digest"], "identity": snap["identity"]}
                    detail = "recorded real manifest attestation"
                state[key][cid] = record
                self._cas(before_state, state)
            return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, detail)
        finally:
            os.close(root_fd)

    def verify_operation(self, op):
        try:
            _entry, snap, state = self._validate_op(op)
            cid = op.target
            if op.kind == "repo.hooks-activate":
                rec = state["hook_activations"].get(cid)
                after = {"hooks_path": snap["hooks_path"], "modes": snap["hook_modes"], "identity": snap["identity"]}
                ok = (
                    snap["hooks_active"] and self._fresh(rec, snap["identity"])
                    and rec.get("fingerprint") == _fingerprint(after)
                )
            elif op.kind == "pantheon-config.manifest-attest":
                rec = state["manifest_attestations"].get(cid)
                ok = self._fresh(rec, snap["identity"]) and rec.get("digest") == op.desired.get("digest") and (
                    isinstance(snap["manifest"], dict) and snap["manifest"].get("valid") is True
                    and snap["manifest"].get("digest") == rec.get("digest")
                )
            else:
                rec = state["attestations"].get(cid)
                want = json.loads(op.desired["evidence"])
                ok = self._fresh(rec, snap["identity"]) and {key: rec.get(key) for key in STABLE} == want
            return OperationEvidence(op.operation_id, op.layer, op.kind, bool(ok),
                                     "postcondition holds" if ok else "postcondition drifted")
        except Exception as exc:
            return OperationEvidence(op.operation_id, op.layer, op.kind, False, str(exc))

    def _rollback_verdict(self, mutation, snap: dict[str, Any], state: dict[str, Any]) -> PreflightResult:
        if json.loads(mutation.before["identity"]) != snap["identity"]:
            return PreflightResult(False, "drifted", "checkout identity moved since the operation")
        cid = mutation.target
        if mutation.kind == "repo.hooks-activate":
            prior_activation = None if mutation.before["activation"] == "none" else json.loads(mutation.before["activation"])
            current_activation = state["hook_activations"].get(cid)
            prior_path = None if mutation.before["hooks_path"] == "unset" else mutation.before["hooks_path"]
            prior_modes = json.loads(mutation.before["modes"])
            if (snap["hooks_path"], snap["hook_modes"], current_activation) == (prior_path, prior_modes, prior_activation):
                return PreflightResult(True, "not-applied", "hooks and durable receipt are already at the preimage")
            after = {"hooks_path": snap["hooks_path"], "modes": snap["hook_modes"], "identity": snap["identity"]}
            expected_activation = {"identity": snap["identity"], "fingerprint": mutation.after_fingerprint}
            host_owned = _fingerprint(after) == mutation.after_fingerprint
            owned = host_owned and current_activation in (expected_activation, prior_activation)
            if host_owned and current_activation == prior_activation:
                return PreflightResult(
                    True, "owned", "exact host postimage with durable preimage (interrupted before receipt CAS)"
                )
        else:
            key = "attestations" if mutation.kind.endswith("adopt-attest") else "manifest_attestations"
            rec = state[key].get(cid)
            prior = None if mutation.before["record"] == "none" else json.loads(mutation.before["record"])
            if rec == prior:
                return PreflightResult(True, "not-applied", "durable attestation is already at the preimage")
            owned = isinstance(rec, dict) and _fingerprint(rec) == mutation.after_fingerprint
        return PreflightResult(owned, "owned" if owned else "drifted",
                               "exact operation postimage" if owned else "checkout or durable record moved")

    def can_rollback(self, mutation) -> PreflightResult:
        try:
            _entry, snap, state = self._validate_mutation(mutation)
            return self._rollback_verdict(mutation, snap, state)
        except Exception as exc:
            return PreflightResult(False, "drifted", str(exc))

    def _validate_mutation(self, mutation):
        entry = self._entry(mutation.target)
        if mutation.kind not in LIVE_KINDS or mutation.owner != entry.target_account:
            raise PantheonConfigLocalRefused("rollback receipt does not match this handler")
        return entry, self._snapshot_once(entry), self._load()

    def rollback_mutation(self, mutation) -> None:
        entry = self._entry(mutation.target)
        if mutation.kind not in LIVE_KINDS or mutation.owner != entry.target_account:
            raise PantheonConfigLocalRefused("rollback receipt does not match this handler")
        _path, root_fd = self._open_checkout(entry)
        try:
            snap = self._snapshot(entry, root_fd)
            before_state = self._load()
            verdict = self._rollback_verdict(mutation, snap, before_state)
            if verdict.classification == "not-applied":
                return
            if not verdict.ok:
                raise PantheonConfigLocalRefused(f"rollback refused ({verdict.classification}): {verdict.detail}")
            state = json.loads(json.dumps(before_state))
            cid = mutation.target
            if mutation.kind == "repo.hooks-activate":
                self._restore_hooks(root_fd, mutation)
                if not self._path_still_names_fd(entry, root_fd):
                    self._apply_hooks(root_fd)
                    raise PantheonConfigLocalRefused("checkout identity moved during rollback")
                prior = mutation.before["activation"]
                if prior == "none":
                    state["hook_activations"].pop(cid, None)
                else:
                    state["hook_activations"][cid] = json.loads(prior)
                try:
                    self._cas(before_state, state)
                except Exception:
                    self._apply_hooks(root_fd)
                    raise
            else:
                key = "attestations" if mutation.kind.endswith("adopt-attest") else "manifest_attestations"
                prior = mutation.before["record"]
                if prior == "none":
                    state[key].pop(cid, None)
                else:
                    state[key][cid] = json.loads(prior)
                if not self._path_still_names_fd(entry, root_fd):
                    raise PantheonConfigLocalRefused("checkout identity moved during rollback")
                self._cas(before_state, state)
        finally:
            os.close(root_fd)


def live_pantheon_config_local_handlers(checkouts_dir: Path, *, store: PantheonConfigStateStore | None):
    """Return the explicit live-handler tuple; production remains literal-dark."""

    if PANTHEON_CONFIG_LOCAL_EFFECTS_ENABLED is not True:
        raise LivePantheonConfigLocalDisabled(
            "pantheon-config local live effects are disabled by their source-level literal dark pin"
        )
    spec = load_checkout_spec(checkouts_dir)  # pragma: no cover - dark
    raise LivePantheonConfigLocalDisabled(
        f"live construction for {len(spec.by_logical_repo(LOGICAL_REPO))} checkout(s) belongs to T-3936"
    )  # pragma: no cover
