"""The live kino operator leg: handler, host port, backend and factory (T-6587 PR-2, Recovery D15 Q1-Q4/K1-K5). DARK.

Lives OUTSIDE ``components/``: ``kino_handlers.py`` never imports this module, ``HANDLERS`` stays
``[KinoOrganSim()]``, ``discover()`` never loads it, and no digest or pin moves (structural tests pin all
of that). It is reachable only through ``tools/germinate/kino_operator.py``, an operator-invoked entry
that no unit, timer or cron names.

Pieces
------
* ``AutodeployPort``: the host port. Everything it does to the host goes through an injected
  ``CommandRunner`` (this module imports no ``subprocess``; an AST test pins it), and its argv comes from
  the PURE builders in ``tools/kino_pwa_autodeploy.py`` (AD), the same ones the timer uses, so the leg and
  the timer cannot drift. It takes the one deploy flock (``AD.deploy_lock``) at an EXPLICIT lockfile.
* ``KinoOrganLive``: the handler. Same name (``kino-organ``), kinds, slots, receipts and ``can_rollback``
  semantics as ``KinoOrganSim``; ``tier = "live-operator"``. Durable state (attestation, the deploy
  transaction, the gate marks, the last receipts) is one JSON file under the operator's own state root.
* ``KinoOperatorBackend``: the engine's host backend for system scope, component ``kino`` and the six allowlisted
  kino op kinds ONLY, as account ``agent-recovery`` ONLY. Its constructor is the dark gate.

The dark gate (``KinoOperatorBackend.__init__``, before any I/O): ``KINO_LIVE_ENABLED`` must be ``True``
(it is the literal ``False``; the flip is a separate reviewed one-line change at the first supervised fire,
Recovery Q1), then the process account must be ``agent-recovery``, then it must not be root.

Lock and state discipline (K1/K2)
---------------------------------
``resolve_lockfile(live)``: live returns AD's default lockfile and REFUSES when the override env is set
(else the leg and the timer could lock different files); non-live requires the override, set to a path
other than the default (tests). The handler and port take ``lockfile`` as a required argument and never call
``AD._lockfile()`` themselves. The marker and last-sha paths come ONLY from ``AD._hold_file()`` /
``AD._state_file()`` (through ``AD.write_rollback_hold`` and friends), and the live operator refuses a set
``PANTHEON_STATE_DIR`` and any state dir other than ``<agent-recovery home>/.local/state/pantheon``.

Rollback (K3, plan section 2; ``rollback --run`` of a halted run), inside the deploy flock, in order:
(1) write the rolled-back-from marker write-ahead, (2) refuse below the free-space floor, (3) create the
stage, (4) ``git archive`` the previous revision into it, (5) ``bun install --frozen-lockfile`` in the stage
root and in ``stage/web`` as claude, (6) ``build:web`` then ``smoke:build`` IN THE STAGE through the same gate,
(7) only then rsync stage -> deployment dir, restart, is-active, record the previous sha, (8) in a ``finally``,
on EVERY exit, remove the stage at its exact, re-validated path. A build, smoke, install or floor failure
leaves the deployment dir and the service untouched and the hold KEPT.

Stage size (UNMEASURED estimate): an archive tree of the pantheon-pwa source plus the root and ``web/``
``node_modules`` from a frozen install plus ``build/web``: on the order of 1 GB peak. The 5 GiB floor is a
conservative multiple of that, not a measured need.

Disclosed limits (not closed here): ``build:web`` runs its own unfrozen ``bun install`` inside ``web/`` and
``web/tsconfig`` extends ``.svelte-kit/tsconfig.json``, both unverified for an archive tree (Orchestrator's note
@64012756cd); ``/opt`` ``node_modules`` is never re-synced (rsync excludes it, as the timer does); rsync is in
place, not atomic (``--delay-updates`` would change the timer's K3-approved argv, Recovery Q3); a bad sha that
added files leaves them (rsync without ``--delete``).
"""

from __future__ import annotations

import copy
import json
import os
import posixpath
import pwd
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Final, Mapping, Sequence

from tools import kino_pwa_autodeploy as AD
from tools._organ_lifecycle import CommandRunner, CommandTimeout
from tools.germinate.components.kino_handlers import (
    DEPLOY_STAGES,
    EVIDENCE_KEYS,
    GATE_STAGES,
    ROLLBACK_NOTE,
    _FAILED,
    _canon,
    _findings,
    _sha,
    _unit,
)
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

#: THE dark gate (Recovery Q1). A literal ``False``: flipping it is a separate one-line reviewed change at the
#: first supervised fire. ``KinoOperatorBackend`` refuses to construct, before any I/O, while it is False.
KINO_LIVE_ENABLED: Final = False

HANDLER_TIER: Final = "live-operator"
EVIDENCE_SCOPE: Final = "live-operator"
COMPONENT: Final = "kino"
SCOPE: Final = "system"
ACCOUNT: Final = "agent-recovery"
#: The structural allowlist (Q4): a frozen LITERAL, checked before any I/O and before a handler is reached.
#: EXACTLY six literal kinds (Recovery D15 A1); never a prefix, glob or registry-derived match. The two repair kinds are
#: T-6588's: no PR-2 handler serves them, so an op of those kinds is still refused by the registry/handler checks.
ALLOWED_KINDS: Final = frozenset({
    "kino.adopt-attest",
    "kino.update-advance",
    "kino.update-gate",
    "kino.update-deploy",
    "kino.repair-gate",
    "kino.repair-deploy",
})
PRIVILEGE_CEILING: Final = frozenset({"seat"})
_INSTALLER_SEAT_PRIVILEGE = "unprivileged"

LOCK_ENV: Final = "PANTHEON_PWA_AUTODEPLOY_LOCKFILE"
STATE_ENV: Final = "PANTHEON_STATE_DIR"

#: The K3 rollback stage: claude-owned, created 0700 as claude, one dir per attempt ``<prev12>-<nonce>``.
STAGE_ROOT: Final = "/home/claude/.cache/pantheon/kino-stage"
#: Refuse to start a rollback below this much free space on the stage filesystem (fail closed).
STAGE_MIN_FREE_BYTES: Final = 5 * 1024**3
_STAGE_NAME_RE = re.compile(r"[0-9a-f]{12}-[0-9a-f]{4,32}")
_SERVICE_ACTIVE_ARGV = ["systemctl", "is-active", AD.KINO_UNIT]
_UNIT_CAT_ARGV = ["systemctl", "cat", AD.KINO_UNIT]


