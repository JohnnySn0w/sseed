"""T-7654 / T-7592 4th finding: a declared fallback with no sign-in is UNSELECTABLE.

Pure, read-only, no network. ``fallback_credential_verdict`` answers one question for a
runtime candidate: may the controller select it as a fallback? A candidate whose
credential is absent, malformed, loosely permissioned, foreign-owned or unreadable is NOT
selectable (fail closed). Only the two subscription-login profiles are probed; any other
profile (API key, backend override) is not applicable and stays selectable.

The result carries a fixed reason vocabulary and never any file content.
"""

from __future__ import annotations

import json
import os
import stat as _stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

GATE_NAME = "fallback-credential-gate"
# (harness, profile) -> credential path relative to the seat home
_PROBED: dict[tuple[str, str], str] = {
    ("codex", "interactive-chatgpt"): ".codex/auth.json",
    ("claude", "interactive-subscription"): ".claude/.credentials.json",
}

SELECTABLE_NOT_APPLICABLE = "not-applicable"
SELECTABLE_SIGNED_IN = "signed-in"


@dataclass(frozen=True)
class CredentialVerdict:
    selectable: bool
    reason: str  # fixed vocabulary; never file content

    @property
    def skip_reason(self) -> str:
        return f"{GATE_NAME}:{self.reason}"


def _default_lstat(path: Path) -> os.stat_result:
    return os.lstat(path)


def _default_read(path: Path) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(1 << 20)


def credential_path(harness: str, profile: str, home: Path) -> Path | None:
    rel = _PROBED.get((harness, profile))
    return None if rel is None else Path(home) / rel


def fallback_credential_verdict(
    harness: str,
    profile: str,
    home: Path,
    *,
    seat_uid: int | None = None,
    lstat: Callable[[Path], Any] = _default_lstat,
    read: Callable[[Path], bytes] = _default_read,
) -> CredentialVerdict:
    """Never raises: any fault is an unselectable verdict."""
    try:
        path = credential_path(harness, profile, home)
        if path is None:
            return CredentialVerdict(True, SELECTABLE_NOT_APPLICABLE)
        uid = os.geteuid() if seat_uid is None else seat_uid
        try:
            st = lstat(path)
        except FileNotFoundError:
            return CredentialVerdict(False, "credential-missing")
        if not _stat.S_ISREG(st.st_mode):
            return CredentialVerdict(False, "credential-not-regular-file")
        if st.st_mode & 0o077:
            return CredentialVerdict(False, "credential-mode-too-open")
        if st.st_uid != uid:
            return CredentialVerdict(False, "credential-not-seat-owned")
        if st.st_size <= 0:
            return CredentialVerdict(False, "credential-empty")
        doc = json.loads(read(path))
        if not isinstance(doc, dict) or not doc:
            return CredentialVerdict(False, "credential-malformed")
        if harness == "claude":
            oauth = doc.get("claudeAiOauth")
            refresh = oauth.get("refreshToken") if isinstance(oauth, dict) else None
            if not isinstance(refresh, str) or not refresh.strip():
                return CredentialVerdict(False, "credential-no-refresh-token")
        return CredentialVerdict(True, SELECTABLE_SIGNED_IN)
    except Exception as exc:  # noqa: BLE001 -- fail closed on any probe fault
        return CredentialVerdict(False, f"probe-error-{type(exc).__name__}")


def binding_verdict(binding: Any, **kw: Any) -> CredentialVerdict:
    launch = getattr(binding, "launch", None)
    return fallback_credential_verdict(
        str(getattr(launch, "harness", "")),
        str(getattr(launch, "profile", "")),
        Path(getattr(binding, "account_home")),
        **kw,
    )
