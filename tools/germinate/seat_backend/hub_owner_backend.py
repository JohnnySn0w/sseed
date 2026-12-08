"""``LiveHubOwnerBackend``: the engine's live HUB-OWNER mailbox backend (T-6735, T-6167 F2). DARK.

Arc intent: let a germinate seat install provision a NEW seat's mailbox dir and ACL, as the
mailbox hub owner, so harness-manager's mailbox dependency is satisfiable for real once the
T-6305 live flip happens (ORG-080). This module lands the path dark; nothing selects it.

Shape. It satisfies ``tools.germinate.engine.backend.HostBackend`` and is injected with
``Engine.from_checkout(None, ..., backend_factory=live_hub_owner_factory(...))``. It mirrors
``LiveSeatBackend`` (backend.py): a pure core (``_HubOwnerBackendCore``) plus ONE gated
production subclass whose constructor is the dark gate.

Two literal pins, both checked before ANY I/O (no binding lookup, passwd read, manifest load,
store read, runner call or stat): ``HUB_OWNER_PROVISION_ENABLED`` (this module, a literal
``False`` pinned by an AST test; no env override) and then
``mailbox_handlers.MAILBOX_EFFECTS_ENABLED is True`` (the lifecycle core's own pin).

Identity: a typed seam, NEVER setuid. The process must already BE the manifest hub owner:
not root, its account equals ``ctx.hub_owner``, and the state root is inside that account's
home. Otherwise refuse. The backend never changes identity.

Scoping: ONE named seat. The seat must be in instance.yaml with a non-empty account, uid
within the fleet range (>= 1000, <= MAX_FLEET_UID), and must not itself be the hub owner. The
lifecycle core is built with exactly ONE binding, so observe, the planner's view, the ACL
snapshot and every op can only ever cover that seat's box. Scope ``system`` and component
``mailbox`` only. Only ``mailbox.maildir-provision`` and ``mailbox.maildir-acl-converge`` are
routed; every verb refuses BEFORE the core when the kind is not routed, the op-registry
privilege is not ``seat``, the owner is not the hub owner, or the target / desired persona is
not the bound seat (exact ``maildir:<seat>`` / ``maildir-acl:<seat>``).

Engine privilege split (engine/privilege.py C4/C7, T-6758): ``bound_account`` is ``None`` and
``privilege_ceiling`` is ``{"seat"}``. A backend BOUND to an account admits only privilege ``none``
in the ``system`` scope (C4), which would refuse every op here. Instead this backend declares
``service_account`` (the hub owner), so the engine itself admits only the system scope (C4) and only
ops owned by the hub owner (C7), at plan time and at actuation. The backend KEEPS its own owner and
persona refusal as defense in depth, pinned by tests.

Sole-wake seats (T-6743): the wake unit is the seat account's own act, so it is NOT in this
backend's plans. The ``mailbox`` planner emits only hub kinds in the system scope, and the unit is
planned by the ``mailbox-wake`` component in scope ``seat-<account>`` and served by the seat's own
backend (``LiveSeatBackend`` plus ``mailbox_handlers.LiveSeatWakeUnitHandler``). The engine takes one
backend per run and a backend never changes identity, so the split is by scope. This backend still
routes no wake kind.

Planner seam: the lifecycle core reports its observation under ``mailbox-live-dark`` and with
empty ``evidence``, but the planner (components/mailbox.py) reads ``observed["mailbox-organ"]``
and ``evidence["report_sha256"]``. ``observe`` here re-keys to ``P.HANDLER`` and fills the
evidence from the core's own verify report (read-only, derived data).
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Final, Mapping, Sequence

from tools._organ_lifecycle import CommandRunner
from tools.germinate.components import mailbox as P
from tools.germinate.components import mailbox_legacy as LEGACY
from tools.germinate.engine.backend import BackendRefused
from tools.germinate.op_registry import OpRegistry
from tools.germinate.planner_sandbox.postboot import marker as _marker
from tools.persona_installer import (
    InstallOperation,
    MutationRecord,
    OperationEvidence,
    OperationFailed,
    PreflightResult,
)

from . import mailbox_handlers as MH
from .ports import STANDING_ROOT
from .shared_gates import SharedGates, verify_leaf

HUB_OWNER_PROVISION_ENABLED: Final = False

EVIDENCE_SCOPE = "live-hub-owner"
PRIVILEGE_CEILING: frozenset[str] = frozenset({"seat"})
SYSTEM_SCOPE = "system"
COMPONENT = "mailbox"
#: Exactly the two hub-owner maildir kinds, with the exact target prefix each carries.
_TARGET_PREFIX: Mapping[str, str] = {
    "mailbox.maildir-provision": "maildir:",
    "mailbox.maildir-acl-converge": "maildir-acl:",
}
ROUTED_KINDS: frozenset[str] = frozenset(_TARGET_PREFIX)
_INSTALLER_SEAT_PRIVILEGE = "unprivileged"
#: Restated from components/harness_manager_root.MAX_FLEET_UID (that module is a component and is
#: not imported here; a test pins the two equal). MIN is the same 1000 the fleet uses.
MIN_FLEET_UID: Final = 1000
MAX_FLEET_UID: Final = 60000


class HubOwnerBackendRefused(BackendRefused):
    """The live hub-owner backend refused an identity, binding, scope or op."""


class HubOwnerProvisionDisabled(RuntimeError):
    """A literal dark pin is off (T-6735 lands dark)."""


@dataclass(frozen=True)
class HubOwnerIdentity:
    seat_persona: str
    seat_account: str
    hub_owner: str
    uid: int  # the hub owner process uid (never changed)
    home: Path
    state_root: Path
    ctx: Any  # the manifest MailboxContext
    binding: Any  # the ONE manifest PersonaBinding of the named seat


def _default_binding(persona: str) -> Mapping[str, Any]:
    from tools import agent_role_map

    return agent_role_map.instance_binding(persona)


def _default_state_root(default: Path) -> Path:
    return default


def resolve_hub_owner_identity(
    seat_persona: str,
    *,
    load_context: Callable[[], tuple[Any, Sequence[Any]]],
    binding: Callable[[str], Mapping[str, Any]] = _default_binding,
    pwnam: Callable[[str], Any] = pwd.getpwnam,
    getpwuid: Callable[[int], Any] = pwd.getpwuid,
    euid: Callable[[], int] = os.geteuid,
    state_root: Callable[[Path], Path] = _default_state_root,
) -> HubOwnerIdentity:
    """Bind ``seat_persona`` as a seat this process (the hub owner) provisions a mailbox for.
    Cheapest refusals first; the manifest is read only after the instance checks pass."""

    uid = euid()
    if uid == 0:
        raise HubOwnerBackendRefused("the live hub-owner backend never runs as root")
    account = (binding(seat_persona) or {}).get("account")
    if not isinstance(account, str) or not account:
        raise HubOwnerBackendRefused(f"{seat_persona!r} has no instance.yaml account binding")
    try:
        seat_pw = pwnam(account)
    except KeyError:
        raise HubOwnerBackendRefused(f"account {account!r} of {seat_persona!r} does not exist") from None
    if seat_pw.pw_uid < MIN_FLEET_UID or seat_pw.pw_uid > MAX_FLEET_UID:
        raise HubOwnerBackendRefused(
            f"account {account!r} (uid {seat_pw.pw_uid}) is outside the fleet range {MIN_FLEET_UID}..{MAX_FLEET_UID}"
        )
    ctx, bindings = load_context()
    manifest = {b.persona: b for b in bindings}.get(seat_persona)
    if manifest is None or manifest.account != account:
        raise HubOwnerBackendRefused(f"{seat_persona!r} is not manifest-bound to account {account!r}")
    if account == ctx.hub_owner:
        raise HubOwnerBackendRefused(f"{seat_persona!r} is the hub owner account {account!r}; it is not a seat to provision")
    try:
        proc_pw = getpwuid(uid)
    except KeyError:
        raise HubOwnerBackendRefused(f"uid {uid} has no passwd entry") from None
    if proc_pw.pw_name != ctx.hub_owner:
        raise HubOwnerBackendRefused(
            f"this process runs as {proc_pw.pw_name!r}; the manifest hub owner is {ctx.hub_owner!r} (never setuid)"
        )
    home = Path(os.path.realpath(proc_pw.pw_dir))
    root = Path(os.path.realpath(state_root(home / ".local" / "state" / "pantheon")))
    if home not in root.parents:
        raise HubOwnerBackendRefused(f"state root {root} is outside the hub owner's home {home}")
    return HubOwnerIdentity(seat_persona, account, ctx.hub_owner, uid, home, root, ctx, manifest)


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class _HubOwnerBackendCore:
    """The backend for one named seat. No pin check here: ``LiveHubOwnerBackend`` is the only
    production subclass and its constructor is the dark gate (structural test)."""

    def __init__(
        self, identity: HubOwnerIdentity, core: Any, *, op_registry: OpRegistry, shared_gates: SharedGates | None = None
    ) -> None:
        for kind in sorted(ROUTED_KINDS):
            entry = op_registry.get(kind)
            if entry is None or entry.privilege != "seat":
                raise HubOwnerBackendRefused(f"{kind!r} is not a seat-privilege op-registry kind")
        if set(getattr(core, "bindings", {})) != {identity.seat_persona}:
            raise HubOwnerBackendRefused("the lifecycle core must be bound to exactly the one named seat")
        self.identity = identity
        self.core = core
        #: T-6808 (ORG-080 C1): admission claims live in ONE shared tree, not the hub owner's home.
        self.shared_gates = shared_gates or SharedGates()
        self.root = Path(identity.state_root) / "germinate"
        self.op_registry = op_registry
        self.loaded_op_registry_digest = op_registry.digest
        self.evidence_scope = EVIDENCE_SCOPE
        self.privilege_ceiling = PRIVILEGE_CEILING
        self.bound_account: str | None = None  # see the module docstring: C4/C7 split
        self.service_account: str | None = identity.hub_owner  # engine C4/C7 (T-6758)
        #: T-6738: read-only view of the published-standing tree (host-substrate is root's; None = off). The hub-owner
        #: account for a ``service:hub-owner`` writer is this backend's own ``service_account`` (one resolver).
        self.standing_root: Path | None = STANDING_ROOT
        self.standing_hub_owner: Callable[[], str] = lambda: identity.hub_owner

    # --- roots (the hub owner's own state tree) --------------------------------

    #: T-6808: the engine must not lazily bootstrap this backend's gate leaves (it verifies them pre-laid).
    gates_root_is_shared = True

    @property
    def gates_root(self) -> Path:
        return self.shared_gates.root

    def verify_gates_leaf(self, instance: str, component: str) -> None:
        verify_leaf(self.shared_gates, instance, component)

    @property
    def postboot_marker_path(self) -> Path:
        return _marker.MARKER_PATH

    @property
    def boot_id_path(self) -> Path:
        return _marker.BOOT_ID_PATH

    def validate_scope(self, scope: str) -> str:
        if scope != SYSTEM_SCOPE:
            raise HubOwnerBackendRefused(f"scope {scope!r}: this backend serves only {SYSTEM_SCOPE!r}")
        return scope

    def run_state_root(self, scope: str) -> Path:
        self.validate_scope(scope)
        return self.root / "run-state"

    def ensure_run_state_root(self, scope: str) -> Path:
        root = self.run_state_root(scope)
        state_root = Path(self.identity.state_root)
        if state_root.is_symlink() or not state_root.is_dir():
            raise HubOwnerBackendRefused(f"the hub owner state root {state_root} does not exist or is not a directory")
        path = self.root
        chain = [path]
        for part in root.relative_to(self.root).parts:
            path = path / part
            chain.append(path)
        for path in chain:
            if path.is_symlink():
                raise HubOwnerBackendRefused(f"{path} is a symlink")
            if not path.exists():
                path.mkdir(mode=0o700)
                os.chmod(path, 0o700)
            elif not stat.S_ISDIR(path.lstat().st_mode):
                raise HubOwnerBackendRefused(f"{path} is not a directory")
        return root

    def checkpoint(self, point: str, op_id: str) -> None:
        """Kill injection is simulation-only."""

    # --- admission ---------------------------------------------------------------

    def handles(self, kind: str) -> bool:
        return kind in ROUTED_KINDS

    def _refusal(self, kind: str, owner: str, target: str, installer_privilege: str | None,
                 desired: Any = None, check_desired: bool = False) -> str | None:
        """Why an op may not reach the core here (None = admissible)."""

        persona = self.identity.seat_persona
        if kind not in ROUTED_KINDS:
            return f"{kind!r} is not routed by the hub-owner backend (only {sorted(ROUTED_KINDS)})"
        entry = self.op_registry.get(kind)
        if entry is None or entry.privilege != "seat":
            return f"{kind!r} is not a seat-privilege op-registry kind"
        if installer_privilege is not None and installer_privilege != _INSTALLER_SEAT_PRIVILEGE:
            return f"{kind!r} carries installer privilege {installer_privilege!r}, not {_INSTALLER_SEAT_PRIVILEGE!r}"
        if owner != self.identity.hub_owner:
            return f"op owner {owner!r} is not the hub owner {self.identity.hub_owner!r}"
        if target != _TARGET_PREFIX[kind] + persona:
            return f"target {target!r} is not {_TARGET_PREFIX[kind] + persona!r}; this backend is bound to {persona!r}"
        if check_desired and not (isinstance(desired, Mapping) and desired.get("persona") == persona):
            return f"desired persona is not the bound seat {persona!r}"
        return None

    def _op_refusal(self, op: InstallOperation) -> str | None:
        return self._refusal(op.kind, op.owner, op.target, getattr(op, "privilege", None),
                             getattr(op, "desired", None), check_desired=True)

    def _mutation_refusal(self, mutation: MutationRecord) -> str | None:
        return self._refusal(mutation.kind, mutation.owner, mutation.target, None)

    def _admit(self, op: InstallOperation) -> Any:
        reason = self._op_refusal(op)
        if reason is not None:
            raise OperationFailed(f"refused: {reason}")
        return self.core

    # --- HostBackend surface -------------------------------------------------------

    def observe(self, component: str, scope: str, kinds: frozenset[str]) -> dict[str, Any]:
        self.validate_scope(scope)
        if component != COMPONENT:
            raise HubOwnerBackendRefused(f"component {component!r}: this backend serves only {COMPONENT!r}")
        if not (set(kinds) & ROUTED_KINDS):
            return {}
        observed = dict(self.core.observe(component, scope))
        report = (observed.get("verify") or {}).get("report")
        observed["evidence"] = {
            "verify_rc": str((observed.get("verify") or {}).get("rc")),
            "report_sha256": _sha(report),
        }
        return {P.HANDLER: observed}

    def preflight(self, op: InstallOperation) -> PreflightResult:
        reason = self._op_refusal(op)
        if reason is not None:
            return PreflightResult(False, "refused", reason)
        return self.core.preflight(op)

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]:
        return self._admit(op).execute(op)

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        return self._admit(op).verify_operation(op)

    def rollback_intent(self, op: InstallOperation) -> MutationRecord | None:
        return self._admit(op).rollback_intent(op)

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        reason = self._mutation_refusal(mutation)
        if reason is not None:
            return PreflightResult(False, "refused", reason)
        return self.core.can_rollback(mutation)

    def rollback_mutation(self, mutation: MutationRecord) -> None:
        reason = self._mutation_refusal(mutation)
        if reason is not None:
            raise OperationFailed(f"refused: {reason}")
        self.core.rollback_mutation(mutation)


class LiveHubOwnerBackend(_HubOwnerBackendCore):
    """The live backend for ONE new seat's mailbox. DARK: refuses to construct while the pin is off."""

    def __init__(
        self,
        seat_persona: str,
        runner: CommandRunner,
        *,
        op_registry: OpRegistry,
        host_identity: Any,
        store: Any,
        manifest_path: Path,
        repo_root: Path,
    ) -> None:
        if HUB_OWNER_PROVISION_ENABLED is not True:
            raise HubOwnerProvisionDisabled(
                "hub-owner mailbox provisioning is disabled (T-6735 lands dark; a reviewed flip of "
                "HUB_OWNER_PROVISION_ENABLED at a supervised first fire, with T-6305)"
            )
        if MH.MAILBOX_EFFECTS_ENABLED is not True:
            raise HubOwnerProvisionDisabled("the mailbox lifecycle effects pin (MAILBOX_EFFECTS_ENABLED) is off")
        identity = resolve_hub_owner_identity(  # pragma: no cover - unreachable while dark
            seat_persona, load_context=lambda: LEGACY.load_context(manifest_path, repo_root)
        )
        core = MH._MailboxLifecycleCore(  # pragma: no cover - unreachable while dark
            identity.ctx, (identity.binding,), runner=runner, host_identity=host_identity, store=store,
            current_account=identity.hub_owner, home=identity.home,
        )
        super().__init__(identity, core, op_registry=op_registry)  # pragma: no cover


def live_hub_owner_factory(
    seat_persona: str,
    runner: CommandRunner,
    *,
    host_identity: Any,
    store: Any,
    manifest_path: Path,
    repo_root: Path,
) -> Callable[[OpRegistry, tuple[Any, ...]], LiveHubOwnerBackend]:
    """A ``backend_factory`` for ``Engine.from_checkout``. The discovered (simulated) handlers
    it is handed are discarded; only the one lifecycle core for the named seat registers."""

    def factory(op_registry: OpRegistry, _discovered_sim_handlers: tuple[Any, ...]) -> LiveHubOwnerBackend:
        return LiveHubOwnerBackend(
            seat_persona, runner, op_registry=op_registry, host_identity=host_identity, store=store,
            manifest_path=manifest_path, repo_root=repo_root,
        )

    return factory
