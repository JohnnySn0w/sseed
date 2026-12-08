"""SimulatedHostBackend: the engine's only host backend (ORG-080 §4 testability tier (a), D-T).

CI-only, zero privilege, nothing live. Why it cannot reach the real host:

1. It is the only backend the engine names. ``Engine.from_checkout`` builds it
   unless a caller injects a ``backend_factory`` (T-5940 S5); the dark live
   SEAT-scope backend lives outside engine/ (tools/germinate/seat_backend/), and
   the root backend is a later tranche (T-5084). The real pantheon-config git handler
   (components/pantheon_config_git.py, T-5133) is not registered by any
   component and actuates only inside a ``guard_sim_root``-vetted sandbox.
2. Host state is a JSON document under the simulated-host root. Op targets
   are opaque keys in that document (persona_installer's simulator model) and
   are never opened as paths.
3. Every engine store (run-state, admission claims, WAL, postboot marker, boot
   id) is a fixed child of that one root (``roots`` below); no engine module
   names a production path (``PRODUCTION_PREFIXES`` is the denylist, and the
   AST lint in tests/test_safety_lint.py enforces the rest).
4. ``guard_sim_root`` refuses production prefixes, git checkouts, non-empty
   directories without the sentinel, foreign ownership and a wrong mode.
5. It refuses to run as root.
6. Registry ``contract.module`` paths are contained: absolute paths, ``..``
   and anything resolving outside the checkout refuse (contract.py
   ``contained_module_path``), so a row cannot name arbitrary host code.

What this proof does NOT cover: component code. Planner modules run IN-PROCESS
in this CI tier (``planner.InProcessJsonPlannerRunner``), which is not a
sandbox and not the ORG-080 C5 confinement (the launcher's transient service,
deferred to T-3296 / T-5106). While a planner is imported and runs, a scoped
audit-hook guard refuses write-mode opens, filesystem mutation, process
creation, signals, socket connect/bind/send, thread start and sqlite3
connections, and fails the plan. It does not stop: reads of anything this uid
can read; native code (ctypes, a direct ``_posixsubprocess.fork_exec``)
making syscalls without audit events; ``os.mkfifo``, which emits no audit
event; writes through pre-opened descriptors; CPU and memory abuse; or a
planner switching the guard off from Python through ``PlannerGuard``
internals, since the guard is ordinary state in the same interpreter. A component's ``<id>_handlers.py`` is executor code (it actuates in the
simulation) and runs unguarded, like this module. Both are reviewed repo code.

Per-kind work goes through ``EffectHandler``s. ``InstallerFileHandler``
delegates ``mkdir`` and ``atomic-write`` to persona_installer's own
``SimulatedHostBackend`` (reuse, not a fork); a component registers handlers
for its own kinds through ``components.py`` (the T-5081 seam).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

from tools.germinate.op_registry import OpRegistry, load_op_registry
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.persona_installer import (
    EXECUTION_CONTEXT_ALL_IN_ONE,
    InstallOperation,
    MutationRecord,
    OperationEvidence,
    OperationFailed,
    PreflightResult,
)
from tools.persona_installer import SimulatedHostBackend as _InstallerSimulator

SENTINEL_NAME = "SIMULATED-HOST"
SENTINEL_BODY = b'{"schema":"pantheon-simulated-host/v0"}\n'
STATE_NAME = "sim-host-state.json"
STATE_SCHEMA = "pantheon-simulated-host-state/v0"
EVIDENCE_SCOPE = "simulated"
SIM_PRIVILEGE_CEILING: frozenset[str] = frozenset({"none", "seat", "root"})

#: Resolved roots under any of these are refused outright.
PRODUCTION_PREFIXES: tuple[str, ...] = (
    "/var/lib/pantheon",
    "/var/lib/pantheon-germinate",  # T-7445: the standing tree's production root
    "/run/pantheon",
    "/opt/pantheon",
    "/etc",
    "/home/post-office",
    "/proc",
    "/sys",
)
_STATE_PANTHEON = (".local", "state", "pantheon")
_SEAT_SCOPE_RE = re.compile(r"^seat-[a-z][a-z0-9_-]{0,31}\Z")

KILL_POINTS = ("after-intent", "after-execute", "after-receipt", "after-manifest", "after-record")


class BackendRefused(RuntimeError):
    """A host backend refused a root, scope or op (T-5940: the base the engine catches)."""


class ObservationRefused(BackendRefused):
    """A handler could not read what a plan or check observes (T-7712): the engine turns it into the typed
    ``observation-refused`` refusal. A component bridges its own read error to this; the engine never imports
    a component's exception."""


