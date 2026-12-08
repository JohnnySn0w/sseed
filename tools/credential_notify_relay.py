#!/usr/bin/env python3
"""Relay credential-proxy notify records to the operator through Orchestrator's brokered Telegram path.

The proxy account only writes value-free spool JSON.  This tool is installed separately
under Orchestrator's account; it never reads a bot token.  Successful sends consume their source
files.  Failed sends remain for retry.

Design contract (cadence SOP sop/standard/cadence-fired-remediation-design.md):
* effectiveness signal: a Telegram send succeeded;
* bound: two consecutive ineffective fires suppress further attempts, with ONE escalation
  (non-zero exit -> OnFailure) on the transition into suppression;
* state gate: while suppressed the relay re-probes (new immediate-class spool entries, or 60
  minutes since the last attempt).  Digest-class arrivals do not trigger freshness.  A re-probe
  success ends the episode; a re-probe failure stays quiet (exit 0);
* every other failure (corrupt state, unreadable spool or audit, lock, state write) escalates
  once per condition, tracked by per-condition markers in the state file (a condition clears only
  after CLEAR_AFTER consecutive clean cycles, so a flapping fault does not page on every flip),
  then logs quietly;
* automatic grants (``grant_issued``, decision ``auto``) are NOT sent one by one: they accumulate in
  the spool and go out as ONE terse digest (per seat and credential: count, first and last time),
  daily at DIGEST_HOUR_UTC, or early when DIGEST_FLUSH_BOUND are pending.  Everything else
  (approvals, outcomes, value reflections, rejection reports, audit failures, escalations) stays
  immediate.  The producer's filename suffix (``<ns>-<seq>-<event>.json``) classifies a record
  before it is read, so a deep digest backlog can never starve an urgent entry; a file whose
  content event disagrees with its suffix is rejected;
* the relay degrades per record: a spool entry that fails read, validation or render is
  quarantined (renamed ``<name>.rejected`` inside the spool), reported once by name and reason,
  and never blocks the rest.  A rejection is not a send failure.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


SCHEMA_NOTIFY = "pantheon-credproxy-notify/v1"
SCHEMA_STATE = "pantheon-credential-notify-relay-state/v1"
DEFAULT_SPOOL = Path("/var/lib/pantheon-credential-proxy/notify")
DEFAULT_AUDIT = Path("/var/log/pantheon-credential-proxy/audit.jsonl")
DEFAULT_STATE = Path.home() / ".local/state/pantheon/credential-notify-relay/state.json"
MAX_FILE_BYTES = 16 * 1024
MAX_AUDIT_SCAN = 8 * 1024 * 1024
MAX_FILES = 100
MAX_MESSAGE_CHARS = 3500
DIGEST_HOUR_UTC = 14         # fixed UTC: the first fire at or after this hour sends the daily digest
DIGEST_FLUSH_BOUND = 150     # pending auto grants that force an early digest ("something unusual")
DIGEST_MAX_READ = 1000       # auto-grant files read per digest; the rest ride the next fire
FAILURE_BOUND = 2
DELAYED_S = 15 * 60
REPROBE_S = 60 * 60
CLEAR_AFTER = 3          # clean cycles before an escalated condition may escalate again
MAX_LISTED = 15
REJECTED_SUFFIX = ".rejected"
# Mirrors of the producer (tools/credential_proxy.py).  The relay is not a policy gate: it must
# accept everything the proxy can emit.  tools/test_credential_notify_relay.py pins these to the
# producer's source (every plane= emit site, ASK_CAP_S, the _notify event names).
PLANES = frozenset({"data", "runs", "telegram", "github", "acquisition", "verification"})
MAX_TTL_S = 72 * 3600

_EVENT_SUFFIX_RE = re.compile(r"-([a-z_]+)\.json\Z")
_SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REF_RE = re.compile(r"^(?:cred|tmpl):[a-z0-9][a-z0-9-]{0,47}/[a-z0-9][a-z0-9-]{0,47}\Z")
_REQ_RE = re.compile(r"^r_[0-9a-f]{32}\Z")
_GRANT_RE = re.compile(r"^g_[0-9a-f]{24}\Z")
_KIND_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\Z")
_TIERS = ("reserved", "agent-managed")
_BASE_KEYS = {"schema", "event", "seat", "cred", "decision", "ttl_s", "reason", "ts"}
_REFLECTION_KEYS = {
    "schema", "event", "seat", "cred", "grant_id", "above_bar", "side", "plane",
    "voided_request_ids", "template", "ts",
}
_EVENT_KEYS = {
    "grant_issued": _BASE_KEYS | {"grant_id"},
    # T-7740 (a): tier/kind are optional, so this relay accepts a proxy that sends them (notify_approval_tier)
    # and one that does not, whichever is deployed first.
    "approval_pending": _BASE_KEYS | {"request_id", "quarantined", "tier", "kind"},
    "approval_granted": _BASE_KEYS | {"request_id", "grant_id"},
    "approval_denied": _BASE_KEYS | {"request_id"},
    "value_reflected": _REFLECTION_KEYS,
}


class SourceError(Exception):
    """A failure outside one record.  ``cond`` names the condition for episode de-duplication."""

    def __init__(self, message: str, cond: str = "source") -> None:
        super().__init__(message)
        self.cond = cond


@dataclass(frozen=True)
class Entry:
    path: Path
    device: int
    inode: int
    doc: dict


@dataclass(frozen=True)
class Rejection:
    path: Path
    reason: str
    ident: tuple[int, int] | None = None


@dataclass(frozen=True)
class Delivery:
    message: str
    entries: tuple[Entry, ...] = ()
    audit_offset: int | None = None
    rejected: tuple[Rejection, ...] = ()
    notes_delivered: bool = False
    is_digest: bool = False


def _fresh_state(audit_path: Path) -> dict:
    """First run or reset: start the audit tail at end of file, never replay history."""
    offset, identity = 0, None
    try:
        st = os.lstat(audit_path)
        if stat.S_ISREG(st.st_mode):
            offset, identity = st.st_size, f"{st.st_dev}:{st.st_ino}"
    except OSError:
        pass
    return {
        "schema": SCHEMA_STATE,
        "consecutive_failures": 0,
        "suppressed": False,
        "audit_offset": offset,
        "audit_identity": identity,
        "escalated": {},
        "notes": [f"relay started; audit tail from offset {offset}"],
        "suppressed_at": None,
        "last_attempt": None,
        "suppressed_seen": [],
        "suppressed_audit_end": 0,
        "stuck_rejected": [],
        "last_digest": None,
    }


def _is_num(value: object) -> bool:
    return value is None or (type(value) in (int, float))


def _load_state(path: Path) -> dict | None:
    """The state, or None when absent.  Raises SourceError for a state that cannot be trusted."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as exc:
        raise SourceError(f"invalid relay state: {exc}", "state_corrupt") from None
    if isinstance(data, dict):
        data.setdefault("last_digest", None)     # a state written before the digest existed
    expected = set(_fresh_state(Path("/nonexistent")))
    if (not isinstance(data, dict) or set(data) != expected or data.get("schema") != SCHEMA_STATE
            or type(data.get("consecutive_failures")) is not int or data["consecutive_failures"] < 0
            or not isinstance(data.get("suppressed"), bool)
            or type(data.get("audit_offset")) is not int or data["audit_offset"] < 0
            or (data.get("audit_identity") is not None and not isinstance(data["audit_identity"], str))
            or not isinstance(data.get("escalated"), dict)
            or not all(isinstance(k, str) and type(v) is int for k, v in data["escalated"].items())
            or not isinstance(data.get("stuck_rejected"), list)
            or not all(isinstance(n, str) for n in data["stuck_rejected"])
            or not isinstance(data.get("notes"), list)
            or not all(isinstance(n, str) for n in data["notes"])
            or not _is_num(data.get("suppressed_at")) or not _is_num(data.get("last_attempt"))
            or not _is_num(data.get("last_digest"))
            or not isinstance(data.get("suppressed_seen"), list)
            or not all(isinstance(n, str) for n in data["suppressed_seen"])
            or type(data.get("suppressed_audit_end")) is not int):
        raise SourceError("invalid relay state schema", "state_corrupt")
    return data


