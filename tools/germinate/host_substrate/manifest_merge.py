"""The PURE manifest-merge core (T-6809, Orchestrator Q6): everything needed to turn a base manifest document plus
instance.yaml into the merged host-substrate manifest document and its digest.

Import-light by construction: stdlib and yaml only. Its one file read is ``load_instance`` (the committed instance.yaml);
it reads no host state and no observation, and imports
nothing root-side (``families``, ``harness_manager_root``, the root launcher, ``tools.host_control``). That is
what lets a seat's published-standing reader (``engine/standing_bridge``, inside the rev-pinned seat copy) compute
the SAME digest the planner records and the helper compares, without pulling root-side code into the seat copy.

``families`` and ``harness_manager_root`` re-export these names, so every existing import resolves to the one
implementation here (one definition of each exception class and of the digest).
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml


MANIFEST_SCHEMA = "pantheon-host-substrate-manifest/v0"


_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")  # POSIX-portable account/group name


_MODE_RE = re.compile(r"^0?[0-7]{3,4}\Z")


_SHELLS = frozenset({"/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/sbin/nologin"})


class ManifestError(ValueError):
    """The manifest (the server-side registry of values) is refused."""


def is_observe(spec: Any) -> bool:
    """True only for the exact reference-only account shape.

    ``type(...) is bool`` is load-bearing: Python considers ``1 == True`` and
    ``1.0 == True``. Every consumer shares this predicate so planners and the
    resolver cannot disagree on which accounts are mutation-excluded.
    """

    return (isinstance(spec, Mapping) and set(spec) == {"observe"}
            and type(spec["observe"]) is bool and spec["observe"] is True)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm_abs(where: str, path: Any) -> str:
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        raise ManifestError(f"{where}: {path!r} is not an absolute path")
    if posixpath.normpath(path) != path or "/../" in f"{path}/" or path.endswith("/"):
        raise ManifestError(f"{where}: {path!r} is not a normalized path")
    return path


def _name(where: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME_RE.match(value):
        raise ManifestError(f"{where}: {value!r} is not an allowlisted account/group name shape")
    return value


def _mode(where: str, value: Any) -> str:
    if not isinstance(value, str) or not _MODE_RE.match(value):
        raise ManifestError(f"{where}: mode {value!r} must be an octal string")
    return value.zfill(4)


def manifest_digest(doc: Any) -> str:
    """The manifest digest: sha256 over the sorted-key canonical JSON of the document. The ONE implementation
    (``families.load_manifest`` and the standing reader both use it)."""

    return hashlib.sha256(canonical(doc).encode("ascii")).hexdigest()


ROOT_HALF = ("observe-only", "managed")


IDENTITY_KEYS = frozenset({"uid", "shell", "home_mode", "groups", "acl", "root_half"})


#: Optional identity fields. ``gid`` is the explicit user-private gid (T-7648); absent => gid == uid.
OPTIONAL_IDENTITY_KEYS = frozenset({"gid"})


#: Recovery condition (g): never a member of these on a new seat.
ROOT_EQUIVALENT_GROUPS = frozenset({"sudo", "wheel", "admin", "root", "adm", "shadow", "disk", "docker", "lxd"})


HOME_ROOT = "/home/"


FLEET_FRAGMENT_ID = "fleet"


FLEET_MAILBOX_MODE = "2770"


FLEET_MAILBOX_HUB = "/home/post-office/mailbox"


FLEET_MAILBOX_OWNER = "post-office"


FLEET_MAILBOX_GROUP = "pantheon-mailbox"


# T-6560 / Recovery D15: this is deliberately code, not instance data.  Growing the
# allowlist is a new D15 review.  The complete ACL (base entries and mask included)
# preserves the T-5652/T-5653/T-5658 closed-ACL contract.
_FLEET_SYSTEM_SERVICE_ACL = {
    "/home/claude": {
        "mode": "0750",
        "acl": ["user::rwx", "user:kino:--x", "group::r-x", "mask::r-x", "other::---"],
    }
}


#: The keyed sections a merge unions (add-only).
MAPPING_SECTIONS = ("groups", "accounts", "paths", "mailbox_dirs", "units", "dbus_policies", "sudoers_templates")


class IdentityRefused(ValueError):
    """An identity block, a fragment, a merge or an observation is refused."""


@dataclass(frozen=True)
class Identity:
    role: str
    account: str
    uid: int
    shell: str
    home_mode: str
    groups: tuple[str, ...]
    acl: tuple[str, ...]
    root_half: str
    gid: int | None = None  # explicit private gid; None => uid (T-7648)
    # T-7649 (b): the account whose root-owned claude copy this seat runs (derived from
    # harness_runtime.roles.<role>.claude.executable by ``identities``); None => no exe-sync instance.
    exe_account: str | None = None
    # T-7649 (c): (seat dir path, group) from persona_installer.chronicle_export; None => not declared.
    chronicle_dir: tuple[str, str] | None = None

    @property
    def private_gid(self) -> int:
        return self.uid if self.gid is None else self.gid

    @property
    def home(self) -> str:
        return HOME_ROOT + self.account


@dataclass(frozen=True)
class SeatMerge:
    doc: Mapping[str, Any]
    fragment_sha256: dict[str, str]


def _roles(instance_doc: Any) -> Mapping[str, Any]:
    roles = instance_doc.get("roles") if isinstance(instance_doc, dict) else None
    if not isinstance(roles, dict):
        raise IdentityRefused("instance.yaml has no roles mapping")
    return roles


def _identity(role: str, binding: Mapping[str, Any]) -> Identity:
    where = f"roles.{role}.identity"
    block = binding.get("identity")
    if not isinstance(block, dict):
        raise IdentityRefused(f"{where}: must be a mapping")
    unknown, missing = set(block) - IDENTITY_KEYS - OPTIONAL_IDENTITY_KEYS, IDENTITY_KEYS - set(block)
    if unknown:
        raise IdentityRefused(f"{where}: unknown fields {sorted(map(str, unknown))}")
    if missing:
        raise IdentityRefused(f"{where}: missing fields {sorted(missing)} (uid is explicit, never auto-allocated)")
    account = binding.get("account")
    try:
        _name(f"roles.{role}.account", account)
    except ManifestError as exc:
        raise IdentityRefused(str(exc)) from None
    uid = block["uid"]
    if not isinstance(uid, int) or isinstance(uid, bool):
        raise IdentityRefused(f"{where}.uid: must be an explicit int")
    gid = block.get("gid")
    if "gid" in block and (not isinstance(gid, int) or isinstance(gid, bool) or gid < 1000):
        raise IdentityRefused(f"{where}.gid: must be an explicit int >= 1000")
    if not isinstance(block["shell"], str) or block["shell"] not in _SHELLS:
        raise IdentityRefused(f"{where}.shell: {block['shell']!r} is not allowlisted")
    try:
        mode = _mode(f"{where}.home_mode", block["home_mode"])
    except ManifestError as exc:
        raise IdentityRefused(str(exc)) from None
    groups, acl = block["groups"], block["acl"]
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups) or len(set(groups)) != len(groups):
        raise IdentityRefused(f"{where}.groups: must be a list of distinct group names")
    for g in groups:
        try:
            _name(f"{where}.groups", g)
        except ManifestError as exc:
            raise IdentityRefused(str(exc)) from None
    if not isinstance(acl, list) or not all(isinstance(a, str) for a in acl):
        raise IdentityRefused(f"{where}.acl: must be a list of ACL entry strings")
    if block["root_half"] not in ROOT_HALF:
        raise IdentityRefused(f"{where}.root_half: must be one of {list(ROOT_HALF)}")
    return Identity(str(role), account, uid, block["shell"], mode, tuple(sorted(groups)), tuple(acl), block["root_half"], gid)


#: T-7649 (b): the root-owned per-version claude copy layout (T-5038).
EXE_SYNC_ROOT = "/opt/pantheon/claude"


#: The base-manifest ``units`` id of the exe-sync timer template an instance entry points at.
EXE_SYNC_TEMPLATE_UNIT = "pantheon-claude-exe-sync.timer"


#: T-7649 (c): the ONE definition of a chronicle-export seat dir's owner/group/mode.
#: ``tools/persona_installer._chronicle_export_dirs`` calls ``chronicle_seat_dir`` too, so the installer
#: plan and the host-substrate fragment cannot disagree.
CHRONICLE_SEAT_MODE = "2750"


#: T-7649 REBOUND: the chronicle root is a CONSTANT, never instance data. A declared root is only compared with it:
#: a fragment's seat-owned dir must not be placeable anywhere else (e.g. /etc/systemd/system).
CHRONICLE_ROOT = "/var/lib/pantheon/chronicle-export"


def chronicle_seat_dir(root: str, group: str, account: str, seat: str) -> tuple[str, dict[str, str]]:
    """``(path, {owner, group, mode})`` of one seat's chronicle-export dir under ``root``."""

    return f"{root}/{seat}", {"owner": account, "group": group, "mode": CHRONICLE_SEAT_MODE}


