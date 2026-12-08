#!/usr/bin/env python3
"""tools/credential_proxy.py - ORG-107 B2 injecting credential proxy (T-6402).

A seat names a credential (`cred:<service>/<purpose>`) and sends its HTTP call to a
local unix socket. The proxy learns who is calling from the kernel (SO_PEERCRED),
checks the seat holds a live lease for that credential and that the destination is on
the credential's allowlist, fetches the value from OpenBao, injects it, makes the
HTTPS call itself, and returns the response with authentication headers stripped. If
the request or response reflects any protected form of the value, the proxy refuses
the call with ``403 value_reflected`` and revokes the seat's grants on that credential
instead of redacting in place. The seat never holds the value.

Design (authoritative): notes/2026-11-10-org-107-b2-proxy-design.md.
Decision record: architecture/adr/ORG-107-fleet-secrets-manager.md section 3-4.
Threat model: architecture/adr/ORG-105-threat-model.md.

Stdlib only. The credential value is held in memory for the duration of one request
(and a 30 s cache in BaoStore). It never reaches disk, environment, argv, logs or
exception text; every upstream/store exception is mapped to a fixed error code.
"""
from __future__ import annotations

import argparse
import base64
import http
import hashlib
import http.client
import importlib
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import socket
import socketserver
import ssl
import stat
import struct
import sys
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("credential_proxy")


def _b3(name: str):
    """Import a B3 module so it shares THIS module's classes: as tools.<name> when this file is part of the
    tools package, else as a sibling next to a script run (the /opt install), where this module is
    registered as `credential_proxy` so the sibling's import finds the same module object."""
    if __package__:
        return importlib.import_module(f"{__package__}.{name}")
    sys.modules.setdefault("credential_proxy", sys.modules[__name__])
    here = os.path.dirname(os.path.realpath(__file__))
    if here not in sys.path:             # `python3 -I` puts neither the script dir nor the cwd on sys.path;
        sys.path.append(here)            # appended, so a same-named module earlier on the path can't shadow it
    return importlib.import_module(name)

def _recipes_mod():
    return _b3("credential_acquisition_recipes")


def _verification_mod():
    return _b3("credential_verification_mailbox")


def _mailbox_mod():
    return _b3("credential_mailbox")


# --------------------------------------------------------------------------- constants

SCHEMA_CREDS = "pantheon-credproxy-credentials/v1"
TIERS = ("reserved", "agent-managed")     # ORG-107 A-1: the declared OpenBao prefix of a credential
SCHEMA_SEATS = "pantheon-credproxy-seats/v1"
SCHEMA_AUDIT = "pantheon-credproxy-audit/v1"
SCHEMA_NOTIFY = "pantheon-credproxy-notify/v1"
SCHEMA_STATE = "pantheon-credproxy-state/v1"
SCHEMA_ACQUISITION_MARKER = "pantheon-credproxy-acquisition-marker/v1"
SCHEMA_ACQUISITION_STATE = "pantheon-credproxy-acquisition-state/v1"

CONTROL_HOST = "credproxy.invalid"
ASSETS = ("money_credentials", "outward_identity", "home", "private_data", "integrity", "uptime")
LEVELS = ("none", "bounded", "unbounded")
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")

MAX_BODY = 8 * 1024 * 1024
MAX_CONTROL_BODY = 8 * 1024
MAX_ACQUISITION_BODY = 64 * 1024
MAX_ACQUISITION_VALUE = 32 * 1024
MAX_FETCH_RESPONSE = 256 * 1024          # T-6593: a recipe response is a small JSON document
MAX_RUN_BODY = 96 * 1024 * 1024          # POST /v1/runs only: a 64 MiB bundle in base64
RUNS_PER_SEAT = 2
MAX_RESPONSE = 16 * 1024 * 1024
MAX_REQUEST_LINE = 8192
MAX_HEADER_LINE = 8192
MAX_HEADERS = 100
MAX_HEAD = 64 * 1024
MAX_CONFIG_BYTES = 1024 * 1024
MIN_CREDENTIAL_VALUE_BYTES = 12          # reflection guard windows must not collapse below 12 bytes
MAX_CONNECTIONS = 128                    # below TasksMax=256, leaving room for proxy/template workers
MAX_CONNECTIONS_PER_UID = 32             # one seat cannot consume the global worker budget
MAX_STATE_BYTES = 16 * 1024 * 1024
REQUEST_DEADLINE_S = 30.0
RECV_TIMEOUT_S = 10.0

DEFAULT_TTL_S = 3600
AUTO_CAP_S = 8 * 3600
ASK_CAP_S = 72 * 3600
REQUEST_TTL_S = 24 * 3600
GRANT_RATE_PER_HOUR = 10
INFLIGHT_PER_SEAT = 16
VALUE_CACHE_S = 30.0
TOKEN_RENEW_MARGIN_S = 300.0
REAPER_INTERVAL_S = 30.0
ENDED_RETENTION_S = 3600.0
FINISHED_REQUEST_RETENTION_S = 7 * 24 * 3600.0

DEFAULT_PROXY_SOCKET = "/run/pantheon-credential-proxy/proxy.sock"
DEFAULT_RUNNER_SOCKET = "/run/pantheon-credential-template-control/runner.sock"
TELEGRAM_API_HOST = "api.telegram.org"
TELEGRAM_API_PORT = 443
TELEGRAM_OPERATION = "sendMessage"
TELEGRAM_CONTROL_PATH = "/v1/telegram/sendMessage"
TELEGRAM_AUDIT_PATH = "/sendMessage"
MAX_TELEGRAM_BODY = 64 * 1024
# T-7004: the one fixed GitHub admin operation (create a PRIVATE repo for the authenticated user)
GITHUB_API_HOST = "api.github.com"
GITHUB_API_PORT = 443
GITHUB_OPERATION = "createPrivateRepo"
GITHUB_CONTROL_PATH = "/v1/github/repos"
GITHUB_AUDIT_PATH = "/user/repos"
GITHUB_KIND = "github-create-private-repo"
FETCH_CONTROL_PATH = "/v1/acquisitions/fetch"     # T-6593: A-2 write-without-return acquisition
ACQUISITION_AUTH_KIND = "acquisition-http-header"
VERIFICATION_OPERATION = "readVerification"
VERIFICATION_CONTROL_PATH = "/v1/verifications/read"
VERIFICATION_KIND = "verification-mailbox"
# T-7512: a mailbox credential with per-operation seat sets (readVerification, readInbox, send)
MAILBOX_KIND = "mailbox"
# T-7897 N1: every credential kind the loader accepts; the relay contract test reads this list.
CREDENTIAL_KINDS = ("http-header", ACQUISITION_AUTH_KIND, "ssh-private-key", "telegram-send-message",
                    GITHUB_KIND, VERIFICATION_KIND, MAILBOX_KIND)
# T-7897: the one StoreError text that means "this version does not exist". Superseded-key retirement skips a
# record only on this text and refuses on any other store failure, so both stores raise exactly this.
STORE_NO_SUCH_VERSION = "no such version"
MAIL_INBOX_OPERATION = "readInbox"
MAIL_SEND_OPERATION = "send"
MAIL_INBOX_CONTROL_PATH = "/v1/mail/inbox"
MAIL_SEND_CONTROL_PATH = "/v1/mail/send"
MAIL_SEND_DAILY_CAP_MAX = 20             # a code ceiling: config can lower the per-recipient cap, never raise it
MAIL_SEND_WINDOW_S = 24 * 3600.0         # rolling window
MAX_MAIL_SEND_BODY = 256 * 1024          # 32 KiB of text can JSON-escape to ~6x
SCHEMA_MAIL_SENDS = "pantheon-credproxy-mail-sends/v1"
# Operations routed by the kernel-derived seat alone; they need one credential per (operation, seat).
SEAT_ROUTED_OPERATIONS = frozenset({TELEGRAM_OPERATION, GITHUB_OPERATION, VERIFICATION_OPERATION})
_MAIL_ADDRESS_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,63}@example\.org")
_MAIL_FILTER_RE = re.compile(r"(?:[a-z0-9][a-z0-9._+-]{0,63})?@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_MAIL_HOST_RE = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_MAIL_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 .'-]{0,62}[A-Za-z0-9.])?")
# The closed set of `reason` values a fetch refusal may carry. Every one is a fixed word, never response bytes.
FETCH_REASONS = frozenset({"fetch_status", "content_type", "encoding", "malformed_json", "extract_missing",
                           "extract_type", "value_shape", "value_echo"})
_GH_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}\Z")
_GH_BOOL_FIELDS = ("auto_init", "has_issues", "has_wiki", "has_projects")

_TOKEN_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_SEG = r"[a-z0-9][a-z0-9-]{0,47}"
_CANON_RE = re.compile(rf"^cred:({_SEG})/({_SEG})\Z")
_BARE_RE = re.compile(rf"^({_SEG})/({_SEG})\Z")
_HOST_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_REQ_ID_RE = re.compile(r"^r_[0-9a-f]{32}\Z")
_GRANT_ID_RE = re.compile(r"^g_[0-9a-f]{24}\Z")
_TMPL_REF_RE = re.compile(rf"tmpl:({_SEG})/({_SEG})")
_UID_RE = re.compile(r"^[0-9]{1,10}\Z")
_SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_ACQUISITION_RECEIPT_RE = re.compile(r"^a_[0-9a-f]{48}\Z")
_IDEMPOTENCY_KEY_RE = re.compile(r"^i_[0-9a-f]{32}\Z")
_RECIPE_REF_RE = re.compile(rf"^acq:({_SEG})/({_SEG})\Z")
_PARAMS_DIGEST_RE = re.compile(r"^[0-9a-f]{64}\Z")

# Hop-by-hop headers (RFC 9110 7.6.1) plus the ones the proxy owns itself.
_HOP = frozenset({"connection", "keep-alive", "proxy-connection", "te", "trailer", "transfer-encoding",
                  "upgrade", "proxy-authenticate", "proxy-authorization"})
# Never forwarded upstream: caller authority, identity claims, and proxy-owned framing.
_STRIP_REQ = _HOP | frozenset({
    "authorization", "cookie", "forwarded", "host", "content-length", "accept-encoding", "expect",
    "x-real-ip", "x-remote-user", "x-client-ip", "true-client-ip", "x-originating-ip", "via",
    "x-http-method-override", "x-http-method", "x-method-override"})
_STRIP_REQ_PREFIX = ("x-pantheon-", "x-forwarded-")
# Never returned to the caller.
_STRIP_RESP = _HOP | frozenset({"authorization", "set-cookie", "set-cookie2", "content-length",
                                "content-encoding"})
_FORBIDDEN_INJECT = frozenset({"host", "content-length", "connection", "transfer-encoding", "upgrade", "te",
                               "trailer", "keep-alive", "proxy-connection", "accept-encoding", "expect"})

STATUS = {
    "unknown_caller": 403, "no_credential_header": 400, "bad_request": 400, "body_too_large": 413,
    "unknown_credential": 403, "not_eligible": 403, "no_grant": 403, "lease_expired": 403,
    "lease_revoked": 403, "destination_denied": 403, "address_denied": 403, "approval_denied": 403,
    "grant_exists": 409, "rate_limited": 429, "upstream_tls_error": 502, "upstream_error": 502,
    "store_unavailable": 503, "not_found": 404, "internal_error": 500,
    "audit_unavailable": 503,   # addition to the design table: a use/grant record could not be appended
    # ORG-107 B3 (T-6403) template runner codes
    "template_only": 403, "unknown_template": 403, "bad_param": 400, "ref_denied": 403, "bundle_invalid": 400,
    "bundle_prereq_missing": 409, "non_fast_forward": 409, "run_busy": 429, "run_timeout": 504, "run_failed": 502,
    "output_too_large": 502, "templates_disabled": 404, "runner_unavailable": 503,
    # ORG-107 B4 (T-6521): a window of the value appeared in a byte bound for upstream or for the seat
    "value_reflected": 403,
    # T-6651: specialized credentials never enter the caller-directed generic forwarding path.
    "operation_only": 403,
    # ORG-107 A-2(2), T-6591: write-only interactive acquisition.
    "acquisition_denied": 403, "version_conflict": 409, "idempotency_conflict": 409,
    "acquisition_partial": 503, "state_unavailable": 503,
    # ORG-107 A-2, T-6593: write-without-return acquisition from a reviewed recipe.
    "acquisitions_fetch_disabled": 404, "acquisition_fetch_failed": 502,
    # ORG-107 A-3, T-6594: one bounded artifact from a registered pending acquisition.
    "verifications_disabled": 404, "verification_not_pending": 404, "verification_failed": 502,
    # T-7512: brokered mailbox read/send
    "recipient_denied": 403, "mail_failed": 502,
}
_LEASE_CODES = ("lease_expired", "lease_revoked")


# ---------------------------------------------------------------------------- errors

class PolicyError(Exception):
    """credentials.json / seats.json / state failed validation (fail closed)."""


class StoreError(Exception):
    """The secret store refused or was unreachable. Never carries a value."""


class StoreConflict(StoreError):
    """A KV-v2 CAS precondition failed. Carries fixed text only."""


class Refusal(Exception):
    """A protocol-level refusal: JSON {"error": code} with the mapped status."""

    def __init__(self, code: str, _status: Optional[int] = None, **extra: Any):
        super().__init__(code)
        self.code = code
        self.status = _status or STATUS[code]
        self.extra = extra


class ValueReflected(Exception):
    """Any redaction pattern of the credential value was found in a byte the proxy would send upstream
    (side="request") or return to a seat (side="response"). Deliberately not a Refusal: a central handler
    revokes, quarantines, audits and notifies, then answers a fixed 403. Carries no value bytes or offset."""

    def __init__(self, side: str):
        super().__init__("value_reflected")
        self.side = side


class _Wire(Exception):
    """Socket framing problem (timeout, EOF, over-long line). Mapped by the caller."""


# ----------------------------------------------------------------------- small helpers

def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _no_dupes(pairs):
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _bad_const(_c):
    raise ValueError("non-finite number")


def _loads(data: bytes):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_bad_const)


def _read_file(path, limit: int = MAX_CONFIG_BYTES) -> bytes:
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise PolicyError("cannot open file") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PolicyError("not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise PolicyError("file too large")
    return data


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def canonical_ref(text: Any) -> Optional[str]:
    """`cred:svc/purpose` or bare `svc/purpose` -> canonical, else None (bad grammar)."""
    if not isinstance(text, str):
        return None
    if _CANON_RE.match(text):
        return text
    if _BARE_RE.match(text):
        return "cred:" + text
    return None


def _ip_like(host: str) -> bool:
    """True when `host` parses as an IP address in any form (dotted, decimal, octal, hex...)."""
    h = host.strip("[]")
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    try:
        socket.inet_aton(h)
        return True
    except OSError:
        pass
    return h.isdigit() or bool(re.fullmatch(r"0[xX][0-9a-fA-F]+", h))


def _path_problems(path: str) -> bool:
    """True when the raw (undecoded) path carries a traversal / smuggling shape."""
    low = path.lower()
    if "%2f" in low or "%5c" in low or "%2e" in low or "\\" in path or "//" in path:
        return True
    return any(seg in (".", "..") for seg in path.split("/"))


_ENCODED_SLASH_RE = re.compile(r"%2[fF]")


def _request_path_ok(dest: "Destination", path: str) -> bool:
    """True when a request path may go to `dest`. With `allow_encoded_slash` (T-6716: j17 event
    types such as `enrollment/did_offer` travel as ONE segment, `enrollment%2Fdid_offer`), `%2F`
    is admitted only when the raw path still matches a literal prefix (so it can never sit inside
    the prefix) AND the path with every `%2F` decoded passes the full traversal check and the
    prefix check too (no `..`/`.` segments, `//`, `%2e`, `%5c` or backslash, before or after)."""
    if not path.startswith("/") or not dest.path_ok(path):
        return False
    if not _path_problems(path):
        return True
    if not dest.allow_encoded_slash:
        return False
    decoded = _ENCODED_SLASH_RE.sub("/", path)
    return not _path_problems(decoded) and dest.path_ok(decoded)


# ---------------------------------------------------------------------------- policy

@dataclass(frozen=True, eq=False)
class Destination:
    host: str
    port: int
    methods: frozenset
    path_prefixes: tuple
    allow_private: bool
    allow_encoded_slash: bool = False    # T-6716: admit %2F after the prefix (see _request_path_ok)

    def path_ok(self, path: str) -> bool:
        for p in self.path_prefixes:
            if p.endswith("/"):
                if path.startswith(p):
                    return True
            elif path == p or path.startswith(p + "/"):
                return True
        return False


@dataclass(frozen=True, eq=False)
class Credential:
    ref: str
    header: str
    fmt: str
    destinations: tuple
    eligible_seats: frozenset
    blast_radius: dict
    max_ttl_s: int
    always_ask: bool
    tier: str                            # "reserved" | "agent-managed": the one OpenBao prefix it is read from
    kind: str = "http-header"            # generic HTTP, or a specialized operation-only credential kind
    operation: str = ""                  # fixed local specialized operation, never caller-selected
    chat_id: str = ""                    # root-owned Telegram recipient, never caller-selected
    billing: str = "none"                # "none" | "usage" (ORG-107 A-4: usage-billed credentials need a spend_guard)
    spend_guard: Optional[dict] = None   # the validated attestation; None unless billing == "usage"
    mailbox_host: str = ""               # verification-mailbox only; never caller-selected
    mailbox_port: int = 0
    mailbox_username: str = ""
    mailbox: Optional[dict] = None       # T-7512 mailbox kind only: validated, root-owned config

    def op_seats(self) -> dict:
        """operation -> seats allowed to run it. A mailbox declares seats per operation; every other
        specialized kind has one operation open to all its eligible seats."""
        if self.mailbox is not None:
            return {op: cfg["seats"] for op, cfg in self.mailbox["operations"].items()}
        return {self.operation: self.eligible_seats} if self.operation else {}

    def writer_excluded_seats(self) -> frozenset:
        """T-7512: on a mailbox, a seat that runs any operation is never its credential's writer; the writers are
        the remaining eligible seats (agent-managed only). An operator can't overwrite the credential it uses."""
        if self.mailbox is None:
            return frozenset()
        return frozenset().union(*(cfg["seats"] for cfg in self.mailbox["operations"].values()))

    def guard_audit(self) -> dict:
        """Audit fields for a usage-billed credential (kind + ref only, no secret); {} otherwise."""
        g = self.spend_guard
        if self.billing != "usage" or not g:
            return {}
        return {"spend_guard_kind": g["kind"], "spend_guard_ref": g.get("evidence", g.get("ref"))}

    @property
    def cell(self) -> str:
        """ORG-105 matrix decision: ask the operator when anything is unbounded or forced."""
        if self.always_ask or "unbounded" in self.blast_radius.values():
            return "ask"
        return "auto"


def _match_destination(cred: "Credential", host: str, port: int, path: str, method: str):
    """T-7004: the first destination matching host + port + path + method, else None. Per-path methods are
    expressed as several destinations on one host; with a single destination this is the old host-then-path-
    then-method check (every failure was destination_denied either way)."""
    for d in cred.destinations:
        if d.host == host and d.port == port and method in d.methods and _request_path_ok(d, path):
            return d
    return None


class CredentialSet:
    def __init__(self, creds: dict):
        self._creds = creds
        self._operations = {}       # operation -> {seat: Credential}; one credential per (operation, seat)
        for cred in creds.values():
            for operation, seats in cred.op_seats().items():
                if operation not in SEAT_ROUTED_OPERATIONS:     # T-7512: caller-addressed, checked by allows()
                    continue
                by_seat = self._operations.setdefault(operation, {})
                for seat in seats:
                    if seat in by_seat:     # T-2870: several credentials may share an operation only if seats are disjoint
                        raise PolicyError("duplicate credential operation for a seat")
                    by_seat[seat] = cred

    def get(self, ref) -> Optional[Credential]:
        c = canonical_ref(ref)
        return self._creds.get(c) if c else None

    def refs(self):
        return sorted(self._creds)

    def has_operation(self, operation: str) -> bool:
        return operation in self._operations

    def for_operation(self, operation: str, seat: str) -> Optional[Credential]:
        """The credential a seat uses for a fixed operation, chosen by the kernel-derived seat, never by the caller."""
        return self._operations.get(operation, {}).get(seat)

    @staticmethod
    def allows(cred: Credential, operation: str, seat: str) -> bool:
        """T-7512: may `seat` run `operation` on this caller-named credential?"""
        return seat in cred.op_seats().get(operation, frozenset())


class Seats:
    def __init__(self, uids: dict):
        self._uids = uids

    def seat_for_uid(self, uid: int) -> Optional[str]:
        return self._uids.get(int(uid))


def _validate_destination(ref: str, d: Any) -> Destination:
    where = f"{ref} destination"
    if not isinstance(d, dict):
        raise PolicyError(f"{where}: not an object")
    unknown = set(d) - {"host", "port", "methods", "path_prefixes", "allow_private", "allow_encoded_slash"}
    if unknown:
        raise PolicyError(f"{where}: unknown keys")
    host = d.get("host")
    if not isinstance(host, str) or len(host) > 253 or not _HOST_RE.match(host):
        raise PolicyError(f"{where}: bad host")
    if _ip_like(host) or host.endswith(".invalid") or host.rsplit(".", 1)[-1].isdigit():
        raise PolicyError(f"{where}: host not allowed")
    port = d.get("port", 443)
    if not _is_int(port) or not 1 <= port <= 65535:
        raise PolicyError(f"{where}: bad port")
    methods = d.get("methods")
    if not isinstance(methods, list) or not methods or not all(isinstance(m, str) and m in METHODS for m in methods):
        raise PolicyError(f"{where}: bad methods")
    prefixes = d.get("path_prefixes")
    if not isinstance(prefixes, list) or not prefixes:
        raise PolicyError(f"{where}: bad path_prefixes")
    for p in prefixes:
        if (not isinstance(p, str) or not p.startswith("/") or "%" in p or "?" in p or "#" in p
                or any(ord(c) <= 32 or ord(c) >= 127 for c in p) or _path_problems(p)):
            raise PolicyError(f"{where}: bad path prefix")
    allow_private = d.get("allow_private", False)
    if not isinstance(allow_private, bool):
        raise PolicyError(f"{where}: allow_private not bool")
    allow_encoded_slash = d.get("allow_encoded_slash", False)
    if not isinstance(allow_encoded_slash, bool):
        raise PolicyError(f"{where}: allow_encoded_slash not bool")
    return Destination(host, port, frozenset(methods), tuple(prefixes), allow_private, allow_encoded_slash)


def _validate_credential(ref: str, e: Any, now: float) -> Credential:
    if not isinstance(ref, str) or not _CANON_RE.match(ref):
        raise PolicyError("bad credential reference")
    if not isinstance(e, dict):
        raise PolicyError(f"{ref}: not an object")
    unknown = set(e) - {"inject", "destinations", "eligible_seats", "blast_radius", "max_ttl_s", "always_ask", "kind", "tier", "telegram",
                       "billing", "spend_guard", "github", "verification_mailbox", "mailbox"}
    if unknown:
        raise PolicyError(f"{ref}: unknown keys")
    tier = e.get("tier")          # REQUIRED, no default (ORG-107 A-1): missing or unknown fails the load
    if not isinstance(tier, str) or tier not in TIERS:
        raise PolicyError(f"{ref}: tier must be reserved or agent-managed")
    kind = e.get("kind", "http-header")
    if not isinstance(kind, str) or kind not in CREDENTIAL_KINDS:
        raise PolicyError(f"{ref}: unknown kind")
    if kind == ACQUISITION_AUTH_KIND and e.get("always_ask") is not True:
        # T-6592 H4: provider-management authority is ask-cell by declaration, never only by blast radius, so an
        # approver keyed on the ask cell can never auto-grant it.
        raise PolicyError(f"{ref}: an {ACQUISITION_AUTH_KIND} credential must set always_ask true")
    if kind != VERIFICATION_KIND and "verification_mailbox" in e:
        raise PolicyError(f"{ref}: verification_mailbox config requires {VERIFICATION_KIND}")
    if kind != MAILBOX_KIND and "mailbox" in e:
        raise PolicyError(f"{ref}: mailbox config requires {MAILBOX_KIND}")
    if kind == MAILBOX_KIND:
        if any(k in e for k in ("inject", "destinations", "telegram", "github")):
            raise PolicyError(f"{ref}: a mailbox has no inject or destinations")
        mb = _validate_mailbox(ref, e.get("mailbox"))
        cred = _validate_common(ref, e, kind, tier=tier, now=now,
                                operation=VERIFICATION_OPERATION if VERIFICATION_OPERATION in mb["operations"] else "",
                                mailbox_host=mb["imap_host"], mailbox_port=mb["imap_port"],
                                mailbox_username=mb["address"], mailbox=mb)
        # Reserved: no writer seats exist, so eligible_seats is exactly the operation seats. Agent-managed: the
        # extra eligible seats are A-2(2) acquisition writers only; allows() keeps them off every operation.
        union = frozenset().union(*(cfg["seats"] for cfg in mb["operations"].values()))
        if len(e["eligible_seats"]) != len(cred.eligible_seats) or not union <= cred.eligible_seats \
                or (tier == "reserved" and cred.eligible_seats != union):
            raise PolicyError(f"{ref}: eligible_seats must cover the operations' seats (exactly, when reserved)")
        return cred
    if kind == "ssh-private-key":
        if "inject" in e or "destinations" in e:
            raise PolicyError(f"{ref}: an ssh-private-key credential has no inject and no destinations")
        return _validate_common(ref, e, kind, tier=tier, now=now)
    if kind == "telegram-send-message":
        if "inject" in e or "destinations" in e:
            raise PolicyError(f"{ref}: a telegram-send-message credential has no inject and no destinations")
        telegram = e.get("telegram")
        if not isinstance(telegram, dict) or set(telegram) != {"operation", "chat_id"}:
            raise PolicyError(f"{ref}: telegram must be exactly operation+chat_id")
        operation, chat_id = telegram["operation"], telegram["chat_id"]
        if operation != "sendMessage":
            raise PolicyError(f"{ref}: unsupported telegram operation")
        if (not isinstance(chat_id, str) or not chat_id or len(chat_id) > 128
                or any(ord(c) < 32 or ord(c) == 127 for c in chat_id)):
            raise PolicyError(f"{ref}: bad telegram chat_id")
        return _validate_common(ref, e, kind, tier=tier, operation=operation, chat_id=chat_id, now=now)
    if kind == GITHUB_KIND:
        if "inject" in e or "destinations" in e:
            raise PolicyError(f"{ref}: a {GITHUB_KIND} credential has no inject and no destinations")
        github = e.get("github")
        if not isinstance(github, dict) or set(github) != {"operation"} or github["operation"] != GITHUB_OPERATION:
            raise PolicyError(f"{ref}: github must be exactly operation={GITHUB_OPERATION}")
        return _validate_common(ref, e, kind, tier=tier, operation=GITHUB_OPERATION, now=now)
    if kind == VERIFICATION_KIND:
        if tier != "reserved" or any(k in e for k in ("inject", "destinations", "telegram", "github")):
            raise PolicyError(f"{ref}: a verification mailbox is reserved and has no inject or destinations")
        cfg = e.get("verification_mailbox")
        if not isinstance(cfg, dict) or set(cfg) != {"operation", "host", "port", "username"}:
            raise PolicyError(f"{ref}: verification_mailbox must be exactly operation+host+port+username")
        operation, host, port, username = cfg["operation"], cfg["host"], cfg["port"], cfg["username"]
        if operation != VERIFICATION_OPERATION:
            raise PolicyError(f"{ref}: unsupported verification mailbox operation")
        if (not isinstance(host, str) or host != host.lower()
                or not re.fullmatch(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
                or port != 993 or not isinstance(username, str) or username != username.lower()
                or not re.fullmatch(r"[a-z0-9][a-z0-9._+-]{0,63}@example\.org", username)):
            raise PolicyError(f"{ref}: bad verification mailbox endpoint")
        return _validate_common(ref, e, kind, tier=tier, operation=operation, now=now,
                                mailbox_host=host, mailbox_port=port, mailbox_username=username)
    if "telegram" in e:
        raise PolicyError(f"{ref}: telegram config requires telegram-send-message kind")
    if "github" in e:
        raise PolicyError(f"{ref}: github config requires {GITHUB_KIND} kind")
    inj = e.get("inject")
    if not isinstance(inj, dict) or set(inj) != {"header", "format"}:
        raise PolicyError(f"{ref}: inject must be exactly header+format (header injection only)")
    header, fmt = inj["header"], inj["format"]
    if (not isinstance(header, str) or not _TOKEN_RE.match(header) or header.lower() in _FORBIDDEN_INJECT
            or header.lower().startswith(_STRIP_REQ_PREFIX)):
        raise PolicyError(f"{ref}: bad inject header")
    if (not isinstance(fmt, str) or fmt.count("{value}") != 1
            or any(ord(c) < 32 or ord(c) > 126 for c in fmt)):
        raise PolicyError(f"{ref}: bad inject format")
    dests = e.get("destinations")
    if not isinstance(dests, list) or not dests:
        raise PolicyError(f"{ref}: bad destinations")
    destinations = tuple(_validate_destination(ref, d) for d in dests)
    return _validate_common(ref, e, kind, header, fmt, destinations, tier=tier, now=now)


def _mail_filter(ref: str, value, name: str):
    """"any" or a tuple of lowercase exact addresses / "@domain" entries (1..32); no default exists."""
    if value == "any":
        return "any"
    if (not isinstance(value, list) or not 1 <= len(value) <= 32
            or not all(isinstance(v, str) and len(v) <= 254 and _MAIL_FILTER_RE.fullmatch(v) for v in value)
            or len(set(value)) != len(value)):          # set() only after every item is known to be a str
        raise PolicyError(f"{ref}: mailbox {name} must be \"any\" or a list of lowercase addresses/@domains")
    return tuple(value)


def _mail_endpoint(ref: str, value, port: int, name: str) -> tuple[str, int]:
    if (not isinstance(value, dict) or set(value) != {"host", "port"} or not isinstance(value["host"], str)
            or not _MAIL_HOST_RE.fullmatch(value["host"]) or not _is_int(value["port"]) or value["port"] != port):
        raise PolicyError(f"{ref}: bad mailbox {name} endpoint")
    return value["host"], port


_MAIL_OP_KEYS = {
    VERIFICATION_OPERATION: {"seats"},
    MAIL_INBOX_OPERATION: {"seats", "senders"},
    MAIL_SEND_OPERATION: {"seats", "recipients", "daily_cap"},
}


def _validate_mailbox(ref: str, cfg) -> dict:
    """T-7512: one mailbox, fixed endpoints and address, and an explicit seat set per operation."""
    if not isinstance(cfg, dict) or "operations" not in cfg:
        raise PolicyError(f"{ref}: mailbox config missing")
    ops = cfg["operations"]
    if not isinstance(ops, dict) or not ops or set(ops) - set(_MAIL_OP_KEYS):
        raise PolicyError(f"{ref}: mailbox operations must be a non-empty subset of {sorted(_MAIL_OP_KEYS)}")
    wanted = {"address", "display_name", "imap", "operations"} | ({"smtp"} if MAIL_SEND_OPERATION in ops else set())
    if set(cfg) != wanted:
        raise PolicyError(f"{ref}: mailbox must be exactly {sorted(wanted)}")
    address, name = cfg["address"], cfg["display_name"]
    if not isinstance(address, str) or not _MAIL_ADDRESS_RE.fullmatch(address):
        raise PolicyError(f"{ref}: bad mailbox address")
    if not isinstance(name, str) or not _MAIL_NAME_RE.fullmatch(name):
        raise PolicyError(f"{ref}: bad mailbox display_name")
    imap_host, imap_port = _mail_endpoint(ref, cfg["imap"], 993, "imap")
    smtp_host, smtp_port = _mail_endpoint(ref, cfg["smtp"], 465, "smtp") if "smtp" in cfg else ("", 0)
    out_ops = {}
    for op, ocfg in ops.items():
        if not isinstance(ocfg, dict) or set(ocfg) != _MAIL_OP_KEYS[op]:
            raise PolicyError(f"{ref}: mailbox operation {op} must be exactly {sorted(_MAIL_OP_KEYS[op])}")
        seats = ocfg["seats"]
        if (not isinstance(seats, list) or not seats
                or not all(isinstance(x, str) and _SEAT_RE.match(x) for x in seats)
                or len(set(seats)) != len(seats)):      # set() only after every item is known to be a str
            raise PolicyError(f"{ref}: bad seats for mailbox operation {op}")
        out = {"seats": frozenset(seats)}
        if op == MAIL_INBOX_OPERATION:
            out["senders"] = _mail_filter(ref, ocfg["senders"], "senders")
        if op == MAIL_SEND_OPERATION:
            out["recipients"] = _mail_filter(ref, ocfg["recipients"], "recipients")
            cap = ocfg["daily_cap"]
            if not _is_int(cap) or not 1 <= cap <= MAIL_SEND_DAILY_CAP_MAX:
                raise PolicyError(f"{ref}: mailbox daily_cap must be 1..{MAIL_SEND_DAILY_CAP_MAX}")
            out["daily_cap"] = cap
        out_ops[op] = out
    return {"address": address, "display_name": name, "imap_host": imap_host, "imap_port": imap_port,
            "smtp_host": smtp_host, "smtp_port": smtp_port, "operations": out_ops}


def _validate_common(ref: str, e: dict, kind: str, header: str = "", fmt: str = "", destinations: tuple = (),
                     *, tier: str, now: float, operation: str = "", chat_id: str = "", mailbox_host: str = "",
                     mailbox_port: int = 0, mailbox_username: str = "", mailbox: Optional[dict] = None):
    seats = e.get("eligible_seats")
    if not isinstance(seats, list) or not all(isinstance(s, str) and _SEAT_RE.match(s) for s in seats):
        raise PolicyError(f"{ref}: bad eligible_seats")
    br = e.get("blast_radius")
    if not isinstance(br, dict) or set(br) != set(ASSETS) or not all(v in LEVELS for v in br.values()):
        raise PolicyError(f"{ref}: blast_radius must declare all six assets as none|bounded|unbounded")
    mx = e.get("max_ttl_s")
    if not _is_int(mx) or mx <= 0:
        raise PolicyError(f"{ref}: bad max_ttl_s")
    always = e.get("always_ask", False)
    if not isinstance(always, bool):
        raise PolicyError(f"{ref}: always_ask not bool")
    billing, guard = _validate_spend_guard(ref, e, br, now)
    return Credential(ref, header, fmt, destinations, frozenset(seats), dict(br), mx, always, tier, kind,
                      operation, chat_id, billing, guard, mailbox_host, mailbox_port, mailbox_username, mailbox)


_GUARD_KEYS = {
    "provider-limit": {"kind", "provider", "evidence", "verified_at"},
    "budget-alert": {"kind", "provider", "evidence", "verified_at"},
    "operator-unguarded": {"kind", "ref", "accepted_at"},
}
_GUARD_TS_FIELD = {"provider-limit": "verified_at", "budget-alert": "verified_at", "operator-unguarded": "accepted_at"}
_GUARD_TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,3})?Z$")
_GUARD_SKEW_S = 24 * 3600
SPEND_GUARD_STALE_S = 90 * 24 * 3600


