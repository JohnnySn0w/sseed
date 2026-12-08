"""The host-substrate verify invariant list and its evaluator (T-5084, GE).

CURRENT (co-author recovery; D15 approved at 71fd484cc). Wired: the engine's verify leg evaluates this list through
the VERIFY hook in components/host-substrate_handlers.py (T-5135 S1). ``list_digest`` keeps the contract's
``invariant_list_digest`` honest (the GF1 framing, T-5090).

T-7732: HS2 for an ``external`` group (created by another component, unordered with this one) is expected only
where a managed account lists it, so the list text for HS2 says so.
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from . import families as F

LIST_SCHEMA = "pantheon-invariant-list/v0"

#: Every invariant id the evaluator implements; the list file must match it.
CHECKS = (
    "HS1-accounts",
    "HS2-groups",
    "HS3-memberships",
    "HS4-linger",
    "HS5-owned-paths",
    "HS6-mailbox-dirs",
    "HS7-system-units",
    "HS8-dbus-policies",
    "HS9-sudoers-fragments",
    "HS10-legacy-requirements",
)


class InvariantListError(ValueError):
    pass


def check_list(doc: Any) -> None:
    if not isinstance(doc, dict) or doc.get("schema") != LIST_SCHEMA:
        raise InvariantListError(f"invariant list schema must be {LIST_SCHEMA}")
    ids = [i.get("id") for i in doc.get("invariants") or [] if isinstance(i, dict)]
    if tuple(ids) != CHECKS:
        raise InvariantListError(f"invariant ids {ids} != the evaluator's {list(CHECKS)}")


def list_digest(doc: Mapping[str, Any]) -> str:
    """sha256 over the canonical JSON of {id, invariants} (status fields excluded)."""

    body = {"id": doc["id"], "invariants": doc["invariants"]}
    return "sha256:" + hashlib.sha256(F.canonical(body).encode("ascii")).hexdigest()


def _expect(manifest: F.Manifest) -> list[tuple[str, F.Resolved]]:
    m, out = manifest, []
    # T-7732: an external group is created by another component (unordered with this one), so HS2 expects it only
    # where a MANAGED seat lists it; a fresh host with no member seat must not fail for a group nobody created yet.
    member_groups = {g for spec in m.section("accounts").values() if not F.is_observe(spec) for g in spec.get("groups") or []}
    for a, spec in m.section("accounts").items():
        if F.is_observe(spec):
            continue
        out.append(("HS1-accounts", F.resolve("account.ensure", {"account": a}, m)))
        for g in spec.get("groups") or []:
            out.append(("HS3-memberships", F.resolve("group.member", {"group": g, "account": a, "state": "present"}, m)))
        if spec.get("linger"):
            out.append(("HS4-linger", F.resolve("linger.enable", {"account": a}, m)))
    for g, spec in m.section("groups").items():
        if "external" in spec:  # T-7648: verified (presence + gid), never an op: F.resolve refuses it
            if g in member_groups:
                out.append(("HS2-groups", F.Resolved("group.ensure", f"group:{g}", {"gid": spec["gid"]}, spec)))
        else:
            out.append(("HS2-groups", F.resolve("group.ensure", {"group": g}, m)))
    for p, spec in m.section("paths").items():
        if "owner" in spec:
            out.append(("HS5-owned-paths", F.resolve("owner_mode.set", {"path": p}, m)))
        if spec.get("acl"):
            out.append(("HS5-owned-paths", F.resolve("acl.converge", {"path": p}, m)))
    for mb in m.section("mailbox_dirs"):
        out.append(("HS6-mailbox-dirs", F.resolve("mailbox_dir.ensure", {"mailbox": mb}, m)))
    for u, spec in m.section("units").items():
        if not F.is_instance_unit(spec):  # T-7649: an instance has no file
            out.append(("HS7-system-units", F.resolve("unit.system.install", {"unit": u, "state": "present", "sha256": spec["sha256"]}, m)))
        if spec.get("enable"):
            out.append(("HS7-system-units", F.resolve("unit.system.enable", {"unit": u, "state": "enabled"}, m)))
    for p, spec in m.section("dbus_policies").items():
        out.append(("HS8-dbus-policies", F.resolve("dbus_policy.install", {"policy": p, "sha256": spec["sha256"]}, m)))
    for t, spec in m.section("sudoers_templates").items():
        sha = F.sha256_text(F.sudoers_text(spec))
        out.append(("HS9-sudoers-fragments", F.resolve("sudoers_fragment.ensure", {"template": t, "sha256": sha}, m)))
    return out


def evaluate(manifest: F.Manifest, subjects: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read-only: one result per invariant id over an observed subject map."""

    failures: dict[str, list[str]] = {cid: [] for cid in CHECKS}
    for cid, r in _expect(manifest):
        if subjects.get(r.subject) != r.after:
            failures[cid].append(r.subject)
    for req in manifest.doc.get("legacy_requirements") or []:
        seen = subjects.get(f"file:{req['path']}")
        if seen is None or ("sha256" in req and (not isinstance(seen, Mapping) or seen.get("sha256") != req["sha256"])):
            failures["HS10-legacy-requirements"].append(req["path"])  # T-7742: a pinned file also drifts on content
    return [{"id": cid, "ok": not bad, "drift": sorted(bad)} for cid, bad in failures.items()]