def _exe_account(role: str, account: str, instance_doc: Any) -> str | None:
    runtime = instance_doc.get("harness_runtime") if isinstance(instance_doc, dict) else None
    roles = runtime.get("roles") if isinstance(runtime, dict) else None
    spec = roles.get(role) if isinstance(roles, dict) else None
    claude = spec.get("claude") if isinstance(spec, dict) else None
    exe = claude.get("executable") if isinstance(claude, dict) else None
    if not isinstance(exe, str) or not exe.startswith(EXE_SYNC_ROOT + "/"):
        return None  # an npm-installed (or absent) executable: no exe-sync instance
    want = f"{EXE_SYNC_ROOT}/{account}/current/claude.exe"
    if exe != want:
        raise IdentityRefused(f"harness_runtime.roles.{role}.claude.executable: {exe!r} must be {want!r} "
                              "(a seat syncs only its own account's copy; T-7649)")
    return account


def _chronicle_dir(role: str, binding: Mapping[str, Any], instance_doc: Any,
                   codex_seats: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    installer = instance_doc.get("persona_installer") if isinstance(instance_doc, dict) else None
    raw = installer.get("chronicle_export") if isinstance(installer, dict) else None
    if raw is None:
        return None
    where = "persona_installer.chronicle_export"
    if not isinstance(raw, dict) or set(raw) != {"root", "group", "ingest_account"}:
        raise IdentityRefused(f"{where} must be a mapping of root, group and ingest_account")
    harness = binding.get("harness")
    if harness == "claude-code":
        seat_src, seat_raw = f"roles.{role}.persona", binding.get("persona")
    elif harness == "codex":
        # T-7745: a codex seat's dir name is its appserver_seats key. The caller (harness_manager_root) resolves it
        # with the installer's own lookup and passes it in; this module stays import-light and trusts nothing here.
        seat_src = f"roles.{role}: appserver seat name"
        seat_raw = (codex_seats or {}).get(str(binding.get("account")))
        if seat_raw is None:
            raise IdentityRefused(f"roles.{role}: a managed codex seat declaring {where} needs its appserver seat name "
                                  "and none was supplied (T-7745)")
    else:
        raise IdentityRefused(f"roles.{role}: a managed seat declaring {where} must be a claude-code or codex seat "
                              f"(harness {harness!r}; T-7649)")
    try:
        root = _norm_abs(f"{where}.root", raw["root"])
        group = _name(f"{where}.group", raw["group"])
        seat = _name(seat_src, seat_raw)
    except ManifestError as exc:
        raise IdentityRefused(str(exc)) from None
    if root != CHRONICLE_ROOT:
        raise IdentityRefused(f"{where}.root: {root!r} must be the pinned {CHRONICLE_ROOT!r} (T-7649)")
    if group in ROOT_EQUIVALENT_GROUPS:
        raise IdentityRefused(f"{where}.group: {group!r} is root-equivalent; never a seat dir group (T-7649)")
    # _name admits one component only (no '/', '.', '..', empty); the result must still be exactly one level under root.
    if posixpath.dirname(f"{root}/{seat}") != root or seat in (".", ".."):
        raise IdentityRefused(f"{seat_src}: {seat!r} is not a single path component (T-7649)")
    return chronicle_seat_dir(root, group, str(binding["account"]), seat)[0], group


def check_derived_bounds(base_doc: Mapping[str, Any], instance_doc: Any,
                         idents: Mapping[str, Identity] | None = None,
                         codex_seats: Mapping[str, str] | None = None) -> None:
    """T-7649 REBOUND: bounds the derivation alone cannot see, checked before any fragment is emitted.

    * the chronicle group names a BASE-manifest group (a fragment never creates one);
    * no derived path (exe-sync copy dir, chronicle seat dir) equals, sits under or over a seat home
      (any account in the instance's roles) or another derived path; two seats never derive one dir.

    T-7745: when ``idents`` is None the derivation reruns, so ``codex_seats`` must be the SAME map the caller used;
    without it a managed codex seat that declares chronicle is refused (fail closed), never silently re-derived."""

    idents = identities(instance_doc, codex_seats) if idents is None else idents
    managed = {r: i for r, i in idents.items() if i.root_half == "managed"}
    base_groups = set((base_doc.get("groups") or {}) if isinstance(base_doc, Mapping) else ())
    for role, ident in sorted(managed.items()):
        if ident.chronicle_dir is not None and ident.chronicle_dir[1] not in base_groups:
            raise IdentityRefused(f"roles.{role}: chronicle group {ident.chronicle_dir[1]!r} is not in the base "
                                  "manifest's groups; a fragment never creates a group (T-7649)")
    homes: dict[str, str] = {}
    for role, binding in _roles(instance_doc).items():
        account = binding.get("account") if isinstance(binding, dict) else None
        if isinstance(account, str):
            homes[HOME_ROOT + account] = str(role)
    derived: list[tuple[str, str]] = []
    for role, ident in sorted(managed.items()):
        derived += [(path, role) for path in seat_extras(ident)["installer_roots"]]
    for i, (path, role) in enumerate(derived):
        for home, owner in homes.items():
            if _nested(path, home):
                raise IdentityRefused(f"roles.{role}: derived path {path!r} overlaps the home {home!r} of role {owner} (T-7649)")
        for other, orole in derived[i + 1:]:
            if _nested(path, other):
                raise IdentityRefused(f"roles.{role}: derived path {path!r} overlaps {other!r} (role {orole}); "
                                      "two seats never derive the same or nested dirs (T-7649)")


def seat_extras(ident: Identity) -> dict[str, Any]:
    """The exact derived additions to a seat fragment beyond its home (T-7649): installer roots, paths, units.
    ``check_seat_scope`` compares a fragment against this, never against the fragment's own claims."""

    roots: list[str] = []
    paths: dict[str, Any] = {}
    units: dict[str, Any] = {}
    if ident.exe_account is not None:
        dest = f"{EXE_SYNC_ROOT}/{ident.exe_account}"
        roots.append(dest)
        paths[dest] = {"owner": "root", "group": "root", "mode": "0755"}
        units[f"pantheon-claude-exe-sync@{ident.exe_account}.timer"] = {
            "instance_of": EXE_SYNC_TEMPLATE_UNIT, "instance": ident.exe_account, "enable": True}
    if ident.chronicle_dir is not None:
        path, group = ident.chronicle_dir
        roots.append(path)
        paths[path] = {"owner": ident.account, "group": group, "mode": CHRONICLE_SEAT_MODE}
    return {"installer_roots": roots, "paths": paths, "units": units}


def identities(instance_doc: Any, codex_seats: Mapping[str, str] | None = None) -> dict[str, Identity]:
    """Every role carrying an ``identity`` block, validated. A role without one is skipped.

    ``codex_seats`` (T-7745): account -> appserver seat name, for managed codex seats only; resolved by the caller."""

    out: dict[str, Identity] = {}
    for role, binding in _roles(instance_doc).items():
        if isinstance(binding, dict) and "identity" in binding:
            ident = _identity(str(role), binding)
            if ident.root_half == "managed":  # only a root-managed seat has root resources to derive
                ident = dataclasses.replace(ident, exe_account=_exe_account(str(role), ident.account, instance_doc),
                                            chronicle_dir=_chronicle_dir(str(role), binding, instance_doc, codex_seats))
            out[str(role)] = ident
    accounts = [i.account for i in out.values()]
    uids = [i.uid for i in out.values()]
    gids = [i.private_gid for i in out.values()]
    if len(set(accounts)) != len(accounts) or len(set(uids)) != len(uids):
        raise IdentityRefused("identity blocks: duplicate account or uid across roles")
    if len(set(gids)) != len(gids):
        raise IdentityRefused("identity blocks: duplicate gid across roles")
    return out


def fragment_for(ident: Identity) -> dict[str, Any]:
    """The seat's ``pantheon-host-substrate-manifest/v0`` fragment."""

    bad = sorted(set(ident.groups) & ROOT_EQUIVALENT_GROUPS)
    if bad:  # T-6167 Q3 (c): a hard refusal for every managed seat, new or existing
        raise IdentityRefused(f"roles.{ident.role}.identity.groups: {bad} is root-equivalent; never a seat membership")
    path: dict[str, Any] = {"owner": ident.account, "group": ident.account, "mode": ident.home_mode}
    if ident.acl:
        path["acl"] = list(ident.acl)
    account: dict[str, Any] = {"uid": ident.uid, "home": ident.home, "shell": ident.shell, "linger": True}
    if ident.gid is not None and ident.gid != ident.uid:
        # Written only when it differs from uid: a seat with gid absent (or == uid) keeps the
        # pre-T-7648 fragment bytes and fragment_sha256 exactly.
        account["gid"] = ident.gid
    if ident.groups:
        account["groups"] = sorted(ident.groups)
    fragment: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "note": f"seat fragment for role {ident.role}, resolved by harness_manager_root from instance.yaml (T-5827)",
        "accounts": {ident.account: account},
        "installer_roots": [ident.home],
        "paths": {ident.home: path},
    }
    extras = seat_extras(ident)  # T-7649: empty for a seat declaring neither, so its bytes are unchanged
    fragment["installer_roots"] = [ident.home, *extras["installer_roots"]]
    fragment["paths"].update(extras["paths"])
    if extras["units"]:
        fragment["units"] = extras["units"]
    return fragment


