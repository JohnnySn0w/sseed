"""Published install standing: the pure half (T-6738 / T-6167 F5; ORG-080 §Amendment, Recovery D15 Q3).

An engine leg reads dependency standing only from its OWN uid's run-state store, which stays private
(0700/0600, ORG-080 D-Z). A leg that depends on another principal's install (a seat on root's
host-substrate, the hub-owner mailbox leg on root's host-substrate, a seat on the hub owner's mailbox)
therefore cannot see it. The writing principal publishes a derived, non-secret PROJECTION of its own
``select_install_standing`` result into a root-anchored tree; other legs read the projection, never the
store. The store stays the sole authority.

This module is pure (no filesystem access): the two dark pins, the schema, the literal writer table, the
writer-uid resolution and the config the engine hands to ``standing_fs`` (the ONLY module that touches the
tree, and the one Recovery co-signs). While either pin is off nothing here is consulted and behaviour is
byte-identical.
"""

from __future__ import annotations

import pwd
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Final, Mapping

#: Literal dark pins (the PR-4 pattern): AST-pinned, no env override. Flipped only by a reviewed edit.
STANDING_PUBLISH_ENABLED: Final = False
STANDING_READ_ENABLED: Final = False

SCHEMA: Final = "pantheon-standing/v1"
BODY_KEYS: Final = frozenset(
    {
        "schema", "instance", "component", "scope", "standing", "detail", "install_run_id", "contract_digest",
        "plan_sha256", "record_state", "writer_uid", "writer_account", "bound", "published_at",
    }
)
STANDINGS: Final = frozenset({"ok", "stale", "absent", "in-flight"})
#: The ONE byte bound on a projection file, used by the writer AND the reader.
MAX_BYTES: Final = 16384
FILE_NAME: Final = "standing.json"
FILE_MODE: Final = 0o644
DIR_MODE: Final = 0o755
MIN_FLEET_UID: Final = 1000  # restated from seat_backend (this module imports nothing from a backend)
MAX_FLEET_UID: Final = 60000

FORWARD: Final = "forward"
REVERSE: Final = "reverse"

#: component -> (writer principal, scope kinds the projection exists for). LITERAL (Orchestrator Q4): a component not
#: here has no projection (its standing is read from the own store, today's behavior). credential-broker is
#: omitted until its install backend is decided (Q5): a seat that depends on it stays refused, fail closed.
#: ``root`` = uid 0; ``service:hub-owner`` = the manifest hub owner (one source: ``ctx.hub_owner``);
#: ``seat`` = the account of the scope.
WRITER_TABLE: Final[Mapping[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        "host-substrate": ("root", frozenset({"system"})),
        "mailbox": ("service:hub-owner", frozenset({"system"})),
        "harness-manager": ("seat", frozenset({"seat"})),
    }
)
OMITTED: Final = frozenset({"credential-broker"})
#: components whose projection ``bound`` carries a digest the READER recomputes (T-6809, Orchestrator Q6). LITERAL: any other
#: component publishes ``bound = {}`` (harness-manager's op provenance digest is the seat instance.yaml, which no
#: reader checks). A component joins this set only together with a ``current_bound`` provider for it.
BOUND_COMPONENTS: Final = frozenset({"host-substrate"})


class StandingError(RuntimeError):
    """A projection (or the tree it lives in) is refused. Always fail closed."""


@dataclass(frozen=True)
class Writer:
    uid: int
    account: str


@dataclass(frozen=True)
class StandingResult:
    """forward: ok | stale | absent. reverse: none | maybe-installed."""

    kind: str
    detail: str = ""
    body: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class StandingConfig:
    """What ``standing_fs`` needs. The defaults ARE the production trust root: the ancestor walk starts at
    ``/`` and every ancestor must be uid 0. Only tests override ``walk_from`` / ``anchor_uid``."""

    root: Path
    resolve: Callable[[str, str], Writer | None]  # (component, scope) -> the expected writer, or None
    walk_from: Path = Path("/")
    anchor_uid: int = 0
    current_bound: Callable[[str, str], Mapping[str, Any] | None] | None = None  # Q6: the live digests to match


def scope_kind(scope: str) -> str:
    return "system" if scope == "system" else "seat"


def writer_for(component: str, scope: str, table: Mapping[str, tuple[str, frozenset[str]]] | None = None) -> str | None:
    entry = (WRITER_TABLE if table is None else table).get(component)
    if entry is None or scope_kind(scope) not in entry[1]:
        return None
    return entry[0]


def resolve_writer(
    principal: str,
    scope: str,
    *,
    pwnam: Callable[[str], Any] = pwd.getpwnam,
    hub_owner_account: Callable[[], str] | None = None,
) -> Writer | None:
    """The uid + account that must own a projection, or None when it cannot be resolved (fail closed)."""

    try:
        if principal == "root":
            return Writer(0, "root") if scope == "system" else None
        if principal == "seat":
            if not scope.startswith("seat-") or len(scope) == len("seat-"):
                return None
            account = scope[len("seat-"):]
        elif principal == "service:hub-owner":
            if hub_owner_account is None or scope != "system":
                return None
            account = hub_owner_account()
        else:
            return None
        if not isinstance(account, str) or not account:
            return None
        uid = pwnam(account).pw_uid
    except Exception:  # noqa: BLE001 -- an unresolvable principal never stands in for a writer
        return None
    if not isinstance(uid, int) or not MIN_FLEET_UID <= uid <= MAX_FLEET_UID:
        return None
    return Writer(uid, account)


def make_resolver(
    table: Mapping[str, tuple[str, frozenset[str]]] | None = None,
    *,
    pwnam: Callable[[str], Any] = pwd.getpwnam,
    hub_owner_account: Callable[[], str] | None = None,
) -> Callable[[str, str], Writer | None]:
    def resolve(component: str, scope: str) -> Writer | None:
        principal = writer_for(component, scope, table)
        if principal is None:
            return None
        return resolve_writer(principal, scope, pwnam=pwnam, hub_owner_account=hub_owner_account)

    return resolve


def config_from_backend(backend: Any) -> StandingConfig | None:
    """The backend's read-only standing view (``standing_root``; None = feature off), via getattr so every
    backend that does not declare it is unchanged (the ``service_account`` pattern, T-6758)."""

    root = getattr(backend, "standing_root", None)
    if root is None:
        return None
    return StandingConfig(
        root=Path(root),
        resolve=make_resolver(hub_owner_account=getattr(backend, "standing_hub_owner", None)),
    )


def validate_body(body: Any) -> None:
    """Shape check shared by the writer and the reader. Raises StandingError."""

    if not isinstance(body, Mapping) or set(body) != BODY_KEYS:
        raise StandingError("projection keys are not exactly the pantheon-standing/v1 set")
    if body["schema"] != SCHEMA:
        raise StandingError(f"projection schema {body['schema']!r} is not {SCHEMA}")
    if body["standing"] not in STANDINGS:
        raise StandingError(f"projection standing {body['standing']!r} is not one of {sorted(STANDINGS)}")
    for key in BODY_KEYS - {"writer_uid", "bound"}:
        if not isinstance(body[key], str):
            raise StandingError(f"projection field {key} is not a string")
    uid = body["writer_uid"]
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
        raise StandingError("projection writer_uid is not a non-negative integer")
    if not isinstance(body["bound"], Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in body["bound"].items()):
        raise StandingError("projection bound is not a string map")