def _guard_text_ok(v) -> bool:
    return (isinstance(v, str) and 1 <= len(v) <= 200 and v == v.strip()
            and not any(ord(c) < 32 or ord(c) == 127 for c in v))


def _validate_spend_guard(ref: str, e: dict, br: dict, now: float):
    """ORG-107 A-4: a usage-billed credential goes live only with a well-formed spend_guard attestation.
    `billing: usage` is the authoritative signal and needs a money blast radius. The reverse is not gated."""
    billing = e.get("billing", "none")
    if not isinstance(billing, str) or billing not in ("none", "usage"):
        raise PolicyError(f"{ref}: billing must be none or usage")
    guard = e.get("spend_guard")
    if billing == "none":
        if "spend_guard" in e:
            raise PolicyError(f"{ref}: spend_guard on a credential that is not usage-billed")
        return billing, None
    if br["money_credentials"] == "none":
        raise PolicyError(f"{ref}: billing usage contradicts blast_radius.money_credentials none")
    if guard is None:
        raise PolicyError(f"{ref}: usage-billed credential has no spend_guard")
    kind = guard.get("kind") if isinstance(guard, dict) else None
    if not isinstance(kind, str) or kind not in _GUARD_KEYS or set(guard) != _GUARD_KEYS[kind]:
        raise PolicyError(f"{ref}: malformed spend_guard")
    if not all(_guard_text_ok(v) for k, v in guard.items() if k != _GUARD_TS_FIELD[kind]):
        raise PolicyError(f"{ref}: malformed spend_guard")
    ts = guard[_GUARD_TS_FIELD[kind]]
    try:
        ok = isinstance(ts, str) and _GUARD_TS_RE.match(ts) is not None
        when = _parse_iso(ts) if ok else 0.0
    except ValueError:
        ok = False
    if not ok or when > now + _GUARD_SKEW_S:
        raise PolicyError(f"{ref}: spend_guard timestamp invalid")
    return billing, dict(guard)


def load_credentials(path, *, clock=None) -> CredentialSet:
    """Fail-closed loader: any violation raises PolicyError; there is no partial load."""
    raw = _read_file(path)
    try:
        doc = _loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise PolicyError("credentials file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_CREDS:
        raise PolicyError("credentials file: wrong schema")
    creds = doc.get("credentials")
    if not isinstance(creds, dict) or set(doc) - {"schema", "credentials"}:
        raise PolicyError("credentials file: bad shape")
    now = time.time() if clock is None else clock.time()
    return CredentialSet({ref: _validate_credential(ref, e, now) for ref, e in creds.items()})


def load_seats(path) -> Seats:
    raw = _read_file(path)
    try:
        doc = _loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise PolicyError("seats file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_SEATS or not isinstance(doc.get("uids"), dict):
        raise PolicyError("seats file: wrong shape")
    out = {}
    for uid, seat in doc["uids"].items():
        if not _UID_RE.match(uid) or not isinstance(seat, str) or not _SEAT_RE.match(seat):
            raise PolicyError("seats file: bad entry")
        out[int(uid)] = seat
    return Seats(out)


# ---------------------------------------------------------------------------- stores

class MemoryStore:
    """In-memory store for tests and dev. Keys are canonical refs (served for any tier) or
    `(tier, ref)` tuples (served for that tier only). Like BaoStore there is no tier fall-through."""

    def __init__(self, values: Optional[dict] = None, approvals: Optional[dict] = None):
        self._values = dict(values or {})
        self._approvals = dict(approvals or {})
        self._versions: dict = {}
        self.write_count = 0
        self._lock = threading.Lock()

    def read(self, ref: str, tier: str) -> str:
        if tier not in TIERS:
            raise StoreError("bad reference")
        with self._lock:
            for k in ((tier, ref), ref):
                if k in self._values:
                    return self._values[k]
            raise StoreError("no such credential")

    def approval(self, request_id: str) -> Optional[str]:
        with self._lock:
            return self._approvals.get(request_id)

    def set_approval(self, request_id: str, decision: str) -> None:
        with self._lock:
            self._approvals[request_id] = decision

    def write_version(self, ref: str, tier: str, value: str, *, cas: int, marker: dict) -> int:
        c = canonical_ref(ref)
        if c is None or tier not in TIERS or not _is_int(cas) or cas < 0 or not isinstance(marker, dict):
            raise StoreError("bad versioned write")
        with self._lock:
            versions = self._versions.setdefault((tier, c), [])
            if len(versions) != cas:
                raise StoreConflict("version conflict")
            version = len(versions) + 1
            versions.append({"version": version, "value": value, "marker": dict(marker)})
            self._values[(tier, c)] = value
            self.write_count += 1
            return version

    def read_version(self, ref: str, tier: str, version: int) -> dict:
        c = canonical_ref(ref)
        if c is None or tier not in TIERS or not _is_int(version) or version < 1:
            raise StoreError("bad versioned read")
        with self._lock:
            versions = self._versions.get((tier, c), [])
            if version > len(versions):
                raise StoreError(STORE_NO_SUCH_VERSION)
            item = versions[version - 1]
            return {"version": item["version"], "value": item["value"], "marker": dict(item["marker"])}


class _SystemClock:
    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()


class _BaoConn(http.client.HTTPSConnection):
    """HTTPS to an address while verifying the certificate against a pinned server name."""

    def __init__(self, host, port, *, context, server_name, timeout):
        super().__init__(host, port, timeout=timeout, context=context)
        self._server_name = server_name

    def connect(self):
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._server_name)


class BaoStore:
    """OpenBao KV-v2 reader. The constructor does no network I/O; login is lazy.

    Each credential declares its tier in credentials.json (ORG-107 amendment A-1/A-2): `reserved`
    (human-placed) or `agent-managed` (agent write-only). `read(ref, tier)` reads exactly one path,
    `pantheon-creds/<tier>/<service>/<purpose>`, field `value`. There is no fall-through of any
    kind: a 404 (absent, or a soft-deleted KV v2 version) and an entry with no usable `value` are
    both "no such credential", any other non-200 is a StoreError, and neither the other tier nor
    the legacy unprefixed path `pantheon-creds/<service>/<purpose>` is ever read. So an agent that
    can write only `agent-managed/` can neither shadow a reserved credential nor be swapped in
    when one is revoked. Legacy entries are moved under `reserved/` by the install recipe's
    migration section. Approval records live at `pantheon-credproxy-approvals/<request_id>` field
    `decision`. Values are cached for at most 30 s, keyed by (tier, canonical ref), so a rotation
    takes effect within 30 s. Every failure is a StoreError with a fixed message; nothing from a
    response body is ever put in an exception.
    """

    CREDS_MOUNT = "pantheon-creds"
    APPROVALS_MOUNT = "pantheon-credproxy-approvals"

    def __init__(self, addr: str, role_id: str, secret_id: str, *, tls_server_name: Optional[str] = None,
                 ca_file: Optional[str] = None, dev_insecure_http: bool = False, clock=None,
                 timeout_s: float = 10.0):
        u = urllib.parse.urlsplit(addr)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.path not in ("", "/"):
            raise ValueError("bad store address")
        if u.scheme == "http":
            try:
                loopback = ipaddress.ip_address(u.hostname).is_loopback
            except ValueError:
                loopback = False
            if not (dev_insecure_http and loopback):
                raise ValueError("plain http is only allowed for dev with a loopback address")
        self._scheme, self._host = u.scheme, u.hostname
        self._port = u.port or (443 if u.scheme == "https" else 80)
        self._server_name = tls_server_name or u.hostname
        self._ctx = None
        if u.scheme == "https":
            self._ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
        self._role_id, self._secret_id = role_id, secret_id
        self._clock = clock or _SystemClock()
        self._timeout = timeout_s
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._token_expiry = 0.0
        self._cache: dict = {}

    # -- transport
    def _call(self, method: str, path: str, body: Optional[dict] = None, token: Optional[str] = None):
        data = None if body is None else json.dumps(body).encode()
        hdrs = {"Accept": "application/json"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        if token:
            hdrs["X-Vault-Token"] = token
        try:
            if self._scheme == "https":
                conn = _BaoConn(self._host, self._port, context=self._ctx, server_name=self._server_name,
                                timeout=self._timeout)
            else:
                conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
            try:
                conn.request(method, path, body=data, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read(1024 * 1024 + 1)
                status = resp.status
            finally:
                conn.close()
        except (OSError, http.client.HTTPException, ssl.SSLError):
            raise StoreError("store unreachable") from None
        if len(raw) > 1024 * 1024:
            raise StoreError("store response too large")
        try:
            doc = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            doc = None
        return status, doc

    # -- auth
    def _login(self) -> str:
        status, doc = self._call("POST", "/v1/auth/approle/login",
                                 {"role_id": self._role_id, "secret_id": self._secret_id})
        auth = doc.get("auth") if isinstance(doc, dict) else None
        if status != 200 or not isinstance(auth, dict) or not isinstance(auth.get("client_token"), str):
            raise StoreError("store login refused")
        lease = auth.get("lease_duration")
        self._token = auth["client_token"]
        self._token_expiry = self._clock.time() + (float(lease) if _is_int(lease) and lease > 0 else 0.0)
        return self._token

    def _ensure_token(self) -> str:
        if self._token is None or self._clock.time() >= self._token_expiry - TOKEN_RENEW_MARGIN_S:
            return self._login()
        return self._token

    def _get(self, path: str):
        """Authenticated GET with one re-login on 403. -> (status, doc)."""
        token = self._ensure_token()
        status, doc = self._call("GET", path, token=token)
        if status == 403:
            token = self._login()
            status, doc = self._call("GET", path, token=token)
        return status, doc

    def _kv(self, mount: str, key_path: str, field_name: str) -> Optional[str]:
        quoted = "/".join(urllib.parse.quote(p, safe="") for p in key_path.split("/"))
        with self._lock:
            status, doc = self._get(f"/v1/{mount}/data/{quoted}")
        if status == 404:
            return None
        if status != 200:
            raise StoreError("store refused the read")
        data = ((doc or {}).get("data") or {}).get("data") if isinstance(doc, dict) else None
        v = data.get(field_name) if isinstance(data, dict) else None
        return v if isinstance(v, str) else None

    # -- public
    def read(self, ref: str, tier: str) -> str:
        c = canonical_ref(ref)
        if not c or tier not in TIERS:
            raise StoreError("bad reference")
        now = self._clock.monotonic()
        key = (tier, c)
        hit = self._cache.get(key)
        if hit and now - hit[0] < VALUE_CACHE_S:
            return hit[1]
        value = self._kv(self.CREDS_MOUNT, f"{tier}/{c[len('cred:'):]}", "value")
        if not value:
            raise StoreError("no such credential")
        self._cache[key] = (now, value)
        return value

    def approval(self, request_id: str) -> Optional[str]:
        if not _REQ_ID_RE.match(request_id) and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", request_id):
            return None
        d = self._kv(self.APPROVALS_MOUNT, request_id, "decision")
        return d if d in ("approve", "deny") else None

    def write_version(self, ref: str, tier: str, value: str, *, cas: int, marker: dict) -> int:
        c = canonical_ref(ref)
        if c is None or tier != "agent-managed" or not _is_int(cas) or cas < 0 or not isinstance(marker, dict):
            raise StoreError("bad versioned write")
        quoted = "/".join(urllib.parse.quote(p, safe="") for p in c[len("cred:"):].split("/"))
        body = {"options": {"cas": cas}, "data": {"value": value, "_pantheon_acquisition": marker}}
        with self._lock:
            token = self._ensure_token()
            status, doc = self._call("POST", f"/v1/{self.CREDS_MOUNT}/data/agent-managed/{quoted}",
                                     body, token=token)
            if status == 403:
                token = self._login()
                status, doc = self._call("POST", f"/v1/{self.CREDS_MOUNT}/data/agent-managed/{quoted}",
                                         body, token=token)
        if status == 400:
            raise StoreConflict("version conflict")
        data = doc.get("data") if isinstance(doc, dict) else None
        version = data.get("version") if isinstance(data, dict) else None
        if status not in (200, 204) or not _is_int(version) or version < 1:
            raise StoreError("store refused the write")
        self._cache.pop((tier, c), None)
        return version

    def read_version(self, ref: str, tier: str, version: int) -> dict:
        c = canonical_ref(ref)
        if (c is None or tier != "agent-managed" or not _is_int(version) or version < 1):
            raise StoreError("bad versioned read")
        quoted = "/".join(urllib.parse.quote(p, safe="") for p in c[len("cred:"):].split("/"))
        with self._lock:
            status, doc = self._get(
                f"/v1/{self.CREDS_MOUNT}/data/agent-managed/{quoted}?version={version}")
        outer = doc.get("data") if isinstance(doc, dict) else None
        data = outer.get("data") if isinstance(outer, dict) else None
        meta = outer.get("metadata") if isinstance(outer, dict) else None
        actual = meta.get("version") if isinstance(meta, dict) else None
        if status == 404:
            raise StoreError(STORE_NO_SUCH_VERSION)
        if status != 200 or actual != version or not isinstance(data, dict) or not isinstance(data.get("value"), str):
            raise StoreError("store refused the versioned read")
        marker = data.get("_pantheon_acquisition")
        return {"version": actual, "value": data["value"], "marker": dict(marker) if isinstance(marker, dict) else {}}


# ----------------------------------------------------------------- audit / notify / state

class Auditor:
    """Append-only JSONL, one line per event, written under a lock with O_APPEND."""

    FIELDS = ("seat", "uid", "pid", "cred", "grant_id", "request_id", "method", "host", "path", "query_keys",
              "status", "bytes_out", "bytes_in", "redactions", "decision", "matrix", "reason", "error")
    # B3 run fields: present in a record only when the caller supplies them (B2 record shape is unchanged).
    EXTRA_FIELDS = ("template", "kind", "tier", "remote", "run_id", "params", "git_exit", "duration_ms", "pushed",
                    "pushed_confirmed", "side", "plane", "voided_request_ids", "acquisition_receipt_id",
                    "operation", "expected_version", "result_version", "prior_version", "source_version",
                    "idempotency_key", "acquisition_state", "spend_guard_kind", "spend_guard_ref", "verified_at",
                    "created_repo",
                    # T-6593: present only on the fetched (write-without-return) path
                    "acquisition_source", "recipe", "upstream_status", "exposed_at_acquisition", "params_digest",
                    "provider_disposition",
                    # T-6594: metadata only; the artifact and mail content are deliberately absent
                    "acquisition", "service", "address", "artifact_kind", "session",
                    # T-7512: mail metadata only; a body, a raw subject or message text is never an audit field
                    "recipients", "subject_sha256", "message_id", "send_outcome", "sends_in_window",
                    "message_count", "omitted_count", "uids",
                    # T-7841: the pid that created the acquisition record, on replay/resume/recovery rows only
                    "original_pid",
                    # T-7897: the acquisition record's own seat on provider revoke rows and on retirement refusals,
                    # where a caller's replace acts on (or is held up by) a record another seat may have created
                    "record_seat")

    def __init__(self, path, clock):
        self._path, self._clock = str(path), clock
        self._lock = threading.Lock()
        self._fd: Optional[int] = None
        self._closed = False
        self.degraded = False

    def write(self, event: str, *, critical: bool = False, **fields: Any) -> None:
        """Append one line. A failed append degrades the auditor; with `critical=True` it also
        raises Refusal('audit_unavailable') so the caller fails closed (ORG-107: every use is
        auditable). The next successful append clears the degraded state."""
        rec = {"schema": SCHEMA_AUDIT, "ts": _iso(self._clock.time()), "event": event}
        for k in self.FIELDS:
            rec[k] = fields.pop(k, None)
        for k in self.EXTRA_FIELDS:
            if k in fields:
                rec[k] = fields.pop(k)
        if fields:
            raise TypeError("unknown audit field")
        for k, limit in (("path", 256), ("reason", 200), ("error", 200)):
            if isinstance(rec[k], str):
                rec[k] = rec[k][:limit]
        if rec["pid"] is None:
            rec["pid"] = os.getpid() if event in ("startup", "config_rejected", "audit_recovered") else None
        line = (json.dumps(rec, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
        with self._lock:
            if self._closed:
                return
            try:
                if self._fd is None:
                    fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                                 | os.O_CLOEXEC, 0o640)
                    try:
                        os.fchmod(fd, 0o640)     # the unit's UMask=0077 would otherwise leave it 0600
                    except OSError:
                        pass                      # not the owner of a pre-existing file; mode stays as is
                    self._fd = fd
                n = os.write(self._fd, line)
                if n != len(line):
                    raise OSError("short audit write")
                self.degraded = False
                return
            except OSError:
                self.degraded = True
                if self._fd is not None:          # reopen on the next attempt (rotated / replaced file)
                    try:
                        os.close(self._fd)
                    except OSError:
                        pass
                    self._fd = None
                log.error("audit write failed")
        if critical:
            raise Refusal("audit_unavailable")

    def gate(self) -> None:
        """Admission check for data-plane and grant requests: while degraded, probe with an
        append; refuse (503) until one succeeds."""
        if self.degraded:
            self.write("audit_recovered", critical=True)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None


class Notifier:
    """Write one group-relayable, value-free atomic JSON file per notification event."""

    def __init__(self, directory, clock):
        self._dir, self._clock = Path(directory), clock
        self._seq = 0
        self._lock = threading.Lock()

    def emit(self, event: str, **fields: Any) -> bool:
        doc = {"schema": SCHEMA_NOTIFY, "event": event, "ts": _iso(self._clock.time())}
        doc.update(fields)
        with self._lock:
            self._seq += 1
            name = f"{time.time_ns():020d}-{self._seq:06d}-{event}.json"
        try:
            _atomic_write(self._dir, name, json.dumps(doc, separators=(",", ":")).encode(),
                          final_mode=0o660)
            return True
        except OSError:
            log.error("notify write failed")
            return False


def _atomic_write(directory: Path, name: str, data: bytes, *, final_mode: int = 0o600) -> None:
    """temp file (O_EXCL|O_NOFOLLOW) -> explicit final mode -> fsync -> rename."""
    tmp = Path(directory) / f".{name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), final_mode)
            os.fsync(f.fileno())
        os.rename(tmp, Path(directory) / name)
        dfd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------------ grant model

@dataclass(eq=False)
class Grant:
    grant_id: str
    seat: str
    uid: int
    cred: str
    decision: str
    request_id: Optional[str]
    reason: str
    issued_epoch: float
    expires_epoch: float
    deadline_mono: float
    uses: int = 0
    ended: Optional[str] = None          # None | "revoked" | "expired"
    ended_mono: float = 0.0
    revoked_epoch: Optional[float] = None
    revoked_by: Optional[str] = None
    inflight: set = field(default_factory=set)

    def public(self) -> dict:
        return {"grant_id": self.grant_id, "cred": self.cred, "decision": self.decision,
                "request_id": self.request_id, "reason": self.reason, "issued_at": _iso(self.issued_epoch),
                "expires_at": _iso(self.expires_epoch), "uses": self.uses}

    def record(self) -> dict:
        r = self.public()
        r.update(seat=self.seat, uid=self.uid, revoked_at=None, revoked_by=None)
        return r


_FETCH_AUTHORITY_SEAL = object()


class _FetchAuthorityCommit:
    """Unserializable, same-stack authority created only after a complete acquisition send."""

    __slots__ = ("_seal", "grant", "auth_ref")

    def __init__(self, seal, grant: Grant, auth_ref: str):
        self._seal, self.grant, self.auth_ref = seal, grant, auth_ref


@dataclass(eq=False)
class PendingRequest:
    request_id: str
    seat: str
    uid: int
    cred: str
    ttl_s: int
    reason: str
    created_epoch: float
    deadline_mono: float = 0.0           # monotonic bound: a backwards wall step can't prolong a pending ask
    state: str = "pending"               # pending | approved | denied | expired
    grant_id: Optional[str] = None
    decided_epoch: Optional[float] = None
    decided_mono: float = 0.0

    def record(self) -> dict:
        return {"request_id": self.request_id, "seat": self.seat, "uid": self.uid, "cred": self.cred,
                "ttl_s": self.ttl_s, "reason": self.reason, "created_at": _iso(self.created_epoch),
                "state": self.state, "grant_id": self.grant_id,
                "decided_at": None if self.decided_epoch is None else _iso(self.decided_epoch)}


@dataclass(eq=False, repr=False)
class AcquisitionCommand:
    operation: str
    cred: str
    expected_version: int
    idempotency_key: str
    value: Optional[str] = field(default=None, repr=False, compare=False)
    replacement_receipt_id: Optional[str] = None
    source: str = "interactive"              # T-6593: "fetched" only on the recipe route
    recipe: Optional[str] = None
    params_digest: Optional[str] = None

    def __repr__(self) -> str:
        return (f"AcquisitionCommand(operation={self.operation!r}, cred={self.cred!r}, "
                f"expected_version={self.expected_version!r}, idempotency_key=<redacted>, "
                f"replacement_receipt_id={self.replacement_receipt_id!r})")


@dataclass(eq=False)
class AcquisitionRecord:
    acquisition_receipt_id: str
    idempotency_key: str
    operation: str
    cred: str
    seat: str
    uid: int
    pid: int
    expected_version: int
    expected_result_version: int
    prior_version: Optional[int]
    source_version: Optional[int]
    replacement_receipt_id: Optional[str]
    state: str
    result_version: Optional[int]
    exposed_at_acquisition: bool
    rotation_needed: bool
    rotation_by_brokered_minting: bool
    created_epoch: float
    error: Optional[str] = None
    # T-6593. The T-6591 field set above is unchanged; these default to an interactive record.
    source: str = "interactive"
    recipe: Optional[str] = None
    params_digest: Optional[str] = None      # SHA-256 of the caller's (non-secret) params; never of a value
    provider_key_id: Optional[str] = None    # validated non-secret provider lifecycle identifier
    prior_provider_key_id: Optional[str] = None
    provider_revoke_state: Optional[str] = None  # pending_old | old_revoked | new_revoked | cleanup_failed
    #   | late_store_old_revoked (T-7740: late-landed record whose old key a later replace retired)

    LEGACY_FIELDS = ("acquisition_receipt_id", "idempotency_key", "operation", "cred", "seat", "uid", "pid",
                     "expected_version", "expected_result_version", "prior_version", "source_version",
                     "replacement_receipt_id", "state", "result_version", "exposed_at_acquisition",
                     "rotation_needed", "rotation_by_brokered_minting", "created_epoch", "error")

    def record(self) -> dict:
        out = {name: getattr(self, name) for name in self.LEGACY_FIELDS}
        if self.source != "interactive":     # an interactive record stays loadable by a T-6591 proxy (rollback)
            out.update(source=self.source, recipe=self.recipe, params_digest=self.params_digest)
            if self.provider_key_id is not None:
                out.update(provider_key_id=self.provider_key_id,
                           prior_provider_key_id=self.prior_provider_key_id,
                           provider_revoke_state=self.provider_revoke_state)
        return out


def _abort(sock) -> None:
    if hasattr(sock, "kill_groups"):                      # a B3 run handle: SIGKILL its process groups
        sock.kill()
        return
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)   # bypass SSLSocket.shutdown (it drops _sslobj)
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------- HTTP I/O

class _Reader:
    """Bounded buffered reads from a socket with a whole-exchange deadline."""

    def __init__(self, sock, per_recv: float = RECV_TIMEOUT_S, deadline_s: float = REQUEST_DEADLINE_S):
        self.sock, self.per_recv = sock, per_recv
        self.deadline = time.monotonic() + deadline_s
        self.buf = bytearray()

    def _fill(self) -> None:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _Wire("timeout")
        self.sock.settimeout(min(left, self.per_recv))
        try:
            chunk = self.sock.recv(65536)
        except (socket.timeout, TimeoutError):
            raise _Wire("timeout") from None
        except (OSError, ValueError):
            raise _Wire("io") from None
        if not chunk:
            raise _Wire("eof")
        self.buf += chunk

    def read_line(self, limit: int) -> bytes:
        """-> the line INCLUDING its terminator; _Wire('toolong') past `limit`."""
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                if i + 1 > limit:
                    raise _Wire("toolong")
                line = bytes(self.buf[:i + 1])
                del self.buf[:i + 1]
                return line
            if len(self.buf) > limit:
                raise _Wire("toolong")
            self._fill()

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_to_eof(self, cap: int) -> bytes:
        while True:
            if len(self.buf) > cap:
                raise _Wire("toolong")
            try:
                self._fill()
            except _Wire as e:
                if str(e) == "eof":
                    out = bytes(self.buf)
                    self.buf.clear()
                    return out
                raise


def _bare_line(line: bytes) -> bytes:
    """Strip exactly one CRLF; refuse bare CR/LF anywhere else and NUL."""
    if not line.endswith(b"\r\n"):
        raise Refusal("bad_request")
    body = line[:-2]
    if b"\r" in body or b"\n" in body or b"\x00" in body:
        raise Refusal("bad_request")
    return body


@dataclass
class Req:
    method: str
    target: str
    version: str
    headers: list                      # [(name, value)] value = OWS-stripped latin-1 text
    raw_values: dict                   # lowercase name -> raw value text after ':' (cred header strictness)
    body: bytes = b""

    def all(self, name: str) -> list:
        n = name.lower()
        return [v for k, v in self.headers if k.lower() == n]

    def one(self, name: str) -> Optional[str]:
        v = self.all(name)
        return v[0] if v else None


def _parse_request(rd: _Reader, body_limit: int) -> Req:
    try:
        line = _bare_line(rd.read_line(MAX_REQUEST_LINE))
        parts = line.split(b" ")
        if len(parts) != 3:
            raise Refusal("bad_request")
        try:
            method, target, version = (p.decode("ascii") for p in parts)
        except UnicodeDecodeError:
            raise Refusal("bad_request") from None
        if (not _TOKEN_RE.match(method) or method == "CONNECT" or version not in ("HTTP/1.1", "HTTP/1.0")
                or not target or any(ord(c) <= 32 or ord(c) == 127 for c in target)):
            raise Refusal("bad_request")
        headers, raw_values, total = [], {}, len(line)
        while True:
            hl = rd.read_line(MAX_HEADER_LINE)
            total += len(hl)
            if total > MAX_HEAD:
                raise Refusal("bad_request")
            if hl == b"\r\n":
                break
            body = _bare_line(hl)
            if len(headers) >= MAX_HEADERS or body[:1] in (b" ", b"\t"):
                raise Refusal("bad_request")           # header count cap; obs-fold
            name_b, sep, val_b = body.partition(b":")
            if not sep:
                raise Refusal("bad_request")
            try:
                name = name_b.decode("ascii")
            except UnicodeDecodeError:
                raise Refusal("bad_request") from None
            if not _TOKEN_RE.match(name) or any((c < 32 and c != 9) or c == 127 for c in val_b):
                raise Refusal("bad_request")
            val = val_b.decode("latin-1")
            headers.append((name, val.strip(" \t")))
            raw_values.setdefault(name.lower(), val)
        req = Req(method, target, version, headers, raw_values)
        for once in ("host", "x-pantheon-cred", "content-length"):
            if len(req.all(once)) > 1:
                raise Refusal("bad_request")
        if req.all("transfer-encoding") or req.all("upgrade") or len(req.all("host")) != 1:
            raise Refusal("bad_request")
        cl = req.one("content-length")
        if cl is not None:
            if not re.fullmatch(r"[0-9]{1,10}", cl):
                raise Refusal("bad_request")
            n = int(cl)
            if n > (body_limit(req) if callable(body_limit) else body_limit):
                raise Refusal("body_too_large")            # before reading any body
            req.body = rd.read_exact(n) if n else b""
        return req
    except _Wire:
        raise Refusal("bad_request") from None


def _split_target(req: Req) -> tuple[str, str]:
    """-> (path, query) from origin-form or absolute-form; authority must equal Host exactly."""
    t = req.target
    if "#" in t:
        raise Refusal("bad_request")
    if t.startswith("/"):
        rest = t
    else:
        m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)(.*)$", t)
        if not m or m.group(1).lower() not in ("http", "https") or "@" in m.group(2):
            raise Refusal("bad_request")
        if m.group(2) != (req.one("host") or ""):
            raise Refusal("bad_request")
        rest = m.group(3) or "/"
        if rest.startswith("?"):
            rest = "/" + rest
    path, _, query = rest.partition("?")
    return path, query


def _norm_host(raw: str) -> tuple[str, int]:
    """Host header -> (lowercase host, port). Refuses every smuggling shape."""
    if not raw or any(ord(c) > 126 or ord(c) <= 32 for c in raw) or "@" in raw or "%" in raw or raw.startswith("["):
        raise Refusal("bad_request")
    h = raw.lower()
    if h.count(":") > 1:
        raise Refusal("bad_request")
    port = 443
    if ":" in h:
        h, _, p = h.partition(":")
        if not re.fullmatch(r"[0-9]{1,5}", p) or not 1 <= int(p) <= 65535:
            raise Refusal("bad_request")
        port = int(p)
    if not h or h.endswith(".") or not re.fullmatch(r"[a-z0-9.-]+", h):
        raise Refusal("destination_denied")
    if _ip_like(h):
        raise Refusal("destination_denied")
    return h, port


def _is_public(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global and not (ip.is_multicast or ip.is_loopback or ip.is_link_local
                                      or ip.is_unspecified or ip.is_reserved or ip.is_private))


def _default_resolver(host: str, port: int) -> list:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out = []
    for fam, _t, _p, _c, sa in infos:
        if sa[0] not in out:
            out.append(sa[0])
    return out


def _default_peer_cred(conn) -> tuple:
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    pid, uid, gid = struct.unpack("iII", raw)
    return pid, uid, gid


def _send(conn, status: int, headers: list, body: bytes = b"", *, head_only: bool = False) -> None:
    reason = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Status"
    out = f"HTTP/1.1 {status} {reason}\r\n".encode("latin-1")
    for k, v in headers:
        out += k.encode("latin-1") + b": " + (v if isinstance(v, bytes) else v.encode("latin-1")) + b"\r\n"
    out += b"Connection: close\r\n\r\n"
    try:
        conn.settimeout(15.0)
        conn.sendall(out + (b"" if head_only else body))
    except (OSError, ValueError):
        pass


def _json_body(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def _send_json(conn, status: int, obj: Any = None) -> None:
    if status == 204:
        _send(conn, 204, [])
        return
    body = _json_body(obj)
    _send(conn, status, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))], body)


