"""harness-manager root half: the pure seat-identity resolver (T-5827, T-5091 U2, GF2).

The harness manager's ROOT-context needs for a seat route through host-substrate
(HO ruling Q1, ORG-080 §Build plan / Amendment A-4): no second HostBackend. This module turns the
typed per-role ``identity`` block in the committed instance.yaml into per-seat
``pantheon-host-substrate-manifest/v0`` FRAGMENTS.  T-6560 adds a third,
resolver-only ``fleet`` fragment derived from the instance mailbox block and the
role personas.  Host-substrate's planner and handler merge both classes through
a strictly additive seam (T-5829 ruling (1), Option A). Pure: it reads only the
documents it is handed, never
passwd, group, git or the network. Observation always arrives as the substrate
subject mapping (``passwd:<a>``, ``group:<g>``, ``member:<g>:<a>``,
``owner_mode:<path>``, ``acl:<path>``) the caller injects.

Identity block (T-5829 ruling (2); ``root_half`` approved as option alpha, 2026-11-02):

    roles.<role>.identity:
      uid: <int, explicit, never allocated>
      shell: <families._SHELLS>
      home_mode: "<octal string>"
      groups: [<supplementary group names>]
      acl: [<ACL entries on /home/<account>>]    # [] = ACL not managed
      root_half: observe-only | managed

Optional ``gid`` is the seat's explicit private gid (absent => gid == uid; T-7648). A seat the
engine brings up stays ``root_half: managed``: ``observe-only`` is only for hand-made accounts,
and no transition from one to the other exists or is coded.

Only ``managed`` seats emit a fragment. A fragment carries the seat's own account
(uid, ``/home/<account>``, shell, linger), its home as the single installer root,
and the home's owner/mode (and ACL when declared): ``account.ensure``,
``linger.enable``, ``owner_mode.set`` and optionally ``acl.converge``. Shared
groups and the hub mailbox dir are OUT of U2 (no seat-owned home under ruling
(1)(e); T-5827 r1 section 3). Memberships are IN scope for the seat's own account
only (T-6167 Q3 reverses T-5829 (1)(e) for memberships alone), under four binding
conditions: (a) the seat's own account only; (b) only into a group that already
exists (a fragment never creates a group: it names groups of the base manifest);
(c) only groups the seat's own identity block names, never a root-equivalent group
(``ROOT_EQUIVALENT_GROUPS``, a hard refusal) and never a private group; (d) the
receipt records the pre-state and a rollback removes exactly the membership it
added, leaving a membership that already existed. The base manifest's ``groups``
is empty today, so real-fleet use waits on Recovery's signed base groups (T-5846 item 1).

Conditions enforced here (T-5829):
  (a) ``merge``: fragments only ADD ids; a collision with the base or another
      fragment refuses, never overrides.
  (c) ``merge``: the merged digest (families' sha256 over sorted-key canonical
      JSON) is order-independent; the one list a fragment adds to
      (``installer_roots``) is emitted sorted.
  (e) ``check_seat_scope``: a seat fragment names only its own account, home,
      paths and ACL qualifiers; root, any system id (<1000) or another seat's
      account or home refuses.
  (f) ``seat_merge`` returns each fragment's digest for the plan to record (as
      ``fragment_sha256:<role>`` provenance entries); the handler compares the
      recorded set to a recomputation at apply.
  (2) ``drift_check`` / ``seat_merge(plan_time=True)``: an existing account must
      match its block; an absent managed account is a new seat only when the
      observation proves passwd fully listed (``passwd_fully_listed``, R1-1); a ``managed`` existing account with gid != uid refuses
      (families account.ensure derives gid == uid; never re-gid a live account).
  (g) new ``managed`` seats: uid in the fleet range and unused, no
      root-equivalent group, home_mode no more permissive than 0750, ACL only on
      the seat's own home (structural: the block's ACL has no path field).

``drift_check`` is the same fail-closed check as a pure function over ANY block
(observe-only included). Observe-only seats are NOT plan-refused (no fleet-wide refusal
from a seat the observation does not carry; mason amendment 2): host-substrate's VERIFY
carries ``identity_report`` as an informational key (T-5847), never as a result, so it
cannot turn a green VERIFY red. Harness-manager's seat plan receives no passwd/group
observation, so it stays unwired there (follow-up)
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate.manifest_merge import (  # noqa: F401 -- the pure core; re-exported, one implementation (T-6809)
    FLEET_FRAGMENT_ID, FLEET_MAILBOX_GROUP, FLEET_MAILBOX_HUB, FLEET_MAILBOX_MODE, FLEET_MAILBOX_OWNER, HOME_ROOT,
    IDENTITY_KEYS, MAPPING_SECTIONS, ROOT_EQUIVALENT_GROUPS, ROOT_HALF, Identity, IdentityRefused, SeatMerge,
    _FLEET_SYSTEM_SERVICE_ACL, _fleet_mailbox, _identity, _nested, _roles, fleet_fragment, fragment_for, fragment_sha256,
    check_derived_bounds, load_instance, merge, seat_extras,
)
from tools.germinate.host_substrate import manifest_merge as _MM


#: The checkout this module sits in; the default root of the appserver_seats lookup (T-7745).
_REPO_ROOT = Path(__file__).resolve().parents[3]


def codex_seats(instance_doc: Any, repo_root: Path | None = None) -> dict[str, str]:
    """T-7745: account -> appserver seat name, for the MANAGED codex roles only (``manifest_merge.codex_seats``).

    The lookup is ``tools.appserver_seats.appserver_seat_for_account`` over ``repo_root``, the one persona_installer's
    ``_fleet_usage_seat`` calls, so the fragment's chronicle dir and the installer's are the same path. The import
    is lazy: a claude-only fleet never loads it. T-7833: the standing reader calls the same core."""

    root = Path(repo_root or _REPO_ROOT)

    def lookup(account: str) -> str:
        from tools.appserver_seats import appserver_seat_for_account
        return appserver_seat_for_account(root, account)

    return _MM.codex_seats(instance_doc, lookup)


codex_seats.__wrapped_core__ = _MM.codex_seats  # pinned by test_standing_bridge_codex_seat: one implementation


def identities(instance_doc: Any, repo_root: Path | None = None) -> dict[str, Identity]:
    """``manifest_merge.identities`` with the managed codex seats' appserver names resolved (T-7745)."""

    return _MM.identities(instance_doc, codex_seats(instance_doc, repo_root))


