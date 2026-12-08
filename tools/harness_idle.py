"""tools/harness_idle.py — is a seat idle? Read the harness's own session log (T-5793).

keep_going (and, in a later PR, activity_monitor's P1.b poke) must nudge a parked seat
on ANY harness. The old gate scraped the pane for Claude Code's sentinels, so every
codex pane classified None and a codex seat was skipped forever (specialist 2026-11-01:
every 15-min tick 14:45Z-17:01Z logged "idle state inconclusive"). The harness already
writes a timestamped record of every turn boundary; this module reads it.

  codex  ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl (the live session keeps
         appending under its START date). Turn start = event_msg task_started; end =
         task_complete or turn_aborted.
  claude ~/.claude/projects/<slug>/<session>.jsonl (top level only: subagent
         transcripts live in nested dirs). Turn start = a `user` entry carrying
         turnOrigin; end = system/turn_duration or system/stop_hook_summary (the
         latter is what current Claude Code writes at every turn end; turn_duration
         is rare in long sessions, T-6440), or a "[Request interrupted by user"
         entry (no turn_duration is written on an interrupt).

Rule: IDLE iff the last boundary is a turn END, no background work is open, and no
activity for `quiet_s`. Everything else is WORKING (in a turn, or ended too recently),
BG_WAIT (the turn ended but a background agent or shell it launched is still out), or
UNKNOWN (no log, stale log, unreadable, schema drift). Callers nudge only on IDLE.

Claude background trap: turn_duration.pendingBackgroundAgentCount counts AGENTS only,
and only when turn_duration is written at all. Async agents (toolUseResult status
async_launched, agentId) are therefore also tracked as markers, closed by the same
<task-notification> channel as shells (T-6440). Background SHELLS are tracked as an open set: started = toolUseResult.backgroundTaskId,
finished = a task-notification naming that <task-id>, either as a user entry (turn
start) or, when it lands mid-turn, as an attachment {type: queued_command, prompt:
"<task-notification>..."}. The set is built by a separate marker scan over the last
BG_SCAN_BYTES of the file (only lines containing a marker substring are parsed), so a
long shell launched before the classification window still counts (T-5793 r1 MED-1).
A shell stays open however old it is (a cold pre-push runs 60+ min); the only release
is the quiet clock: BG_WAIT whose quiet time reaches `bg_max_s` reads IDLE, so a lost
notification cannot park the seat forever (T-5793 r2).

Quiet clock: newest `timestamp` among user/assistant/system entries (Claude) or any
record (codex). Never file mtime: Claude rewrites untimestamped metadata (ai-title,
last-prompt, mode, ...) while idle (T-5050; same set as health_export).

The screen is NOT the idle signal here; pane_inject_safe() is only the pre-inject
safety gate (modal/dialog/busy check) a caller runs after the log says IDLE.

Stdlib only, and nothing here raises: every failure is an UNKNOWN reading with a
reason. File access goes through a `reader` (LocalReader by default) whose method
shapes match health_export.SudoReader, so a cross-account caller can pass that.
"""
from __future__ import annotations

import dataclasses
import enum
import importlib
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, NamedTuple

#: keep_going's quiet window. Below its ~15-min timer tick, so a seat that parked just
#: after one tick is caught on the next (design T-5793 §arc decisions).
DEFAULT_QUIET_S = 600
#: BG_WAIT past this reads IDLE. Anchored to activity_monitor.P1A_IDLE_THRESHOLD_SECONDS
#: (3600 s, its first-fire idle delay): background work that has been silent that long
#: is treated the way P1.a treats an idle seat.
DEFAULT_BG_MAX_S = 3600

#: First read of a log is this many tail bytes; widened once to WIDE_TAIL_BYTES when the
#: window holds no turn boundary at all (Claude api-request-blob lines can be large).
TAIL_BYTES = 256 * 1024
WIDE_TAIL_BYTES = 4 * 1024 * 1024
#: Background-shell marker scan window (start/finish markers only; see _bg_markers).
BG_SCAN_BYTES = 16 * 1024 * 1024
_BG_NEEDLES = (b"backgroundTaskId", b"task-id", b"async_launched")
#: session_meta (codex line 1) carries base_instructions; ~20 KB on cli 0.147.0.
HEAD_BYTES = 64 * 1024
#: Codex: how many newest rollouts to inspect for the top-level (non-subagent) one.
CODEX_CANDIDATES = 16
#: Claude: newest transcripts by mtime to compare by activity timestamp. An idle
#: metadata rewrite can bump an OLD session's mtime (health_export.ACTIVITY_CANDIDATES).
CLAUDE_CANDIDATES = 3
#: Codex window (T-5805 b): when the runtime started_at is known the locator walks only the
#: month folders from (start date - 1 day) to today, never the whole sessions tree. A very
#: old started_at is clamped to this many days back (reading falls to UNKNOWN, fail-safe).
CODEX_WINDOW_CAP_DAYS = 62
#: Claude pin (T-5805 c): the interactive session the harness's own status line recorded.
_STATUSLINE_SCHEMA = "pantheon-claude-statusline-quota/v1"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_STALE_CODEX = "newest top-level codex rollout predates the runtime start (stale)"
_STALE_CLAUDE = "newest Claude transcript predates the runtime start (stale)"

_CLAUDE_ACTIVITY_TYPES = frozenset({"user", "assistant", "system"})
_INTERRUPT_MARK = "[Request interrupted by user"
_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
_CODEX_START = frozenset({"task_started"})
_CODEX_END = frozenset({"task_complete", "turn_aborted"})
# Codex busy footer: "◦ Working (2m 47s • esc to interrupt)". Bottom region only, so a
# quoted sentinel in scrollback does not count (same reason as inbox_consumer T-0716).
_BUSY_SENTINEL = "esc to interrupt"
_BOTTOM_LINES = 6

CLAUDE = "claude-code"
CODEX = "codex"


