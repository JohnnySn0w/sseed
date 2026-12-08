#!/usr/bin/env python3
"""tools/credential_acquisition_recipes.py - ORG-107 A-2 write-without-return recipes (T-6593).

A recipe IS the "reviewed template" of ORG-107 Decision 3 and amendment A-2(1): a fixed, PR-reviewed
description of ONE provider HTTP call, with typed params only, that cannot emit the value it fetches.
The credential proxy runs the call itself, extracts the new credential from the JSON response and writes
it into the store; the caller only ever sees receipt metadata. Recipes are not a mechanism outside
Decision 3. They carry its rule too: a recipe whose possible impact is above the ORG-105 human-review bar
(its target or its auth credential is an `ask` cell) needs `operator_approval` citing the operator's approval,
exactly like a B3 template; ordinary recipes follow the normal reviewed-code path.

What a recipe fixes (the caller supplies none of it): the target credential (agent-managed only), the
seats that may use it, the host, port, path and method, a small header allowlist, a JSON body template
whose only variable parts are whole-string `{{param}}` leaves, the 2xx statuses it accepts, the RFC 6901
JSON pointer of the value, an optional full-match pattern for it, a timeout and a 24-hour mint cap.
There is no kind and no field that takes a command, a redirect rule or a header param.

An optional provider lifecycle adds one separately validated, non-secret response identifier and one fixed
DELETE prefix on the same reviewed host. It is all-or-nothing, requires an auth credential whose destination
admits the DELETE, and exists only to retire the prior key after replace or compensate a definitely unstored
mint. Its revoke status must include 404 (T-7740): a retry treats an already-absent key as the desired state. The
minted value is never lifecycle metadata.
The proxy refuses (and revokes) a mint whose provider id shares a 12-byte window or a whole encoded form with
the value in any letter case (T-7740). That is a floor: shorter overlaps and partial re-encodings are not caught,
so a reviewer checks the provider's id format against its key format; a provider whose ids legitimately share
12 or more bytes with its keys cannot use the lifecycle form.

`auth` (optional) names a brokered HTTP-header credential the proxy injects. Reserved authority must use
the acquisition-only kind, which the generic data plane refuses, and the recipe must say so explicitly with
`uses_reserved_auth: true`. The key is accepted ONLY as true, only with a reserved auth, and is refused
anywhere else as misleading (omit it instead). The target is never reserved.

Stdlib only. This module never holds a credential value: it parses a recipe file, validates params and
builds the request body from params. The proxy owns the value from the moment extraction returns it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

try:                                    # as tools.* (tests, repo) or as a sibling script (/opt install)
    from tools import credential_proxy as cp
except ImportError:                     # pragma: no cover - the /opt layout
    import credential_proxy as cp
PolicyError = cp.PolicyError

SCHEMA_RECIPES = "pantheon-credproxy-acquisition-recipes/v1"
_SEG = r"[a-z0-9][a-z0-9-]{0,47}"
_RECIPE_RE = re.compile(rf"^acq:({_SEG})/({_SEG})\Z")
_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
_PLACEHOLDER_RE = re.compile(r"^\{\{([a-z][a-z0-9_]{0,31})\}\}\Z")
_METHODS = ("GET", "POST", "PUT", "PATCH")
# The only fixed request headers a recipe may carry. Content-Type, Accept, Host, Accept-Encoding and the
# auth header are the proxy's own; nothing here can carry authority, a cookie or a param.
HEADER_ALLOWLIST = frozenset({"user-agent", "accept-language", "x-api-version"})
MAX_PARAM_LEN = 256
MAX_BODY_DEPTH = 8
MAX_TIMEOUT_S = 30
MAX_PER_24H = 100
FETCH_STATUS_RANGE = range(200, 300)
_RECIPE_KEYS = frozenset({"target", "eligible_seats", "auth", "uses_reserved_auth", "request", "params",
                          "response", "revoke", "timeout_s", "max_per_24h", "operator_approval"})
_REQUIRED = frozenset({"target", "eligible_seats", "auth", "request", "params", "response", "max_per_24h"})
_REQUEST_KEYS = frozenset({"method", "host", "port", "path", "headers", "body"})
_RESPONSE_KEYS = frozenset({"status", "extract", "value_pattern", "provider_id_extract",
                            "provider_id_pattern"})
_REVOKE_KEYS = frozenset({"method", "path_prefix", "status"})
_PARAM_KEYS = frozenset({"pattern", "max_len"})
_LOCAL_NAMES = ("localhost",)


def _encodable(v: str) -> bool:
    try:
        v.encode("utf-8")
        return True
    except UnicodeEncodeError:                          # a lone surrogate
        return False


class ParamError(Exception):
    """A caller param failed its declared rule. Carries no value and no name."""


class ExtractError(Exception):
    """The response did not hold a string at the recipe's pointer. `reason` is a closed enum, never a byte."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, eq=False)