identities.__wrapped_core__ = _MM.identities  # pinned by test_t6809: the one core implementation


def merge_seat_fragments(base_doc: Mapping[str, Any], instance_doc: Any, repo_root: Path | None = None) -> SeatMerge:
    """``manifest_merge.merge_seat_fragments`` with the managed codex seats' appserver names resolved (T-7745)."""

    if instance_doc is None:
        return SeatMerge(base_doc, {})
    return _MM.merge_seat_fragments(base_doc, instance_doc, codex_seats(instance_doc, repo_root))


merge_seat_fragments.__wrapped_core__ = _MM.merge_seat_fragments


#: The fleet uid range, restated from tools/codex_recovery.py MIN_FLEET_UID /
#: MAX_FLEET_UID (pinned equal by test; not imported: that module is a broker).
MIN_FLEET_UID = 1000
MAX_FLEET_UID = 60000
#: The loosest permitted home mode (g): no bit outside rwxr-x---.
MAX_HOME_MODE = 0o750


#: Sections a seat fragment may never populate (ruling (1)(e) and (3)).
_FORBIDDEN_FRAGMENT_SECTIONS = ("groups", "mailbox_dirs", "units", "dbus_policies", "sudoers_templates",
                                "legacy_requirements")
#: Manifest metadata a fragment may not claim (signoff is the base's alone).
_FORBIDDEN_FRAGMENT_FIELDS = ("status", "co_author", "signoff")
_NAMED_ACL_RE = re.compile(r"^(?:default:)?(user|group):([^:]+):[r-][w-][x-]\Z")
EXEMPT_BY_DESIGN = "exempt-by-design"


@dataclass(frozen=True)
class Finding:
    """One identity-check result, including explicit non-blocking ``exempt-by-design`` facts."""

    role: str
    account: str
    code: str
    field: str
    detail: str

    def text(self) -> str:
        return f"{self.role} ({self.account}) {self.code} {self.field}: {self.detail}"


# ---------------------------------------------------------------------------
# The identity block
# ---------------------------------------------------------------------------


def seat_accounts(instance_doc: Any) -> frozenset[str]:
    """Every seat account: ``roles.*.account``."""

    return frozenset(b["account"] for b in _roles(instance_doc).values()
                     if isinstance(b, dict) and isinstance(b.get("account"), str))


# ---------------------------------------------------------------------------
# Fragments
# ---------------------------------------------------------------------------


