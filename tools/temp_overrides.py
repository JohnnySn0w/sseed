#!/usr/bin/env python3
"""temp_overrides -- T-7696: one registry for TEMPORARY fleet-wide unit drop-ins.

WHY. Recovery armed temporary fleet overrides by hand (a per-seat drop-in on a templated user unit
plus a hand-made dated restore timer). A seat installed mid-override never got the drop-in, so it
silently ran without it (bridge/Herald missed usage-gate-off.conf on 2026-12-03). The list of what
is overridden, where, and until when now lives in ONE file, fleet/temporary-overrides.yaml:

  * persona_installer plans every LIVE entry that matches a seat as a seat-periodic-unit-install
    of the drop-in (a seat installed mid-override inherits it).
  * the seat-owned reaper (`reap`, run hourly by pantheon-temp-override-reap@<seat>.timer)
    removes an EXPIRED entry's drop-in, but only when the file is byte-identical to the registry
    content; a differing or symlinked file is drift: reported, never removed.
  * the seat-parity axis temp-override-parity runs `audit --bool`; `audit` prints coded findings.

EXPIRY IS MANDATORY. An entry with no (or malformed) `expires_at` refuses to load, and the whole
registry is refused with it: no override without an armed clear. The window is bounded:
expires_at - (not_before, or the load time when absent) may not exceed 30 days.

LIFECYCLE. To end an override early, set expires_at to now. To remove an entry, MOVE it to
`retired:` (do not just delete it): a deleted entry orphans its drop-in, because the reaper and the
UNREGISTERED scan only walk the registry. A tombstone ({id, unit_template, dropin, dropin_scope,
sha256 of the content, retired_at}) is treated like an expired entry (removed only when the file's
sha256 matches, else drift; the audit reports it as EXPIRED_PRESENT, never UNREGISTERED) and is
ignored by the loader 7 days after retired_at.

RESTART. `restart: true` acts only when the reaper removes the drop-in; arming never restarts.
It runs `systemctl --user try-restart <unit>@<persona>`: a stopped (paused/asleep) unit stays
stopped. With dropin_scope=template the drop-in covers every instance on the account, but only
the persona's own instance is try-restarted.

Registry schema (overrides[]): id, ticket, dropin_scope (template [default] | instance), unit_template (e.g. pantheon-keep-going@.service),
dropin (file name, *.conf), content (exact bytes), scope ("all" | {harness: claude|codex} |
{personas: [..]}), not_before (optional), expires_at (required, UTC), restart (bool, default
false). `known_permanent[]` ({unit_template, dropin}) lists hand-made PERMANENT drop-ins the
audit must not call unregistered; the installer's own drop-ins are derived from its plan.

Exit codes of `audit`: 0 clean, 1 findings, 3 unknown (registry/dir unreadable, installer set
not derivable): unknown is never read as clean.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

import yaml

# T-7916: run as a script (the systemd reaper unit) sys.path[0] is tools/, so the lazy
# `from tools import persona_installer` needs the repo root on sys.path.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_RELPATH = Path("fleet") / "temporary-overrides.yaml"
# same marker the installer writes (tools/persona_installer_activation.MANAGED_MARKER)
_MANAGED_MARKER = "Managed by pantheon persona installer"

_UNIT_TEMPLATE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*@\.(?:service|timer)\Z")
_DROPIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.conf\Z")
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*\Z")
_PERSONA_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")

F_MISSING = "OVERRIDE_MISSING_LIVE"
F_EXPIRED = "OVERRIDE_EXPIRED_PRESENT"
F_DRIFTED = "OVERRIDE_DRIFTED"
F_UNREGISTERED = "OVERRIDE_UNREGISTERED"
F_RELOAD_FAILED = "OVERRIDE_RELOAD_FAILED"
F_RESTART_FAILED = "OVERRIDE_RESTART_FAILED"

MAX_HORIZON = timedelta(days=30)
TOMBSTONE_TTL = timedelta(days=7)
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class RegistryError(Exception):
    """The registry is malformed; nothing is loaded."""


@dataclass(frozen=True)
class Override:
    id: str
    ticket: str
    unit_template: str
    dropin: str
    content: str
    scope: object  # "all" | ("harness", value) | ("personas", tuple)
    not_before: datetime | None
    expires_at: datetime
    restart: bool = False
    # template: <unit>@.service.d/ (applies to every instance on the account; the live practice)
    # instance: <unit>@<persona>.service.d/
    dropin_scope: str = "template"

    @property
    def expected_sha256(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Tombstone:
    """A retired entry: its drop-in is still cleared (sha256 match only) until retired_at + 7d."""

    id: str
    unit_template: str
    dropin: str
    dropin_scope: str
    sha256: str
    retired_at: datetime

    @property
    def expected_sha256(self) -> str:
        return self.sha256


@dataclass(frozen=True)
class Registry:
    overrides: tuple[Override, ...] = ()
    retired: tuple[Tombstone, ...] = ()
    known_permanent: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Finding:
    code: str
    override_id: str
    path: str
    detail: str = ""

    def line(self) -> str:
        tail = f" {self.detail}" if self.detail else ""
        return f"{self.code} {self.override_id} {self.path}{tail}"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: object, field_name: str, oid: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise RegistryError(f"{oid}: {field_name} {value!r} is not an ISO-8601 timestamp") from None
    else:
        raise RegistryError(f"{oid}: {field_name} must be an ISO-8601 UTC timestamp, got {value!r}")
    if dt.tzinfo is None:
        raise RegistryError(f"{oid}: {field_name} {value!r} has no timezone; write it in UTC (Z)")
    return dt.astimezone(timezone.utc)


def _parse_scope(raw: object, oid: str) -> object:
    if raw == "all":
        return "all"
    if isinstance(raw, dict) and len(raw) == 1:
        (key, val), = raw.items()
        if key == "harness" and val in ("claude", "codex"):
            return ("harness", val)
        if key == "personas" and isinstance(val, list) and val and all(
                isinstance(p, str) and _PERSONA_RE.match(p) for p in val):
            return ("personas", tuple(val))
    raise RegistryError(f"{oid}: scope must be 'all', {{harness: claude|codex}} or {{personas: [..]}}")


def _parse_override(raw: object, index: int, now: datetime) -> Override:
    if not isinstance(raw, dict):
        raise RegistryError(f"overrides[{index}] is not a mapping")
    oid = str(raw.get("id") or f"overrides[{index}]")
    if not isinstance(raw.get("id"), str) or not _ID_RE.match(raw["id"]):
        raise RegistryError(f"overrides[{index}]: id is required (lowercase slug)")
    if not raw.get("ticket"):
        raise RegistryError(f"{oid}: ticket is required")
    if "expires_at" not in raw or raw["expires_at"] in (None, ""):
        raise RegistryError(f"{oid}: expires_at is mandatory (no override without an armed clear)")
    unit = raw.get("unit_template")
    if not isinstance(unit, str) or not _UNIT_TEMPLATE_RE.match(unit):
        raise RegistryError(f"{oid}: unit_template must look like name@.service")
    dropin = raw.get("dropin")
    if not isinstance(dropin, str) or not _DROPIN_RE.match(dropin):
        raise RegistryError(f"{oid}: dropin must be a bare *.conf file name")
    content = raw.get("content")
    if not isinstance(content, str) or not content.strip():
        raise RegistryError(f"{oid}: content must be a non-empty string")
    restart = raw.get("restart", False)
    if not isinstance(restart, bool):
        raise RegistryError(f"{oid}: restart must be a boolean")
    dropin_scope = raw.get("dropin_scope", "template")
    if dropin_scope not in ("template", "instance"):
        raise RegistryError(f"{oid}: dropin_scope must be 'template' or 'instance'")
    not_before = (_parse_ts(raw["not_before"], "not_before", oid)
                  if raw.get("not_before") not in (None, "") else None)
    expires_at = _parse_ts(raw["expires_at"], "expires_at", oid)
    if not_before is not None and expires_at <= not_before:
        raise RegistryError(f"{oid}: expires_at must be after not_before")
    if expires_at - (not_before or now) > MAX_HORIZON:
        raise RegistryError(
            f"{oid}: expires_at is more than {MAX_HORIZON.days} days after "
            f"{'not_before' if not_before else 'now'}; temporary overrides are bounded")
    return Override(
        id=raw["id"], ticket=str(raw["ticket"]), unit_template=unit, dropin=dropin, content=content,
        scope=_parse_scope(raw.get("scope"), oid), not_before=not_before, expires_at=expires_at,
        restart=restart, dropin_scope=dropin_scope,
    )


def _parse_tombstone(raw: object, index: int) -> Tombstone:
    if not isinstance(raw, dict):
        raise RegistryError(f"retired[{index}] is not a mapping")
    tid = str(raw.get("id") or f"retired[{index}]")
    if not isinstance(raw.get("id"), str) or not _ID_RE.match(raw["id"]):
        raise RegistryError(f"retired[{index}]: id is required (lowercase slug)")
    unit, dropin = raw.get("unit_template"), raw.get("dropin")
    if not isinstance(unit, str) or not _UNIT_TEMPLATE_RE.match(unit):
        raise RegistryError(f"{tid}: unit_template must look like name@.service")
    if not isinstance(dropin, str) or not _DROPIN_RE.match(dropin):
        raise RegistryError(f"{tid}: dropin must be a bare *.conf file name")
    scope = raw.get("dropin_scope", "template")
    if scope not in ("template", "instance"):
        raise RegistryError(f"{tid}: dropin_scope must be 'template' or 'instance'")
    sha = raw.get("sha256")
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        raise RegistryError(f"{tid}: sha256 must be 64 lowercase hex digits (the retired content)")
    if raw.get("retired_at") in (None, ""):
        raise RegistryError(f"{tid}: retired_at is required")
    return Tombstone(tid, unit, dropin, scope, sha, _parse_ts(raw["retired_at"], "retired_at", tid))


def parse_registry(data: object, now: datetime | None = None) -> Registry:
    now = now or now_utc()
    if data is None:
        return Registry()
    if not isinstance(data, dict):
        raise RegistryError("registry root must be a mapping")
    entries = data.get("overrides") or []
    if not isinstance(entries, list):
        raise RegistryError("overrides must be a list")
    overrides = tuple(_parse_override(e, i, now) for i, e in enumerate(entries))
    tomb_raw = data.get("retired") or []
    if not isinstance(tomb_raw, list):
        raise RegistryError("retired must be a list")
    tombs_all = tuple(_parse_tombstone(t, i) for i, t in enumerate(tomb_raw))
    tombs = tuple(t for t in tombs_all if now - t.retired_at <= TOMBSTONE_TTL)
    ids = [o.id for o in overrides] + [t.id for t in tombs_all]
    if len(set(ids)) != len(ids):
        raise RegistryError("duplicate override id")
    pairs = [(o.unit_template, o.dropin, o.dropin_scope) for o in overrides]
    if len(set(pairs)) != len(pairs):
        raise RegistryError("two overrides write the same unit_template/dropin file in the same scope")
    live_files = set(pairs)
    for t in tombs_all:
        if (t.unit_template, t.dropin, t.dropin_scope) in live_files:
            raise RegistryError(f"{t.id}: retired file is also an active override; retire or keep, not both")
    perm: list[tuple[str, str]] = []
    for i, item in enumerate(data.get("known_permanent") or []):
        if (not isinstance(item, dict) or not _UNIT_TEMPLATE_RE.match(str(item.get("unit_template", "")))
                or not _DROPIN_RE.match(str(item.get("dropin", "")))):
            raise RegistryError(f"known_permanent[{i}] needs unit_template and dropin")
        perm.append((item["unit_template"], item["dropin"]))
    return Registry(overrides, tombs, tuple(perm))


def load_registry(repo_root: Path = REPO_ROOT, now: datetime | None = None) -> Registry:
    """A missing file is an empty registry (feature absent); a malformed one raises."""
    path = Path(repo_root) / REGISTRY_RELPATH
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Registry()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RegistryError(f"{path}: {exc}") from None
    return parse_registry(data, now)


def status(o: Override, now: datetime) -> str:
    """pending | live | expired; live is [not_before, expires_at)."""
    if o.not_before is not None and now < o.not_before:
        return "pending"
    return "expired" if now >= o.expires_at else "live"


def applies(o: Override, persona: str, harness: str) -> bool:
    harness_n = "codex" if str(harness).startswith("codex") else "claude"
    if o.scope == "all":
        return True
    kind, val = o.scope  # type: ignore[misc]
    return harness_n == val if kind == "harness" else persona in val


def unit_instance(o: "Override | Tombstone", persona: str) -> str:
    return o.unit_template.replace("@.", f"@{persona}.")


def dropin_dirname(o: "Override | Tombstone", persona: str) -> str:
    if not _PERSONA_RE.match(persona or ""):
        raise RegistryError(f"persona {persona!r} is not a bare seat name")
    if o.dropin_scope == "template":
        return o.unit_template + ".d"
    return unit_instance(o, persona) + ".d"


def both_dirnames(o: "Override | Tombstone", persona: str) -> tuple[str, str]:
    """(template dir, instance dir) names for the audit's UNREGISTERED scan."""
    dropin_dirname(o, persona)  # validates the persona
    return o.unit_template + ".d", unit_instance(o, persona) + ".d"