def _linger(conn) -> None:
    """Half-close, then drain a little so an early error isn't lost to an RST."""
    try:
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(0.5)
        total = 0
        while total < 65536:
            chunk = conn.recv(8192)
            if not chunk:
                break
            total += len(chunk)
    except (OSError, ValueError):
        pass


# ------------------------------------------------------------------------- redaction

def _forms(s: str) -> set:
    b = s.encode("utf-8")
    out = {b, urllib.parse.quote(s, safe="").encode(), urllib.parse.quote(s).encode(),
           urllib.parse.quote_plus(s).encode(), json.dumps(s)[1:-1].encode()}
    for enc in (base64.b64encode(b), base64.urlsafe_b64encode(b)):
        out.add(enc)
        out.add(enc.rstrip(b"="))
    return out


def build_patterns(value: str, header_value: str) -> list:
    """Every form of the value (and of the full injected header value) that must never leave."""
    pats = _forms(value) | _forms(header_value)
    raw = value.encode("utf-8")
    n = min(12, len(raw))
    if n:
        pats |= {raw[i:i + n] for i in range(len(raw) - n + 1)}
    return sorted((p for p in pats if p), key=lambda p: (-len(p), p))


def has_hit(blobs, patterns: list) -> bool:
    """True if any pattern occurs in any blob (bytes). The reflection guard: a hit is never redacted in place,
    because the position of a marker is itself an oracle for the value (T-6521)."""
    for b in blobs:
        if b and any(p in b for p in patterns):
            return True
    return False


def _provider_id_echoes(provider_id: str, value: str) -> bool:
    """T-6592 H1 / T-7740 (ii): does a "non-secret" provider id share a 12-byte window (or a whole encoded form)
    with the minted value, in any letter case? The id charset is [A-Za-z0-9_-], so ASCII case folding is exact.
    Floor, for recipe reviewers: overlaps shorter than 12 bytes and partial re-encodings are NOT detected; a
    provider whose ids legitimately share 12 or more bytes with its keys always refuses (mint, then revoke)."""
    pats = build_patterns(value, value)
    pid = provider_id.encode("utf-8")
    return has_hit([pid], pats) or has_hit([pid.lower()], [p.lower() for p in pats])


def _decode_body(body: bytes, encodings: list) -> bytes:
    toks = [t.strip().lower() for v in encodings for t in v.split(",") if t.strip()]
    toks = [t for t in toks if t != "identity"]
    if not toks:
        return body
    if len(toks) != 1 or toks[0] not in ("gzip", "x-gzip", "deflate"):
        raise Refusal("upstream_error")
    wbits_options = [31] if toks[0] != "deflate" else [zlib.MAX_WBITS, -zlib.MAX_WBITS]
    for wbits in wbits_options:
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(body, MAX_RESPONSE + 1)
            if len(out) > MAX_RESPONSE or d.unconsumed_tail:
                raise Refusal("upstream_error")
            if not d.eof:
                raise zlib.error("truncated")
            return out
        except zlib.error:
            continue
    raise Refusal("upstream_error")


# ----------------------------------------------------------------------- the proxy

class _ConnectionGate:
    """Thread-safe global and per-uid capacity accounting for accepted sockets."""

    def __init__(self, *, max_connections=MAX_CONNECTIONS, per_uid_connections=MAX_CONNECTIONS_PER_UID):
        self._max = int(max_connections)
        self._per_uid = int(per_uid_connections)
        self._total = 0
        self._by_uid = {}
        self._lock = threading.Lock()

    def try_acquire(self, uid: int) -> bool:
        with self._lock:
            if self._total >= self._max or self._by_uid.get(uid, 0) >= self._per_uid:
                return False
            self._total += 1
            self._by_uid[uid] = self._by_uid.get(uid, 0) + 1
            return True

    def release(self, uid: int) -> None:
        with self._lock:
            count = self._by_uid.get(uid, 0)
            if count <= 0:
                return
            self._total -= 1
            if count == 1:
                del self._by_uid[uid]
            else:
                self._by_uid[uid] = count - 1


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, handler, owner, plane):
        super().__init__("", handler, bind_and_activate=False)
        self.owner, self.plane = owner, plane
        self._path: Optional[str] = None
        self._stopped = False

    def bind_path(self, path: str, mode: int) -> None:
        try:
            st = os.lstat(path)
            if stat.S_ISSOCK(st.st_mode):
                os.unlink(path)
        except FileNotFoundError:
            pass
        self.socket.bind(path)
        os.chmod(path, mode)
        self.socket.listen(self.request_queue_size)
        self.server_address, self._path = path, path

    def adopt(self, sock) -> None:
        self.socket.close()
        self.socket = sock
        self.server_address = sock.getsockname()

    def process_request(self, request, client_address) -> None:
        """Shed over-cap sockets before allocating their worker thread."""
        try:
            _pid, uid, _gid = self.owner._peer_cred(request)
        except Exception:
            self.shutdown_request(request)
            return
        if not self.owner._connection_gate.try_acquire(uid):
            self.shutdown_request(request)
            return
        try:
            thread = threading.Thread(
                target=self._process_request_counted,
                args=(request, client_address, uid),
                daemon=self.daemon_threads,
            )
            thread.start()
        except Exception:
            self.owner._connection_gate.release(uid)
            self.shutdown_request(request)
            raise

    def _process_request_counted(self, request, client_address, uid: int) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.owner._connection_gate.release(uid)

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        super().shutdown()
        self.server_close()
        if self._path:
            try:
                os.unlink(self._path)
            except OSError:
                pass


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.server.owner._handle_conn(self.request, self.server.plane)


@dataclass
class Caller:
    seat: Optional[str]
    uid: int
    pid: int


