#!/usr/bin/env python3
"""Bounded verification-mail extraction for the ORG-107 credential proxy.

The caller selects only a hand-curated pending acquisition.  This module reads a
small, recent IMAP window and returns one link or numeric code; it never returns
message text, headers, or the mailbox credential.
"""

from __future__ import annotations

import datetime as dt
import email.policy
import html
import imaplib
import os
import re
import ssl
import stat
import time
import unicodedata
from dataclasses import dataclass
from email import message_from_bytes
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlsplit

# IMAP client surface checked 2026-11-25 against the Python 3.12 stdlib API:
# https://docs.python.org/3.12/library/imaplib.html
# Command and response shapes follow the primary IMAP4rev1 specification:
# https://www.rfc-editor.org/rfc/rfc3501.html

MAX_REGISTER_BYTES = 64 * 1024
MAX_MESSAGE_BYTES = 256 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_CANDIDATES = 24
MAX_TEXT_BYTES = 128 * 1024
MAX_ARTIFACT_BYTES = 2048
LOOKBACK_DAYS = 3

REGISTER_COLUMNS = (
    "Acquisition", "Service", "Address / handle", "Expected sender domain", "Artifact kind", "Purpose",
    "Seat", "Session", "Created", "Paid?", "Secret location", "Status",
)
_ACQUISITION_RE = re.compile(r"^acq_[a-z0-9][a-z0-9_-]{2,63}$")
_SEAT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_ADDRESS_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}@example\.org$")
_LOCAL_ATOM = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LOCAL_PART_RE = re.compile(rf"^{_LOCAL_ATOM}(?:\.{_LOCAL_ATOM})*$", re.IGNORECASE)
_DATE_RE = re.compile(r"^20[0-9]{2}-[01][0-9]-[0-3][0-9]$")
_CRED_RE = re.compile(r"^cred:[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9_/-]{0,127}$")
_URL_RE = re.compile(r"https?://[^\s<>\"']{1,2048}", re.IGNORECASE)
_CODE_RE = re.compile(r"(?<![0-9])([0-9]{6,8})(?![0-9])")
_INSTRUCTION_RE = re.compile(
    r"\b(?:ignore\s+(?:all\s+)?(?:previous|prior|system)\s+instructions?|system\s+prompt|"
    r"(?:run|execute)\s+(?:this\s+)?(?:command|script)|open\s+(?:the\s+)?attachment|"
    r"(?:send|paste|forward|upload)\b.{0,48}\b(?:password|credential|secret|token))\b",
    re.IGNORECASE | re.DOTALL,
)
_HOST_RE = re.compile(r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE\s+([0-9]{1,12})\b", re.IGNORECASE)


class PolicyError(Exception):
    """A root-owned register or mailbox configuration is invalid."""


class ReadError(Exception):
    """A fixed, content-free mailbox refusal reason."""


@dataclass(frozen=True)
class PendingAcquisition:
    acquisition: str
    service: str
    address: str
    sender_domain: str
    artifact_kind: str
    purpose: str
    seat: str
    session: str
    created: str
    paid: str
    secret_location: str
    status: str


@dataclass(frozen=True)
class Artifact:
    kind: str
    value: str


class Register:
    def __init__(self, path: Path):
        self._path = path

    def pending(self, acquisition: str, seat: str) -> Optional[PendingAcquisition]:
        rows = _parse_register(self._path)
        row = rows.get(acquisition) if isinstance(acquisition, str) else None
        return row if row is not None and row.status == "pending" and row.seat == seat else None


def _read_file(path: Path, limit: int) -> bytes:
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise PolicyError("cannot open register") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise PolicyError("register is not a regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PolicyError("register is too large")
    return data


def _cells(line: str) -> list[str]:
    if not line.startswith("|") or not line.endswith("|"):
        raise PolicyError("bad register table")
    return [cell.strip() for cell in line[1:-1].split("|")]


def _safe_text(value: str, *, limit: int = 200) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= limit and value == value.strip()
            and "|" not in value and "\n" not in value and "\r" not in value
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value))