class Verdict(enum.Enum):
    IDLE = "idle"
    WORKING = "working"
    BG_WAIT = "bg_wait"
    UNKNOWN = "unknown"


@dataclasses.dataclass(frozen=True)
class IdleReading:
    verdict: Verdict
    harness: str | None = None          # submit profile: "claude-code" | "codex" | ...
    log_path: str | None = None
    session_id: str | None = None
    last_boundary: str | None = None    # e.g. task_complete, turn_duration, interrupt, turn_start
    last_event_ts: float | None = None  # epoch of the newest activity record
    quiet_s: float | None = None        # now - last_event_ts
    open_bg: int = 0                    # open background agents + shells (Claude)
    reason: str = ""
    # T-5805 (a): UNKNOWN because the newest log predates the runtime start AND the runtime
    # is already >= quiet_s old, i.e. the post-restart kick never produced a log. Only
    # keep_going reads this (pane gate decides); the verdict stays UNKNOWN so every other
    # importer (activity_monitor P1.b needs IDLE) is unchanged.
    fresh_no_log: bool = False
    runtime_age_s: float | None = None


def _unknown(reason: str, **kw: Any) -> IdleReading:
    return IdleReading(Verdict.UNKNOWN, reason=reason, **kw)


# ------------------------------------------------------------------------------ helpers
def _sibling(name: str):
    """Import a tools/ module under either identity (package `tools.X` or bare `X`),
    the dual-import shape keep_going uses for mailbox/seat_state."""
    try:
        return importlib.import_module(f"tools.{name}")
    except ImportError:
        return importlib.import_module(name)


def _parse_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def parse_jsonl(text: str, *, truncated: bool) -> list[dict]:
    """JSONL text -> dict records. `truncated` drops the (possibly cut) first line."""
    lines = text.split("\n")
    if truncated and lines:
        lines = lines[1:]
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _is_stop_hook_blocking_error(rec: dict) -> bool:
    """True for Claude's attachment that says a Stop hook blocked completion.

    The live shape is a top-level ``attachment`` record.  The content-list form
    is accepted too because Claude transcript exporters may inline attachments
    under a message while preserving the same payload keys.
    """
    candidates: list[Any] = [rec.get("attachment")]
    message = rec.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        candidates.extend(message["content"])
    return any(
        isinstance(item, dict)
        and item.get("type") == "hook_blocking_error"
        and item.get("hookEvent") == "Stop"
        for item in candidates
    )


def _blocked_stop_summaries(records: list[dict]) -> set[int]:
    """Indexes of stop summaries invalidated by a following blocking attachment."""
    blocked: set[int] = set()
    last_summary: int | None = None
    for i, rec in enumerate(records):
        if rec.get("type") == "system" and rec.get("subtype") == "stop_hook_summary":
            last_summary = i
        elif last_summary is not None and _is_stop_hook_blocking_error(rec):
            blocked.add(last_summary)
            last_summary = None
        elif last_summary is not None and (
            (rec.get("type") == "system" and rec.get("subtype") == "turn_duration")
            or rec.get("type") == "assistant"
            or (rec.get("type") == "user" and "turnOrigin" in rec)
        ):
            # A real end or a new turn separates any later hook error from this summary.
            last_summary = None
    return blocked


def _fmt_s(seconds: float) -> str:
    return f"{int(seconds)}s"


def _notified_ids(rec: dict) -> list[str]:
    """<task-id>s a record reports as finished: a user entry's task-notification text,
    or a mid-turn attachment {type: queued_command, prompt: "<task-notification>..."}."""
    kind = rec.get("type")
    if kind == "user":
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        text = _text_of(msg.get("content"))
    elif kind == "attachment":
        att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else {}
        if att.get("type") != "queued_command":
            return []
        text = _text_of(att.get("prompt"))
    else:
        return []
    return _TASK_ID_RE.findall(text) if "<task-notification>" in text else []


def _started_shell(rec: dict) -> tuple[str, float | None] | None:
    """(task id, start epoch) when a user tool_result launched a background shell
    (backgroundTaskId) or an async agent (status async_launched, agentId; T-6440)."""
    if rec.get("type") != "user":
        return None
    tur = rec.get("toolUseResult")
    if (isinstance(tur, dict) and tur.get("status") == "async_launched"
            and isinstance(tur.get("agentId"), str)):
        return tur["agentId"], _parse_ts(rec.get("timestamp"))
    if isinstance(tur, dict) and isinstance(tur.get("backgroundTaskId"), str):
        return tur["backgroundTaskId"], _parse_ts(rec.get("timestamp"))
    return None


def bg_markers(records: Iterable[dict]) -> tuple[dict[str, float | None], set[str]]:
    """(started shell id -> start epoch, finished ids) over `records`. Pure."""
    started: dict[str, float | None] = {}
    notified: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        hit = _started_shell(rec)
        if hit is not None:
            started.setdefault(hit[0], hit[1])
        notified.update(_notified_ids(rec))
    return started, notified


def _bg_markers(reader, account: str, path: str) -> tuple[dict[str, float | None], set[str]] | None:
    """The wide marker scan: start/finish markers over the last BG_SCAN_BYTES. None when
    the reader cannot scan (the caller then uses the classification window alone)."""
    grep = getattr(reader, "grep_tail", None)
    if grep is None:
        return None
    lines = grep(account, path, BG_SCAN_BYTES, _BG_NEEDLES)
    if lines is None:
        return None
    # One record per returned line, with or without a trailing newline (a `tail -c | grep -F`
    # reader may strip them; joining with "" would glue records into unparseable text).
    return bg_markers(parse_jsonl("\n".join(ln.rstrip("\r\n") for ln in lines), truncated=False))


