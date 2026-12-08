#!/usr/bin/env python3
"""health_subscriptions — the health collector's subscription set as DATA (T-5980, ORG-080).

The fleet health collector (tools/health_collector.py) reads every uniform health emitter
(ORG-068 SS92). WHICH emitters it reads used to be code (a tuple of host services plus a
persona fan-out). It is now derived from the registry's emitter declarations:

  (a) collector-ready contract ``emitter:`` blocks, scanned over tools/germinate/components/*.yaml
      (NON_CONTRACT_SUFFIXES files are skipped: invariant lists, manifests, sidecars):
        * ``interface: org.pantheon.PersonaController1`` (session bus): fans out over the
          persona roster as ``persona-controller.<persona>``; registry_component is the
          declaring contract's id.
        * ``interface: org.pantheon.Health1`` (system bus): one row per ``endpoints:`` item
          ``{component_id, bus_name, object_path}``; ``endpoints`` is REQUIRED for Health1
          and REJECTED for PersonaController1.
  (b) the sidecar tools/germinate/components/health-collector.subscriptions.yaml: rows for
      a component that needs a collector input but has no collector-ready emitter declaration yet: D-Bus
      Health1 rows and bounded ``file_freshness`` rows. A sidecar row is refused as soon as
      its registry_component's own contract declares an emitter (retire the row).

Every malformed or contradictory declaration raises SubscriptionError; nothing is guessed
and nothing is silently dropped. Pure reads of YAML files: no bus, no registry/systems.yaml
unless the caller passes ``registry_ids``.
"""
from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from tools.germinate import health1_root_contract as HRC

HEALTH1_INTERFACE = "org.pantheon.Health1"
PC_INTERFACE = "org.pantheon.PersonaController1"
INTERFACE_BUS = {PC_INTERFACE: "session", HEALTH1_INTERFACE: "system"}

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPONENTS_DIR = Path(__file__).resolve().parent / "germinate" / "components"
SIDECAR_NAME = "health-collector.subscriptions.yaml"
#: files under components/ that are not component contracts (the ONE list; the handler imports it)
NON_CONTRACT_SUFFIXES = (".invariants.yaml", ".manifest.yaml", ".subscriptions.yaml")

_COMPONENT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_BUS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_-]*)+$")
_OBJECT_PATH_RE = re.compile(r"^/[A-Za-z0-9_]+(/[A-Za-z0-9_]+)*$")
_TICKET_RE = re.compile(r"^T-[0-9]+$")
_IDENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")   # == health_export._IDENT_RE (persona / account)
_MAX_NAME = 255


class SubscriptionError(ValueError):
    """The registry's emitter declarations do not yield a usable subscription set."""


@dataclass(frozen=True)
class Subscription:
    component_id: str
    kind: str                     # "host_service" | "persona_controller" | "file_freshness"
    registry_component: str
    bus_class: str                # "system" | "session" | "file"
    interface: str | None
    bus_name: str | None = None   # host services only
    object_path: str | None = None
    persona: str | None = None    # persona controllers only
    account: str | None = None
    file_path: str | None = None
    ok_age_s: int | None = None
    crit_age_s: int | None = None
    warning_error: str | None = None


def _is_str(v: object, pattern: re.Pattern) -> bool:
    return isinstance(v, str) and len(v) <= _MAX_NAME and v.isascii() and bool(pattern.fullmatch(v))


def contract_paths(components_dir: Path) -> list[Path]:
    return [p for p in sorted(Path(components_dir).glob("*.yaml")) if not p.name.endswith(NON_CONTRACT_SUFFIXES)]


