"""RootHelper: the narrow root helper behind the host-substrate component (T-5084, GE).

Generalizes ORG-052 Unit 6b (T-2918): a CLOSED op enum, every value resolved
from the manifest, context admission before anything else runs.

Context admission (checked first, before any parameter is read):

* ``bootstrap-in-process-root`` -- the only context that may ACTIVATE
  (ORG-082 §1 / §3: substrate converges through the supervised operator-run leg).
* ``broker-daemon`` -- refused for every family, with the ORG-082 §2 payload
  (``SUBSTRATE_FAMILY_NOT_EXPOSED``, retry in ``bootstrap-in-process-root``).
* ``seat`` -- refused: an unprivileged context never reaches root families.
* ``scheduled``: refused for every family at every phase (strict ORG-080 A-3, HO ruling 2026-11-03;
  engine has no scheduled/root admission since #1564).

Engine seam gap S6 (T-5135): the engine passes no context and ignores
``execution_scope``; the component handler pins the context and maps
``staged-cutover`` to the stage phase. The engine now refuses scheduled+root at plan
time (engine/context.py ADMITTED); this refusal is defence in depth behind it.

CURRENT (co-author recovery; D15 approved 2026-11-03 for T-6048, strict-A-3 scheduled refusal; previously 71fd484cc): the admission rules are Recovery-approved.
"""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass, field
from typing import Any, Final, Mapping

from tools.ci_fleet_account_reconcile import CONFLICT, DRIFT, AccountSpec, PasswdEntry, classify

from . import families as F
from .ports import STAT_FILE_TYPES, ArgvGap, ObservationError, SubstratePort

BOOTSTRAP: Final = "bootstrap-in-process-root"
DAEMON: Final = "broker-daemon"
SEAT: Final = "seat"
SCHEDULED: Final = "scheduled"
CONTEXTS: Final = frozenset({BOOTSTRAP, DAEMON, SEAT, SCHEDULED})

STAGE: Final = "stage"
ACTIVATE: Final = "activate"
PHASES: Final = frozenset({STAGE, ACTIVATE})
STAGED_PREFIX: Final = "staged:"

#: A command the sudo -l negative check must never see allowed.
NEGATIVE_PROBE: Final = "/bin/sh"


class HelperRefusal(RuntimeError):
    code = "REFUSED"


class UnknownOperation(HelperRefusal):
    code = "UNKNOWN_OPERATION"


class SubstrateFamilyNotExposed(HelperRefusal):
    """ORG-082 §2: the broker daemon never exposes a substrate family."""

    code = "SUBSTRATE_FAMILY_NOT_EXPOSED"
    dbus_name = "org.pantheon.HostBroker1.SubstrateFamilyNotExposed"

    def __init__(self, family: str):
        super().__init__(f"{family} is a substrate family; the broker daemon does not expose it (ORG-082 §1)")
        self.family = family

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "family": self.family, "amendment": "ORG-082", "retry_context": BOOTSTRAP}


class UnprivilegedContext(HelperRefusal):
    code = "UNPRIVILEGED_CONTEXT"


class ScheduledRootRefused(HelperRefusal):
    """ORG-080 A-3 (strict): a scheduled run never executes a root-privileged op, at any phase."""

    code = "SCHEDULED_ROOT_REFUSED"

    def __init__(self, family: str):
        super().__init__(f"{family}: a scheduled run never executes root-privileged ops, stage included (ORG-080 A-3)")
        self.family = family

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "family": self.family, "amendment": "ORG-080", "retry_context": BOOTSTRAP}


class PreflightRefused(HelperRefusal):
    code = "PREFLIGHT_REFUSED"


class SymlinkSubjectRefused(PreflightRefused):
    """T-5653 (Recovery, D15): root never re-ACLs, chowns or chmods through a symlink subject."""

    code = "SYMLINK_SUBJECT_REFUSED"


class NotDirectorySubjectRefused(PreflightRefused):
    """T-6806: an ``owner_mode:`` subject is a declared DIRECTORY; a regular file (or any other
    non-directory) there is refused, never chowned, chmodded or reported converged."""

    code = "NOT_DIRECTORY_SUBJECT_REFUSED"


class AncestorRefused(PreflightRefused):
    """T-5657 (Recovery, D15): an ancestor of a path subject is not a trusted directory."""

    code = "ANCESTOR_REFUSED"