class SimRootRefused(BackendRefused):
    """The simulated-host root could point at something real; refused."""


class SimulatedKill(BaseException):
    """Simulated process death at a kill point. BaseException so no executor
    ``except Exception`` can catch it: on-disk state is left exactly as a real
    kill would leave it (ORG-080 D-X kill-injection)."""


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _write_sentinel(root: Path) -> None:
    fd = os.open(root / SENTINEL_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(SENTINEL_BODY)


def guard_sim_root(root: Path) -> Path:
    """Resolve and vet a simulated-host root, initializing it if new."""

    if os.geteuid() == 0:
        raise SimRootRefused("the simulated backend never runs as root")
    resolved = Path(os.path.realpath(root))
    text = str(resolved)
    for prefix in PRODUCTION_PREFIXES:
        if _under(text, prefix):
            raise SimRootRefused(f"{text} is under production prefix {prefix}")
    parts = resolved.parts
    for i in range(len(parts) - len(_STATE_PANTHEON) + 1):
        if tuple(parts[i : i + len(_STATE_PANTHEON)]) == _STATE_PANTHEON:
            raise SimRootRefused(f"{text} is inside a seat-scope pantheon state tree")
    for ancestor in (resolved, *resolved.parents):
        if (ancestor / ".git").exists():
            raise SimRootRefused(f"{text} is inside a git checkout ({ancestor})")
    if resolved.exists():
        st = resolved.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise SimRootRefused(f"{text} is not a directory")
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise SimRootRefused(f"{text} must be a mode-0700 directory owned by this uid")
        sentinel = resolved / SENTINEL_NAME
        if sentinel.exists():
            if sentinel.read_bytes() != SENTINEL_BODY:
                raise SimRootRefused(f"{sentinel} is not a simulated-host sentinel")
        elif any(resolved.iterdir()):
            raise SimRootRefused(f"{text} is non-empty and carries no {SENTINEL_NAME} sentinel")
        else:
            _write_sentinel(resolved)
    else:
        resolved.mkdir(mode=0o700)
        os.chmod(resolved, 0o700)
        _write_sentinel(resolved)
    return resolved


class EffectHandler(Protocol):
    """Per-kind host work: persona_installer's HostBackend method set, plus ``observe``."""

    kinds: frozenset[str]

    def observe(self, component: str, scope: str) -> Mapping[str, Any]: ...

    def preflight(self, op: InstallOperation) -> PreflightResult: ...

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]: ...

    def verify_operation(self, op: InstallOperation) -> OperationEvidence: ...

    def rollback_intent(self, op: InstallOperation) -> MutationRecord | None: ...

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult: ...

    def rollback_mutation(self, mutation: MutationRecord) -> str | None: ...

    def dump_state(self) -> Mapping[str, Any]: ...

    def load_state(self, state: Mapping[str, Any]) -> None: ...


@dataclass(frozen=True)
class ObservationContext:
    """Read-only inputs exposed to a component evidence reader.

    Deliberately contains no backend, runner, handler, mutable state, or effect port.
    """

    repo_root: Path
    run_state_root: Path
    instance: str
    observed_at: str
    operation_id: str | None = None


