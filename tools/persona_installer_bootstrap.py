"""T-7650 (B3 of T-7574): seat bootstrap ops, driven by instance.yaml persona_installer.seat_bootstrap.

Nine typed kinds that bring a fresh seat's HOME to the state the bringup SOP names by hand: a pinned
npm-global claude-code, the PATH line, bun for channel seats, git identity, the ~/.claude.json
onboarding flag, the mailbox MCP python dependency, the xdg-desktop-portal mask, documented venvs
and the ORG-046 manifest pin.

One engine serves both backends. Every op reads and writes through a small ``BootstrapPort``
(``LocalPort`` = the real filesystem, ``SimPort`` = the simulated backend's entries) and runs every
command through ``port.run(argv, env)``: a fixed argv, never a shell, HOME pinned to the seat. Tests
fake the command runner; nothing here reaches npm, pip, bun or the network by itself.

Receipt rule, all kinds: ``before["owned"] == "true"`` only when this receipt changed state.
Rollback undoes only owned state, and only while the live value still equals what the receipt wrote;
anything else is ``drifted`` (refused) or ``not-applied`` (nothing to do). A pre-existing different
value is ``conflicting`` at preflight and is never overwritten.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Protocol, Sequence

from tools.persona_installer_contracts import (
    ManifestError,
    MutationRecord,
    OperationEvidence,
    OperationFailed,
    PreflightResult,
)

NPM_KIND = "seat-npm-global-install"
PROFILE_LINE_KIND = "seat-profile-line"
GIT_IDENTITY_KIND = "seat-git-identity"
ONBOARDING_KIND = "seat-claude-onboarding"
PIP_USER_KIND = "seat-pip-user-install"
UNIT_MASK_KIND = "seat-user-unit-mask"
VENV_KIND = "seat-venv"
MANIFEST_PIN_KIND = "seat-manifest-pin-bootstrap"

BOOTSTRAP_KINDS = frozenset(
    {
        NPM_KIND, PROFILE_LINE_KIND, GIT_IDENTITY_KIND, ONBOARDING_KIND,
        PIP_USER_KIND, UNIT_MASK_KIND, VENV_KIND, MANIFEST_PIN_KIND,
    }
)

CLAUDE_NPM_OP_ID = "harness.claude-npm-install"
PROFILE_PATH_OP_ID = "harness.npm-bin-profile-path"
BUN_NPM_OP_ID = "harness.bun-npm-install"
GIT_IDENTITY_OP_ID = "harness.git-identity"
ONBOARDING_OP_ID = "harness.claude-onboarding"
HOME_TRUST_OP_ID = "harness.claude-home-trust"
MCP_DEP_OP_ID = "harness.mcp-python-dep"
PORTAL_MASK_OP_ID = "harness.portal-mask"
MANIFEST_PIN_OP_ID = "seat.manifest-pin-bootstrap"
VENV_OP_PREFIX = "harness.venv."

ONBOARDING_KEY = "hasCompletedOnboarding"
MASK_TARGET = "/dev/null"
PIP_FLAGS = ("--user", "--break-system-packages")  # PEP 668: the SOP recipe (bringup §3 / §10)
DEFAULT_EMAIL_DOMAIN = "pantheon.local"
DEFAULT_BRANCH = "main"
COMMAND_TIMEOUT_SECONDS = 900
_SCRUBBED_ENV = ("PYTHONNOUSERSITE", "PYTHONPATH", "PYTHONUSERBASE", "PANTHEON_STATE_DIR", "NPM_CONFIG_PREFIX")

# T-7736: at most this many venvs per declaration, so the broker's seat_bootstrap residue bucket
# (planner.SEAT_BOOTSTRAP_LIMIT) is derivable: 8 fixed ops + MAX_SEAT_VENVS. Today one is declared.
MAX_SEAT_VENVS = 2

_DIST_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+!_-]*$")
_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
_NPM_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
# name[extras]==X.Y.Z, or the declared mcp style upper bound name<N. Never a bare name or range.
_PY_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9._,-]+\])?(==\d+(?:\.\d+)*|<\d+)$")
_UNIT = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")
_BLOCK_KEYS = frozenset({"npm_prefix", "packages", "python_user", "masked_user_units", "venvs", "personas"})


# ---------------------------------------------------------------------------
# Declaration
# ---------------------------------------------------------------------------

def _relative(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{where} must be a non-empty relative path")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or "\n" in value:
        raise ManifestError(f"{where} must stay inside the seat home")
    return value


def _py_pins(raw: Any, where: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ManifestError(f"{where} must be a non-empty list of pinned requirements")
    for item in raw:
        if not isinstance(item, str) or not _PY_PIN.match(item):
            raise ManifestError(f"{where}: {item!r} is not a pinned requirement (name==X.Y.Z or name<N)")
    return list(raw)


def validate_seat_bootstrap(raw: Any) -> dict[str, Any]:
    """The persona_installer.seat_bootstrap block, validated. Every pin is exact."""
    where = "persona_installer.seat_bootstrap"
    if not isinstance(raw, Mapping) or set(raw) != _BLOCK_KEYS:
        raise ManifestError(f"{where} must be a mapping of exactly {sorted(_BLOCK_KEYS)}")
    packages = raw["packages"]
    if not isinstance(packages, Mapping) or set(packages) != {"claude-code", "bun"}:
        raise ManifestError(f"{where}.packages must name exactly claude-code and bun")
    for key, entry in packages.items():
        if not isinstance(entry, Mapping) or set(entry) != {"name", "version"}:
            raise ManifestError(f"{where}.packages.{key} must be {{name, version}}")
        if not isinstance(entry["name"], str) or not _NPM_NAME.match(entry["name"]):
            raise ManifestError(f"{where}.packages.{key}.name is not an npm package name")
        if not isinstance(entry["version"], str) or not _VERSION.match(entry["version"]):
            raise ManifestError(f"{where}.packages.{key}.version must be an exact X.Y.Z pin")
    units = raw["masked_user_units"]
    if not isinstance(units, list) or not all(isinstance(u, str) and _UNIT.match(u) for u in units):
        raise ManifestError(f"{where}.masked_user_units must be a list of .service unit names")
    venvs = raw["venvs"]
    if not isinstance(venvs, list):
        raise ManifestError(f"{where}.venvs must be a list")
    if len(venvs) > MAX_SEAT_VENVS:
        raise ManifestError(f"{where}.venvs may list at most {MAX_SEAT_VENVS} venvs")
    seen: set[str] = set()
    for venv in venvs:
        if not isinstance(venv, Mapping) or set(venv) != {"path", "requirements"}:
            raise ManifestError(f"{where}.venvs[] must be {{path, requirements}}")
        path = _relative(venv["path"], f"{where}.venvs[].path")
        if path in seen:
            raise ManifestError(f"{where}.venvs: duplicate path {path!r}")
        seen.add(path)
        reqs = _py_pins(venv["requirements"], f"{where}.venvs[{path}].requirements")
        if any("<" in r for r in reqs):
            raise ManifestError(f"{where}.venvs[{path}].requirements must use == pins")
    personas = raw["personas"]
    if not isinstance(personas, Mapping):
        raise ManifestError(f"{where}.personas must be a mapping (persona -> overrides)")
    for persona, override in personas.items():
        if not isinstance(persona, str) or not persona:
            raise ManifestError(f"{where}.personas keys must be persona names")
        if override is None:
            continue
        if not isinstance(override, Mapping) or set(override) - {"git_identity"}:
            raise ManifestError(f"{where}.personas.{persona} may only carry git_identity")
        identity = override.get("git_identity")
        if identity is not None and (
            not isinstance(identity, Mapping) or set(identity) != {"name", "email"}
            or not all(isinstance(v, str) and v and "\n" not in v for v in identity.values())
            or "@" not in identity["email"]
        ):
            raise ManifestError(f"{where}.personas.{persona}.git_identity must be {{name, email}}")
    return {
        "npm_prefix": _relative(raw["npm_prefix"], f"{where}.npm_prefix"),
        "packages": {k: dict(v) for k, v in packages.items()},
        "python_user": _py_pins(raw["python_user"], f"{where}.python_user"),
        "masked_user_units": list(units),
        "venvs": [dict(v) for v in venvs],
        "personas": {k: dict(v or {}) for k, v in personas.items()},
    }


class Spec(NamedTuple):
    operation_id: str
    layer: int
    kind: str
    target: str
    desired: dict[str, str]
    capability: str  # "files" | "manager"


def bootstrap_specs(
    block: Mapping[str, Any],
    *,
    persona: str,
    home: Path,
    repo: Path,
    claude_seat: bool,
    wants_bun: bool,
    mcp_interpreter: str | None,
    claude_profile_executable: str,
) -> list[Spec]:
    """The ops one seat gets. Empty unless the persona opted in; gated by the seat's own declaration."""
    if persona not in block["personas"]:
        return []
    override = block["personas"][persona]
    prefix = home / block["npm_prefix"]
    h = str(home)
    specs: list[Spec] = []
    pkgs = block["packages"]
    if claude_seat:
        if claude_profile_executable != str(prefix / "bin" / "claude"):
            raise ManifestError(
                f"persona_installer.seat_bootstrap.npm_prefix {block['npm_prefix']!r} does not match the claude "
                f"profile executable {claude_profile_executable!r} (expected {prefix / 'bin' / 'claude'})"
            )
        specs.append(Spec(CLAUDE_NPM_OP_ID, 2, NPM_KIND, str(prefix), {
            "home": h, "prefix": str(prefix), "package": pkgs["claude-code"]["name"],
            "version": pkgs["claude-code"]["version"], "bin": "claude", "alt_bin": "",
        }, "files"))
        specs.append(Spec(PROFILE_PATH_OP_ID, 2, PROFILE_LINE_KIND, str(home / ".profile"), {
            "home": h, "line": f'export PATH="$HOME/{block["npm_prefix"]}/bin:$PATH"',
        }, "files"))
        if wants_bun:
            specs.append(Spec(BUN_NPM_OP_ID, 2, NPM_KIND, str(prefix), {
                "home": h, "prefix": str(prefix), "package": pkgs["bun"]["name"],
                "version": pkgs["bun"]["version"], "bin": "bun", "alt_bin": str(home / ".bun" / "bin" / "bun"),
            }, "files"))
    identity = override.get("git_identity") or {
        "name": persona, "email": f"{persona}@{DEFAULT_EMAIL_DOMAIN}",
    }
    specs.append(Spec(GIT_IDENTITY_OP_ID, 1, GIT_IDENTITY_KIND, str(home / ".gitconfig"), {
        "home": h, "user.name": identity["name"], "user.email": identity["email"],
        "init.defaultBranch": DEFAULT_BRANCH,
    }, "files"))
    if claude_seat:
        specs.append(Spec(ONBOARDING_OP_ID, 1, ONBOARDING_KIND, str(home / ".claude.json"), {
            "home": h, "key": ONBOARDING_KEY,
        }, "files"))
        # The workspace-trust op for the home dir itself (kind owned by persona_installer).
        specs.append(Spec(HOME_TRUST_OP_ID, 1, "seat-claude-workspace-trust", str(home / ".claude.json"), {
            "project_path": h, "key": "hasTrustDialogAccepted",
        }, "files"))
    if mcp_interpreter:
        specs.append(Spec(MCP_DEP_OP_ID, 2, PIP_USER_KIND, str(home / ".local"), {
            "home": h, "interpreter": mcp_interpreter, "requirements": ",".join(block["python_user"]),
        }, "files"))
    if block["masked_user_units"]:
        specs.append(Spec(PORTAL_MASK_OP_ID, 1, UNIT_MASK_KIND, str(home / ".config" / "systemd" / "user"), {
            "home": h, "units": ",".join(block["masked_user_units"]),
            "unit_dir": str(home / ".config" / "systemd" / "user"),
        }, "manager"))
    for venv in block["venvs"]:
        path = home / venv["path"]
        slug = re.sub(r"[^A-Za-z0-9._-]", "-", venv["path"]).strip("-.")
        specs.append(Spec(f"{VENV_OP_PREFIX}{slug}", 2, VENV_KIND, str(path), {
            "home": h, "venv_path": str(path), "python": "python3",
            "requirements": ",".join(venv["requirements"]),
        }, "files"))
    specs.append(Spec(MANIFEST_PIN_OP_ID, 3, MANIFEST_PIN_KIND,
                      str(home / ".local" / "state" / "pantheon" / "repos.yaml.pin"), {
        "home": h, "repo": str(repo),
    }, "files"))
    return specs


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------