def live_overrides_for(registry: Registry, persona: str, harness: str, now: datetime) -> list[Override]:
    return [o for o in registry.overrides if status(o, now) == "live" and applies(o, persona, harness)]


def dropin_install_entries(
    registry: Registry, persona: str, harness: str, now: datetime, banner: str,
) -> list[tuple[str, str, str]]:
    """(operation_id, filename relative to the seat unit dir, content) for the installer."""
    return [
        (f"periodic.override.{o.id}.dropin", f"{dropin_dirname(o, persona)}/{o.dropin}", banner + o.content)
        for o in live_overrides_for(registry, persona, harness, now)
    ]


# --------------------------------------------------------------------------- file inspection


def _strip_banner(raw: bytes) -> bytes:
    lines = raw.splitlines(keepends=True)
    if lines and lines[0].startswith(f"# {_MANAGED_MARKER}".encode()):
        lines = lines[1:]
        if lines and lines[0].startswith(b"# instance="):
            lines = lines[1:]
    return b"".join(lines)


def inspect_dropin(unit_dir: Path, o: "Override | Tombstone", persona: str) -> tuple[str, Path]:
    """('absent'|'identical'|'differs'|'unsafe', path). lstat only, never follows a symlink: a
    symlinked drop-in (or a symlinked/non-directory .d) is 'unsafe', which callers treat as drift."""
    d = Path(unit_dir) / dropin_dirname(o, persona)
    path = d / o.dropin
    try:
        dst = os.lstat(d)
    except FileNotFoundError:
        return "absent", path
    if not stat.S_ISDIR(dst.st_mode):
        return "unsafe", path
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent", path
    if not stat.S_ISREG(st.st_mode):
        return "unsafe", path
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "unsafe", path
        raise
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read()
    want = o.expected_sha256
    if hashlib.sha256(raw).hexdigest() == want or hashlib.sha256(_strip_banner(raw)).hexdigest() == want:
        return "identical", path
    return "differs", path