def _enabled_instance_units(fragment: Mapping[str, Any]) -> list[str]:
    """The template-instance units a seat fragment enables (T-7649 derives the exe-sync timer; none for an npm seat)."""

    units = fragment.get("units") or {}
    return sorted(u for u, spec in units.items() if isinstance(spec, dict) and "instance_of" in spec and spec.get("enable"))


def fragment_retire_steps(fragment: Mapping[str, Any]) -> list[tuple[str, dict[str, str]]]:
    """T-5873 S1: the root-half RETIRE of one seat fragment: for each account the fragment declares,
    ``linger.disable`` (when the fragment enabled linger) then ``account.retire`` (a lock; the uid and
    home stay). Retire, never delete (ORG-052 gate 34). Memberships, paths and ACLs are left as they are.

    T-7742: the seat's enabled exe-sync instance timer is disabled FIRST (the account still exists); the
    root-owned /opt copy dir stays.
    """

    accounts = fragment.get("accounts") or {}
    steps = [("unit.system.enable", {"unit": u, "state": "disabled"}) for u in _enabled_instance_units(fragment)]
    steps += [("linger.disable", {"account": a}) for a in sorted(accounts) if accounts[a].get("linger")]
    return steps + [("account.retire", {"account": a}) for a in sorted(accounts)]


def fragment_unretire_steps(fragment: Mapping[str, Any]) -> list[tuple[str, dict[str, str]]]:
    """T-6565: forward-canonical root-half restore of one managed seat fragment.

    ``account.ensure`` restores the fragment's exact identity with ``locked:false``;
    ``linger.enable`` restores the fragment's DESIRED linger state. This is not a
    historical-preimage claim: if linger was already off before T-5873's retire,
    the forward restore still enables it because managed seat fragments declare it.
    T-7742: the seat's exe-sync instance timer is re-enabled last, once the account is back.
    """

    accounts = fragment.get("accounts") or {}
    steps = [("account.ensure", {"account": a}) for a in sorted(accounts)]
    steps += [("linger.enable", {"account": a}) for a in sorted(accounts) if accounts[a].get("linger")]
    return steps + [("unit.system.enable", {"unit": u, "state": "enabled"}) for u in _enabled_instance_units(fragment)]


def role_for_account(instance_doc: Any, account: str) -> str | None:
    """The ``roles`` key bound to ``account``, with or without an identity block (T-5873 C2: the
    recovery-seat refusal must see a role that carries none)."""

    for role, binding in _roles(instance_doc).items():
        if isinstance(binding, dict) and binding.get("account") == account:
            return str(role)
    return None


def check_fleet_scope(fragment: Mapping[str, Any], instance_doc: Any) -> None:
    """Refuse any fleet byte not derivable from its two closed sources.

    The field-oriented refusals are intentional review evidence: paths,
    owner/group references, accounts, and ACL bytes are checked independently
    before the final canonical equality guard.
    """

    expected = fleet_fragment(instance_doc)
    if expected is None:
        raise IdentityRefused("fleet fragment exists but instance.yaml has no mailbox block")
    if fragment.get("accounts") != expected["accounts"]:
        raise IdentityRefused("fleet accounts are not the resolver-derived observe reference")
    if fragment.get("installer_roots") != expected["installer_roots"]:
        raise IdentityRefused("fleet path roots are not resolver-derived")
    got_paths = fragment.get("paths")
    if not isinstance(got_paths, dict) or set(got_paths) != set(expected["paths"]):
        raise IdentityRefused("fleet path allowlist differs from the closed in-code path set")
    for path, want in expected["paths"].items():
        got = got_paths[path]
        if not isinstance(got, dict) or got.get("acl") != want["acl"]:
            raise IdentityRefused(f"fleet ACL for path {path!r} differs from the closed in-code allowlist")
        if got.get("mode") != want["mode"] or set(got) != set(want):
            raise IdentityRefused(f"fleet path {path!r} has non-derived fields or mode")
    got_boxes = fragment.get("mailbox_dirs")
    if not isinstance(got_boxes, dict) or set(got_boxes) != set(expected["mailbox_dirs"]):
        raise IdentityRefused("fleet mailbox path/persona set is not resolver-derived")
    for persona, want in expected["mailbox_dirs"].items():
        got = got_boxes[persona]
        if not isinstance(got, dict) or got.get("path") != want["path"]:
            raise IdentityRefused(f"fleet mailbox {persona!r} path is not resolver-derived")
        if got.get("owner") != want["owner"]:
            raise IdentityRefused(f"fleet mailbox {persona!r} owner is not resolver-derived")
        if got.get("group") != want["group"]:
            raise IdentityRefused(f"fleet mailbox {persona!r} group is not resolver-derived")
        if got != want:
            raise IdentityRefused(f"fleet mailbox {persona!r} carries non-derived fields")
    if F.canonical(fragment) != F.canonical(expected):
        raise IdentityRefused("fleet fragment carries non-derived metadata")