class BootstrapPort(Protocol):
    def read(self, path: str) -> bytes | None: ...
    def write(self, path: str, data: bytes, mode: int) -> None: ...
    def delete(self, path: str) -> None: ...
    def exists(self, path: str) -> bool: ...
    def is_executable(self, path: str) -> bool: ...
    def readlink(self, path: str) -> str | None: ...
    def rmtree(self, path: str) -> None: ...
    def run(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str]: ...


class LocalPort:
    """The real filesystem; ``runner(argv, env)`` is the backend's injectable subprocess seam."""

    def __init__(self, runner: Callable[[Sequence[str], Mapping[str, str]], tuple[int, str, str]]):
        self._runner = runner

    def read(self, path: str) -> bytes | None:
        if not os.path.lexists(path):
            return None
        if os.path.islink(path) or not os.path.isfile(path):
            raise OperationFailed(f"{path} is not a regular file; refusing to touch it")
        with open(path, "rb") as handle:
            return handle.read()

    def write(self, path: str, data: bytes, mode: int) -> None:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        try:
            mode = os.stat(path).st_mode & 0o7777
        except FileNotFoundError:
            pass
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".bootstrap-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            raise

    def delete(self, path: str) -> None:
        if os.path.lexists(path):
            os.unlink(path)

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def is_executable(self, path: str) -> bool:
        return os.path.isfile(path) and os.access(path, os.X_OK)

    def readlink(self, path: str) -> str | None:
        try:
            return os.readlink(path)
        except OSError:
            return None

    def realpath(self, path: str) -> str:
        """T-7651 S3: the fully resolved path (every link followed), for containment checks."""
        return os.path.realpath(path)

    def symlink(self, path: str, target: str) -> None:
        """Create a symlink (parents made). A production path since T-7651 S2: the declared hook files use it for
        symlink-form hooks (and S3's links); the command model also uses it in tests. Never replaces an existing path."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)

    def lstat_kind(self, path: str) -> str:
        """T-7651 S2: 'absent' | 'dir' | 'file' | 'link' | 'other', never following the final component."""
        import stat as _stat

        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return "absent"
        if _stat.S_ISLNK(mode):
            return "link"
        if _stat.S_ISDIR(mode):
            return "dir"
        return "file" if _stat.S_ISREG(mode) else "other"

    def rmtree(self, path: str) -> None:
        import shutil

        shutil.rmtree(path)

    def run(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str]:
        return self._runner(list(argv), env)


class SimPort:
    """The simulated backend's in-memory home. Entries: file {content_b64, mode} | link {target}."""

    def __init__(self, entries: dict[str, dict[str, str]], runner: Callable[..., tuple[int, str, str]]):
        self.entries = entries
        self._runner = runner

    def read(self, path: str) -> bytes | None:
        entry = self.entries.get(path)
        if entry is None or entry.get("state") == "absent":
            return None
        if entry.get("state") != "file":
            raise OperationFailed(f"{path} is not a regular file; refusing to touch it")
        return base64.b64decode(entry["content_b64"])

    def write(self, path: str, data: bytes, mode: int) -> None:
        old = self.entries.get(path, {})
        keep = old.get("mode") if old.get("state") == "file" else None
        self.entries[path] = {
            "state": "file", "content_b64": base64.b64encode(data).decode("ascii"),
            "fingerprint": hashlib.sha256(data).hexdigest(), "mode": keep or f"{mode:04o}",
        }

    def delete(self, path: str) -> None:
        self.entries.pop(path, None)

    def exists(self, path: str) -> bool:
        return path in self.entries or any(k.startswith(path.rstrip("/") + "/") for k in self.entries)

    def is_executable(self, path: str) -> bool:
        entry = self.entries.get(path)
        return bool(entry) and entry.get("state") == "file" and int(entry.get("mode", "0"), 8) & 0o111 != 0

    def readlink(self, path: str) -> str | None:
        entry = self.entries.get(path)
        return entry["target"] if entry and entry.get("state") == "link" else None

    def symlink(self, path: str, target: str) -> None:
        self.entries[path] = {"state": "link", "target": target}

    def lstat_kind(self, path: str) -> str:
        entry = self.entries.get(path)
        if entry is not None:
            return {"link": "link", "file": "file", "directory": "dir"}.get(entry.get("state", ""), "other")
        return "dir" if any(k.startswith(path.rstrip("/") + "/") for k in self.entries) else "absent"

    def realpath(self, path: str) -> str:
        """T-7651 S3: resolve link entries (hop-bounded, parents included) like os.path.realpath."""
        import posixpath

        parts = [p for p in path.split("/") if p]
        resolved = ""
        hops = 0
        while parts:
            part = parts.pop(0)
            candidate = f"{resolved}/{part}"
            entry = self.entries.get(candidate)
            if entry is not None and entry.get("state") == "link":
                hops += 1
                if hops > 16:
                    return posixpath.normpath(candidate)
                target = entry["target"]
                base = posixpath.dirname(candidate)
                new = target if target.startswith("/") else posixpath.join(base, target)
                parts = [p for p in posixpath.normpath(new).split("/") if p] + parts
                resolved = ""
            else:
                resolved = candidate
        return resolved or "/"

    def rmtree(self, path: str) -> None:
        prefix = path.rstrip("/") + "/"
        for key in [k for k in self.entries if k == path or k.startswith(prefix)]:
            del self.entries[key]

    def run(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str]:
        return self._runner(list(argv), env)