def _save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        raw = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _parse_ts(value: object) -> float:
    if not isinstance(value, str) or len(value) > 40:
        raise SourceError("bad notify timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise SourceError("bad notify timestamp") from None


def _valid_doc(doc: object) -> dict:
    if not isinstance(doc, dict) or doc.get("event") not in _EVENT_KEYS:
        raise SourceError("unsupported notify event")
    event = doc["event"]
    allowed = _EVENT_KEYS[event]
    optional = {
        "approval_pending": {"quarantined", "tier", "kind"},
        "value_reflected": {"template"},
    }.get(event, set())
    required = allowed - optional
    if not required <= set(doc) or set(doc) - allowed or doc.get("schema") != SCHEMA_NOTIFY:
        raise SourceError("bad notify schema")
    if event == "value_reflected":
        grant_id = doc.get("grant_id")
        voided = doc.get("voided_request_ids")
        if (not isinstance(doc.get("seat"), str) or not _SEAT_RE.match(doc["seat"])
                or not isinstance(doc.get("cred"), str) or not _REF_RE.match(doc["cred"])
                or grant_id is not None
                and (not isinstance(grant_id, str) or not _GRANT_RE.match(grant_id))
                or doc.get("above_bar") is not True
                or doc.get("side") not in ("request", "response")
                or doc.get("plane") not in PLANES
                or not isinstance(voided, list) or len(voided) > 100
                or any(not isinstance(rid, str) or not _REQ_RE.match(rid) for rid in voided)
                or ("template" in doc
                    and (not isinstance(doc["template"], str)
                         or not _REF_RE.match(doc["template"])))):
            raise SourceError("bad reflection fields")
        _parse_ts(doc.get("ts"))
        return doc
    if (not isinstance(doc.get("seat"), str) or not _SEAT_RE.match(doc["seat"])
            or not isinstance(doc.get("cred"), str) or not _REF_RE.match(doc["cred"])
            or not isinstance(doc.get("decision"), str)
            or type(doc.get("ttl_s")) is not int or not 0 < doc["ttl_s"] <= MAX_TTL_S
            or not isinstance(doc.get("reason"), str) or not doc["reason"]
            or len(doc["reason"]) > 200
            or ("quarantined" in doc and not isinstance(doc["quarantined"], bool))
            or ("tier" in doc and doc["tier"] not in _TIERS)
            or ("kind" in doc and (not isinstance(doc["kind"], str) or not _KIND_RE.match(doc["kind"])))):
        raise SourceError("bad notify fields")
    expected_decision = "ask" if event == "approval_pending" else "operator"
    if event != "grant_issued" and doc["decision"] != expected_decision:
        raise SourceError("bad notify decision")
    if event == "grant_issued" and not doc["decision"]:
        raise SourceError("bad notify decision")
    if "request_id" in doc and (not isinstance(doc["request_id"], str) or not _REQ_RE.match(doc["request_id"])):
        raise SourceError("bad request id")
    if "grant_id" in doc and (not isinstance(doc["grant_id"], str) or not _GRANT_RE.match(doc["grant_id"])):
        raise SourceError("bad grant id")
    _parse_ts(doc.get("ts"))
    return doc


def _read_entry(path: Path) -> Entry:
    try:
        lst = os.lstat(path)
        if not stat.S_ISREG(lst.st_mode) or lst.st_size > MAX_FILE_BYTES:
            raise SourceError(f"unsafe spool entry: {path.name}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            current = os.fstat(fd)
            if not stat.S_ISREG(current.st_mode) or current.st_size > MAX_FILE_BYTES:
                raise SourceError(f"unsafe spool entry: {path.name}")
            raw = os.read(fd, MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) != current.st_size:
            raise SourceError(f"raced spool entry: {path.name}")
        doc = _valid_doc(json.loads(raw.decode("utf-8")))
    except SourceError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise SourceError(f"unreadable spool entry {path.name}: {type(exc).__name__}") from None
    return Entry(path, current.st_dev, current.st_ino, doc)


def _filename_event(name: str) -> str | None:
    match = _EVENT_SUFFIX_RE.search(name)
    return match.group(1) if match else None


def _is_digest_name(name: str) -> bool:
    return _filename_event(name) == "grant_issued"


def _read_classified(path: Path, digest: bool) -> Entry:
    """Read one entry and require its content event to agree with its filename class."""
    entry = _read_entry(path)
    event = entry.doc["event"]
    suffix = _filename_event(path.name)
    if suffix != event or digest != (event == "grant_issued"):
        raise SourceError("filename and event disagree")
    return entry


def _read_paths(paths: list[Path], digest: bool) -> tuple[list[Entry], list[Rejection]]:
    entries, rejections = [], []
    for path in paths:
        try:
            lst = os.lstat(path)
            ident: tuple[int, int] | None = (lst.st_dev, lst.st_ino)
        except FileNotFoundError:
            continue
        except OSError:
            ident = None
        try:
            entries.append(_read_classified(path, digest))
        except SourceError as exc:
            rejections.append(Rejection(path, _safe(exc, 100), ident))
        except Exception as exc:  # noqa: BLE001 - nothing one record does may abort the cycle
            rejections.append(Rejection(path, f"read failed: {type(exc).__name__}", ident))
    return entries, rejections


def _read_entries(spool_dir: Path) -> tuple[list[Entry], list[Rejection], list[str], list[str]]:
    """Immediate-class entries, their rejections, their names, and the pending digest-class names.

    Digest-class (``*-grant_issued.json``) files are only listed here, never read: a digest backlog
    costs nothing on a fire that sends no digest, and cannot starve an urgent entry.  One bad
    entry never aborts."""
    # os.scandir raises on a missing, non-directory or unreadable spool; Path.glob swallows those
    # (Python 3.12), which would leave the relay silently blind.
    try:
        with os.scandir(spool_dir) as listing:
            paths = sorted(spool_dir / item.name for item in listing if item.name.endswith(".json"))
    except OSError as exc:
        raise SourceError(f"unreadable spool: {type(exc).__name__}: {exc}", "spool_unreadable") from None
    immediate = [path for path in paths if not _is_digest_name(path.name)][:MAX_FILES]
    digest_names = [path.name for path in paths if _is_digest_name(path.name)]
    entries, rejections = _read_paths(immediate, False)
    return entries, rejections, [path.name for path in immediate], digest_names


def _read_digest(spool_dir: Path, digest_names: list[str]) -> tuple[list[Entry], list[Rejection]]:
    return _read_paths([spool_dir / name for name in digest_names[:DIGEST_MAX_READ]], True)


def _safe(value: object, limit: int = 200) -> str:
    """Printable, valid-UTF-8 text for any input (lone surrogates become backslash escapes)."""
    text = str(value)[:limit].encode("utf-8", "backslashreplace").decode("utf-8")
    # Cc/Cf cover C0, DEL, C1 (U+0085, U+009B) and format characters (bidi overrides and isolates,
    # zero-width): none may reach the operator's Telegram client.
    clean = "".join("" if unicodedata.category(char) in ("Cc", "Cf") else char for char in text)
    return " ".join(clean.split())


def _delay(doc: dict, now: float) -> str:
    age = max(0, int(now - _parse_ts(doc["ts"])))
    return f" [DELAYED {age // 60}m]" if age >= DELAYED_S else ""


def _pending_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    rid = doc["request_id"]
    flag = ("quarantined: true (asked after a value-reflection hit; nothing is automatic until you decide)\n"
            if doc.get("quarantined") else "")
    if "tier" in doc or "kind" in doc:
        flag += f"tier: {doc.get('tier', 'unknown')} (kind: {doc.get('kind', 'unknown')})\n"
    return (
        f"CREDENTIAL APPROVAL NEEDED{_delay(doc, now)}\n"
        f"seat: {doc['seat']}\ncredential: {doc['cred']}\nTTL: {doc['ttl_s']}s\n"
        f"{flag}reason: {_safe(doc['reason'])}\nrequest: {rid}\n"
        f"OpenBao UI path: pantheon-credproxy-approvals/{rid} (set decision=approve or deny)"
    )


def _outcome_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    result = "granted" if doc["event"] == "approval_granted" else "denied"
    return (f"Credential approval {result}{_delay(doc, now)}\nseat: {doc['seat']}\n"
            f"credential: {doc['cred']}\nrequest: {doc['request_id']}\nreason: {_safe(doc['reason'])}")


def _grant_message(entry: Entry, now: float) -> str:
    """Keep a defensive non-auto grant individual once a due digest read encounters it."""
    doc = entry.doc
    return (f"Credential grant issued{_delay(doc, now)}\nseat: {doc['seat']}\n"
            f"credential: {doc['cred']}\ndecision: {_safe(doc['decision'], 40)}\n"
            f"grant: {doc['grant_id']}\nreason: {_safe(doc['reason'])}")


def _telegram_units(message: str) -> int:
    """Telegram's text bound is measured in UTF-16 code units, not Python code points."""
    return len(message.encode("utf-16-le", "surrogatepass")) // 2


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%m-%d %H:%MZ")


def _digest_message(entries: list[Entry], early: bool) -> str:
    """One terse message: a header, then one line per (seat, cred).  No per-grant lines, no reasons."""
    groups: dict[tuple[str, str], list[float]] = {}
    for entry in entries:
        key = (_safe(entry.doc["seat"], 64), _safe(entry.doc["cred"], 100))
        groups.setdefault(key, []).append(_parse_ts(entry.doc["ts"]))
    stamps = [t for times in groups.values() for t in times]
    header = (f"Credential proxy digest: {len(entries)} automatic grants, "
              f"{_stamp(min(stamps))} to {_stamp(max(stamps))}{' (early flush)' if early else ''}")
    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    lines = [f"{seat} {cred}: {len(times)}, {_stamp(min(times))} to {_stamp(max(times))}"
             for (seat, cred), times in ordered]

    def compose(shown: int) -> str:
        body = [header] + [f"- {line}" for line in lines[:shown]]
        if shown < len(lines):
            rest = sum(len(times) for _, times in ordered[shown:])
            body.append(f"(+{len(lines) - shown} more groups, {rest} grants)")
        return "\n".join(body)

    for shown in range(len(lines), -1, -1):
        message = compose(shown)
        if _telegram_units(message) <= MAX_MESSAGE_CHARS:
            return message
    return header[:MAX_MESSAGE_CHARS]


def _digest_reason(now: float, last_digest: float | None, pending: int, hour: int) -> str | None:
    """"daily", "early" or None: is a digest of the ``pending`` auto grants due at ``now``?"""
    if pending <= 0:
        return None
    day_start = now - now % 86400
    window = day_start + hour * 3600
    # Any successful digest earlier in this UTC day (including an early flush) closes this day's
    # daily window.  Reaching the early-flush bound again remains an independent trigger below.
    if now >= window and (last_digest is None or last_digest < day_start):
        return "daily"
    return "early" if pending >= DIGEST_FLUSH_BOUND else None


def _reflection_message(entry: Entry, now: float) -> str:
    doc = entry.doc
    grant = doc["grant_id"] or "none"
    voided = len(doc["voided_request_ids"])
    tmpl = f"\ntemplate: {doc['template']}" if doc.get("template") else ""
    return (
        f"CREDENTIAL VALUE REFLECTION{_delay(doc, now)}\n"
        f"seat: {doc['seat']}\ncredential: {doc['cred']}{tmpl}\n"
        f"plane/side: {doc['plane']}/{doc['side']}\ngrant: {grant}\n"
        f"voided pending requests: {voided}"
    )


def _audit_failures(path: Path, state: dict) -> tuple[list[dict], int, str | None, int, bool]:
    """(notify_failed rows, new offset, identity, malformed lines skipped, more to scan).

    One bounded chunk per fire.  A torn or malformed line is skipped and the offset advances,
    so no line can wedge the tail."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return [], state["audit_offset"], state["audit_identity"], 0, False
    except OSError as exc:
        raise SourceError(f"unreadable audit: {exc}", "audit_unreadable") from None
    try:
        if not stat.S_ISREG(lst.st_mode):
            raise SourceError("audit path is not regular", "audit_unreadable")
        identity = f"{lst.st_dev}:{lst.st_ino}"
        offset = state["audit_offset"] if state["audit_identity"] == identity else 0
        if offset > lst.st_size:
            offset = 0
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            raw = os.read(fd, MAX_AUDIT_SCAN)
        finally:
            os.close(fd)
    except SourceError:
        raise
    except OSError as exc:
        raise SourceError(f"unreadable audit: {exc}", "audit_unreadable") from None
    complete = raw.rfind(b"\n") + 1
    skipped = 0
    if complete == 0 and len(raw) >= MAX_AUDIT_SCAN:
        complete, skipped = len(raw), 1          # one line longer than the bound: skip it, never wedge
        lines: list[bytes] = []
    else:
        lines = raw[:complete].splitlines()
    failures = []
    for line in lines:
        try:
            doc = json.loads(line)
        except (UnicodeError, ValueError, RecursionError):
            skipped += 1
            continue
        if isinstance(doc, dict) and doc.get("event") == "notify_failed":
            failures.append(doc)
    return failures, offset + complete, identity, skipped, offset + complete < lst.st_size


def _rejection_message(rejections: list[Rejection]) -> str:
    lines = [f"CREDENTIAL NOTIFY RELAY: {len(rejections)} spool entries rejected and quarantined "
             f"(renamed *{REJECTED_SUFFIX} in the spool)"]
    for item in rejections[:MAX_LISTED]:
        lines.append(f"- {_safe(item.path.name, 80)}: {_safe(item.reason, 80)}")
    if len(rejections) > MAX_LISTED:
        lines.append(f"(+{len(rejections) - MAX_LISTED} more)")
    return "\n".join(lines)


def _deliveries(entries: list[Entry], failures: list[dict], audit_offset: int, skipped: int,
                now: float) -> tuple[list[Delivery], list[Rejection]]:
    """Render every record; a record that cannot be rendered is rejected, never fatal."""
    out: list[Delivery] = []
    rejects: list[Rejection] = []

    def render(entry: Entry, fn: Callable[[Entry, float], str]) -> None:
        try:
            out.append(Delivery(fn(entry, now), (entry,)))
        except Exception as exc:  # noqa: BLE001
            rejects.append(Rejection(entry.path, f"render failed: {type(exc).__name__}",
                                     (entry.device, entry.inode)))

    for entry in entries:
        if entry.doc["event"] == "value_reflected":
            render(entry, _reflection_message)
    for entry in entries:
        if entry.doc["event"] == "approval_pending":
            render(entry, _pending_message)
    for entry in entries:
        if entry.doc["event"] in ("approval_granted", "approval_denied"):
            render(entry, _outcome_message)
    for entry in entries:
        if entry.doc["event"] == "grant_issued":
            render(entry, _grant_message)
    skip_line = f"\naudit: {skipped} malformed line(s) skipped" if skipped else ""
    if failures:
        kinds = ", ".join(_safe(doc.get("reason", "unknown"), 40) for doc in failures[:20])
        more = f" (+{len(failures) - 20} more)" if len(failures) > 20 else ""
        out.insert(0, Delivery(f"CREDENTIAL NOTIFY SPOOL FAILURE\nfailed events: {kinds}{more}{skip_line}",
                               audit_offset=audit_offset))
    elif skipped:
        out.insert(0, Delivery(f"CREDENTIAL NOTIFY RELAY NOTICE{skip_line}", audit_offset=audit_offset))
    return out, rejects


def _consume(entry: Entry) -> None:
    try:
        current = os.lstat(entry.path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (entry.device, entry.inode):
        raise SourceError(f"spool entry changed before consume: {entry.path.name}", "consume_failed")
    entry.path.unlink()


def _quarantine(rej: Rejection) -> None:
    """Rename a rejected spool entry in place.

    Chosen over a move into the relay's state dir: the relay already needs rename/unlink rights on
    the 2770 notify-group spool to consume entries, a same-directory rename is atomic and never
    copies seat-adjacent bytes across filesystems, and the proxy owner can still see the evidence.
    Like _consume, it renames only the inode that was judged: an entry swapped since the read is
    left for the next fire to judge afresh (it may now be valid)."""
    path = rej.path
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SourceError(f"cannot quarantine {path.name}: {exc}", "quarantine_failed") from None
    if rej.ident is not None and (current.st_dev, current.st_ino) != rej.ident:
        return
    dest = path.with_name(path.name + REJECTED_SUFFIX)
    if os.path.lexists(dest):
        dest = path.with_name(f"{path.name}{REJECTED_SUFFIX}.{secrets.token_hex(3)}")
    try:
        os.rename(path, dest)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SourceError(f"cannot quarantine {path.name}: {exc}", "quarantine_failed") from None


def _episode(state: dict, state_path: Path, cond: str, message: str) -> int:
    """Escalate (exit 1) when a failure condition first appears; repeats log and exit 0.

    The markers live in the state file.  If a marker cannot be persisted (state dir unwritable)
    the relay cannot remember it escalated: that case is unrecoverable without an operator."""
    print(f"credential-notify-relay: {message}", file=sys.stderr)
    if cond in state["escalated"]:
        state["escalated"][cond] = 0
        return 0
    state["escalated"][cond] = 0
    try:
        _save_state(state_path, state)
    except OSError as exc:
        print(f"credential-notify-relay: cannot persist escalation marker: {exc}", file=sys.stderr)
    return 1


def _attach_notes(out: list[Delivery], notes: list[str]) -> list[Delivery]:
    """Notes ride the first message of the batch when they fit, else go as their own message."""
    if not out or not notes:
        return out
    block = "\n".join(f"relay: {_safe(note, 160)}" for note in notes)
    first = out[0]
    joined = f"{first.message}\n\n{block}"
    if _telegram_units(joined) <= MAX_MESSAGE_CHARS:
        return [replace(first, message=joined, notes_delivered=True)] + out[1:]
    return [Delivery(f"CREDENTIAL NOTIFY RELAY NOTICE\n{block}", notes_delivered=True)] + out


def _finish(state: dict, persist: Callable[[], None], problems: dict[str, str]) -> int:
    """Settle the per-condition markers for a cycle that ended without a send transition.

    A condition escalates when it first appears (exit 1).  It is forgotten only after CLEAR_AFTER
    consecutive clean cycles, so two faults that alternate escalate once each, not on every flip."""
    marks = state["escalated"]
    prior = dict(marks)
    for message in problems.values():
        print(f"credential-notify-relay: {message}", file=sys.stderr)
    for cond in list(marks):
        if cond == "send_suppressed":            # cleared only by a successful send
            continue
        if cond in problems:
            marks[cond] = 0
        else:
            marks[cond] += 1
            if marks[cond] >= CLEAR_AFTER:
                del marks[cond]
    new = []
    if not state["suppressed"]:                  # inside a suppression episode problems only log
        new = [cond for cond in problems if cond not in marks]
        for cond in new:
            marks[cond] = 0
    try:
        persist()
    except OSError:
        state["escalated"] = prior               # keep the markers so a repeat write failure stays quiet
        raise
    return 1 if new else 0


def _cycle(*, spool_dir: Path, audit_path: Path, state_path: Path, send: Callable[[str], bool],
           now: float, state: dict, writable: bool = True, digest_hour: int | None = None) -> int:
    def persist() -> None:
        if writable:
            _save_state(state_path, state)

    problems: dict[str, str] = {}
    entries: list[Entry] = []
    rejections: list[Rejection] = []
    names: list[str] = []
    digest_names: list[str] = []
    digest_entries: list[Entry] = []
    reason: str | None = None
    try:
        entries, rejections, names, digest_names = _read_entries(spool_dir)
        reason = _digest_reason(now, state["last_digest"], len(digest_names),
                                DIGEST_HOUR_UTC if digest_hour is None else digest_hour)
        if reason:
            digest_candidates, digest_rejects = _read_digest(spool_dir, digest_names)
            digest_entries = [entry for entry in digest_candidates if entry.doc["decision"] == "auto"]
            entries += [entry for entry in digest_candidates if entry.doc["decision"] != "auto"]
            rejections += digest_rejects
    except SourceError as exc:
        problems[exc.cond] = str(exc)
    failures: list[dict] = []
    audit_offset, audit_identity, skipped = state["audit_offset"], state["audit_identity"], 0
    if writable:
        # With an unwritable state the offset cannot advance, so an audit alert would repeat on every
        # fire: audit-derived notices wait until the state can be written again.
        try:
            failures, audit_offset, audit_identity, skipped, _more = _audit_failures(audit_path, state)
        except SourceError as exc:
            problems.setdefault(exc.cond, str(exc))
    stuck = set(state["stuck_rejected"]) & (set(names) | set(digest_names))
    state["stuck_rejected"] = sorted(stuck)
    rejections = [item for item in rejections if item.path.name not in stuck]
    deliveries, render_rejects = _deliveries(entries, failures, audit_offset, skipped, now)
    rejections += [item for item in render_rejects if item.path.name not in stuck]
    if digest_entries:
        deliveries.append(Delivery(_digest_message(digest_entries, reason == "early"),
                                   tuple(digest_entries), is_digest=True))
    notes = list(state["notes"]) if writable else []
    if state["suppressed"]:
        if not deliveries and not rejections:
            # Nothing is left to send, so the condition that suppressed the relay is moot.
            state["escalated"].pop("send_suppressed", None)
            state.update(suppressed=False, consecutive_failures=0, suppressed_at=None,
                         suppressed_seen=[], audit_offset=audit_offset, audit_identity=audit_identity)
            return _finish(state, persist, _with_stuck(problems, stuck))
        fresh = bool(set(names) - set(state["suppressed_seen"]))
        fresh_audit = bool(failures) and audit_offset > state["suppressed_audit_end"]
        due = now - (state["last_attempt"] or 0) >= REPROBE_S
        if not (fresh or fresh_audit or due):
            return _finish(state, persist, _with_stuck(problems, stuck))
        minutes = int(max(0, now - (state["suppressed_at"] or now)) // 60)
        if os.access(spool_dir, os.W_OK | os.X_OK):
            notes.append(f"relay recovered after {minutes} min suppressed")
        else:   # the consume (unlink) will fail, so this re-probe cannot end the episode
            notes.append("send path recovered; entry consume failed, still suppressed")
        # Every attempt, successful or not, resets the freshness baseline: only entries that arrive
        # AFTER this attempt, or the hourly clock, can trigger the next one.
        state.update(last_attempt=now, suppressed_seen=list(names)[:MAX_FILES],
                     suppressed_audit_end=audit_offset)
    out = list(deliveries)
    if rejections:
        out.insert(0, Delivery(_rejection_message(rejections), rejected=tuple(rejections)))
    out = _attach_notes(out, notes)
    if not out:
        state.update(consecutive_failures=0, audit_offset=audit_offset, audit_identity=audit_identity)
        return _finish(state, persist, _with_stuck(problems, stuck))
    for delivery in out:
        try:
            effective = bool(send(_safe_message(delivery.message)))
        except Exception as exc:  # noqa: BLE001
            print(f"credential-notify-relay: send failed: {type(exc).__name__}", file=sys.stderr)
            effective = False
        if not effective:
            state["last_attempt"] = now
            state["consecutive_failures"] += 1
            if state["suppressed"]:              # a failed re-probe: same episode, no new escalation
                persist()
                return 0
            transition = state["consecutive_failures"] >= FAILURE_BOUND
            if transition:
                _enter_suppressed(state, now, names, audit_offset)
            persist()
            return 1 if transition else 0
        try:
            for entry in delivery.entries:
                _consume(entry)
        except (OSError, SourceError) as exc:
            print(f"credential-notify-relay: post-send consume failed: {exc}", file=sys.stderr)
            if state["suppressed"]:
                # Sent but not consumed during a re-probe: stay suppressed and send nothing more this
                # fire, so a stuck entry costs at most one duplicate per re-probe interval.
                persist()
                return 0
            _enter_suppressed(state, now, names, audit_offset)
            persist()
            return 1
        if delivery.is_digest:
            # A sent-but-unconsumed digest must remain retryable.  Mark its window complete only
            # after every source inode is consumed successfully.
            state["last_digest"] = now
        for rej in delivery.rejected:
            try:
                _quarantine(rej)
            except SourceError as exc:
                # Cannot rename it: remember the name so it is reported once, never re-sent, and
                # keep delivering the rest.
                stuck.add(rej.path.name)
                state["stuck_rejected"] = sorted(stuck)
                problems["quarantine_stuck"] = str(exc)
        if state["suppressed"]:                  # first success after suppression: the episode is over
            state["escalated"].pop("send_suppressed", None)
            state.update(suppressed=False, suppressed_at=None, suppressed_seen=[])
        if delivery.audit_offset is not None:
            state["audit_offset"] = delivery.audit_offset
            state["audit_identity"] = audit_identity
        if delivery.notes_delivered:
            state["notes"] = []
        state["consecutive_failures"] = 0
        persist()
    state.update(consecutive_failures=0, audit_offset=audit_offset, audit_identity=audit_identity)
    if writable:
        state["notes"] = []
    return _finish(state, persist, _with_stuck(problems, stuck))


def _with_stuck(problems: dict[str, str], stuck: set[str]) -> dict[str, str]:
    if stuck:
        problems.setdefault("quarantine_stuck",
                            f"{len(stuck)} rejected spool entries cannot be quarantined")
    return problems


def _enter_suppressed(state: dict, now: float, names: list[str], audit_end: int) -> None:
    state["escalated"]["send_suppressed"] = 0
    state.update(suppressed=True, suppressed_at=now, last_attempt=now,
                 consecutive_failures=max(state["consecutive_failures"], FAILURE_BOUND),
                 suppressed_seen=list(names)[:MAX_FILES], suppressed_audit_end=audit_end)


def _safe_message(message: str) -> str:
    return message.encode("utf-8", "backslashreplace").decode("utf-8")


def _run_cycle(*, spool_dir: Path, audit_path: Path, state_path: Path,
               send: Callable[[str], bool], now: float, digest_hour: int | None = None) -> int:
    state: dict | None = None
    try:
        try:
            state = _load_state(state_path)
        except SourceError as exc:
            aside = state_path.with_name(f"{state_path.name}.corrupt-{int(now)}")
            os.replace(state_path, aside)
            state = _fresh_state(audit_path)
            state["notes"].append(f"state was corrupt and moved aside to {aside.name}")
            return _episode(state, state_path, "state_corrupt",
                            f"{exc}; state reset, audit tail from offset {state['audit_offset']}")
        if state is None:
            state = _fresh_state(audit_path)
        write_error: OSError | None = None
        try:                                     # probe: can this fire remember anything at all?
            _save_state(state_path, state)
        except OSError as exc:
            write_error = exc
        rc = _cycle(spool_dir=spool_dir, audit_path=audit_path, state_path=state_path,
                    send=send, now=now, state=state, writable=write_error is None,
                    digest_hour=digest_hour)
        if write_error is not None:
            # No marker can persist, so the relay cannot remember it escalated: it keeps exiting 1
            # every fire.  That is the operator-staring case.  It sends no state-write Telegram
            # (audit-derived notices are held), and valid spool entries still go out once each.
            print(f"credential-notify-relay: state write failed: {write_error}", file=sys.stderr)
            return 1
        return rc
    except OSError as exc:
        if state is None:
            print(f"credential-notify-relay: state unavailable: {exc}", file=sys.stderr)
            return 1
        return _episode(state, state_path, "state_write", f"state write failed: {exc}")


def run_once(*, spool_dir: Path, audit_path: Path, state_path: Path,
             send: Callable[[str], bool], now: float, digest_hour: int | None = None) -> int:
    """Run one serialized cycle with bounded content reads but unbounded directory enumeration/sort."""
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = state_path.with_name(f".{state_path.name}.lock")
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600)
    except OSError as exc:
        try:
            state = _load_state(state_path)
        except (OSError, SourceError):
            state = None
        if state is None:        # nowhere to hold a marker: unrecoverable without an operator
            print(f"credential-notify-relay: lock unavailable: {exc}", file=sys.stderr)
            return 1
        return _episode(state, state_path, "lock_unavailable", f"lock unavailable: {exc}")
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        return _run_cycle(spool_dir=spool_dir, audit_path=audit_path, state_path=state_path,
                          send=send, now=now, digest_hour=digest_hour)
    finally:
        os.close(lock_fd)


def _send_production(message: str) -> bool:
    try:
        from tools import usage_monitor
    except ImportError:  # direct `python3 tools/credential_notify_relay.py`
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import usage_monitor  # type: ignore[no-redef]
    return bool(usage_monitor.send_telegram(message, "credential-proxy"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deliver", action="store_true", help="perform brokered Telegram delivery")
    parser.add_argument("--spool-dir", type=Path, default=DEFAULT_SPOOL)
    parser.add_argument("--audit-path", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--digest-hour", type=int, choices=range(24), default=None, metavar="0-23",
                        help=f"UTC hour of the daily auto-grant digest (default {DIGEST_HOUR_UTC})")
    args = parser.parse_args(argv)
    if not args.deliver:
        print("credential-notify-relay: refusing unflagged run; pass --deliver", file=sys.stderr)
        return 64
    return run_once(spool_dir=args.spool_dir, audit_path=args.audit_path, state_path=args.state_path,
                    send=_send_production, now=datetime.now(timezone.utc).timestamp(),
                    digest_hour=args.digest_hour)


if __name__ == "__main__":
    raise SystemExit(main())