# ------------------------------------------------------------------------------ reader
class LocalReader:
    """Direct filesystem reads as the calling account. Same method shapes as
    health_export.SudoReader (plus read_text_head); every method returns None on any
    failure. `account` is accepted for shape parity and ignored."""

    def newest_files(self, account: str | None, root: str, min_depth: int, max_depth: int,
                     suffix: str, n: int) -> list[tuple[float, str]] | None:
        del account
        rows: list[tuple[float, str]] = []

        def walk(path: str, depth: int) -> None:
            try:
                entries = list(os.scandir(path))
            except OSError:
                return
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if depth + 1 < max_depth:
                            walk(entry.path, depth + 1)
                    elif (entry.is_file(follow_symlinks=False) and depth + 1 >= min_depth
                          and entry.name.endswith(suffix)):
                        rows.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
                except OSError:
                    continue

        if not os.path.isdir(root):
            return None
        walk(root, 0)
        return sorted(rows, reverse=True)[:max(0, int(n))]

    def list_dir(self, account: str | None, path: str) -> list[str] | None:
        """Directory names/entries, or None when the directory cannot be listed."""
        del account
        try:
            return os.listdir(path)
        except OSError:
            return None

    def read_text_tail(self, account: str | None, path: str, max_bytes: int) -> str | None:
        del account
        try:
            with open(path, "rb") as handle:
                size = handle.seek(0, 2)
                handle.seek(max(0, size - int(max_bytes)))
                return handle.read(int(max_bytes)).decode("utf-8", errors="replace")
        except OSError:
            return None

    def read_text_head(self, account: str | None, path: str, max_bytes: int) -> str | None:
        del account
        try:
            with open(path, "rb") as handle:
                return handle.read(int(max_bytes)).decode("utf-8", errors="replace")
        except OSError:
            return None

    def grep_tail(self, account: str | None, path: str, max_bytes: int,
                  needles: tuple[bytes, ...]) -> list[str] | None:
        """Complete lines within the last `max_bytes` that contain any of `needles`
        (a byte-substring prefilter; nothing else is decoded). A cross-account reader
        can implement it as `tail -c N | grep -F`."""
        del account
        try:
            with open(path, "rb") as handle:
                size = handle.seek(0, 2)
                start = max(0, size - int(max_bytes))
                handle.seek(start)
                block = handle.read(int(max_bytes))
        except OSError:
            return None
        first = 0
        if start:
            cut = block.find(b"\n")  # drop the cut first line
            first = len(block) if cut < 0 else cut + 1
        spans: set[tuple[int, int]] = set()
        for needle in needles:
            if not needle:
                continue
            pos = block.find(needle, first)
            while pos >= 0:
                lo = max(block.rfind(b"\n", first, pos) + 1, first)
                hi = block.find(b"\n", pos)
                hi = len(block) if hi < 0 else hi + 1
                spans.add((lo, hi))
                pos = block.find(needle, hi)
        return [block[lo:hi].decode("utf-8", errors="replace") for lo, hi in sorted(spans)]


def _read_tail(reader, account: str, path: str, max_bytes: int) -> list[dict] | None:
    text = reader.read_text_tail(account, path, max_bytes)
    if text is None:
        return None
    return parse_jsonl(text, truncated=len(text.encode("utf-8", errors="replace")) >= max_bytes)


# --------------------------------------------------------------------------- classifiers
def classify_claude(records: Iterable[dict], now: float, *, quiet_s: float = DEFAULT_QUIET_S,
                    bg_max_s: float = DEFAULT_BG_MAX_S,
                    markers: tuple[dict[str, float | None], set[str]] | None = None) -> IdleReading:
    """Pure: Claude Code transcript records -> reading (harness/log/session unset).
    `markers` (bg_markers over a wider scan) is merged with the window's own."""
    try:
        return _classify_claude(list(records), float(now), quiet_s, bg_max_s, markers)
    except Exception as exc:  # noqa: BLE001 — never raise
        return _unknown(f"claude classifier error: {type(exc).__name__}: {exc}", harness=CLAUDE)


def _classify_claude(records: list[dict], now: float, quiet_s: float, bg_max_s: float,
                     markers) -> IdleReading:
    last_start = last_end = last_assistant = -1
    end_kind: str | None = None
    saw_boundary = False
    pending_agents = 0
    started, notified = bg_markers(records)
    blocked_stop_summaries = _blocked_stop_summaries(records)
    if markers is not None:
        for sid, ts0 in markers[0].items():
            started.setdefault(sid, ts0)
        notified |= markers[1]
    newest: float | None = None
    for i, rec in enumerate(records):
        kind = rec.get("type")
        if kind not in _CLAUDE_ACTIVITY_TYPES:
            continue  # metadata / attachments / api-request blobs: not activity
        ts = _parse_ts(rec.get("timestamp"))
        if ts is not None and (newest is None or ts > newest):
            newest = ts
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        if kind == "system":
            subtype = rec.get("subtype")
            if (subtype == "stop_hook_summary"
                    and rec.get("preventedContinuation") is not True
                    and i not in blocked_stop_summaries):
                # T-6440: what current Claude Code writes at every turn end. It carries no
                # pendingBackgroundAgentCount; background agents come from bg_markers.
                saw_boundary = True
                last_end, end_kind = i, "stop_hook_summary"
                pending_agents = 0
            elif subtype == "turn_duration":
                saw_boundary = True
                last_end, end_kind = i, "turn_duration"
                try:
                    pending_agents = max(0, int(rec.get("pendingBackgroundAgentCount") or 0))
                except (TypeError, ValueError):
                    pending_agents = 0
        elif kind == "assistant":
            last_assistant = i
        else:  # user
            text = _text_of(msg.get("content"))
            if "turnOrigin" in rec:
                last_start = i
            elif _INTERRUPT_MARK in text:
                last_end, end_kind = i, "interrupt"
    if not saw_boundary:
        return _unknown("no system/turn_duration or system/stop_hook_summary in the log window "
                        "(schema-drift guard)",
                        harness=CLAUDE, last_event_ts=newest)
    if newest is None:
        return _unknown("no timestamped activity in the log window", harness=CLAUDE)
    quiet = max(0.0, now - newest)
    base = dict(harness=CLAUDE, last_event_ts=newest, quiet_s=quiet)
    if last_start > last_end:
        return IdleReading(Verdict.WORKING, last_boundary="turn_start",
                           reason=f"turn in progress (last activity {_fmt_s(quiet)} ago)", **base)
    if last_assistant > last_end:
        return IdleReading(Verdict.WORKING, last_boundary=end_kind,
                           reason="assistant activity after the last turn end (mid-tool)", **base)
    # No age filter: an old shell may still be running (r2). The quiet-clock release
    # below is the only bound, which errs toward not nudging.
    open_shells = {sid for sid in started if sid not in notified}
    open_bg = len(open_shells) + pending_agents
    if open_bg:
        if quiet >= bg_max_s:
            return IdleReading(Verdict.IDLE, last_boundary=end_kind, open_bg=open_bg,
                               reason=f"turn ended; {open_bg} background task(s) still open but "
                                      f"silent {_fmt_s(quiet)} >= {_fmt_s(bg_max_s)} — treating as idle",
                               **base)
        return IdleReading(Verdict.BG_WAIT, last_boundary=end_kind, open_bg=open_bg,
                           reason=f"turn ended; waiting on {open_bg} background task(s) "
                                  f"({pending_agents} agent(s), {open_bg - pending_agents} shell(s))",
                           **base)
    if quiet < quiet_s:
        return IdleReading(Verdict.WORKING, last_boundary=end_kind,
                           reason=f"turn ended {_fmt_s(quiet)} ago (< quiet {_fmt_s(quiet_s)})", **base)
    return IdleReading(Verdict.IDLE, last_boundary=end_kind,
                       reason=f"turn ended ({end_kind}); quiet {_fmt_s(quiet)}", **base)