class Recipe:
    ref: str
    target: str
    eligible_seats: frozenset
    auth: Optional[str]
    uses_reserved_auth: bool
    method: str
    host: str
    port: int
    path: str
    headers: tuple                      # ((name, fixed value), ...) from HEADER_ALLOWLIST
    body: Any                           # JSON template or None
    params: dict                        # name -> (compiled full-match pattern, max_len)
    status: frozenset
    pointer: tuple                      # RFC 6901 tokens, already unescaped
    value_pattern: Optional[Any]
    timeout_s: int
    max_per_24h: int
    operator_approval: Optional[str]
    provider_pointer: Optional[tuple] = None
    provider_id_pattern: Optional[Any] = None
    revoke_method: Optional[str] = None
    revoke_path_prefix: Optional[str] = None
    revoke_status: frozenset = frozenset()

    def check_params(self, params: Any) -> None:
        """Exactly the declared names, each a string that full-matches its pattern within max_len."""
        if not isinstance(params, dict) or set(params) != set(self.params):
            raise ParamError
        for name, (pattern, max_len) in self.params.items():
            v = params[name]
            if (not isinstance(v, str) or not 1 <= len(v) <= max_len or not _encodable(v)
                    or any(ord(c) < 32 or ord(c) == 127 for c in v) or not pattern.fullmatch(v)):
                raise ParamError

    def build_body(self, params: dict) -> bytes:
        """The request body: the template with every `{{param}}` leaf replaced by the validated param."""
        if self.body is None:
            return b""

        def fill(node):
            if isinstance(node, str):
                m = _PLACEHOLDER_RE.match(node)
                return params[m.group(1)] if m else node
            if isinstance(node, list):
                return [fill(x) for x in node]
            if isinstance(node, dict):
                return {k: fill(v) for k, v in node.items()}
            return node
        return json.dumps(fill(self.body), separators=(",", ":"), ensure_ascii=True).encode("ascii")

    def extract(self, doc: Any) -> str:
        """The RFC 6901 pointer's string leaf; ExtractError('extract_missing'|'extract_type') otherwise."""
        node = doc
        for tok in self.pointer:
            if isinstance(node, dict):
                if tok not in node:
                    raise ExtractError("extract_missing")
                node = node[tok]
            elif isinstance(node, list):
                if not re.fullmatch(r"0|[1-9][0-9]{0,8}", tok) or int(tok) >= len(node):
                    raise ExtractError("extract_missing")
                node = node[int(tok)]
            else:
                raise ExtractError("extract_missing")
        if not isinstance(node, str):
            raise ExtractError("extract_type")
        return node

    def extract_provider_id(self, doc: Any) -> Optional[str]:
        """Extract and validate the non-secret provider identifier used for lifecycle calls."""
        if self.provider_pointer is None:
            return None
        node = doc
        for tok in self.provider_pointer:
            if isinstance(node, dict):
                if tok not in node:
                    raise ExtractError("extract_missing")
                node = node[tok]
            elif isinstance(node, list):
                if not re.fullmatch(r"0|[1-9][0-9]{0,8}", tok) or int(tok) >= len(node):
                    raise ExtractError("extract_missing")
                node = node[int(tok)]
            else:
                raise ExtractError("extract_missing")
        if (not isinstance(node, str) or not 1 <= len(node) <= 128
                or re.fullmatch(r"[A-Za-z0-9_-]+", node) is None
                or self.provider_id_pattern is None or self.provider_id_pattern.fullmatch(node) is None):
            raise ExtractError("extract_type")
        return node