def own_path(account: str, path: str) -> bool:
    """The (e)/(g) own-path predicate: the seat's home or anything below it.
    ``path`` must already be normalized and absolute (``families._norm_abs``)."""

    home = HOME_ROOT + account
    return path == home or path.startswith(home + "/")


def _observed_id(subjects: Mapping[str, Any], tag: str, name: str) -> int | None:
    value = subjects.get(f"passwd:{name}" if tag == "user" else f"group:{name}")
    if not isinstance(value, dict):
        return None
    got = value.get("uid" if tag == "user" else "gid")
    return got if isinstance(got, int) and not isinstance(got, bool) else None


def check_acl_qualifiers(where: str, account: str, entries: Any, *, seat_accounts: frozenset[str],
                         subjects: Mapping[str, Any]) -> None:
    """(e): a named ACL qualifier is the seat itself, or resolves (observed) to a
    non-system, non-seat id. Root, a system id, another seat or an unobserved name refuses."""

    for entry in entries or []:
        m = _NAMED_ACL_RE.match(entry) if isinstance(entry, str) else None
        if m is None:
            continue  # base entries (user::, group::, mask::, other::) name nobody
        tag, name = m.groups()
        if name == account:
            continue
        if name == "root":
            raise IdentityRefused(f"{where}: ACL entry {entry!r} names root (T-5829 (e))")
        if name in seat_accounts:
            raise IdentityRefused(f"{where}: ACL entry {entry!r} names another seat's account (T-5829 (e))")
        ident = _observed_id(subjects, tag, name)
        if ident is None:
            raise IdentityRefused(f"{where}: ACL entry {entry!r}: {tag} {name!r} is not observed (could not ask)")
        if ident < MIN_FLEET_UID:
            raise IdentityRefused(f"{where}: ACL entry {entry!r} names a system id {ident} (T-5829 (e))")
        if ident > MAX_FLEET_UID:  # nobody/nogroup (65534) and other pseudo-ids (R1-5)
            raise IdentityRefused(f"{where}: ACL entry {entry!r} names id {ident}, above the fleet range (T-5829 (e))")