@dataclass(frozen=True)
class ObservationSnapshot:
    """Immutable, canonical observation data passed to snapshot-aware simulation hooks.

    The snapshot is data, not a capability: it carries no backend, reader, runner,
    handler, or mutable mapping.  Each decode returns a detached value.
    """

    component: str
    scope: str
    operation_id: str
    observed_at: str
    canonical: bytes

    @staticmethod
    def _encode(observed: Mapping[str, Any]) -> bytes:
        return json.dumps(
            dict(observed), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8") + b"\n"

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, str) and value
            for value in (self.component, self.scope, self.operation_id, self.observed_at)
        ) or not isinstance(self.canonical, bytes):
            raise BackendRefused("observation snapshot metadata is malformed")
        try:
            value = json.loads(self.canonical)
            canonical = self._encode(value)
        except (TypeError, UnicodeDecodeError, ValueError) as exc:
            raise BackendRefused(f"observation snapshot is unreadable: {exc}") from None
        if not isinstance(value, dict) or canonical != self.canonical:
            raise BackendRefused("observation snapshot bytes are not a canonical object")

    @classmethod
    def from_mapping(
        cls,
        *,
        component: str,
        scope: str,
        operation_id: str,
        observed_at: str,
        observed: Mapping[str, Any],
    ) -> "ObservationSnapshot":
        try:
            canonical = cls._encode(observed)
        except (TypeError, ValueError) as exc:
            raise BackendRefused(f"observation snapshot is not canonical JSON: {exc}") from None
        return cls(component, scope, operation_id, observed_at, canonical)

    def observed(self) -> dict[str, Any]:
        try:
            value = json.loads(self.canonical)
        except (UnicodeDecodeError, ValueError) as exc:
            raise BackendRefused(f"observation snapshot is unreadable: {exc}") from None
        if not isinstance(value, dict):
            raise BackendRefused("observation snapshot is not an object")
        return value


class EvidenceReader(Protocol):
    """Observation-only component extension, independent of effect kinds."""

    name: str
    component: str
    tier: str

    def observe(self, context: ObservationContext, scope: str) -> Mapping[str, Any]: ...


class InstallerFileHandler:
    """``mkdir`` / ``atomic-write`` via persona_installer's simulator (shared entries)."""

    kinds = frozenset({"mkdir", "atomic-write"})
    name = "installer-files"

    def __init__(self) -> None:
        self._sim = _InstallerSimulator(evidence_scope=EVIDENCE_SCOPE)

    def observe(self, component: str, scope: str) -> Mapping[str, Any]:
        return {"entries": {k: dict(v) for k, v in sorted(self._sim.entries.items())}}

    def preflight(self, op: InstallOperation) -> PreflightResult:
        return self._sim.preflight(op)

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]:
        return self._sim.execute(op, EXECUTION_CONTEXT_ALL_IN_ONE)

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        return self._sim.verify_operation(op)

    def rollback_intent(self, op: InstallOperation) -> MutationRecord:
        # The installer simulator's own rollback_intent covers timer-enable
        # only; for files the write-ahead inverse is the current entry plus
        # the fingerprint the op will leave, so installer can_rollback can
        # tell not-applied / owned / drifted for an intent with no receipt.
        before = dict(self._sim.entries.get(op.target, {"state": "absent"}))
        if op.kind == "mkdir":
            after = "directory"
        else:
            after = hashlib.sha256(op.desired.get("content", "").encode("utf-8")).hexdigest()
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, before, after)

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        return self._sim.can_rollback(mutation)

    def rollback_mutation(self, mutation: MutationRecord) -> None:
        self._sim.rollback_mutation(mutation)

    def seed(self, target: str, content: str) -> None:
        self._sim.seed_file(target, content)

    def dump_state(self) -> Mapping[str, Any]:
        return {"entries": self._sim.entries, "events": self._sim.events}

    def load_state(self, state: Mapping[str, Any]) -> None:
        self._sim.entries = {k: dict(v) for k, v in state.get("entries", {}).items()}
        self._sim.events = list(state.get("events", []))


