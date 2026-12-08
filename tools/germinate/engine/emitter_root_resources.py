"""Closed, component-owned Health1 root-resource declarations (T-6646).

Declarations live below the existing authoritative ``emitter`` contract field.
This module is deliberately the root-only composition seam: it validates every
declaration for collisions through the canonical host-substrate manifest
loader, selects exactly one semantic owner, and returns operation data plus the
manifest document against which the simulated host handler must re-resolve it.
It never applies an operation.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from tools.germinate.components import harness_manager_root as HR
from tools.germinate.host_substrate import families as F
from tools.germinate.health1_root_contract import (
    ACTIVATION,
    FRAGMENT_KEYS,
    LIFECYCLE,
    PHYSICAL_APPLIER,
    PROVENANCE_MARKER,
    PROVENANCE_KEYS,
    RECEIPT_KEYS,
    ROOT_KEYS,
    SCHEMA,
    Declaration,
    RootResourceError,
    declaration_from_body,
)
from tools.germinate.registry.load import RegistryLoadError, load_file


@dataclass(frozen=True)
class Composition:
    resource_owner: str
    owner_contract_digest: str
    fragment_sha256: str
    manifest_doc: Mapping[str, Any]
    manifest_sha256: str
    operations: tuple[Mapping[str, Any], ...]


def contract_paths(components_dir: Path) -> list[Path]:
    return [
        path for path in sorted(Path(components_dir).glob("*.yaml"))
        if not path.name.endswith((".invariants.yaml", ".manifest.yaml", ".subscriptions.yaml"))
    ]


def catalog(components_dir: Path, *, repo_root: Path) -> dict[str, Declaration]:
    """Canonically validate every declaration and collision without emitting an operation."""

    declarations: dict[str, Declaration] = {}
    resource_ids: dict[str, str] = {}
    destinations: dict[str, str] = {}
    fragments: dict[str, Mapping[str, Any]] = {}
    for path in contract_paths(components_dir):
        try:
            document = load_file(path)
        except RegistryLoadError as exc:
            raise RootResourceError(f"{path.name}: unreadable contract ({exc})") from None
        body = document.get("component") if isinstance(document, dict) else None
        if not isinstance(body, dict):
            continue
        declaration = declaration_from_body(body, path, repo_root=repo_root)
        if declaration is None:
            continue
        owner = declaration.resource_owner
        if owner in declarations:
            raise RootResourceError(f"duplicate root-resource declaration owner {owner!r}")
        try:
            canonical_fragment = F.load_manifest(declaration.fragment, repo_root=repo_root)
        except F.ManifestError as exc:
            raise RootResourceError(f"{owner}.emitter.root_resources.fragment: {exc}") from None
        if canonical_fragment.sha256 != declaration.fragment_sha256:
            raise RootResourceError(
                f"{owner}.emitter.root_resources.fragment: pure and canonical manifest digests differ"
            )
        for section in ("units", "dbus_policies"):
            for resource_id, spec in declaration.fragment[section].items():
                prior = resource_ids.get(resource_id)
                if prior is not None:
                    raise RootResourceError(f"resource id {resource_id!r} from {owner} collides with owner {prior}")
                resource_ids[resource_id] = owner
                destination = spec["path"]
                prior = destinations.get(destination)
                if prior is not None:
                    raise RootResourceError(
                        f"resource destination {destination!r} from {owner} collides with owner {prior}"
                    )
                destinations[destination] = owner
        declarations[owner] = declaration
        fragments[f"health1-{owner}"] = declaration.fragment
    base_path = Path(components_dir) / "host-substrate.manifest.yaml"
    try:
        base = yaml.safe_load(base_path.read_text(encoding="utf-8"))
        F.load_manifest(HR.merge(base, fragments), repo_root=repo_root)
    except (OSError, yaml.YAMLError, HR.IdentityRefused, F.ManifestError) as exc:
        raise RootResourceError(f"Health1 root-resource catalog cannot compose with host-substrate: {exc}") from None
    return declarations


def selected_manifest(
    declaration: Declaration, *, components_dir: Path, repo_root: Path
) -> tuple[Mapping[str, Any], F.Manifest]:
    """Merge one owner through the canonical root merge and manifest loader."""

    base_path = Path(components_dir) / "host-substrate.manifest.yaml"
    try:
        base = yaml.safe_load(base_path.read_text(encoding="utf-8"))
        merged = HR.merge(base, {f"health1-{declaration.resource_owner}": declaration.fragment})
        return merged, F.load_manifest(merged, repo_root=repo_root)
    except (OSError, yaml.YAMLError, HR.IdentityRefused, F.ManifestError) as exc:
        raise RootResourceError(f"{declaration.resource_owner}: fragment composition refused: {exc}") from None


def validate_application_operation(
    op: Any,
    actual_manifest: F.Manifest,
    *,
    components_dir: Path,
    repo_root: Path,
) -> None:
    """Revalidate one marker-bearing operation at the host-substrate application seam."""

    provenance = op.provenance
    if PROVENANCE_MARKER not in provenance:
        return
    from tools.germinate.health1_root_contract import _exact

    _exact(f"{op.operation_id}.provenance", provenance, PROVENANCE_KEYS)
    if provenance[PROVENANCE_MARKER] != SCHEMA:
        raise RootResourceError(f"{op.operation_id}: root-resource provenance schema drifted")
    owner = provenance["resource_owner"]
    declarations = catalog(components_dir, repo_root=repo_root)
    declaration = declarations.get(owner)
    if declaration is None:
        raise RootResourceError(f"{op.operation_id}: semantic owner {owner!r} has no declaration")
    expected_receipt = {"component": PHYSICAL_APPLIER, "resource_owner": owner}
    observed_receipt = {
        "component": provenance["receipt_component"],
        "resource_owner": provenance["receipt_resource_owner"],
    }
    if op.owner != owner:
        raise RootResourceError(f"{op.operation_id}: mutation owner {op.owner!r} != semantic owner {owner!r}")
    if provenance["physical_applier"] != PHYSICAL_APPLIER or provenance["planner"] != PHYSICAL_APPLIER:
        raise RootResourceError(f"{op.operation_id}: physical applier must remain {PHYSICAL_APPLIER}")
    if observed_receipt != expected_receipt:
        raise RootResourceError(f"{op.operation_id}: receipt attribution drifted from {expected_receipt}")
    if provenance["owner_contract_digest"] != declaration.owner_contract_digest:
        raise RootResourceError(f"{op.operation_id}: owner contract digest changed since composition")
    if provenance["root_resource_fragment_sha256"] != declaration.fragment_sha256:
        raise RootResourceError(f"{op.operation_id}: root-resource fragment changed since composition")
    _expected_doc, expected_manifest = selected_manifest(
        declaration, components_dir=components_dir, repo_root=repo_root
    )
    if actual_manifest.sha256 != expected_manifest.sha256 or provenance["manifest_sha256"] != expected_manifest.sha256:
        raise RootResourceError(f"{op.operation_id}: selected root-resource manifest changed since composition")
    resource_key = "unit" if op.kind == "unit.system.install" else "policy"
    section = "units" if resource_key == "unit" else "dbus_policies"
    allowed_kinds = {"unit.system.install", "dbus_policy.install", "dbus_policy.retire"}
    if op.kind not in allowed_kinds or op.desired.get(resource_key) not in declaration.fragment[section]:
        raise RootResourceError(f"{op.operation_id}: operation does not name the selected owner's exact resource")
    try:
        resolved = F.resolve(op.kind, dict(op.desired), expected_manifest)
    except F.ParamError as exc:
        raise RootResourceError(f"{op.operation_id}: {exc}") from None
    prefix = "staged:" if getattr(op, "execution_scope", "all") == "staged-cutover" else ""
    if op.target != prefix + resolved.subject:
        raise RootResourceError(f"{op.operation_id}: target no longer resolves from the selected owner declaration")


def _steps(declaration: Declaration, leg: str) -> list[tuple[str, dict[str, str]]]:
    units = declaration.fragment["units"]
    policies = declaration.fragment["dbus_policies"]
    if leg in {"install", "configure", "update"}:
        return [
            *(
                ("unit.system.install", {"unit": uid, "state": "present", "sha256": units[uid]["sha256"]})
                for uid in sorted(units)
            ),
            *(
                ("dbus_policy.install", {"policy": pid, "sha256": policies[pid]["sha256"]})
                for pid in sorted(policies)
            ),
        ]
    if leg == "remove":
        return [
            *(("dbus_policy.retire", {"policy": pid}) for pid in sorted(policies)),
            *(("unit.system.install", {"unit": uid, "state": "absent", "sha256": units[uid]["sha256"]}) for uid in sorted(units)),
        ]
    raise RootResourceError(f"unsupported Health1 root-resource lifecycle leg {leg!r}")


def compose(
    resource_owner: str,
    leg: str,
    observed_subjects: Mapping[str, Any],
    *,
    components_dir: Path,
    repo_root: Path,
) -> Composition:
    """Explicitly compose exactly one owner's fragment into host operation data."""

    declarations = catalog(components_dir, repo_root=repo_root)
    declaration = declarations.get(resource_owner)
    if declaration is None:
        raise RootResourceError(f"resource owner {resource_owner!r} has no Health1 root-resource declaration")
    merged_doc, manifest = selected_manifest(
        declaration, components_dir=components_dir, repo_root=repo_root
    )
    staged = leg == "update"
    operations = []
    for family, desired in _steps(declaration, leg):
        try:
            resolved = F.resolve(family, desired, manifest)
        except F.ParamError as exc:
            raise RootResourceError(f"{resource_owner}: {exc}") from None
        target = ("staged:" if staged else "") + resolved.subject
        current = observed_subjects.get(target)
        if current == resolved.after or (leg == "remove" and current is None):
            continue
        tag = hashlib.sha256(target.encode("utf-8")).hexdigest()[:10]
        operation = {
            "operation_id": f"health1-{resource_owner}-{family.replace('.', '-')}-{tag}",
            "layer": 0,
            "kind": family,
            "target": target,
            "precondition": {"observed_sha256": F.sha256_text(F.canonical(current))},
            "desired": desired,
            "inverse": {"restore": "preimage"},
            "privilege": "root",
            "owner": resource_owner,
            "provenance": {
                "planner": PHYSICAL_APPLIER,
                PROVENANCE_MARKER: SCHEMA,
                "physical_applier": PHYSICAL_APPLIER,
                "resource_owner": resource_owner,
                "receipt_component": PHYSICAL_APPLIER,
                "receipt_resource_owner": resource_owner,
                "owner_contract_digest": declaration.owner_contract_digest,
                "root_resource_fragment_sha256": declaration.fragment_sha256,
                "manifest_sha256": manifest.sha256,
            },
            "crash_contract": "write-ahead-inverse-durable",
            "side_effect_free": False,
        }
        if leg == "remove":
            operation["gate"] = "substrate-retire"
        if staged:
            operation["execution_scope"] = "staged-cutover"
        operations.append(operation)
    return Composition(
        resource_owner,
        declaration.owner_contract_digest,
        declaration.fragment_sha256,
        merged_doc,
        manifest.sha256,
        tuple(operations),
    )