def check_seat_scope(role: str, account: str, fragment: Mapping[str, Any], *, seat_accounts: frozenset[str],
                     subjects: Mapping[str, Any], declared_groups: frozenset[str] = frozenset(),
                     base_groups: frozenset[str] = frozenset(), ident: Identity | None = None) -> None:
    """T-5829 ruling (1)(e): seat scope, checked at merge even when every id is new.
    T-7649: ``ident`` (when given) admits exactly ``seat_extras(ident)`` beyond the home (exe-sync copy dir and
    instance unit, chronicle seat dir); a fragment is compared with that derivation, never with its own claims.
    T-6167 Q3 memberships: each group must be non-root-equivalent, not a private (seat
    account) group, declared in this seat's own block, and already in the base manifest."""

    where = f"fragment {role}"
    home = HOME_ROOT + account
    for name in _FORBIDDEN_FRAGMENT_FIELDS:
        if name in fragment:
            raise IdentityRefused(f"{where}: a seat fragment may not carry {name!r}")
    extras = seat_extras(ident) if ident is not None else {"installer_roots": [], "paths": {}, "units": {}}
    for section in _FORBIDDEN_FRAGMENT_SECTIONS:
        if section == "units" and extras["units"] and fragment.get(section) == extras["units"]:
            continue
        if fragment.get(section):
            raise IdentityRefused(f"{where}: a seat fragment may not populate {section!r} (T-5829 (e))")
    # Reachable: a hostile instance.yaml can list root as a role account; root is refused
    # by name whatever seat_accounts holds (pinned by test_e_seat_scope_refusals[root-seat]).
    if account == "root" or account not in seat_accounts:
        raise IdentityRefused(f"{where}: {account!r} is not a seat account")
    accounts = fragment.get("accounts") or {}
    if set(accounts) != {account}:
        raise IdentityRefused(f"{where}: accounts must be exactly the seat's own {account!r}, got {sorted(accounts)}")
    spec = accounts[account]
    uid = spec.get("uid")
    if not isinstance(uid, int) or isinstance(uid, bool) or uid < MIN_FLEET_UID:
        raise IdentityRefused(f"{where}: uid {uid!r} is root or a system uid (T-5829 (e))")
    if uid > MAX_FLEET_UID:  # nobody (65534) and other pseudo-uids (R1-5)
        raise IdentityRefused(f"{where}: uid {uid!r} is outside the fleet range {MIN_FLEET_UID}..{MAX_FLEET_UID}")
    if spec.get("home") != home:
        raise IdentityRefused(f"{where}: home {spec.get('home')!r} is not {home!r}")
    memberships = spec.get("groups") or []
    if not isinstance(memberships, list) or not all(isinstance(g, str) for g in memberships):
        raise IdentityRefused(f"{where}: groups must be a list of group names")
    for g in memberships:
        if g in ROOT_EQUIVALENT_GROUPS:
            raise IdentityRefused(f"{where}: group {g!r} is root-equivalent; never a seat membership (T-6167 Q3 (c))")
        if g == account or g in seat_accounts:
            raise IdentityRefused(f"{where}: group {g!r} is a seat's private group (T-6167 Q3)")
        if g not in declared_groups:
            raise IdentityRefused(f"{where}: group {g!r} is not named in this seat's identity block (T-6167 Q3 (c))")
        if g not in base_groups:
            raise IdentityRefused(f"{where}: group {g!r} is not in the base manifest's groups; "
                                  "a fragment never creates a group (T-6167 Q3 (b))")
    want_roots = [home, *extras["installer_roots"]]
    if list(fragment.get("installer_roots") or []) != want_roots:
        raise IdentityRefused(f"{where}: installer_roots must be exactly {want_roots!r}")
    for p, pspec in (fragment.get("paths") or {}).items():
        try:
            F._norm_abs(f"{where}.paths", p)
        except F.ManifestError as exc:
            raise IdentityRefused(str(exc)) from None
        if p in extras["paths"]:  # T-7649: a derived resource; its entry must equal the derivation exactly
            if pspec != extras["paths"][p]:
                raise IdentityRefused(f"{where}: path {p!r} differs from its derivation (T-7649)")
            continue
        if not own_path(account, p):
            raise IdentityRefused(f"{where}: path {p!r} is not the seat's own (T-5829 (e))")
        if not isinstance(pspec, dict) or pspec.get("owner") != account or pspec.get("group") != account:
            raise IdentityRefused(f"{where}: path {p!r} must be owned by {account}:{account} (T-5829 (e))")
        check_acl_qualifiers(f"{where}.paths.{p}", account, pspec.get("acl"), seat_accounts=seat_accounts,
                             subjects=subjects)


# ---------------------------------------------------------------------------
# The add-only merge
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Drift (ruling 2) and new-seat safety (g)
# ---------------------------------------------------------------------------


def passwd_fully_listed(instance_doc: Any, subjects: Mapping[str, Any], repo_root: Path | None = None) -> bool:
    """R1-1: does the observation PROVE passwd was enumerated? Only then may a managed
    account's absence mean "new seat". The proof: ``passwd:root`` is present AND every
    role account that is not a managed block (every existing seat, plus any role with
    no block) is present. An empty, partial or root-only observation proves nothing."""

    if not isinstance(subjects.get("passwd:root"), dict):
        return False
    managed = {i.account for i in identities(instance_doc, repo_root).values() if i.root_half == "managed"}
    required = seat_accounts(instance_doc) - managed
    return all(isinstance(subjects.get(f"passwd:{a}"), dict) for a in required)