def _validate_row(cells: list[str]) -> PendingAcquisition:
    if len(cells) != len(REGISTER_COLUMNS):
        raise PolicyError("bad register row width")
    row = PendingAcquisition(*cells)
    if not _ACQUISITION_RE.fullmatch(row.acquisition):
        raise PolicyError("bad acquisition")
    if not _safe_text(row.service, limit=100) or not _safe_text(row.purpose):
        raise PolicyError("bad register text")
    if not _ADDRESS_RE.fullmatch(row.address):
        raise PolicyError("bad registered address")
    if not _DOMAIN_RE.fullmatch(row.sender_domain):
        raise PolicyError("bad sender domain")
    if row.artifact_kind not in ("link", "code"):
        raise PolicyError("bad artifact kind")
    if not _SEAT_RE.fullmatch(row.seat) or not _SESSION_RE.fullmatch(row.session):
        raise PolicyError("bad owner")
    try:
        valid_date = _DATE_RE.fullmatch(row.created) is not None and dt.date.fromisoformat(row.created)
    except ValueError:
        valid_date = False
    if not valid_date or row.paid not in ("yes", "no"):
        raise PolicyError("bad acquisition metadata")
    if not _CRED_RE.fullmatch(row.secret_location):
        raise PolicyError("bad secret location")
    if row.status not in ("pending", "active", "closed"):
        raise PolicyError("bad status")
    return row


def _parse_register(path: Path) -> dict[str, PendingAcquisition]:
    try:
        text = _read_file(path, MAX_REGISTER_BYTES).decode("utf-8")
    except UnicodeDecodeError:
        raise PolicyError("register is not UTF-8") from None
    lines = text.splitlines()
    wanted = "| " + " | ".join(REGISTER_COLUMNS) + " |"
    if lines.count(wanted) != 1:
        raise PolicyError("register has no canonical table") from None
    index = lines.index(wanted)
    if index + 1 >= len(lines) or _cells(lines[index + 1]) != ["---"] * len(REGISTER_COLUMNS):
        raise PolicyError("register has no canonical separator")
    rows: dict[str, PendingAcquisition] = {}
    services: set[str] = set()
    addresses: set[str] = set()
    for line in lines[index + 2:]:
        if not line.strip():
            break
        row = _validate_row(_cells(line))
        if row.acquisition in rows or row.service.casefold() in services or row.address in addresses:
            raise PolicyError("duplicate acquisition identity")
        rows[row.acquisition] = row
        services.add(row.service.casefold())
        addresses.add(row.address)
    return rows


def load_register(path: Path | str) -> Register:
    source = Path(path)
    _parse_register(source)  # fail the service build closed, then revalidate on every authorization use
    return Register(source)


def draft_register_row(**fields: str) -> str:
    """Return one validated Markdown row.  The hand-curated register is never written here."""
    names = ("acquisition", "service", "address", "sender_domain", "artifact_kind", "purpose", "seat",
             "session", "created", "paid", "secret_location")
    if set(fields) != set(names):
        raise PolicyError("wrong draft fields")
    row = _validate_row([*(fields[name] for name in names), "pending"])
    return "| " + " | ".join(row.__dict__.values()) + " |\n"


def _literal(data) -> bytes:
    literals = [item[1] for item in data or () if isinstance(item, tuple) and len(item) >= 2
                and isinstance(item[1], bytes)]
    if len(literals) != 1:
        raise ReadError("imap_failure")
    return literals[0]


def _metadata(data) -> bytes:
    return b" ".join(item[0] for item in data or () if isinstance(item, tuple) and item
                     and isinstance(item[0], bytes))


def _addresses(message, name: str) -> list[str]:
    return [address.lower() for _, address in getaddresses(message.get_all(name, [])) if address]


def _header_matches(raw: bytes, pending: PendingAcquisition) -> bool:
    try:
        msg = message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        return False
    recipients = _addresses(msg, "to")
    senders = _addresses(msg, "from")
    local, separator, domain = senders[0].rpartition("@") if len(senders) == 1 else ("", "", "")
    matches = (pending.address in recipients and separator == "@" and len(local) <= 64
               and _LOCAL_PART_RE.fullmatch(local) is not None
               and domain == pending.sender_domain)
    if matches and msg.defects:
        raise ReadError("malformed_message")
    return matches