def seat_env(home: str) -> dict[str, str]:
    """The caller's environment with HOME pinned to the seat and the python/npm variables that move
    the user site or the npm prefix removed, so an inherited value cannot fake a pass or a fail."""
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    env["HOME"] = home
    return env


def _evidence(prefix: str, rc: int, out: str, err: str) -> dict[str, str]:
    return {
        f"{prefix}_returncode": str(rc),
        f"{prefix}_stdout_sha256": hashlib.sha256(out.encode()).hexdigest(),
        f"{prefix}_stderr_sha256": hashlib.sha256(err.encode()).hexdigest(),
    }


def _run(port: BootstrapPort, argv: Sequence[str], home: str, label: str, *, check: bool = True,
         extra_path: str | None = None) -> tuple[int, str, str]:
    env = seat_env(home)
    if extra_path:
        env["PATH"] = extra_path + os.pathsep + env.get("PATH", "")
    try:
        rc, out, err = port.run(argv, env)
    except OSError as exc:
        raise OperationFailed(f"{label}: cannot run {argv[0]!r}: {exc}") from exc
    if check and rc != 0:
        raise OperationFailed(
            f"{label}: {argv[0]} exited {rc}: {(err or out).strip()[:300]}",
            evidence=_evidence(label.replace(" ", "_"), rc, out, err),
        )
    return rc, out, err


def _rec(op: Any, changed: bool, before: Mapping[str, str], fingerprint: str | None) -> MutationRecord:
    return MutationRecord(op.operation_id, op.kind, op.target, op.owner, changed, dict(before), fingerprint)


def _ev(op: Any, detail: str, evidence: Mapping[str, str] | None = None, ok: bool = True) -> OperationEvidence:
    return OperationEvidence(op.operation_id, op.layer, op.kind, ok, detail, dict(evidence or {}))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _not_applied(what: str) -> PreflightResult:
    return PreflightResult(True, "not-applied", f"{what} was not set by this receipt; left alone")


# ---------------------------------------------------------------------------
# npm-global package (claude-code, bun)
# ---------------------------------------------------------------------------

def _npm_observe(port: BootstrapPort, d: Mapping[str, str]) -> tuple[str, str]:
    prefix, name, version, bin_name = d["prefix"], d["package"], d["version"], d["bin"]
    bin_path = f"{prefix}/bin/{bin_name}"
    raw = port.read(f"{prefix}/lib/node_modules/{name}/package.json")
    if raw is None:
        alt = d.get("alt_bin", "")
        if alt and port.is_executable(alt):
            _rc, out, _e = _run(port, [alt, "--version"], d["home"], "bun version", check=False)
            found = out.strip().removeprefix("bun ").strip()
            if found == version:
                return "matching", f"{alt} already reports {version}"
            return "conflicting", f"{alt} reports {found or 'unknown'}, not the pinned {version}; not overwriting"
        if port.exists(bin_path):
            return "conflicting", f"{bin_path} exists but {name} is not installed in {prefix}; not overwriting"
        return "absent", f"{name}@{version} would be installed into {prefix}"
    try:
        found = json.loads(raw.decode("utf-8")).get("version")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return "conflicting", f"{name} package.json is unreadable; not overwriting"
    if found != version:
        return "conflicting", f"{name} {found} is installed, the pin is {version}; not overwriting"
    if not port.is_executable(bin_path):
        return "conflicting", f"{name}@{version} is installed but {bin_path} is not executable"
    return "matching", f"{name}@{version} already installed"


def _npm_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    cls, detail = _npm_observe(port, op.desired)
    return PreflightResult(cls != "conflicting", cls, detail)