# --------------------------------------------------------------------------- reaper


Runner = Callable[[Sequence[str]], int]


def _default_runner(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), check=False).returncode


def _clearable(registry: Registry, now: datetime) -> list:
    """Expired entries and live tombstones: whose drop-in the reaper clears (sha256 match only)."""
    return [o for o in registry.overrides if status(o, now) == "expired"] + list(registry.retired)


def reap(
    registry: Registry, persona: str, unit_dir: Path, now: datetime, *,
    harness: str = "claude", run: Runner = _default_runner,
) -> list[Finding]:
    """Remove the drop-in of every EXPIRED entry or tombstone whose file matches the registered
    content (sha256). Differing/symlinked files are returned as OVERRIDE_DRIFTED and left alone.
    Idempotent. Scope is deliberately not consulted: an expired entry's file is ours to clear on any
    seat. A failed daemon-reload / try-restart is reported (reap_rc is then non-zero)."""
    findings: list[Finding] = []
    reloaded = False
    for o in _clearable(registry, now):
        retired = isinstance(o, Tombstone)
        state, path = inspect_dropin(unit_dir, o, persona)
        if state == "absent":
            continue
        if state != "identical":
            findings.append(Finding(F_DRIFTED, o.id, str(path),
                                    f"{'retired' if retired else 'expired'} but not byte-identical "
                                    "to the registry; left in place"))
            continue
        # the path is unit_dir/<resolved .d>/<bare name>: both parts are validated at load (regexes
        # forbid '/'), so this unlink cannot leave that directory
        if path.parent != Path(unit_dir) / dropin_dirname(o, persona) or path.name != o.dropin:
            findings.append(Finding(F_DRIFTED, o.id, str(path), "path escapes the drop-in directory; refused"))
            continue
        os.unlink(path)
        try:
            os.rmdir(path.parent)  # only if now empty
        except OSError:
            pass
        findings.append(Finding(F_EXPIRED, o.id, str(path), "removed (retired)" if retired else "removed"))
        if not reloaded:
            reloaded = True
            if run(["systemctl", "--user", "daemon-reload"]) != 0:
                findings.append(Finding(F_RELOAD_FAILED, o.id, str(path), "daemon-reload failed"))
        # try-restart never STARTS a stopped unit (a paused/asleep seat stays down)
        if not retired and o.restart:
            unit = unit_instance(o, persona)
            if run(["systemctl", "--user", "try-restart", unit]) != 0:
                findings.append(Finding(F_RESTART_FAILED, o.id, str(path), f"try-restart {unit} failed"))
    return findings