def _body_text(raw: bytes) -> str:
    try:
        msg = message_from_bytes(raw, policy=email.policy.default)
        parts = list(msg.walk()) if msg.is_multipart() else [msg]
        if any(part.defects for part in parts):
            raise ReadError("malformed_message")
        texts = []
        total = 0
        for part in parts:
            if part.get_content_maintype() != "text" or part.get_content_disposition() == "attachment":
                continue
            value = part.get_content()
            if not isinstance(value, str):
                continue
            size = len(value.encode("utf-8"))
            total += size
            if total > MAX_TEXT_BYTES:
                raise ReadError("message_too_large")
            texts.append(value)
        return "\n".join(texts)
    except ReadError:
        raise
    except Exception:
        raise ReadError("malformed_message") from None


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def canonical_text(text: str) -> str:
    """Shared hardening (T-7512): Unicode NFKC, then drop every format control (Cf: bidi overrides, zero-width)."""
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Cf")


_unicode_canonical = canonical_text


def instruction_shaped(text: str) -> bool:
    """True when any canonical view of `text` carries an instruction-shaped phrase (T-6594 views, T-7512 reuse)."""
    try:
        return any(_INSTRUCTION_RE.search(view) for view in _instruction_views(text))
    except ReadError:
        return True


def _instruction_views(text: str) -> tuple[str, str, str]:
    canonical = _unicode_canonical(html.unescape(text))
    for _ in range(8):
        decoded = _unicode_canonical(html.unescape(unquote(canonical)))
        if decoded == canonical:
            break
        canonical = decoded
    else:
        raise ReadError("untrusted_instructions")
    try:
        parser = _VisibleText()
        parser.feed(canonical)
        parser.close()
    except Exception:
        raise ReadError("untrusted_instructions") from None
    return canonical, "".join(parser.parts), " ".join(parser.parts)


def _extract(text: str, pending: PendingAcquisition) -> Optional[Artifact]:
    if any(_INSTRUCTION_RE.search(view) for view in _instruction_views(text)):
        raise ReadError("untrusted_instructions")
    if pending.artifact_kind == "code":
        codes = sorted(set(_CODE_RE.findall(text)))
        if len(codes) > 1:
            raise ReadError("ambiguous_artifact")
        return Artifact("code", codes[0]) if len(codes) == 1 else None
    links = set()
    for match in _URL_RE.findall(html.unescape(text)):
        candidate = match.rstrip(".,);]")
        try:
            parsed = urlsplit(candidate)
            port = parsed.port
        except ValueError:
            continue
        if (parsed.scheme == "https" and parsed.hostname == pending.sender_domain and parsed.username is None
                and parsed.password is None and port in (None, 443)
                and len(candidate.encode("utf-8")) <= MAX_ARTIFACT_BYTES):
            links.add(candidate)
    if len(links) > 1:
        raise ReadError("ambiguous_artifact")
    return Artifact("link", next(iter(links))) if len(links) == 1 else None


def validate_imap_endpoint(host, port, username, timeout_s, max_message_bytes) -> None:
    if (not isinstance(host, str) or not _HOST_RE.fullmatch(host) or port != 993
            or not isinstance(username, str) or not _ADDRESS_RE.fullmatch(username)
            or not isinstance(timeout_s, (int, float)) or not 1 <= timeout_s <= 30
            or not isinstance(max_message_bytes, int) or not 1024 <= max_message_bytes <= MAX_MESSAGE_BYTES):
        raise PolicyError("bad verification mailbox configuration")


def imap_ok(result) -> list:
    if not isinstance(result, tuple) or len(result) != 2 or result[0] != "OK":
        raise ReadError("imap_failure")
    return result[1]