def classify_codex(records: Iterable[dict], now: float, *, quiet_s: float = DEFAULT_QUIET_S) -> IdleReading:
    """Pure: codex rollout records -> reading (harness/log/session unset)."""
    try:
        return _classify_codex(list(records), float(now), quiet_s)
    except Exception as exc:  # noqa: BLE001 — never raise
        return _unknown(f"codex classifier error: {type(exc).__name__}: {exc}", harness=CODEX)


def _classify_codex(records: list[dict], now: float, quiet_s: float) -> IdleReading:
    last_start = last_end = -1
    end_kind: str | None = None
    newest: float | None = None
    for i, rec in enumerate(records):
        ts = _parse_ts(rec.get("timestamp"))
        if ts is not None and (newest is None or ts > newest):
            newest = ts
        if rec.get("type") != "event_msg":
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        ptype = payload.get("type")
        if ptype in _CODEX_START:
            last_start = i
        elif ptype in _CODEX_END:
            last_end, end_kind = i, ptype
    if newest is None:
        return _unknown("no timestamped records in the log window", harness=CODEX)
    quiet = max(0.0, now - newest)
    base = dict(harness=CODEX, last_event_ts=newest, quiet_s=quiet)
    if last_start < 0 and last_end < 0:
        if quiet < quiet_s:
            return IdleReading(
                Verdict.WORKING,
                reason=("recent activity; task boundary is outside log window "
                        f"(last activity {_fmt_s(quiet)} ago)"),
                **base,
            )
        return _unknown("no task_started/task_complete/turn_aborted in the log window",
                        harness=CODEX, last_event_ts=newest)
    if last_start > last_end:
        return IdleReading(Verdict.WORKING, last_boundary="task_started",
                           reason=f"turn in progress (last activity {_fmt_s(quiet)} ago)", **base)
    if quiet < quiet_s:
        return IdleReading(Verdict.WORKING, last_boundary=end_kind,
                           reason=f"turn ended {_fmt_s(quiet)} ago (< quiet {_fmt_s(quiet_s)})", **base)
    return IdleReading(Verdict.IDLE, last_boundary=end_kind,
                       reason=f"turn ended ({end_kind}); quiet {_fmt_s(quiet)}", **base)


# --------------------------------------------------------------------- harness resolving
def resolve_harness(agent: str, *, home: str | Path, default: str, account: str | None = None,
                    reader=None, state_root: Path | None = None,
                    persona_dir: Path | None = None) -> tuple[str, float | None, str]:
    """(submit profile, runtime started_at epoch or None, source) for `agent`'s LIVE runtime.

    Order: the runtime controller's runtime.json (authoritative; live_harness's schema
    check and profile map) -> the persona's active-runtime.json cache -> `default`.
    Never raises. Both files live in `persona_dir`, default <state_root>/<agent>, and
    `state_root` defaults to <home>/.local/state/pantheon/personas."""
    reader = reader or LocalReader()
    try:
        lh = _sibling("live_harness")
        if persona_dir is None:
            root = Path(state_root) if state_root is not None else lh.default_state_root(home)
            persona_dir = root / agent
        persona_dir = Path(persona_dir)
    except Exception:  # noqa: BLE001
        return default, None, "default (live_harness unavailable)"
    try:
        text = reader.read_text_head(account, str(persona_dir / "runtime-controller" / "runtime.json"),
                                     HEAD_BYTES)
        state = json.loads(text) if text else None
    except (ValueError, TypeError, OSError):
        state = None
    profile = lh.runtime_profile(state)
    if profile is not None:
        return profile, lh.runtime_started_at(state), "runtime.json"
    try:
        text = reader.read_text_head(account, str(persona_dir / "active-runtime.json"), HEAD_BYTES)
        cache = json.loads(text) if text else None
        runtime = cache.get("runtime") if isinstance(cache, dict) else None
    except (ValueError, TypeError, OSError, AttributeError):
        runtime = None
    prefix = str(runtime or "").split("/", 1)[0]
    cached = lh.profile_for(prefix)
    if cached is not None:
        return cached, None, "active-runtime.json"
    return default, None, "default"


# ------------------------------------------------------------------------- log locating
@dataclasses.dataclass(frozen=True)
class _Located:
    path: str
    mtime: float
    session_id: str
    records: list | None = None  # Claude: the tail already read while choosing


