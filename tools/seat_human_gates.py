"""T-7654 (B7 of T-7574): human gates as typed, verifiable handoffs.

Each gate prepares everything up to the human act, states the human step as text, and
verifies the result WITHOUT seeing or printing a secret. Operator-run (as the seat account,
or through an injected ``Runner`` that does the sudo); the installer carries only the
``operator.<gate>`` OperatorAction pointing here.

Rules every gate follows:
  * Every side effect goes through an injected ``Runner`` (argv + optional stdin) or the
    given filesystem paths; tests use fakes only.
  * The pane-paste path is structural: ``TmuxDriver`` has NO literal send-keys method, only
    ``load-buffer -`` (stdin) + ``paste-buffer -p``, plus named keys (``Enter``).
  * Results carry a fixed reason vocabulary and value-free evidence. A code, token or
    credential never enters a result, an exception message or stdout/stderr.
  * Unknown is not success: anything not positively proven is ``unknown``/``failed``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as _stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from tools import runtime_credential_gate as _cred

TELEGRAM_PLUGIN = "telegram@claude-plugins-official"
TELEGRAM_PLUGIN_PINNED_VERSION = "0.0.7"
VERIFIED, REFUSED, FAILED, UNKNOWN = "verified", "refused", "failed", "unknown"


@dataclass(frozen=True)
class RunResult:
    rc: int
    out: str = ""


Runner = Callable[[Sequence[str], "str | None"], RunResult]


@dataclass(frozen=True)
class GateResult:
    gate: str
    status: str  # verified | refused | failed | unknown
    reason: str  # fixed vocabulary
    evidence: Mapping[str, str] = field(default_factory=dict)  # value-free

    @property
    def ok(self) -> bool:
        return self.status == VERIFIED


def _result(gate: str, status: str, reason: str, **evidence: str) -> GateResult:
    return GateResult(gate, status, reason, dict(evidence))


def _safe_run(runner: Runner, argv: Sequence[str], stdin: "str | None" = None) -> RunResult | None:
    try:
        return runner(argv, stdin)
    except Exception:  # noqa: BLE001 -- never surface an exception text (may echo argv/stdin)
        return None


# --------------------------------------------------------------------------- tmux driver
class TmuxDriver:
    """tmux on a private scratch socket. No literal send-keys exists on purpose (T-7517)."""

    def __init__(self, runner: Runner, socket: str) -> None:
        self._run, self._socket = runner, socket

    def _tmux(self, *args: str, stdin: "str | None" = None) -> RunResult | None:
        return _safe_run(self._run, ["tmux", "-L", self._socket, *args], stdin)

    def start(self, session: str, command: Sequence[str], cwd: "Path | None" = None) -> bool:
        """`-c cwd` pins the scratch process's start dir: without it the process inherits the
        caller's cwd, whose .claude/settings*.json could enable the Telegram plugin unseen."""
        start_dir = ["-c", str(cwd)] if cwd is not None else []
        res = self._tmux("new-session", "-d", "-s", session, "-x", "400", "-y", "60", *start_dir, *command)
        return res is not None and res.rc == 0

    def capture(self, session: str) -> str | None:
        res = self._tmux("capture-pane", "-p", "-J", "-t", session)
        return res.out if res is not None and res.rc == 0 else None

    def paste(self, session: str, text: str) -> bool:
        """load-buffer from STDIN (the text never lands in argv), then bracketed paste."""
        loaded = self._tmux("load-buffer", "-b", "gate-paste", "-", stdin=text)
        if loaded is None or loaded.rc != 0:
            return False
        pasted = self._tmux("paste-buffer", "-p", "-d", "-b", "gate-paste", "-t", session)
        return pasted is not None and pasted.rc == 0

    def press_enter(self, session: str) -> bool:
        res = self._tmux("send-keys", "-t", session, "Enter")
        return res is not None and res.rc == 0

    def kill(self) -> None:
        self._tmux("kill-server")


# --------------------------------------------------------------------------- pane parsing
_URL_START = re.compile(r"https://\S+")