class KinoBackendRefused(BackendRefused):
    """The live kino backend refused a binding, scope, handler or op."""


class KinoLiveDisabled(KinoBackendRefused):
    """``KINO_LIVE_ENABLED`` is False: the live kino leg lands dark (Recovery Q1)."""


class StageError(RuntimeError):
    """The rollback stage could not be made ready (floor, create, archive or frozen install)."""


class StoreError(RuntimeError):
    """The handler's durable JSON store is unreadable: refuse, never guess."""


# ---------------------------------------------------------------------------------------------------
# Environment rules (K1/K2/G2)
# ---------------------------------------------------------------------------------------------------


def resolve_lockfile(live: bool, env: Mapping[str, str] | None = None) -> str:
    """The deploy lockfile this process may use. See the module docstring (K2)."""

    values = os.environ if env is None else env
    override = values.get(LOCK_ENV) or ""
    if live:
        if override:
            raise KinoBackendRefused(
                f"{LOCK_ENV} is set ({override!r}); the live operator takes the production lock only, so the leg and "
                "the timer cannot lock different files (K2). Unset it"
            )
        return AD._DEFAULT_LOCKFILE
    if not override:
        raise KinoBackendRefused(f"a non-live kino backend requires {LOCK_ENV} to be set to a private path (K2)")
    if os.path.realpath(override) == os.path.realpath(AD._DEFAULT_LOCKFILE):
        raise KinoBackendRefused(f"{LOCK_ENV} names the production lockfile; a non-live kino backend must use a private one")
    return override


def resolve_state_env(live: bool, home: Path, env: Mapping[str, str] | None = None) -> Path:
    """The autodeploy state dir (marker + last-sha) this process shares with the timer (K1, G2)."""

    values = os.environ if env is None else env
    expected = Path(os.path.realpath(home)) / ".local" / "state" / "pantheon"
    override = values.get(STATE_ENV) or ""
    state_dir = Path(os.path.realpath(AD._state_dir()))
    if live:
        if override:
            raise KinoBackendRefused(f"{STATE_ENV} is set ({override!r}); the live operator uses the timer's own state dir only (K1)")
        if state_dir != expected:
            raise KinoBackendRefused(
                f"the autodeploy state dir resolves to {state_dir}, not {expected} (a wrong HOME would split the hold marker "
                "from the timer's, K1)"
            )
        return state_dir
    if not override:
        raise KinoBackendRefused(f"a non-live kino backend requires {STATE_ENV} to be set to a private dir (K1)")
    return state_dir


@dataclass(frozen=True)
class KinoIdentity:
    account: str
    uid: int
    home: Path
    root: Path


def resolve_identity(
    *, getuid: Callable[[], int] = os.getuid, getpwuid: Callable[[int], Any] = pwd.getpwuid
) -> KinoIdentity:
    """Bind this process to ``agent-recovery`` (the account that runs both the timer and the leg)."""

    uid = getuid()
    try:
        entry = getpwuid(uid)
    except KeyError:
        raise KinoBackendRefused(f"uid {uid} has no passwd entry") from None
    if entry.pw_name != ACCOUNT:
        raise KinoBackendRefused(f"the live kino operator runs as {ACCOUNT!r} only; this process is {entry.pw_name!r} (uid {uid})")
    if uid == 0:
        raise KinoBackendRefused("the live kino backend never runs as root")
    home = Path(os.path.realpath(entry.pw_dir))
    return KinoIdentity(entry.pw_name, uid, home, home / ".local" / "state" / "pantheon" / "germinate-kino")


# ---------------------------------------------------------------------------------------------------
# The handler's durable store
# ---------------------------------------------------------------------------------------------------


class JsonStore:
    """One JSON object on disk, written atomically (tmp + replace, mode 0600)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise StoreError(f"cannot read {self.path}: {exc}") from exc
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise StoreError(f"{self.path} is not JSON: {exc}") from exc
        if not isinstance(doc, dict):
            raise StoreError(f"{self.path} is not a JSON object")
        return doc

    def save(self, state: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)


def _default_state() -> dict[str, Any]:
    return {"attestation": None, "txn": None, "build_sha": None, "gate_passed_sha": None, "tree": None,
            "last_update": None, "last_rollback": None}


# ---------------------------------------------------------------------------------------------------
# The host port
# ---------------------------------------------------------------------------------------------------


def production_reconcile_state(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The T-3936 channel as the planner needs it: the authorized sha and whether its receipt exists.

    Read-only (the authorization is parsed, never consumed). Absent, half-set or unreadable reads as 'no
    authorization', which the planner refuses."""

    values = os.environ if env is None else env
    auth, receipt = (values.get(name) for name in AD._CHANNEL_ENV_NAMES)
    none = {"authorized_sha": None, "consumed": False}
    if not auth or not receipt:
        return none
    try:
        from tools.repo_reconciler import ScopedCheckoutAuthorization, _read_channel_artifact

        authorization = ScopedCheckoutAuthorization.from_bytes(_read_channel_artifact(Path(auth)))
        return {"authorized_sha": authorization.desired_sha, "consumed": os.path.lexists(receipt)}
    except Exception:  # noqa: BLE001 -- an unreadable authorization is no authorization
        return none


@dataclass(frozen=True)
class Stage:
    path: str
    prev: str


