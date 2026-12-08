"""Pure Health1 root-resource declaration contract.

This is a below-spec validator for data nested under ORG-080's existing
``emitter`` authority.  It grants no operation kind or lifecycle authority.
Root-only catalog composition, manifest resolution and operation application
live in ``engine.emitter_root_resources``; this module is safe in seat and
service framework closures.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from tools.germinate.registry.contract_digest import ContractDigestError, compute_contract_digest

SCHEMA = "pantheon-health1-root-resources/v1"
PHYSICAL_APPLIER = "host-substrate"
ACTIVATION = "declaration_only"
LIFECYCLE = {
    "install": "converge",
    "configure": "converge",
    "update": "staged-converge",
    "remove": "retire",
}
ROOT_KEYS = frozenset({
    "schema", "activation", "resource_owner", "physical_applier",
    "receipt_attribution", "lifecycle", "fragment",
})
RECEIPT_KEYS = frozenset({"component", "resource_owner"})
FRAGMENT_KEYS = frozenset({"schema", "units", "dbus_policies"})
FRAGMENT_SCHEMA = "pantheon-host-substrate-manifest/v0"
PROVENANCE_MARKER = "root_resource_schema"
PROVENANCE_KEYS = frozenset({
    "planner", PROVENANCE_MARKER, "physical_applier", "resource_owner",
    "receipt_component", "receipt_resource_owner", "owner_contract_digest",
    "root_resource_fragment_sha256", "manifest_sha256",
})
NON_CONTRACT_SUFFIXES = (".invariants.yaml", ".manifest.yaml", ".subscriptions.yaml")
HEALTH1_INTERFACE = "org.pantheon.Health1"
EMITTER_KEYS = frozenset({
    "bus", "interface", "collector_attachment", "invariant_list_ref", "endpoints", "root_resources",
})
ENDPOINT_KEYS = frozenset({"component_id", "bus_name", "object_path"})
_COMPONENT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_BUS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_-]*)+$")
_OBJECT_PATH_RE = re.compile(r"^/[A-Za-z0-9_]+(/[A-Za-z0-9_]+)*$")
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_NAME = 255
_UNIT_DIR = "/etc/systemd/system/"
_DBUS_DIR = "/etc/dbus-1/system.d/"


class RootResourceError(ValueError):
    """A declaration or marker-bearing operation is inadmissible."""


@dataclass(frozen=True)
class Declaration:
    resource_owner: str
    owner_contract_digest: str
    fragment: Mapping[str, Any]
    fragment_sha256: str
    module_path: Path


def repo_root_for(module_path: Path) -> Path:
    parent = Path(module_path).parent
    if parent.name == "components" and parent.parent.name == "germinate" and parent.parent.parent.name == "tools":
        return parent.parent.parent.parent
    return parent


def _exact(where: str, value: Any, keys: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise RootResourceError(f"{where}: must be a mapping")
    missing, unknown = keys - set(value), set(value) - keys
    if missing or unknown:
        detail = []
        if missing:
            detail.append(f"missing {sorted(missing)}")
        if unknown:
            detail.append(f"unknown {sorted(map(str, unknown))}")
        raise RootResourceError(f"{where}: closed shape has " + "; ".join(detail))
    return value


def _usable_ascii(value: Any, pattern: re.Pattern[str]) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= _MAX_NAME
        and value.isascii()
        and bool(pattern.fullmatch(value))
    )


def _canonical(value: Any) -> str:
    """The exact canonical JSON algorithm used by the root manifest loader."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _entry(where: str, value: Any, keys: frozenset[str]) -> Mapping[str, Any]:
    return _exact(where, value, keys)