#: Evidence ``code`` -> the exception it raises (apply / restore / guarded_put).
_REFUSAL_CLASSES: Final = {c.code: c for c in (SymlinkSubjectRefused, NotDirectorySubjectRefused, AncestorRefused)}


def _ancestors(path: str) -> list[str]:
    """``/a/b/c`` -> ``["/", "/a", "/a/b"]``: top-down, ``/`` to the subject's parent."""

    parts = path.strip("/").split("/")[:-1]
    return ["/"] + ["/" + "/".join(parts[:i]) for i in range(1, len(parts) + 1)]


#: T-5653: the live subject kinds whose actuation takes a path, one-to-one with the
#: guarded families (acl.converge, owner_mode.set, mailbox_dir.ensure / .retire).
SYMLINK_GUARDED_KINDS: Final = {"acl": ("acl.converge",), "owner_mode": ("owner_mode.set",),
                                "dir": ("mailbox_dir.ensure", "mailbox_dir.retire")}
SYMLINK_TYPE: Final = "symbolic link"


LEFTOVER_REASON: Final = "persistent, E34"


def create_leftover(subject: str, declared: Mapping[str, Any]) -> dict[str, str]:
    """T-6805: what a rollback of an ``owner_mode.set`` CREATE leaves behind on purpose. A declared
    path is persistent (data may already live there) and no approved argv deletes it (E34), so the
    inverse is a no-op and the declared directory stays; this names it (P4: no hidden deviation)."""

    return {"path": subject.split(":", 1)[1], "owner": declared["owner"], "group": declared["group"],
            "mode": declared["mode"], "reason": LEFTOVER_REASON}


def group_leftover(subject: str, declared: Mapping[str, Any]) -> dict[str, str]:
    """T-6842: a rolled-back ``group.ensure`` CREATE leaves the group (no approved argv removes one; a
    gid may already own files or memberships). Every value is a string (the engine's marker rule)."""

    return {"group": subject.split(":", 1)[1], "gid": str(declared["gid"]), "reason": LEFTOVER_REASON}


#: T-6841: the component's EXACT leftover shapes (the engine only checks the generic contract): the path shape
#: (``owner_mode:`` and ``dir:``) and the group shape. ``observed`` is the engine's reserved key, never stored.
PATH_LEFTOVER_SHAPE: Final = frozenset({"path", "owner", "group", "mode", "reason"})
GROUP_LEFTOVER_SHAPE: Final = frozenset({"group", "gid", "reason"})
LEFTOVER_SHAPES: Final = (PATH_LEFTOVER_SHAPE, GROUP_LEFTOVER_SHAPE)


def validate_leftover(raw: Any) -> dict[str, str]:
    """T-6841: parse and validate a stored leftover marker against this component's exact shapes: a JSON string
    that is a dict of exactly one of ``LEFTOVER_SHAPES``, every value a string, ``reason == LEFTOVER_REASON``.
    Anything else raises ``HelperRefusal`` (fail closed). Run at intent time (what ``leftover_for`` built) and
    again at rollback time (what the WAL hands back), so a marker the engine's generic check passes but that
    is not this component's shape never reaches an inverse."""

    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        parsed = None
    if not (isinstance(parsed, dict) and frozenset(parsed) in LEFTOVER_SHAPES
            and all(isinstance(v, str) for v in parsed.values()) and parsed["reason"] == LEFTOVER_REASON):
        raise HelperRefusal("malformed leftover marker: not one of this component's leftover shapes; refused")
    return parsed


def drift_detail(subject: str, observed: Any, declared: Any) -> str:
    """T-6841: the stable human-readable audit note for a created subject that moved after apply (the
    engine copies it, opaque and bounded, into ``op.rolled_back`` as ``rollback_detail``)."""

    def show(v: Any) -> str:
        if isinstance(v, Mapping) and set(v) == {"gid"}:
            return f"gid={v['gid']}"
        if isinstance(v, Mapping) and {"owner", "group", "mode"} <= set(v):
            return f"owner={v['owner']} group={v['group']} mode={v['mode']}"
        return json.dumps(v, sort_keys=True, default=str)

    return f"{subject} kept as created but drifted: observed {show(observed)} (declared {show(declared)})"