class RecipeSet:
    def __init__(self, recipes: dict):
        self._recipes = recipes

    def get(self, ref) -> Optional[Recipe]:
        return self._recipes.get(ref) if isinstance(ref, str) else None

    def refs(self):
        return sorted(self._recipes)


def parse_pointer(text: Any) -> tuple:
    """RFC 6901: '/a/b~1c' -> ('a', 'b/c'). '~' only as ~0 or ~1; the empty pointer and '-' are not accepted."""
    if not isinstance(text, str) or not text.startswith("/") or len(text) > 200 or text == "/-":
        raise PolicyError("recipe: bad extract pointer")
    toks = []
    for raw in text[1:].split("/"):
        if re.search(r"~(?![01])", raw) or any(ord(c) < 32 or ord(c) == 127 for c in raw):
            raise PolicyError("recipe: bad extract pointer")
        toks.append(raw.replace("~1", "/").replace("~0", "~"))
    return tuple(toks)


def _template(where: str, node: Any, used: set, depth: int = 0) -> None:
    """A body template: JSON with no floats; a string is either fixed text or EXACTLY one `{{param}}`."""
    if depth > MAX_BODY_DEPTH:
        raise PolicyError(f"{where}: body too deep")
    if isinstance(node, str):
        if any(ord(c) < 32 or ord(c) == 127 for c in node) or len(node) > 512:
            raise PolicyError(f"{where}: bad body text")
        m = _PLACEHOLDER_RE.match(node)
        if m:
            used.add(m.group(1))
        elif "{{" in node or "}}" in node:
            raise PolicyError(f"{where}: a param must be the whole string")
    elif isinstance(node, list):
        for x in node:
            _template(where, x, used, depth + 1)
    elif isinstance(node, dict):
        for k, v in node.items():
            if not isinstance(k, str) or "{{" in k or "}}" in k or len(k) > 128:
                raise PolicyError(f"{where}: bad body key")
            _template(where, v, used, depth + 1)
    elif not (node is None or isinstance(node, bool) or cp._is_int(node)):
        raise PolicyError(f"{where}: bad body value")


def _http_cred(where: str, credentials, ref: Any, role: str, *, acquisition_auth: bool = False):
    c = credentials.get(ref) if isinstance(ref, str) and cp.canonical_ref(ref) == ref else None
    allowed = {"http-header", cp.ACQUISITION_AUTH_KIND} if acquisition_auth else {"http-header"}
    if c is None or c.kind not in allowed:
        raise PolicyError(f"{where}: {role} must be an http-header credential")
    return c