def fragment_sha256(fragment: Mapping[str, Any]) -> str:
    return sha256_text(canonical(fragment))


def _fleet_mailbox(instance_doc: Any) -> tuple[str, str, str, tuple[str, ...]] | None:
    """Return the four authoritative fleet inputs, or ``None`` when the whole
    mailbox block is absent.  A partial/malformed block refuses rather than
    silently shrinking the fleet scope.
    """

    installer = instance_doc.get("persona_installer") if isinstance(instance_doc, dict) else None
    if installer is None:
        return None
    if not isinstance(installer, dict):
        raise IdentityRefused("instance.yaml persona_installer must be a mapping")
    mailbox = installer.get("mailbox")
    if mailbox is None:
        return None
    if not isinstance(mailbox, dict):
        raise IdentityRefused("instance.yaml persona_installer.mailbox must be a mapping")
    required = ("hub", "group", "hub_owner")
    missing = [key for key in required if key not in mailbox]
    if missing:
        raise IdentityRefused(f"instance.yaml persona_installer.mailbox missing {missing}")
    try:
        hub = _norm_abs("persona_installer.mailbox.hub", mailbox["hub"])
        group = _name("persona_installer.mailbox.group", mailbox["group"])
        owner = _name("persona_installer.mailbox.hub_owner", mailbox["hub_owner"])
    except ManifestError as exc:
        raise IdentityRefused(str(exc)) from None
    for field, got, want in (
        ("hub", hub, FLEET_MAILBOX_HUB),
        ("group", group, FLEET_MAILBOX_GROUP),
        ("hub_owner", owner, FLEET_MAILBOX_OWNER),
    ):
        if got != want:
            raise IdentityRefused(
                f"instance.yaml persona_installer.mailbox.{field}: {got!r} != pinned fleet value {want!r}"
            )
    personas: list[str] = []
    for role, binding in _roles(instance_doc).items():
        persona = binding.get("persona") if isinstance(binding, dict) else None
        try:
            personas.append(_name(f"roles.{role}.persona", persona))
        except ManifestError as exc:
            raise IdentityRefused(str(exc)) from None
    if len(set(personas)) != len(personas):
        raise IdentityRefused("instance.yaml roles contain duplicate personas; fleet mailbox ids must be unique")
    return hub, group, owner, tuple(sorted(personas))