def _load(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SubscriptionError(f"{path.name}: unreadable ({exc.__class__.__name__})") from exc


def declared_emitters(components_dir: Path | None = None) -> dict[str, dict]:
    """Collector-ready emitters; declaration-only root resources await T-5990 activation."""

    out: dict[str, dict] = {}
    for path in contract_paths(components_dir or COMPONENTS_DIR):
        doc = _load(path)
        body = doc.get("component") if isinstance(doc, dict) else None
        if not isinstance(body, dict):
            continue
        emitter = body.get("emitter")
        if emitter is None:
            continue
        cid = body.get("id")
        if not _is_str(cid, _COMPONENT_RE):
            raise SubscriptionError(f"{path.name}: emitter declared on a contract without a usable id")
        if not isinstance(emitter, dict):
            raise SubscriptionError(f"{cid}: emitter block is not a mapping")
        if "root_resources" in emitter:
            try:
                declaration = HRC.declaration_from_body(body, path)
            except HRC.RootResourceError as exc:
                raise SubscriptionError(f"{cid}: invalid declaration-only root_resources: {exc}") from None
            if declaration is None:
                raise SubscriptionError(f"{cid}: root_resources declaration disappeared during validation")
            continue
        out[cid] = emitter
    return out


def _host_row(where: str, row: object, registry_component: str, interface: str) -> Subscription:
    if not isinstance(row, dict):
        raise SubscriptionError(f"{where}: endpoint row is not a mapping")
    cid, bus_name, path = row.get("component_id"), row.get("bus_name"), row.get("object_path")
    if not _is_str(cid, _COMPONENT_RE):
        raise SubscriptionError(f"{where}: malformed component_id {cid!r}")
    if not _is_str(bus_name, _BUS_NAME_RE):
        raise SubscriptionError(f"{where}: {cid}: malformed bus_name {bus_name!r}")
    if not _is_str(path, _OBJECT_PATH_RE):
        raise SubscriptionError(f"{where}: {cid}: malformed object_path {path!r}")
    return Subscription(cid, "host_service", registry_component, "system", interface, bus_name, path)


def _emitter_rows(cid: str, emitter: dict, personas) -> list[Subscription]:
    interface = emitter.get("interface")
    bus = INTERFACE_BUS.get(interface)
    if bus is None:
        raise SubscriptionError(f"{cid}: emitter interface {interface!r} is not a known health interface")
    if "bus" in emitter and emitter["bus"] != bus:
        raise SubscriptionError(f"{cid}: emitter bus {emitter['bus']!r} disagrees with {interface} ({bus})")
    endpoints = emitter.get("endpoints")
    if interface == PC_INTERFACE:
        if endpoints is not None:
            raise SubscriptionError(f"{cid}: endpoints are not allowed on a {PC_INTERFACE} emitter (it fans out over the roster)")
        rows = []
        for persona, account, _pane in personas:
            if not (_is_str(persona, _IDENT_RE) and _is_str(account, _IDENT_RE)):
                continue
            rows.append(Subscription(f"persona-controller.{persona}", "persona_controller", cid, "session",
                                     interface, persona=persona, account=account))
        return rows
    if not isinstance(endpoints, list) or not endpoints:
        raise SubscriptionError(f"{cid}: a {HEALTH1_INTERFACE} emitter must declare endpoints "
                                "[{component_id, bus_name, object_path}]")
    return [_host_row(f"{cid} endpoints", row, cid, interface) for row in endpoints]


def _sidecar_rows(components_dir: Path, declared: dict[str, dict], registry_ids) -> list[Subscription]:
    path = Path(components_dir) / SIDECAR_NAME
    if not path.is_file():
        return []
    doc = _load(path) or {}
    rows = doc.get("subscriptions") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise SubscriptionError(f"{SIDECAR_NAME}: `subscriptions:` is not a list")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise SubscriptionError(f"{SIDECAR_NAME}: row is not a mapping")
        reg = row.get("registry_component")
        if not _is_str(reg, _COMPONENT_RE):
            raise SubscriptionError(f"{SIDECAR_NAME}: malformed registry_component {reg!r}")
        if not _is_str(row.get("ticket"), _TICKET_RE):
            raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: malformed ticket {row.get('ticket')!r}")
        if reg in declared:
            raise SubscriptionError(f"{SIDECAR_NAME}: {reg} now declares an emitter in its contract; "
                                    "retire its sidecar rows")
        if registry_ids is not None and reg not in registry_ids:
            raise SubscriptionError(f"{SIDECAR_NAME}: registry_component {reg!r} is not a registry system")
        kind = row.get("kind", "host_service")
        if kind == "file_freshness":
            if "interface" in row or "bus_name" in row or "object_path" in row:
                raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: bus fields are not allowed on file_freshness")
            cid, raw_path = row.get("component_id"), row.get("path")
            if not _is_str(cid, _COMPONENT_RE):
                raise SubscriptionError(f"{SIDECAR_NAME}: malformed component_id {cid!r}")
            path = Path(raw_path) if isinstance(raw_path, str) else None
            if path is None or not path.is_absolute() or ".." in path.parts:
                raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: path must be an absolute path without traversal")
            ok_age, crit_age = row.get("ok_age_seconds"), row.get("crit_age_seconds")
            if not isinstance(ok_age, int) or isinstance(ok_age, bool) or ok_age <= 0:
                raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: ok_age_seconds must be a positive integer")
            if not isinstance(crit_age, int) or isinstance(crit_age, bool) or crit_age <= ok_age:
                raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: crit_age_seconds must be greater than ok_age_seconds")
            warning_error = row.get("warning_error")
            if not isinstance(warning_error, str) or not warning_error or len(warning_error) > 128:
                raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: warning_error must be a non-empty bounded string")
            out.append(Subscription(cid, kind, reg, "file", None, file_path=str(path),
                                    ok_age_s=ok_age, crit_age_s=crit_age,
                                    warning_error=warning_error))
            continue
        if kind != "host_service":
            raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: unknown kind {kind!r}")
        if row.get("interface") != HEALTH1_INTERFACE:
            raise SubscriptionError(f"{SIDECAR_NAME}: {reg}: interface must be {HEALTH1_INTERFACE}, got {row.get('interface')!r}")
        out.append(_host_row(SIDECAR_NAME, row, reg, HEALTH1_INTERFACE))
    return out


def derive(personas, components_dir: Path | None = None, *, registry_ids=None) -> tuple[Subscription, ...]:
    """The subscription set for ``personas`` (the roster) from the contracts + sidecar.

    ``registry_ids``: optional set of registry system ids. The runtime collector passes None
    (its poll path reads only its own data); the configure handler passes the systems.yaml ids,
    and a sidecar registry_component outside them is then a SubscriptionError."""

    components_dir = Path(components_dir or COMPONENTS_DIR)
    personas = list(personas)
    declared = declared_emitters(components_dir)
    rows: list[Subscription] = []
    for cid in sorted(declared):
        rows.extend(_emitter_rows(cid, declared[cid], personas))
    rows.extend(_sidecar_rows(components_dir, declared, registry_ids))
    seen: set[str] = set()
    for row in rows:
        if row.component_id in seen:
            raise SubscriptionError(f"duplicate component_id {row.component_id!r} in the subscription set")
        seen.add(row.component_id)
    return tuple(rows)


def _git_state_reader(repo_root: Path):
    """``() -> (head_sha, index_locked) | None``; None when git state is unreadable.

    The lock path comes from ``git rev-parse --git-path index.lock`` (computed once; a worktree's
    ``.git`` is a file, so ``<repo>/.git/index.lock`` would never see its lock)."""

    root = Path(repo_root)

    def _git(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                                 timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        text = out.stdout.strip()
        return text if out.returncode == 0 and text else None

    raw = _git("rev-parse", "--git-path", "index.lock")
    lock = None if raw is None else (Path(raw) if Path(raw).is_absolute() else root / raw)

    def read():
        head = _git("rev-parse", "HEAD")
        if head is None or lock is None:
            return None
        return head, lock.exists()

    return read


def derive_stable(personas, components_dir: Path | None = None, *, registry_ids=None,
                  repo_root: Path | None = None, git_state=None, sleep=time.sleep, attempts: int = 3):
    """``derive`` that survives a torn read while the live clone is mid-checkout (T-7903).

    A ``SubscriptionError`` is retried (up to ``attempts``, ~1s apart) only if the tree was in flux:
    HEAD differs before/after the attempt, or ``index.lock`` is held at either point. A mismatch at a
    stable HEAD with no lock, or with unreadable git state, raises at once (real drift)."""

    read = git_state or _git_state_reader(repo_root or REPO_ROOT)
    for attempt in range(1, attempts + 1):
        before = read()
        try:
            return derive(personas, components_dir, registry_ids=registry_ids)
        except SubscriptionError:
            after = read()
            in_flux = (before is not None and after is not None
                       and (before[0] != after[0] or before[1] or after[1]))
            if not in_flux or attempt == attempts:
                raise
            sleep(1.0)