class CredentialProxy:
    def __init__(self, credentials: CredentialSet, seats: Seats, store, *, state_dir, audit_path, notify_dir,
                 clock=None, resolver: Optional[Callable] = None, upstream_ssl_context=None,
                 admin_uids=(0,), upstream_timeout_s: float = 30.0, peer_cred: Optional[Callable] = None,
                 reaper_interval_s: float = REAPER_INTERVAL_S, templates=None,
                 runner_socket=DEFAULT_RUNNER_SOCKET, runner_peer_uid: Optional[int] = None,
                 recipes=None, verifications=None, verification_imap_factory=None, mail_imap_factory=None,
                 mail_smtp_factory=None, notify_approval_tier: bool = False):
        self.creds, self.seats, self.store = credentials, seats, store
        # T-7740 (a): add tier/kind to the approval_pending notification. Off by default: a relay older than T-7740
        # quarantines unknown keys, so this is turned on only after the relay that accepts them is deployed.
        self.notify_approval_tier = notify_approval_tier
        self.recipes = recipes                        # T-6593: None disables the fetch route (acquisitions_fetch_disabled)
        self.verifications = verifications            # T-6594: root-owned projection of the hand-curated register
        self._verification_imap_factory = verification_imap_factory
        self._mail_imap_factory = mail_imap_factory    # T-7512 transport seams (None: the stdlib TLS clients)
        self._mail_smtp_factory = mail_smtp_factory
        self._mail_sends: dict = {}       # cred ref -> [epoch of each recipient-send], persisted (rolling 24h cap)
        self.templates = templates                    # None disables B3 (templates_disabled)
        self._runner_socket = Path(runner_socket)
        self._runner_peer_uid = -1 if runner_peer_uid is None else int(runner_peer_uid)
        self._runs_inflight: dict = {}                # seat -> live template runs
        self.clock = clock or _SystemClock()
        self._resolver = resolver or _default_resolver
        self._ctx = upstream_ssl_context or self._default_ctx()
        self._admin_uids = frozenset(int(u) for u in admin_uids)
        self._upstream_timeout = float(upstream_timeout_s)
        self._fetch_clock = time.monotonic             # T-6593: the clock the fetch deadline reads (a test seam)
        self._peer_cred = peer_cred or _default_peer_cred
        self._connection_gate = _ConnectionGate()
        self._reaper_interval = reaper_interval_s
        self.state_dir = Path(state_dir)
        self.audit = Auditor(audit_path, self.clock)
        self.notify = Notifier(notify_dir, self.clock)
        self._lock = threading.RLock()
        self._acquisition_lock = threading.Lock()  # serializes state reservation + CAS/recovery as one protocol
        self._grants: dict = {}
        self._pending_withdrawals: dict = {}  # grant id -> closing audit fields, durable until appended
        self._requests: dict = {}
        self._acquisitions: dict = {}    # idempotency key -> AcquisitionRecord
        self._acquisition_by_receipt: dict = {}
        self._rate: dict = {}            # seat -> [monotonic stamps of grant creations]
        self._quarantine: dict = {}      # (seat, underlying credential ref) -> epoch of the reflection hit
        self._inflight: dict = {}        # seat -> count
        self._servers: list = []
        self._closed = False
        self._reaper: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._load_state()
        self._load_acquisition_state()
        self._load_mail_sends()
        self.audit.write("startup", reason=f"{len(self._grants)} grants, {len(self._requests)} requests loaded")
        self._flush_pending_withdrawals(best_effort=True)
        self._warn_stale_spend_guards()

    def _guard_fields(self, ref) -> dict:
        c = self.creds.get(ref) if isinstance(ref, str) else None
        return c.guard_audit() if c is not None else {}

    def _use_guard_fields(self, event: str, ref) -> dict:
        """Attach spend provenance only once a request is a billable `use`, including failed uses."""
        return self._guard_fields(ref) if event == "use" else {}

    def _warn_stale_spend_guards(self) -> None:
        """Warn once after immutable credential load; a config restart reloads and rechecks attestations."""
        now = self.clock.time()
        for ref in sorted(self.creds.refs()):
            g = self.creds.get(ref).spend_guard
            if g and g["kind"] in ("provider-limit", "budget-alert") and now - _parse_iso(g["verified_at"]) > SPEND_GUARD_STALE_S:
                self.audit.write("spend_guard_stale", cred=ref, **self._guard_fields(ref), verified_at=g["verified_at"])

    def _notify(self, event: str, **fields: Any) -> None:
        """Spool a notification; make a spool failure visible to the separate relay."""
        if not self.notify.emit(event, **fields):
            self.audit.write("notify_failed", reason=event, error="notify_spool_write_failed")

    @staticmethod
    def _default_ctx() -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def _subject(self, ref):
        """The credential or template a grant/request names (both expose cell, blast_radius, max_ttl_s,
        eligible_seats), else None."""
        if isinstance(ref, str) and ref.startswith("tmpl:"):
            return self.templates.get(ref) if self.templates is not None else None
        return self.creds.get(ref)

    # ------------------------------------------------------------------ state
    def _load_state(self) -> None:
        now_wall, now_mono = self.clock.time(), self.clock.monotonic()
        doc = self._read_state("grants.json")
        try:
            for q in doc.get("quarantine", []):
                if not (isinstance(q["seat"], str) and isinstance(q["cred"], str)):
                    raise TypeError("quarantine entry")
                self._quarantine[(q["seat"], q["cred"])] = _parse_iso(q["at"])
        except (KeyError, ValueError, TypeError):
            raise PolicyError("state file grants.json is malformed") from None
        for r in doc.get("grants", []):
            try:
                exp = _parse_iso(r["expires_at"])
                g = Grant(r["grant_id"], r["seat"], int(r["uid"]), r["cred"], r["decision"], r.get("request_id"),
                          r.get("reason", ""), _parse_iso(r["issued_at"]), exp, now_mono + max(0.0, exp - now_wall),
                          int(r.get("uses", 0)))
            except (KeyError, ValueError, TypeError):
                raise PolicyError("state file grants.json is malformed") from None
            if self._subject(g.cred) is None:
                self.audit.write("lease_revoked", seat=g.seat, uid=g.uid, cred=g.cred, grant_id=g.grant_id,
                                 error="credential_no_longer_configured")
            elif exp <= now_wall:
                self.audit.write("lease_expired", seat=g.seat, uid=g.uid, cred=g.cred, grant_id=g.grant_id)
            else:
                self._grants[g.grant_id] = g
        withdrawals = doc.get("withdrawals", [])
        if not isinstance(withdrawals, list):
            raise PolicyError("state file grants.json is malformed")
        for r in withdrawals:
            try:
                if (not isinstance(r, dict)
                        or set(r) != {"grant_id", "seat", "uid", "cred", "request_id"}
                        or not isinstance(r["grant_id"], str) or not _GRANT_ID_RE.match(r["grant_id"])
                        or not isinstance(r["seat"], str) or not _SEAT_RE.match(r["seat"])
                        or not _is_int(r["uid"]) or r["uid"] < 0
                        or not isinstance(r["cred"], str)
                        or (canonical_ref(r["cred"]) != r["cred"]
                            and _TMPL_REF_RE.fullmatch(r["cred"]) is None)
                        or (r["request_id"] is not None
                            and (not isinstance(r["request_id"], str)
                                 or not _REQ_ID_RE.match(r["request_id"])))):
                    raise TypeError
            except (KeyError, TypeError):
                raise PolicyError("state file grants.json is malformed") from None
            if r["grant_id"] in self._grants or r["grant_id"] in self._pending_withdrawals:
                raise PolicyError("state file grants.json is malformed")
            self._pending_withdrawals[r["grant_id"]] = dict(r)
        doc = self._read_state("requests.json")
        for r in doc.get("requests", []):
            try:
                created = _parse_iso(r["created_at"])
                rec = PendingRequest(r["request_id"], r["seat"], int(r["uid"]), r["cred"], int(r["ttl_s"]),
                                     r.get("reason", ""), created,
                                     deadline_mono=now_mono + max(0.0, created + REQUEST_TTL_S - now_wall),
                                     state=r["state"], grant_id=r.get("grant_id"),
                                     decided_epoch=None if r.get("decided_at") is None
                                     else _parse_iso(r["decided_at"]))
            except (KeyError, ValueError, TypeError):
                raise PolicyError("state file requests.json is malformed") from None
            if rec.state not in ("pending", "approved", "denied", "expired"):
                raise PolicyError("state file requests.json is malformed")
            rec.decided_mono = now_mono
            self._requests[rec.request_id] = rec
        # T-6540 backstop: a crash between revokes (or a pre-fix state) can leave the quarantine beside a live
        # pre-hit grant. Equal epochs count as post-hit, the same rule as _try_resolve (a post-hit approval).
        swept = False
        for g in list(self._grants.values()):
            q_hit = self._quarantine.get((g.seat, self._under(g.cred)))
            if q_hit is not None and g.issued_epoch < q_hit:
                swept = self._revoke_nopersist(g, "value_reflected", "value_reflected_reload") or swept
        if swept:       # after requests load: _persist writes both files
            self._persist()

    def _read_state(self, name: str) -> dict:
        p = self.state_dir / name
        if not p.exists() and not p.is_symlink():
            return {}
        try:
            doc = _loads(_read_file(p, MAX_STATE_BYTES))
        except (ValueError, UnicodeDecodeError):
            raise PolicyError(f"state file {name} is not valid JSON") from None
        if not isinstance(doc, dict):
            raise PolicyError(f"state file {name} is malformed")
        return doc

    def _load_acquisition_state(self) -> None:
        doc = self._read_state("acquisitions.json")
        if not doc:
            return
        if doc.get("schema") != SCHEMA_ACQUISITION_STATE or not isinstance(doc.get("acquisitions"), list):
            raise PolicyError("state file acquisitions.json is malformed")
        try:
            for raw in doc["acquisitions"]:
                legacy = set(AcquisitionRecord.LEGACY_FIELDS)
                # A T-6591 file, a T-6593 fetched file, or a lifecycle-aware fetched file.
                fetched_fields = legacy | {"source", "recipe", "params_digest"}
                lifecycle_fields = fetched_fields | {"provider_key_id", "prior_provider_key_id",
                                                      "provider_revoke_state"}
                if not isinstance(raw, dict) or set(raw) not in (legacy, fetched_fields, lifecycle_fields):
                    raise TypeError
                rec = AcquisitionRecord(**raw)
                if rec.source == "interactive":
                    fetched_ok = rec.recipe is None and rec.params_digest is None
                else:
                    fetched_ok = (rec.source == "fetched" and isinstance(rec.recipe, str)
                                  and _RECIPE_REF_RE.match(rec.recipe) is not None
                                  and isinstance(rec.params_digest, str)
                                  and _PARAMS_DIGEST_RE.match(rec.params_digest) is not None
                                  and rec.exposed_at_acquisition is False and rec.operation != "revert")
                    if rec.provider_key_id is not None:
                        fetched_ok = (fetched_ok
                                      and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rec.provider_key_id) is not None
                                      and (rec.prior_provider_key_id is None or re.fullmatch(
                                          r"[A-Za-z0-9_-]{1,128}", rec.prior_provider_key_id) is not None)
                                      and rec.provider_revoke_state in (
                                          None, "pending_old", "old_revoked", "new_revoked", "cleanup_failed",
                                          "late_store_old_revoked"))
                    elif rec.prior_provider_key_id is not None or rec.provider_revoke_state is not None:
                        fetched_ok = False
                if (not fetched_ok or not _ACQUISITION_RECEIPT_RE.match(rec.acquisition_receipt_id)
                        or not _IDEMPOTENCY_KEY_RE.match(rec.idempotency_key)
                        or rec.operation not in ("create", "replace", "revert")
                        or canonical_ref(rec.cred) != rec.cred
                        or rec.state not in ("prepared", "store_written", "audit_complete", "complete",
                                             "partial", "conflict", "fetching")
                        or rec.error not in (None, "store_unavailable", "version_conflict", "state_unavailable",
                                             "audit_unavailable", "result_version_mismatch", "marker_mismatch",
                                             "fetch_failed")):
                    raise TypeError
                self._acquisitions[rec.idempotency_key] = rec
                self._acquisition_by_receipt[rec.acquisition_receipt_id] = rec
        except (TypeError, ValueError):
            raise PolicyError("state file acquisitions.json is malformed") from None

    def _persist_acquisitions(self) -> None:
        with self._lock:
            records = [r.record() for r in self._acquisitions.values()]
        _atomic_write(self.state_dir, "acquisitions.json",
                      _json_body({"schema": SCHEMA_ACQUISITION_STATE, "acquisitions": records}))

    def _load_mail_sends(self) -> None:
        """T-7512: the persisted per-recipient send stamps. Malformed fails the start closed, like the other state."""
        path = self.state_dir / "mail_sends.json"
        if not path.exists() and not path.is_symlink():
            return
        doc = self._read_state("mail_sends.json")      # present: every shape, `{}` included, must validate
        sends = doc.get("sends")
        try:
            if set(doc) != {"schema", "sends"} or doc["schema"] != SCHEMA_MAIL_SENDS or not isinstance(sends, dict):
                raise TypeError
            out = {}
            for ref, stamps in sends.items():
                if canonical_ref(ref) != ref or not isinstance(stamps, list) or len(stamps) > 4096:
                    raise TypeError
                out[ref] = [_parse_iso(t) for t in stamps if isinstance(t, str)]
                if len(out[ref]) != len(stamps):
                    raise TypeError
        except (TypeError, ValueError, AttributeError):
            raise PolicyError("state file mail_sends.json is malformed") from None
        self._mail_sends = out

    def _mail_reserve(self, ref: str, count: int, cap: int) -> int:
        """Reserve `count` recipient-sends inside the rolling 24h window and persist BEFORE any SMTP byte.
        A full window refuses the whole send; a failed persist refuses it too (nothing is partially sent).
        A stamp in the future (wall clock stepped back) still counts, so the cap fails closed."""
        now = self.clock.time()
        with self._lock:
            stamps = [t for t in self._mail_sends.get(ref, []) if now - t < MAIL_SEND_WINDOW_S]
            if len(stamps) + count > cap:
                raise Refusal("rate_limited", reason="daily_cap")
            updated = dict(self._mail_sends)
            updated[ref] = stamps + [now] * count
            doc = {"schema": SCHEMA_MAIL_SENDS,
                   "sends": {r: [_iso(t) for t in v] for r, v in sorted(updated.items())}}
            try:
                _atomic_write(self.state_dir, "mail_sends.json", _json_body(doc))
            except OSError:
                raise Refusal("state_unavailable") from None
            self._mail_sends = updated
            return len(updated[ref])

    def _persist(self) -> None:
        with self._lock:
            grants = [g.record() for g in self._grants.values() if not g.ended]
            withdrawals = [dict(r) for _, r in sorted(self._pending_withdrawals.items())]
            reqs = [r.record() for r in self._requests.values()]
            quar = [{"seat": s, "cred": c, "at": _iso(at)} for (s, c), at in sorted(self._quarantine.items())]
        try:
            _atomic_write(self.state_dir, "grants.json",
                          _json_body({"schema": SCHEMA_STATE, "grants": grants, "quarantine": quar,
                                      "withdrawals": withdrawals}))
            _atomic_write(self.state_dir, "requests.json",
                          _json_body({"schema": SCHEMA_STATE, "requests": reqs}))
        except OSError:
            log.error("state write failed")

    # ---------------------------------------------------------------- grants
    def _grant_dead(self, g: Grant) -> bool:
        return (g.ended is not None or self.clock.time() >= g.expires_epoch
                or self.clock.monotonic() >= g.deadline_mono)

    def _end_if_expired(self, g: Grant) -> None:
        """Mark an expired grant ended (once), abort its flights, audit lease_expired."""
        with self._lock:
            if g.ended is None and self._grant_dead(g):
                g.ended, g.ended_mono = "expired", self.clock.monotonic()
                self._abort_flights(g)
                self.audit.write("lease_expired", seat=g.seat, uid=g.uid, cred=g.cred, grant_id=g.grant_id)
                self._persist()

    def _abort_flights(self, g: Grant) -> None:
        for s in list(g.inflight):
            _abort(s)

    def _revoke_nopersist(self, g: Grant, by: str, reason: Optional[str] = None) -> bool:
        """End a live grant in memory and audit it. Caller holds the lock and persists (T-6540: a batch of
        revokes is one snapshot, so no crash window sits between two of them)."""
        if g.ended is not None:
            return False
        if self._grant_dead(g):
            g.ended, g.ended_mono = "expired", self.clock.monotonic()
            self._abort_flights(g)
            self.audit.write("lease_expired", seat=g.seat, uid=g.uid, cred=g.cred, grant_id=g.grant_id)
            return False
        g.ended, g.ended_mono = "revoked", self.clock.monotonic()
        g.revoked_epoch, g.revoked_by = self.clock.time(), by
        self._abort_flights(g)
        self.audit.write("lease_revoked", seat=g.seat, uid=g.uid, cred=g.cred, grant_id=g.grant_id,
                         reason=reason or f"revoked by {by}")
        return True

    def _revoke(self, g: Grant, by: str) -> bool:
        with self._lock:
            was_live = g.ended is None
            if not self._revoke_nopersist(g, by):
                if was_live and g.ended == "expired":
                    self._persist()
                return False
            self._persist()
            return True

    def _under(self, ref: str) -> str:
        """The underlying credential a grant ref stands on (a template's credential; a credential itself)."""
        if isinstance(ref, str) and ref.startswith("tmpl:"):
            t = self.templates.get(ref) if self.templates is not None else None
            return t.cred if t is not None else ref
        return ref

    def _void_request(self, rec: PendingRequest, reason: str) -> None:
        """Move a pending ask to the terminal state "expired" (the one every reader already accepts), audited
        with the reason. Caller holds the lock and persists. No grant is minted and nothing lifts quarantine."""
        rec.state, rec.decided_epoch, rec.decided_mono = "expired", self.clock.time(), self.clock.monotonic()
        self.audit.write("request_expired", seat=rec.seat, uid=rec.uid, cred=rec.cred,
                         request_id=rec.request_id, reason=reason)

    def _on_reflection(self, *, seat: str, uid: int, pid, under: str, grant: Optional[Grant], side: str,
                       plane: str, **ctx: Any) -> None:
        """The single reaction to a reflection hit on either plane (T-6521): quarantine (seat, credential), revoke
        every live grant the seat holds on it (template grants included), then audit and notify. The quarantine, the
        voids and the revokes are persisted in one snapshot before the hit-path request_expired and value_reflected
        audit writes. The lease_revoked and lease_expired writes made by _revoke_nopersist still run BEFORE that
        persist, inside the lock (a programming error there leaves the quarantine in memory only; known, tracked
        separately). After the persist, audit-unavailable refusals are best effort and programming errors
        propagate, but the above-bar notify is emitted in a finally so the human is always told (P1).
        Nothing here carries value bytes or a hit position."""
        with self._lock:
            self._quarantine[(seat, under)] = self.clock.time()
            # T-6537/T-6539: finish every safety mutation and its one persist before best-effort audit writes.
            # An ask filed before the hit must never become a grant, even if an audit append is unavailable.
            voided_recs = []
            for rec in list(self._requests.values()):
                if rec.state == "pending" and rec.seat == seat and self._under(rec.cred) == under:
                    rec.state, rec.decided_epoch = "expired", self.clock.time()
                    rec.decided_mono = self.clock.monotonic()
                    voided_recs.append(rec)
            for g in list(self._grants.values()):
                if g.seat == seat and self._under(g.cred) == under:
                    self._revoke_nopersist(g, "value_reflected")
            self._persist()     # T-6540: one snapshot holds the quarantine, the voids and every revoke
        voided = [rec.request_id for rec in voided_recs]
        gid = grant.grant_id if grant is not None else None
        tmpl = {"template": ctx["template"]} if ctx.get("template") else {}
        try:
            for rec in voided_recs:
                try:
                    self.audit.write("request_expired", seat=rec.seat, uid=rec.uid, cred=rec.cred,
                                     request_id=rec.request_id, reason="value_reflected")
                except Refusal:     # defensive: a future critical write may refuse; today's best-effort write never does
                    log.error("request_expired audit failed")
            try:
                self.audit.write("value_reflected", seat=seat, uid=uid, pid=pid, cred=under, grant_id=gid,
                                 status=403, error="value_reflected", side=side, plane=plane,
                                 voided_request_ids=voided, **ctx)
            except Refusal:         # defensive: see above
                log.error("value_reflected audit failed")
        finally:
            self._notify("value_reflected", seat=seat, cred=under, grant_id=gid, above_bar=True, side=side,
                         plane=plane, voided_request_ids=voided, **tmpl)

    def _live_grant(self, seat: str, cred: str) -> Optional[Grant]:
        with self._lock:
            for g in list(self._grants.values()):
                if g.seat == seat and g.cred == cred:
                    self._end_if_expired(g)
                    if g.ended is None:
                        return g
        return None

    def _grant_error(self, g: Grant) -> Optional[str]:
        self._end_if_expired(g)
        if g.ended == "revoked":
            return "lease_revoked"
        if g.ended == "expired":
            return "lease_expired"
        return None

    def _require_grant(self, seat: str, cred: str) -> Grant:
        g = self._live_grant(seat, cred)
        if g:
            return g
        with self._lock:
            ended = [x for x in self._grants.values() if x.seat == seat and x.cred == cred and x.ended]
        if ended:
            last = max(ended, key=lambda x: x.ended_mono)
            raise Refusal("lease_revoked" if last.ended == "revoked" else "lease_expired")
        raise Refusal("no_grant")

    def _new_grant(self, caller_seat: str, uid: int, cred: str, ttl_s: int, decision: str,
                   request_id: Optional[str], reason: str) -> Grant:
        now_w, now_m = self.clock.time(), self.clock.monotonic()
        g = Grant("g_" + secrets.token_hex(12), caller_seat, uid, cred, decision, request_id, reason,
                  now_w, now_w + ttl_s, now_m + ttl_s)
        with self._lock:
            self._grants[g.grant_id] = g
            self._persist()
        return g

    def _request_dead(self, rec: PendingRequest) -> bool:
        """A pending ask is over after 24h by the wall clock OR the monotonic clock, whichever is first."""
        return (self.clock.time() >= rec.created_epoch + REQUEST_TTL_S
                or self.clock.monotonic() >= rec.deadline_mono)

    def _discard_grant(self, g: Grant, *, issued: bool) -> None:
        """Withdraw an undelivered grant; if its grant_issued landed, retain a closing record.

        issued is explicit: True only when the grant_issued audit write succeeded. A grant whose
        opening record never reached the audit had no authority the audit knows of, so it needs no
        closing record and queues nothing (otherwise every poll or sweep during an outage would
        queue one more withdrawal without bound).

        For an issued grant, close semantics are AT-LEAST-ONCE: the entry is queued durably in
        grants.json before the lease_revoked append, and removed (and re-persisted) only after it.
        A crash between the append and that pop-persist leaves the entry queued, so a restart can
        emit a second lease_revoked for that issued grant."""
        with self._lock:
            self._abort_flights(g)
            self._grants.pop(g.grant_id, None)
            if issued:
                self._pending_withdrawals[g.grant_id] = {
                    "grant_id": g.grant_id,
                    "seat": g.seat,
                    "uid": g.uid,
                    "cred": g.cred,
                    "request_id": g.request_id,
                }
            self._persist()
        if issued:
            self._flush_pending_withdrawals(best_effort=True)

    def _flush_pending_withdrawals(self, *, best_effort: bool) -> None:
        """Append every deferred close, retaining failed entries for the next recovery gate.

        The lock is held across the appends and the pops, so concurrent gates (thread-per-connection,
        retried 503s) cannot both close the same withdrawal. Lock order is _lock then audit._lock,
        as in _revoke_nopersist. A failed append leaves that entry queued. All closed entries are
        popped and persisted once, in a finally, so a mid-flush failure still records the closes
        already appended.

        Semantics are AT-LEAST-ONCE across a crash: dying between an append and the persist
        yields a second lease_revoked on restart for that issued grant."""
        with self._lock:
            closed = []
            try:
                for gid, rec in sorted(self._pending_withdrawals.items()):
                    try:
                        self.audit.write("lease_revoked", critical=True,
                                         reason="withdrawn before delivery: audit_unavailable", **dict(rec))
                    except Refusal:
                        if best_effort:
                            return
                        raise
                    closed.append(gid)
            finally:
                if closed:
                    for gid in closed:
                        self._pending_withdrawals.pop(gid, None)
                    self._persist()

    def _audit_gate(self) -> None:
        """Recover the auditor, then close every grant withdrawn during the outage."""
        self.audit.gate()
        self._flush_pending_withdrawals(best_effort=False)

    def _rate_ok(self, seat: str) -> bool:
        now = self.clock.monotonic()
        with self._lock:
            stamps = [t for t in self._rate.get(seat, []) if now - t < 3600.0]
            self._rate[seat] = stamps
            return len(stamps) < GRANT_RATE_PER_HOUR

    def _rate_note(self, seat: str) -> None:
        with self._lock:
            self._rate.setdefault(seat, []).append(self.clock.monotonic())

    # ----------------------------------------------------------- approvals
    def _try_resolve(self, rec: PendingRequest) -> None:
        """Pending request -> read the store record; apply it once (single-use)."""
        with self._lock:
            if rec.state != "pending":
                return
            if self._request_dead(rec):
                rec.state, rec.decided_epoch, rec.decided_mono = "expired", self.clock.time(), self.clock.monotonic()
                self.audit.write("request_expired", seat=rec.seat, uid=rec.uid, cred=rec.cred,
                                 request_id=rec.request_id)
                self._persist()
                return
        try:
            decision = self.store.approval(rec.request_id)
        except StoreError:
            self.audit.write("store_error", seat=rec.seat, uid=rec.uid, cred=rec.cred, request_id=rec.request_id,
                             error="store_unavailable")
            return
        if decision not in ("approve", "deny"):
            return
        with self._lock:
            if rec.state != "pending" or self._request_dead(rec):
                return
            # Quarantine and voids are one in-memory change and one persist snapshot (two files, grants then
            # requests), so a persisted quarantine normally has its voids. This is the backstop for a crash
            # between the two writes or a pre-fix state. Equal epochs count as post-hit by design: they need a
            # same-millisecond ask plus that crash (accepted, T-6537; the lift test below uses the same rule).
            q_hit = self._quarantine.get((rec.seat, self._under(rec.cred)))
            if q_hit is not None and rec.created_epoch < q_hit:
                # T-6537 backstop: an ask filed before the hit is dead whatever the decision; only an ask
                # filed after the hit can lift the quarantine
                self._void_request(rec, "value_reflected")
                self._persist()
                return
            cred = self._subject(rec.cred)
            now_w = self.clock.time()
            rec.decided_epoch, rec.decided_mono = now_w, self.clock.monotonic()
            if decision == "deny" or cred is None:
                rec.state = "denied"
                self._persist()
                self.audit.write("approval_denied", seat=rec.seat, uid=rec.uid, cred=rec.cred,
                                 request_id=rec.request_id, decision="operator", reason=rec.reason)
                self._notify("approval_denied", seat=rec.seat, cred=rec.cred, decision="operator",
                             ttl_s=rec.ttl_s, reason=rec.reason, request_id=rec.request_id)
                return
            rec.state = "approved"
            existing = self._live_grant(rec.seat, rec.cred)
            matrix = {"blast_radius": cred.blast_radius, "cell": "ask"}
            minted = None
            issued = False      # True only once grant_issued actually landed in the audit
            try:    # fail closed: the approval is consumed only once both records are appended
                if existing is not None:
                    rec.grant_id = existing.grant_id      # one live grant per (seat, cred); never a second
                else:
                    minted = self._new_grant(rec.seat, rec.uid, rec.cred, rec.ttl_s, "operator", rec.request_id,
                                             rec.reason)
                    rec.grant_id = minted.grant_id
                    self.audit.write("grant_issued", critical=True, seat=rec.seat, uid=rec.uid, cred=rec.cred,
                                     grant_id=minted.grant_id, request_id=rec.request_id, decision="operator",
                                     reason=rec.reason, matrix=matrix, **self._guard_fields(rec.cred))
                    issued = True
                self.audit.write("approval_granted", critical=True, seat=rec.seat, uid=rec.uid, cred=rec.cred,
                                 grant_id=rec.grant_id, request_id=rec.request_id, decision="operator",
                                 reason=rec.reason, matrix=matrix, **self._guard_fields(rec.cred))
            except Refusal:
                rec.state, rec.grant_id, rec.decided_epoch = "pending", None, None
                if minted is not None:
                    self._discard_grant(minted, issued=issued)
                self._persist()
                raise
            q_at = self._quarantine.get((rec.seat, self._under(rec.cred)))
            if q_at is not None and rec.created_epoch >= q_at:   # only an ask filed after the hit lifts it
                del self._quarantine[(rec.seat, self._under(rec.cred))]
            self._persist()
            self._notify("approval_granted", seat=rec.seat, cred=rec.cred, decision="operator",
                         ttl_s=rec.ttl_s, reason=rec.reason, request_id=rec.request_id, grant_id=rec.grant_id)

    def sweep(self) -> None:
        """Expire grants and requests, prune old records, pick up approvals."""
        pending = []
        with self._lock:
            now_m = self.clock.monotonic()
            for g in list(self._grants.values()):
                self._end_if_expired(g)
                if g.ended and now_m - g.ended_mono > ENDED_RETENTION_S:
                    del self._grants[g.grant_id]
            for rec in list(self._requests.values()):
                if rec.state == "pending":
                    pending.append(rec)
                elif now_m - rec.decided_mono > FINISHED_REQUEST_RETENTION_S:
                    del self._requests[rec.request_id]
        for rec in pending:
            try:
                self._try_resolve(rec)
            except Refusal:
                pass                                       # audit degraded: stays pending, retried next sweep
        self._flush_pending_withdrawals(best_effort=True)  # poll-path recovery closes promptly

    # ---------------------------------------------------------- connection
    def _handle_conn(self, conn, plane: str) -> None:
        try:
            try:
                pid, uid, _gid = self._peer_cred(conn)
            except Exception:
                return
            if plane == "admin":
                caller = Caller("admin", uid, pid) if uid in self._admin_uids else None
            else:
                seat = self.seats.seat_for_uid(uid)
                caller = Caller(seat, uid, pid) if seat else None
            if caller is None:
                self.audit.write("use_denied", uid=uid, pid=pid, error="unknown_caller")
                _send_json(conn, 403, {"error": "unknown_caller"})
                return
            self._serve(conn, plane, caller)
        except Exception as exc:                          # never stringify: fixed text only
            log.error("handler failure: %s", type(exc).__name__)
            try:
                _send_json(conn, 500, {"error": "internal_error"})
            except Exception:
                pass
        finally:
            _linger(conn)

    def _serve(self, conn, plane: str, caller: Caller) -> None:
        rd = _Reader(conn)
        response_flights = []
        try:
            req = _parse_request(rd, self._body_limit if plane == "data" else MAX_CONTROL_BODY)
            path, query = _split_target(req)
            host_raw = (req.one("host") or "").lower()
            if plane == "admin":
                status, obj = self._admin(caller, req, path)
            elif host_raw == CONTROL_HOST:
                if len(req.body) > MAX_CONTROL_BODY and path not in ("/v1/runs", "/v1/acquisitions",
                                                                     TELEGRAM_CONTROL_PATH,
                                                                     MAIL_SEND_CONTROL_PATH):
                    raise Refusal("body_too_large")
                status, obj = self._control(caller, req, path, query, response_conn=conn,
                                            response_flights=response_flights)
            else:
                self._data(conn, caller, req, path, query)
                return
            _send_json(conn, status, obj)
        except Refusal as r:
            _send_json(conn, r.status, {"error": r.code, **r.extra})
        finally:
            if response_flights:
                with self._lock:
                    for grant in response_flights:
                        grant.inflight.discard(conn)

    @staticmethod
    def _body_limit(req: Req) -> int:
        """Choose a bounded body limit from the data-socket control route before reading body bytes."""
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == "/v1/runs"):
            return MAX_RUN_BODY
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == "/v1/acquisitions"):
            return MAX_ACQUISITION_BODY
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == TELEGRAM_CONTROL_PATH):
            return MAX_TELEGRAM_BODY
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == VERIFICATION_CONTROL_PATH):
            return MAX_CONTROL_BODY
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == MAIL_SEND_CONTROL_PATH):
            return MAX_MAIL_SEND_BODY
        if (req.method == "POST" and (req.one("host") or "").lower() == CONTROL_HOST
                and req.target.split("?", 1)[0] == MAIL_INBOX_CONTROL_PATH):
            return MAX_CONTROL_BODY
        return MAX_BODY

    # ----------------------------------------------------------- control plane
    @staticmethod
    def _body_obj(req: Req) -> dict:
        try:
            obj = _loads(req.body) if req.body else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise Refusal("bad_request") from None
        if not isinstance(obj, dict):
            raise Refusal("bad_request")
        return obj

    def _control(self, caller: Caller, req: Req, path: str, query: str = "", *, response_conn=None,
                 response_flights=None):
        m, parts = req.method, path.split("/")
        if path == TELEGRAM_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._telegram_send_message(caller, req, query)
        if path == GITHUB_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._github_create_repo(caller, req, query)
        if path == "/v1/acquisitions":
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._acquire(caller, req)
        if path == FETCH_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._fetch_acquire(caller, req)
        if path == VERIFICATION_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            if response_conn is None or response_flights is None:
                raise Refusal("internal_error")
            return self._verification_read(caller, req, query, response_conn, response_flights)
        if path == MAIL_INBOX_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            if response_conn is None or response_flights is None:
                raise Refusal("internal_error")
            return self._mail_inbox(caller, req, query, response_conn, response_flights)
        if path == MAIL_SEND_CONTROL_PATH:
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._mail_send(caller, req, query)
        if path == "/v1/whoami":
            if m != "GET":
                raise Refusal("bad_request", 405)
            return 200, {"seat": caller.seat, "uid": caller.uid}
        if path == "/v1/grants":
            if m == "GET":
                with self._lock:
                    live = [g for g in list(self._grants.values()) if g.seat == caller.seat]
                    out = []
                    for g in live:
                        self._end_if_expired(g)
                        if g.ended is None:
                            out.append(g.public())
                return 200, {"grants": out}
            if m == "POST":
                return self._grant_create(caller, req)
            raise Refusal("bad_request", 405)
        if len(parts) == 4 and parts[:3] == ["", "v1", "grants"]:
            if m != "DELETE":
                raise Refusal("bad_request", 405)
            with self._lock:
                g = self._grants.get(parts[3])
            if not g or g.seat != caller.seat or not self._revoke(g, caller.seat):
                raise Refusal("not_found")
            return 204, None
        if len(parts) == 4 and parts[:3] == ["", "v1", "requests"]:
            if m != "GET":
                raise Refusal("bad_request", 405)
            return self._poll(caller, parts[3])
        if path == "/v1/templates":
            if m != "GET":
                raise Refusal("bad_request", 405)
            if self.templates is None:
                raise Refusal("templates_disabled")
            return 200, {"templates": self.templates.list_for(caller.seat)}
        if path == "/v1/runs":
            if self.templates is None:
                raise Refusal("templates_disabled")
            if m != "POST":
                raise Refusal("bad_request", 405)
            return self._runs(caller, req)
        raise Refusal("not_found")

    def _acquire(self, caller: Caller, req: Req):
        """A-2(2) write-only acquisition on the mapped-UID data control route."""
        self._audit_gate()
        obj = self._body_obj(req)
        operation = obj.get("operation")
        common = {"operation", "cred", "expected_version", "idempotency_key"}
        wanted = common | ({"replacement_receipt_id"} if operation == "revert" else {"value"})
        if operation not in ("create", "replace", "revert") or set(obj) != wanted:
            raise Refusal("bad_request")
        raw_ref, expected, idem = obj.get("cred"), obj.get("expected_version"), obj.get("idempotency_key")
        ref = canonical_ref(raw_ref)
        if (ref is None or ref != raw_ref or not _is_int(expected) or expected < 0
                or not isinstance(idem, str) or not _IDEMPOTENCY_KEY_RE.match(idem)):
            raise Refusal("bad_request")
        replacement = obj.get("replacement_receipt_id")
        value = obj.get("value")
        if operation == "create" and expected != 0:
            raise Refusal("bad_request")
        if operation == "replace" and expected < 1:
            raise Refusal("bad_request")
        if operation == "revert":
            if expected < 1 or not isinstance(replacement, str) or not _ACQUISITION_RECEIPT_RE.match(replacement):
                raise Refusal("bad_request")
        elif (not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_ACQUISITION_VALUE):
            raise Refusal("bad_request")
        cred = self.creds.get(ref)
        if (cred is None or cred.tier != "agent-managed" or caller.seat not in cred.eligible_seats
                or (cred.mailbox is not None and caller.seat in cred.writer_excluded_seats())):
            self.audit.write("acquisition_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=ref, operation=operation, error="acquisition_denied")
            raise Refusal("acquisition_denied")
        cmd = AcquisitionCommand(operation, ref, expected, idem, value, replacement)
        with self._acquisition_lock:
            return self._acquire_locked(cmd, caller)

    def _acquire_locked(self, cmd: AcquisitionCommand, caller: Caller):
        idem, ref, operation, expected = (cmd.idempotency_key, cmd.cred, cmd.operation, cmd.expected_version)
        with self._lock:
            prior = self._acquisitions.get(idem)
        if prior is not None:
            if not self._same_acquisition(prior, cmd, caller):
                raise Refusal("idempotency_conflict")
            if prior.state == "complete":
                self.audit.write("acquisition_replayed", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                                 original_pid=prior.pid, cred=ref, operation=operation,
                                 acquisition_receipt_id=prior.acquisition_receipt_id,
                                 expected_version=expected, result_version=prior.result_version,
                                 idempotency_key=idem, acquisition_state="complete",
                                 **self._fetch_audit(prior))
                return 200, self._acquisition_public(prior, True)
            return self._resume_acquisition(prior, cmd, caller)
        recovered = self._recover_unpersisted(cmd, caller)
        if recovered is not None:
            return recovered
        return self._start_acquisition(cmd, caller)

    @staticmethod
    def _same_acquisition(rec: AcquisitionRecord, cmd: AcquisitionCommand, caller: Caller) -> bool:
        # The value is intentionally absent: a completed replay ignores newly supplied value bytes because
        # equality cannot be checked without retaining a forbidden value-derived digest.
        # T-6593: source, recipe and params digest are part of the identity, so an interactive command can
        # never complete, resume or replay a fetched record with its own value (or the reverse).
        # T-7841: pid is attribution only (T-6591): kernel-derived seat+uid are the authorization, and the
        # original CLI process has usually exited by the time a replay arrives. The record keeps the original
        # pid; replay/resume/recovery audit rows name both (pid, original_pid).
        same = (rec.operation, rec.cred, rec.expected_version, rec.replacement_receipt_id,
                rec.seat, rec.uid, rec.source, rec.recipe, rec.params_digest
                ) == (cmd.operation, cmd.cred, cmd.expected_version, cmd.replacement_receipt_id,
                      caller.seat, caller.uid, cmd.source, cmd.recipe, cmd.params_digest)
        return same

    @staticmethod
    def _acquisition_public(rec: AcquisitionRecord, replayed: bool) -> dict:
        out = {"acquisition_receipt_id": rec.acquisition_receipt_id, "operation": rec.operation,
               "cred": rec.cred, "version": rec.result_version, "prior_version": rec.prior_version,
               "source_version": rec.source_version, "seat": rec.seat, "uid": rec.uid, "pid": rec.pid,
               "exposed_at_acquisition": rec.exposed_at_acquisition,
               "rotation_needed": rec.rotation_needed,
               "rotation_by_brokered_minting": rec.rotation_by_brokered_minting,
               "replayed": replayed}
        if rec.source == "fetched":          # receipt metadata only: nothing from the provider's response
            out.update(source=rec.source, recipe=rec.recipe)
            if rec.provider_key_id is not None:
                out["provider_key_id"] = rec.provider_key_id
                out["prior_provider_key_id"] = rec.prior_provider_key_id
        return out

    @staticmethod
    def _fetch_audit(rec: AcquisitionRecord) -> dict:
        """Extra audit fields for a fetched record; {} for an interactive one, so its audit lines are unchanged."""
        if rec.source != "fetched":
            return {}
        return {"acquisition_source": rec.source, "recipe": rec.recipe,
                "exposed_at_acquisition": rec.exposed_at_acquisition, "params_digest": rec.params_digest}

    @staticmethod
    def _marker_for(rec: AcquisitionRecord) -> dict:
        marker = {"schema": SCHEMA_ACQUISITION_MARKER,
                "acquisition_receipt_id": rec.acquisition_receipt_id,
                "idempotency_key": rec.idempotency_key, "operation": rec.operation, "cred": rec.cred,
                "expected_version": rec.expected_version, "version": rec.expected_result_version,
                "prior_version": rec.prior_version, "source_version": rec.source_version,
                "seat": rec.seat, "uid": rec.uid, "pid": rec.pid,
                "exposed_at_acquisition": rec.exposed_at_acquisition,
                "rotation_needed": rec.rotation_needed,
                # Required future disposition when A-2(3) provider support exists; never a capability claim.
                "rotation_by_brokered_minting": rec.rotation_by_brokered_minting}
        if rec.source == "fetched":          # T-6593: keys appear only here, so interactive markers are unchanged
            marker.update(source=rec.source, recipe=rec.recipe)
            if rec.provider_key_id is not None:
                marker["provider_key_id"] = rec.provider_key_id
        return marker

    @staticmethod
    def _marker_matches(rec: AcquisitionRecord, stored: dict) -> bool:
        marker = stored.get("marker") if isinstance(stored, dict) else None
        return stored.get("version") == rec.expected_result_version and marker == CredentialProxy._marker_for(rec)

    def _read_predicted(self, rec: AcquisitionRecord) -> Optional[dict]:
        try:
            return self.store.read_version(rec.cred, "agent-managed", rec.expected_result_version)
        except StoreError:
            return None

    def _record_acquisition(self, rec: AcquisitionRecord) -> None:
        with self._lock:
            self._acquisitions[rec.idempotency_key] = rec
            self._acquisition_by_receipt[rec.acquisition_receipt_id] = rec
        try:
            self._persist_acquisitions()
        except OSError:
            with self._lock:
                self._acquisitions.pop(rec.idempotency_key, None)
                self._acquisition_by_receipt.pop(rec.acquisition_receipt_id, None)
            raise Refusal("state_unavailable") from None

    def _revert_source(self, cmd: AcquisitionCommand, caller: Caller):
        with self._lock:
            replaced = self._acquisition_by_receipt.get(cmd.replacement_receipt_id)
        if (replaced is None or replaced.state != "complete" or replaced.operation != "replace"
                or replaced.cred != cmd.cred or replaced.seat != caller.seat or replaced.uid != caller.uid
                or replaced.result_version != cmd.expected_version or not _is_int(replaced.prior_version)):
            raise Refusal("acquisition_denied")
        if replaced.source == "fetched" and replaced.prior_provider_key_id is not None:
            # T-7740 H2: this replace retired (or still owes the retirement of) the provider key held by its
            # prior version. Reverting would store a dead key under an interactive marker with no provider id,
            # and no brokered replace could rotate it again. Rotate forward with a new brokered replace instead.
            self.audit.write("acquisition_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=cmd.cred, operation=cmd.operation,
                             acquisition_receipt_id=replaced.acquisition_receipt_id,
                             error="revert_source_provider_revoked")
            raise Refusal("acquisition_denied")
        try:
            source = self.store.read_version(cmd.cred, "agent-managed", replaced.prior_version)
        except StoreError:
            raise Refusal("store_unavailable") from None
        marker = source.get("marker") if isinstance(source, dict) else None
        if isinstance(marker, dict) and marker.get("schema") == SCHEMA_ACQUISITION_MARKER:
            flags = (bool(marker.get("exposed_at_acquisition")), bool(marker.get("rotation_needed")),
                     bool(marker.get("rotation_by_brokered_minting")))
        else:
            # An unmarked legacy source is treated conservatively: rotation is immediately needed and its
            # required future disposition is brokered minting once that capability exists.
            flags = (False, True, True)
        return replaced.prior_version, source["value"], flags

    def _start_acquisition(self, cmd: AcquisitionCommand, caller: Caller):
        if cmd.operation == "revert":
            source_version, value, flags = self._revert_source(cmd, caller)
        else:
            source_version, value, flags = None, cmd.value, (True, True, True)
        rec = AcquisitionRecord(
            "a_" + secrets.token_hex(24), cmd.idempotency_key, cmd.operation, cmd.cred,
            caller.seat, caller.uid, caller.pid, cmd.expected_version, cmd.expected_version + 1,
            cmd.expected_version if cmd.operation in ("replace", "revert") else None,
            source_version, cmd.replacement_receipt_id, "prepared", None,
            flags[0], flags[1], flags[2], self.clock.time())
        self._record_acquisition(rec)
        return self._write_acquisition(rec, value, caller)

    def _recover_unpersisted(self, cmd: AcquisitionCommand, caller: Caller):
        """Recover a store write whose local state rename failed, using its version-bound marker."""
        try:
            stored = self.store.read_version(cmd.cred, "agent-managed", cmd.expected_version + 1)
        except StoreError:
            return None
        marker = stored.get("marker") if isinstance(stored, dict) else None
        if not isinstance(marker, dict) or marker.get("idempotency_key") != cmd.idempotency_key:
            return None
        try:
            rec = AcquisitionRecord(
                marker["acquisition_receipt_id"], marker["idempotency_key"], marker["operation"], marker["cred"],
                marker["seat"], marker["uid"], marker["pid"], marker["expected_version"], marker["version"],
                marker.get("prior_version"), marker.get("source_version"), cmd.replacement_receipt_id,
                "store_written", marker["version"], bool(marker["exposed_at_acquisition"]),
                bool(marker["rotation_needed"]), bool(marker["rotation_by_brokered_minting"]), self.clock.time())
        except (KeyError, TypeError):
            raise Refusal("acquisition_partial") from None
        if not self._same_acquisition(rec, cmd, caller) or not self._marker_matches(rec, stored):
            raise Refusal("idempotency_conflict")
        self._audit_resumed("acquisition_recovered", rec, caller)
        self._record_acquisition(rec)
        return self._finish_acquisition(rec, caller, replayed=True)

    def _audit_resumed(self, event: str, rec: AcquisitionRecord, caller: Caller) -> None:
        """Distinguish a resume/recovery from a fresh acquisition and name both pids (T-7841).

        acquisition_resumed / acquisition_recovered mean an ATTEMPT: they are written before the outcome,
        so they can precede a refusal."""
        self.audit.write(event, seat=caller.seat, uid=caller.uid, pid=caller.pid, original_pid=rec.pid,
                         cred=rec.cred, operation=rec.operation,
                         acquisition_receipt_id=rec.acquisition_receipt_id,
                         expected_version=rec.expected_version, idempotency_key=rec.idempotency_key,
                         acquisition_state=rec.state, **self._fetch_audit(rec))

    def _resume_acquisition(self, rec: AcquisitionRecord, cmd: AcquisitionCommand, caller: Caller):
        self._audit_resumed("acquisition_resumed", rec, caller)
        stored = self._read_predicted(rec)
        if stored is not None and self._marker_matches(rec, stored):
            rec.result_version = rec.expected_result_version
            if rec.state != "audit_complete":
                rec.state = "store_written"
            rec.error = None
            try:
                self._persist_acquisitions()
            except OSError:
                raise Refusal("acquisition_partial") from None
            return self._finish_acquisition(rec, caller, replayed=True)
        if rec.state in ("store_written", "audit_complete") or rec.source == "fetched":
            # a fetched record never re-fetches and has no caller value to write: only a stored version recovers it
            raise Refusal("acquisition_partial")
        # Attribution note (T-7841): the value written here is the resumer's cmd.value, while the marker and
        # receipt pid name the process that opened the record.
        value = cmd.value
        if cmd.operation == "revert":
            _source, value, _flags = self._revert_source(cmd, caller)
        return self._write_acquisition(rec, value, caller)

    def _write_acquisition(self, rec: AcquisitionRecord, value: str, caller: Caller, *, finish: bool = True):
        try:
            self.audit.write("acquisition_intent", critical=True, seat=caller.seat, uid=caller.uid,
                             pid=caller.pid, cred=rec.cred, operation=rec.operation,
                             acquisition_receipt_id=rec.acquisition_receipt_id,
                             expected_version=rec.expected_version, prior_version=rec.prior_version,
                             source_version=rec.source_version, idempotency_key=rec.idempotency_key,
                             acquisition_state="prepared", **self._fetch_audit(rec))
        except Refusal:
            rec.error = "audit_unavailable"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            raise
        marker = self._marker_for(rec)
        try:
            actual = self.store.write_version(rec.cred, "agent-managed", value,
                                              cas=rec.expected_version, marker=marker)
        except StoreConflict:
            rec.state, rec.error = "conflict", "version_conflict"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            self.audit.write("acquisition_conflict", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=rec.cred, operation=rec.operation,
                             acquisition_receipt_id=rec.acquisition_receipt_id,
                             expected_version=rec.expected_version, error="version_conflict",
                             acquisition_state="conflict", **self._fetch_audit(rec))
            raise Refusal("version_conflict") from None
        except StoreError:
            stored = self._read_predicted(rec)
            rec.state = "store_written" if stored is not None and self._marker_matches(rec, stored) else "partial"
            rec.result_version = rec.expected_result_version if rec.state == "store_written" else None
            rec.error = "store_unavailable"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            self._audit_partial(rec, caller, "store_unavailable")
            raise Refusal("acquisition_partial") from None
        if actual != rec.expected_result_version:
            rec.state, rec.result_version, rec.error = "partial", actual, "result_version_mismatch"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            self._audit_partial(rec, caller, "result_version_mismatch")
            raise Refusal("acquisition_partial")
        stored = self._read_predicted(rec)
        if stored is None or not self._marker_matches(rec, stored):
            rec.state, rec.result_version, rec.error = "partial", actual, "marker_mismatch"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            self._audit_partial(rec, caller, "marker_mismatch")
            raise Refusal("acquisition_partial")
        rec.state, rec.result_version, rec.error = "store_written", actual, None
        try:
            self._persist_acquisitions()
        except OSError:
            self._audit_partial(rec, caller, "state_unavailable")
            raise Refusal("acquisition_partial") from None
        if not finish:
            return None
        return self._finish_acquisition(rec, caller, replayed=False)

    def _audit_partial(self, rec: AcquisitionRecord, caller: Caller, error: str, *,
                       name_record_seat: bool = False) -> None:
        extra = {"record_seat": rec.seat} if name_record_seat else {}
        try:
            self.audit.write("acquisition_partial", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=rec.cred, operation=rec.operation,
                             acquisition_receipt_id=rec.acquisition_receipt_id,
                             expected_version=rec.expected_version, result_version=rec.result_version,
                             prior_version=rec.prior_version, source_version=rec.source_version,
                             error=error, acquisition_state=rec.state, **extra, **self._fetch_audit(rec))
        except Exception:
            log.error("acquisition partial audit failed")

    def _finish_acquisition(self, rec: AcquisitionRecord, caller: Caller, replayed: bool):
        if rec.state != "audit_complete":
            try:
                self.audit.write("acquisition_complete", critical=True, seat=caller.seat, uid=caller.uid,
                                 pid=caller.pid, cred=rec.cred, operation=rec.operation,
                                 acquisition_receipt_id=rec.acquisition_receipt_id,
                                 expected_version=rec.expected_version, result_version=rec.result_version,
                                 prior_version=rec.prior_version, source_version=rec.source_version,
                                 idempotency_key=rec.idempotency_key, acquisition_state="complete",
                                 **self._fetch_audit(rec))
            except Refusal:
                rec.error = "audit_unavailable"
                try:
                    self._persist_acquisitions()
                except OSError:
                    pass
                raise Refusal("acquisition_partial") from None
            rec.state, rec.error = "audit_complete", None
            try:
                self._persist_acquisitions()
            except OSError:
                rec.error = "state_unavailable"
                raise Refusal("acquisition_partial") from None
        previous_state = rec.state
        rec.state, rec.error = "complete", None
        try:
            self._persist_acquisitions()
        except OSError:
            # _acquisition_lock keeps this provisional in-memory state private. Roll it back before the
            # refusal becomes observable, so a same-process replay must recover instead of returning 200.
            rec.state, rec.error = previous_state, "state_unavailable"
            raise Refusal("acquisition_partial") from None
        return (200 if replayed else 201), self._acquisition_public(rec, replayed)

    # ------------------------------------------------------------ template runs (B3)
    def _runs(self, caller: Caller, req: Req):
        """B3 entry. A ValueReflected from either leg is answered here, once, by _on_reflection."""
        ctx: dict = {}
        try:
            return self._runs_core(caller, req, ctx)
        except ValueReflected as vr:
            tmpl, grant = ctx.get("tmpl"), ctx.get("grant")
            if tmpl is None or grant is None:
                raise Refusal("internal_error") from None
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=tmpl.cred, grant=grant,
                                side=vr.side, plane="runs", template=tmpl.ref)
            raise Refusal("value_reflected") from None

    def _runs_core(self, caller: Caller, req: Req, ctx: dict):
        ipc, ct = _b3("credential_template_ipc"), _b3("credential_templates")
        self._audit_gate()
        base = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid)
        tmpl = None
        slot = False
        ok = False
        grant = None
        client = None
        try:
            body = self._body_obj(req)
            if set(body) - {"template", "params"}:
                raise Refusal("bad_request")
            tmpl = self.templates.get(body.get("template"))
            if tmpl is None:
                raise Refusal("unknown_template")
            if caller.seat not in tmpl.eligible_seats:
                raise Refusal("not_eligible")
            try:
                params = ct.parse_params(tmpl, body.get("params", {}))
            except ct.ParamError as exc:
                raise Refusal("bad_param", param=exc.name) from None
            except ct.RefDenied:
                raise Refusal("ref_denied") from None
            grant = self._require_grant(caller.seat, tmpl.ref)
            ctx["tmpl"], ctx["grant"] = tmpl, grant
            with self._lock:
                if self._runs_inflight.get(caller.seat, 0) >= RUNS_PER_SEAT:
                    raise Refusal("run_busy")
                self._runs_inflight[caller.seat] = self._runs_inflight.get(caller.seat, 0) + 1
                slot = True
            run_id = "x_" + secrets.token_hex(12)
            binding = ipc.Binding(run_id, caller.seat, caller.uid, grant.grant_id, tmpl.ref, tmpl.kind)
            # Authenticate the isolated runner before asking the store for a credential.  A dead or
            # substituted runner therefore cannot cause even a transient value fetch.
            try:
                client = ipc.RunnerClient.connect(self._runner_socket, self._runner_peer_uid, binding)
            except (OSError, EOFError, ipc.ProtocolError):
                raise Refusal("runner_unavailable") from None
            # T-6521 request side remains at the proxy authority boundary, before the child can start.
            cred = self.creds.get(tmpl.cred)
            value = self._read_value(cred, grant, ssh=True)
            pats = build_patterns(value, value)
            blobs = [req.body]
            for param_value in params.values():
                for item in (param_value if isinstance(param_value, (list, tuple)) else [param_value]):
                    if isinstance(item, str):
                        blobs.append(item.encode("utf-8", "replace"))
                    elif isinstance(item, (bytes, bytearray)):
                        blobs.append(bytes(item))
            if has_hit(blobs, pats):
                raise ValueReflected("request")
            ok = True
        except Refusal as r:
            if r.code != "audit_unavailable":
                self.audit.write("run_denied", template=tmpl.ref if tmpl else None,
                                 kind=tmpl.kind if tmpl else None, error=r.code, **base)
            raise
        except ValueReflected:
            raise
        except Exception:
            # Anything unforeseen after the slot is taken is an internal error: audited, slot released below.
            self.audit.write("run_denied", template=tmpl.ref if tmpl else None,
                             kind=tmpl.kind if tmpl else None, error="internal_error", **base)
            raise Refusal("internal_error") from None
        finally:
            if not ok:
                if client is not None:
                    client.close()
                if slot:
                    self._finish_run_slot(grant, client.handle if client is not None else None, caller.seat, True)
        handle = client.handle
        lease_watch_stop = threading.Event()
        lease_watch = None
        fields = dict(base, template=tmpl.ref, cred=tmpl.cred, kind=tmpl.kind, remote=tmpl.remote.id,
                      grant_id=grant.grant_id, run_id=run_id, **self._guard_fields(tmpl.cred))
        failure, result, info = None, None, {}
        reflected = None
        try:
            self._register(grant, handle)

            def watch_lease():
                # The proxy owns grant time.  Poll it at the runner supervision cadence so
                # injected clocks and live revocation both cross the UID boundary as CANCEL.
                while not lease_watch_stop.wait(0.25):
                    if self._grant_error(grant):
                        handle.kill()
                        return

            lease_watch = threading.Thread(target=watch_lease, name=f"credproxy-lease-{run_id}", daemon=True)
            lease_watch.start()
            self.audit.write("run_started", critical=True, params=ct.audit_params(tmpl, params), **fields)
            with self._lock:
                grant.uses += 1
                self._persist()
            try:
                reply = client.execute(tmpl, params, value, remaining_s=self._remaining(grant))
                result, info = reply.result, reply.info
            except ipc.RemoteFailure as exc:
                if exc.code == "value_reflected" and exc.extra.get("side") in ("request", "response"):
                    reflected = ValueReflected(exc.extra["side"])
                    info = exc.info
                else:
                    lease_code = self._grant_error(grant)
                    failure = ipc.RemoteFailure(lease_code, exc.info, exc.extra) \
                        if lease_code and exc.code == "internal_error" else exc
                    info = failure.info
            except (OSError, EOFError, ipc.ProtocolError):
                failure = ipc.RemoteFailure(self._grant_error(grant) or "runner_unavailable", {})
                info = {}
            # T-6521 response side is deliberately repeated at the proxy boundary.  Runner-side scanning is
            # defence in depth; only this process owns quarantine/revoke/audit/notify authority.
            if failure is None and reflected is None:
                blobs = []
                for ref, sha in result.get("refs", {}).items():
                    blobs += [str(ref).encode("utf-8", "replace"), str(sha).encode("utf-8", "replace")]
                bundle = result.get("bundle")
                if bundle:
                    blobs += [bundle, base64.b64encode(bundle)]
                if has_hit(blobs, pats):
                    reflected = ValueReflected("response")
        except Refusal as r:
            client.close()
            if r.code == "audit_unavailable":
                self._finish_run_slot(grant, handle, caller.seat, slot)
                slot = False
            raise
        finally:
            lease_watch_stop.set()
            if lease_watch is not None and lease_watch is not threading.current_thread():
                lease_watch.join(0.5)
            if slot:
                self._finish_run_slot(grant, handle, caller.seat, True)
        if reflected is not None:       # revoke first (the safety property), then a best-effort run_finished
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=tmpl.cred, grant=grant,
                                side=reflected.side, plane="runs", template=tmpl.ref)
            try:
                self.audit.write("run_finished", params=ct.audit_params(tmpl, params), status=403,
                                 error="value_reflected", git_exit=info.get("git_exit"),
                                 duration_ms=info.get("duration_ms"), bytes_in=info.get("bytes_in"),
                                 bytes_out=info.get("bytes_out"), redactions=0, **fields)
            except Refusal:
                pass
            raise Refusal("value_reflected")
        status = 200 if failure is None else STATUS.get(failure.code, 500)
        rec = dict(fields, params=ct.audit_params(tmpl, params), status=status,
                   error=None if failure is None else failure.code,
                   git_exit=info.get("git_exit"), duration_ms=info.get("duration_ms"),
                   bytes_in=info.get("bytes_in"), bytes_out=info.get("bytes_out"),
                   redactions=info.get("redactions"))
        if "pushed" in info:
            rec["pushed"], rec["pushed_confirmed"] = info["pushed"], info["pushed_confirmed"]
        self.audit.write("run_finished", critical=True, **rec)
        if failure is not None:
            raise Refusal(failure.code, run_id=run_id, **failure.extra)
        out = {"run_id": run_id, "template": tmpl.ref, "status": "ok", "refs": result.get("refs", {})}
        if result.get("bundle"):
            out["bundle_b64"] = base64.b64encode(result["bundle"]).decode()
        return 200, out

    def _finish_run_slot(self, grant: Grant, handle, seat: str, slot: bool) -> None:
        with self._lock:
            grant.inflight.discard(handle)
            if slot:
                self._runs_inflight[seat] = max(0, self._runs_inflight.get(seat, 1) - 1)

    def _grant_create(self, caller: Caller, req: Req):
        self._audit_gate()
        body = self._body_obj(req)
        cred_in, tmpl_in = body.get("cred"), body.get("template")
        reason, ttl = body.get("reason"), body.get("ttl_s", DEFAULT_TTL_S)
        if (cred_in is None) == (tmpl_in is None):       # exactly one of cred or template
            raise Refusal("bad_request")
        is_tmpl = tmpl_in is not None
        if is_tmpl:
            if set(body) - {"template", "reason", "ttl_s"}:   # no identity or other claims ride along
                raise Refusal("bad_request")
            if self.templates is None:
                raise Refusal("templates_disabled")
            ref = tmpl_in if isinstance(tmpl_in, str) and _TMPL_REF_RE.fullmatch(tmpl_in) else None
        else:
            ref = canonical_ref(cred_in)
        if (ref is None or not isinstance(reason, str) or not 1 <= len(reason) <= 200
                or not _is_int(ttl) or ttl <= 0):
            raise Refusal("bad_request")
        self.audit.write("grant_requested", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=ref,
                         reason=reason)

        def deny(code: str, **extra):
            self.audit.write("grant_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=ref,
                             reason=reason, error=code)
            raise Refusal(code, **extra)

        cred = self._subject(ref)
        if cred is None:
            deny("unknown_template" if is_tmpl else "unknown_credential")
        if not is_tmpl and cred.kind == "ssh-private-key":
            deny("template_only")
        if caller.seat not in cred.eligible_seats:
            deny("not_eligible")
        with self._lock:    # T-6537: the quarantine read and the mint are one critical section (a hit can't slip between)
            cell = cred.cell
            quarantined = (caller.seat, self._under(ref)) in self._quarantine
            if quarantined:                  # T-6521: after a reflection hit nothing is auto until the operator approves
                cell = "ask"
            ttl = min(ttl, cred.max_ttl_s, AUTO_CAP_S if cell == "auto" else ASK_CAP_S)
            matrix = {"blast_radius": cred.blast_radius, "cell": cell}
            if quarantined:
                matrix["quarantined"] = True
            existing = self._live_grant(caller.seat, ref)
            if existing is not None:
                deny("grant_exists", grant_id=existing.grant_id)
            if cell == "ask":
                for rec in self._requests.values():
                    if rec.seat == caller.seat and rec.cred == ref and rec.state == "pending" \
                            and not self._request_dead(rec):
                        return 202, {"request_id": rec.request_id, "state": "pending", "decision": "ask"}
            if not self._rate_ok(caller.seat):
                deny("rate_limited")
            self._rate_note(caller.seat)
            if cell == "auto":
                g = self._new_grant(caller.seat, caller.uid, ref, ttl, "auto", None, reason)
                try:    # no unaudited grant: if the record can't be appended the grant is withdrawn
                    self.audit.write("grant_issued", critical=True, seat=caller.seat, uid=caller.uid,
                                     pid=caller.pid, cred=ref, grant_id=g.grant_id, decision="auto",
                                     matrix=matrix, reason=reason, **self._guard_fields(ref))
                except Refusal:
                    self._discard_grant(g, issued=False)   # the only write in this try is grant_issued
                    raise
                self._notify("grant_issued", seat=caller.seat, cred=ref, decision="auto", ttl_s=ttl,
                             reason=reason, grant_id=g.grant_id)
                return 201, {"grant_id": g.grant_id, "expires_at": _iso(g.expires_epoch), "decision": "auto"}
            rec = PendingRequest("r_" + secrets.token_hex(16), caller.seat, caller.uid, ref, ttl, reason,
                                 self.clock.time(), deadline_mono=self.clock.monotonic() + REQUEST_TTL_S)
            self._requests[rec.request_id] = rec
            try:
                under = self.creds.get(cred.cred) if is_tmpl else cred
                self.audit.write("approval_pending", critical=True, seat=caller.seat, uid=caller.uid,
                                 pid=caller.pid, cred=ref, request_id=rec.request_id, decision="ask",
                                 matrix=matrix, reason=reason, kind=cred.kind,
                                 tier=under.tier if under is not None else None)
            except Refusal:
                self._requests.pop(rec.request_id, None)
                raise
            self._persist()
            tier_fields = {}
            if self.notify_approval_tier:
                tier_fields["kind"] = cred.kind
                if under is not None:
                    tier_fields["tier"] = under.tier
            self._notify("approval_pending", seat=caller.seat, cred=ref, decision="ask", ttl_s=ttl,
                         reason=reason, request_id=rec.request_id, **({"quarantined": True} if quarantined else {}),
                         **tier_fields)
            return 202, {"request_id": rec.request_id, "state": "pending", "decision": "ask"}

    def _poll(self, caller: Caller, rid: str):
        with self._lock:
            rec = self._requests.get(rid) if _REQ_ID_RE.match(rid) else None
        if rec is None or rec.seat != caller.seat:
            raise Refusal("not_found")
        self._try_resolve(rec)
        with self._lock:
            if rec.state == "approved":
                return 200, {"state": "approved", "grant_id": rec.grant_id}
            if rec.state == "denied":
                raise Refusal("approval_denied", state="denied")
            return 200, {"state": rec.state}

    # -------------------------------------------------------------- admin plane
    def _admin(self, caller: Caller, req: Req, path: str):
        """Root-only, and it can only REDUCE authority: no grant or approve verb exists."""
        m, parts = req.method, path.split("/")
        if path == "/v1/grants":
            if m != "GET":
                raise Refusal("bad_request", 405)
            with self._lock:
                out = []
                for g in list(self._grants.values()):
                    self._end_if_expired(g)
                    if g.ended is None:
                        d = g.public()
                        d["seat"] = g.seat
                        out.append(d)
            return 200, {"grants": out}
        if path == "/v1/requests":
            if m != "GET":
                raise Refusal("bad_request", 405)
            with self._lock:
                return 200, {"requests": [r.record() for r in self._requests.values()]}
        if len(parts) == 4 and parts[:3] == ["", "v1", "grants"]:
            if m != "DELETE":
                raise Refusal("bad_request", 405)
            with self._lock:
                g = self._grants.get(parts[3])
            if not g or not self._revoke(g, "admin"):
                raise Refusal("not_found")
            return 204, None
        if path == "/v1/revoke-credential":
            if m != "POST":
                raise Refusal("bad_request", 405)
            ref = canonical_ref(self._body_obj(req).get("cred"))
            if ref is None:
                raise Refusal("bad_request")
            if self.creds.get(ref) is None:
                raise Refusal("unknown_credential")
            n = 0
            tmpl_refs = {t.ref for t in self.templates.for_credential(ref)} if self.templates is not None else set()
            with self._lock:
                for g in list(self._grants.values()):
                    if g.cred == ref and self._revoke(g, "admin"):
                        n += 1
                    elif g.cred in tmpl_refs:
                        # B3 (R11): every template grant backed by this credential is revoked, its live runs
                        # killed, and the grant removed outright (no template grant outlives its credential)
                        if self._revoke(g, "admin"):
                            n += 1
                        self._grants.pop(g.grant_id, None)
                        self._persist()
            self.audit.write("credential_revoked", cred=ref, uid=caller.uid, pid=caller.pid,
                             reason=f"{n} grants revoked")
            return 200, {"revoked": n}
        raise Refusal("not_found")

    # ----------------------------------------------------------------- data plane
    def _data(self, conn, caller: Caller, req: Req, path: str, query: str) -> None:
        self._audit_gate()
        if not req.all("x-pantheon-cred"):
            raise Refusal("no_credential_header")
        raw = req.raw_values.get("x-pantheon-cred", "")
        if raw[:1] in (" ", "\t"):
            raw = raw[1:]
        if raw == "":
            raise Refusal("no_credential_header")
        if raw != raw.strip() or canonical_ref(raw) is None:
            raise Refusal("bad_request")
        ref = canonical_ref(raw)
        qkeys = [k[:64] for k, _ in urllib.parse.parse_qsl(query, keep_blank_values=True)][:20]
        base = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=ref, method=req.method[:16],
                    path=path, query_keys=qkeys)
        slot = False
        grant = None
        trace = {"sent": False}
        try:
            cred = self.creds.get(ref)
            if cred is None:
                raise Refusal("unknown_credential")
            if cred.kind == "ssh-private-key":
                raise Refusal("template_only")
            if cred.kind in ("telegram-send-message", GITHUB_KIND, VERIFICATION_KIND, MAILBOX_KIND,
                             ACQUISITION_AUTH_KIND):
                raise Refusal("operation_only")
            if caller.seat not in cred.eligible_seats:
                raise Refusal("not_eligible")
            grant = self._require_grant(caller.seat, ref)
            with self._lock:
                if self._inflight.get(caller.seat, 0) >= INFLIGHT_PER_SEAT:
                    raise Refusal("rate_limited")
                self._inflight[caller.seat] = self._inflight.get(caller.seat, 0) + 1
                slot = True
            host, port = _norm_host(req.one("host") or "")
            base["host"] = host
            dest = _match_destination(cred, host, port, path, req.method)
            if dest is None:
                raise Refusal("destination_denied")
            try:
                addrs = list(self._resolver(host, port))
            except OSError:
                raise Refusal("upstream_error") from None
            if not addrs:
                raise Refusal("address_denied")
            try:
                if not dest.allow_private and not all(_is_public(a) for a in addrs):
                    raise Refusal("address_denied")
                ipaddress.ip_address(addrs[0].split("%", 1)[0])
            except ValueError:
                raise Refusal("address_denied") from None
            target = path + ("?" + query if query else "")
            result = self._forward(grant, cred, dest, addrs, req, target, trace)
        except ValueReflected as vr:
            # path and query_keys are omitted from this record: they may carry the window the seat probed with
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=ref, grant=grant,
                                side=vr.side, plane="data", method=req.method[:16], host=base.get("host"))
            _send_json(conn, STATUS["value_reflected"], {"error": "value_reflected"})
            return
        except Refusal as r:
            if r.code in ("store_unavailable",):
                pass
            elif r.code.startswith("upstream_") or r.code in ("lease_expired", "lease_revoked", "unknown_credential",
                                                              "not_eligible", "no_grant", "destination_denied",
                                                              "address_denied", "rate_limited", "bad_request",
                                                              "template_only", "operation_only"):
                ev = "use" if r.code.startswith("upstream_") else "use_denied"
                try:   # B4 7-04: once the value may have gone out, the use record is critical (fail closed)
                    self.audit.write(ev, critical=ev == "use" and trace["sent"],
                                     status=r.status if ev == "use" else None, error=r.code,
                                     **self._use_guard_fields(ev, ref), **base)
                except Refusal as ar:
                    _send_json(conn, ar.status, {"error": ar.code})
                    return
            _send_json(conn, r.status, {"error": r.code, **r.extra})
            return
        finally:
            if slot:
                with self._lock:
                    self._inflight[caller.seat] -= 1
        status, headers, body, counts = result
        try:   # the use record is durably appended BEFORE any response byte; else the response is withheld
            self.audit.write("use", critical=True, status=status, bytes_out=counts["out"],
                             bytes_in=counts["in"], redactions=counts["redactions"], grant_id=grant.grant_id,
                             **self._guard_fields(ref), **base)
        except Refusal as r:
            _send_json(conn, r.status, {"error": r.code})
            return
        _send(conn, status, headers + [("Content-Length", str(len(body)))] if req.method != "HEAD" else headers,
              body, head_only=req.method == "HEAD")

    # ---------------------------------------------- A-3 brokered verification-mail read (T-6594)
    def _verification_read(self, caller: Caller, req: Req, query: str, response_conn, response_flights):
        """Return one registered verification link/code; never mail, headers, or the mailbox credential."""
        self._audit_gate()
        if self.verifications is None:
            raise Refusal("verifications_disabled")
        if query or req.all("content-type") != ["application/json"]:
            raise Refusal("bad_request")
        body = self._body_obj(req)
        if set(body) != {"acquisition"} or not isinstance(body["acquisition"], str):
            raise Refusal("bad_request")
        try:
            pending = self.verifications.pending(body["acquisition"], caller.seat)
        except _verification_mod().PolicyError:
            pending = None
        if pending is None:
            raise Refusal("verification_not_pending")
        cred = self.creds.for_operation(VERIFICATION_OPERATION, caller.seat)
        if cred is None:
            raise Refusal("unknown_credential" if not self.creds.has_operation(VERIFICATION_OPERATION)
                          else "not_eligible")
        grant = self._require_grant(caller.seat, cred.ref)
        response_flights.append(grant)
        self._register(grant, response_conn)
        self._check_live(grant)
        fields = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=cred.ref,
                      grant_id=grant.grant_id, method="IMAP", host=cred.mailbox_host, path="INBOX",
                      acquisition=pending.acquisition, service=pending.service, address=pending.address,
                      artifact_kind=pending.artifact_kind, session=pending.session)
        timeout = min(30.0, self._upstream_timeout, self._remaining(grant))
        if timeout < 1.0:
            self._check_live(grant)
            raise Refusal("lease_expired")
        reader = _verification_mod().VerificationMailbox(
            cred.mailbox_host, cred.mailbox_port, cred.mailbox_username,
            timeout_s=timeout, imap_factory=self._verification_imap_factory,
        )
        attempted = False
        try:
            password = self._read_value(cred, grant)
            attempted = True
            artifact = reader.read(pending, password)
            try:
                current = self.verifications.pending(pending.acquisition, caller.seat)
            except _verification_mod().PolicyError:
                current = None
            if current != pending:
                raise Refusal("verification_not_pending")
            self._check_live(grant)  # a mid-read revoke/expiry withholds the artifact
            if has_hit([artifact.value.encode("utf-8")], build_patterns(password, password)):
                self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=cred.ref,
                                    grant=grant, side="response", plane="verification", method="IMAP",
                                    host=cred.mailbox_host)
                raise Refusal("value_reflected")
        except _verification_mod().ReadError as exc:
            if attempted:
                with self._lock:
                    grant.uses += 1
                    self._persist()
            self.audit.write("verification_read", critical=True, status=502, error=str(exc), **fields)
            raise Refusal("verification_failed", reason=str(exc)) from None
        except Refusal as exc:
            self.audit.write("verification_read", critical=True, status=exc.status, error=exc.code, **fields)
            raise
        with self._lock:
            grant.uses += 1
            self._persist()
        self.audit.write("verification_read", critical=True, status=200, **fields)
        return 200, {"artifact_kind": artifact.kind, "artifact": artifact.value}

    # ---------------------------------------------- T-7512 brokered mailbox: readInbox + send
    # Reflection hits use the existing mailbox plane "verification": the deployed notify relay accepts only its
    # fixed PLANES set, so a new plane name would drop the above-bar notification until the relay is redeployed.
    def _mail_cred(self, caller: Caller, body: dict, operation: str) -> Credential:
        """The caller names the mailbox; the kernel seat must be in that operation's seat set."""
        ref = canonical_ref(body.get("cred"))
        if ref is None:
            raise Refusal("bad_request")
        cred = self.creds.get(ref)
        if cred is None or cred.mailbox is None:
            raise Refusal("unknown_credential")
        if not self.creds.allows(cred, operation, caller.seat):
            mb = cred.mailbox
            send = operation == MAIL_SEND_OPERATION
            self.audit.write("use_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=ref,
                             method="SMTP" if send else "IMAP",
                             host=(mb["smtp_host"] or None) if send else mb["imap_host"],
                             path=None if send else "INBOX", error="not_eligible", operation=operation)
            raise Refusal("not_eligible")
        return cred

    def _mail_inbox(self, caller: Caller, req: Req, query: str, response_conn, response_flights):
        """Sanitized, bounded, read-only inbox view; every field is marked untrusted data."""
        self._audit_gate()
        if query or req.all("content-type") != ["application/json"]:
            raise Refusal("bad_request")
        body = self._body_obj(req)
        if "cred" not in body or set(body) - {"cred", "limit", "after_uid"}:
            raise Refusal("bad_request")
        mail = _mailbox_mod()
        limit, after = body.get("limit", mail.INBOX_MAX_LIMIT), body.get("after_uid")
        if (not _is_int(limit) or not 1 <= limit <= mail.INBOX_MAX_LIMIT
                or (after is not None and (not _is_int(after) or not 0 <= after < 2 ** 32))):
            raise Refusal("bad_request")
        cred = self._mail_cred(caller, body, MAIL_INBOX_OPERATION)
        mb = cred.mailbox
        fields = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=cred.ref, method="IMAP",
                      host=mb["imap_host"], path="INBOX", operation=MAIL_INBOX_OPERATION)
        grant = None
        attempted = False
        try:
            grant = self._require_grant(caller.seat, cred.ref)
            fields["grant_id"] = grant.grant_id
            response_flights.append(grant)
            self._register(grant, response_conn)
            self._check_live(grant)
            timeout = min(30.0, self._upstream_timeout, self._remaining(grant))
            if timeout < 1.0:
                self._check_live(grant)
                raise Refusal("lease_expired")
            reader = mail.InboxReader(mb["imap_host"], mb["imap_port"], mb["address"], timeout_s=timeout,
                                      imap_factory=self._mail_imap_factory)
            password = self._read_value(cred, grant)
            attempted = True
            result = reader.read(password, limit=limit, after_uid=after,
                                 senders=mb["operations"][MAIL_INBOX_OPERATION]["senders"])
            self._check_live(grant)  # a mid-read revoke/expiry withholds the messages
            if has_hit([_json_body(result)], build_patterns(password, password)):
                self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=cred.ref,
                                    grant=grant, side="response", plane="verification", method="IMAP",
                                    host=mb["imap_host"])
                raise Refusal("value_reflected")
        except _verification_mod().ReadError as exc:
            if attempted:
                with self._lock:
                    grant.uses += 1
                    self._persist()
            self.audit.write("mail_inbox_read", critical=True, status=502, error=str(exc), **fields)
            raise Refusal("mail_failed", reason=str(exc)) from None
        except Refusal as exc:
            self.audit.write("mail_inbox_read", status=exc.status, error=exc.code, **fields)
            raise
        with self._lock:
            grant.uses += 1
            self._persist()
        self.audit.write("mail_inbox_read", critical=True, status=200, message_count=len(result["messages"]),
                         omitted_count=len(result["omitted"]), uids=[m["uid"] for m in result["messages"]],
                         **fields)
        return 200, result

    def _mail_send(self, caller: Caller, req: Req, query: str):
        """Send as the mailbox's own fixed identity, with the proxy's footer, under the per-recipient cap."""
        self._audit_gate()
        if query or req.all("content-type") != ["application/json"]:
            raise Refusal("bad_request")
        body = self._body_obj(req)
        if set(body) != {"cred", "to", "subject", "text"}:     # no from/sender/reply_to/cc/bcc/headers, ever
            raise Refusal("bad_request")
        mail = _mailbox_mod()
        try:
            to, subject, text = mail.validate_send(body["to"], body["subject"], body["text"])
        except mail.SendInputError:
            raise Refusal("bad_request") from None
        cred = self._mail_cred(caller, body, MAIL_SEND_OPERATION)
        mb = cred.mailbox
        op = mb["operations"][MAIL_SEND_OPERATION]
        base = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=cred.ref, method="SMTP",
                    host=mb["smtp_host"], operation=MAIL_SEND_OPERATION, recipients=list(to),
                    subject_sha256=hashlib.sha256(subject.encode("utf-8")).hexdigest())
        grant = None
        reserved = False
        message_id = None
        try:
            if not mail.recipients_allowed(to, op["recipients"]):
                raise Refusal("recipient_denied")
            grant = self._require_grant(caller.seat, cred.ref)
            base["grant_id"] = grant.grant_id
            self._check_live(grant)
            password = self._read_value(cred, grant)
            try:
                raw, message_id = mail.compose(mb["address"], mb["display_name"], to, subject, text,
                                               epoch=self.clock.time())
            except mail.SendInputError:
                raise Refusal("internal_error") from None
            base["message_id"] = message_id
            if has_hit([raw], build_patterns(password, password)):
                raise ValueReflected("request")
            window = self._mail_reserve(cred.ref, len(to), op["daily_cap"])
            reserved = True
            base["sends_in_window"] = window
            self.audit.write("mail_send", critical=True, send_outcome="attempt", **base)
            timeout = min(30.0, self._upstream_timeout, self._remaining(grant))
            if timeout < 1.0:
                self._check_live(grant)
                raise Refusal("lease_expired")
            self._check_live(grant)
            sender = mail.MailSender(mb["smtp_host"], mb["smtp_port"], mb["address"], timeout_s=timeout,
                                     smtp_factory=self._mail_smtp_factory)
            sender.send(password, raw, to)
        except ValueReflected as vr:
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=cred.ref, grant=grant,
                                side=vr.side, plane="verification", method="SMTP", host=mb["smtp_host"])
            raise Refusal("value_reflected") from None
        except mail.SendError as exc:
            with self._lock:
                grant.uses += 1
                self._persist()
            self.audit.write("mail_send", critical=True, status=502, error=str(exc),
                             send_outcome="indeterminate" if exc.indeterminate else "failed", **base)
            raise Refusal("mail_failed", reason=str(exc)) from None
        except Refusal as exc:
            # Every Refusal is raised before the SMTP leg; a reserved slot stays consumed (fail closed).
            self.audit.write("mail_send", status=exc.status, error=exc.code, send_outcome="refused",
                             **({"sends_in_window": base.get("sends_in_window")} if reserved else {}),
                             **{k: v for k, v in base.items() if k != "sends_in_window"})
            raise
        with self._lock:
            grant.uses += 1
            self._persist()
        self.audit.write("mail_send", critical=True, status=200, send_outcome="sent", **base)
        return 200, {"ok": True, "message_id": message_id}

    # -------------------------------------------------------------- upstream leg
    def _telegram_send_message(self, caller: Caller, req: Req, query: str):
        """The sole Telegram operation: kernel seat + live grant, configured chat, text-only body."""
        self._audit_gate()
        if query or req.all("content-type") != ["application/json"]:
            raise Refusal("bad_request")
        body = self._body_obj(req)
        if set(body) != {"text"}:
            raise Refusal("bad_request")
        text = body["text"]
        if not isinstance(text, str) or not 1 <= len(text) <= 4096:
            raise Refusal("bad_request")
        cred = self.creds.for_operation(TELEGRAM_OPERATION, caller.seat)
        if cred is None:
            if not self.creds.has_operation(TELEGRAM_OPERATION):
                raise Refusal("unknown_credential")
            self.audit.write("use_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=None,
                             method="POST", host=TELEGRAM_API_HOST, path=TELEGRAM_AUDIT_PATH, query_keys=[],
                             error="not_eligible")
            raise Refusal("not_eligible")
        base = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=cred.ref, method="POST",
                    host=TELEGRAM_API_HOST, path=TELEGRAM_AUDIT_PATH, query_keys=[])
        grant = None
        slot = False
        trace = {"sent": False}
        try:
            if caller.seat not in cred.eligible_seats:
                raise Refusal("not_eligible")
            grant = self._require_grant(caller.seat, cred.ref)
            with self._lock:
                if self._inflight.get(caller.seat, 0) >= INFLIGHT_PER_SEAT:
                    raise Refusal("rate_limited")
                self._inflight[caller.seat] = self._inflight.get(caller.seat, 0) + 1
                slot = True
            counts = self._forward_telegram_send_message(grant, cred, text, trace)
        except ValueReflected as vr:
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=cred.ref, grant=grant,
                                side=vr.side, plane="telegram", method="POST", host=TELEGRAM_API_HOST)
            raise Refusal("value_reflected") from None
        except Refusal as refusal:
            event = "use" if trace["sent"] else "use_denied"
            self.audit.write(event, critical=event == "use", status=refusal.status if event == "use" else None,
                             error=refusal.code, grant_id=grant.grant_id if grant else None,
                             **self._use_guard_fields(event, cred.ref), **base)
            raise
        finally:
            if slot:
                with self._lock:
                    self._inflight[caller.seat] -= 1
        self.audit.write("use", critical=True, status=200, bytes_out=counts["out"], bytes_in=counts["in"],
                         redactions=0, grant_id=grant.grant_id, **self._guard_fields(cred.ref), **base)
        return 200, {"ok": True}

    @staticmethod
    def _telegram_dial(host: str, port: int, address: str, timeout: float):
        """Physical dial seam; policy inputs are fixed by the caller and tests redirect only the socket."""
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((address.split("%", 1)[0], port))
        return sock

    def _forward_telegram_send_message(self, grant: Grant, cred: Credential, text: str, trace: dict) -> dict:
        value = self._read_value(cred, grant)
        patterns = build_patterns(value, value)
        body = json.dumps({"chat_id": cred.chat_id, "text": text}, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
        if has_hit([body], patterns):
            raise ValueReflected("request")
        try:
            addrs = list(self._resolver(TELEGRAM_API_HOST, TELEGRAM_API_PORT))
        except OSError:
            raise Refusal("upstream_error") from None
        if not addrs or not all(_is_public(addr) for addr in addrs):
            raise Refusal("address_denied")
        try:
            ipaddress.ip_address(addrs[0].split("%", 1)[0])
        except ValueError:
            raise Refusal("address_denied") from None
        timeout = min(self._upstream_timeout, self._remaining(grant))
        if timeout <= 0:
            self._check_live(grant)
            raise Refusal("lease_expired")
        sock = None
        counts = {"out": 0, "in": 0}
        try:
            raw = self._telegram_dial(TELEGRAM_API_HOST, TELEGRAM_API_PORT, addrs[0], timeout)
            sock = raw
            self._register(grant, raw)
            try:
                tls = self._ctx.wrap_socket(raw, server_hostname=TELEGRAM_API_HOST)
            except ssl.SSLError:
                self._check_live(grant)
                raise Refusal("upstream_tls_error") from None
            self._register(grant, tls, old=raw)
            sock = tls
            self._check_live(grant)
            target = "/bot" + value + "/sendMessage"
            head = (f"POST {target} HTTP/1.1\r\n"
                    f"Host: {TELEGRAM_API_HOST}\r\n"
                    "Content-Type: application/json\r\n"
                    "Accept: application/json\r\n"
                    "Connection: close\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n").encode("latin-1")
            payload = head + body
            trace["sent"] = True
            sock.sendall(payload)
            counts["out"] = len(payload)
            status, headers, response = self._read_response(sock, "POST", timeout)
            counts["in"] = len(response)
        except (ValueReflected, Refusal):
            raise
        except (OSError, ssl.SSLError, _Wire, ValueError, http.client.HTTPException):
            self._check_live(grant)
            raise Refusal("upstream_error") from None
        finally:
            if sock is not None:
                with self._lock:
                    grant.inflight.discard(sock)
                try:
                    sock.close()
                except OSError:
                    pass
        self._check_live(grant)
        header_blobs = [k.encode("latin-1", "replace") for k, _ in headers] + [v for _, v in headers]
        if has_hit([response, *header_blobs], patterns):
            raise ValueReflected("response")
        content_types = [v.decode("latin-1").split(";", 1)[0].strip().lower()
                         for k, v in headers if k.lower() == "content-type"]
        if not 200 <= status < 300 or content_types != ["application/json"]:
            raise Refusal("upstream_error")
        try:
            result = _loads(response)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise Refusal("upstream_error") from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise Refusal("upstream_error")
        with self._lock:
            grant.uses += 1
            self._persist()
        return counts

    # ------------------------------------------------------- github: create a private repo (T-7004)
    @staticmethod
    def _github_rebuild(body: dict) -> dict:
        """The seat's JSON, re-expressed from an allowlist. `private` is never accepted from the seat (any value
        is refused) and is always forced true here; nothing else GitHub's create-repo endpoint takes can ride along."""
        if "name" not in body or set(body) - ({"name", "description"} | set(_GH_BOOL_FIELDS)):
            raise Refusal("bad_request")
        name = body["name"]
        if not isinstance(name, str) or not _GH_NAME_RE.match(name) or name in (".", ".."):
            raise Refusal("bad_request")
        out = {"name": name}
        if "description" in body:
            d = body["description"]
            if not isinstance(d, str) or len(d) > 350 or any(ord(c) < 32 or ord(c) == 127 for c in d):
                raise Refusal("bad_request")
            out["description"] = d
        for k in _GH_BOOL_FIELDS:
            if k in body:
                if type(body[k]) is not bool:
                    raise Refusal("bad_request")
                out[k] = body[k]
        out["private"] = True
        return out

    def _github_create_repo(self, caller: Caller, req: Req, query: str):
        """The sole GitHub admin operation: kernel seat + live grant, POST /user/repos with a rebuilt private body."""
        self._audit_gate()
        if query or req.all("content-type") != ["application/json"]:
            raise Refusal("bad_request")
        payload = self._github_rebuild(self._body_obj(req))
        cred = self.creds.for_operation(GITHUB_OPERATION, caller.seat)
        if cred is None:
            if not self.creds.has_operation(GITHUB_OPERATION):
                raise Refusal("unknown_credential")
            self.audit.write("use_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=None,
                             method="POST", host=GITHUB_API_HOST, path=GITHUB_AUDIT_PATH, query_keys=[],
                             error="not_eligible")
            raise Refusal("not_eligible")
        base = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=cred.ref, method="POST",
                    host=GITHUB_API_HOST, path=GITHUB_AUDIT_PATH, query_keys=[])
        grant = None
        slot = False
        trace = {"sent": False}
        try:
            if caller.seat not in cred.eligible_seats:
                raise Refusal("not_eligible")
            grant = self._require_grant(caller.seat, cred.ref)
            with self._lock:
                if self._inflight.get(caller.seat, 0) >= INFLIGHT_PER_SEAT:
                    raise Refusal("rate_limited")
                self._inflight[caller.seat] = self._inflight.get(caller.seat, 0) + 1
                slot = True
            counts, result = self._forward_github_create_repo(grant, cred, payload, trace)
        except ValueReflected as vr:
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=cred.ref, grant=grant,
                                side=vr.side, plane="github", method="POST", host=GITHUB_API_HOST)
            raise Refusal("value_reflected") from None
        except Refusal as refusal:
            event = "use" if trace["sent"] else "use_denied"
            self.audit.write(event, critical=event == "use", status=refusal.status if event == "use" else None,
                             error=refusal.code, grant_id=grant.grant_id if grant else None,
                             **self._use_guard_fields(event, cred.ref), **base)
            raise
        finally:
            if slot:
                with self._lock:
                    self._inflight[caller.seat] -= 1
        self.audit.write("use", critical=True, status=200, bytes_out=counts["out"], bytes_in=counts["in"],
                         redactions=0, grant_id=grant.grant_id, created_repo=result["full_name"][:140],
                         **self._guard_fields(cred.ref), **base)
        return 200, {"ok": True, **result}

    @staticmethod
    def _github_dial(host: str, port: int, address: str, timeout: float):
        """Physical dial seam; policy inputs are fixed by the caller and tests redirect only the socket."""
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((address.split("%", 1)[0], port))
        return sock

    def _forward_github_create_repo(self, grant: Grant, cred: Credential, payload: dict, trace: dict):
        value = self._read_value(cred, grant)
        patterns = build_patterns(value, "Bearer " + value)
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if has_hit([body], patterns):
            raise ValueReflected("request")
        try:
            addrs = list(self._resolver(GITHUB_API_HOST, GITHUB_API_PORT))
        except OSError:
            raise Refusal("upstream_error") from None
        if not addrs or not all(_is_public(addr) for addr in addrs):
            raise Refusal("address_denied")
        try:
            ipaddress.ip_address(addrs[0].split("%", 1)[0])
        except ValueError:
            raise Refusal("address_denied") from None
        timeout = min(self._upstream_timeout, self._remaining(grant))
        if timeout <= 0:
            self._check_live(grant)
            raise Refusal("lease_expired")
        sock = None
        counts = {"out": 0, "in": 0}
        try:
            raw = self._github_dial(GITHUB_API_HOST, GITHUB_API_PORT, addrs[0], timeout)
            sock = raw
            self._register(grant, raw)
            try:
                tls = self._ctx.wrap_socket(raw, server_hostname=GITHUB_API_HOST)
            except ssl.SSLError:
                self._check_live(grant)
                raise Refusal("upstream_tls_error") from None
            self._register(grant, tls, old=raw)
            sock = tls
            self._check_live(grant)
            head = (f"POST {GITHUB_AUDIT_PATH} HTTP/1.1\r\n"
                    f"Host: {GITHUB_API_HOST}\r\n"
                    f"Authorization: Bearer {value}\r\n"
                    "User-Agent: pantheon-credential-proxy\r\n"
                    "Accept: application/vnd.github+json\r\n"
                    "X-GitHub-Api-Version: 2022-11-28\r\n"
                    "Content-Type: application/json\r\n"
                    "Connection: close\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n").encode("latin-1")
            out = head + body
            trace["sent"] = True
            sock.sendall(out)
            counts["out"] = len(out)
            status, headers, response = self._read_response(sock, "POST", timeout)
            counts["in"] = len(response)
        except (ValueReflected, Refusal):
            raise
        except (OSError, ssl.SSLError, _Wire, ValueError, http.client.HTTPException):
            self._check_live(grant)
            raise Refusal("upstream_error") from None
        finally:
            if sock is not None:
                with self._lock:
                    grant.inflight.discard(sock)
                try:
                    sock.close()
                except OSError:
                    pass
        self._check_live(grant)
        header_blobs = [k.encode("latin-1", "replace") for k, _ in headers] + [v for _, v in headers]
        if has_hit([response, *header_blobs], patterns):
            raise ValueReflected("response")
        content_types = [v.decode("latin-1").split(";", 1)[0].strip().lower()
                         for k, v in headers if k.lower() == "content-type"]
        if status != 201 or content_types != ["application/json"]:
            raise Refusal("upstream_error")
        try:
            doc = _loads(response)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise Refusal("upstream_error") from None
        # the proxy's own guarantee: a repo that is not private, or a reply missing its identity, is an anomaly
        if (not isinstance(doc, dict) or doc.get("private") is not True or not isinstance(doc.get("full_name"), str)
                or not isinstance(doc.get("html_url"), str)):
            raise Refusal("upstream_error")
        with self._lock:
            grant.uses += 1
            self._persist()
        return counts, {"full_name": doc["full_name"], "html_url": doc["html_url"]}

    # --------------------------------------------- A-2 write-without-return acquisition (T-6593)
    _FETCH_KEYS = frozenset({"recipe", "operation", "expected_version", "idempotency_key", "params"})

    @staticmethod
    def _fetch_refusal(reason: str) -> Refusal:
        assert reason in FETCH_REASONS
        return Refusal("acquisition_fetch_failed", reason=reason)

    def _fetch_acquire(self, caller: Caller, req: Req):
        """POST /v1/acquisitions/fetch: the proxy runs ONE reviewed recipe's HTTP call itself, extracts the new
        credential from the JSON response and writes it through the T-6591 machinery. The caller names a recipe
        and typed params; it never supplies a host, path, extractor, target or value, and gets receipt metadata."""
        self._audit_gate()
        if self.recipes is None:
            raise Refusal("acquisitions_fetch_disabled")
        obj = self._body_obj(req)
        operation, expected, idem = obj.get("operation"), obj.get("expected_version"), obj.get("idempotency_key")
        ref, params = obj.get("recipe"), obj.get("params")
        if (set(obj) != self._FETCH_KEYS
                or operation not in ("create", "replace") or not _is_int(expected)
                or expected < (0 if operation == "create" else 1) or (operation == "create" and expected != 0)
                or not isinstance(idem, str) or not _IDEMPOTENCY_KEY_RE.match(idem)
                or not isinstance(ref, str) or not _RECIPE_REF_RE.match(ref) or not isinstance(params, dict)):
            raise Refusal("bad_request")
        recipe = self.recipes.get(ref)
        cred = self.creds.get(recipe.target) if recipe is not None else None
        if (cred is None or cred.tier != "agent-managed" or cred.kind != "http-header"
                or caller.seat not in recipe.eligible_seats or caller.seat not in cred.eligible_seats):
            self.audit.write("acquisition_denied", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=recipe.target if recipe is not None else None, operation=operation,
                             error="acquisition_denied")
            raise Refusal("acquisition_denied")
        try:
            recipe.check_params(params)
            bad = False
        except _recipes_mod().ParamError:
            bad = True
        if bad:
            raise Refusal("bad_param")
        digest = hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=True).encode("ascii")).hexdigest()
        cmd = AcquisitionCommand(operation, recipe.target, expected, idem, None, None, "fetched", recipe.ref, digest)
        try:
            # The lock is held through the upstream fetch on purpose: one acquisition protocol at a time keeps
            # the CAS precheck, the fetching record and the write ordered, and acquisitions are rare. Bound:
            # one monotonic deadline (recipe timeout_s, at most the proxy's upstream timeout, 30 s by default)
            # starts just before name resolution; dial, TLS handshake, send and read each get only the time
            # remaining. NOT bounded by the proxy: the system resolver call itself, and the store calls, which
            # have the store client's own timeout.
            with self._acquisition_lock:
                return self._fetch_locked(cmd, recipe, params, caller)
        except Refusal as r:
            r.__cause__ = r.__context__ = None      # only the fixed code and closed-enum extras leave this route
            raise

    def _version_exists(self, ref: str, version: int) -> bool:
        try:
            self.store.read_version(ref, "agent-managed", version)
            return True
        except StoreError as exc:
            absent = str(exc) == STORE_NO_SUCH_VERSION
        if absent:
            return False
        raise Refusal("store_unavailable")

    def _fetch_locked(self, cmd: AcquisitionCommand, recipe, params: dict, caller: Caller):
        idem, ref, expected = cmd.idempotency_key, cmd.cred, cmd.expected_version
        with self._lock:
            prior = self._acquisitions.get(idem)
        if prior is not None:                         # a replay never fetches again
            if not self._same_acquisition(prior, cmd, caller):
                raise Refusal("idempotency_conflict")
            if prior.state == "complete":
                self.audit.write("acquisition_replayed", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                                 original_pid=prior.pid, cred=ref, operation=cmd.operation,
                                 acquisition_receipt_id=prior.acquisition_receipt_id, expected_version=expected,
                                 result_version=prior.result_version, idempotency_key=idem,
                                 acquisition_state="complete", **self._fetch_audit(prior))
                return 200, self._acquisition_public(prior, True)
            if prior.provider_key_id is not None:
                return self._resume_provider_lifecycle(prior, recipe, caller)
            if prior.state == "conflict":
                raise Refusal("version_conflict")
            return self._resume_acquisition(prior, cmd, caller)      # only a stored version recovers a fetched record
        # CAS precheck: the provider is never asked for a key the store would then refuse. The CAS on write
        # stays authoritative; a race lost after the fetch drops the value and is audited as partial/conflict.
        if (cmd.operation == "replace" and not self._version_exists(ref, expected)) or self._version_exists(
                ref, expected + 1):
            raise Refusal("version_conflict")
        cutoff = self.clock.time() - 24 * 3600
        with self._lock:
            minted = sum(1 for r in self._acquisitions.values() if r.source == "fetched" and r.recipe == recipe.ref
                         and r.seat == caller.seat and r.created_epoch >= cutoff)
        if minted >= recipe.max_per_24h:
            raise Refusal("rate_limited")
        auth = grant = None
        if recipe.auth is not None:
            auth = self.creds.get(recipe.auth)
            deny = dict(seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=recipe.auth, method=recipe.method,
                        host=recipe.host, path=recipe.path, query_keys=[])
            if (auth is None or auth.kind not in ("http-header", ACQUISITION_AUTH_KIND)
                    or caller.seat not in auth.eligible_seats):
                self.audit.write("use_denied", error="not_eligible", **deny)
                raise Refusal("not_eligible")
            if _match_destination(auth, recipe.host, recipe.port, recipe.path, recipe.method) is None:
                self.audit.write("use_denied", error="destination_denied", **deny)
                raise Refusal("destination_denied")
            try:
                grant = self._require_grant(caller.seat, auth.ref)
                code = None
            except Refusal as refusal:
                code = refusal.code
            if code:
                self.audit.write("use_denied", error=code, **deny)
                raise Refusal(code)
        prior_provider_id = None
        if cmd.operation == "replace" and recipe.provider_pointer is not None:
            try:
                old = self.store.read_version(ref, "agent-managed", expected)
            except StoreError:
                raise Refusal("store_unavailable") from None
            marker = old.get("marker") if isinstance(old, dict) else None
            # T-7740 H7: trust the id only from this recipe's own fetched marker for exactly this version and
            # target. Two recipes may share a target; a renamed recipe cannot retire keys it did not record.
            if (isinstance(marker, dict) and marker.get("schema") == SCHEMA_ACQUISITION_MARKER
                    and marker.get("source") == "fetched" and marker.get("recipe") == recipe.ref
                    and marker.get("cred") == ref and marker.get("version") == expected
                    and old.get("version") == expected):
                candidate = marker.get("provider_key_id")
                if (isinstance(candidate, str) and recipe.provider_id_pattern is not None
                        and recipe.provider_id_pattern.fullmatch(candidate) is not None
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate)):
                    prior_provider_id = candidate
            if prior_provider_id is None:
                # A caller cannot bind a deletion locator to a pre-existing value. Only a provider id already
                # carried by the durable store marker is trusted for automatic retirement.
                raise Refusal("bad_param")
            # T-7740 H3: BEFORE the fetching record and BEFORE any mint POST, retire old keys that earlier
            # replaces recorded and that a durably stored newer version superseded. Only recorded
            # prior_provider_key_ids are ever deleted; a failure refuses here, so nothing is minted.
            self._retire_superseded_keys(ref, recipe, caller, auth, grant)
        rec = AcquisitionRecord(
            "a_" + secrets.token_hex(24), idem, cmd.operation, ref, caller.seat, caller.uid, caller.pid, expected,
            expected + 1, expected if cmd.operation == "replace" else None, None, None, "fetching", None,
            False, False, False, self.clock.time(), None, "fetched", recipe.ref, cmd.params_digest)
        self.audit.write("acquisition_fetch_intent", critical=True, seat=caller.seat, uid=caller.uid, pid=caller.pid,
                         cred=ref, operation=cmd.operation, acquisition_receipt_id=rec.acquisition_receipt_id,
                         expected_version=expected, idempotency_key=idem, acquisition_state="fetching",
                         **self._fetch_audit(rec))
        self._record_acquisition(rec)                 # `fetching` is durable before any upstream byte
        # OpenRouter documents neither create idempotency nor a unique list/current-key join back to this POST.
        # Process death after authority commit but before response extraction can therefore leave an unknown
        # provider result. The durable, non-replayable `fetching` state prevents a duplicate mint; it does not
        # claim that an unidentified provider-side key can be reconciled or cleaned up.
        value, provider_id, authority_commit = self._fetch_or_fail(rec, recipe, params, caller, auth, grant)
        if provider_id is not None and _provider_id_echoes(provider_id, value):
            # H1: the "non-secret" locator shares a 12-byte window with the minted value. It never reaches the
            # record, the store marker, the audit or the receipt; the just-minted key is revoked with it once.
            self._revoke_provider(rec, recipe, provider_id, caller, auth, grant, "new", authority_commit)
            rec.state, rec.error = "partial", "fetch_failed"
            try:
                self._persist_acquisitions()
            except OSError:
                pass
            self._audit_partial(rec, caller, "provider_id_echo")
            raise Refusal("acquisition_partial")
        rec.provider_key_id = provider_id
        rec.prior_provider_key_id = prior_provider_id
        rec.provider_revoke_state = "pending_old" if prior_provider_id is not None else None
        if provider_id is not None:
            try:
                self._persist_acquisitions()
            except OSError:
                # No store write happened. Best-effort compensating revoke is still attempted below; with no write
                # attempted no late landing is possible, so no write-ahead record is required (and none could be
                # made: the state file just refused a write).
                self._revoke_new_after_failure(rec, recipe, caller, auth, grant, authority_commit,
                                               write_ahead=False)
                raise Refusal("acquisition_partial") from None
        try:
            if provider_id is None:
                return self._write_acquisition(rec, value, caller)
            self._write_acquisition(rec, value, caller, finish=False)
        except Refusal:
            predicted = self._read_predicted(rec)
            definitely_not_stored = (rec.state == "conflict"
                                     or (predicted is not None and predicted.get("value") != value))
            if predicted is None and not definitely_not_stored:
                try:
                    definitely_not_stored = not self._version_exists(rec.cred, rec.expected_result_version)
                except Refusal:
                    pass
            if provider_id is not None and definitely_not_stored:
                self._revoke_new_after_failure(rec, recipe, caller, auth, grant, authority_commit)
                if rec.provider_revoke_state != "new_revoked":
                    raise Refusal("acquisition_partial")
            if rec.state == "fetching":               # the value was fetched but could not be stored
                rec.state, rec.error = "partial", "fetch_failed"
                try:
                    self._persist_acquisitions()
                except OSError:
                    pass
            raise
        if prior_provider_id is not None:
            if not self._revoke_provider(rec, recipe, prior_provider_id, caller, auth, grant, "old",
                                         authority_commit):
                rec.provider_revoke_state = "pending_old"
                try:
                    self._persist_acquisitions()
                except OSError:
                    pass
                self._audit_partial(rec, caller, "provider_revoke_failed")
                raise Refusal("acquisition_partial")
            rec.provider_revoke_state = "old_revoked"
            try:
                self._persist_acquisitions()
            except OSError:
                raise Refusal("acquisition_partial") from None
        return self._finish_acquisition(rec, caller, replayed=False)

    def _fetch_or_fail(self, rec: AcquisitionRecord, recipe, params: dict, caller: Caller, auth, grant) -> tuple:
        trace = {"sent": False, "status": None, "out": 0, "in": 0, "authority_commit": None}
        failure = reflected = None
        try:
            value, provider_id, authority_commit = self._fetch_leg(recipe, params, auth, grant, trace)
        except ValueReflected as vr:
            reflected = vr.side
        except Refusal as refusal:
            failure = refusal
        except Exception as exc:                      # a bug or a hostile byte: fixed code only, never stringified
            log.error("fetch failure: %s", type(exc).__name__)
            failure = Refusal("internal_error")
        if reflected is None and failure is None:
            if auth is not None:
                self.audit.write("use", critical=True, seat=caller.seat, uid=caller.uid, pid=caller.pid,
                                 cred=auth.ref, method=recipe.method, host=recipe.host, path=recipe.path,
                                 query_keys=[], status=trace["status"], bytes_out=trace["out"],
                                 bytes_in=trace["in"], redactions=0, grant_id=grant.grant_id,
                                 **self._guard_fields(auth.ref))
            self.audit.write("acquisition_fetched", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=rec.cred,
                             operation=rec.operation, acquisition_receipt_id=rec.acquisition_receipt_id,
                             upstream_status=trace["status"], **self._fetch_audit(rec))
            return value, provider_id, authority_commit
        rec.state, rec.error = "partial", "fetch_failed"
        try:
            self._persist_acquisitions()
        except OSError:
            pass
        code = "value_reflected" if reflected else failure.code
        if auth is not None:
            event = "use" if trace["sent"] else "use_denied"
            self.audit.write(event, critical=False, seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=auth.ref,
                             method=recipe.method, host=recipe.host, path=recipe.path, query_keys=[],
                             status=trace["status"], error=code, grant_id=grant.grant_id,
                             **self._use_guard_fields(event, auth.ref))
        if reflected:
            self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=auth.ref if auth else rec.cred,
                                grant=grant, side=reflected, plane="acquisition", method=recipe.method,
                                host=recipe.host)
        reason = failure.extra.get("reason") if failure is not None else None
        self.audit.write("acquisition_partial", seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=rec.cred,
                         operation=rec.operation, acquisition_receipt_id=rec.acquisition_receipt_id,
                         expected_version=rec.expected_version, error="fetch_failed", reason=reason or code,
                         acquisition_state="partial", upstream_status=trace["status"], **self._fetch_audit(rec))
        if reflected:
            raise Refusal("value_reflected")
        raise Refusal(failure.code, failure.status, **failure.extra)

    def _provider_auth(self, recipe, caller: Caller):
        """Re-establish the recipe's reviewed authority for a lifecycle retry; returns no value bytes."""
        auth = self.creds.get(recipe.auth) if recipe.auth is not None else None
        if (auth is None or auth.kind not in ("http-header", ACQUISITION_AUTH_KIND)
                or caller.seat not in auth.eligible_seats
                or _match_destination(auth, recipe.host, recipe.port,
                                      recipe.revoke_path_prefix + "x", recipe.revoke_method) is None):
            raise Refusal("acquisition_denied")
        grant = self._require_grant(caller.seat, auth.ref)
        return auth, grant

    def _resume_provider_lifecycle(self, rec: AcquisitionRecord, recipe, caller: Caller):
        self._audit_resumed("acquisition_resumed", rec, caller)
        stored = self._read_predicted(rec)
        if rec.state == "conflict":
            if rec.provider_revoke_state != "new_revoked":
                auth, grant = self._provider_auth(recipe, caller)
                self._revoke_new_after_failure(rec, recipe, caller, auth, grant)
            if rec.provider_revoke_state == "new_revoked":
                raise Refusal("version_conflict")
            raise Refusal("acquisition_partial")
        if stored is None or not self._marker_matches(rec, stored):
            try:
                definitely_absent = not self._version_exists(rec.cred, rec.expected_result_version)
            except Refusal:
                definitely_absent = False
            if definitely_absent and rec.provider_revoke_state != "new_revoked":
                auth, grant = self._provider_auth(recipe, caller)
                self._revoke_new_after_failure(rec, recipe, caller, auth, grant)
            raise Refusal("acquisition_partial")
        if rec.provider_revoke_state in ("new_revoked", "cleanup_failed", "late_store_old_revoked"):
            # The version landed after this transaction already concluded "not stored" and tried to revoke the
            # new provider key (a late server-side commit after a client-side timeout). The stored value may be
            # a dead key, so the record never completes here and the old key is never retired: retiring it
            # could leave zero live keys behind a "complete" receipt. Recovery is a reviewed manual step.
            self._audit_partial(rec, caller, "provider_new_key_revoked_after_store")
            raise Refusal("acquisition_partial")
        rec.state, rec.result_version, rec.error = "store_written", rec.expected_result_version, None
        if rec.prior_provider_key_id is not None and rec.provider_revoke_state != "old_revoked":
            auth, grant = self._provider_auth(recipe, caller)
            if not self._revoke_provider(rec, recipe, rec.prior_provider_key_id, caller, auth, grant, "old"):
                rec.provider_revoke_state = "pending_old"
                try:
                    self._persist_acquisitions()
                except OSError:
                    pass
                raise Refusal("acquisition_partial")
            rec.provider_revoke_state = "old_revoked"
        try:
            self._persist_acquisitions()
        except OSError:
            raise Refusal("acquisition_partial") from None
        return self._finish_acquisition(rec, caller, replayed=True)

    def _revoke_new_after_failure(self, rec: AcquisitionRecord, recipe, caller: Caller, auth, grant,
                                  authority_commit=None, *, write_ahead: bool = True) -> None:
        if write_ahead:
            # T-7740 (i): a store write was attempted, so it may still land late. Record the cleanup as attempted
            # and unconfirmed (`cleanup_failed`, which the replay guard refuses on) durably BEFORE the DELETE. If
            # that cannot be persisted, send nothing: a live key a replay can still retire is recoverable; a
            # revoked new key that the disk does not know about could let a replay retire the old key too.
            previous = rec.provider_revoke_state
            rec.provider_revoke_state = "cleanup_failed"
            try:
                self._persist_acquisitions()
            except OSError:
                rec.provider_revoke_state = previous
                self._audit_partial(rec, caller, "state_unavailable")
                return
        ok = self._revoke_provider(rec, recipe, rec.provider_key_id, caller, auth, grant, "new",
                                   authority_commit)
        rec.provider_revoke_state = "new_revoked" if ok else "cleanup_failed"
        try:
            self._persist_acquisitions()
        except OSError:
            pass              # with write_ahead the disk already says cleanup_failed, which refuses the same way

    def _retire_superseded_keys(self, ref: str, recipe, caller: Caller, auth, grant) -> None:
        """T-7740 H3 + late-landed recovery. Called by a lifecycle `replace` BEFORE its fetching record exists and
        BEFORE any mint POST. For each earlier record of this target AND this recipe whose old-key retirement is
        outstanding (`pending_old`) or whose new key landed late after it was revoked (`new_revoked`,
        `cleanup_failed`), and whose own version is durably stored with its marker (so a newer version superseded
        the old key), DELETE that record's recorded `prior_provider_key_id`, and only that id. A record whose
        version never landed is skipped: its old key is still the live one. The new key of a late-landed record is
        never deleted here; while its version is current it is the immediate prior that this replace retires after
        its own store write. Each DELETE is one counted use of the caller's live grant (grants have no use cap; the
        lease bounds them). The stale record may belong to another eligible seat (same target and recipe); its
        audit rows name it as `record_seat` beside the caller's `seat` (T-7897). Any failure refuses before the
        mint, so live keys never pile up behind a broken DELETE. That includes a store read of a record's version
        that fails for any reason other than STORE_NO_SUCH_VERSION (T-7897; it used to skip the record): it refuses
        before that record's DELETE and before any further traffic, though an earlier stale record's in-bound
        DELETE may already have been sent. A re-DELETE of an id that is already gone succeeds only because 404 is
        in the recipe's revoke status, which the recipe loader requires for every lifecycle recipe (T-7740 MED-1). The recovery is supervised only
        when the recipe's auth credential is Reserved and always-ask, so each grant needs an approval (true for the
        OpenRouter recipe); with an auto-granted auth it is an ordinary seat action."""
        with self._lock:
            stale = [r for r in self._acquisitions.values()
                     if r.source == "fetched" and r.cred == ref and r.recipe == recipe.ref
                     and r.prior_provider_key_id is not None
                     and r.provider_revoke_state in ("pending_old", "new_revoked", "cleanup_failed")]
        for r in sorted(stale, key=lambda x: x.expected_result_version):
            try:
                stored = self.store.read_version(r.cred, "agent-managed", r.expected_result_version)
            except StoreError as exc:
                if str(exc) == STORE_NO_SUCH_VERSION:
                    continue                          # never landed: its old key is still the live one
                # Unknown whether this version superseded the old key: refuse rather than skip (T-7897, P1).
                self._audit_partial(r, caller, "store_unavailable", name_record_seat=True)
                raise Refusal("acquisition_partial") from None
            if not self._marker_matches(r, stored):
                continue
            ok = self._revoke_provider(r, recipe, r.prior_provider_key_id, caller, auth, grant, "superseded")
            if ok:
                previous = r.provider_revoke_state
                r.provider_revoke_state = "old_revoked" if previous == "pending_old" else "late_store_old_revoked"
                try:
                    self._persist_acquisitions()
                except OSError:
                    # A later re-DELETE then finds the key gone; that 404 counts as success only because the loader
                    # requires 404 in every lifecycle recipe's revoke status (T-7740 MED-1).
                    r.provider_revoke_state, ok = previous, False
            if not ok:
                self._audit_partial(r, caller, "provider_revoke_outstanding", name_record_seat=True)
                raise Refusal("acquisition_partial")

    def _revoke_provider(self, rec: AcquisitionRecord, recipe, provider_id: str, caller: Caller,
                         auth, grant, disposition: str, authority_commit=None) -> bool:
        """One reviewed DELETE. The provider id is validated, non-secret metadata; no response bytes escape.
        T-7740 H5: every outcome after the send leaves a `use` record, the failure records carry the true reason
        (a provider 2xx whose critical use record cannot be written is `audit_unavailable`, never a provider
        failure), and an unexpected exception type is a fixed `internal_error`, never an unaudited escape. False
        always leaves the caller's record retryable; a retry that finds the key already gone accepts 404."""
        if (not isinstance(provider_id, str) or recipe.provider_id_pattern is None
                or recipe.provider_id_pattern.fullmatch(provider_id) is None
                or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", provider_id) is None):
            return False
        if authority_commit is not None and not self._valid_fetch_authority_commit(authority_commit, grant, auth):
            return False
        trace = {"sent": False, "status": None, "out": 0, "in": 0}

        def failed(code: str) -> bool:
            # Two independent non-critical rows: a failure in one (a bug, never I/O: a non-critical append does not
            # raise) cannot suppress the other. A degraded auditor already refuses the next request at the gate.
            event = "use" if trace["sent"] else "use_denied"
            try:
                self.audit.write(event, seat=caller.seat, uid=caller.uid, pid=caller.pid, cred=auth.ref,
                                 method="DELETE", host=recipe.host, path=recipe.revoke_path_prefix,
                                 query_keys=[], status=trace["status"], error=code, grant_id=grant.grant_id,
                                 **self._use_guard_fields(event, auth.ref))
            except Exception as exc:
                log.error("provider revoke use audit failed: %s", type(exc).__name__)
            try:
                self.audit.write("acquisition_provider_revoke_failed", seat=caller.seat, uid=caller.uid,
                                 pid=caller.pid, cred=rec.cred, operation=rec.operation,
                                 acquisition_receipt_id=rec.acquisition_receipt_id, error=code,
                                 upstream_status=trace["status"], provider_disposition=disposition,
                                 record_seat=rec.seat, **self._fetch_audit(rec))
            except Exception as exc:
                log.error("provider revoke failure audit failed: %s", type(exc).__name__)
            return False

        try:
            status, headers, body, pats = self._provider_delete_exchange(
                recipe, recipe.revoke_path_prefix + provider_id, auth, grant, trace, authority_commit is not None)
            blobs = [body] + [k.encode("latin-1", "replace") for k, _ in headers] + [v for _, v in headers]
            if has_hit(blobs, pats):
                self._on_reflection(seat=caller.seat, uid=caller.uid, pid=caller.pid, under=auth.ref,
                                    grant=grant, side="response", plane="acquisition", method="DELETE",
                                    host=recipe.host)
                return failed("value_reflected")
            if status not in recipe.revoke_status or any(k.lower() == "content-encoding" for k, _ in headers):
                return failed("provider_revoke_failed")
        except (Refusal, OSError, ssl.SSLError, _Wire, ValueError, http.client.HTTPException):
            return failed("provider_revoke_failed")
        except Exception as exc:                      # a bug or a hostile byte: fixed code only, never stringified
            log.error("provider revoke failure: %s", type(exc).__name__)
            return failed("internal_error")
        try:
            self.audit.write("use", critical=True, seat=caller.seat, uid=caller.uid, pid=caller.pid,
                             cred=auth.ref, method="DELETE", host=recipe.host, path=recipe.revoke_path_prefix,
                             query_keys=[], status=status, bytes_out=trace["out"], bytes_in=trace["in"],
                             redactions=0, grant_id=grant.grant_id, **self._guard_fields(auth.ref))
        except Refusal:
            # The provider accepted the DELETE but its use record could not be written: fail closed (retryable)
            # and say so truthfully. The retry's DELETE is answered 404 (already absent), which the loader requires
            # in every lifecycle recipe's revoke status, and writes the full pair.
            return failed("audit_unavailable")
        self.audit.write("acquisition_provider_revoked", seat=caller.seat, uid=caller.uid, pid=caller.pid,
                         cred=rec.cred, operation=rec.operation,
                         acquisition_receipt_id=rec.acquisition_receipt_id,
                         provider_disposition=disposition, record_seat=rec.seat, **self._fetch_audit(rec))
        return True

    def _provider_delete_exchange(self, recipe, path: str, auth, grant, trace: dict, committed: bool) -> tuple:
        """The DELETE wire exchange: resolve, dial the checked address, TLS, send, read. -> (status, headers, body,
        value patterns of the auth credential). A sent request is one counted use of the grant whatever follows
        (T-7740 H5: the resume path used to count only a successful DELETE). Without an authority commit the
        socket is bound to the grant's lease; with one, the committed transaction finishes off the lease."""
        sock = None
        try:
            secret = self._read_value(auth, grant)
            pats = build_patterns(secret, auth.fmt.replace("{value}", secret))
            t0 = self._fetch_clock()
            addrs = list(self._resolver(recipe.host, recipe.port))
            if not self._all_public(addrs):
                raise Refusal("address_denied")
            timeout = min(float(recipe.timeout_s), self._upstream_timeout)
            if not committed:
                timeout = min(timeout, self._remaining(grant))
            if timeout <= 0:
                raise Refusal("lease_expired")
            deadline = t0 + timeout

            def left():
                remaining = deadline - self._fetch_clock()
                if remaining <= 0:
                    raise _Wire("timeout")
                return remaining

            raw = self._acquisition_dial(recipe.host, recipe.port, addrs[0], left())
            sock = raw
            if not committed:
                self._register(grant, raw)
            raw.settimeout(left())
            tls = self._ctx.wrap_socket(raw, server_hostname=recipe.host)
            if not committed:
                self._register(grant, tls, old=raw)
            sock = tls
            if not committed:
                self._check_live(grant)
            host_hdr = recipe.host if recipe.port == 443 else f"{recipe.host}:{recipe.port}"
            head = (f"DELETE {path} HTTP/1.1\r\nHost: {host_hdr}\r\nAccept: application/json\r\n"
                    "Accept-Encoding: identity\r\nConnection: close\r\nContent-Length: 0\r\n").encode("latin-1")
            head += auth.header.encode("latin-1") + b": " + auth.fmt.replace(
                "{value}", secret).encode("utf-8") + b"\r\n\r\n"
            sock.settimeout(left())
            sock.sendall(head)
            trace["sent"], trace["out"] = True, len(head)
            with self._lock:
                grant.uses += 1
                self._persist()
            status, headers, body = self._read_response(sock, "DELETE", left(), limit=MAX_FETCH_RESPONSE)
            trace["status"], trace["in"] = status, len(body)
            if not committed:
                self._check_live(grant)
            return status, headers, body, pats
        finally:
            if sock is not None:
                if not committed:
                    with self._lock:
                        grant.inflight.discard(sock)
                try:
                    sock.close()
                except OSError:
                    pass

    @staticmethod
    def _acquisition_dial(host: str, port: int, address: str, timeout: float):
        """Physical dial seam; policy inputs are fixed by the caller and tests redirect only the socket."""
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((address.split("%", 1)[0], port))
        return sock

    @staticmethod
    def _all_public(addrs: list) -> bool:
        try:
            return bool(addrs) and all(_is_public(a) for a in addrs)
        except (ValueError, TypeError, AttributeError):
            return False

    def _send_fetch_authority_commit(self, grant, auth, sock, payload: bytes, trace: dict):
        if grant is None:
            sock.sendall(payload)
            trace["sent"], trace["out"] = True, len(payload)
            return None
        # The fixed recipe bounds payload size, destination and socket timeout. Holding the proxy lock only
        # across this small send linearizes lease cancellation against the authority commit: a completed revoke
        # wins before this block, while a complete send detaches/counts before a later revoke can abort it.
        # Response wait, extraction, store I/O and provider lifecycle work all happen after the lock is released.
        with self._lock:
            self._check_live(grant)
            sock.sendall(payload)
            trace["sent"], trace["out"] = True, len(payload)
            grant.inflight.discard(sock)
            grant.uses += 1
            self._persist()
            token = _FetchAuthorityCommit(_FETCH_AUTHORITY_SEAL, grant, auth.ref)
            trace["authority_commit"] = token
            return token

    @staticmethod
    def _valid_fetch_authority_commit(authority_commit, grant, auth) -> bool:
        return (type(authority_commit) is _FetchAuthorityCommit
                and authority_commit._seal is _FETCH_AUTHORITY_SEAL
                and authority_commit.grant is grant
                and auth is not None and authority_commit.auth_ref == auth.ref)

    def _fetch_leg(self, recipe, params: dict, auth, grant, trace: dict) -> tuple:
        """The fixed upstream call and the extraction. Every failure is a fixed code or a closed-enum reason; a
        Refusal is raised outside any `except` block, so its __context__ never holds a response byte."""
        body = recipe.build_body(params)
        pats = []
        if auth is not None:
            secret = self._read_value(auth, grant)
            pats = build_patterns(secret, auth.fmt.replace("{value}", secret))
        host_hdr = recipe.host if recipe.port == 443 else f"{recipe.host}:{recipe.port}"
        lines = [f"{recipe.method} {recipe.path} HTTP/1.1", f"Host: {host_hdr}", "Accept: application/json",
                 "Accept-Encoding: identity", "Connection: close"]
        lines += [f"{k}: {v}" for k, v in recipe.headers]
        if body:
            lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
        elif recipe.method != "GET":
            lines.append("Content-Length: 0")
        head = ("\r\n".join(lines) + "\r\n").encode("latin-1")
        if auth is not None:
            head += auth.header.encode("latin-1") + b": " + auth.fmt.replace("{value}", secret).encode("utf-8") + b"\r\n"
        head += b"\r\n"
        if pats and has_hit([body, recipe.path.encode("latin-1"), *(v.encode("latin-1") for _, v in recipe.headers)],
                            pats):
            raise ValueReflected("request")
        t0 = self._fetch_clock()                      # the one overall deadline starts before resolution
        try:
            addrs = list(self._resolver(recipe.host, recipe.port))
        except OSError:
            addrs = None
        if addrs is None:
            raise Refusal("upstream_error")
        if not self._all_public(addrs):
            raise Refusal("address_denied")
        timeout = min(float(recipe.timeout_s), self._upstream_timeout)
        if grant is not None:
            timeout = min(timeout, self._remaining(grant))
            if timeout <= 0:
                self._check_live(grant)
                raise Refusal("lease_expired")
        deadline = t0 + timeout

        def left() -> float:                          # time remaining for the next step; _Wire when spent
            rem = deadline - self._fetch_clock()
            if rem <= 0:
                raise _Wire("timeout")
            return rem
        reg = (lambda s, old=None: self._register(grant, s, old=old)) if grant is not None else (lambda s, old=None: None)
        sock, err, refusal, got = None, None, None, None
        try:
            raw = self._acquisition_dial(recipe.host, recipe.port, addrs[0], left())
            sock = raw
            reg(raw)
            raw.settimeout(left())
            try:
                tls = self._ctx.wrap_socket(raw, server_hostname=recipe.host)
            except ssl.SSLError:
                tls = None
            if tls is None:
                err = "upstream_tls_error"
            else:
                reg(tls, old=raw)
                sock = tls
                if grant is not None:
                    self._check_live(grant)
                sock.settimeout(left())
                self._send_fetch_authority_commit(grant, auth, sock, head + body, trace)
                got = self._read_response(sock, recipe.method, left(), limit=MAX_FETCH_RESPONSE)
        except Refusal as r:
            refusal = r
        except (OSError, ssl.SSLError, _Wire, ValueError, http.client.HTTPException):
            err = "upstream_error"
        finally:
            if sock is not None:
                if grant is not None:
                    with self._lock:
                        grant.inflight.discard(sock)
                try:
                    sock.close()
                except OSError:
                    pass
        if grant is not None and not trace["sent"]:
            self._check_live(grant)
        if refusal is not None:
            raise Refusal(refusal.code, refusal.status)
        if err is not None:
            raise Refusal(err)
        status, headers, response = got
        trace["status"], trace["in"] = status, len(response)
        blobs = [response] + [k.encode("latin-1", "replace") for k, _ in headers] + [v for _, v in headers]
        if pats and has_hit(blobs, pats):
            raise ValueReflected("response")
        types = [v.decode("latin-1").split(";", 1)[0].strip().lower() for k, v in headers if k.lower() == "content-type"]
        if status not in recipe.status:
            raise self._fetch_refusal("fetch_status")
        if any(k.lower() == "content-encoding" for k, _ in headers):
            raise self._fetch_refusal("encoding")
        if types != ["application/json"]:
            raise self._fetch_refusal("content_type")
        try:
            doc, bad = _loads(response), False
        except (ValueError, UnicodeDecodeError, RecursionError):
            doc, bad = None, True
        if bad:
            raise self._fetch_refusal("malformed_json")
        try:
            value, why = recipe.extract(doc), None
        except _recipes_mod().ExtractError as exc:
            value, why = None, exc.reason
        if why is not None:
            raise self._fetch_refusal(why)
        try:
            vb = value.encode("utf-8")
        except UnicodeEncodeError:                    # a lone surrogate from a \ud800 escape
            vb = None
        if vb is None:
            raise self._fetch_refusal("value_shape")
        if (not 1 <= len(vb) <= MAX_ACQUISITION_VALUE or value != value.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
                or (recipe.value_pattern is not None and not recipe.value_pattern.fullmatch(value))):
            raise self._fetch_refusal("value_shape")
        if pats and has_hit([vb], pats):
            raise ValueReflected("response")
        # the caller may not choose what is stored (A-2(2)): a value embedding a param (8+ bytes; a shorter one
        # cannot carry a credential) is refused
        for p in params.values():
            if len(p.encode("utf-8")) >= 8 and has_hit([vb], build_patterns(p, p)):
                raise self._fetch_refusal("value_echo")
        try:
            provider_id = recipe.extract_provider_id(doc)
        except _recipes_mod().ExtractError as exc:
            raise self._fetch_refusal(exc.reason) from None
        return value, provider_id, trace["authority_commit"]

    def _read_value(self, cred: Credential, grant: Grant, *, ssh: bool = False) -> str:
        try:
            value = self.store.read(cred.ref, cred.tier)
        except StoreError:
            value = None
        if ssh:       # an OpenSSH private key: multi-line, so newlines are allowed; nothing else is
            ok = (isinstance(value, str) and 64 <= len(value) <= 16384 and "-----BEGIN OPENSSH PRIVATE KEY-----" in value
                  and not any((ord(c) < 32 and c not in "\n\r\t") or ord(c) == 127 for c in value))
        else:
            ok = (isinstance(value, str) and len(value.encode("utf-8")) >= MIN_CREDENTIAL_VALUE_BYTES
                  and not any(ord(c) < 32 or ord(c) == 127 for c in value))
        if not ok:
            self.audit.write("store_error", seat=grant.seat, uid=grant.uid, cred=cred.ref, grant_id=grant.grant_id,
                             error="store_unavailable")
            raise Refusal("store_unavailable")
        return value

    def _remaining(self, g: Grant) -> float:
        return min(g.expires_epoch - self.clock.time(), g.deadline_mono - self.clock.monotonic())

    def _check_live(self, g: Grant) -> None:
        err = self._grant_error(g)
        if err:
            raise Refusal(err)

    def _register(self, g: Grant, sock, old=None) -> None:
        with self._lock:
            if old is not None:
                g.inflight.discard(old)
            g.inflight.add(sock)
            if g.ended is not None or self._grant_dead(g):
                _abort(sock)

    def _forward(self, g: Grant, cred: Credential, dest: Destination, addrs: list, req: Req, target: str,
                 trace: Optional[dict] = None):
        trace = trace if trace is not None else {"sent": False}
        value = self._read_value(cred, g)
        injected = cred.fmt.replace("{value}", value)
        pats = build_patterns(value, injected)
        # request side (T-6521): refuse before connect if anything bound upstream carries a window of the value
        t_b = target.encode("latin-1", "replace")
        blobs = [req.body, t_b, urllib.parse.unquote_to_bytes(target)]
        for k, v in self._forwarded(req, cred):
            blobs += [k.encode("latin-1", "replace"), v.encode("latin-1", "replace")]
        if has_hit(blobs, pats):
            raise ValueReflected("request")
        del blobs
        timeout = min(self._upstream_timeout, self._remaining(g))
        if timeout <= 0:
            self._check_live(g)
            raise Refusal("lease_expired")
        sock = None
        counts = {"out": 0, "in": 0, "redactions": 0}
        try:
            fam = socket.AF_INET6 if ":" in addrs[0] else socket.AF_INET
            sock = socket.socket(fam, socket.SOCK_STREAM)
            self._register(g, sock)
            try:
                sock.settimeout(timeout)
                sock.connect((addrs[0].split("%", 1)[0], dest.port))
                tls = self._ctx.wrap_socket(sock, server_hostname=dest.host)
            except ssl.SSLError:
                self._check_live(g)
                raise Refusal("upstream_tls_error") from None
            self._register(g, tls, old=sock)
            sock = tls
            self._check_live(g)                           # just before the value is injected
            body = req.body
            head = self._upstream_head(req, target, dest, cred, body)
            payload = head + cred.header.encode("latin-1") + b": " + injected.encode("utf-8") + b"\r\n\r\n" + body
            trace["sent"] = True                          # from here the value may have reached the upstream
            sock.sendall(payload)
            counts["out"] = len(payload)
            status, uheaders, ubody = self._read_response(sock, req.method, timeout)
            counts["in"] = len(ubody)
        except Refusal:
            raise
        except (OSError, ssl.SSLError, _Wire, ValueError, http.client.HTTPException):
            self._check_live(g)
            raise Refusal("upstream_error") from None
        finally:
            if sock is not None:
                with self._lock:
                    g.inflight.discard(sock)
                try:
                    sock.close()
                except OSError:
                    pass
        self._check_live(g)                               # after the response, before any byte goes back
        with self._lock:
            g.uses += 1
            self._persist()
        encs = [v.decode("latin-1") for k, v in uheaders if k.lower() == "content-encoding"]
        if req.method != "HEAD" and status not in (204, 304):
            ubody = _decode_body(ubody, encs)
        out = []
        drop_name = cred.header.lower()
        for k, v in uheaders:
            kl = k.lower()
            if kl in _STRIP_RESP or kl == drop_name:
                continue
            out.append((k, v))
        # response side (T-6521): a hit in any returned byte is never redacted in place (a marker's position is an
        # oracle for the value); the whole response is withheld
        if has_hit([ubody] + [k.encode("latin-1", "replace") for k, _ in out] + [v for _, v in out], pats):
            raise ValueReflected("response")
        return status, out, ubody, counts

    @staticmethod
    def _forwarded(req: Req, cred: Credential) -> list:
        """The caller headers that go upstream: everything not stripped."""
        drop = set(_STRIP_REQ) | {cred.header.lower()}
        for v in req.all("connection"):
            drop |= {t.strip().lower() for t in v.split(",") if t.strip()}
        return [(k, v) for k, v in req.headers if k.lower() not in drop and not k.lower().startswith(_STRIP_REQ_PREFIX)]

    def _upstream_head(self, req: Req, target: str, dest: Destination, cred: Credential, body: bytes) -> bytes:
        lines = [f"{req.method} {target} HTTP/1.1"]
        for k, v in self._forwarded(req, cred):
            lines.append(f"{k}: {v}")
        lines.append("Host: " + (dest.host if dest.port == 443 else f"{dest.host}:{dest.port}"))
        lines += ["Accept-Encoding: gzip, identity", "Connection: close"]
        if body or req.method in ("POST", "PUT", "PATCH"):
            lines.append(f"Content-Length: {len(body)}")
        return ("\r\n".join(lines) + "\r\n").encode("latin-1")

    def _read_response(self, sock, method: str, timeout: float, limit: int = MAX_RESPONSE):
        rd = _Reader(sock, per_recv=timeout, deadline_s=timeout)
        line = rd.read_line(MAX_REQUEST_LINE)
        m = re.match(rb"^HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?\r\n$", line)
        if not m:
            raise Refusal("upstream_error")
        status = int(m.group(1))
        if status < 200:
            raise Refusal("upstream_error")
        headers, total = [], len(line)
        while True:
            hl = rd.read_line(MAX_HEADER_LINE)
            total += len(hl)
            if total > MAX_HEAD or len(headers) > 200:
                raise Refusal("upstream_error")
            if hl == b"\r\n":
                break
            if not hl.endswith(b"\r\n") or hl[:1] in (b" ", b"\t"):
                raise Refusal("upstream_error")
            name_b, sep, val = hl[:-2].partition(b":")
            if (not sep or not _TOKEN_RE.match(name_b.decode("latin-1"))
                    or any((c < 32 and c != 9) or c == 127 for c in val)):
                raise Refusal("upstream_error")
            headers.append((name_b.decode("latin-1"), val.strip(b" \t")))
        hmap = {}
        for k, v in headers:
            hmap.setdefault(k.lower(), []).append(v.decode("latin-1"))
        if method == "HEAD" or status in (204, 304):
            return status, headers, b""
        te = ",".join(hmap.get("transfer-encoding", [])).lower()
        if te:
            if [t.strip() for t in te.split(",")] != ["chunked"]:
                raise Refusal("upstream_error")
            return status, headers, self._read_chunked(rd, limit)
        cls = hmap.get("content-length")
        if cls:
            if len(set(cls)) != 1 or not re.fullmatch(r"[0-9]{1,12}", cls[0]):
                raise Refusal("upstream_error")
            n = int(cls[0])
            if n > limit:
                raise Refusal("upstream_error")
            return status, headers, rd.read_exact(n)
        return status, headers, rd.read_to_eof(limit)

    @staticmethod
    def _read_chunked(rd: _Reader, limit: int = MAX_RESPONSE) -> bytes:
        out = bytearray()
        while True:
            line = rd.read_line(MAX_HEADER_LINE)
            if not line.endswith(b"\r\n"):
                raise Refusal("upstream_error")
            size_s = line[:-2].split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size_s):
                raise Refusal("upstream_error")
            size = int(size_s, 16)
            if len(out) + size > limit:
                raise Refusal("upstream_error")
            if size == 0:
                for _ in range(100):                      # trailers: read and discard
                    if rd.read_line(MAX_HEADER_LINE) == b"\r\n":
                        return bytes(out)
                raise Refusal("upstream_error")
            out += rd.read_exact(size)
            if rd.read_exact(2) != b"\r\n":
                raise Refusal("upstream_error")

    # -------------------------------------------------------------- lifecycle
    def _start_reaper(self) -> None:
        if self._reaper is not None or self._closed:
            return

        def loop():
            while not self._stop.wait(self._reaper_interval):
                try:
                    self.sweep()
                except Exception as exc:
                    log.error("sweep failure: %s", type(exc).__name__)

        self._reaper = threading.Thread(target=loop, name="credproxy-reaper", daemon=True)
        self._reaper.start()

    def _serve_in_thread(self, srv: _Server) -> _Server:
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        self._servers.append(srv)
        self._start_reaper()
        return srv

    def serve_data(self, path: str, mode: int = 0o600) -> _Server:
        srv = _Server(_Handler, self, "data")
        srv.bind_path(str(path), mode)
        return self._serve_in_thread(srv)

    def serve_admin(self, path: str, mode: int = 0o600) -> _Server:
        srv = _Server(_Handler, self, "admin")
        srv.bind_path(str(path), mode)
        return self._serve_in_thread(srv)

    def serve_fd(self, plane: str, sock) -> _Server:
        """Serve an inherited (socket-activated) listening socket."""
        srv = _Server(_Handler, self, plane)
        srv.adopt(sock)
        return self._serve_in_thread(srv)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for g in self._grants.values():
                self._abort_flights(g)
        self._stop.set()
        for s in list(self._servers):
            try:
                s.shutdown()
            except Exception:
                pass
        self.audit.close()