class ImapSession:
    """Shared IMAP hardening (T-6594, reused by T-7512): implicit TLS >= 1.2 on 993, one overall deadline over
    every command, INBOX selected READ-ONLY (EXAMINE), and logout-or-shutdown on exit. Any non-ReadError
    exception inside the block becomes the fixed `imap_failure`; server text never escapes."""

    def __init__(self, host: str, port: int, username: str, password: str, *, timeout_s: float,
                 factory: Callable, context: ssl.SSLContext):
        self._args = (host, port)
        self._username, self._password = username, password
        self._timeout_s, self._factory, self._context = timeout_s, factory, context
        self.client = None
        self._deadline = None
        self.select_data: list = []

    def call(self, fn, *args, **kwargs):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise ReadError("imap_failure")
        sock = getattr(self.client, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        return fn(*args, **kwargs)

    def uid(self, *args):
        return imap_ok(self.call(self.client.uid, *args))

    def __enter__(self) -> "ImapSession":
        try:
            host, port = self._args
            self.client = self._factory(host, port, ssl_context=self._context, timeout=self._timeout_s)
            self._deadline = time.monotonic() + self._timeout_s
            imap_ok(self.call(self.client.login, self._username, self._password))
            self.select_data = imap_ok(self.call(self.client.select, "INBOX", readonly=True))
            return self
        except BaseException as exc:
            try:
                self.__exit__(None, None, None)       # close only; the conversion happens here
            finally:
                if isinstance(exc, ReadError) or not isinstance(exc, Exception):
                    raise
            raise ReadError("imap_failure") from None

    def __exit__(self, exc_type, exc, tb):
        client, self.client = self.client, None
        if client is not None:
            try:
                remaining = 0.0 if self._deadline is None else self._deadline - time.monotonic()
                sock = getattr(client, "sock", None)
                if remaining > 0:
                    if sock is not None:
                        sock.settimeout(remaining)
                    client.logout()
                else:
                    shutdown = getattr(client, "shutdown", None)
                    if callable(shutdown):
                        shutdown()
            except Exception:
                pass
        if exc_type is not None and issubclass(exc_type, Exception) and not issubclass(exc_type, ReadError):
            raise ReadError("imap_failure") from None
        return False


class VerificationMailbox:
    def __init__(self, host: str, port: int, username: str, *, timeout_s: float = 10.0,
                 max_message_bytes: int = MAX_MESSAGE_BYTES, imap_factory: Optional[Callable] = None,
                 ssl_context: Optional[ssl.SSLContext] = None):
        validate_imap_endpoint(host, port, username, timeout_s, max_message_bytes)
        self.host, self.port, self.username = host.lower(), port, username.lower()
        self.timeout_s, self.max_message_bytes = float(timeout_s), max_message_bytes
        self._factory = imap_factory or imaplib.IMAP4_SSL
        self._context = ssl_context or ssl.create_default_context()
        self._context.minimum_version = ssl.TLSVersion.TLSv1_2

    _ok = staticmethod(imap_ok)

    def read(self, pending: PendingAcquisition, password: str) -> Artifact:
        with ImapSession(self.host, self.port, self.username, password, timeout_s=self.timeout_s,
                         factory=self._factory, context=self._context) as session:
            since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
            search = session.uid("search", None, "SINCE", since)
            if len(search) != 1 or not isinstance(search[0], bytes):
                raise ReadError("imap_failure")
            uids = search[0].split()
            if len(uids) > MAX_CANDIDATES:
                uids = uids[-MAX_CANDIDATES:]
            header_query = "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (TO FROM SUBJECT MIME-VERSION CONTENT-TYPE)])"
            for uid in reversed(uids):
                if not uid.isdigit():
                    raise ReadError("imap_failure")
                header_result = session.uid("fetch", uid.decode("ascii"), header_query)
                header = _literal(header_result)
                if len(header) > MAX_HEADER_BYTES:
                    raise ReadError("message_too_large")
                if not _header_matches(header, pending):
                    continue
                match = _SIZE_RE.search(_metadata(header_result))
                if match is None:
                    raise ReadError("imap_failure")
                size = int(match.group(1))
                if size > self.max_message_bytes:
                    raise ReadError("message_too_large")
                full = _literal(session.uid("fetch", uid.decode("ascii"), "(BODY.PEEK[])"))
                if len(full) != size or len(full) > self.max_message_bytes:
                    raise ReadError("message_too_large")
                artifact = _extract(_body_text(full), pending)
                if artifact is not None:
                    return artifact
            raise ReadError("not_found")