def _codex_meta_is_subthread(head: str | None) -> bool:
    """True when a rollout's session_meta marks a subagent or exec thread (load-bearing:
    during wait_agent a subagent rollout is newer and ends in task_complete). The three
    predicates of harness_adapter.integration._codex_top_level_rollouts, plus the root
    checks of codex_context_lifecycle (thread_source must be "user"; a dict `source`
    such as {"subagent": ...} is not a root thread)."""
    if not head:
        return False
    first = head.split("\n", 1)[0]
    try:
        meta = json.loads(first)
    except ValueError:
        meta = None
    if isinstance(meta, dict):
        payload = meta.get("payload") if isinstance(meta.get("payload"), dict) else {}
        thread_source = payload.get("thread_source")
        return meta.get("type") == "session_meta" and bool(
            payload.get("parent_thread_id") or payload.get("source") == "exec"
            or payload.get("originator") == "codex_exec"
            or isinstance(payload.get("source"), dict)
            or (thread_source is not None and thread_source != "user"))
    # Line 1 longer than the head read: textual match. The key patterns need an unescaped
    # `"key":`, which JSON-escaped prose inside base_instructions cannot produce, so they
    # scan the whole head. The bare "subagent" needle is broader, so it only scans the part
    # before base_instructions (id/source/thread_source precede it on cli 0.147.0).
    cut = head.find('"base_instructions"')
    prefix = head if cut < 0 else head[:cut]
    return bool(re.search(r'"parent_thread_id"\s*:\s*"[^"]', head)
                or re.search(r'"source"\s*:\s*"exec"', head)
                or re.search(r'"source"\s*:\s*\{', head)
                or re.search(r'"originator"\s*:\s*"codex_exec"', head)
                or re.search(r'"thread_source"\s*:\s*(?![\s"]|null)|"thread_source"\s*:\s*"(?!user")', head)
                or '"subagent"' in prefix)


def _codex_session_id(head: str | None, path: str) -> str:
    try:
        meta = json.loads((head or "").split("\n", 1)[0])
        sid = meta["payload"]["id"]
        if isinstance(sid, str) and sid:
            return sid
    except (ValueError, KeyError, TypeError):
        pass
    return Path(path).stem


def _claude_projects_dir(home: str | Path, cwd: str | Path | None) -> str | None:
    if cwd is None:
        return None
    try:
        slug = _sibling("harness_adapter.integration").claude_project_slug(Path(cwd))
    except Exception:  # noqa: BLE001 — optional heavy import
        return None
    return str(Path(home) / ".claude" / "projects" / slug)


def _codex_candidates(reader, account: str, root: str, started_at: float | None,
                      now: float | None) -> tuple[list[tuple[float, str]], bool]:
    """(newest rollouts as (mtime, path), window clamped). With no started_at the whole tree
    is walked exactly as before T-5805 (a missing start must never blind the locator). With
    one, only the month folders from (start date - 1 day) to today are walked: a long
    session's rollout lives in its START date folder, so the window runs from the start,
    not "the last N days". The extra day covers a UTC/local midnight crossing, the same as
    integration._codex_top_level_rollouts."""
    if started_at is None:
        return reader.newest_files(account, root, 4, 4, ".jsonl", CODEX_CANDIDATES) or [], False
    today = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc).date()
    first = datetime.fromtimestamp(started_at, tz=timezone.utc).date() - timedelta(days=1)
    last = max(today, first)
    floor = last - timedelta(days=CODEX_WINDOW_CAP_DAYS)
    clamped = first < floor
    first = max(first, floor)
    rows: list[tuple[float, str]] = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        found = reader.newest_files(account, f"{root}/{year:04d}/{month:02d}", 2, 2, ".jsonl",
                                    CODEX_CANDIDATES)
        for mtime, path in found or []:
            day = _rollout_day(root, path)
            if day is None or first <= day <= last:
                rows.append((mtime, path))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return sorted(rows, reverse=True)[:CODEX_CANDIDATES], clamped


def _rollout_day(root: str, path: str):
    parts = path[len(root):].strip("/").split("/") if path.startswith(root) else []
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2]))
    except (IndexError, ValueError):
        return None


def _pinned_claude(reader, account: str, persona_dir: Path | None, pdir: str,
                   started_at: float | None) -> "_Located | None":
    """The interactive session the harness's own status line recorded
    (<persona_dir>/quota/claude-statusline.json: session_id + transcript_path +
    observed_at), or None. This remains the rotation-aware fallback for a runtime.json
    observation that predates a live `/clear`; a headless `claude -p` never renders a
    status line, so it cannot move this pin. Valid only when:
    schema matches, session_id is a UUID, transcript_path is exactly <pdir>/<session_id>.jsonl,
    observed_at is at or after the runtime start (a previous session's pin is ignored), and
    the transcript is readable."""
    if persona_dir is None or started_at is None:
        return None
    text = reader.read_text_head(account, str(persona_dir / "quota" / "claude-statusline.json"),
                                 HEAD_BYTES)
    try:
        pin = json.loads(text) if text else None
    except ValueError:
        return None
    if not isinstance(pin, dict) or pin.get("schema") != _STATUSLINE_SCHEMA:
        return None
    sid, tpath = pin.get("session_id"), pin.get("transcript_path")
    observed = _parse_ts(pin.get("observed_at"))
    if (not isinstance(sid, str) or not _UUID_RE.match(sid) or not isinstance(tpath, str)
            or tpath != f"{pdir.rstrip('/')}/{sid}.jsonl" or observed is None
            or observed < started_at):
        return None
    records = _read_tail(reader, account, tpath, TAIL_BYTES)
    if records is None:
        return None
    return _Located(tpath, observed, sid, records)