#: T-6805 / T-6842: subject kinds whose put of None no approved argv performs (a declared path, a mailbox
#: dir, a group, an ACL): a put of None is refused on every port.
NEVER_DELETED: Final = ("owner_mode:", "dir:", "group:", "acl:")
#: the subset whose rollback of a CREATE (preimage None) is a guarded no-op with a stated leftover. NOT ``acl:``: an
#: ACL is never "created" (getfacl answers a path's base ACL the moment the path exists), so its preimage is
#: restored by ``setfacl --set``, and a None-preimage acl rollback has no inverse (ArgvGap, as on the host).
CREATE_NOOP: Final = ("owner_mode:", "dir:", "group:")
#: T-6850 (Recovery D15 ruling (a)): the no-op create inverses that skip the write-guard and only OBSERVE the path.
OBSERVED_NOOP: Final = ("owner_mode:", "dir:")  # "dir:" extends Recovery's ruling (a) (same wedge class; T-6850 Q2)
#: the subset of OBSERVED_NOOP whose no-op inverse still REFUSES a symlink (owner_mode: states it; dir: refuses).
REFUSE_SYMLINK_NOOP: Final = ("dir:",)
#: the leftover producer per creating family (``leftover_for``). No ``acl.converge``.
_LEFTOVER_BUILDERS: Final = {"owner_mode.set": create_leftover, "mailbox_dir.ensure": create_leftover,
                             "group.ensure": group_leftover}


def preimage_like_getfacl(port: SubstratePort, subject: str) -> Any:
    """T-6842: the rollback PREIMAGE of ``subject``: ``port.get``, except that an ``acl:`` subject the port has no
    explicit value for, whose path EXISTS, answers the BASE ACL of that path's mode bits, exactly as ``getfacl``
    does on the host (and as the argv-interpreting fake does): sorted ``user::``/``group::``/``other::`` entries.
    A missing path stays None (getfacl ENOENT, where setfacl fails).

    Existence and the mode come from ``port.path_stat`` (the Sim's established existence model: an explicit
    ``path_stats`` override, None = absent; else an ``owner_mode:`` / ``dir:`` value; else the trusted default),
    so an ACL-ONLY ``paths`` entry (mode + acl, no ``owner_mode.set``, e.g. /home/claude) behaves as on the host.

    Used where a preimage is captured or compared to (the handler's ``rollback_intent`` / ``can_rollback``). Unlike
    ``SimulatedSubstratePort.get`` (T-7640: it answers the base ACL only for a path a same-run create put an
    ``owner_mode:`` / ``dir:`` value on, or an explicit ``path_stats`` entry), this also covers the trusted-default
    ACL-only path. The base-ACL arithmetic itself is the ONE shared ``families.base_acl``."""

    value = port.get(subject)
    if value is not None or not subject.startswith("acl:"):
        return value
    stat = port.path_stat(subject.split(":", 1)[1])
    if stat is None:
        return None
    return {"entries": F.base_acl(stat[3])}


def lstat_observation(stat: tuple[str, str, str, str]) -> str | None:
    """T-6850 / T-7691: the ONE mapping of a row-4 lstat to the leftover's observed state: None = a directory
    (nothing to qualify), ``symlink``, else ``not-a-dir``. Shared by ``observe_leftover_path`` and ``rollback_read``."""

    ftype = stat[0]
    if ftype == SYMLINK_TYPE:
        return "symlink"
    return None if ftype == "directory" else "not-a-dir"


@dataclass(frozen=True)
class RollbackRead:
    """T-7691: what ``rollback_read`` saw. ``value`` is the subject's value (None = absent). When ``observed`` is
    set the path is a symlink / non-directory whose VALUE cannot be read: only its lstat ``owner``/``group``."""

    value: Any = None
    observed: str | None = None
    owner: str | None = None
    group: str | None = None