def _identity_findings(ident: Identity, subjects: Mapping[str, Any], *, new_ok: bool) -> list[Finding]:
    """Fail-closed comparison of one block with the injected observation. ``new_ok``:
    the block is managed AND the observation proves passwd fully listed (R1-1)."""

    def f(code: str, field: str, detail: str) -> Finding:
        return Finding(ident.role, ident.account, code, field, detail)

    passwd = subjects.get(f"passwd:{ident.account}")
    if passwd is None:
        if not new_ok:
            why = ("passwd is not proven fully listed (needs passwd:root and every non-managed role account)"
                   if ident.root_half == "managed" else "the account is not in the observation")
            return [f("could-not-ask", "passwd", why)]
        return _new_seat_findings(ident, subjects) + _group_exists_findings(ident, subjects)
    if not isinstance(passwd, dict):
        return [f("could-not-ask", "passwd", f"malformed observation {passwd!r}")]
    out: list[Finding] = []
    out += _group_exists_findings(ident, subjects)
    for field, want in (("uid", ident.uid), ("home", ident.home), ("shell", ident.shell)):
        if passwd.get(field) != want:
            out.append(f("drift", field, f"block {want!r} != observed {passwd.get(field)!r}"))
    if passwd.get("gid") != ident.private_gid:
        if ident.root_half == "managed":
            out.append(f("not-family-expressible", "gid",
                         f"observed gid {passwd.get('gid')!r} != declared gid {ident.private_gid}: account.ensure "
                         "creates the declared private gid; never re-gid a live account"))
        else:
            out.append(f("drift", "gid",
                         f"identity family expects primary gid {ident.private_gid}, observed {passwd.get('gid')!r}; "
                         "observe-only, report-only"))
    om_key = f"owner_mode:{ident.home}"
    want_om = {"owner": ident.account, "group": ident.account, "mode": ident.home_mode}
    if om_key not in subjects:
        out.append(f("could-not-ask", "home_mode", f"{om_key} is not in the observation"))
    elif subjects[om_key] != want_om:
        out.append(f("drift", "home_mode", f"block {want_om!r} != observed {subjects[om_key]!r}"))
    for g in ident.groups:
        key = f"member:{g}:{ident.account}"
        if key not in subjects:
            out.append(f("could-not-ask", "groups", f"{key} is not in the observation"))
        elif subjects[key] is not True:
            out.append(f("drift", "groups", f"block lists {g!r}; observed not a member"))
    suffix = f":{ident.account}"
    # T-5847 C2: a PRIMARY group (the passwd gid) is observed True from passwd; it is never an extra.
    pgid = passwd.get("gid")
    primary = {s[len("group:"):] for s, v in subjects.items()
               if s.startswith("group:") and isinstance(v, dict) and v.get("gid") == pgid}
    for g in sorted(primary - set(ident.groups) - {ident.account}):
        if subjects.get(f"member:{g}:{ident.account}") is True:
            out.append(f(EXEMPT_BY_DESIGN, "groups",
                         f"access is real: observed {g!r} through primary gid {pgid!r} "
                         "equal to the shared group gid; exempt from supplemental-membership drift"))
    extra = sorted(s[len("member:"):-len(suffix)] for s, v in subjects.items()
                   if s.startswith("member:") and s.endswith(suffix) and v is True
                   and s[len("member:"):-len(suffix)] not in ident.groups and s.count(":") == 2
                   and s[len("member:"):-len(suffix)] not in primary)
    for g in extra:
        out.append(f("drift", "groups", f"observed member of {g!r}, not in the block"))
    if ident.acl:
        key = f"acl:{ident.home}"
        want_acl = {"entries": sorted(ident.acl)}
        if key not in subjects:
            out.append(f("could-not-ask", "acl", f"{key} is not in the observation"))
        elif subjects[key] != want_acl:
            out.append(f("drift", "acl", f"block {want_acl!r} != observed {subjects[key]!r}"))
    return out


def _group_exists_findings(ident: Identity, subjects: Mapping[str, Any]) -> list[Finding]:
    """T-6167 Q3 (b): a managed seat's declared group must already be observed; never created.
    A root-equivalent group is refused elsewhere (g / fragment_for) and is not repeated here."""

    if ident.root_half != "managed":
        return []
    return [Finding(ident.role, ident.account, "could-not-ask", "groups",
                    f"group:{g} is not in the observation; a seat membership never creates a group (T-6167 Q3 (b))")
            for g in ident.groups if g not in ROOT_EQUIVALENT_GROUPS and f"group:{g}" not in subjects]


def _external_group_findings(managed: Mapping[str, Identity], subjects: Mapping[str, Any],
                             base_groups: Mapping[str, Any]) -> list[Finding]:
    """T-7648: a seat naming a reference-only (``external``) group needs it observed at the declared gid."""

    out: list[Finding] = []
    for role in sorted(managed):
        ident = managed[role]
        for g in ident.groups:
            spec = base_groups.get(g)
            if not isinstance(spec, dict) or "external" not in spec:
                continue
            seen = subjects.get(f"group:{g}")
            got = seen.get("gid") if isinstance(seen, dict) else None
            if got != spec["gid"]:
                out.append(Finding(ident.role, ident.account, "drift", "groups",
                                   f"reference-only group {g!r} (created by {spec['external']}) observed at gid "
                                   f"{got!r}, declared {spec['gid']}; never created or re-gid'd here"))
    return out