def extract_wrapped_url(pane: str) -> str | None:
    """The first https URL in the pane, re-joined across terminal wraps (pane lines that
    continue it carry no whitespace). None when absent."""
    lines = pane.splitlines()
    for index, line in enumerate(lines):
        match = _URL_START.search(line)
        if match is None:
            continue
        url = match.group(0)
        if match.end() == len(line.rstrip()):
            for cont in lines[index + 1 :]:
                piece = cont.strip()
                if not piece or any(ch.isspace() for ch in piece):
                    break
                url += piece
        return url
    return None


def url_state(url: str) -> str | None:
    values = parse_qs(urlsplit(url).query).get("state") or []
    return values[0] if values and values[0] else None


def split_code_state(returned: str) -> tuple[str, str] | None:
    code, sep, state = returned.strip().rpartition("#")
    return (code, state) if sep and code and state else None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- file probes
def _own_file_ok(path: Path, uid: int, *, allow_root: bool = False) -> str | None:
    """None when path is a seat-owned (or root-owned if allowed) 0600-or-stricter regular file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if not _stat.S_ISREG(st.st_mode):
        return "not-regular-file"
    if st.st_mode & 0o177:
        return "mode-too-open"
    if st.st_uid != uid and not (allow_root and st.st_uid == 0):
        return "wrong-owner"
    if st.st_size <= 0:
        return "empty"
    return None


def claude_logged_in(runner: Runner) -> bool | None:
    """`claude auth status` -> True/False; None (unknown) when it cannot be parsed."""
    res = _safe_run(runner, ["claude", "auth", "status"])
    if res is None:
        return None
    try:
        doc = json.loads(res.out)
    except ValueError:
        return None
    flag = doc.get("loggedIn") if isinstance(doc, dict) else None
    return flag if isinstance(flag, bool) else None


def telegram_plugin_present(
    home: Path, *, project_dirs: Sequence[Path] = (), proc_root: Path = Path("/proc"), uid: int | None = None
) -> bool:
    """True when the account has the Telegram plugin installed or enabled in ANY scope, or a
    live claude process of this uid exists. Unreadable/unparseable evidence counts as present
    (fail closed): a second claude on such an account would steal the bot poller."""
    uid = os.geteuid() if uid is None else uid
    try:
        def load(path: Path) -> Any:
            try:
                return json.loads(path.read_text())
            except FileNotFoundError:
                return None

        # A channel state dir is evidence even if the plugin registry is missing or rewritten.
        if os.path.lexists(home / ".claude/channels/telegram"):
            return True
        installed = load(home / ".claude/plugins/installed_plugins.json")
        if isinstance(installed, dict) and TELEGRAM_PLUGIN in (installed.get("plugins") or {}):
            return True
        if installed is not None and not isinstance(installed, dict):
            return True
        scopes = [home / ".claude/settings.json"]
        for project in (home, *project_dirs):
            scopes += [project / ".claude/settings.json", project / ".claude/settings.local.json"]
        for scope in scopes:
            doc = load(scope)
            if doc is None:
                continue
            enabled = doc.get("enabledPlugins") if isinstance(doc, dict) else "bad"
            if not isinstance(enabled, (dict, type(None))):
                return True
            if enabled and enabled.get(TELEGRAM_PLUGIN) is not False and TELEGRAM_PLUGIN in enabled:
                return True
        if not proc_root.is_dir():
            return True  # cannot prove no live claude: fail closed
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if os.stat(entry).st_uid != uid:
                    continue
                argv = (entry / "cmdline").read_bytes().split(b"\0")[:2]
            except OSError:
                continue
            if any(os.path.basename(a.decode("utf-8", "replace")) in ("claude", "claude.exe") for a in argv if a):
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


# --------------------------------------------------------------------------- claude login
@dataclass(frozen=True)
class LoginHandoff:
    """What the operator sends the human: the URL (not a secret) for the named seat."""

    seat: str
    url: str
    session: str


class ClaudeLoginGate:
    gate_id = "operator.claude-login"
    human_step = (
        "Open the URL in your browser, authorize the seat, and return the code shown "
        "(CODE#STATE). Do not paste it anywhere else."
    )

    def __init__(
        self, *, seat: str, home: Path, runner: Runner, seat_uid: int | None = None,
        project_dirs: Sequence[Path] = (), proc_root: Path = Path("/proc"),
        session: str = "claude-first-login", socket: str | None = None,
    ) -> None:
        self.seat, self.home, self.runner = seat, Path(home), runner
        self.uid = os.geteuid() if seat_uid is None else seat_uid
        self.project_dirs, self.proc_root = tuple(project_dirs), proc_root
        self.session = session
        self.tmux = TmuxDriver(runner, socket or f"gate-{seat}-login")

    def prepare(self) -> tuple[GateResult, LoginHandoff | None]:
        if telegram_plugin_present(self.home, project_dirs=self.project_dirs, proc_root=self.proc_root, uid=self.uid):
            return _result(self.gate_id, REFUSED, "telegram-plugin-present-or-unknown", route="login-in-live-pane"), None
        if not self.tmux.start(self.session, ["claude"], cwd=self.home):
            return _result(self.gate_id, FAILED, "scratch-session-not-started"), None
        pane = self.tmux.capture(self.session)
        url = extract_wrapped_url(pane) if pane else None
        if url is None or url_state(url) is None:
            self.tmux.kill()
            return _result(self.gate_id, FAILED, "login-url-or-state-not-found"), None
        return _result(self.gate_id, VERIFIED, "handoff-ready", state_sha256=_sha(url_state(url).encode())), LoginHandoff(self.seat, url, self.session)

    def submit(self, returned: str) -> GateResult:
        """Paste the human's CODE#STATE after checking STATE against the LIVE pane's."""
        parts = split_code_state(returned)
        if parts is None:
            return _result(self.gate_id, REFUSED, "code-format-invalid")
        code, state = parts
        before = self.tmux.capture(self.session)
        live_url = extract_wrapped_url(before) if before else None
        live_state = url_state(live_url) if live_url else None
        if live_state is None:
            return _result(self.gate_id, UNKNOWN, "live-pane-state-unreadable")
        if state != live_state:
            return _result(self.gate_id, REFUSED, "state-mismatch")
        if not self.tmux.paste(self.session, code):
            return _result(self.gate_id, FAILED, "paste-failed")
        after = self.tmux.capture(self.session)
        if after is None or after == before:
            return _result(self.gate_id, REFUSED, "paste-not-registered")
        if not self.tmux.press_enter(self.session):
            return _result(self.gate_id, FAILED, "enter-failed")
        return _result(self.gate_id, VERIFIED, "code-submitted")

    def verify(self) -> GateResult:
        try:
            logged_in = claude_logged_in(self.runner)
            problem = _own_file_ok(self.home / ".claude/.credentials.json", self.uid)
        finally:
            self.tmux.kill()
        if logged_in is None:
            return _result(self.gate_id, UNKNOWN, "auth-status-unreadable")
        if not logged_in:
            return _result(self.gate_id, FAILED, "not-logged-in")
        if problem is not None:
            return _result(self.gate_id, FAILED, f"credential-file-{problem}")
        return _result(self.gate_id, VERIFIED, "logged-in")


# --------------------------------------------------------------------------- codex device auth
_DEVICE_CODE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b")


class CodexDeviceAuthGate:
    gate_id = "operator.codex-device-auth"
    human_step = "Open the URL, enter the one-time code shown, and confirm the sign-in for the seat."

    def __init__(self, *, seat: str, home: Path, runner: Runner, seat_uid: int | None = None,
                 session: str = "codex-device-auth", socket: str | None = None) -> None:
        self.seat, self.home, self.runner = seat, Path(home), runner
        self.uid = os.geteuid() if seat_uid is None else seat_uid
        self.session = session
        self.tmux = TmuxDriver(runner, socket or f"gate-{seat}-codex")

    def prepare(self) -> tuple[GateResult, Mapping[str, str] | None]:
        if not self.tmux.start(self.session, ["codex", "login", "--device-auth"], cwd=self.home):
            return _result(self.gate_id, FAILED, "scratch-session-not-started"), None
        pane = self.tmux.capture(self.session) or ""
        url = extract_wrapped_url(pane)
        code = _DEVICE_CODE.search(pane)
        if url is None or code is None:
            self.tmux.kill()
            return _result(self.gate_id, FAILED, "device-url-or-code-not-found"), None
        # the device code is the one-time value the human is meant to read; it is handed
        # back to the caller, never placed in evidence or logs.
        return _result(self.gate_id, VERIFIED, "handoff-ready"), {"url": url, "device_code": code.group(0)}

    def verify(self) -> GateResult:
        try:
            verdict = _cred.fallback_credential_verdict("codex", "interactive-chatgpt", self.home, seat_uid=self.uid)
        finally:
            self.tmux.kill()
        if verdict.selectable:
            return _result(self.gate_id, VERIFIED, "signed-in")
        return _result(self.gate_id, FAILED, verdict.reason)


# --------------------------------------------------------------------------- telegram
HttpGet = Callable[[str], "tuple[int, bytes]"]
_TOKEN_SHAPE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")


def _atomic_write(target: Path, data: bytes, mode: int = 0o600) -> None:
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.rename(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class TelegramPairingGate:
    gate_id = "operator.telegram-pairing"
    human_step = (
        "Create the bot in BotFather and leave the token in the staging file the operator "
        "named (regular file, 0600, owned by you or root). Never paste it in chat."
    )

    def __init__(self, *, seat: str, home: Path, runner: Runner, staging: Path, chat_id: int,
                 http_get: HttpGet, seat_uid: int | None = None) -> None:
        self.seat, self.home, self.runner = seat, Path(home), runner
        self.staging, self.chat_id, self.http_get = Path(staging), chat_id, http_get
        self.uid = os.geteuid() if seat_uid is None else seat_uid
        self.dir = self.home / ".claude/channels/telegram"

    def _expected_env(self, token: str) -> bytes:
        return f"TELEGRAM_BOT_TOKEN={token}\n".encode()

    def prepare(self) -> GateResult:
        # Order is enforced by the check, not by plan text: pairing needs a signed-in claude.
        if claude_logged_in(self.runner) is not True:
            return _result(self.gate_id, REFUSED, "claude-not-logged-in")
        if isinstance(self.chat_id, bool) or not isinstance(self.chat_id, int) or self.chat_id == 0:
            return _result(self.gate_id, REFUSED, "chat-id-invalid")
        problem = _own_file_ok(self.staging, self.uid, allow_root=True)
        if problem is not None:
            return _result(self.gate_id, REFUSED, f"staging-{problem}", staging="left-in-place")
        try:
            token = self.staging.read_text().strip()
        except (OSError, UnicodeDecodeError):
            return _result(self.gate_id, FAILED, "staging-unreadable", staging="left-in-place")
        if not _TOKEN_SHAPE.fullmatch(token):
            return _result(self.gate_id, REFUSED, "staging-token-shape-invalid", staging="left-in-place")
        expected = self._expected_env(token)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            _atomic_write(self.dir / ".env", expected)
            if _sha((self.dir / ".env").read_bytes()) != _sha(expected):
                return _result(self.gate_id, FAILED, "token-hash-mismatch", staging="left-in-place")
            access = {"dmPolicy": "pairing", "allowFrom": [str(self.chat_id)], "groups": {}, "pending": {}}
            _atomic_write(self.dir / "access.json", json.dumps(access, indent=2).encode())
            installed = _safe_run(self.runner, ["claude", "plugin", "install", TELEGRAM_PLUGIN])
            if installed is None or installed.rc != 0:
                return _result(self.gate_id, FAILED, "plugin-install-failed", staging="left-in-place")
            version = self._installed_version()
            if version != TELEGRAM_PLUGIN_PINNED_VERSION:
                return _result(self.gate_id, FAILED, "plugin-version-not-pinned", staging="left-in-place")
        except Exception:  # noqa: BLE001 -- text could echo the token path/content
            return _result(self.gate_id, FAILED, "placement-error", staging="left-in-place")
        # hash verified: only now is the human's staging file disposed of.
        try:
            size = self.staging.stat().st_size
            with open(self.staging, "r+b") as fh:
                fh.write(b"\0" * size)
                fh.flush()
                os.fsync(fh.fileno())
            self.staging.unlink()
        except OSError:
            return _result(self.gate_id, FAILED, "staging-dispose-failed", staging="left-in-place")
        return _result(self.gate_id, VERIFIED, "placed", token_sha256=_sha(token.encode()), staging="shredded")

    def _installed_version(self) -> str | None:
        try:
            doc = json.loads((self.home / ".claude/plugins/installed_plugins.json").read_text())
            entries = (doc.get("plugins") or {}).get(TELEGRAM_PLUGIN)
            first = entries[0] if isinstance(entries, list) and entries else entries
            version = first.get("version") if isinstance(first, dict) else None
            return version if isinstance(version, str) else None
        except (OSError, ValueError, AttributeError):
            return None

    def verify(self) -> GateResult:
        env_problem = _own_file_ok(self.dir / ".env", self.uid)
        if env_problem is not None:
            return _result(self.gate_id, FAILED, f"token-file-{env_problem}")
        try:
            access = json.loads((self.dir / "access.json").read_text())
            allow = access.get("allowFrom") if isinstance(access, dict) else None
        except (OSError, ValueError):
            return _result(self.gate_id, UNKNOWN, "access-json-unreadable")
        if not isinstance(allow, list) or [str(x) for x in allow] != [str(self.chat_id)]:
            return _result(self.gate_id, FAILED, "access-json-chat-id-mismatch")
        try:
            line = next(l for l in (self.dir / ".env").read_text().splitlines() if l.startswith("TELEGRAM_BOT_TOKEN="))
            token = line.split("=", 1)[1]
        except (OSError, StopIteration, UnicodeDecodeError):
            return _result(self.gate_id, FAILED, "token-file-unparseable")
        try:
            status, body = self.http_get(f"https://api.telegram.org/bot{token}/getMe")
            ok = status == 200 and json.loads(body).get("ok") is True
        except Exception:  # noqa: BLE001 -- the URL carries the token
            return _result(self.gate_id, UNKNOWN, "getme-unreachable")
        return _result(self.gate_id, VERIFIED, "getme-ok") if ok else _result(self.gate_id, FAILED, "getme-rejected")


# --------------------------------------------------------------------------- declared credential refs
def attest_credential_ref(
    ref_id: str, path: Path, *, seat_uid: int, expected_sha256: "str | None" = None
) -> GateResult:
    """Metadata-only: path exists, regular, 0600, owned, (optionally) hash matches. No
    placement op by design (security.credential_mode: references-only); the human supplies
    the secret. The value is never returned."""
    gate = f"operator.credential.{ref_id}"
    problem = _own_file_ok(Path(path), seat_uid)
    if problem is not None:
        return _result(gate, FAILED if problem != "unreadable" else UNKNOWN, f"credential-{problem}")
    if expected_sha256 is not None:
        try:
            actual = _sha(Path(path).read_bytes())
        except OSError:
            return _result(gate, UNKNOWN, "credential-unreadable")
        if actual != expected_sha256:
            return _result(gate, FAILED, "credential-hash-mismatch")
    return _result(gate, VERIFIED, "credential-present")


GATE_ACTIONS: Mapping[str, str] = {
    "operator.claude-login": "tools.seat_human_gates.ClaudeLoginGate",
    "operator.codex-device-auth": "tools.seat_human_gates.CodexDeviceAuthGate",
    "operator.telegram-pairing": "tools.seat_human_gates.TelegramPairingGate",
}