def _runtime_pinned_claude(reader, account: str, persona_dir: Path | None, pdir: str,
                           started_at: float | None) -> "_Located | None":
    """Exact Claude transcript named by authoritative runtime.json, if valid."""
    if persona_dir is None:
        return None
    text = reader.read_text_head(
        account, str(persona_dir / "runtime-controller" / "runtime.json"), HEAD_BYTES)
    try:
        state = json.loads(text) if text else None
    except ValueError:
        return None
    if not isinstance(state, dict) or state.get("schema") != "pantheon-runtime-state/v1":
        return None
    sid = state.get("session_id")
    observed = _parse_ts(state.get("session_observed_at"))
    # The controller validated the observation against runtime_start_boundary_at (taken
    # BEFORE started_at, which is stamped before the statusline is read), so the same
    # boundary and the same `observed >= boundary` test apply here. started_at is the
    # wrong yardstick: it is later than the observation in every controller writer.
    boundary = _parse_ts(state.get("runtime_start_boundary_at"))
    if (not isinstance(sid, str) or not _UUID_RE.match(sid)
            or observed is None or boundary is None or observed < boundary):
        return None
    tpath = f"{pdir.rstrip('/')}/{sid}.jsonl"
    records = _read_tail(reader, account, tpath, TAIL_BYTES)
    if records is None:
        return None
    return _Located(tpath, observed, sid, records)


def _locate(harness: str, account: str, home: str | Path, cwd: str | Path | None, *, reader,
            started_at: float | None, claude_projects_dir: str | None = None,
            now: float | None = None, persona_dir: Path | None = None
            ) -> tuple[_Located | None, str]:
    """(located log or None, reason)."""
    if harness == CODEX:
        root = str(Path(home) / ".codex" / "sessions")
        rows, clamped = _codex_candidates(reader, account, root, started_at, now)
        if not rows:
            return None, f"no codex rollouts under {root}"
        ok = "ok; codex window clamped" if clamped else "ok"
        for mtime, path in rows:
            if not Path(path).name.startswith("rollout-"):
                continue
            if started_at is not None and mtime < started_at:
                return None, _STALE_CODEX
            head = reader.read_text_head(account, path, HEAD_BYTES)
            if head is None:
                continue
            if _codex_meta_is_subthread(head):
                continue
            return _Located(path, mtime, _codex_session_id(head, path)), ok
        return None, "no top-level codex rollout among the newest candidates"
    if harness == CLAUDE:
        pdir = claude_projects_dir or _claude_projects_dir(home, cwd)
        if not pdir:
            return None, "no Claude projects dir (no cwd/projects_dir)"
        runtime_pin = _runtime_pinned_claude(
            reader, account, persona_dir, pdir, started_at)
        statusline_pin = _pinned_claude(reader, account, persona_dir, pdir, started_at)
        if runtime_pin is not None and statusline_pin is None:
            # Nothing corroborates the runtime pin's recency. It may predate a /clear
            # rotation, so trust it only while its transcript is still the newest one;
            # otherwise fall through to the newest-activity rule (never a stale pin).
            newest = reader.newest_files(account, pdir, 1, 1, ".jsonl", 1)
            if not newest or newest[0][1] != runtime_pin.path:
                runtime_pin = None
        if runtime_pin is not None or statusline_pin is not None:
            # Later observation wins session rotation; runtime.json wins a tie.
            if statusline_pin is not None and (
                    runtime_pin is None or statusline_pin.mtime > runtime_pin.mtime):
                return statusline_pin, "ok"
            return runtime_pin, "ok"
        rows = reader.newest_files(account, pdir, 1, 1, ".jsonl", CLAUDE_CANDIDATES)
        if not rows:
            return None, f"no Claude transcripts in {pdir}"
        if started_at is not None:
            rows = [r for r in rows if r[0] >= started_at]
            if not rows:
                return None, _STALE_CLAUDE
        best: _Located | None = None
        best_ts = float("-inf")
        for mtime, path in rows:
            records = _read_tail(reader, account, path, TAIL_BYTES)
            if records is None:
                continue
            ts = max((t for t in (_parse_ts(r.get("timestamp")) for r in records
                                  if r.get("type") in _CLAUDE_ACTIVITY_TYPES) if t is not None),
                     default=float("-inf"))
            if best is None or ts > best_ts:
                best, best_ts = _Located(path, mtime, Path(path).stem, records), ts
        if best is None:
            return None, "Claude transcripts unreadable"
        return best, "ok"
    return None, f"no idle classifier for harness {harness!r}"


def locate_log(harness: str, account: str, home: str | Path, cwd: str | Path | None, *,
               reader=None, started_at: float | None = None,
               claude_projects_dir: str | None = None) -> Path | None:
    """The live session log for `harness`, or None (missing, stale, unknown harness)."""
    try:
        found, _ = _locate(harness, account, home, cwd, reader=reader or LocalReader(),
                           started_at=started_at, claude_projects_dir=claude_projects_dir)
    except Exception:  # noqa: BLE001
        return None
    return Path(found.path) if found else None


def _persona_dir(agent: str, home: str | Path, state_root: Path | None) -> Path | None:
    try:
        lh = _sibling("live_harness")
        root = Path(state_root) if state_root is not None else lh.default_state_root(home)
        return root / agent
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------- top level
def read_idle(agent: str, *, account: str, home: str | Path, cwd: str | Path | None,
              default_harness: str, reader=None, now: float | None = None,
              quiet_s: float = DEFAULT_QUIET_S, bg_max_s: float = DEFAULT_BG_MAX_S,
              claude_projects_dir: str | None = None, state_root: Path | None = None) -> IdleReading:
    """Resolve the live harness, find its session log, classify. Never raises.

    `claude_projects_dir` overrides the <home>/.claude/projects/<slug(cwd)> derivation
    (keep_going passes agent_role_map.live_session_projects_dir, its single source)."""
    try:
        return _read_idle(agent, account, home, cwd, default_harness, reader or LocalReader(),
                          time.time() if now is None else float(now), quiet_s, bg_max_s,
                          claude_projects_dir, state_root)
    except Exception as exc:  # noqa: BLE001 — never raise
        return _unknown(f"read_idle error: {type(exc).__name__}: {exc}")