def _npm_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    cls, detail = _npm_observe(port, d)
    if cls == "conflicting":
        raise OperationFailed(f"{op.operation_id}: {detail}")
    before = {"state": cls, "owned": "false", "prefix": d["prefix"], "package": d["package"],
              "version": d["version"], "home": d["home"], "bin": d["bin"]}
    if cls == "matching":
        return _rec(op, False, before, d["version"]), _ev(op, detail, {"npm_state": "matching"})
    argv = ["npm", "install", "-g", f"{d['package']}@{d['version']}", "--prefix", d["prefix"]]
    _run(port, argv, d["home"], f"{op.operation_id} npm install", extra_path=f"{d['prefix']}/bin")
    after, after_detail = _npm_observe(port, d)
    if after != "matching":
        raise OperationFailed(f"{op.operation_id}: install finished but state is {after}: {after_detail}")
    before["owned"] = "true"
    return _rec(op, True, before, d["version"]), _ev(op, after_detail, {"npm_state": "installed"})


def _npm_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    cls, detail = _npm_observe(port, op.desired)
    return _ev(op, detail, ok=cls == "matching")


def _npm_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("npm package")
    cls, detail = _npm_observe(port, dict(m.before, alt_bin=""))
    if cls == "matching":
        return PreflightResult(True, "owned", "npm package matches the receipt")
    if cls == "absent":
        return PreflightResult(True, "not-applied", "npm package already removed")
    return PreflightResult(False, "drifted", detail)


def _npm_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _npm_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification == "owned":
        b = m.before
        _run(port, ["npm", "uninstall", "-g", b["package"], "--prefix", b["prefix"]], b["home"],
             f"{m.operation_id} npm uninstall", extra_path=f"{b['prefix']}/bin")


# ---------------------------------------------------------------------------
# ~/.profile PATH line
# ---------------------------------------------------------------------------

def _profile_text(raw: bytes | None) -> str:
    if raw is None:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OperationFailed(f"~/.profile is not UTF-8 ({exc}); refusing to touch it") from exc


def _profile_lines(raw: bytes | None) -> list[str]:
    return [] if raw is None else _profile_text(raw).split("\n")


def _profile_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    raw = port.read(op.target)
    if op.desired["line"] in _profile_lines(raw):
        return PreflightResult(True, "matching", "PATH line already present")
    return PreflightResult(True, "absent", "PATH line would be appended")


def _profile_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    line = op.desired["line"]
    raw = port.read(op.target)
    before = {"state": "absent" if raw is None else "file", "owned": "false", "line": line,
              "created": "true" if raw is None else "false", "added_newline": "false", "home": op.desired["home"]}
    if line in _profile_lines(raw):
        return _rec(op, False, before, _sha(line.encode())), _ev(op, "PATH line already present")
    text = _profile_text(raw)
    if text and not text.endswith("\n"):
        text += "\n"
        before["added_newline"] = "true"
    port.write(op.target, (text + line + "\n").encode("utf-8"), 0o644)
    before["owned"] = "true"
    return _rec(op, True, before, _sha(line.encode())), _ev(op, "PATH line appended")


def _profile_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    count = _profile_lines(port.read(op.target)).count(op.desired["line"])
    return _ev(op, f"PATH line present {count} time(s)", ok=count == 1)


def _profile_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("PATH line")
    if m.before["line"] in _profile_lines(port.read(m.target)):
        return PreflightResult(True, "owned", "PATH line matches the receipt")
    return PreflightResult(True, "not-applied", "PATH line already removed")


def _profile_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _profile_can_rollback(m, port)
    if check.classification != "owned":
        return
    lines = _profile_text(port.read(m.target)).split("\n")
    index = len(lines) - 1 - lines[::-1].index(m.before["line"])  # the last exact occurrence is ours
    del lines[index]
    text = "\n".join(lines)
    if m.before.get("added_newline") == "true":
        text = text.removesuffix("\n") if text.endswith("\n") else text
    if m.before.get("created") == "true" and not text.strip():
        port.delete(m.target)
    else:
        port.write(m.target, text.encode("utf-8"), 0o644)


# ---------------------------------------------------------------------------
# git identity
# ---------------------------------------------------------------------------

_GIT_KEYS = ("user.name", "user.email", "init.defaultBranch")


def _git_env(home: str) -> dict[str, str]:
    return {k: v for k, v in seat_env(home).items() if not k.startswith("GIT_CONFIG")}


def _git_get(port: BootstrapPort, home: str, key: str) -> str | None:
    try:
        rc, out, _e = port.run(["git", "config", "--global", "--get", key], _git_env(home))
    except OSError as exc:
        raise OperationFailed(f"git identity: cannot run git: {exc}") from exc
    if rc == 1:
        return None
    if rc != 0:
        raise OperationFailed(f"git config --get {key} exited {rc}")
    return out.rstrip("\n")


def _git_state(port: BootstrapPort, d: Mapping[str, str]) -> tuple[dict[str, str | None], list[str]]:
    current = {k: _git_get(port, d["home"], k) for k in _GIT_KEYS}
    conflicts = [f"{k}={current[k]!r} (declared {d[k]!r})" for k in _GIT_KEYS
                 if current[k] not in (None, "") and current[k] != d[k]]
    return current, conflicts


def _git_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    current, conflicts = _git_state(port, op.desired)
    if conflicts:
        return PreflightResult(False, "conflicting", "existing git identity differs: " + "; ".join(conflicts))
    missing = [k for k in _GIT_KEYS if current[k] in (None, "")]
    if not missing:
        return PreflightResult(True, "matching", "git identity already set")
    return PreflightResult(True, "absent", "will set " + ", ".join(missing))


def _git_has_section(text: str, section: str) -> bool:
    return re.search(rf"(?im)^\s*\[\s*{re.escape(section)}\s*\]", text) is not None