def _new_seat_findings(ident: Identity, subjects: Mapping[str, Any]) -> list[Finding]:
    """Recovery condition (g), for a managed block whose account is not on the host."""

    def f(field: str, detail: str) -> Finding:
        return Finding(ident.role, ident.account, "unsafe-new-seat", field, detail)

    out: list[Finding] = []
    if not MIN_FLEET_UID <= ident.uid <= MAX_FLEET_UID:
        out.append(f("uid", f"{ident.uid} is outside the fleet range {MIN_FLEET_UID}..{MAX_FLEET_UID}"))
    for subject, value in sorted(subjects.items()):
        if subject.startswith("passwd:") and isinstance(value, dict) and value.get("uid") == ident.uid:
            out.append(f("uid", f"{ident.uid} is already used by {subject[7:]}"))
        if subject.startswith("group:") and isinstance(value, dict) and value.get("gid") == ident.private_gid:
            out.append(f("gid", f"{ident.private_gid} is already a gid of {subject[6:]} (the private group would collide)"))
    if f"group:{ident.account}" in subjects:  # any gid: a same-named group is never reused (T-7648 C2)
        out.append(f("account", f"group {ident.account!r} already exists (account.ensure creates it)"))
    for g in sorted(set(ident.groups) & ROOT_EQUIVALENT_GROUPS):
        out.append(f("groups", f"{g!r} is a root-equivalent group"))
    if int(ident.home_mode, 8) & ~MAX_HOME_MODE:
        out.append(f("home_mode", f"{ident.home_mode} is more permissive than 0750"))
    return out


def drift_check(instance_doc: Any, observed_subjects: Mapping[str, Any], repo_root: Path | None = None) -> list[Finding]:
    """The fail-closed drift check over EVERY identity block (observe-only included).

    Pure: ``observed_subjects`` is the injected substrate observation; passwd and
    group are never read here. An existing account must match its block; an account
    the observation does not carry is ``could-not-ask`` for an observe-only block and
    a new seat (checked against (g)) for a managed one only when the observation
    proves passwd fully listed (R1-1), else ``could-not-ask``. An empty list means clean."""

    out: list[Finding] = []
    idents = identities(instance_doc, repo_root)
    listed = passwd_fully_listed(instance_doc, observed_subjects, repo_root)
    for role in sorted(idents):
        ident = idents[role]
        out += _identity_findings(ident, observed_subjects, new_ok=ident.root_half == "managed" and listed)
    return out


def identity_report(instance_doc: Any, observed_subjects: Mapping[str, Any],
                    repo_root: Path | None = None) -> dict[str, Any] | None:
    """T-5847: the report-only view of ``drift_check`` for VERIFY (informational, never a result).

    None when the observation carries no seat ``passwd:`` at all (nothing to report; mason
    amendment 2). Otherwise real mismatches stay in ``drift``, explicit non-drift facts stay
    in ``informational``, and ``could_not_ask`` remains distinct. ``could_not_ask_count`` maps
    EVERY identity-block account to its could-not-ask count, so a seat that goes dark is visible."""

    idents = identities(instance_doc, repo_root)
    if not any(isinstance(observed_subjects.get(f"passwd:{i.account}"), dict) for i in idents.values()):
        return None
    drift: list[dict[str, str]] = []
    informational: list[dict[str, str]] = []
    dark: list[dict[str, str]] = []
    counts = {i.account: 0 for i in idents.values()}
    for f in drift_check(instance_doc, observed_subjects, repo_root):
        row = {"role": f.role, "account": f.account, "code": f.code, "field": f.field, "detail": f.detail}
        if f.code == "could-not-ask":
            dark.append(row)
            counts[f.account] += 1
        elif f.code == EXEMPT_BY_DESIGN:
            informational.append(row)
        else:
            drift.append(row)
    return {"drift": drift, "could_not_ask": dark, "could_not_ask_count": counts,
            "informational": informational}


# ---------------------------------------------------------------------------
# The host-substrate seam
# ---------------------------------------------------------------------------


