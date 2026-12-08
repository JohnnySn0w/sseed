"""T-6792 (T-6736 follow-up): the declared installer-credential -> credential-proxy ref mapping.

An installer credential ref id (``github/orchestrator/pat``) is not the credential proxy's ``cred:<service>/<purpose>``
name. Each ``credential_refs[]`` entry in the manifest may declare ``proxy_ref``; this module validates one,
builds the ``CredentialGrantReader`` ``ref_map`` from the declared set, and offers an ADVISORY, name-only check
of declared refs against the proxy's credentials catalog.

Value-free by construction: only ref names and catalog KEYS are handled. The catalog check never reads a
credential's ``inject``/destination fields and is never a gate: during the ORG-107 s7 per-credential migration
the proxy may legitimately not hold a declared credential yet, and ORG-107 s4 makes a missing live grant at
install time normal. Pure and stdlib-only apart from the proxy's own ref grammar (the single source).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from tools import credential_proxy as _cp

CATALOG_SCHEMA = "pantheon-credproxy-credentials/v1"
_CANON_PREFIX = "cred:"


def parse_proxy_ref(value: Any) -> str:
    """The canonical ``cred:<service>/<purpose>`` text, else ValueError. The bare form is refused: the manifest
    declares the proxy's canonical name, not a shorthand."""
    if not isinstance(value, str) or not value.startswith(_CANON_PREFIX) or _cp.canonical_ref(value) != value:
        raise ValueError("proxy_ref must be a canonical cred:<service>/<purpose> ref")
    return value


def credential_ref_map(refs: Iterable[Any]) -> dict[str, str]:
    """installer ref id -> proxy ref, for only the refs that declare one (duck-typed on ``reference_id`` and
    ``proxy_ref``). An undeclared ref is absent, so the reader classes it ``unmapped`` and the capability check
    applies."""
    return {r.reference_id: r.proxy_ref for r in refs if getattr(r, "proxy_ref", None) is not None}


def catalog_keys(path: Path) -> frozenset[str]:
    """The ``cred:`` names in a proxy credentials catalog file. Keys only: nothing else is retained."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping) or doc.get("schema") != CATALOG_SCHEMA or not isinstance(
        doc.get("credentials"), Mapping
    ):
        raise ValueError("not a pantheon-credproxy-credentials/v1 catalog")
    return frozenset(k for k in doc["credentials"] if isinstance(k, str))


def unknown_proxy_refs(refs: Iterable[Any], known: frozenset[str]) -> tuple[tuple[str, str], ...]:
    """ADVISORY: (ref id, proxy ref) pairs whose proxy ref is not in the catalog. Never a refusal."""
    return tuple((rid, cred) for rid, cred in credential_ref_map(refs).items() if cred not in known)