def fleet_fragment(instance_doc: Any) -> dict[str, Any] | None:
    """The pure, resolver-only fleet fragment (T-6560).

    It has no seat or host-observation input: mailbox paths and their ownership
    derive solely from ``persona_installer.mailbox`` plus ``roles.*.persona``;
    the sole system-service ACL is the closed in-code allowlist above.

    This resolver is not live-activation authority.  Recovery C2 gates the first
    live converge on a read-only, zero-diff owner/group/mode and byte-identical
    full-getfacl capture for the hub and every persona directory; C2a additionally
    requires the separately approved watchman group normalization evidence.
    """

    inputs = _fleet_mailbox(instance_doc)
    if inputs is None:
        return None
    hub, group, owner, personas = inputs
    return {
        "schema": MANIFEST_SCHEMA,
        "note": "fleet fragment resolved only from instance.yaml plus the closed T-6560 service ACL allowlist",
        "accounts": {owner: {"observe": True}},
        "installer_roots": sorted({hub, *_FLEET_SYSTEM_SERVICE_ACL}),
        "paths": copy.deepcopy(_FLEET_SYSTEM_SERVICE_ACL),
        "mailbox_dirs": {
            persona: {
                "path": f"{hub}/{persona}",
                "owner": owner,
                "group": group,
                "mode": FLEET_MAILBOX_MODE,
            }
            for persona in personas
        },
    }