def seat_merge(base_doc: Mapping[str, Any], instance_doc: Any, subjects: Callable[[], Mapping[str, Any]], *,
               plan_time: bool, repo_root: Path | None = None) -> SeatMerge:
    """Base manifest + the managed seats' fragments (T-5829 ruling (1)).

    ``subjects`` is called only when a managed seat exists, so the resolver-only
    fleet fragment never asks for a seat observation. At plan time the managed
    seats are drift-checked (ruling 2) or (g)-checked; at apply the helper's own
    conflict checks run instead."""

    if instance_doc is None:
        return SeatMerge(base_doc, {})
    seat_names = codex_seats(instance_doc, repo_root)
    all_idents = _MM.identities(instance_doc, seat_names)
    managed = {r: i for r, i in all_idents.items() if i.root_half == "managed"}
    observed: Mapping[str, Any] = {}
    if managed:
        observed = subjects()
        if not isinstance(observed, Mapping):
            raise IdentityRefused("no substrate observation for the managed seats: could not ask")
        if plan_time:
            listed = passwd_fully_listed(instance_doc, observed, repo_root)
            findings = [x for r in sorted(managed) for x in _identity_findings(managed[r], observed, new_ok=listed)
                        if x.code != EXEMPT_BY_DESIGN]
            if findings:
                raise IdentityRefused("identity refused: " + "; ".join(x.text() for x in findings))
            ext = _external_group_findings(managed, observed, base_doc.get("groups") or {})
            if ext:
                raise IdentityRefused("identity refused: " + "; ".join(x.text() for x in ext))
    seats = seat_accounts(instance_doc)
    base_groups = base_doc.get("groups") or {}
    fleet = fleet_fragment(instance_doc)
    if fleet is not None:
        check_fleet_scope(fleet, instance_doc)
        try:
            F.load_manifest({**fleet, "groups": copy.deepcopy(dict(base_groups))})
        except F.ManifestError as exc:
            raise IdentityRefused(f"fragment {FLEET_FRAGMENT_ID}: {exc}") from None
    # T-7649: after the observation checks, before any fragment is built or validated (the derivation bounds)
    check_derived_bounds(base_doc, instance_doc, all_idents, seat_names)
    for role in sorted(managed):
        frag = fragment_for(managed[role])
        try:
            # Validation only: a membership needs its group in the merged groups section, and a
            # fragment cannot add groups, so the check sees the base groups; the emitted fragment does not.
            # T-7649: an instance unit names a base template, so the base units are in view too.
            units = {**copy.deepcopy(dict(base_doc.get("units") or {})), **(frag.get("units") or {})}
            F.load_manifest({**frag, "groups": copy.deepcopy(dict(base_groups)), "units": units})
        except F.ManifestError as exc:
            raise IdentityRefused(f"fragment {role}: {exc}") from None
        check_seat_scope(role, managed[role].account, frag, seat_accounts=seats, subjects=observed,
                         declared_groups=frozenset(managed[role].groups), base_groups=frozenset(base_groups),
                         ident=managed[role])
    return _MM.merge_seat_fragments(base_doc, instance_doc, seat_names)


FRAGMENT_PROVENANCE_PREFIX = "fragment_sha256:"


def provenance_fields(fragment_digests: Mapping[str, str]) -> dict[str, str]:
    """The flat provenance entries (the engine's provenance is a string mapping)."""

    return {FRAGMENT_PROVENANCE_PREFIX + role: digest for role, digest in sorted(fragment_digests.items())}


def recorded_fragments(provenance: Mapping[str, Any]) -> dict[str, Any]:
    """The fragment digests a plan recorded, back from its flat provenance."""

    return {k[len(FRAGMENT_PROVENANCE_PREFIX):]: v for k, v in (provenance or {}).items()
            if isinstance(k, str) and k.startswith(FRAGMENT_PROVENANCE_PREFIX)}


def provenance_refusal(recorded: Any, recomputed: Mapping[str, str]) -> str | None:
    """T-5829 (f): the plan's recorded fragment digests against a recomputation."""

    recorded = recorded or {}
    if not isinstance(recorded, dict):
        return "fragment provenance is malformed"
    extra = sorted(set(recomputed) - set(recorded))
    if extra:
        return f"unrecorded fragment(s) {extra}"
    missing = sorted(set(recorded) - set(recomputed))
    if missing:
        return f"recorded fragment(s) absent {missing}"
    changed = sorted(r for r in recorded if recorded[r] != recomputed[r])
    if changed:
        return f"fragment(s) changed since plan {changed}"
    return None