def _git_strip_empty_sections(text: str, sections: Sequence[str]) -> str:
    """Drop a plain `[section]` header (only the named ones) whose block holds nothing but blank lines."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        head = re.fullmatch(r"\s*\[\s*([A-Za-z0-9.-]+)\s*\]\s*", lines[i])
        if head and head.group(1).lower() in {s.lower() for s in sections}:
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith("[") and not lines[j].strip():
                j += 1
            if j >= len(lines) or lines[j].lstrip().startswith("["):
                i = j  # empty block: drop header and its blank lines
                continue
        out.append(lines[i])
        i += 1
    result = "\n".join(out)
    if text.endswith("\n") and result and not result.endswith("\n"):
        result += "\n"
    return result


def _git_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    current, conflicts = _git_state(port, d)
    if conflicts:
        raise OperationFailed(f"{op.operation_id}: existing git identity differs: " + "; ".join(conflicts))
    todo = [k for k in _GIT_KEYS if current[k] in (None, "")]
    existing = port.read(op.target)
    created = "true" if existing is None else "false"
    text = (existing or b"").decode("utf-8", "replace")
    new_sections = sorted({k.split(".")[0] for k in todo if not _git_has_section(text, k.split(".")[0])})
    for key in todo:
        _run(port, ["git", "config", "--global", key, d[key]], d["home"], f"{op.operation_id} git config")
    before = {"owned": "true" if todo else "false", "set_keys": ",".join(todo), "home": d["home"],
              "created": created, "created_sections": ",".join(new_sections), **{k: d[k] for k in _GIT_KEYS}}
    detail = ("set " + ", ".join(todo)) if todo else "git identity already set"
    return _rec(op, bool(todo), before, _sha("\0".join(d[k] for k in _GIT_KEYS).encode())), _ev(op, detail)


def _git_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    current, conflicts = _git_state(port, op.desired)
    ok = not conflicts and all(current[k] == op.desired[k] for k in _GIT_KEYS)
    return _ev(op, "git identity matches" if ok else "git identity does not match the declaration", ok=ok)


def _git_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    keys = [k for k in m.before.get("set_keys", "").split(",") if k]
    if m.before.get("owned") != "true" or not keys:
        return _not_applied("git identity")
    live = {k: _git_get(port, m.before["home"], k) for k in keys}
    if all(v is None for v in live.values()):
        return PreflightResult(True, "not-applied", "git identity already removed")
    if any(v not in (None, m.before[k]) for k, v in live.items()):
        return PreflightResult(False, "drifted", "git identity changed after apply; not touching it")
    return PreflightResult(True, "owned", "git identity matches the receipt")


def _git_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _git_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification == "owned":
        for key in [k for k in m.before["set_keys"].split(",") if k]:
            if _git_get(port, m.before["home"], key) == m.before[key]:
                _run(port, ["git", "config", "--global", "--unset", key], m.before["home"],
                     f"{m.operation_id} git unset")
        sections = [x for x in m.before.get("created_sections", "").split(",") if x]
        raw = port.read(m.target)
        if sections and raw is not None:
            text = raw.decode("utf-8", "replace")
            stripped = _git_strip_empty_sections(text, sections)
            if stripped != text:
                port.write(m.target, stripped.encode("utf-8"), 0o644)
        raw = port.read(m.target)
        if m.before.get("created") == "true" and raw is not None and not raw.strip():
            port.delete(m.target)  # the receipt created ~/.gitconfig and nothing else is in it


# ---------------------------------------------------------------------------
# ~/.claude.json hasCompletedOnboarding
# ---------------------------------------------------------------------------

def _claude_json() -> Any:
    from tools import persona_installer as pim  # lazy: the installer imports this module

    return pim


def _onboarding_prior(doc: Mapping[str, Any] | None, key: str) -> str:
    if doc is None:
        return "absent-file"
    if key not in doc:
        return "absent-key"
    if doc[key] is True:
        return "true"
    if doc[key] is False:
        return "false"
    raise OperationFailed(f".claude.json {key} is {json.dumps(doc[key])}, not a boolean; refusing to overwrite")


def _onboarding_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    pim = _claude_json()
    try:
        prior = _onboarding_prior(pim._trust_parse(port.read(op.target)), op.desired["key"])
    except OperationFailed as exc:
        return PreflightResult(False, "conflicting", str(exc))
    if prior == "true":
        return PreflightResult(True, "matching", f"{op.desired['key']} already true")
    return PreflightResult(True, "absent" if prior != "false" else "false", f"will set {op.desired['key']} = true ({prior})")


def _onboarding_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    pim, key = _claude_json(), op.desired["key"]
    raw = port.read(op.target)
    doc = pim._trust_parse(raw)
    prior = _onboarding_prior(doc, key)
    before = {"owned": "false", "prior": prior, "key": key}
    if prior == "true":
        return _rec(op, False, before, _sha(b"true")), _ev(op, f"{key} already true", {"prior": prior})
    doc = {} if doc is None else doc
    doc[key] = True
    port.write(op.target, pim._settings_env_render(raw, doc), 0o600)
    before["owned"] = "true"
    return _rec(op, True, before, _sha(b"true")), _ev(op, f"{key} set", {"prior": prior})


def _onboarding_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    try:
        prior = _onboarding_prior(_claude_json()._trust_parse(port.read(op.target)), op.desired["key"])
    except OperationFailed as exc:
        return _ev(op, str(exc), ok=False)
    return _ev(op, f"onboarding state: {prior}", ok=prior == "true")


def _onboarding_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("onboarding flag")
    try:
        current = _onboarding_prior(_claude_json()._trust_parse(port.read(m.target)), m.before["key"])
    except OperationFailed as exc:
        return PreflightResult(False, "drifted", str(exc))
    if current == "true":
        return PreflightResult(True, "owned", "onboarding flag matches the receipt")
    if current.startswith("absent") or (current == "false" and m.before["prior"] == "false"):
        return PreflightResult(True, "not-applied", "onboarding flag already reverted")
    return PreflightResult(False, "drifted", "onboarding flag changed after apply; not touching it")


def _onboarding_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _onboarding_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification != "owned":
        return
    pim, key = _claude_json(), m.before["key"]
    raw = port.read(m.target)
    doc = pim._trust_parse(raw)
    if m.before["prior"] == "false":
        doc[key] = False
    else:
        del doc[key]
        if m.before["prior"] == "absent-file" and not doc:
            port.delete(m.target)
            return
    port.write(m.target, pim._settings_env_render(raw, doc), 0o600)


# ---------------------------------------------------------------------------
# pip --user (the mailbox MCP python dependency)
# ---------------------------------------------------------------------------

def _pip_dist(requirement: str) -> str:
    return _PY_PIN.match(requirement).group(1)  # type: ignore[union-attr]


def _pip_module(requirement: str) -> str:
    return _pip_dist(requirement).replace("-", "_").lower()


ABSENT_MARKER = "PANTHEON-DIST-ABSENT"
_PIP_VERSION_PROBE = (
    "import importlib.metadata as m, sys\n"
    "try:\n"
    "    sys.stdout.write(m.version(sys.argv[1]))\n"
    "except m.PackageNotFoundError:\n"
    f"    sys.stdout.write({ABSENT_MARKER!r})\n"
)


class _ProbeUnknown(Exception):
    """The dist probe could not tell present from absent (interpreter error, timeout, odd output)."""


def _pip_dist_version(port: BootstrapPort, d: Mapping[str, str], dist: str) -> str | None:
    """The installed distribution version under the seat interpreter and the scrubbed env, or None
    when the distribution is NOT installed. Ownership turns on this PRESENCE, not on importability:
    a dist can be present but unimportable, and its module name can differ from its dist name.
    Only the probe's explicit PackageNotFoundError marker means absent; any other failure raises
    ``_ProbeUnknown`` so a present dist is never counted as ours (T-7741)."""
    try:
        rc, out, err = _run(port, [d["interpreter"], "-c", _PIP_VERSION_PROBE, dist], d["home"],
                            "python dist probe", check=False)
    except Exception as exc:  # a timeout or an OS error is not evidence of absence
        raise _ProbeUnknown(f"{dist}: the dist probe could not run ({type(exc).__name__}: {exc})") from exc
    text = out.strip()
    if rc == 0 and text == ABSENT_MARKER:
        return None
    if rc == 0 and text and _DIST_VERSION.match(text):
        return text
    raise _ProbeUnknown(f"{dist}: the dist probe failed (rc {rc}: {(err or text)[:120]!r})")


def _pip_importable(port: BootstrapPort, d: Mapping[str, str], req: str) -> bool:
    rc, _o, _e = _run(port, [d["interpreter"], "-c", f"import {_pip_module(req)}"], d["home"],
                      "python import probe", check=False)
    return rc == 0


def _pip_version_ok(req: str, version: str) -> bool:
    spec = _PY_PIN.match(req).group(3)  # type: ignore[union-attr]
    if spec.startswith("=="):
        return version == spec[2:]
    major = re.match(r"\d+", version)
    return bool(major) and int(major.group(0)) < int(spec[1:])


def _pip_plan(port: BootstrapPort, d: Mapping[str, str]) -> tuple[list[str], list[str]]:
    """(requirements to install, conflicts). To install = dist absent and module not importable."""
    todo, conflicts = [], []
    for req in d["requirements"].split(","):
        dist = _pip_dist(req)
        try:
            version = _pip_dist_version(port, d, dist)
        except _ProbeUnknown as exc:
            conflicts.append(f"{exc}; not touching it")
            continue
        importable = _pip_importable(port, d, req)
        if version is None:
            if not importable:
                todo.append(req)
        elif not importable:
            conflicts.append(f"{dist} {version} is installed but not importable; not touching it")
        elif not _pip_version_ok(req, version):
            conflicts.append(f"{dist} {version} is installed, the pin is {req}; not overwriting")
    return todo, conflicts


def _pip_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    todo, conflicts = _pip_plan(port, op.desired)
    if conflicts:
        return PreflightResult(False, "conflicting", "; ".join(conflicts))
    if not todo:
        return PreflightResult(True, "matching", "python dependency already installed and importable")
    return PreflightResult(True, "absent", "will pip install --user " + " ".join(todo))


def _pip_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    todo, conflicts = _pip_plan(port, d)
    if conflicts:
        raise OperationFailed(f"{op.operation_id}: " + "; ".join(conflicts))
    before = {"owned": "true" if todo else "false", "installed": ",".join(todo), "versions": "",
              "home": d["home"], "interpreter": d["interpreter"]}
    fingerprint = _sha(d["requirements"].encode())
    if not todo:
        return _rec(op, False, before, fingerprint), _ev(op, "python dependency already installed and importable")
    _run(port, [d["interpreter"], "-m", "pip", "install", *PIP_FLAGS, *todo], d["home"], f"{op.operation_id} pip install")
    versions = {}
    for req in todo:
        dist = _pip_dist(req)
        try:
            versions[dist] = _pip_dist_version(port, d, dist)
        except _ProbeUnknown as exc:
            raise OperationFailed(f"{op.operation_id}: {exc}") from exc
        if versions[dist] is None or not _pip_importable(port, d, req):
            raise OperationFailed(f"{op.operation_id}: pip finished but {dist} is not installed and importable")
    before["versions"] = ",".join(f"{k}={v}" for k, v in versions.items())
    return _rec(op, True, before, fingerprint), _ev(op, "installed " + ", ".join(todo))


def _pip_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    todo, conflicts = _pip_plan(port, op.desired)
    bad = conflicts + [f"{r} missing" for r in todo]
    return _ev(op, "installed and importable" if not bad else "; ".join(bad), ok=not bad)


def _pip_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("python dependency")
    d = {"interpreter": m.before["interpreter"], "home": m.before["home"]}
    recorded = dict(p.split("=", 1) for p in m.before.get("versions", "").split(",") if "=" in p)
    try:
        live = {dist: _pip_dist_version(port, d, dist) for dist in recorded}
    except _ProbeUnknown as exc:
        return PreflightResult(False, "drifted", f"python dependency state unknown: {exc}")
    if all(v is None for v in live.values()):
        return PreflightResult(True, "not-applied", "python dependency already removed")
    changed = [f"{k} {live[k] or 'gone'} (receipt {recorded[k]})" for k in recorded if live[k] != recorded[k]]
    if changed:
        return PreflightResult(False, "drifted", "python dependency changed after apply: " + "; ".join(changed))
    return PreflightResult(True, "owned", "python dependency matches the receipt")


def _pip_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _pip_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification != "owned":
        return
    b = m.before
    for req in [r for r in b["installed"].split(",") if r]:
        _run(port, [b["interpreter"], "-m", "pip", "uninstall", "-y", "--break-system-packages", _pip_dist(req)],
             b["home"], f"{m.operation_id} pip uninstall")


# ---------------------------------------------------------------------------
# systemctl --user mask
# ---------------------------------------------------------------------------

def _mask_state(port: BootstrapPort, d: Mapping[str, str]) -> dict[str, str]:
    """unit -> masked | absent | other (a real unit file or a link elsewhere)."""
    state = {}
    for unit in d["units"].split(","):
        path = f"{d['unit_dir']}/{unit}"
        link = port.readlink(path)
        if link == MASK_TARGET:
            state[unit] = "masked"
        elif link is None and not port.exists(path):
            state[unit] = "absent"
        else:
            state[unit] = "other"
    return state


def _mask_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    state = _mask_state(port, op.desired)
    other = [u for u, s in state.items() if s == "other"]
    if other:
        return PreflightResult(False, "conflicting", "a unit file already exists, not masking: " + ", ".join(other))
    todo = [u for u, s in state.items() if s == "absent"]
    if not todo:
        return PreflightResult(True, "matching", "units already masked")
    return PreflightResult(True, "absent", "will mask " + ", ".join(todo))


def _mask_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    pre = _mask_preflight(op, port)
    if not pre.ok:
        raise OperationFailed(f"{op.operation_id}: {pre.detail}")
    todo = [u for u, s in _mask_state(port, d).items() if s == "absent"]
    if todo:
        _run(port, ["systemctl", "--user", "mask", *todo], d["home"], f"{op.operation_id} systemctl mask")
        still = [u for u in todo if _mask_state(port, {**d, "units": u})[u] != "masked"]
        if still:
            raise OperationFailed(f"{op.operation_id}: mask finished but not masked: {', '.join(still)}")
    before = {"owned": "true" if todo else "false", "masked": ",".join(todo), "home": d["home"], "unit_dir": d["unit_dir"]}
    return _rec(op, bool(todo), before, _sha(d["units"].encode())), _ev(op, ("masked " + ", ".join(todo)) if todo else "units already masked")


def _mask_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    state = _mask_state(port, op.desired)
    bad = [u for u, s in state.items() if s != "masked"]
    return _ev(op, "all units masked" if not bad else "not masked: " + ", ".join(bad), ok=not bad)


def _mask_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    units = [u for u in m.before.get("masked", "").split(",") if u]
    if m.before.get("owned") != "true" or not units:
        return _not_applied("unit mask")
    state = _mask_state(port, {"units": ",".join(units), "unit_dir": m.before["unit_dir"]})
    if any(s == "other" for s in state.values()):
        return PreflightResult(False, "drifted", "a masked unit now points elsewhere; not touching it")
    if all(s == "absent" for s in state.values()):
        return PreflightResult(True, "not-applied", "units already unmasked")
    return PreflightResult(True, "owned", "unit mask matches the receipt")


def _mask_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _mask_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification == "owned":
        state = _mask_state(port, {"units": m.before["masked"], "unit_dir": m.before["unit_dir"]})
        todo = [u for u, s in state.items() if s == "masked"]
        _run(port, ["systemctl", "--user", "unmask", *todo], m.before["home"], f"{m.operation_id} systemctl unmask")


# ---------------------------------------------------------------------------
# venv
# ---------------------------------------------------------------------------

MARKER = ".pantheon-receipt"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _venv_unmet(port: BootstrapPort, d: Mapping[str, str]) -> list[str]:
    rc, out, _e = _run(port, [f"{d['venv_path']}/bin/pip", "freeze"], d["home"], "pip freeze", check=False)
    if rc != 0:
        return d["requirements"].split(",")
    frozen = {}
    for line in out.splitlines():
        if "==" in line:
            name, _, ver = line.partition("==")
            frozen[_norm(name)] = ver.strip()
    unmet = []
    for req in d["requirements"].split(","):
        m = _PY_PIN.match(req)
        if frozen.get(_norm(m.group(1))) != m.group(3).removeprefix("=="):  # type: ignore[union-attr]
            unmet.append(req)
    return unmet


def _venv_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    d = op.desired
    if not port.exists(d["venv_path"]):
        return PreflightResult(True, "absent", f"will create {d['venv_path']}")
    unmet = _venv_unmet(port, d)
    if unmet:
        return PreflightResult(False, "conflicting",
                               f"{d['venv_path']} exists without {', '.join(unmet)}; not altering a pre-existing venv")
    return PreflightResult(True, "matching", "venv already satisfies the pins")


def _venv_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    pre = _venv_preflight(op, port)
    if not pre.ok:
        raise OperationFailed(f"{op.operation_id}: {pre.detail}")
    before = {"owned": "false", "venv_path": d["venv_path"], "home": d["home"], "marker": ""}
    if pre.classification == "matching":
        return _rec(op, False, before, _sha(d["requirements"].encode())), _ev(op, pre.detail)
    token = uuid.uuid4().hex
    _run(port, [d["python"], "-m", "venv", d["venv_path"]], d["home"], f"{op.operation_id} venv create")
    port.write(f"{d['venv_path']}/{MARKER}", token.encode(), 0o600)  # the receipt-bound ownership marker
    try:
        _run(port, [f"{d['venv_path']}/bin/pip", "install", *d["requirements"].split(",")], d["home"],
             f"{op.operation_id} pip install")
        unmet = _venv_unmet(port, d)
        if unmet:
            raise OperationFailed(f"{op.operation_id}: pip finished but unmet: {', '.join(unmet)}")
    except OperationFailed:
        port.rmtree(d["venv_path"])  # we created it a moment ago; leave no half-built venv behind
        raise
    before.update(owned="true", marker=token)
    return _rec(op, True, before, _sha(d["requirements"].encode())), _ev(op, f"created {d['venv_path']}")


def _venv_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    unmet = _venv_unmet(port, op.desired)
    return _ev(op, "venv satisfies the pins" if not unmet else "unmet: " + ", ".join(unmet), ok=not unmet)


def _venv_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("venv")
    path = m.before["venv_path"]
    if not port.exists(path):
        return PreflightResult(True, "not-applied", "venv already removed")
    marker = port.read(f"{path}/{MARKER}")
    if marker is None or marker.decode("utf-8", "replace") != m.before.get("marker"):
        return PreflightResult(False, "drifted", f"{path}/{MARKER} is missing or does not match the receipt; not removing")
    return PreflightResult(True, "owned", "venv marker matches the receipt")


def _venv_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _venv_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification == "owned":
        port.rmtree(m.before["venv_path"])


# ---------------------------------------------------------------------------
# ORG-046 manifest pin bootstrap
# ---------------------------------------------------------------------------

def _pin_script(d: Mapping[str, str]) -> str:
    return f"{d['repo']}/tools/manifest_pin.py"


def _pin_status_ok(port: BootstrapPort, op_target: str, d: Mapping[str, str]) -> tuple[bool, str]:
    rc, out, _e = _run(port, ["python3", _pin_script(d), "status", "--repo-root", d["repo"], "--pin-path", op_target],
                       d["home"], "manifest pin status", check=False)
    ok = rc == 0 and "pin_present=True" in out and "worktree_verifies=True" in out
    return ok, out.strip()[:200]


def _pin_preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    d = op.desired
    if port.read(op.target) is not None:
        return PreflightResult(True, "matching", "manifest pin already present")
    if not port.exists(_pin_script(d)):
        return PreflightResult(False, "missing-clone", f"{d['repo']} has no tools/manifest_pin.py; clone pantheon-config first")
    return PreflightResult(True, "absent", "will bootstrap the manifest pin from the authenticated origin")


def _pin_execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    d = op.desired
    pre = _pin_preflight(op, port)
    if not pre.ok:
        raise OperationFailed(f"{op.operation_id}: {pre.classification}: {pre.detail}")
    before = {"owned": "false", "home": d["home"], "pin_sha256": ""}
    if pre.classification == "matching":
        return _rec(op, False, before, None), _ev(op, pre.detail)
    _run(port, ["python3", _pin_script(d), "bootstrap", "--repo-root", d["repo"], "--pin-path", op.target],
         d["home"], f"{op.operation_id} manifest pin bootstrap")
    raw = port.read(op.target)
    if raw is None:
        raise OperationFailed(f"{op.operation_id}: bootstrap finished but no pin file exists")
    before.update(owned="true", pin_sha256=_sha(raw))
    return _rec(op, True, before, _sha(raw)), _ev(op, "manifest pin established")


def _pin_verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    ok, detail = _pin_status_ok(port, op.target, op.desired)
    return _ev(op, detail or "manifest pin status", ok=ok)


def _pin_can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    if m.before.get("owned") != "true":
        return _not_applied("manifest pin")
    raw = port.read(m.target)
    if raw is None:
        return PreflightResult(True, "not-applied", "manifest pin already removed")
    if _sha(raw) != m.before.get("pin_sha256"):
        return PreflightResult(False, "drifted", "manifest pin changed after apply; not touching it")
    return PreflightResult(True, "owned", "manifest pin matches the receipt")


def _pin_rollback(m: MutationRecord, port: BootstrapPort) -> None:
    check = _pin_can_rollback(m, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification == "owned":
        port.delete(m.target)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

class _Handler(NamedTuple):
    preflight: Callable[[Any, BootstrapPort], PreflightResult]
    execute: Callable[[Any, BootstrapPort], tuple[MutationRecord, OperationEvidence]]
    verify: Callable[[Any, BootstrapPort], OperationEvidence]
    can_rollback: Callable[[MutationRecord, BootstrapPort], PreflightResult]
    rollback: Callable[[MutationRecord, BootstrapPort], None]


_HANDLERS: dict[str, _Handler] = {
    NPM_KIND: _Handler(_npm_preflight, _npm_execute, _npm_verify, _npm_can_rollback, _npm_rollback),
    PROFILE_LINE_KIND: _Handler(_profile_preflight, _profile_execute, _profile_verify, _profile_can_rollback, _profile_rollback),
    GIT_IDENTITY_KIND: _Handler(_git_preflight, _git_execute, _git_verify, _git_can_rollback, _git_rollback),
    ONBOARDING_KIND: _Handler(_onboarding_preflight, _onboarding_execute, _onboarding_verify, _onboarding_can_rollback, _onboarding_rollback),
    PIP_USER_KIND: _Handler(_pip_preflight, _pip_execute, _pip_verify, _pip_can_rollback, _pip_rollback),
    UNIT_MASK_KIND: _Handler(_mask_preflight, _mask_execute, _mask_verify, _mask_can_rollback, _mask_rollback),
    VENV_KIND: _Handler(_venv_preflight, _venv_execute, _venv_verify, _venv_can_rollback, _venv_rollback),
    MANIFEST_PIN_KIND: _Handler(_pin_preflight, _pin_execute, _pin_verify, _pin_can_rollback, _pin_rollback),
}



def preflight(op: Any, port: BootstrapPort) -> PreflightResult:
    try:
        return _HANDLERS[op.kind].preflight(op, port)
    except OperationFailed as exc:
        return PreflightResult(False, "conflicting", str(exc))


def execute(op: Any, port: BootstrapPort) -> tuple[MutationRecord, OperationEvidence]:
    return _HANDLERS[op.kind].execute(op, port)


def verify(op: Any, port: BootstrapPort) -> OperationEvidence:
    try:
        return _HANDLERS[op.kind].verify(op, port)
    except OperationFailed as exc:
        return OperationEvidence(op.operation_id, op.layer, op.kind, False, str(exc), {})


def can_rollback(m: MutationRecord, port: BootstrapPort) -> PreflightResult:
    try:
        return _HANDLERS[m.kind].can_rollback(m, port)
    except OperationFailed as exc:
        return PreflightResult(False, "drifted", str(exc))


def rollback(m: MutationRecord, port: BootstrapPort) -> None:
    _HANDLERS[m.kind].rollback(m, port)


# ---------------------------------------------------------------------------
# Command model (the fake runner: Simulated backend default and the tests)
# ---------------------------------------------------------------------------

class CommandModel:
    """A deterministic stand-in for npm, pip, bun, git, systemctl and manifest_pin.py that applies
    their effects to ``port``. Records every argv in ``calls``; ``fail`` is a set of argv prefixes (as
    tuples) that exit 1. Nothing here touches the network or a real process."""

    BINS = {"@anthropic-ai/claude-code": "claude", "bun": "bun"}

    def __init__(self, port: BootstrapPort, *, fail: Sequence[Sequence[str]] = ()):
        self.port = port
        self.calls: list[list[str]] = []
        self.fail = [tuple(f) for f in fail]

    def __call__(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str]:
        return self.run(argv, env)

    def run(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str]:
        argv = list(argv)
        self.calls.append(argv)
        if any(tuple(argv[: len(f)]) == f for f in self.fail):
            return 1, "", "injected failure"
        home = env["HOME"]
        p = self.port
        if argv[0] == "npm":
            return self._npm(argv)
        if argv[0] == "git":
            return self._git(argv, home)
        if argv[0] == "systemctl":
            return self._systemctl(argv, home)
        if argv[:2] == ["python3", f"{home}/pantheon-config/tools/manifest_pin.py"] or argv[1].endswith("manifest_pin.py"):
            return self._pin(argv)
        if len(argv) == 4 and argv[1] == "-c" and "importlib.metadata" in argv[2]:
            raw = p.read(f"{home}/.local/lib/python3/site-packages/{argv[3]}.dist-version")
            return (0, raw.decode(), "") if raw is not None else (0, ABSENT_MARKER, "")
        if argv[-1].startswith("import ") and argv[-2] == "-c":
            module = argv[-1].split()[1]
            return (0, "", "") if p.exists(f"{home}/.local/lib/python3/site-packages/{module}/__init__.py") else (1, "", "ModuleNotFoundError")
        if argv[1:3] == ["-m", "pip"]:
            return self._pip_user(argv, home)
        if argv[1:3] == ["-m", "venv"]:
            path = argv[3]
            p.write(f"{path}/pyvenv.cfg", b"home = /usr/bin\n", 0o644)
            p.write(f"{path}/bin/pip", b"#!pip\n", 0o755)
            return 0, "", ""
        if argv[0].endswith("/bin/pip"):
            return self._venv_pip(argv)
        if argv[0].endswith("/bun") and argv[1:] == ["--version"]:
            return 0, "1.4.4\n", ""
        return 127, "", f"unmodelled command {argv[0]}"

    def _npm(self, argv: list[str]) -> tuple[int, str, str]:
        prefix = argv[argv.index("--prefix") + 1]
        if argv[1] == "install":
            name, _, version = argv[3].rpartition("@")
            self.port.write(f"{prefix}/lib/node_modules/{name}/package.json",
                            json.dumps({"name": name, "version": version}).encode(), 0o644)
            self.port.write(f"{prefix}/bin/{self.BINS.get(name, name)}", b"#!node\n", 0o755)
        else:
            name = argv[3]
            self.port.delete(f"{prefix}/lib/node_modules/{name}/package.json")
            self.port.delete(f"{prefix}/bin/{self.BINS.get(name, name)}")
        return 0, "", ""

    def _gitconfig(self, home: str) -> dict[str, str]:
        raw = self.port.read(f"{home}/.gitconfig")
        pairs = [line.split("=", 1) for line in (raw or b"").decode().splitlines() if "=" in line]
        return {k: v for k, v in pairs}

    def _git(self, argv: list[str], home: str) -> tuple[int, str, str]:
        cfg = self._gitconfig(home)
        if argv[3] == "--get":
            return (0, cfg[argv[4]] + "\n", "") if argv[4] in cfg else (1, "", "")
        if argv[3] == "--unset":
            cfg.pop(argv[4], None)
        else:
            cfg[argv[3]] = argv[4]
        self.port.write(f"{home}/.gitconfig", "".join(f"{k}={v}\n" for k, v in cfg.items()).encode(), 0o644)
        return 0, "", ""

    def _systemctl(self, argv: list[str], home: str) -> tuple[int, str, str]:
        unit_dir = f"{home}/.config/systemd/user"
        for unit in argv[3:]:
            if argv[2] == "mask":
                self.port.symlink(f"{unit_dir}/{unit}", MASK_TARGET)  # type: ignore[attr-defined]
            else:
                self.port.delete(f"{unit_dir}/{unit}")
        return 0, "", ""

    def _pip_user(self, argv: list[str], home: str) -> tuple[int, str, str]:
        if "uninstall" in argv:
            self.port.delete(f"{home}/.local/lib/python3/site-packages/{argv[-1].replace('-', '_')}/__init__.py")
            self.port.delete(f"{home}/.local/lib/python3/site-packages/{argv[-1]}.dist-version")
            return 0, "", ""
        for req in argv[argv.index("install") + 1:]:
            if not req.startswith("--"):
                module = _pip_module(req)
                self.port.write(f"{home}/.local/lib/python3/site-packages/{module}/__init__.py", b"", 0o644)
                version = req.split("==")[1] if "==" in req else "1.30.0"
                self.port.write(f"{home}/.local/lib/python3/site-packages/{_pip_dist(req)}.dist-version", version.encode(), 0o644)
        return 0, "", ""

    def _venv_pip(self, argv: list[str]) -> tuple[int, str, str]:
        venv = argv[0].removesuffix("/bin/pip")
        if argv[1] == "freeze":
            lines = []
            for key in sorted(self.port_keys(f"{venv}/lib/")):
                lines.append(self.port.read(key).decode())  # type: ignore[union-attr]
            return 0, "".join(lines), ""
        for req in argv[2:]:
            m = _PY_PIN.match(req)
            name, ver = m.group(1), m.group(3).removeprefix("==")  # type: ignore[union-attr]
            self.port.write(f"{venv}/lib/{_norm(name)}", f"{name}=={ver}\n".encode(), 0o644)
        return 0, "", ""

    def port_keys(self, prefix: str) -> list[str]:
        entries = getattr(self.port, "entries", None)
        if entries is not None:
            return [k for k in entries if k.startswith(prefix)]
        found = []
        for root, _d, files in os.walk(prefix):
            found += [os.path.join(root, f) for f in files]
        return found

    def _pin(self, argv: list[str]) -> tuple[int, str, str]:
        pin = argv[argv.index("--pin-path") + 1]
        if argv[2] == "bootstrap":
            self.port.write(pin, b"0" * 64 + b"\n", 0o600)
            return 0, "bootstrapped pin\n", ""
        present = self.port.read(pin) is not None
        return 0, f"pin_present={present} worktree_verifies={present}\n", ""