class AutodeployPort:
    """Production port: kino's host operations through an injected ``CommandRunner`` (no subprocess here)."""

    def __init__(
        self,
        runner: CommandRunner,
        *,
        lockfile: str,
        source_dir: str = AD.SOURCE_DIR,
        deploy_dir: str = AD.DEPLOY_DIR,
        stage_root: str = STAGE_ROOT,
        bun_path: str = AD.BUN_PATH,
        min_free_bytes: int = STAGE_MIN_FREE_BYTES,
        reconcile_adapter: Callable[[Path, str], tuple[bool, str]] | None = None,
        reconcile_state: Callable[[], dict[str, Any]] | None = None,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        nonce: Callable[[], str] = lambda: secrets.token_hex(4),
    ) -> None:
        for label, path in (("source_dir", source_dir), ("deploy_dir", deploy_dir), ("stage_root", stage_root)):
            if not AD._SAFE_PATH_RE.fullmatch(path or "") or ".." in path.split("/"):
                raise ValueError(f"{label} {path!r} is not a safe absolute path")
        if not lockfile:
            raise ValueError("an explicit lockfile is required (K2)")
        self.runner, self.lockfile = runner, lockfile
        self.source_dir, self.deploy_dir, self.stage_root = source_dir, deploy_dir, stage_root.rstrip("/")
        self.bun_path, self.min_free_bytes = bun_path, min_free_bytes
        self._adapter, self._reconcile_state = reconcile_adapter, reconcile_state
        self.now, self.sleep, self._nonce = now, sleep, nonce

    # --- the AD ``run=`` seam: a runner call shaped like AD._run (CommandResult has the same fields) ----
    def _call(self, argv: Sequence[str], timeout: int):
        return self.runner.run(argv, timeout=timeout)

    def _read(self, argv: Sequence[str], timeout: int = AD.GIT_TIMEOUT) -> str | None:
        try:
            res = self.runner.run(argv, timeout=timeout)
        except (CommandTimeout, OSError):
            return None
        return res.stdout if res.returncode == 0 else None

    # --- the flock --------------------------------------------------------------------------------------
    def lock(self):
        return AD.deploy_lock(self.lockfile)

    def probe_lock(self) -> dict[str, Any]:
        """A non-blocking take, released at once. An unopenable lockfile reads as held (fail closed)."""

        try:
            with self.lock():
                return {"held": False, "lockfile": self.lockfile}
        except AD.DeployLockHeld as exc:
            return {"held": True, "lockfile": exc.lockfile}
        except AD.DeployLockUnavailable as exc:
            return {"held": True, "lockfile": exc.lockfile, "unavailable": True}

    # --- observation ------------------------------------------------------------------------------------
    def service_active(self) -> bool:
        try:
            res = self.runner.run(_SERVICE_ACTIVE_ARGV, timeout=AD.RESTART_TIMEOUT)
        except (CommandTimeout, OSError):
            return False
        return res.stdout.strip() == "active"

    def unit_text(self) -> str:
        return self._read(_UNIT_CAT_ARGV, AD.RESTART_TIMEOUT) or ""

    def deploy_present(self) -> bool:
        """The deployment dir exists as a real directory. Probed AS CLAUDE (its owner; the operator account's own
        access to /opt is not assumed), so an unreadable answer reads as absent, which fails closed."""

        try:
            res = self.runner.run(AD._sudo_claude(f"test -d {self.deploy_dir} && test ! -L {self.deploy_dir}"), timeout=AD.GIT_TIMEOUT)
        except (CommandTimeout, OSError):
            return False
        return res.returncode == 0

    def checkout_head(self) -> str | None:
        out = (self._read(AD.head_argv(self.source_dir)) or "").strip()
        return out if AD._SHA_RE.fullmatch(out) else None

    def known_shas(self) -> list[str]:
        return [ln for ln in (self._read(AD.rev_list_argv(self.source_dir)) or "").split() if AD._SHA_RE.fullmatch(ln)]

    def deployed_sha(self) -> str | None:
        return AD._read_last_sha()

    def rollback_hold(self) -> AD.RollbackHold:
        return AD.read_rollback_hold()

    def reconcile_state(self) -> dict[str, Any]:
        return (self._reconcile_state or production_reconcile_state)()

    # --- advance ----------------------------------------------------------------------------------------
    def advance(self, target: str) -> tuple[bool, str]:
        """Move the checkout to ``target`` ONLY through the reconcile channel, then verify HEAD (K3)."""

        try:
            adapter = self._adapter or AD.reconcile_adapter_or_refuse()
        except AD.DeployRefused as exc:  # no authorization in the environment, or a half-set channel: a refusal, said plainly
            return False, f"reconcile adapter refused: {exc}"
        try:
            ok, detail = adapter(Path(self.source_dir), target)
        except Exception as exc:  # noqa: BLE001 -- a bounded refusal, like AD.advance_source
            return False, f"scoped repo reconcile errored: {exc}"
        if not ok:
            return False, detail
        return AD.verify_source_head(target, self.source_dir, run=self._call)

    # --- the gated stages (the checkout, then the stage) --------------------------------------------------
    def build(self, directory: str | None = None) -> tuple[bool, str]:
        return AD.build(directory or self.source_dir, bun_path=self.bun_path, run=self._call)

    def smoke(self, directory: str | None = None) -> tuple[bool, str]:
        return AD.smoke(directory or self.source_dir, bun_path=self.bun_path, run=self._call)

    def rsync(self, directory: str | None = None) -> tuple[bool, str]:
        return AD.rsync_to_deploy(directory or self.source_dir, self.deploy_dir, run=self._call)

    def restart(self) -> tuple[bool, str]:
        return AD.restart_kino(run=self._call)

    def verify_active(self) -> tuple[bool, str]:
        return AD.verify_active(run=self._call, now=self.now, sleep=self.sleep)

    # --- state, through AD's own helpers only (K1) -----------------------------------------------------
    def write_hold(self, bad_sha: str, to_sha: str) -> None:
        AD.write_rollback_hold(bad_sha, to_sha)

    def record_deployed(self, sha: str, *, clear_hold: bool) -> None:
        AD._write_last_sha(sha)
        if clear_hold:  # a forward deploy only; a rollback KEEPS its hold
            AD.clear_rollback_hold_after_deploy(sha)

    # --- the rollback stage (K3) ------------------------------------------------------------------------
    def _stage_path_ok(self, stage: Stage) -> bool:
        path = stage.path
        return bool(
            AD._SAFE_PATH_RE.fullmatch(path)
            and ".." not in path.split("/")
            and posixpath.dirname(path) == self.stage_root
            and _STAGE_NAME_RE.fullmatch(posixpath.basename(path))
            and posixpath.basename(path).startswith(stage.prev[:12] + "-")
        )

    def check_free_space(self) -> int:
        """Free bytes on the stage filesystem, probed AS CLAUDE (agent-recovery cannot traverse /home/claude)."""

        inner = f'p={self.stage_root}; while [ ! -d "$p" ]; do p=$(dirname "$p"); done; df -Pk "$p"'
        try:
            res = self.runner.run(AD._sudo_claude(inner), timeout=AD.GIT_TIMEOUT)
        except (CommandTimeout, OSError) as exc:
            raise StageError(f"free-space probe errored ({exc!r}); refusing the rollback (K3 floor, fail closed)") from exc
        try:
            if res.returncode != 0:
                raise ValueError(f"rc={res.returncode}")
            available = int(res.stdout.strip().splitlines()[-1].split()[3]) * 1024
        except (ValueError, IndexError):
            raise StageError(
                f"free-space probe unparseable ({(res.stdout or res.stderr).strip()[-120:]!r}); refusing the rollback (K3 floor, fail closed)"
            ) from None
        if available < self.min_free_bytes:
            raise StageError(
                f"free space {available} bytes on the stage filesystem is below the {self.min_free_bytes}-byte floor; "
                "refusing the rollback, deployment and service untouched (K3)"
            )
        return available

    def new_stage(self, prev: str) -> Stage:
        """Floor check, then create ``<stage_root>/<prev12>-<nonce>`` (claude-owned, 0700). Nothing exists on a refusal."""

        if not AD._SHA_RE.fullmatch(prev or ""):
            raise StageError(f"refusing a stage for {prev!r}: not a full 40-hex sha")
        self.check_free_space()
        stage = Stage(f"{self.stage_root}/{prev[:12]}-{self._nonce()}", prev)
        if not self._stage_path_ok(stage):
            raise StageError(f"refusing stage path {stage.path!r}")
        try:
            res = self.runner.run(AD._sudo_claude(f"umask 077; mkdir -p {self.stage_root} && mkdir {stage.path}"), timeout=AD.GIT_TIMEOUT)
        except (CommandTimeout, OSError) as exc:
            self._clean_up_after_failed_create(stage)  # the mkdir may have run before the timeout or error
            raise StageError(f"creating the stage {stage.path} errored: {exc!r}") from exc
        if res.returncode != 0:
            if "File exists" not in (res.stderr or ""):  # an existing dir is not ours to remove; any other failure may have left one
                self._clean_up_after_failed_create(stage)
            raise StageError(f"could not create the stage {stage.path}: {AD._last_line(res)}")
        return stage

    def _clean_up_after_failed_create(self, stage: Stage) -> None:
        """Best effort, at the exact validated path only (``remove_stage`` re-validates it); never raises."""

        removed, why = self.remove_stage(stage)
        if not removed:
            AD._err(f"stage {stage.path} may remain after a failed create: {why}")

    def fill_stage(self, stage: Stage) -> None:
        """Archive ``prev`` into the stage, then frozen-install in its root and in ``web/`` (as claude)."""

        ok, detail = AD.materialize_revision(stage.prev, stage.path, self.source_dir, run=self._call)
        if not ok:
            raise StageError(f"materializing {stage.prev} failed: {detail}")
        for directory in (stage.path, stage.path + "/web"):
            try:
                res = self.runner.run(AD.install_deps_argv(directory, self.bun_path), timeout=AD.BUILD_TIMEOUT)
            except (CommandTimeout, OSError) as exc:
                raise StageError(f"bun install --frozen-lockfile errored in {directory}: {exc!r}") from exc
            if res.returncode != 0:
                raise StageError(f"bun install --frozen-lockfile failed in {directory} (rc={res.returncode}): {AD._last_line(res)}")

    def remove_stage(self, stage: Stage) -> tuple[bool, str]:
        """Remove exactly this stage (re-validated: under the stage root, ``<prev12>-<hex>``, safe chars)."""

        if not self._stage_path_ok(stage):
            return False, f"refusing to remove {stage.path!r}: not a stage path under {self.stage_root}"
        try:
            res = self.runner.run(AD._sudo_claude(f"rm -rf -- {stage.path}"), timeout=AD.GIT_TIMEOUT)
        except (CommandTimeout, OSError) as exc:
            return False, f"stage removal errored: {exc!r}"
        return (True, "") if res.returncode == 0 else (False, f"stage removal failed (rc={res.returncode}): {AD._last_line(res)}")


