#!/usr/bin/env python3
"""codex_rotation_ack.py: the durable freshness signal for launch-time thread rotation (T-7432).

Intent: a controller-owned codex seat rotates its thread at the controller's pre-launch point,
but only when the thread's context is provably captured in the org record. HANDOFF mtime is NOT
that proof (measured invalid: stale by days on watchman, shared between executors on specialist).
The proof is this record: written when a deliberate teardown's HANDOFF request was really
acked, naming the BOUND thread, so a later launch can tell "acked, then the seat stopped"
from "died unplanned".

Location: ``<state_dir>/rotation-ack.json``, beside ``thread.json`` (the seat's per-thread state,
covered by the same home permissions) but a separate file, so the supervisor's rewrites of
thread.json can never clobber or forge it.

Every function here is fail-open: a missing or unreadable ack only means "do not rotate".
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Optional

SCHEMA = "pantheon-codex-rotation-ack/v1"
ACK_NAME = "rotation-ack.json"
STATE_REL = ".local/state/pantheon/codex-appserver"


def state_dir_for(home: Path) -> Path:
    return Path(home) / STATE_REL


def _bound_thread(state_dir: Path) -> Optional[str]:
    try:
        doc = json.loads((state_dir / "thread.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tid = doc.get("thread_id") if isinstance(doc, dict) else None
    return tid if isinstance(tid, str) and tid else None


MAX_FUTURE_SKEW_S = 5.0


def write_ack(state_dir: Path, *, acked_at: float, source: str) -> bool:
    """Low-level: write the ack for the thread thread.json names NOW, stamped ``acked_at``.
    False (nothing written) when the bound thread id is missing/empty/unreadable or acked_at is
    not a finite number. Never raises."""
    try:
        state_dir = Path(state_dir)
        tid = _bound_thread(state_dir)
        stamp = float(acked_at)
        if tid is None or not math.isfinite(stamp):
            return False
        doc = {"schema": SCHEMA, "thread_id": tid, "acked_at": stamp, "source": source}
        tmp = state_dir / f".{ACK_NAME}.tmp-{os.getpid()}"
        tmp.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, state_dir / ACK_NAME)
        return True
    except Exception:  # noqa: BLE001 -- a lost ack only means no rotation
        return False


def record_ack(state_dir: Path, *, handoff_path: Path, source: str = "controller-handoff") -> bool:
    """Record a CONFIRMED handoff ack. ``acked_at`` is the HANDOFF file's mtime (stat'd now, after
    the confirm): the moment the seat captured its state, NOT the moment a controller looked. A
    stale HANDOFF therefore yields a stale ack, and rotation declines over later rollout writes."""
    try:
        return write_ack(state_dir, acked_at=Path(handoff_path).stat().st_mtime, source=source)
    except Exception:  # noqa: BLE001
        return False


def read_ack(state_dir: Path, *, now: Optional[float] = None) -> Optional[dict]:
    """The ack, or None when missing, unreadable, wrong schema, malformed, non-finite, or stamped
    more than MAX_FUTURE_SKEW_S in the future."""
    try:
        doc = json.loads((Path(state_dir) / ACK_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return None
    tid, at = doc.get("thread_id"), doc.get("acked_at")
    if not isinstance(tid, str) or not tid or isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    ref = time.time() if now is None else now
    if not math.isfinite(at) or at > ref + MAX_FUTURE_SKEW_S:
        return None
    return doc


def clear_ack(state_dir: Path) -> None:
    try:
        (Path(state_dir) / ACK_NAME).unlink()
    except OSError:
        pass


def record_ack_if_codex(harness: object, home: object, *, handoff_path: Optional[Path] = None) -> bool:
    """Teardown-funnel hook: a no-op unless the harness is codex. Never raises."""
    try:
        if harness != "codex" or home is None:
            return False
        return record_ack(state_dir_for(Path(home)),
                          handoff_path=handoff_path or Path(home) / "HANDOFF.md")
    except Exception:  # noqa: BLE001
        return False


def _home_persona(home: Path) -> Optional[str]:
    """The persona instance.yaml binds to the account that OWNS ``home`` (agent_role_map)."""
    import pwd
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools import agent_role_map
    return agent_role_map.account_persona(pwd.getpwuid(Path(home).stat().st_uid).pw_name)


STALE_RECORD_TOLERANCE_S = 1.0   # session_chronicle.STALE_RECORD_TOLERANCE_SECONDS


def _parse_ts(raw: object) -> Optional[float]:
    from datetime import datetime
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def _read_doc(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def runtime_is_codex(persona: str, state_root: Path) -> tuple[bool, str]:
    """T-7452: is codex the runtime the controller records for ``persona``? (ok, reason).

    runtime.json must name harness codex. It can be STALE: the controller skips or fails the
    launch persist (runtime_record_not_persisted) yet writes active-runtime.json on every launch,
    so when the active record exists it must also name a codex/ runtime and must not be newer
    than runtime.json's started_at (the session_chronicle._effective_runtime_record staleness
    rule). Missing, malformed or unknown means not codex. Never raises."""
    try:
        base = Path(state_root) / persona
        rt = _read_doc(base / "runtime-controller" / "runtime.json")
        harness = rt.get("harness")
        if harness != "codex":
            return False, f"runtime record harness is {harness!r}, not codex"
        active = _read_doc(base / "active-runtime.json")
        if active:
            ref = active.get("runtime")
            if not (isinstance(ref, str) and ref.startswith("codex/")):
                return False, f"active runtime is {ref!r}, not codex"
            active_at, record_at = _parse_ts(active.get("started_ts")), _parse_ts(rt.get("started_at"))
            if active_at is not None and (record_at is None
                                          or active_at - record_at > STALE_RECORD_TOLERANCE_S):
                return False, "runtime record is stale against active-runtime.json"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"runtime record unreadable: {type(exc).__name__}"


def live_harness_is_codex(home: object, *, persona: Optional[str] = None,
                          persona_state_root: Optional[Path] = None) -> bool:
    """T-7452: True iff the persona's controller runtime record (``<state_root>/<persona>/
    runtime-controller/runtime.json``, state_root defaulting to ``<home>/.local/state/pantheon/
    personas``) names harness ``codex`` and is not stale (runtime_is_codex). A seat whose account also runs claude (specialist) keeps
    thread.json while claude is live, so thread.json alone does not prove codex is the runtime
    whose HANDOFF was just acked. Missing, malformed or unknown means False. Never raises."""
    try:
        if home is None:
            return False
        home = Path(home)
        persona = persona or _home_persona(home)
        if not persona:
            return False
        root = Path(persona_state_root) if persona_state_root is not None else (
            home / ".local" / "state" / "pantheon" / "personas")
        return runtime_is_codex(persona, root)[0]
    except Exception:  # noqa: BLE001
        return False


def record_if_codex_seat(home: object, handoff_path: object, *, source: str = "handoff_and_restart",
                         persona: Optional[str] = None,
                         persona_state_root: Optional[Path] = None) -> bool:
    """T-7454: ack for a deliberate restart that really got its HANDOFF. A codex seat is identified
    STRUCTURALLY by ``<state_dir>/thread.json`` existing (not by an env var the restart script
    cannot trust) AND (T-7452) by its live runtime record naming codex; any other home is a
    silent no-op. Never raises."""
    try:
        if home is None or handoff_path is None:
            return False
        state = state_dir_for(Path(home))
        if not (state / "thread.json").is_file():
            return False
        if not live_harness_is_codex(home, persona=persona, persona_state_root=persona_state_root):
            return False
        return record_ack(state, handoff_path=Path(handoff_path), source=source)
    except Exception:  # noqa: BLE001
        return False


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("record-if-codex-seat", help="write the ack iff HOME is a codex seat; always exit 0")
    p.add_argument("--home", required=True)
    p.add_argument("--handoff-file", required=True)
    p.add_argument("--source", default="handoff_and_restart")
    p.add_argument("--persona", default=None,
                   help="the seat persona (default: the one instance.yaml binds to HOME's owner)")
    p.add_argument("--persona-state-root", type=Path, default=None,
                   help="controller persona state root (default: HOME/.local/state/pantheon/personas)")
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code in (0, None) else 2
    if record_if_codex_seat(args.home, args.handoff_file, source=args.source, persona=args.persona,
                            persona_state_root=args.persona_state_root):
        print(f"rotation ack recorded (source={args.source})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