def reap_rc(findings: Iterable[Finding]) -> int:
    bad = {F_DRIFTED, F_RELOAD_FAILED, F_RESTART_FAILED}
    return 1 if any(f.code in bad for f in findings) else 0


# --------------------------------------------------------------------------- audit


def audit(
    registry: Registry, persona: str, harness: str, unit_dir: Path, now: datetime, *,
    installer_known: Iterable[tuple[str, str]] = (),
) -> list[Finding]:
    """Coded findings for one seat. installer_known = (dropin-dir name, file name) pairs the
    installer itself plans for this seat (derived from its plan, never hand-listed)."""
    out: list[Finding] = []
    for o in registry.overrides:
        st = status(o, now)
        if st == "pending" or not applies(o, persona, harness):
            continue
        state, path = inspect_dropin(unit_dir, o, persona)
        if st == "live":
            if state == "absent":
                out.append(Finding(F_MISSING, o.id, str(path), f"live until {o.expires_at.isoformat()}"))
            elif state != "identical":
                out.append(Finding(F_DRIFTED, o.id, str(path), "live but differs from the registry"))
        else:  # expired
            if state == "identical":
                out.append(Finding(F_EXPIRED, o.id, str(path), f"expired {o.expires_at.isoformat()}"))
            elif state != "absent":
                out.append(Finding(F_DRIFTED, o.id, str(path), "expired and differs from the registry"))
    for t in registry.retired:  # a tombstoned file is EXPIRED_PRESENT, never UNREGISTERED
        state, path = inspect_dropin(unit_dir, t, persona)
        if state == "identical":
            out.append(Finding(F_EXPIRED, t.id, str(path), "retired; awaiting the reaper"))
        elif state != "absent":
            out.append(Finding(F_DRIFTED, t.id, str(path), "retired and differs from the tombstone"))
    known = {(dropin_dirname(o, persona), o.dropin) for o in (*registry.overrides, *registry.retired)}
    for t, f in registry.known_permanent:  # a hand-made permanent drop-in, either dir
        known |= {(t + ".d", f), (t.replace("@.", f"@{persona}.") + ".d", f)}
    known |= set(installer_known)
    scan: set[str] = set()
    for o in (*registry.overrides, *registry.retired):
        scan.update(both_dirnames(o, persona))
    for dirname in sorted(scan):
        d = Path(unit_dir) / dirname
        try:
            names = sorted(os.listdir(d))
        except FileNotFoundError:
            continue
        for name in names:
            if (dirname, name) not in known:
                out.append(Finding(F_UNREGISTERED, "-", str(d / name),
                                   "not in the registry, known_permanent, or the installer plan"))
    return out