# ---------------------------------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------------------------------


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(AD._SHA_RE.fullmatch(value))


class KinoOrganLive:
    """The live ``kino-organ`` handler. Mirrors ``KinoOrganSim`` leg for leg, over ``AutodeployPort``."""

    name = "kino-organ"
    tier = HANDLER_TIER
    #: ITS OWN four kinds, a literal: not the sim's ``OP_KINDS`` (T-6588 grew that to six with the repair leg). Live repair
    #: is out of scope for PR-2 (a later D15), so every method below refuses the kinds it does not implement.
    kinds = frozenset({"kino.adopt-attest", "kino.update-advance", "kino.update-gate", "kino.update-deploy"})

    def __init__(self, port: Any, store: JsonStore) -> None:
        self.port, self.store = port, store
        self.state = _default_state()
        self.state.update(store.load())

    def _save(self) -> None:
        self.store.save(self.state)

    def _refusal(self, kind: str) -> str | None:
        """Why this handler will not touch ``kind`` (None = it implements it). Checked FIRST on every surface, before any
        lock, probe, command or write, so a kind it does not serve can never fall through to the deploy leg."""

        if kind in self.kinds:
            return None
        return f"no live handler serves {kind!r}: the live kino leg implements only {sorted(self.kinds)} (live repair is out of scope for PR-2, a later D15)"

    def _refuse(self, kind: str) -> None:
        reason = self._refusal(kind)
        if reason is not None:
            raise OperationFailed(f"refused: {reason}")

    # --- observation ---------------------------------------------------------------------------------------
    def evidence(self, *, unit_text: str | None = None, active: bool | None = None, present: bool | None = None) -> dict[str, Any]:
        text = self.port.unit_text() if unit_text is None else unit_text
        fields, environment = _unit(text)
        active = self.port.service_active() if active is None else active
        present = self.port.deploy_present() if present is None else present
        return {
            "service": "active" if active else "inactive",
            "deploy_dir": "present" if present else "absent",
            "unit_sha256": _sha(text),
            "working_directory": fields["WorkingDirectory"],
            "exec_start": fields["ExecStart"],
            "user": fields["User"],
            "environment_sha256": _sha(environment),
        }

    def _observation(self) -> dict[str, Any]:
        port, st = self.port, self.state
        active, present = port.service_active(), port.deploy_present()
        hold = port.rollback_hold()
        reconcile = port.reconcile_state()
        observation = {
            "service": {"active": active},
            "deploy": {"present": present, "sha": port.deployed_sha(), "tree": st["tree"]},
            "checkout": {"head": port.checkout_head()},
            "reconcile": {"authorized_sha": reconcile.get("authorized_sha"), "consumed": bool(reconcile.get("consumed"))},
            "known_shas": port.known_shas(),
            "rollback_hold": {"from": hold.bad_sha, "to": hold.to_sha} if hold.status == "held" else None,
            "last_update": copy.deepcopy(st["last_update"]),
            # The live leg has no repair leg (PR-2 scope), so it can honestly report none; the key exists so the observation
            # has the merged sim's shape (T-6588) and the planner's receipt read sees "no repair recorded".
            "last_repair": None,
            "txn": copy.deepcopy(st["txn"]),
            "evidence": self.evidence(active=active, present=present),
            "attestation": copy.deepcopy(st["attestation"]),
        }
        failed = [(iid, msg) for iid, sev, msg in _findings(observation) if sev == _FAILED]
        problems = [msg for _i, msg in failed]
        # Structural-health ids, as the sim computes them. An unreadable marker is a live-only problem with no invariant id
        # (the sim's hold is already a parsed value), so it appears in ``problems`` but not here.
        observation["failed_invariants"] = sorted({iid for iid, _m in failed})
        if hold.status == "invalid":  # the timer holds too; never plan an update over a marker we cannot read
            problems.append(f"the rolled-back-from marker is malformed ({hold.detail}); the autodeploy timer is holding")
        observation["problems"] = problems
        return observation

    def observe(self, component: str, scope: str) -> dict[str, Any]:
        return dict(self._observation(), lock=self.port.probe_lock())

    # --- slots ---------------------------------------------------------------------------------------------
    def _slot_of(self, kind: str) -> Any:
        st, port = self.state, self.port
        if kind == "kino.adopt-attest":
            return st["attestation"]
        if kind == "kino.update-advance":
            return {"head": port.checkout_head(), "consumed": bool(port.reconcile_state().get("consumed"))}
        if kind == "kino.update-gate":
            return {"build_sha": st["build_sha"], "gate_passed_sha": st["gate_passed_sha"]}
        if kind != "kino.update-deploy":
            raise OperationFailed(f"refused: {self._refusal(kind)}")
        deployed = port.deployed_sha()
        return {"sha": deployed, "tree": st["tree"], "timer_state_sha": deployed}

    @staticmethod
    def _result(op: InstallOperation) -> dict[str, Any]:
        d = op.desired
        if op.kind == "kino.adopt-attest":
            return {k: d[k] for k in EVIDENCE_KEYS}
        if op.kind == "kino.update-advance":
            return {"head": d["target_sha"], "consumed": True}
        if op.kind == "kino.update-gate":
            return {"build_sha": d["target_sha"], "gate_passed_sha": d["target_sha"]}
        if op.kind != "kino.update-deploy":
            raise OperationFailed(f"refused: no live handler serves {op.kind!r}")
        return {"sha": d["new_sha"], "tree": d["new_sha"], "timer_state_sha": d["new_sha"]}

    # --- EffectHandler -------------------------------------------------------------------------------------
    def preflight(self, op: InstallOperation) -> PreflightResult:
        refusal = self._refusal(op.kind)
        if refusal is not None:
            return PreflightResult(False, self.name, refusal)
        port, st = self.port, self.state
        if op.kind == "kino.adopt-attest":
            current, problems = self.evidence(), self._observation()["problems"]
            drifted = sorted(k for k in EVIDENCE_KEYS if current[k] != op.desired[k])
            ok = not drifted and not problems
            return PreflightResult(ok, self.name, "healthy and matches the planned evidence" if ok else f"evidence moved or unhealthy since plan: {drifted or problems}")
        lock = port.probe_lock()
        if lock["held"]:
            return PreflightResult(False, self.name, f"the deploy lock {lock['lockfile']} is held by another deployer (K2)")
        head = port.checkout_head()
        if op.kind == "kino.update-advance":
            target, rec = op.desired["target_sha"], port.reconcile_state()
            if head == target:
                return PreflightResult(True, self.name, "checkout already at the target")
            if rec.get("authorized_sha") != target:
                return PreflightResult(False, self.name, f"reconcile authorization is {rec.get('authorized_sha')}, not {target} (K3)")
            if rec.get("consumed"):
                return PreflightResult(False, self.name, "the one-shot reconcile receipt is already consumed (K3)")
            if not self._ff(head, target):
                return PreflightResult(False, self.name, f"{target} is not a fast-forward of the checkout (diverged); never rewound")
            return PreflightResult(True, self.name, "lock free, exact-SHA authorization present, fast-forward")
        if op.kind == "kino.update-gate":
            ok = head == op.desired["target_sha"]
            return PreflightResult(ok, self.name, "checkout at the target" if ok else "the checkout is not at the target")
        ok = st["gate_passed_sha"] == op.desired["new_sha"] and head == op.desired["new_sha"]
        ok = ok and port.deployed_sha() == op.desired["prev_sha"]
        return PreflightResult(ok, self.name, "smoke gate passed for the target; deployed is the planned previous SHA" if ok else "the gate has not passed for the target, or the deployment moved since plan")

    def _ff(self, head: str | None, target: str) -> bool:
        known = self.port.known_shas()
        return target in known and (head is None or head in known and known.index(target) > known.index(head))

    def rollback_intent(self, op: InstallOperation) -> MutationRecord:
        self._refuse(op.kind)
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, {"slot": _canon(self._slot_of(op.kind))}, _canon(self._result(op)))

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]:
        mutation = self.rollback_intent(op)
        try:
            detail = self._apply(op)
        except BaseException:
            self._save()  # a failed apply leaves its partial change durable, as a host would
            raise
        self._save()
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, detail)

    def _apply(self, op: InstallOperation) -> str:
        self._refuse(op.kind)  # defence in depth: execute() has already refused through rollback_intent
        if op.kind == "kino.adopt-attest":
            self.state["attestation"] = self._result(op)
            return "recorded the kino attestation (operator store only; nothing changed on the host)"
        with self.port.lock():  # K2: the same flock as the timer; DeployLockHeld halts the op
            if op.kind == "kino.update-advance":
                return self._advance(op.desired["target_sha"])
            if op.kind == "kino.update-gate":
                return self._gate(op.desired["target_sha"])
            if op.kind == "kino.update-deploy":
                return self._deploy(op)
            raise OperationFailed(f"refused: no live handler serves {op.kind!r}")

    def _recheck_in_flock(self, what: str, new: str, *, prev: str | None = None, head: bool = True) -> None:
        """Re-verify the plan's premises AFTER the flock is held and BEFORE the first write or mutating command (Orchestrator note
        @57cc7cf398). Preflight probes the lock and releases it, so a deployer that ran wholly in the gap is invisible to it.
        On any mismatch halt with nothing written: no rsync, restart, state file, hold or store transaction. Mirrors
        T-6588's ``_repair_deploy`` in-flock hold re-check, widened to the checkout and the deployed sha."""

        port, problems = self.port, []
        if head and port.checkout_head() != new:
            problems.append(f"the checkout is no longer at {new}")
        if prev is not None and port.deployed_sha() != prev:
            problems.append(f"the deployed revision is no longer the planned previous {prev}")
        hold = port.rollback_hold()
        if hold.status == "invalid":
            problems.append(f"the rolled-back-from marker is malformed ({hold.detail})")
        elif hold.status == "held" and hold.bad_sha == new:
            problems.append(f"a rolled-back-from hold for {new} is now in force")
        if problems:
            raise RuntimeError(f"{what} halts: a deployer ran in the preflight gap ({'; '.join(problems)}); nothing was written")

    def _advance(self, target: str) -> str:
        if self.port.checkout_head() == target:
            return f"checkout already at {target}; reconcile receipt not consumed"
        self._recheck_in_flock("advance", target, head=False)  # the checkout is about to move, so only the marker is re-read
        ok, detail = self.port.advance(target)
        if not ok:
            raise RuntimeError(f"scoped repo reconcile refused: {detail}")
        return f"checkout advanced to {target} through the reconcile channel (no pull fallback), HEAD independently verified"

    def _gate(self, target: str) -> str:
        st, messages = self.state, []
        self._recheck_in_flock("gate", target)

        def build() -> tuple[bool, str]:
            ok, detail = self.port.build()
            if ok:
                st["build_sha"] = target
            return ok, detail

        def smoke() -> tuple[bool, str]:
            if st["build_sha"] != target:
                return False, "smoke refused: no build of the target in this gate"
            return self.port.smoke()

        code, _detail = AD.run_gated_stages({"build": build, "smoke": smoke}, stages=GATE_STAGES, log=lambda _m: None, err=messages.append)
        if code != AD.EXIT_OK:
            raise RuntimeError(f"gate failed (exit {code}): {messages[-1]}")
        st["gate_passed_sha"] = target
        return f"build + smoke gate passed for {target}"

    def _deploy(self, op: InstallOperation) -> str:
        st, d, messages = self.state, op.desired, []
        self._recheck_in_flock("deploy", d["new_sha"], prev=d["prev_sha"])
        st["txn"] = {"op": op.operation_id, "prev": d["prev_sha"], "new": d["new_sha"]}
        self._save()  # the transaction is durable before the first rsync
        steps = {"rsync": lambda: self.port.rsync(), "restart": self.port.restart, "verify_active": self.port.verify_active}
        code, _detail = AD.run_gated_stages(steps, stages=DEPLOY_STAGES, log=lambda _m: None, err=messages.append)
        if code != AD.EXIT_OK:
            raise RuntimeError(f"deploy failed (exit {code}): {messages[-1]}")
        self.port.record_deployed(d["new_sha"], clear_hold=True)  # the state file, then the hold (a different sha only)
        st["tree"] = d["new_sha"]
        st["last_update"] = {k: d[k] for k in ("receipt_schema", "prev_sha", "new_sha", "advance_via", "authorized_sha", "gate", "rsync")}
        return f"deployed {d['prev_sha']} -> {d['new_sha']}"

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        self._refuse(op.kind)
        st, port = self.state, self.port
        if op.kind == "kino.adopt-attest":
            stored = st["attestation"]
            if stored != self._result(op):
                return OperationEvidence(op.operation_id, op.layer, op.kind, False, "the recorded attestation is not this op's evidence")
            current = self.evidence()
            drifted = sorted(k for k in EVIDENCE_KEYS if current[k] != stored[k])
            if drifted:
                return OperationEvidence(op.operation_id, op.layer, op.kind, False, f"drift from the attested evidence: {', '.join(drifted)}")
            return OperationEvidence(op.operation_id, op.layer, op.kind, True, f"attested kino evidence, unit {stored['unit_sha256'][:12]}")
        want = self._result(op)
        slot = self._slot_of(op.kind)
        ok = slot == want
        if op.kind == "kino.update-advance":  # an already-current checkout consumes no receipt
            ok = port.checkout_head() == want["head"]
        if op.kind == "kino.update-deploy":
            ok = ok and port.service_active()
            detail = f"deployed {op.desired['prev_sha']} -> {op.desired['new_sha']}; service active" if ok else "the deployment is not at the new revision, or kino is not active"
        else:
            detail = f"{op.kind} postcondition met" if ok else f"{op.kind} postcondition unmet: {slot}"
        return OperationEvidence(op.operation_id, op.layer, op.kind, ok, detail)

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        refusal = self._refusal(mutation.kind)
        if refusal is not None:
            return PreflightResult(False, "refused", refusal)
        current = _canon(self._slot_of(mutation.kind))
        before = mutation.before["slot"]
        if mutation.kind == "kino.update-advance":  # K3: the checkout is never rewound, so this undo is an honest no-op
            if current == before:
                return PreflightResult(True, "not-applied", "checkout still at its preimage")
            return PreflightResult(True, "owned", "rewind: never (K3); nothing to undo")
        if mutation.kind == "kino.update-gate":  # build scratch only: any partial build is ours to discard
            if current == before:
                return PreflightResult(True, "not-applied", "slot still at its preimage")
            return PreflightResult(True, "owned", "a partial or finished build at the checkout; discarded")
        if mutation.kind == "kino.update-deploy":
            txn = self.state["txn"]
            if txn and txn.get("op") == mutation.operation_id:
                return PreflightResult(True, "owned", "this op's deploy transaction is unreversed")
            if current == before:
                return PreflightResult(True, "not-applied", "deployment still at its preimage")
            return PreflightResult(False, "drifted", "the deployment moved since the op")
        if current == before:
            return PreflightResult(True, "not-applied", "slot still at its preimage")
        owned = current == mutation.after_fingerprint
        return PreflightResult(owned, "owned" if owned else "drifted", "this op's result" if owned else "slot moved since the op")

    def rollback_mutation(self, mutation: MutationRecord) -> None:
        self._refuse(mutation.kind)
        before = json.loads(mutation.before["slot"])
        st = self.state
        if mutation.kind == "kino.adopt-attest":
            st["attestation"] = before
        elif mutation.kind == "kino.update-advance":
            return  # K3: no rewind path exists; the checkout stays where the reconciler left it
        elif mutation.kind == "kino.update-gate":
            st["build_sha"], st["gate_passed_sha"] = before["build_sha"], before["gate_passed_sha"]
        elif mutation.kind == "kino.update-deploy":
            self._rollback_deploy(before)
            return
        self._save()

    def _rollback_deploy(self, before: Mapping[str, Any]) -> None:
        """Rebuild the PREVIOUS revision in a claude-owned stage and redeploy it through the same gate (see module doc)."""

        st, port = self.state, self.port
        prev = before.get("sha")
        new = (st["txn"] or {}).get("new")
        stage: Stage | None = None
        stage_note = "no stage was created"
        replaced: dict[str, Any] | None = None
        try:
            if not _is_sha(prev):
                raise RuntimeError(f"rollback refused: the previous revision {prev!r} is not a full 40-hex sha")
            with port.lock():  # K2: a rollback is a deploy; it takes the same flock
                # The marker has ONE slot (T-6587 @f1915a60e9). Read it first, inside the flock. An unreadable marker means the
                # timer is already holding: refuse, fail closed, before writing anything. A valid hold for ANOTHER revision is
                # replaced (parity with the sim: refusing would leave /opt half-rsynced after a halted deploy) but recorded.
                existing = port.rollback_hold()
                if existing.status == "invalid":
                    raise RuntimeError(
                        f"rollback refused: the rolled-back-from marker is malformed ({existing.detail}); the autodeploy timer is "
                        "holding on it. Inspect the marker (and the deployment) by hand; nothing was written"
                    )
                try:
                    if new:  # (1) write-ahead, inside the flock, before any rsync: the timer holds from here on
                        if existing.status == "held" and existing.bad_sha != new:
                            replaced = {"from": existing.bad_sha, "to": existing.to_sha, "at": existing.at}
                            AD._err(
                                f"rollback replaced the rolled-back-from hold for {existing.bad_sha} with {new} "
                                "(one-slot marker; see T-6587 @f1915a60e9)"
                            )
                        port.write_hold(new, prev)
                    stage = port.new_stage(prev)  # (2) the free-space floor, (3) the stage
                    port.fill_stage(stage)  # (4) git archive, (5) frozen installs
                    steps = {  # (6) build + smoke IN THE STAGE through the same gate, (7) then rsync, restart, is-active
                        "build": lambda: port.build(stage.path),
                        "smoke": lambda: port.smoke(stage.path),
                        "rsync": lambda: port.rsync(stage.path),
                        "restart": port.restart,
                        "verify_active": port.verify_active,
                    }
                    messages: list[str] = []
                    code, _detail = AD.run_gated_stages(steps, log=lambda _m: None, err=messages.append)
                    if code != AD.EXIT_OK:
                        raise RuntimeError(f"rollback to {prev} failed (exit {code}): {messages[-1]}")
                    port.record_deployed(prev, clear_hold=False)  # the hold stays: the checkout is still at the bad revision
                finally:  # (8) on EVERY exit
                    if stage is not None:
                        removed, why = port.remove_stage(stage)
                        stage_note = "stage removed" if removed else f"stage NOT removed: {why}"
                        if not removed:
                            AD._err(f"rollback stage {stage.path}: {why}")
            st["tree"] = prev
            st["txn"] = None
            st["last_rollback"] = {
                "rolled_back_to": prev,
                "from_sha": new or "unknown",
                "checkout_head": str(port.checkout_head()),
                "materialized": "git archive (checkout untouched)",
                "gate": "smoke:build passed (in the stage)",
                "stage": stage_note,
                "note": ROLLBACK_NOTE,
            }
            if replaced is not None:
                st["last_rollback"]["replaced_hold"] = replaced
        finally:
            self._save()

    # --- the engine's optional persistence surface ---------------------------------------------------------
    def dump_state(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def load_state(self, state: Mapping[str, Any]) -> None:
        merged = _default_state()
        merged.update(copy.deepcopy(dict(state)))
        self.state = merged


# ---------------------------------------------------------------------------------------------------
# The backend and its factory
# ---------------------------------------------------------------------------------------------------


class _KinoBackendCore:
    """The backend for system scope, component ``kino``, the six allowlisted kino kinds (the handler serves four), owner ``agent-recovery``.

    No pin check here: ``KinoOperatorBackend`` is the only production subclass and its constructor is the
    dark gate (structural test). ``bound_account`` stays None on purpose: the engine's C4 check admits
    only privilege ``none`` in the system scope for a BOUND backend, and kino is a system-scope component
    with seat ops, so the owner binding is enforced here instead (``_refusal``)."""

    def __init__(
        self,
        identity: KinoIdentity,
        *,
        op_registry: OpRegistry,
        handlers: Sequence[Any] = (),
        postboot_marker_path: Path | None = None,
        boot_id_path: Path | None = None,
    ) -> None:
        self.identity = identity
        self.root = Path(identity.root)
        self.op_registry = op_registry
        self.loaded_op_registry_digest = op_registry.digest
        self.evidence_scope = EVIDENCE_SCOPE
        self.privilege_ceiling = PRIVILEGE_CEILING
        self.bound_account: str | None = None
        self._postboot_marker_path = postboot_marker_path
        self._boot_id_path = boot_id_path
        self._handlers: dict[str, Any] = {}
        self._by_kind: dict[str, Any] = {}
        for handler in handlers:
            self.register_handler(handler)

    # --- roots -----------------------------------------------------------------------------------------------
    @property
    def gates_root(self) -> Path:
        # T-6808: exempt from the shared gate tree (ORG-080 C1): kino is a single-backend component, so no other scope or uid can admit it.
        return self.root / "gates"

    @property
    def postboot_marker_path(self) -> Path:
        return self._postboot_marker_path or _marker.MARKER_PATH

    @property
    def boot_id_path(self) -> Path:
        return self._boot_id_path or _marker.BOOT_ID_PATH

    @staticmethod
    def validate_scope(scope: str) -> str:
        if scope != SCOPE:
            raise KinoBackendRefused(f"scope {scope!r}: this backend serves only {SCOPE!r}")
        return scope

    def run_state_root(self, scope: str) -> Path:
        return self.root / "run-state" if self.validate_scope(scope) == SCOPE else self.root

    def ensure_run_state_root(self, scope: str) -> Path:
        root = self.run_state_root(self.validate_scope(scope))
        parent = self.root.parent
        if parent.is_symlink() or not parent.is_dir():
            raise KinoBackendRefused(f"the operator state dir {parent} does not exist or is not a directory")
        for path in (self.root, root):
            if path.is_symlink():
                raise KinoBackendRefused(f"{path} is a symlink")
            if not path.exists():
                path.mkdir(mode=0o700)
                os.chmod(path, 0o700)
        return root

    def checkpoint(self, point: str, op_id: str) -> None:
        """Kill injection is simulation-only."""

    # --- handlers ----------------------------------------------------------------------------------------------
    def register_handler(self, handler: Any) -> None:
        name = getattr(handler, "name", type(handler).__name__)
        if getattr(handler, "tier", None) != HANDLER_TIER:
            raise KinoBackendRefused(f"handler {name!r} is not a {HANDLER_TIER!r} handler")
        for kind in handler.kinds:
            if kind not in ALLOWED_KINDS:
                raise KinoBackendRefused(f"handler {name!r} serves {kind!r}, which is not in the kino allowlist (six literal kinds)")
            entry = self.op_registry.get(kind)
            if entry is None:
                raise KinoBackendRefused(f"handler {name!r} serves {kind!r}, which is not an op-registry kind")
            if entry.privilege not in PRIVILEGE_CEILING:
                raise KinoBackendRefused(f"handler {name!r} serves {kind!r} of privilege {entry.privilege!r}, not seat")
            if kind in self._by_kind:
                raise KinoBackendRefused(f"kind {kind!r} already has a handler")
        for kind in handler.kinds:
            self._by_kind[kind] = handler
        self._handlers[name] = handler

    def handles(self, kind: str) -> bool:
        return kind in self._by_kind

    def _refusal(self, kind: str, owner: str, installer_privilege: str | None) -> str | None:
        """Why an op may not reach a handler here (None = admissible). The allowlist is checked FIRST."""

        if kind not in ALLOWED_KINDS:
            return f"{kind!r} is not in the kino allowlist (six literal kinds)"
        if owner != ACCOUNT:
            return f"op owner {owner!r} is not {ACCOUNT!r}"
        if installer_privilege is not None and installer_privilege != _INSTALLER_SEAT_PRIVILEGE:
            return f"{kind!r} carries installer privilege {installer_privilege!r}, not {_INSTALLER_SEAT_PRIVILEGE!r}"
        entry = self.op_registry.get(kind)
        if entry is None or entry.privilege not in PRIVILEGE_CEILING:
            return f"{kind!r} is not a seat-privilege op-registry kind"
        if kind not in self._by_kind:
            return f"no live handler serves {kind!r} (live repair is out of scope for PR-2, a later D15)"
        return None

    def _admit(self, op: InstallOperation) -> Any:
        reason = self._refusal(op.kind, op.owner, op.privilege)
        if reason is not None:
            raise OperationFailed(f"refused: {reason}")
        return self._by_kind[op.kind]

    # --- HostBackend surface -----------------------------------------------------------------------------------
    def observe(self, component: str, scope: str, kinds: frozenset[str]) -> dict[str, Any]:
        self.validate_scope(scope)
        if component != COMPONENT:
            raise KinoBackendRefused(f"component {component!r}: this backend serves only {COMPONENT!r}")
        outside = sorted(set(kinds) - ALLOWED_KINDS)
        if outside:
            raise KinoBackendRefused(f"kinds {outside} are not in the kino allowlist")
        out: dict[str, Any] = {}
        seen: set[int] = set()
        for kind in sorted(kinds):
            handler = self._by_kind.get(kind)
            if handler is None or id(handler) in seen:
                continue
            seen.add(id(handler))
            out[getattr(handler, "name", type(handler).__name__)] = handler.observe(component, scope)
        return out

    def preflight(self, op: InstallOperation) -> PreflightResult:
        reason = self._refusal(op.kind, op.owner, op.privilege)
        if reason is not None:
            return PreflightResult(False, "refused", reason)
        return self._by_kind[op.kind].preflight(op)

    def execute(self, op: InstallOperation) -> tuple[MutationRecord, OperationEvidence]:
        return self._admit(op).execute(op)

    def verify_operation(self, op: InstallOperation) -> OperationEvidence:
        return self._admit(op).verify_operation(op)

    def rollback_intent(self, op: InstallOperation) -> MutationRecord | None:
        return self._admit(op).rollback_intent(op)

    def can_rollback(self, mutation: MutationRecord) -> PreflightResult:
        reason = self._refusal(mutation.kind, mutation.owner, None)
        if reason is not None:
            return PreflightResult(False, "refused", reason)
        return self._by_kind[mutation.kind].can_rollback(mutation)

    def rollback_mutation(self, mutation: MutationRecord) -> None:
        reason = self._refusal(mutation.kind, mutation.owner, None)
        if reason is not None:
            raise OperationFailed(f"refused: {reason}")
        self._by_kind[mutation.kind].rollback_mutation(mutation)


class KinoOperatorBackend(_KinoBackendCore):
    """The live backend. DARK: refuses to construct while ``KINO_LIVE_ENABLED`` is False (Recovery Q1)."""

    def __init__(
        self,
        runner: CommandRunner,
        *,
        op_registry: OpRegistry,
        live: bool = True,
        getuid: Callable[[], int] = os.getuid,
        getpwuid: Callable[[int], Any] = pwd.getpwuid,
        env: Mapping[str, str] | None = None,
        port_options: Mapping[str, Any] | None = None,
        postboot_marker_path: Path | None = None,
        boot_id_path: Path | None = None,
    ) -> None:
        if not KINO_LIVE_ENABLED:  # 1: before ANY I/O
            raise KinoLiveDisabled(
                "live kino actuation is disabled (T-6587 PR-2 lands dark; the KINO_LIVE_ENABLED flip is a separate reviewed "
                "one-line change at the first supervised fire, Recovery Q1)"
            )
        identity = resolve_identity(getuid=getuid, getpwuid=getpwuid)  # 2: agent-recovery, 3: not root
        lockfile = resolve_lockfile(live, env)  # K2
        resolve_state_env(live, identity.home, env)  # K1/G2
        port = AutodeployPort(runner, lockfile=lockfile, **dict(port_options or {}))
        handler = KinoOrganLive(port, JsonStore(identity.root / "organ-state.json"))
        super().__init__(identity, op_registry=op_registry, handlers=(handler,), postboot_marker_path=postboot_marker_path, boot_id_path=boot_id_path)


def kino_operator_factory(
    runner: CommandRunner, *, live: bool = True, **backend_options: Any
) -> Callable[[OpRegistry, tuple[Any, ...]], KinoOperatorBackend]:
    """A ``backend_factory`` for ``Engine.from_checkout``. The discovered (simulated) handlers it is handed
    are DISCARDED, exactly as ``live_seat_factory`` does; only the live handler registers."""

    def factory(op_registry: OpRegistry, _discovered_sim_handlers: tuple[Any, ...]) -> KinoOperatorBackend:
        return KinoOperatorBackend(runner, op_registry=op_registry, live=live, **backend_options)

    return factory