# ----------------------------------------------------------------------------- client

def _client_call(sock_path: str, method: str, path: str, body: Optional[dict] = None, *,
                 host: str = CONTROL_HOST, headers=()) -> tuple[int, bytes]:
    """One request over the unix socket. Defaults address the control plane; `host` and `headers` (T-7004) let a
    seat-side client make a data-plane call (Host = the upstream, X-Pantheon-Cred = the credential)."""
    data = b"" if body is None else _json_body(body)
    head = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
    for hk, hv in headers:
        head += f"{hk}: {hv}\r\n"
    if body is not None:
        head += f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
    try:
        s.connect(sock_path)
        s.sendall(head.encode() + b"\r\n" + data)
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
    finally:
        s.close()
    raw = b"".join(chunks)
    head_b, _, payload = raw.partition(b"\r\n\r\n")
    m = re.match(rb"HTTP/1\.[01] ([0-9]{3})", head_b)
    return (int(m.group(1)) if m else 0), payload


def _client_json(sock: str, method: str, path: str, body: Optional[dict] = None) -> tuple[int, Any]:
    status, payload = _client_call(sock, method, path, body)
    try:
        return status, json.loads(payload.decode("utf-8")) if payload else None
    except ValueError:
        return status, None


def _git_local(repo: str, *args: str, check: bool = True, stdin: Optional[bytes] = None):
    """Run the seat's own git against the seat's own repo (seat-side; never the service)."""
    import subprocess
    p = subprocess.run(["git", "-C", repo, *args], input=stdin, capture_output=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed")
    return p


def _client_git_fetch(sock: str, args) -> int:
    """Send the repo's local tips as haves, apply the returned bundle into refs/remotes/<remote>/<branch>."""
    import tempfile
    repo = os.path.abspath(args.repo)
    haves = [ln.split(" ")[0] for ln in _git_local(repo, "for-each-ref", "--format=%(objectname) %(refname)",
                                                   "refs/heads/", "refs/remotes/").stdout.decode().splitlines()][:256]
    status, obj = _client_json(sock, "POST", "/v1/runs", {"template": args.template,
                                                           "params": {"branches": args.branch, "haves": haves}})
    if status != 200 or not isinstance(obj, dict):
        sys.stdout.write(json.dumps(obj) + "\n")
        return 1
    if obj.get("bundle_b64"):
        with tempfile.TemporaryDirectory(prefix="credproxy-") as d:
            bundle = os.path.join(d, "in.bundle")
            with open(bundle, "wb") as f:
                f.write(base64.b64decode(obj["bundle_b64"]))
            specs = [f"refs/heads/{b}:refs/remotes/{args.remote_name}/{b}" for b in args.branch
                     if f"refs/heads/{b}" in obj["refs"]]
            _git_local(repo, "fetch", "--quiet", "--end-of-options", bundle, *specs)
    sys.stdout.write(json.dumps({"refs": obj["refs"]}) + "\n")
    return 0


def _bundle_of(repo: str, rev: str, exclude: list) -> bytes:
    import tempfile
    ref = "refs/credproxy/push-tip"
    _git_local(repo, "update-ref", ref, rev)
    try:
        with tempfile.TemporaryDirectory(prefix="credproxy-") as d:
            out = os.path.join(d, "out.bundle")
            _git_local(repo, "bundle", "create", "--end-of-options", out, ref, *[f"^{e}" for e in exclude])
            with open(out, "rb") as f:
                return f.read()
    finally:
        _git_local(repo, "update-ref", "--stdin", check=False, stdin=f"delete {ref}\n".encode())


def _client_git_push(sock: str, args) -> int:
    """ls-remote for the remote tip, run the repo's own pre-push hook seat-side (so the existing byte-sequence
    guard still fires), bundle REV excluding the remote tip when the repo has it, call the push template."""
    import subprocess
    repo, branch = os.path.abspath(args.repo), args.branch
    new = _git_local(repo, "rev-parse", "--verify", f"{args.rev}^{{commit}}").stdout.decode().strip()
    tip = None
    status, obj = _client_json(sock, "POST", "/v1/runs", {"template": args.ls_template, "params": {}})
    if status != 200 or not isinstance(obj, dict):
        sys.stdout.write(json.dumps(obj) + "\n")
        return 1
    tip = obj["refs"].get(f"refs/heads/{branch}")
    hook = _git_local(repo, "rev-parse", "--git-path", "hooks/pre-push").stdout.decode().strip()
    hook = hook if os.path.isabs(hook) else os.path.join(repo, hook)
    if os.path.isfile(hook) and os.access(hook, os.X_OK):
        line = f"refs/heads/{branch} {new} refs/heads/{branch} {tip or '0' * 40}\n"
        r = subprocess.run([hook, args.remote_name, f"credproxy://{args.template}"], input=line.encode(), cwd=repo)
        if r.returncode != 0:
            print("credential_proxy: pre-push hook refused the push", file=sys.stderr)
            return 1
    have = tip and _git_local(repo, "cat-file", "-e", tip, check=False).returncode == 0
    params = {"branch": branch, "new": new, "bundle": base64.b64encode(_bundle_of(repo, new, [tip] if have else [])).decode()}
    if tip:
        params["old"] = tip
    status, obj = _client_json(sock, "POST", "/v1/runs", {"template": args.template, "params": params})
    if status == 409 and isinstance(obj, dict) and obj.get("error") == "bundle_prereq_missing" and have:
        params["bundle"] = base64.b64encode(_bundle_of(repo, new, [])).decode()       # resend a full bundle
        status, obj = _client_json(sock, "POST", "/v1/runs", {"template": args.template, "params": params})
    sys.stdout.write(json.dumps(obj) + "\n")
    return 0 if status == 200 else 1


def _client_main(args) -> int:
    if args.cmd == "register-row":
        try:
            line = _verification_mod().draft_register_row(
                acquisition=args.acquisition, service=args.service, address=args.address,
                sender_domain=args.sender_domain, artifact_kind=args.artifact_kind, purpose=args.purpose,
                seat=args.seat, session=args.session, created=args.created, paid=args.paid,
                secret_location=args.secret_location,
            )
        except _verification_mod().PolicyError as exc:
            print(f"credential_proxy: row rejected: {exc}", file=sys.stderr)
            return 2
        sys.stdout.write(line)
        return 0
    sock = args.socket
    try:
        if args.cmd == "verification":
            status, payload = _client_call(sock, "POST", VERIFICATION_CONTROL_PATH,
                                           {"acquisition": args.acquisition})
        elif args.cmd == "acquire" and args.acquire_operation == "fetch":
            try:
                params = json.loads(args.params)
            except ValueError:
                params = None
            if not isinstance(params, dict):
                print("credential_proxy: --params must be a JSON object", file=sys.stderr)
                return 2
            body = {
                "recipe": args.recipe, "operation": args.operation, "expected_version": args.expected_version,
                "idempotency_key": args.idempotency_key, "params": params}
            status, payload = _client_call(sock, "POST", FETCH_CONTROL_PATH, body)
        elif args.cmd == "acquire":
            body = {"operation": args.acquire_operation, "cred": args.cred,
                    "expected_version": args.expected_version, "idempotency_key": args.idempotency_key}
            if args.acquire_operation in ("create", "replace"):
                raw = sys.stdin.buffer.read(MAX_ACQUISITION_VALUE + 1)
                if not raw or len(raw) > MAX_ACQUISITION_VALUE:
                    print("credential_proxy: acquisition input must be non-empty and bounded", file=sys.stderr)
                    return 2
                try:
                    body["value"] = raw.decode("utf-8")
                except UnicodeDecodeError:
                    print("credential_proxy: acquisition input must be UTF-8", file=sys.stderr)
                    return 2
            else:
                body["replacement_receipt_id"] = args.replacement_receipt_id
            status, payload = _client_call(sock, "POST", "/v1/acquisitions", body)
        elif args.cmd == "templates":
            status, payload = _client_call(sock, "GET", "/v1/templates")
        elif args.cmd == "run":
            try:
                params = json.loads(args.params)
            except ValueError:
                print("credential_proxy: --params is not JSON", file=sys.stderr)
                return 2
            status, payload = _client_call(sock, "POST", "/v1/runs", {"template": args.template, "params": params})
        elif args.cmd == "git-fetch":
            return _client_git_fetch(sock, args)
        elif args.cmd == "git-push":
            return _client_git_push(sock, args)
        elif args.cmd == "whoami":
            status, payload = _client_call(sock, "GET", "/v1/whoami")
        elif args.cmd == "grant":
            status, payload = _client_call(sock, "POST", "/v1/grants",
                                           {("template" if args.cred.startswith("tmpl:") else "cred"): args.cred,
                                            "ttl_s": args.ttl, "reason": args.reason})
        elif args.cmd == "status":
            status, payload = _client_call(sock, "GET", f"/v1/requests/{args.request_id}")
        else:
            status, payload = _client_call(sock, "DELETE", f"/v1/grants/{args.grant_id}")
    except (OSError, RuntimeError) as exc:
        print(f"credential_proxy: cannot reach {sock}: {type(exc).__name__}", file=sys.stderr)
        return 2
    sys.stdout.write(payload.decode("utf-8", "replace") + ("\n" if payload else ""))
    return 0 if 200 <= status < 300 else 1


# ------------------------------------------------------------------------------ serve

def _listen_fds() -> dict:
    """systemd socket activation: {name: socket} from LISTEN_FDS / LISTEN_FDNAMES."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return {}
    n = int(os.environ.get("LISTEN_FDS", "0") or 0)
    names = (os.environ.get("LISTEN_FDNAMES") or "").split(":")
    out = {}
    for i in range(n):
        name = names[i] if i < len(names) else ""
        out[name] = socket.socket(fileno=3 + i)
    return out


def _read_secret_file(path: str) -> str:
    return _read_file(path, 4096).decode("utf-8").strip()


def _store_hosts(cfg: dict) -> list:
    """Hostnames of the proxy's own secret store. An acquisition recipe may never name one (T-6593)."""
    out = []
    host = urllib.parse.urlsplit(str(cfg.get("bao_addr", "https://127.0.0.1:8200"))).hostname
    for h in (host, cfg.get("bao_tls_server_name")):
        if isinstance(h, str) and h and h.lower() not in out:
            out.append(h.lower())
    return out


def _build_from_config(cfg: dict):
    """-> (proxy, config dict). Raises PolicyError / ValueError on anything wrong."""
    creds = load_credentials(cfg["credentials"])
    seats = load_seats(cfg["seats"])
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
    role_file = cfg.get("role_id_file") or os.path.join(cred_dir, "role_id")
    secret_file = cfg.get("secret_id_file") or os.path.join(cred_dir, "secret_id")
    store = BaoStore(cfg.get("bao_addr", "https://127.0.0.1:8200"), _read_secret_file(role_file),
                     _read_secret_file(secret_file), tls_server_name=cfg.get("bao_tls_server_name"),
                     ca_file=cfg.get("bao_ca_file"), dev_insecure_http=bool(cfg.get("dev_insecure_http", False)))
    ctx = None
    if cfg.get("upstream_ca_file"):
        ctx = ssl.create_default_context(cafile=cfg["upstream_ca_file"])
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    templates = None
    runner_socket, runner_peer_uid = DEFAULT_RUNNER_SOCKET, None
    if cfg.get("templates") is not None:             # optional: absent means B3 is disabled
        if not isinstance(cfg["templates"], str):
            raise PolicyError("config: templates must be a path")
        templates = _b3("credential_templates").load_templates(cfg["templates"], creds)
        runner_socket = cfg.get("runner_socket", DEFAULT_RUNNER_SOCKET)
        runner_peer_uid = cfg.get("runner_peer_uid")
        if not isinstance(runner_socket, str) or not _is_int(runner_peer_uid) or runner_peer_uid < 0:
            raise PolicyError("config: templates require runner_socket and runner_peer_uid")
    recipes = None
    if cfg.get("acquisition_recipes") is not None:   # optional: absent leaves POST /v1/acquisitions/fetch disabled
        if not isinstance(cfg["acquisition_recipes"], str):
            raise PolicyError("config: acquisition_recipes must be a path")
        recipes = _recipes_mod().load_recipes(cfg["acquisition_recipes"], creds, forbidden_hosts=_store_hosts(cfg))
    notify_approval_tier = cfg.get("notify_approval_tier", False)
    if not isinstance(notify_approval_tier, bool):  # optional; turn on only after the T-7740 relay is deployed
        raise PolicyError("config: notify_approval_tier must be true or false")
    verifications = None
    if cfg.get("verification_register") is not None:
        if not isinstance(cfg["verification_register"], str):
            raise PolicyError("config: verification_register must be a path")
        try:
            verifications = _verification_mod().load_register(cfg["verification_register"])
        except _verification_mod().PolicyError as exc:
            raise PolicyError(f"config: verification register rejected: {exc}") from None
    return CredentialProxy(creds, seats, store, state_dir=cfg["state_dir"], audit_path=cfg["audit"],
                           notify_dir=cfg["notify"], admin_uids=cfg.get("admin_uids", [0]), upstream_ssl_context=ctx,
                           upstream_timeout_s=float(cfg.get("upstream_timeout_s", 30.0)), templates=templates,
                           runner_socket=runner_socket, runner_peer_uid=runner_peer_uid, recipes=recipes,
                           verifications=verifications, notify_approval_tier=notify_approval_tier)


def _serve_main(args) -> int:
    cfg = None
    try:
        cfg = _loads(_read_file(args.config))
        if not isinstance(cfg, dict):
            raise PolicyError("config is not an object")
        for k in ("credentials", "seats", "state_dir", "audit", "notify"):
            if not isinstance(cfg.get(k), str):
                raise PolicyError(f"config: missing {k}")
        proxy = _build_from_config(cfg)
    except (PolicyError, ValueError, KeyError, OSError, UnicodeDecodeError) as exc:
        msg = str(exc) if isinstance(exc, PolicyError) else type(exc).__name__
        print(f"credential_proxy: config rejected: {msg}", file=sys.stderr)
        audit_path = cfg.get("audit") if isinstance(cfg, dict) else None
        if isinstance(audit_path, str):
            a = Auditor(audit_path, _SystemClock())
            a.write("config_rejected", error="config_rejected", reason=msg)
            a.close()
        return 2
    fds = _listen_fds()
    try:
        if fds:
            for name, sock in fds.items():
                if name not in ("proxy", "admin"):
                    raise PolicyError("unexpected inherited socket name")
                proxy.serve_fd("data" if name == "proxy" else "admin", sock)
        else:
            proxy.serve_data(cfg.get("proxy_socket", DEFAULT_PROXY_SOCKET), int(cfg.get("proxy_socket_mode", 0o600)))
            if cfg.get("admin_socket"):
                proxy.serve_admin(cfg["admin_socket"], 0o600)
    except (PolicyError, OSError) as exc:
        print(f"credential_proxy: cannot listen: {type(exc).__name__}", file=sys.stderr)
        proxy.close()
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    proxy.close()
    return 0


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="credential_proxy", description="ORG-107 B2 injecting credential proxy")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve", help="run the proxy")
    sp.add_argument("--config", required=True)
    for name in ("grant", "status", "revoke", "whoami", "templates", "run", "git-fetch", "git-push"):
        p = sub.add_parser(name)
        p.add_argument("--socket", default=os.environ.get("PANTHEON_CREDPROXY_SOCKET", DEFAULT_PROXY_SOCKET))
        if name == "run":
            p.add_argument("template")
            p.add_argument("--params", default="{}", help="JSON object of typed parameters")
        elif name in ("git-fetch", "git-push"):
            p.add_argument("--template", required=True)
            p.add_argument("--repo", required=True)
            p.add_argument("--remote-name", default="origin", help="name used for refs/remotes/<name>/<branch>")
            if name == "git-fetch":
                p.add_argument("--branch", action="append", required=True)
            else:
                p.add_argument("--branch", required=True)
                p.add_argument("--rev", default="HEAD")
                p.add_argument("--ls-template", required=True, help="the ls-remote template for the same remote")
        if name == "grant":
            p.add_argument("cred")
            p.add_argument("--ttl", type=int, default=DEFAULT_TTL_S)
            p.add_argument("--reason", required=True)
        elif name == "status":
            p.add_argument("request_id")
        elif name == "revoke":
            p.add_argument("grant_id")
    acq = sub.add_parser("acquire", help="write an agent-managed credential without readback")
    acq.add_argument("--socket", default=os.environ.get("PANTHEON_CREDPROXY_SOCKET", DEFAULT_PROXY_SOCKET))
    acq_sub = acq.add_subparsers(dest="acquire_operation", required=True)
    for operation in ("create", "replace"):
        p = acq_sub.add_parser(operation)
        p.add_argument("cred")
        p.add_argument("--expected-version", type=int, required=True)
        p.add_argument("--idempotency-key", required=True)
    p = acq_sub.add_parser("fetch", help="have the proxy fetch a new credential from a reviewed recipe (A-2)")
    p.add_argument("recipe")
    p.add_argument("--operation", choices=("create", "replace"), required=True)
    p.add_argument("--expected-version", type=int, required=True)
    p.add_argument("--idempotency-key", required=True)
    p.add_argument("--params", default="{}", help="JSON object of typed, non-secret recipe params")
    p = acq_sub.add_parser("revert")
    p.add_argument("cred")
    p.add_argument("--expected-version", type=int, required=True)
    p.add_argument("--replacement-receipt-id", required=True)
    p.add_argument("--idempotency-key", required=True)
    verify = sub.add_parser("verification", help="read one bounded artifact for a pending acquisition (A-3)")
    verify.add_argument("--socket", default=os.environ.get("PANTHEON_CREDPROXY_SOCKET", DEFAULT_PROXY_SOCKET))
    verify.add_argument("acquisition")
    draft = sub.add_parser("register-row", help="draft (never write) a hand-curated external-account row")
    draft.add_argument("acquisition")
    draft.add_argument("--service", required=True)
    draft.add_argument("--address", required=True)
    draft.add_argument("--sender-domain", required=True)
    draft.add_argument("--artifact-kind", choices=("link", "code"), required=True)
    draft.add_argument("--purpose", required=True)
    draft.add_argument("--seat", required=True)
    draft.add_argument("--session", required=True)
    draft.add_argument("--created", required=True)
    draft.add_argument("--paid", choices=("yes", "no"), required=True)
    draft.add_argument("--secret-location", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        return _serve_main(args)
    return _client_main(args)


if __name__ == "__main__":
    sys.exit(main())