def _recipe(ref: str, e: Any, credentials, forbidden: frozenset) -> Recipe:
    where = f"recipe {ref}"
    if not isinstance(ref, str) or not _RECIPE_RE.match(ref):
        raise PolicyError("bad recipe reference")
    if not isinstance(e, dict) or set(e) - _RECIPE_KEYS or _REQUIRED - set(e):
        raise PolicyError(f"{where}: bad keys")
    target = _http_cred(where, credentials, e["target"], "target")
    if target.tier != "agent-managed":
        raise PolicyError(f"{where}: target must be agent-managed")
    seats = e["eligible_seats"]
    if (not isinstance(seats, list) or not seats or not all(isinstance(s, str) for s in seats)
            or not set(seats) <= target.eligible_seats):
        raise PolicyError(f"{where}: eligible_seats must be a non-empty subset of the target's")
    auth_ref, auth = e["auth"], None
    if auth_ref is not None:
        auth = _http_cred(where, credentials, auth_ref, "auth", acquisition_auth=True)
        if not set(seats) <= auth.eligible_seats:
            raise PolicyError(f"{where}: eligible_seats must be a subset of the auth credential's")
    flag = e.get("uses_reserved_auth")
    if "uses_reserved_auth" in e and flag is not True:
        raise PolicyError(f"{where}: uses_reserved_auth is accepted only as true; omit it otherwise")
    reserved = auth is not None and auth.tier == "reserved"
    if reserved != (flag is True):
        raise PolicyError(f"{where}: a reserved auth credential needs uses_reserved_auth true, and only that")
    if reserved and auth.kind != cp.ACQUISITION_AUTH_KIND:
        raise PolicyError(f"{where}: reserved auth must be acquisition-only")
    rq = e["request"]
    if not isinstance(rq, dict) or set(rq) - _REQUEST_KEYS or {"method", "host", "path"} - set(rq):
        raise PolicyError(f"{where}: bad request")
    method, host, port, path = rq["method"], rq["host"], rq.get("port", 443), rq["path"]
    if not isinstance(method, str) or method not in _METHODS:
        raise PolicyError(f"{where}: bad method")
    dest = cp._validate_destination(ref, {"host": host, "port": port, "methods": [method],
                                          "path_prefixes": [path]})
    if (host in _LOCAL_NAMES or host.endswith(".localhost") or host in forbidden
            or host == cp.CONTROL_HOST):
        raise PolicyError(f"{where}: host is the proxy's own or the store's")
    if auth is not None and cp._match_destination(auth, host, port, path, method) is None:
        raise PolicyError(f"{where}: the request does not match a destination of its auth credential")
    hdrs = rq.get("headers", {})
    if not isinstance(hdrs, dict) or not all(
            isinstance(k, str) and k in HEADER_ALLOWLIST and isinstance(v, str) and 0 < len(v) <= 200
            and all(32 <= ord(c) < 127 for c in v) and "{{" not in v for k, v in hdrs.items()):
        raise PolicyError(f"{where}: bad headers")
    body, used = rq.get("body"), set()
    if "body" in rq:
        if method == "GET" or not isinstance(body, dict):
            raise PolicyError(f"{where}: body must be a JSON object and is not allowed on GET")
        _template(where, body, used)
    params_in = e["params"]
    if not isinstance(params_in, dict) or len(params_in) > 16:
        raise PolicyError(f"{where}: bad params")
    params = {}
    for name, spec in params_in.items():
        if (not isinstance(name, str) or not _PARAM_NAME_RE.match(name) or not isinstance(spec, dict)
                or set(spec) != _PARAM_KEYS or not isinstance(spec["pattern"], str)
                or not cp._is_int(spec["max_len"]) or not 1 <= spec["max_len"] <= MAX_PARAM_LEN):
            raise PolicyError(f"{where}: bad param")
        try:
            params[name] = (re.compile(spec["pattern"]), spec["max_len"])
        except re.error:
            raise PolicyError(f"{where}: bad param pattern") from None
    if used != set(params):
        raise PolicyError(f"{where}: every param must be used by the body, and every body param declared")
    resp = e["response"]
    if not isinstance(resp, dict) or set(resp) - _RESPONSE_KEYS or {"status", "extract"} - set(resp):
        raise PolicyError(f"{where}: bad response")
    st = resp["status"]
    if (not isinstance(st, list) or not st or not all(cp._is_int(s) and s in FETCH_STATUS_RANGE for s in st)):
        raise PolicyError(f"{where}: response status must list 2xx codes only")
    vp = resp.get("value_pattern")
    try:
        vpat = re.compile(vp) if isinstance(vp, str) else None
    except re.error:
        raise PolicyError(f"{where}: bad value_pattern") from None
    if "value_pattern" in resp and vpat is None:
        raise PolicyError(f"{where}: bad value_pattern")
    provider_pointer = provider_pattern = revoke_method = revoke_prefix = None
    revoke_status = frozenset()
    lifecycle_keys = {"provider_id_extract", "provider_id_pattern"}
    has_lifecycle = bool(lifecycle_keys & set(resp)) or "revoke" in e
    if has_lifecycle:
        if lifecycle_keys - set(resp) or "revoke" not in e or auth is None:
            raise PolicyError(f"{where}: provider lifecycle must be complete and authenticated")
        try:
            provider_pointer = parse_pointer(resp["provider_id_extract"])
            provider_pattern = re.compile(resp["provider_id_pattern"])
        except (TypeError, re.error):
            raise PolicyError(f"{where}: bad provider id rule") from None
        rv = e["revoke"]
        if not isinstance(rv, dict) or set(rv) != _REVOKE_KEYS:
            raise PolicyError(f"{where}: bad revoke")
        revoke_method, revoke_prefix, rst = rv["method"], rv["path_prefix"], rv["status"]
        if revoke_method != "DELETE" or not isinstance(revoke_prefix, str) or not revoke_prefix.endswith("/"):
            raise PolicyError(f"{where}: bad revoke")
        # Validate the fixed prefix as a destination path, then prove the auth policy admits the actual DELETE leg.
        cp._validate_destination(ref, {"host": host, "port": port, "methods": ["DELETE"],
                                       "path_prefixes": [revoke_prefix]})
        if cp._match_destination(auth, host, port, revoke_prefix + "x", "DELETE") is None:
            raise PolicyError(f"{where}: revoke does not match a destination of its auth credential")
        if (not isinstance(rst, list) or not rst
                or not all(cp._is_int(s) and (s in FETCH_STATUS_RANGE or s == 404) for s in rst)):
            raise PolicyError(f"{where}: revoke status must list only 2xx codes and 404 (already absent)")
        if 404 not in rst:
            # T-7740 MED-1: the proxy re-DELETEs a recorded provider id until it is confirmed gone (replay and
            # superseded-key retirement). Without 404 as success, one lost confirmation would refuse every later
            # rotation of the target for good.
            raise PolicyError(f"{where}: a provider lifecycle's revoke status must include 404 (already absent)")
        if not any(s in FETCH_STATUS_RANGE for s in rst):
            # 404 alone would accept every DELETE without the provider ever confirming one (T-7897 item 4).
            raise PolicyError(f"{where}: a provider lifecycle's revoke status must include at least one 2xx code")
        revoke_status = frozenset(rst)
    timeout = e.get("timeout_s", MAX_TIMEOUT_S)
    cap = e["max_per_24h"]
    if (not cp._is_int(timeout) or not 1 <= timeout <= MAX_TIMEOUT_S or not cp._is_int(cap)
            or not 1 <= cap <= MAX_PER_24H):
        raise PolicyError(f"{where}: bad timeout_s or max_per_24h")
    approval = e.get("operator_approval")
    if "operator_approval" in e and (not isinstance(approval, str) or not approval.strip() or len(approval) > 200):
        raise PolicyError(f"{where}: bad operator_approval")
    if (target.cell == "ask" or (auth is not None and auth.cell == "ask")) and not approval:
        raise PolicyError(f"{where}: an above-the-bar recipe needs operator_approval citing the operator's approval")
    return Recipe(ref, target.ref, frozenset(seats), auth.ref if auth else None, flag is True, method, dest.host,
                  dest.port, path, tuple(sorted(hdrs.items())), body, params, frozenset(st),
                  parse_pointer(resp["extract"]), vpat, timeout, cap, approval.strip() if approval else None,
                  provider_pointer, provider_pattern, revoke_method, revoke_prefix, revoke_status)


def load_recipes(path, credentials, *, forbidden_hosts=()) -> RecipeSet:
    """Fail-closed loader: any violation raises PolicyError; there is no partial load. `forbidden_hosts` are
    hostnames of the proxy's own store; the proxy's control host and `localhost` are always refused."""
    raw = cp._read_file(path)
    try:
        doc = cp._loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise PolicyError("recipes file is not valid JSON") from None
    if (not isinstance(doc, dict) or doc.get("schema") != SCHEMA_RECIPES or set(doc) != {"schema", "recipes"}
            or not isinstance(doc["recipes"], dict)):
        raise PolicyError("recipes file: wrong schema or shape")
    forbidden = frozenset(h.lower() for h in forbidden_hosts if isinstance(h, str))
    return RecipeSet({ref: _recipe(ref, e, credentials, forbidden) for ref, e in doc["recipes"].items()})