def installer_known_dropins(persona: str, repo_root: Path = REPO_ROOT) -> set[tuple[str, str]]:
    """(dir, file) drop-ins the installer's seat-core plan writes for this persona, taken from
    _seat_core_periodics itself so a new installer drop-in counts as known with no list edit."""
    from tools import persona_installer as pim  # lazy: heavy module

    manifest = pim.Manifest.load(Path(repo_root) / "instance.yaml", strict_flip_keys=False)
    plan = pim._seat_core_periodics(Path(repo_root), manifest, manifest.binding(persona), "# managed\n", "rev")
    known: set[tuple[str, str]] = set()
    for _op, filename, _content in plan.installs:
        parent, _, leaf = filename.rpartition("/")
        if parent.endswith(".d"):
            known.add((parent, leaf))
    return known


# --------------------------------------------------------------------------- CLI


def _seat_harness(persona: str, repo_root: Path) -> str:
    from tools import persona_installer as pim

    manifest = pim.Manifest.load(Path(repo_root) / "instance.yaml", strict_flip_keys=False)
    return manifest.binding(persona).configured_harness


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("audit", "reap"):
        p = sub.add_parser(name)
        p.add_argument("--persona", required=True)
        p.add_argument("--account", default="")
        p.add_argument("--repo-root", type=Path, default=REPO_ROOT)
        p.add_argument("--unit-dir", type=Path, default=Path.home() / ".config" / "systemd" / "user")
        p.add_argument("--harness", default="", help="override the instance.yaml harness (tests)")
        if name == "audit":
            p.add_argument("--bool", action="store_true", dest="as_bool")
            p.add_argument("--no-installer-known", action="store_true", help="skip the installer-plan derivation")
    args = ap.parse_args(argv)
    now = now or now_utc()
    try:
        registry = load_registry(args.repo_root, now)
    except RegistryError as exc:
        print(f"registry refused: {exc}", file=sys.stderr)
        if args.cmd == "audit" and args.as_bool:
            print("false")
        return 3
    try:
        harness = args.harness or _seat_harness(args.persona, args.repo_root)
        if args.cmd == "reap":
            findings = reap(registry, args.persona, args.unit_dir, now, harness=harness)
            for f in findings:
                print(f.line())
            return reap_rc(findings)
        known = set() if args.no_installer_known else installer_known_dropins(args.persona, args.repo_root)
        findings = audit(registry, args.persona, harness, args.unit_dir, now, installer_known=known)
    except Exception as exc:  # unknown is never clean
        print(f"unknown: {type(exc).__name__}: {exc}", file=sys.stderr)
        if args.cmd == "audit" and args.as_bool:
            print("false")
        return 3
    if args.as_bool:
        print("false" if findings else "true")
    else:
        for f in findings:
            print(f.line())
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