def rollback_read(port: SubstratePort, subject: str, *, noop_create: bool) -> RollbackRead:
    """T-7691: the observation ``can_rollback`` compares. ``preimage_like_getfacl`` first; the real host's ``get``
    raises ``ObservationError`` for a subject that LEFT the manifest, a symlink and a non-directory owner_mode:/dir:
    path, where the Sim never does. Only for ``noop_create`` (the caller's engine-owned precondition: a CREATE_NOOP
    target, a None preimage in the run record and a stated leftover; nothing read at the path can set it) is a
    manifest-free PURE read substituted: ``path_stat`` (lstat, no -L) for a path, ``snapshot`` (getent) for a
    group. Anything unreadable by those too re-raises the ORIGINAL error (fail closed; never settle on a guess)."""

    try:
        return RollbackRead(preimage_like_getfacl(port, subject))
    except ObservationError as original:
        if not noop_create:
            raise
        kind, _sep, key = subject.partition(":")
        try:
            if kind == "group":
                return RollbackRead(port.snapshot().get(subject))
            stat = port.path_stat(key)
        except Exception:  # noqa: BLE001 - any failed fallback read keeps the original refusal
            raise original from None
        if stat is None:
            return RollbackRead(None)
        ftype, owner, group, mode = stat
        if lstat_observation(stat) is None:
            return RollbackRead({"owner": owner, "group": group, "mode": mode})  # exactly observe()'s dir shape
        return RollbackRead(None, lstat_observation(stat), owner, group)


@dataclass(frozen=True)
class Step:
    """One admitted op: the subject it converges and the value it converges to."""

    resolved: F.Resolved
    phase: str

    @property
    def subject(self) -> str:
        s = self.resolved.subject
        return STAGED_PREFIX + s if self.phase == STAGE else s


@dataclass
class Evidence:
    ok: bool
    detail: str
    data: dict[str, str] = field(default_factory=dict)


def _passwd_entries(snapshot: Mapping[str, Any]) -> list[PasswdEntry]:
    out = []
    for subject, value in snapshot.items():
        if subject.startswith("passwd:") and isinstance(value, dict):
            out.append(PasswdEntry(subject[7:], value["uid"], value["gid"], value["home"], value["shell"]))
    return out


def _group_collision(snapshot: Mapping[str, Any], name: str, gid: int, *, private: bool,
                     account_exists: bool = False) -> str | None:
    """Return a stable refusal reason for a name/gid collision, else None."""

    label = "private group" if private else "group"
    current = snapshot.get(f"group:{name}")
    if current is not None:
        current_gid = current.get("gid") if isinstance(current, dict) else None
        if current_gid != gid:
            return f"{label} CONFLICT: {name} exists with gid {current_gid!r}, expected {gid}"
        if private and not account_exists:
            return f"private group CONFLICT: {name} already exists with gid {gid}; account.ensure requires creating it"
    for subject, value in snapshot.items():
        if not subject.startswith("group:") or subject == f"group:{name}" or not isinstance(value, dict):
            continue
        if value.get("gid") == gid:
            return f"{label} CONFLICT: gid {gid} is held by {subject[6:]}"
    return None


@dataclass(frozen=True)
class _ManifestAccount(AccountSpec):
    """ci_fleet_account_reconcile.AccountSpec with the manifest's home and shell."""

    home_path: str = ""
    login_shell: str = ""

    @property
    def home(self) -> str:  # type: ignore[override]
        return self.home_path

    @property
    def shell(self) -> str:  # type: ignore[override]
        return self.login_shell