def _nested(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def merge(base_doc: Mapping[str, Any], fragments: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any]:
    """T-5829 (a)+(c): union the fragments into the base, add-only and order-independent.
    With no fragment the base document itself is returned (its digest unchanged)."""

    if not fragments:
        return base_doc
    base_groups = set(base_doc.get("groups") or {})
    for role in sorted(fragments):  # T-6167 Q3 (b): a membership names a base group; a fragment never creates one
        if fragments[role].get("groups"):
            raise IdentityRefused(f"merge: fragment {role} populates 'groups' (a fragment never creates a group)")
        for acct, spec in (fragments[role].get("accounts") or {}).items():
            absent = sorted(set(spec.get("groups") or []) - base_groups)
            if absent:
                raise IdentityRefused(f"merge: fragment {role} account {acct} names group(s) {absent} absent from the "
                                      "base groups (a fragment never creates a group; T-6167 Q3 (b))")
    merged = copy.deepcopy(dict(base_doc))
    for section in MAPPING_SECTIONS:
        source = {key: "base" for key in (base_doc.get(section) or {})}
        out = dict(merged.get(section) or {})
        for role in sorted(fragments):
            for key, value in (fragments[role].get(section) or {}).items():
                if key in source:
                    raise IdentityRefused(f"merge: {section}.{key} from fragment {role} collides with {source[key]} "
                                          "(fragments only add; T-5829 (a))")
                source[key] = f"fragment {role}"
                out[key] = copy.deepcopy(value)
        if section in merged or out:
            merged[section] = out
    roots = [(r, "base") for r in (base_doc.get("installer_roots") or [])]
    for role in sorted(fragments):
        roots += [(r, f"fragment {role}") for r in (fragments[role].get("installer_roots") or [])]
    for i, (a, sa) in enumerate(roots):
        for b, sb in roots[i + 1:]:
            if sa != sb and _nested(a, b):
                raise IdentityRefused(f"merge: installer root {a!r} ({sa}) overlaps {b!r} ({sb}) (T-5829 (a))")
    merged["installer_roots"] = sorted({r for r, _s in roots})
    uids: dict[int, str] = {}
    for name, spec in (merged.get("accounts") or {}).items():
        uid = spec.get("uid") if isinstance(spec, dict) else None
        if uid is None and is_observe(spec):
            continue
        if uid in uids:
            raise IdentityRefused(f"merge: uid {uid} of {name} collides with {uids[uid]} (T-5829 (a))")
        uids[uid] = name
    gids: dict[int, str] = {}
    for name, spec in (merged.get("accounts") or {}).items():
        if not isinstance(spec, dict) or is_observe(spec):
            continue
        gid = spec.get("gid", spec.get("uid"))
        if gid in gids:
            raise IdentityRefused(f"merge: private gid {gid} of {name} collides with {gids[gid]}")
        gids[gid] = name
    return merged


def codex_seats(instance_doc: Any, lookup: Callable[[str], str]) -> dict[str, str]:
    """T-7745 / T-7833: account -> appserver seat name, for the MANAGED codex roles only.

    ``lookup(account)`` is the caller's ``tools.appserver_seats.appserver_seat_for_account`` bound to its repo root
    (the planner's checkout, or the reader's framework copy), passed in so this module stays stdlib + yaml only. An
    unmanaged or claude-code role is never looked up, so its absence from the seats file can never refuse it. Any
    lookup failure refuses (fail closed). The planner (``harness_manager_root``) and the published-standing reader
    (``engine/standing_bridge``) both call this, so their merged digests agree by construction."""

    out: dict[str, str] = {}
    for role, binding in _roles(instance_doc).items():
        if not (isinstance(binding, dict) and binding.get("harness") == "codex"):
            continue
        ident = binding.get("identity")
        if not (isinstance(ident, dict) and ident.get("root_half") == "managed"):
            continue
        account = binding.get("account")
        if not isinstance(account, str):
            continue  # the identity validation names the malformed account
        try:
            out[account] = lookup(account)
        except Exception as exc:  # the lookup's own error type stays out of this import-light module
            raise IdentityRefused(f"roles.{role}: appserver seat name for account {account!r} unresolved: {exc} (T-7745)") from exc
    return out


def merge_seat_fragments(base_doc: Mapping[str, Any], instance_doc: Any,
                         codex_seats: Mapping[str, str] | None = None) -> SeatMerge:
    """The PURE part of ``seat_merge`` (T-6809): base + the instance's fleet and managed-seat fragments.

    No observation, no identity or scope check: it only assembles and merges, so it is read-only and
    host-state independent. ``seat_merge`` runs its checks and then returns this, so the two digests agree
    by construction. A reader that only needs the merged digest calls this; a caller that admits a change
    to the host must use ``seat_merge``."""

    if instance_doc is None:
        return SeatMerge(base_doc, {})
    check_derived_bounds(base_doc, instance_doc, codex_seats=codex_seats)
    fragments: dict[str, dict[str, Any]] = {}
    fleet = fleet_fragment(instance_doc)
    if fleet is not None:
        fragments[FLEET_FRAGMENT_ID] = fleet
    for role, ident in sorted(identities(instance_doc, codex_seats).items()):
        if ident.root_half == "managed":
            fragments[role] = fragment_for(ident)
    return SeatMerge(merge(base_doc, fragments), {r: fragment_sha256(f) for r, f in fragments.items()})


def load_instance(path: Path) -> Any:
    """The committed instance.yaml at ``path``; None when the checkout has none."""

    path = Path(path)
    if not path.exists():
        return None
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except (OSError, yaml.YAMLError) as exc:
        raise IdentityRefused(f"instance.yaml unreadable: {exc}") from None