def _read_idle(agent, account, home, cwd, default_harness, reader, now, quiet_s, bg_max_s,
               claude_projects_dir, state_root) -> IdleReading:
    harness, started_at, source = resolve_harness(
        agent, home=home, default=default_harness, account=account, reader=reader,
        state_root=state_root)
    if harness not in (CLAUDE, CODEX):
        return _unknown(f"no idle classifier for harness {harness!r} (from {source})", harness=harness)
    found, why = _locate(harness, account, home, cwd, reader=reader, started_at=started_at,
                         claude_projects_dir=claude_projects_dir, now=now,
                         persona_dir=_persona_dir(agent, home, state_root))
    if found is None:
        extra: dict[str, Any] = {}
        if why in (_STALE_CODEX, _STALE_CLAUDE) and started_at is not None \
                and now - started_at >= quiet_s:
            # T-5805 (a): the restart kick never produced a log. The pane gate decides.
            stamp = datetime.fromtimestamp(started_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            extra = dict(fresh_no_log=True, runtime_age_s=now - started_at,
                         session_id=f"runtime:{stamp}")
        return _unknown(f"{why} (harness {harness} from {source})", harness=harness, **extra)
    guard = "" if started_at is not None else "; no runtime started_at, mtime-only guard"
    if "clamped" in why:
        guard += "; codex window clamped"
    records = found.records
    if records is None:
        records = _read_tail(reader, account, found.path, TAIL_BYTES)
    if records is None:
        return _unknown(f"log unreadable: {found.path}", harness=harness, log_path=found.path,
                        session_id=found.session_id)
    markers = _bg_markers(reader, account, found.path) if harness == CLAUDE else None
    classify = ((lambda recs: classify_codex(recs, now, quiet_s=quiet_s)) if harness == CODEX
                else (lambda recs: classify_claude(recs, now, quiet_s=quiet_s, bg_max_s=bg_max_s,
                                                   markers=markers)))
    reading = classify(records)
    if reading.verdict is Verdict.UNKNOWN and reading.last_boundary is None:
        wide = _read_tail(reader, account, found.path, WIDE_TAIL_BYTES)
        if wide is not None and len(wide) > len(records):
            reading = classify(wide)
    return dataclasses.replace(reading, harness=harness, log_path=found.path,
                               session_id=found.session_id, reason=reading.reason + guard)


class RuntimeResolution(NamedTuple):
    """One resolution of the live runtime (T-6630). `unreadable` means runtime.json could not be
    POSITIVELY shown absent (sudo failure, timeout, corrupt file): the harness is
    then a guess and a freeze detector must treat the seat as UNKNOWN, not as the claude default."""
    harness: str
    started_at: float | None
    source: str
    unreadable: bool


def resolve_runtime(agent: str, *, home: str | Path, default: str, account: str | None = None,
                    reader=None, state_root: Path | None = None,
                    persona_dir: Path | None = None) -> RuntimeResolution:
    """resolve_harness plus provenance: runtime.json ABSENT (positively: the persona dir lists
    fine and holds no runtime-controller/runtime.json) is a legitimate default; anything else
    that kept runtime.json from deciding is `unreadable`. resolve_harness itself is unchanged.
    Never raises."""
    try:
        reader = reader or LocalReader()
        harness, started_at, source = resolve_harness(
            agent, home=home, default=default, account=account, reader=reader,
            state_root=state_root, persona_dir=persona_dir)
        if source == "runtime.json":
            return RuntimeResolution(harness, started_at, source, False)
        pdir = Path(persona_dir) if persona_dir is not None else _persona_dir(agent, home, state_root)
        rows = reader.newest_files(account, str(pdir), 1, 2, ".json", 1000) if pdir else None
        absent = rows is not None and not any(
            str(path) == str(pdir / "runtime-controller" / "runtime.json") for _m, path in rows)
        if rows is None and pdir is not None:
            # A seat without a persona directory predates runtime-controller and legitimately
            # follows the configured default. Listing the parent distinguishes that absence from
            # an existing persona directory that could not be read.
            siblings = reader.list_dir(account, str(pdir.parent))
            absent = siblings is not None and pdir.name not in siblings
        # runtime_controller._clear_stale_runtime_state deliberately writes {} after tearing down
        # the pane. That existing-but-invalid record remains unreadable/UNKNOWN, as intended.
        return RuntimeResolution(harness, started_at, source, not absent)
    except Exception as exc:  # noqa: BLE001 — never raise
        return RuntimeResolution(default, None, f"resolve_runtime error: {type(exc).__name__}: {exc}", True)


def active_log_mtime(agent: str, *, harness: str, started_at: float | None,
                     account: str | None, home: str | Path, reader=None,
                     claude_projects_dir: str | None = None, now: float | None = None,
                     state_root: Path | None = None, persona_dir: Path | None = None
                     ) -> tuple[int | None, str]:
    """(file mtime of the named runtime's session log or None, reason). Never raises.

    T-6630: the log locator for freeze detectors (tui-wedge). It does NO runtime lookup of its
    own: the caller resolves once (resolve_runtime) and passes the decided `harness` and the
    runtime `started_at`, so the log measured always belongs to the harness that was decided and
    started_at is always applied when known (_locate rejects a log older than the runtime start).
    Fail-open: an unresolvable log gives None + reason, so a frozen predecessor log can never be
    mistaken for a frozen live session."""
    try:
        if harness not in (CLAUDE, CODEX):
            return None, f"no log locator for harness {harness!r}"
        found, why = _locate(harness, account, home, None, reader=reader or LocalReader(),
                             started_at=started_at, claude_projects_dir=claude_projects_dir,
                             now=time.time() if now is None else float(now),
                             persona_dir=persona_dir or _persona_dir(agent, home, state_root))
        if found is None:
            return None, f"{why} (harness {harness})"
        return int(found.mtime), f"{found.path} (harness {harness})"
    except Exception as exc:  # noqa: BLE001 — never raise
        return None, f"active_log_mtime error: {type(exc).__name__}: {exc}"


# ------------------------------------------------------------------- pre-inject safety
def _codex_screen(pane_text: str) -> str:
    """Shared codex screen gate (one owner for inject-safety and idle-probe, T-6643).
    "modal" (update / model-migration modal), "busy" (busy footer in the bottom
    region), "notready" (not ready_for_submission), else "ok"."""
    ic = _sibling("inbox_consumer")
    sv = _sibling("submit_verify")
    cm = _sibling("codex_modal")
    text = ic._ESCAPE_RE.sub("", pane_text)
    if cm.is_codex_update_modal(text) or cm.is_codex_model_migration_modal(text):
        return "modal"
    bottom = [ln for ln in text.splitlines() if ln.strip()][-_BOTTOM_LINES:]
    if any(_BUSY_SENTINEL in ln for ln in bottom):
        return "busy"
    return "ok" if sv.ready_for_submission(text) else "notready"


def pane_idle_probe(pane_text: str | None, harness: str | None) -> bool | None:
    """THREE-state fresh-pane idle read for the live harness (T-6643).
    True = idle at an EMPTY prompt, False = BUSY, None = UNKNOWN. A modal, a draft
    or stuck injection, an unreadable composer or any error is None: never idle.
    codex: _codex_screen + codex_composer_state (dim placeholder = empty, whatever
    its wording). Any other harness keeps the claude classifier,
    inbox_consumer.pane_idle_state(..., background_agents_busy=True), unchanged."""
    if not pane_text or not pane_text.strip():
        return None
    try:
        if harness == CODEX:
            cc = _sibling("codex_composer")
            screen = _codex_screen(pane_text)
            if screen == "busy":
                return False
            if screen != "ok":
                return None
            return True if cc.codex_composer_state(pane_text) == cc.COMPOSER_EMPTY else None
        return _sibling("inbox_consumer").pane_idle_state(pane_text, background_agents_busy=True)
    except Exception:  # noqa: BLE001
        return None


def pane_inject_safe(pane_text: str | None, harness: str | None) -> bool:
    """May a nudge be pasted into this pane right now? See pane_inject_verdict."""
    return pane_inject_verdict(pane_text, harness)[0]


def pane_inject_verdict(pane_text: str | None, harness: str | None) -> tuple[bool, str]:
    """(safe, reason): may a nudge be pasted into this pane right now? The log already
    said IDLE; this only rules out a modal, dialog, a turn the log has not caught up
    with, or (codex) text already sitting in the composer.

    claude: inbox_consumer.pane_idle_state(..., background_agents_busy=True) is True.
    codex:  ANSI-stripped capture is ready_for_submission, shows neither codex modal
            (the mailbox_wake.unknown_pane_deliverable codex branch), its bottom
            region has no busy footer ("Working (... esc to interrupt)"), AND the
            composer is EMPTY (codex_composer.codex_composer_state on the raw `-e`
            capture, T-5806). A draft or stuck injection is "composer_draft"; a plain
            capture or an unlocatable composer is "composer_unknown" (fails closed).
    reason: "ok", "composer_draft", "composer_unknown" or "not_injectable".
    Anything else, or any error: (False, "not_injectable")."""
    if not pane_text or not pane_text.strip():
        return False, "not_injectable"
    try:
        if harness in (CLAUDE, "claude"):
            ic = _sibling("inbox_consumer")
            ok = ic.pane_idle_state(pane_text, background_agents_busy=True) is True
            return ok, "ok" if ok else "not_injectable"
        if harness == CODEX:
            cc = _sibling("codex_composer")
            if _codex_screen(pane_text) != "ok":
                return False, "not_injectable"
            state = cc.codex_composer_state(pane_text)
            if state == cc.COMPOSER_EMPTY:
                return True, "ok"
            return False, ("composer_draft" if state == cc.COMPOSER_DRAFT
                           else "composer_unknown")
    except Exception:  # noqa: BLE001
        return False, "not_injectable"
    return False, "not_injectable"


def claude_composer_draft(pane_text: str | None) -> bool:
    """T-7868: a claude pane that is idle EXCEPT that its composer holds text (a draft,
    or a nudge whose Enter was swallowed). True iff the composer has non-blank text after
    the glyph (a collapsed composer counts) AND the same pane with the composer swapped for
    an EMPTY one reads idle. Deliberately separate from pane_inject_verdict: its reasons
    stay as they were for every other caller; only keep_going's draft recovery uses this."""
    if not pane_text or not pane_text.strip():
        return False
    try:
        ic, sv = _sibling("inbox_consumer"), _sibling("submit_verify")
        lines = ic.strip_ghost_text(pane_text).splitlines()
        glyph = sv.PROFILES[CLAUDE]["composer_glyph"]
        span = sv._composer_span(lines, glyph)
        if span is None:
            return False
        region = lines[span[0]:span[1]]
        if sv._COLLAPSED_TOP.match(region[0]):
            has_text = bool("".join(region[1:]).strip())
        else:
            has_text = bool(region[0].lstrip()[len(glyph):].strip() or "".join(region[1:]).strip())
        if not has_text:
            return False
        blank = lines[:span[0]] + ["─" * 80, glyph + " "] + lines[span[1]:]
        return ic.pane_idle_state("\n".join(blank), background_agents_busy=True) is True
    except Exception:  # noqa: BLE001 - unreadable: not a draft (fail closed, no recovery)
        return False


def claude_draft_is_ours(pane_text: str | None, prompt: str) -> bool:
    """T-7868: the composer holds OUR nudge and nothing else: submit_verify's STRICT
    composer_ends_with_prompt (our tail needle ends the composer, no paste sentinel, only
    footer rows below the border). submit_pending is NOT used: it reads any paste sentinel
    as pending, so a foreign paste would count as ours and get an Enter."""
    try:
        return bool(_sibling("submit_verify").composer_ends_with_prompt(pane_text or "", prompt))
    except Exception:  # noqa: BLE001
        return False