def _destination(where: str, value: Any, root: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise RootResourceError(f"{where}: {value!r} is not an absolute path")
    if posixpath.normpath(value) != value or value.endswith("/"):
        raise RootResourceError(f"{where}: {value!r} is not a normalized path")
    if not value.startswith(root) or "/" in value[len(root):]:
        raise RootResourceError(f"{where}: {value!r} must be a direct child of {root}")
    return value


def _source(where: str, spec: Mapping[str, Any], repo_root: Path) -> None:
    digest = spec["sha256"]
    if not isinstance(digest, str) or not _SHA_RE.fullmatch(digest):
        raise RootResourceError(f"{where}: sha256 pin missing")
    source = spec["source"]
    if (
        not isinstance(source, str)
        or not source
        or source.startswith("/")
        or posixpath.normpath(source) != source
        or ".." in source.split("/")
    ):
        raise RootResourceError(f"{where}: source must be a canonical repo-relative path")
    try:
        data = (repo_root / source).read_bytes()
    except OSError as exc:
        raise RootResourceError(f"{where}: source {source!r} unreadable: {exc}") from None
    if hashlib.sha256(data).hexdigest() != digest:
        raise RootResourceError(f"{where}: source {source!r} does not match its pinned sha256")


def _validate_fragment(fragment: Mapping[str, Any], where: str, repo_root: Path) -> str:
    """Validate the exact Health1 subset before a root composer sees it.

    The root seam independently reruns the canonical manifest loader.  Keeping
    this narrow validator here makes contract loading fail closed without
    pulling the root family resolver into daemon/seat closures.
    """

    if fragment["schema"] != FRAGMENT_SCHEMA:
        raise RootResourceError(f"{where}.schema: must be {FRAGMENT_SCHEMA}")
    for section, root in (("units", _UNIT_DIR), ("dbus_policies", _DBUS_DIR)):
        entries = fragment[section]
        for resource_id, raw in entries.items():
            resource_where = f"{where}.{section}.{resource_id}"
            if not isinstance(resource_id, str) or not _RESOURCE_ID_RE.fullmatch(resource_id):
                raise RootResourceError(f"{resource_where}: bad id")
            keys = (
                frozenset({"path", "source", "sha256", "enable"})
                if section == "units"
                else frozenset({"path", "source", "sha256"})
            )
            spec = _entry(resource_where, raw, keys)
            _destination(resource_where, spec["path"], root)
            if section == "units" and spec["enable"] is not False:
                raise RootResourceError(
                    f"{where}.units: exporter unit must declare enable: false (literal-dark)"
                )
            _source(resource_where, spec, repo_root)
    return hashlib.sha256(_canonical(fragment).encode("ascii")).hexdigest()


def _validate_emitter(owner: Any, emitter: Mapping[str, Any], where: str) -> None:
    """Close the exact declaration-only Health1 envelope before it may be deferred."""

    _exact(f"{where}.emitter", emitter, EMITTER_KEYS)
    if emitter["interface"] != HEALTH1_INTERFACE:
        raise RootResourceError(
            f"{where}.emitter.interface: declaration-only root resources require {HEALTH1_INTERFACE}"
        )
    if emitter["bus"] != "system":
        raise RootResourceError(f"{where}.emitter.bus: a {HEALTH1_INTERFACE} emitter must use system")
    invariant_ref = emitter["invariant_list_ref"]
    if not isinstance(invariant_ref, str) or not invariant_ref:
        raise RootResourceError(f"{where}.emitter.invariant_list_ref: must be a non-empty string")
    endpoints = emitter["endpoints"]
    if not isinstance(endpoints, list) or len(endpoints) != 1:
        raise RootResourceError(f"{where}.emitter.endpoints: must declare exactly one Health1 endpoint")
    endpoint = _exact(f"{where}.emitter.endpoints[0]", endpoints[0], ENDPOINT_KEYS)
    if endpoint["component_id"] != owner or not _usable_ascii(endpoint["component_id"], _COMPONENT_RE):
        raise RootResourceError(f"{where}.emitter.endpoints[0].component_id: must equal {owner!r}")
    if not _usable_ascii(endpoint["bus_name"], _BUS_NAME_RE):
        raise RootResourceError(f"{where}.emitter.endpoints[0].bus_name: malformed D-Bus name")
    if not _usable_ascii(endpoint["object_path"], _OBJECT_PATH_RE):
        raise RootResourceError(f"{where}.emitter.endpoints[0].object_path: malformed D-Bus object path")


def declaration_from_body(
    body: Mapping[str, Any], module_path: Path, *, repo_root: Path | None = None
) -> Declaration | None:
    """Validate one nested declaration and bind it to the canonical contract digest."""

    emitter = body.get("emitter")
    if emitter is None:
        return None
    if not isinstance(emitter, dict):
        raise RootResourceError("emitter: must be a mapping")
    raw = emitter.get("root_resources")
    if raw is None:
        return None
    owner = body.get("id")
    where = f"{owner or Path(module_path).name}.emitter.root_resources"
    _validate_emitter(owner, emitter, f"{owner or Path(module_path).name}")
    if emitter.get("collector_attachment") != "required":
        raise RootResourceError(
            f"{owner or Path(module_path).name}.emitter.collector_attachment: "
            "must preserve the required health-plane obligation"
        )
    root = _exact(where, raw, ROOT_KEYS)
    if root["schema"] != SCHEMA:
        raise RootResourceError(f"{where}.schema: must be {SCHEMA}")
    if root["activation"] != ACTIVATION:
        raise RootResourceError(f"{where}.activation: must be {ACTIVATION!r} until T-5990 activates the emitter")
    if not isinstance(owner, str) or root["resource_owner"] != owner:
        raise RootResourceError(f"{where}.resource_owner: must equal containing contract id {owner!r}")
    if root["physical_applier"] != PHYSICAL_APPLIER:
        raise RootResourceError(f"{where}.physical_applier: must be {PHYSICAL_APPLIER}")
    receipt = _exact(f"{where}.receipt_attribution", root["receipt_attribution"], RECEIPT_KEYS)
    if receipt != {"component": PHYSICAL_APPLIER, "resource_owner": owner}:
        raise RootResourceError(
            f"{where}.receipt_attribution: physical component must be host-substrate "
            f"and resource_owner must be {owner}"
        )
    if root["lifecycle"] != LIFECYCLE:
        raise RootResourceError(f"{where}.lifecycle: must be exactly {LIFECYCLE}")
    fragment = _exact(f"{where}.fragment", root["fragment"], FRAGMENT_KEYS)
    units, policies = fragment.get("units"), fragment.get("dbus_policies")
    if not isinstance(units, dict) or len(units) != 1:
        raise RootResourceError(f"{where}.fragment.units: must declare exactly one exporter unit")
    if not isinstance(policies, dict) or len(policies) != 1:
        raise RootResourceError(f"{where}.fragment.dbus_policies: must declare exactly one D-Bus policy")
    root_path = Path(repo_root or repo_root_for(Path(module_path)))
    try:
        canonical_digest = compute_contract_digest(Path(module_path))
    except ContractDigestError as exc:
        raise RootResourceError(f"{where}: {exc}") from None
    if body.get("contract_digest") != canonical_digest:
        raise RootResourceError(
            f"{where}: written owner contract digest {body.get('contract_digest')!r} "
            f"!= canonical {canonical_digest}"
        )
    fragment_sha256 = _validate_fragment(fragment, f"{where}.fragment", root_path)
    return Declaration(owner, canonical_digest, fragment, fragment_sha256, Path(module_path))