class HostBackend(Protocol):
    """What the engine calls on a host backend (T-5940 S5, the selection seam).

    ``SimulatedHostBackend`` (below) and the dark live seat backend
    (tools/germinate/seat_backend/backend.py) satisfy it structurally.
    ``privilege_ceiling`` (the op privileges the backend may actuate) and
    ``bound_account`` (the one owner it serves, or None for any) are the
    interface the S7 actuation-time privilege check (T-5941) reads. A backend
    may also declare an optional ``service_account`` (a system-scope service
    identity; read via getattr default None, T-6758): see engine/privilege.py
    C4/C6/C7."""

    root: Path
    op_registry: OpRegistry
    loaded_op_registry_digest: str
    evidence_scope: str
    privilege_ceiling: frozenset[str]
    bound_account: str | None

    @property
    def gates_root(self) -> Path: ...

    @property
    def postboot_marker_path(self) -> Path: ...

    @property
    def boot_id_path(self) -> Path: ...

    def validate_scope(self, scope: str) -> str: ...

    def run_state_root(self, scope: str) -> Path: ...

    def ensure_run_state_root(self, scope: str) -> Path: ...

    def handles(self, kind: str) -> bool: ...

    def checkpoint(self, point: str, op_id: str) -> None: ...

    def observe(self, component: str, scope: str, kinds: frozenset[str]) -> dict[str, Any]: ...

    def preflight(self, op: InstallOperation) -> PreflightResult: ...

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]: ...

    def verify_operation(self, op: InstallOperation) -> OperationEvidence: ...

    def rollback_intent(self, op: InstallOperation) -> MutationRecord | None: ...

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult: ...

    def rollback_mutation(self, mutation: MutationRecord) -> str | None: ...


@dataclass
class Faults:
    """Simulation-only fault injection. ``fail``: op ids whose execute raises
    OperationFailed; ``rollback_fail``: op ids whose rollback raises;
    ``kill``: (op_id, point) at which the process 'dies'."""

    fail: set[str] = field(default_factory=set)
    rollback_fail: set[str] = field(default_factory=set)
    kill: tuple[str, str] | None = None