class RootHelper:
    def __init__(self, port: SubstratePort, manifest: F.Manifest, context: str):
        if context not in CONTEXTS:
            raise HelperRefusal(f"unknown invocation context {context!r}")
        self.port = port
        self.manifest = manifest
        self.context = context

    # --- admission ---------------------------------------------------------

    def admit(self, family: str, params: Mapping[str, str], phase: str) -> Step:
        if family not in F.FAMILIES:
            raise UnknownOperation(f"{family!r} is not in the closed root op enum; refused")
        if phase not in PHASES:
            raise HelperRefusal(f"unknown phase {phase!r}")
        if self.context == DAEMON:
            raise SubstrateFamilyNotExposed(family)
        if self.context == SEAT:
            raise UnprivilegedContext(f"{family}: an unprivileged seat context never runs root families")
        if self.context == SCHEDULED:
            raise ScheduledRootRefused(family)
        try:
            resolved = F.resolve(family, params, self.manifest)
        except F.ParamError as exc:
            raise PreflightRefused(str(exc)) from None
        return Step(resolved, phase)

    # --- ancestor walk (T-5657) + symlink guard (T-5653) ----------------------

    def designated_owner(self, subject: str, entry: Mapping[str, Any] | None = None) -> str | None:
        """T-5657 (Recovery, D15): the ONE non-root owner the leaf's parent may have. It is the
        ``owner`` of the subject's OWN manifest entry: ``entry`` (``step.resolved.entry``,
        which ``families.resolve`` took from the manifest) where a step is available; else,
        for restore / guarded_put, the entry looked up by the subject path (``paths.<p>``
        for ``acl:`` and ``owner_mode:``; the ``mailbox_dirs`` entry with that path for
        ``dir:``, unique since load_manifest refuses duplicate paths). Never a step value or
        caller data. It counts only when it is a NON-ROOT, DECLARED manifest account;
        otherwise None (only root may own every ancestor)."""

        kind, path = subject.split(":", 1)
        if entry is None and kind in ("acl", "owner_mode"):
            entry = self.manifest.section("paths").get(path)
        elif entry is None:
            entry = next((s for s in self.manifest.section("mailbox_dirs").values() if s.get("path") == path), None)
        owner = entry.get("owner") if isinstance(entry, Mapping) else None
        if not isinstance(owner, str) or owner == "root" or owner not in self.manifest.section("accounts"):
            return None
        return owner

    def ancestor_walk(self, subject: str, entry: Mapping[str, Any] | None = None) -> Evidence | None:
        """T-5657: walk EVERY ancestor of a live path subject, ``/`` down to its parent, with
        the row-4 stat (no -L; ``port.path_stat``). Refuse unless each is present, a
        directory (never a symlink or another type), owned by root (the leaf's parent alone
        may instead be owned by ``designated_owner``) and not group/other-writable (that
        holds for the D-owned parent too). No cache: an earlier op in the same run can
        change an ancestor (U1's /etc/pantheon is both a subject and an ancestor)."""

        path = subject.split(":", 1)[1]
        parent = posixpath.dirname(path)
        d_owner = self.designated_owner(subject, entry)

        def refuse(anc: str, why: str) -> Evidence:
            return Evidence(False, f"{AncestorRefused.code}: {subject}: ancestor {anc} {why}; root never acts "
                                   f"below an untrusted directory (T-5657 D15)",
                            {"code": AncestorRefused.code, "ancestor": anc})

        for anc in _ancestors(path):
            try:
                st = self.port.path_stat(anc)
            except Exception as exc:  # noqa: BLE001 - any observation failure refuses
                return refuse(anc, f"could not be observed ({type(exc).__name__}: {str(exc)[:200]})")
            if st is None:
                return refuse(anc, "is absent")
            ftype, owner, _group, mode = st
            if ftype == SYMLINK_TYPE:
                return refuse(anc, "is a symbolic link")
            if ftype != "directory":
                return refuse(anc, f"is a {str(ftype)[:80]!r}, not a directory")
            # "/" itself is never D-owned, even when it is a depth-1 subject's parent.
            allowed = ("root", d_owner) if (anc == parent and anc != "/" and d_owner) else ("root",)
            if owner not in allowed:
                return refuse(anc, f"is owned by {owner!r}, not {' or '.join(map(repr, allowed))}")
            try:
                bits = int(mode, 8)
            except (TypeError, ValueError):
                return refuse(anc, f"has an unparseable mode {str(mode)[:20]!r}")
            # mode & 0o022 must be 0. Sticky is no exemption: a 1777 /tmp is refused.
            if bits & 0o020:
                return refuse(anc, f"is group-writable (mode {mode})")
            if bits & 0o002:
                return refuse(anc, f"is other-writable (mode {mode})")
        return None

    def symlink_guard(self, subject: str, entry: Mapping[str, Any] | None = None) -> Evidence | None:
        """The path guard BEFORE any path-taking actuation. First the T-5657 ancestor walk
        (stat without -L follows an intermediate symlink, so the subject's own type means
        nothing until its ancestors are proven), then the T-5653 subject typing with the
        row-4 stat: a symlink is REFUSED with a named reason, never skipped. An
        unobservable type refuses too (fail closed). Staged subjects never touch the host,
        and other subject kinds take no path argv; both return None (nothing to guard)."""

        if subject.startswith(STAGED_PREFIX) or ":" not in subject:
            return None
        kind, path = subject.split(":", 1)
        if kind not in SYMLINK_GUARDED_KINDS:
            return None
        refusal = self.ancestor_walk(subject, entry)
        if refusal is not None:
            return refusal
        try:
            ftype = self.port.path_type(path)
        except Exception as exc:  # noqa: BLE001 - any observation failure refuses
            return Evidence(False, f"{subject}: could not type the subject path ({type(exc).__name__}: {exc}); refused",
                            {"code": PreflightRefused.code})
        if ftype is not None and ftype not in STAT_FILE_TYPES:  # review MED-1: allowlist, never "not a symlink"
            return Evidence(False, f"{subject}: unrecognised file type {str(ftype)[:80]!r} (not a C-locale "
                                   f"allowlisted %F); refused", {"code": PreflightRefused.code})
        if ftype == SYMLINK_TYPE:
            return Evidence(False, f"{SymlinkSubjectRefused.code}: {path} is a symbolic link; root never "
                                   f"re-ACLs/chowns/chmods a symlink target (T-5653 D15)",
                            {"code": SymlinkSubjectRefused.code})
        return self._directory_refusal(subject, ftype)

    @staticmethod
    def _directory_refusal(subject: str, ftype: str | None) -> Evidence | None:
        """T-6806: an ``owner_mode:`` subject must be a directory (None = absent, which the
        create path handles). The symlink case is refused earlier with its own code."""

        if subject.startswith("owner_mode:") and ftype is not None and ftype != "directory":
            return Evidence(False, f"{NotDirectorySubjectRefused.code}: {subject.split(':', 1)[1]} is a {ftype}, "
                                   f"not a directory; owner_mode.set converges only directories (T-6806)",
                            {"code": NotDirectorySubjectRefused.code})
        return None

    def _require_not_symlink(self, subject: str) -> None:
        refusal = self.symlink_guard(subject)
        if refusal is not None:
            raise _REFUSAL_CLASSES.get(refusal.data.get("code"), PreflightRefused)(refusal.detail)

    @staticmethod
    def _refuse_declared_removal(subject: str, value: Any) -> None:
        """Port-independent (T-6805, L5; T-6842): no approved argv removes a declared path, a mailbox
        dir or a group, nor clears an ACL, so asking any port to put None on such a subject is refused
        before the port is touched (the simulated port would otherwise pop the subject, modelling a
        deletion the host cannot do)."""

        if value is None and subject.startswith(NEVER_DELETED):
            what = "clears an ACL" if subject.startswith("acl:") else "removes a declared path (persistent; never deleted)"
            raise ArgvGap(f"{subject}: no approved argv {what}")

    # --- preflight ---------------------------------------------------------

    def preflight(self, step: Step, *, allow_existing_account: bool = False) -> Evidence:
        r = step.resolved
        if any(r.family in families for families in SYMLINK_GUARDED_KINDS.values()):
            refusal = self.symlink_guard(r.subject, r.entry)  # the LIVE subject, in both phases
            if refusal is not None:
                return refusal
        snapshot = self.port.snapshot()
        if r.family == "group.ensure":
            name = r.subject.split(":", 1)[1]
            conflict = _group_collision(snapshot, name, r.after["gid"], private=False)
            if conflict:
                return Evidence(False, conflict)
        if r.family == "account.ensure":
            name = r.subject.split(":", 1)[1]
            exists = allow_existing_account and snapshot.get(r.subject) is not None
            conflict = _group_collision(snapshot, name, r.after["gid"], private=True, account_exists=exists)
            if conflict:
                return Evidence(False, conflict)
            entries = _passwd_entries(snapshot)
            spec = _ManifestAccount(name, r.after["uid"], home_path=r.after["home"], login_shell=r.after["shell"])
            verdict = classify(spec, {e.name: e for e in entries}, {e.uid: e for e in entries})
            if verdict["verdict"] in (CONFLICT, DRIFT):  # blocking, never clobbered (the reconciler's own rule)
                return Evidence(False, f"account {verdict['verdict']}: {verdict['detail']}")
        if r.family == "account.retire" and self.port.get(r.subject) is None:
            return Evidence(False, "account absent: nothing to retire")
        if r.family == "sudoers_fragment.ensure":
            current = self.port.get(r.subject)
            tracked = {r.after["sha256"], *(r.entry.get("prior_sha256") or [])}
            if current is not None and current.get("sha256") not in tracked:
                return Evidence(False, "untracked existing fragment at the template path; refused")
            verdict = self.port.visudo_check(r.after["sha256"])
            if verdict != "ok":
                return Evidence(False, f"visudo -cf reports {verdict}; refused")
        return Evidence(True, f"{r.family} admitted in {self.context} ({step.phase})")

    # --- apply / verify / restore -----------------------------------------

    def before(self, step: Step) -> Any:
        return self.port.get(step.subject)

    def apply(self, step: Step, *, allow_existing_account: bool = False) -> Any:
        """Converge the subject; return its preimage. Sudoers: post-check, restore on failure."""

        evidence = self.preflight(step, allow_existing_account=allow_existing_account)
        if not evidence.ok:
            raise _REFUSAL_CLASSES.get(evidence.data.get("code"), PreflightRefused)(evidence.detail)
        before = self.port.get(step.subject)
        self.port.put(step.subject, step.resolved.after)
        if step.phase == ACTIVATE and step.resolved.family == "sudoers_fragment.ensure":
            check = self.sudo_l(step.resolved.entry)
            if not check.ok:
                self.port.put(step.subject, before)
                raise PreflightRefused(f"sudo -l evidence failed after install; restored: {check.detail}")
        return before

    def verify(self, step: Step) -> Evidence:
        if step.subject.startswith("owner_mode:"):  # the LIVE subject only: a STAGE step's is "staged:..."
            path = step.subject.split(":", 1)[1]
            try:  # T-6806: a non-directory never verifies, whatever its owner/group/mode
                ftype = self.port.path_type(path)
            except Exception as exc:  # noqa: BLE001 - fail closed
                return Evidence(False, f"{step.subject}: could not type the subject path ({type(exc).__name__}: {exc}); refused",
                                {"code": PreflightRefused.code})
            refusal = self._directory_refusal(step.subject, ftype)
            if refusal is not None:
                return refusal
        current = self.port.get(step.subject)
        ok = current == step.resolved.after
        evidence = Evidence(ok, f"{step.subject} {'converged' if ok else 'drifted'}")
        if ok and step.phase == ACTIVATE and step.resolved.family == "sudoers_fragment.ensure":
            return self.sudo_l(step.resolved.entry)
        return evidence

    def restore(self, step: Step, before: Any) -> None:
        # T-5653 "guard ALL path-taking actuation": a restore re-applies argv on the path too.
        self._require_not_symlink(step.subject)
        self._refuse_declared_removal(step.subject, before)
        self.port.put(step.subject, before)

    def guarded_put(self, subject: str, value: Any) -> None:
        """A rollback write (the component handler's rollback_mutation) under the same guard."""

        self._require_not_symlink(subject)
        self._refuse_declared_removal(subject, value)
        self.port.put(subject, value)

    def leftover_for(self, step: Step) -> dict[str, str] | None:
        """T-6805: the leftover a rollback of this step's CREATE would leave (the intent-time
        producer), or None for any family whose inverse restores its preimage."""

        r = step.resolved
        build = _LEFTOVER_BUILDERS.get(r.family)  # T-6842: dir and group creates state theirs too (T-7640: an acl is excluded)
        live = build is not None and step.phase == ACTIVATE  # a staged subject never touches the host
        return build(r.subject, r.after) if live else None

    def observe_leftover_path(self, subject: str) -> str | None:
        """T-6850 (Recovery D15 ruling (a)): the ONE observational check of a no-op create inverse: an lstat
        of the path (``port.path_stat``, no -L), no manifest. It never refuses and walks no ancestors (the
        symlink-only ancestor check of a ``dir:`` subject is ``symlinked_ancestor``, separate). None =
        a directory (nothing to qualify); else the leftover's observed state: ``symlink`` / ``missing`` /
        ``not-a-dir`` / ``unobservable`` (the engine states it beside the leftover; its closed value set is
        ``executor._OBSERVED_VALUES``)."""

        path = subject.split(":", 1)[1]
        try:
            stat = self.port.path_stat(path)  # the row-4 stat (no -L); the simulated port models an unlisted path as present
        except Exception:  # noqa: BLE001 - observational only: a failed observation is stated, never refused
            return "unobservable"
        if stat is None:
            return "missing"
        return lstat_observation(stat)

    def symlinked_ancestor(self, path: str) -> str | None:
        """T-6850 REBOUND 2 (Recovery D15): the first ancestor of ``path`` (``/`` down to the parent) that is a
        SYMLINK, else None. lstat only (``port.path_stat``, no -L): no ownership/mode rule and no manifest
        read (``designated_owner`` is the read whose absence wedged retries). An absent or unobservable
        ancestor is not a symlink here: it is stated by the leaf observation, never refused."""

        for anc in _ancestors(path):
            try:
                stat = self.port.path_stat(anc)
            except Exception:  # noqa: BLE001 - observational: unobservable is not refused
                continue
            if stat is not None and stat[0] == SYMLINK_TYPE:
                return anc
        return None

    def rollback(self, subject: str, before: Any, *, stated: bool) -> str | None:
        """The ORG-080 inverse (the component handler's rollback_mutation): ONE rule. A ``CREATE_NOOP``
        subject whose preimage is None was CREATED (``install -d`` / a group create); it is persistent and
        never deleted, so its inverse is a NO-OP: no ``put``, no manifest resolution, and (T-6850, Recovery D15
        ruling (a)) no ownership/mode ancestor walk, since a write-guard on an inverse that writes
        nothing protects nothing and, reading the manifest, wedges every retry once the declared path has
        left it. The only check is ``observe_leftover_path`` (path subjects in ``OBSERVED_NOOP``): its
        non-refusing result is returned for the engine to state beside the leftover, whose single source is
        the intent-time ``leftover_for`` recorded in the WAL inverse. A ``dir:`` symlink (the leaf, or any
        ANCESTOR via ``symlinked_ancestor``, symlink-only: no owner/mode rule, no manifest) still REFUSES
        (``REFUSE_SYMLINK_NOOP``, Recovery D15 narrowing: possible redirect; no operator-visible leftover yet). Everything else restores its
        preimage under ``guarded_put`` with the FULL guard (ancestor walk, symlink, directory-only), unchanged.

        T-6806: refusing a non-directory on a RESTORE (NotDirectorySubjectRefused) stays a deliberate anomaly:
        something replaced the directory and an operator must look."""

        if before is None and subject.startswith(CREATE_NOOP):
            if not stated and not subject.startswith("owner_mode:"):
                # T-6842: a no-op inverse is allowed only when its leftover was stated at intent time (the
                # handler passes whether the WAL inverse carries the marker); otherwise the truth is incomplete.
                raise ArgvGap(f"{subject}: no leftover was stated for this create; no approved argv undoes it")
            if subject.startswith(OBSERVED_NOOP):
                if subject.startswith(REFUSE_SYMLINK_NOOP):
                    anc = self.symlinked_ancestor(subject.split(":", 1)[1])
                    if anc is not None:  # the T-5657 walk's symlink case, kept (lstat on the leaf follows a symlinked parent)
                        raise AncestorRefused(
                            f"{AncestorRefused.code}: ancestor {anc} of {subject.split(':', 1)[1]} is a symbolic "
                            f"link (possible redirect); refused (T-5657 D15)")
                observed = self.observe_leftover_path(subject)
                if observed == "symlink" and subject.startswith(REFUSE_SYMLINK_NOOP):
                    # Recovery D15 (narrowing of the dir: extension): a mailbox dir that became a symlink may be a
                    # redirect indicator, and no path yet surfaces a rolled-back leftover to an operator, so it
                    # keeps REFUSING (as before T-6850). No manifest consult.
                    raise SymlinkSubjectRefused(
                        f"{SymlinkSubjectRefused.code}: {subject.split(':', 1)[1]} is a symbolic link; root never "
                        f"re-ACLs/chowns/chmods a symlink target (T-5653 D15)")
                return observed
            self._require_not_symlink(subject)
            return None
        self.guarded_put(subject, before)
        return None

    def sudo_l(self, template: Mapping[str, Any]) -> Evidence:
        """Modelled ``sudo -l -U <grantee>``: positive for every template command,
        negative for ``NEGATIVE_PROBE``; computed from the installed fragments."""

        grantee = template["grantee"]
        allowed: set[str] = set()
        for t in self.manifest.section("sudoers_templates").values():
            current = self.port.get(f"file:{t['path']}")
            if t["grantee"] == grantee and current is not None and current.get("sha256") == F.sha256_text(F.sudoers_text(t)):
                allowed.update(t["commands"])
        missing = sorted(set(template["commands"]) - allowed)
        negative_ok = NEGATIVE_PROBE not in allowed
        ok = not missing and negative_ok
        detail = "sudo -l positive+negative evidence ok" if ok else f"missing {missing}, negative probe allowed={not negative_ok}"
        return Evidence(ok, detail, {"sudo_l_allowed": ",".join(sorted(allowed)), "sudo_l_negative": NEGATIVE_PROBE})