class SimulatedHostBackend:
    #: T-6738: the published-standing tree this backend may READ (engine/standing.py; None = off). Opt-in: a test
    #: that wants the cross-principal read sets it (or hands the Engine a StandingConfig); nothing else changes.
    standing_root: Path | None = None

    def __init__(
        self,
        root: Path,
        *,
        op_registry: OpRegistry | None = None,
        handlers: tuple[Any, ...] = (),
        evidence_readers: tuple[Any, ...] = (),
    ) -> None:
        self.root = guard_sim_root(root)
        # ORG-082 build step 2: capture the op-registry digest at this load path.
        self.op_registry = op_registry if op_registry is not None else load_op_registry()
        self.loaded_op_registry_digest = self.op_registry.digest
        self.evidence_scope = EVIDENCE_SCOPE
        #: T-5940: the S7 interface (HostBackend); the simulation models every privilege and owner.
        self.privilege_ceiling = SIM_PRIVILEGE_CEILING
        self.bound_account: str | None = None
        self.faults = Faults()
        self._handlers: dict[str, Any] = {}
        self._by_kind: dict[str, Any] = {}
        self._evidence_readers: dict[str, list[Any]] = {}
        for handler in (InstallerFileHandler(), *handlers):
            self.register_handler(handler)
        for reader in evidence_readers:
            self.register_evidence_reader(reader)
        self._load()

    # --- roots (every engine store is a fixed child of the one root) -------

    @property
    def gates_root(self) -> Path:
        return self.root / "gates"

    @property
    def postboot_marker_path(self) -> Path:
        return self.root / "run" / "postboot-complete.marker"

    @property
    def boot_id_path(self) -> Path:
        return self.root / "boot-id"

    @staticmethod
    def validate_scope(scope: str) -> str:
        if scope != "system" and not _SEAT_SCOPE_RE.match(scope):
            raise SimRootRefused(f"scope {scope!r} is neither 'system' nor 'seat-<account>'")
        return scope

    def run_state_root(self, scope: str) -> Path:
        """Pure path computation (read-only verbs use it); ``ensure_run_state_root`` creates."""

        if self.validate_scope(scope) == "system":
            return self.root / "run-state"
        return self.root / "seat-state" / scope / "run-state"

    def ensure_run_state_root(self, scope: str) -> Path:
        root = self.run_state_root(scope)
        for path in reversed(root.parents):
            if self.root in path.parents and not path.exists():
                path.mkdir(mode=0o700)
                os.chmod(path, 0o700)
        return root

    # --- handlers ----------------------------------------------------------

    def register_handler(self, handler: Any) -> None:
        name = getattr(handler, "name", type(handler).__name__)
        snapshot_hooks = (
            "preflight_with_observation",
            "execute_with_observation",
            "verify_operation_with_observation",
        )
        exposed = [hook for hook in snapshot_hooks if callable(getattr(handler, hook, None))]
        if exposed and len(exposed) != len(snapshot_hooks):
            raise ValueError(f"handler {name!r} must implement every observation-snapshot hook or none")
        bind = getattr(handler, "bind_backend", None)
        if bind is not None:  # T-5106: optional; a handler that must run on the simulated backend only refuses here
            bind(self)
        for kind in handler.kinds:
            if kind in self._by_kind:
                raise ValueError(f"kind {kind!r} already has a handler")
            if self.op_registry.get(kind) is None:
                raise ValueError(f"handler {name!r} serves {kind!r}, which is not an op-registry kind")
            self._by_kind[kind] = handler
        self._handlers[name] = handler

    def handler(self, kind: str) -> Any:
        try:
            return self._by_kind[kind]
        except KeyError:
            raise OperationFailed(f"simulated backend has no handler for kind {kind!r}") from None

    def handles(self, kind: str) -> bool:
        return kind in self._by_kind

    def register_evidence_reader(self, reader: Any) -> None:
        name = getattr(reader, "name", type(reader).__name__)
        component = getattr(reader, "component", None)
        if getattr(reader, "tier", None) != "planning" or not isinstance(component, str) or not component:
            raise ValueError(f"evidence reader {name!r} must declare tier='planning' and a component")
        forbidden = ("kinds", "preflight", "execute", "verify_operation", "rollback_intent", "can_rollback", "rollback_mutation")
        exposed = [attr for attr in forbidden if hasattr(reader, attr)]
        if exposed:
            raise ValueError(f"evidence reader {name!r} exposes effect authority: {exposed}")
        self._evidence_readers.setdefault(component, []).append(reader)

    def observe_evidence(self, component: str, scope: str, context: ObservationContext) -> dict[str, Any]:
        self.validate_scope(scope)
        out: dict[str, Any] = {}
        for reader in self._evidence_readers.get(component, ()):
            name = getattr(reader, "name", type(reader).__name__)
            if name in out:
                raise BackendRefused(f"duplicate evidence reader observation name {name!r}")
            try:
                value = reader.observe(context, scope)
            except Exception as exc:
                raise BackendRefused(f"evidence reader {name!r} refused: {type(exc).__name__}: {exc}") from None
            if not isinstance(value, Mapping):
                raise BackendRefused(f"evidence reader {name!r} returned a non-mapping")
            out[name] = dict(value)
        return out

    # --- persistence -------------------------------------------------------

    def _state_path(self) -> Path:
        return self.root / STATE_NAME

    def _load(self) -> None:
        path = self._state_path()
        if not path.exists():
            return
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schema") != STATE_SCHEMA:
            raise SimRootRefused(f"{path} is not {STATE_SCHEMA}")
        for name, state in doc.get("handlers", {}).items():
            if name in self._handlers:
                self._handlers[name].load_state(state)

    def save(self) -> None:
        doc = {"schema": STATE_SCHEMA, "handlers": {n: h.dump_state() for n, h in sorted(self._handlers.items())}}
        tmp = self.root / f".{STATE_NAME}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._state_path())

    # --- simulated host lifecycle -------------------------------------------

    def simulate_boot(self, boot_id: str = "00000000-0000-4000-8000-000000000001") -> None:
        fd = os.open(self.boot_id_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(boot_id + "\n")
        os.chmod(self.boot_id_path, 0o600)

    def simulate_postboot(self) -> None:
        """What germinate-postboot.service does on a real host: mark this boot complete."""

        if not self.boot_id_path.exists():
            self.simulate_boot()
        run_dir = self.postboot_marker_path.parent
        if not run_dir.exists():
            run_dir.mkdir(mode=0o700)
            os.chmod(run_dir, 0o700)
        boot_id = _marker.current_boot_id(self.boot_id_path)
        _marker.write_marker(boot_id, self.postboot_marker_path)

    def seed_file(self, target: str, content: str) -> None:
        self._handlers[InstallerFileHandler.name].seed(target, content)
        self.save()

    def entry(self, target: str) -> Mapping[str, Any] | None:
        entries = self._handlers[InstallerFileHandler.name].dump_state()["entries"]
        return entries.get(target)

    def checkpoint(self, point: str, op_id: str) -> None:
        if self.faults.kill == (op_id, point):
            raise SimulatedKill(f"simulated kill at {point} of {op_id}")

    # --- HostBackend surface, dispatched by kind ----------------------------

    def observe(self, component: str, scope: str, kinds: frozenset[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        seen: set[int] = set()
        for kind in sorted(kinds):
            handler = self._by_kind.get(kind)
            if handler is None or id(handler) in seen:
                continue
            seen.add(id(handler))
            out[getattr(handler, "name", type(handler).__name__)] = handler.observe(component, scope)
        return out

    def preflight(self, op: InstallOperation) -> PreflightResult:
        return self.handler(op.kind).preflight(op)

    def supports_observation_snapshot(self, kind: str) -> bool:
        handler = self.handler(kind)
        return all(
            callable(getattr(handler, hook, None))
            for hook in (
                "preflight_with_observation",
                "execute_with_observation",
                "verify_operation_with_observation",
            )
        )

    def preflight_with_observation(
        self, op: InstallOperation, observation: ObservationSnapshot
    ) -> PreflightResult:
        return self.handler(op.kind).preflight_with_observation(op, observation)

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]:
        if op.operation_id in self.faults.fail:
            raise OperationFailed(f"injected failure executing {op.operation_id}")
        result = self.handler(op.kind).execute(op)
        self.save()
        return result

    def execute_with_observation(
        self, op: InstallOperation, observation: ObservationSnapshot
    ) -> tuple[MutationRecord, OperationEvidence]:
        if op.operation_id in self.faults.fail:
            raise OperationFailed(f"injected failure executing {op.operation_id}")
        result = self.handler(op.kind).execute_with_observation(op, observation)
        self.save()
        return result

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        return self.handler(op.kind).verify_operation(op)

    def verify_operation_with_observation(
        self, op: InstallOperation, observation: ObservationSnapshot
    ) -> OperationEvidence:
        return self.handler(op.kind).verify_operation_with_observation(op, observation)

    def on_halted(self, run_id: str, op: InstallOperation, exc: BaseException) -> None:
        """T-5868 Phase B: the engine calls this after an escalating halt is durable. Optional on a
        handler: one without ``on_halted`` is a no-op. A raise propagates to the engine, which pages."""
        hook = getattr(self.handler(op.kind), "on_halted", None)
        if hook is not None:
            hook(run_id, op, exc)
            self.save()

    def rollback_intent(self, op: InstallOperation) -> MutationRecord | None:
        return self.handler(op.kind).rollback_intent(op)

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        return self.handler(mutation.kind).can_rollback(mutation)

    def can_rollback_for_run(self, mutation: MutationRecord, run_id: str) -> PreflightResult:
        """Optional run-aware classification for annotations carrying an engine run id."""

        handler = self.handler(mutation.kind)
        hook = getattr(handler, "can_rollback_for_run", None)
        return hook(mutation, run_id) if hook is not None else handler.can_rollback(mutation)

    def rollback_mutation(self, mutation: MutationRecord) -> str | None:
        if mutation.operation_id in self.faults.rollback_fail:
            raise OperationFailed(f"injected failure rolling back {mutation.operation_id}")
        try:
            observed = self.handler(mutation.kind).rollback_mutation(mutation)  # T-6850: an optional str, else None
        except BaseException as exc:
            # an undo that changed the simulated host and then raised (T-5830 R2-1) must
            # leave that partial change durable, as a real host would. If that save also
            # fails, the ORIGINAL exception still surfaces (review R3-2): it may be an
            # EscalatingRollbackStop the engine must mark and page; the save error rides
            # along as a note.
            try:
                self.save()
            except Exception as save_exc:  # noqa: BLE001 -- never let it mask the undo's own failure
                exc.add_note(f"simulated host save after the failed undo also failed: {type(save_exc).__name__}: {save_exc}")
            raise
        self.save()
        return observed if isinstance(observed, str) else None
