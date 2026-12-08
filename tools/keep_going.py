"""tools/keep_going.py — periodic anti-idle nudge for a standing agent (T-0772 sibling).

The operator's directive (2026-06-06): a tmux injection that tells a parked agent to keep
going, running PARALLEL to the mailbox inbox-push wake but as its OWN script — never
merged. This is the anti-park heartbeat: the failure it kills is an agent sitting idle
for hours with greenlit work queued (the 3h Recovery park that prompted it).

Fired by `pantheon-keep-going@<agent>.timer` every ~15 min as a `--user` oneshot.

Idle-GATED so it never interrupts an agent mid-work: it captures the agent's own pane
and nudges ONLY when the bottom status region shows a parked idle prompt — NOT when
"esc to interrupt" is present (actively generating) and NOT when a modal dialog footer
owns the bottom region. Inconclusive captures fail safe = skip (a missed nudge is
harmless; a nudge fired into active work is the disruption we avoid). The idle-gate is
also the natural throttle: once a nudge wakes the agent it goes busy, so the next tick
skips — no extra debounce needed.

HARNESS-NEUTRAL IDLE (T-5793). The pane gate above read only Claude Code's sentinels, so
every codex pane classified None and a codex seat (specialist on fallback, codex, watchman) was
skipped forever. Idle now comes from the live harness's own session log
(tools/harness_idle.py: codex rollout task_started/task_complete/turn_aborted, Claude
transcript turn boundaries + background work); only an IDLE reading proceeds, and the pane
capture is demoted to the pre-inject safety gate (harness_idle.pane_inject_safe). The
reading also supplies the session id for the T-1500 backoff reset and the harness for the
submit profile. KEEP_GOING_IDLE_SOURCE=pane restores the pre-T-5793 pane gate and Claude
session probe. It is not byte-identical: active_harness (the pane-mode submit profile and
the codex cap-gate exemption) now prefers the controller's runtime.json over the
active-runtime.json cache in both modes.

Known limitation: an agent idle because it is legitimately WAITING on a human answer
looks the same as a parked agent, so it will be nudged. That nudge is low-harm (the
agent can just restate it is blocked on the operator), but noted.

ADAPTIVE BACKOFF (T-1364, the operator TG 3508 — the nudge "is wasting a lot of usage…
especially for specialist, it's almost entirely a waste"). The original design nudged every
~15 min whenever the pane looked idle, with NO notion of whether the nudge produced any
work — the exact unbounded-repeating-remediation anti-pattern fixed for the activity_monitor
pokes (see memory feedback_bounded_repeating_remediation). A perpetually-idle agent
therefore burned a full turn every 15 min forever — real money on usage-credit billing.

The fix: a nudge is judged effective iff the agent's WORK SIGNAL advanced after it (a
ledger entry tagged with the agent's id — the same agent-specific signal activity_monitor
uses, NOT just the reflexive "holding" reply). Each ineffective nudge DOUBLES the wait
(1→2→4→…→2^cap idle cycles, ≈15 min → 8 h); the first nudge that produces work RESETS to
the base cadence.
Disable with KEEP_GOING_ADAPTIVE=0 (reverts to legacy nudge-every-idle-cycle).

QUEUE-AWARE FLOOR (T-1926). This docstring used to justify the hard backoff by asserting
"real *queued* work is already covered by activity_monitor P1.a" — that premise was FALSE
for the ORG-043 seats and is removed rather than reworded: activity_monitor.AGENT_CONFIG
enumerates ONLY orchestrator, so no P1.a net exists for mason/artisan (nor specialist/recovery, who are not
exposed because their ledger cadence keeps this module's own signal live). A seat parked
mid-arc produced no ledger entries, so every nudge scored ineffective, the wait doubled to
the 2^cap ceiling (~8 h), and the net that supposedly justified that ceiling did not cover
it — reintroducing the parked-with-queued-work failure this module exists to prevent.

Rather than build a second mechanism around the false premise, the premise is removed at
source: an agent whose ticket queue is NON-EMPTY does not back off past a floor. Backing
off an idle agent with nothing to do stays correct and still saves pool; backing off an
agent that demonstrably has work is the bug. Opt-in per agent via the `queue_aware_backoff`
key in AGENT_PANE (seats-only on first fire — supervised-first-fire; widening to the other
three is a separate call, not a side effect of T-1926).

The idle/busy sentinels mirror inbox_consumer._WEDGE_* (T-0716) — kept as a small local
copy so this script stays self-contained and import-side-effect-free (parallel + separate,
per the directive). If those sentinels drift, update both.

FLEET USAGE GATE (T-4510, the operator TG 10709). T-2024's cap check above only fires AFTER a
cap is hit. At >=95% (configurable) of the fleet's SHARED weekly Max the periodic nudge
pauses BEFORE the cap and resumes by itself at the reset, so the last slice is not burned on
make-work and the fleet is not left capped for days. It rides the same `do_cap_check` seam
(default `cap_or_usage_gate`), reads tools/fleet_usage_gate.py, fails open on every unknown,
and logs each suppression once per window. Recovery pokes never consult it.

DELIVERY FLAG (T-1827 R1, per knowledge/episodic/2026-07-20-producer-repoint-mailbox-design/
notes.md §5 R1): the nudge's DECISION logic (idle-gate + adaptive backoff) is unchanged for
every agent. Only the final delivery step is per-agent switchable — DELIVERY_MODE routes
specialist's nudge through mailbox.send() (the ORG-031 ACP intake pilot) while every other agent
(and any agent absent from the map, fail-open) keeps the byte-identical send_keys_submit.sh
pane-inject. Flipping a DELIVERY_MODE entry back to "send-keys" fully restores prior
behavior; both delivery paths stay in-tree per the rollback contract.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:  # run-as-script (python3 tools/keep_going.py): tools/ on sys.path[0]
    import agent_role_map
    from tmux_target import pane_target_lenient as _exact_pane
except ImportError:  # run-as-package (import tools.keep_going)
    from tools import agent_role_map
    from tools.tmux_target import pane_target_lenient as _exact_pane

# Dual-identity-safe import (mirrors acp_bridge.py / mailbox.py's
# own _lease import): `python -m unittest discover tools` (package identity
# tools.mailbox) and a bare run from inside tools/ both resolve to ONE module object.
try:
    from tools import mailbox
except ImportError:  # bare run with cwd=tools/
    import mailbox  # type: ignore

# ORG-106 L2 (T-5525): the one seat-state reader.
try:
    from tools import seat_state as _seat_state
except ImportError:  # bare run with cwd=tools/
    import seat_state as _seat_state  # type: ignore

# T-2024: reuse T-1980's cap detectors (detect_capability_cap +
# detect_consent_fallback) so the injector can SKIP nudging a usage/capability-
# capped seat. Same dual-identity-safe import shape. context_fill_monitor has no
# import-time side effects (all guarded by __main__), so importing it here is free.
try:
    from tools import context_fill_monitor as _cfm
except ImportError:  # bare run with cwd=tools/
    import context_fill_monitor as _cfm  # type: ignore

# T-4510: fleet usage gate (>=95% of the shared weekly Max => periodic nudges pause until
# the reset). Stdlib-only module; same dual-import shape as the imports above.
try:
    from tools import fleet_usage_gate as _fug
except ImportError:  # bare run with cwd=tools/
    import fleet_usage_gate as _fug  # type: ignore

# T-4889: Codex quota records are keyed by the app-server seat (consultant/watchman),
# not by the Pantheon persona that keep-going nudges (codex/watchman).
try:
    from tools import appserver_seats as _appserver_seats
except ImportError:  # bare run with cwd=tools/
    import appserver_seats as _appserver_seats  # type: ignore

# T-5793: harness-neutral idle from the harness's own session log. Stdlib-only module
# that never raises; same dual-import shape as the imports above.
try:
    from tools import harness_idle as _hi
except ImportError:  # bare run with cwd=tools/
    import harness_idle as _hi  # type: ignore

# T-5805 C1: the transition-record path resolver (stdlib-only; the controller's own).
try:
    from tools import runtime_invocation_receipt as _rir
except ImportError:  # bare run with cwd=tools/
    import runtime_invocation_receipt as _rir  # type: ignore

AGENT_PANE = {
    "orchestrator": {
        "pane_target": "agent-telegram-bot:0", "unix_user": "claude",
        "pantheon_config_path": "/home/claude/pantheon-config",
        "ledger_agent_id": "orchestrator",
        # T-2687: derive the live-session projects dir from the shared
        # agent_role_map helper (single source of truth for the control-plane
        # `-pantheon-config` slug), not a hand-copied per-seat literal. Fixes the
        # recovery/specialist control-plane seats, whose plain `-home-<account>` slug read
        # a stale/other project dir than their live session writes.
        "projects_dir": agent_role_map.live_session_projects_dir("claude"),
        "harness": "claude-code",
    },
    "specialist": {
        "pane_target": "agent-specialist-bot:0", "unix_user": "agent-specialist",
        "pantheon_config_path": "/home/agent-specialist/pantheon-config",
        "ledger_agent_id": "specialist",
        "projects_dir": agent_role_map.live_session_projects_dir("agent-specialist"),
        "harness": "claude-code",
    },
    "recovery": {
        "pane_target": "agent-telegram-bot-fallback:0", "unix_user": "agent-recovery",
        "pantheon_config_path": "/home/agent-recovery/pantheon-config",
        "ledger_agent_id": "recovery",
        "projects_dir": agent_role_map.live_session_projects_dir("agent-recovery"),
        "harness": "claude-code",
    },
    # Mason + Artisan (ORG-043 sub-orchestrator seats), added 2026-07-21: their
    # bringup armed pantheon-keep-going@{mason,artisan}.timer (T-1896) but this map
    # never gained the seats, so every fire died at argparse choices= — heartbeat
    # dead since bringup, silently (no OnFailure wiring on the seat units either).
    # Pane targets mirror mailbox_wake.AGENT_PANE; plain claude TUIs, no bridge.
    # `queue_aware_backoff` + `ticket_targets` (T-1926): seats-only on first fire. These
    # two keys are what opt an agent into the queue-aware floor; their ABSENCE on
    # orchestrator/specialist/recovery above is deliberate, so those three keep bit-identical nudge
    # behaviour. `ticket_targets` mirrors activity_monitor.AGENT_CONFIG's key of the same
    # name — a ticket may address either the persona or the audit role-id, so both forms
    # are listed (identical for the seats, which is why each set has one member).
    "mason": {
        "pane_target": "agent_sub1-main:0", "unix_user": "agent_sub1",
        "pantheon_config_path": "/home/agent_sub1/pantheon-config",
        "ledger_agent_id": "mason",
        "projects_dir": agent_role_map.live_session_projects_dir("agent_sub1"),
        "queue_aware_backoff": True,
        "ticket_targets": frozenset({"mason"}),
    },
    "artisan": {
        "pane_target": "agent_sub2-main:0", "unix_user": "agent_sub2",
        "pantheon_config_path": "/home/agent_sub2/pantheon-config",
        "ledger_agent_id": "artisan",
        "projects_dir": agent_role_map.live_session_projects_dir("agent_sub2"),
        "queue_aware_backoff": True,
        "ticket_targets": frozenset({"artisan"}),
    },
    "codex": {
        "pane_target": "codex-session:0", "unix_user": "codex",
        "pantheon_config_path": "/home/codex/pantheon-config",
        "ledger_agent_id": "codex",
        "projects_dir": agent_role_map.live_session_projects_dir("codex"),
        "harness": "codex",
        "queue_aware_backoff": True,
        "ticket_targets": frozenset({"codex", "role:head_auditor"}),
    },
    "watchman": {
        "pane_target": "codex-fallback-main:0", "unix_user": "codex-fallback",
        "pantheon_config_path": "/home/codex-fallback/pantheon-config",
        "ledger_agent_id": "watchman",
        "projects_dir": agent_role_map.live_session_projects_dir("codex-fallback"),
        "harness": "codex",
        "queue_aware_backoff": True,
        "ticket_targets": frozenset({"watchman", "role:system_orchestrator"}),
    },
    # T-7517: Herald, the Bridge, a claude seat (artisan's shape). Persona key
    # `herald`; account/pane/role stay `agent_herald`.
    "herald": {
        "pane_target": "agent_herald-main:0", "unix_user": "agent_herald",
        "pantheon_config_path": "/home/agent_herald/pantheon-config",
        "ledger_agent_id": "herald",
        "projects_dir": agent_role_map.live_session_projects_dir("agent_herald"),
        "queue_aware_backoff": True,
        "ticket_targets": frozenset({"herald"}),
    },
}

# Registry personas deliberately NOT nudged by this module, with reasons (T-2370).
#
# MAPPED-OR-EXEMPT. Keep in lockstep with AGENT_PANE: the coverage test fails if a
# registry persona is in neither, or in both. Same shape as
# `mailbox_mcp._NO_MCP_RECIPIENT` (T-2285) and `inbox_consumer.DELIVERY_EXEMPT`
# (T-2144). The defect class this
# closes is SILENCE, not absence: before this, AGENT_PANE simply lacked archivist
# and nothing in the code could tell a deliberate exclusion from the stale omission
# that had already cost mason and artisan a dead heartbeat from bringup (see the
# comment above their entries). An exclusion is fine; an unexplained one is not.
_NO_KEEP_GOING: dict[str, str] = {
    "archivist": (
        "EXEMPT — re-affirmed T-3811 (2026-09-19) and T-3832 (2026-09-20), both "
        "operator-directed + orchestrator-designed, not assumed. (1) keep-going anti-idle "
        "nudging is REDUNDANT for her: she is an event-driven second head whose "
        "wake/liveness comes on new mail, not from an idle timer. As of T-3832 that "
        "wake is the standalone pantheon-mailbox-wake@archivist.timer (2min) — the "
        "SAME mailbox_wake->main-seat path the now-retired ACP bridge used in its "
        "--prefer-main-seat mode (T-3811); the wake TOPOLOGY is unchanged, only its "
        "trigger (a timer, not a poll-loop-plus-2nd-claude). That IS the ORG-042 "
        "second-head heartbeat, not a keep-going timer. (2) ORG-042 puts the second "
        "head in a SEPARATE instance under the `agent_secondhead` user; her wake/"
        "inbox-consumer units install in HER user manager during her own harness "
        "bringup — hub-side maps only ready her config. (3) HISTORY (do not re-arm): "
        "archivist MANUALLY armed pantheon-keep-going@archivist on 2026-09-19 trying "
        "to get a heartbeat flowing; it exit-2'd at argparse choices= (this map "
        "lacks her), tripped OnFailure, and she reverted it — the exact mason/artisan "
        "failure this registry documents. She is a persistent, capturable "
        "claude-code session (the old 'spawn-gated ABSENT pane' reason was retired "
        "T-3811). REVISIT (move her here -> AGENT_PANE) ONLY under a real "
        "wakeability-topology change, which is operator-ratify per orchestrator; the "
        "mailbox-wake timer is her heartbeat."
    ),
}

# Per-agent delivery mode (T-1827 R1). "send-keys" (default, byte-identical legacy
# pane-inject) or "mailbox" (routes the nudge through mailbox.send() instead — the
# ORG-031 ACP intake pilot). ONLY specialist is flipped; every other agent, and any agent
# absent from this map, fails open to "send-keys" via .get(agent, "send-keys") at the
# call site — never KeyError. Rollback = flip the entry back.
DELIVERY_MODE = {
    "orchestrator": "send-keys",
    # specialist consolidated to send-keys 2026-09-20 (T-3832, the operator TG 7231): the ACP
    # second-claude was drift; specialist is claude + delivered via persona-consume into
    # its own pane. Rollback = flip back to "mailbox" + restart pantheon-acp-bridge@specialist.
    "specialist": "send-keys",
    "recovery": "send-keys",
}

# ORG-026 Path A hub — instance.yaml's mailbox.hub via agent_role_map (T-4096), the
# same value mailbox_wake.MAILBOX_HUB resolves, so an ORG-087 move is a manifest flip.
MAILBOX_HUB = Path(agent_role_map.mailbox_hub())
REPO_ROOT = Path(__file__).resolve().parents[1]

# Adaptive-backoff knobs (env-overridable). Default ON per the operator's TG 3508.
ADAPTIVE = os.environ.get("KEEP_GOING_ADAPTIVE", "1") != "0"
# Max exponent: 2^cap idle cycles between nudges for a perpetually-idle agent.
# 2^5 = 32 cycles ≈ 8 h at the ~15-min timer cadence.
BACKOFF_CAP_EXP = int(os.environ.get("KEEP_GOING_BACKOFF_CAP", "5"))

# T-1926 queue-aware floor: the largest backoff exponent permitted while the agent's
# ticket queue is non-empty. 2**1 = 2 idle cycles; at the 15-min timer cadence that is a
# 30-min nudge spacing (vs the 2**5 = ~8 h ceiling that applies when the queue is empty).
#
# ANCHOR — read from tools/activity_monitor.py directly, never from prose describing it
# (the docstring above used to quote "15-30 min" for P1.a, which is three different
# quantities blurred together; that is exactly the secondhand-constant trap this comment
# exists to close). The two constants, BY NAME:
#
#   ACTIVITY_MONITOR_COOLDOWN_SECONDS = 1800  # 30 min — P1.a's REPEAT-poke cadence  <- THE ANCHOR
#   P1A_IDLE_THRESHOLD_SECONDS        = 3600  # 1 h    — P1.a's FIRST-fire delay (NOT the anchor)
#
# RESOLVED (T-1926 rebound r1): the floor is 2**1 / 30 min, anchored to the COOLDOWN.
# A backoff floor bounds REPEAT SPACING, and ORG-011 already ratified 30 min as the
# re-poke cadence for this exact predicate (idle + actionable queue). The seat floor is
# that same predicate evaluated at the keep_going tier, so it inherits the same ratified
# number rather than inventing one. The 3600 s figure governs FIRST fire, which this
# module handles differently (it nudges from cycle 1 and only stretches on repeated
# ineffectiveness) — anchoring to it would have made a queued seat WAIT LONGER than the
# net it stands in for, in a failure mode (actionable work present during backoff, e.g.
# T-1904 sitting undelivered) where faster pickup is the whole point.
QUEUED_BACKOFF_FLOOR_EXP = int(os.environ.get("KEEP_GOING_QUEUED_FLOOR_EXP", "1"))
_DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "pantheon"

_SEND_KEYS_HELPER = Path(__file__).resolve().parent / "send_keys_submit.sh"

# Originally mirrored inbox_consumer._WEDGE_LIVENESS_SENTINELS / _WEDGE_DIALOG_FOOTERS
# (T-0716). The liveness source was retired in T-4203, so these local tokens are now
# canonical; _WEDGE_DIALOG_FOOTERS still lives in inbox_consumer.
_BUSY = "esc to interrupt"                                   # actively generating
_BOTTOM_REGION_LINES = 6  # Claude Code's working-status block height (is_generating only)

# T-4432: after a failed send-keys nudge, re-read the pane this many times, this far apart,
# before calling it a failure. Same numbers and reasoning as mailbox_wake's T-4120 re-check:
# one sample can land in the brief unclassifiable submit->generate transition.
RECHECK_SAMPLES = 4
RECHECK_INTERVAL_SECS = 1.0

DEFAULT_PROMPT = (
    "Please keep going. Continue the next step of your in-flight task or pick up your "
    "next queued ticket. If you're blocked, update the ticket with the blocker, send it "
    "to the right person (retarget/assign), and move on to your next actionable item — "
    "don't sit idle. If you're waiting on a response, make sure it actually went through "
    "Telegram (via the reply tool, not just transcript). If you have nothing explicit to "
    "do, you may play around or skim through repos to tidy them up."
)


# ----------------------------------------------------------------------- idle gate
def _inbox_consumer():
    """Lazy import of the canonical pane classifier (package vs script, as
    activity_monitor._pane_idle_probe does)."""
    try:
        from tools import inbox_consumer as ic  # run-as-package / tests
    except ImportError:
        import inbox_consumer as ic  # run-as-script (prod)
    return ic


def is_idle_at_prompt(pane: str) -> bool | None:
    """Tri-state on the pane's live bottom region (T-5435: delegated).
      True  — parked idle prompt (safe to nudge),
      False — generating / background agent running / focused panel (skip),
      None  — inconclusive, empty capture, or a modal footer (fail safe → skip).

    Classification is owned by inbox_consumer.pane_idle_state, the same single owner
    activity_monitor's poke consults. A private hint list here missed the bypass-mode
    footer, so every idle seat read as inconclusive and was never nudged. keep_going is
    a NUDGE caller, so a running background agent counts as busy. `pane` may be a
    `capture-pane -e` capture (the classifier needs the DIM attribute)."""
    return _inbox_consumer().pane_idle_state(pane, background_agents_busy=True)


def is_generating(pane: str) -> bool:
    """True only when the live bottom region shows active generation. Narrower than
    is_idle_at_prompt() != True, which also covers a modal footer (T-4432). Escapes are
    stripped first so a `-e` capture's escape-only lines don't shift the region."""
    plain = _inbox_consumer()._ESCAPE_RE.sub("", pane)
    non_blank = [ln for ln in plain.splitlines() if ln.strip()]
    return _BUSY in "\n".join(non_blank[-_BOTTOM_REGION_LINES:])


# ------------------------------------------------------------------ pane I/O (stubbable)
def capture_pane(pane_target: str, unix_user: str) -> str | None:
    """Capture the agent's pane. Same-account (the @.service runs as the agent) → no
    sudo; cross-account wraps sudo -n -u with that user's XDG_RUNTIME_DIR.
    `-e` keeps SGR attributes: pane_idle_state needs DIM to tell ghost suggestions
    from input."""
    inner = (
        "XDG_RUNTIME_DIR=/run/user/$(id -u) tmux capture-pane "
        f"-t {shlex.quote(_exact_pane(pane_target))} -p -e"
    )
    if unix_user == getpass.getuser():
        argv = ["bash", "-lc", inner]
    else:
        argv = ["sudo", "-n", "-u", unix_user, "bash", "-lc", inner]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[keep_going] capture error: {exc!r}", file=sys.stderr)
        return None
    return r.stdout if r.returncode == 0 else None


def inject(pane_target: str, prompt: str, *, harness: str = "claude-code") -> bool:
    """Inject + submit-verify via send_keys_submit.sh (same path as the mailbox waker)."""
    try:
        r = subprocess.run(
            [str(_SEND_KEYS_HELPER), "--harness", harness, pane_target, prompt],
            capture_output=True, text=True, timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[keep_going] inject error: {exc!r}", file=sys.stderr)
        return False
    if r.returncode != 0:
        print(f"[keep_going] inject failed rc={r.returncode}: {r.stderr.strip()}", file=sys.stderr)
    return r.returncode == 0


def active_harness(agent: str, cfg: dict, *, state_path: Path | None = None) -> str:
    """Return the submit-profile harness for the persona's live runtime.

    Controller-managed seats can change harness without changing their tmux target.
    T-5793: a thin wrapper over the shared resolver harness_idle.resolve_harness —
    the controller's runtime.json first (what mailbox_wake reads), then the
    active-runtime.json cache, then the manifest/default harness carried by the seat
    configuration. Malformed/missing state fails safely to that default.
    `state_path` (tests) names an active-runtime.json; runtime.json is looked up beside
    it under runtime-controller/, the real per-persona layout.
    """
    fallback = str(cfg.get("harness") or "claude-code")
    home = Path(f"/home/{cfg['unix_user']}")
    pdir = state_path.parent if state_path is not None else None
    profile, _started, _source = _hi.resolve_harness(
        agent, home=home, default=fallback, account=cfg["unix_user"], persona_dir=pdir)
    return profile


# T-5793 rollback lever: "log" (default) gates the nudge on the harness session log;
# "pane" restores the pre-T-5793 pane classifier, Claude session id and active_harness
# delivery. Not byte-identical: active_harness now prefers runtime.json over the
# active-runtime.json cache. Read per run so a unit drop-in flips it without a deploy.
IDLE_SOURCE_ENV = "KEEP_GOING_IDLE_SOURCE"


def idle_source() -> str:
    return "pane" if os.environ.get(IDLE_SOURCE_ENV, "log").strip().lower() == "pane" else "log"


def idle_reading(agent: str, cfg: dict) -> "_hi.IdleReading":
    """The seat's idle reading from its live harness's session log (never raises).
    keep_going@<seat> runs AS the seat, so the default local reader suffices."""
    user = cfg["unix_user"]
    return _hi.read_idle(
        agent, account=user, home=f"/home/{user}", cwd=cfg.get("pantheon_config_path"),
        default_harness=str(cfg.get("harness") or "claude-code"),
        claude_projects_dir=cfg.get("projects_dir"),
    )


def mailbox_inbox_for(agent: str) -> Path:
    """The mailbox hub inbox path for `agent` (ORG-026 Path A convention). Pure, no I/O."""
    return MAILBOX_HUB / agent


def send_mailbox(agent: str, prompt: str, *, inbox: Path | None = None) -> bool:
    """Deliver the nudge via mailbox.send() instead of a pane inject (T-1827 R1).

    payload is `prompt` VERBATIM — it already satisfies the design note's
    state-pointer invariant, so it is never reworded for this delivery path.
    `inbox` overrides the default hub path (tests only; production always uses
    mailbox_inbox_for(agent))."""
    box = inbox if inbox is not None else mailbox_inbox_for(agent)
    try:
        # sender="keep_going", not the account persona (T-1935 forensics,
        # Specialist): each timer fire is a fresh one-shot pid stamped with a
        # hardcoded sender, and stamping it "orchestrator" made the nudge stream
        # read as orchestrator's own session sends during the double-delivery
        # investigation. Provenance should name the PRODUCER. Note: with
        # mailbox.send()'s pending-window dedupe (T-1935), a nudge whose
        # identical predecessor still sits unconsumed in new/ collapses onto
        # it — the desired semantic (N pending identical nudges wake exactly
        # as well as one).
        mailbox.send(str(box), prompt, sender="keep_going", subject="keep-going nudge")
        return True
    except (OSError, ValueError, TypeError) as exc:
        print(f"[keep_going] mailbox send error: {exc!r}", file=sys.stderr)
        return False


# ----------------------------------------------------------- work signal (effectiveness)
def _ledger_tac_cmd(repo_path: str, n: int = 500) -> str:
    """Shell expression that tac|heads the newest N ledger lines across the union
    (per-week subfolder shards + legacy flat 2026.jsonl). Mirrors
    activity_monitor._ledger_union_tac_cmd — kept local so keep_going stays
    self-contained. Only <seg>/<seg>.jsonl is a shard (T-4517: a */*.jsonl glob
    let ledger/appetite/ crowd out the newest lines). repo_path is config-derived
    (no untrusted interpolation)."""
    ledger_dir = f"{repo_path}/ledger"
    legacy = f"{ledger_dir}/2026.jsonl"
    return (
        f"{{ for d in $(ls -d {ledger_dir}/*/ 2>/dev/null | sort); "
        f"do s=\"${{d%/}}\"; f=\"$s/${{s##*/}}.jsonl\"; [ -f \"$f\" ] && cat \"$f\"; done; "
        f"[ -f {legacy} ] && cat {legacy}; }} 2>/dev/null | tac | head -n {n}"
    )


def latest_work_ts(cfg: dict) -> int | None:
    """Latest epoch ts of a ledger entry tagged with this agent's ledger_agent_id,
    or None. THE effectiveness signal: did the agent produce real work (a ledger
    entry), not merely a reflexive "holding" reply. Agent-specific (distinct id per
    agent), so another agent's work never falsely resets the backoff. Runs as the
    agent (same-account → no sudo) reading its own clone; mirrors capture_pane's
    cross-account fallback.

    T-1950 (Artisan D-22, HO-ratified): this is a NO-AGENT-TAGGED-LEDGER-ENTRY
    signal, NOT an idleness/activity metric — do not read it as one, and do not
    widen it to count commits/pane activity (deliberate P6 strictness: a nudge
    system that counts any activity as success congratulates itself for
    reflexive work). The two DIVERGE exactly when an agent does real work that
    doesn't land an agent-tagged entry: HO conventionally LIFTS a seat's arc
    into the ledger at action-close (agent:orchestrator, not agent:<seat>),
    and sub-arc actions (a hook install, oracle prep) aren't per-commit
    ledgered. A seat in that state scores "ineffective" while genuinely
    productive — accepted; the queued-work FLOOR (T-1926) is the safety net for
    parked-with-work, not this signal. Seats should self-author ledger entries
    for arcs they OWN (§5 clarification) to keep their own signal accurate."""
    repo = cfg.get("pantheon_config_path")
    agent_id = cfg.get("ledger_agent_id")
    if not repo or not agent_id:
        return None
    inner = _ledger_tac_cmd(str(repo), 500)
    user = cfg["unix_user"]
    if user == getpass.getuser():
        argv = ["bash", "-c", inner]
    else:
        argv = ["sudo", "-n", "-u", user, "bash", "-c", inner]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[keep_going] ledger read error: {exc!r}", file=sys.stderr)
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    latest: int | None = None
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        # T-4737: history carries the legacy id; new entries the ORG-100 role id
        # (+ seat slot when the role is shared). agent_role_map matches both.
        if not isinstance(obj, dict) or not agent_role_map.ledger_entry_by(obj, agent_id):
            continue
        ts_str = obj.get("ts")
        if not isinstance(ts_str, str):
            continue
        try:
            dt = datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        ep = int(dt.timestamp())
        if latest is None or ep > latest:
            latest = ep
    return latest


# --------------------------------------------------------- session identity (T-1500 B)
def current_session_id(cfg: dict) -> str | None:
    """Basename of the newest session jsonl in the agent's projects dir, or None.

    THE restart signal: a new Claude Code session writes a new <uuid>.jsonl, so a
    changed basename means the agent restarted since the last state write. Probe
    failure (sudo denied, empty dir, timeout) returns None — fail-safe, treated as
    'unknown', never as 'new session'. Mirrors context_fill_monitor.find_latest_jsonl
    (same sudo'd-find shape; 700-mode projects dirs need the agent's own account)."""
    pd = cfg.get("projects_dir")
    if not pd:
        return None
    inner = (
        f"find {pd} -maxdepth 1 -name '*.jsonl' -printf '%T@ %f\\n' 2>/dev/null"
        " | sort -rn | head -1"
    )
    user = cfg["unix_user"]
    if user == getpass.getuser():
        argv = ["bash", "-c", inner]
    else:
        argv = ["sudo", "-n", "-u", user, "bash", "-c", inner]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"[keep_going] session probe error: {exc!r}", file=sys.stderr)
        return None
    if r.returncode != 0:
        return None
    parts = r.stdout.strip().split()
    return parts[-1] if len(parts) == 2 else None


def maybe_reset_for_new_session(state: dict, cur_session_id: str | None) -> tuple[dict, bool]:
    """T-1500 (B): a NEW session resets the adaptive backoff. Pure.

    Rationale (2026-07-02 gap): the ineffectiveness backoff persisted across a
    restart, so a fresh session with queued handoff work sat parked 6.5 h while
    every cycle logged 'backed off'. A restart is exactly when a nudge is likely
    effective again, so the escalation must not outlive the session it measured.

    Returns (state', reset_happened). Fail-safe: unknown current session (probe
    failure) or a state written before this feature (no session_id recorded) →
    no reset, just record/keep going with the existing backoff."""
    if not cur_session_id:
        return (state, False)
    prev = state.get("session_id")
    if prev is None or prev == cur_session_id:
        new = dict(state)
        new["session_id"] = cur_session_id
        return (new, False)
    return ({"session_id": cur_session_id}, True)


# ------------------------------------------------------------------------- backoff state
def _state_path(agent: str) -> Path:
    d = os.environ.get("PANTHEON_STATE_DIR")
    base = Path(d) if d else _DEFAULT_STATE_DIR
    return base / f"keep_going_{agent}.json"


def _lock_path(agent: str) -> Path:
    sp = _state_path(agent)
    return sp.with_name(sp.name + ".lock")


@contextlib.contextmanager
def _agent_lock(agent: str):
    """T-2583: serializes the read-decide-deliver-write critical section per
    agent, so two concurrent invocations on one seat cannot both observe the
    same pre-nudge state and both decide to deliver (a double-nudge).

    A DEDICATED lockfile (`<state_path>.lock`), not an flock on the state file
    itself: write_state() open/truncate/writes the state path, and coupling the
    lock's fd to a file that gets rewritten under the same path invites fd/inode
    confusion for no benefit — the lock's content is irrelevant, only holding
    it matters.

    FAIL-OPEN by design: any problem acquiring the lock (missing fcntl support,
    permissions, OSError of any kind) degrades to the pre-T-2583 unlocked
    behavior rather than raising or blocking — an occasional double-nudge is far
    better than a stuck or blocked continuation kicker. LOCK_EX is blocking
    (not LOCK_NB): the critical section is short (one state read, one pure
    decision, one pane-inject/mailbox-send, one state write), so a brief wait is
    cheap and simpler than a non-blocking retry loop.

    Release is guaranteed on every exit path (normal return, skip-return, or an
    exception) via the surrounding try/finally."""
    lp = _lock_path(agent)
    fh = None
    try:
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lp, "w")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        # fh may already be open (mkdir/open succeeded but flock raised) —
        # close it before nulling so this narrow error path doesn't leak an fd.
        if fh is not None:
            fh.close()
        print(f"[keep_going] {agent}: lock unavailable ({exc!r}) — proceeding unlocked (fail open)",
              file=sys.stderr)
        fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


def read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


#: T-6440: consecutive log-source UNKNOWN readings before one ERROR line. At the 15-min
#: cadence 8 is about 2 h of a seat the nudge path cannot see (the 95-skip silence, H-01).
UNKNOWN_STREAK_BOUND = 8


def _track_unknown_streak(agent: str, unknown: bool) -> None:
    """Count consecutive UNKNOWN readings in a file of its own (the backoff state file is
    rewritten wholesale). ERROR once when the count reaches the bound, not every cycle."""
    sp = _state_path(agent).with_name(f"keep_going_{agent}.unknown_streak.json")
    n = (int(read_state(sp).get("n", 0) or 0) + 1) if unknown else 0
    if n or sp.exists():
        write_state(sp, {"n": n})
    if n == UNKNOWN_STREAK_BOUND:
        print(f"[keep_going] ERROR {agent}: {n} consecutive UNKNOWN idle readings — the log "
              f"classifier cannot see this seat, so no anti-idle nudge fires (check "
              f"tools/harness_idle.py against the live transcript schema)", file=sys.stderr)
        recipient = "recovery" if agent == "orchestrator" else "orchestrator"
        try:
            _send_usage_trip_mail(
                agent,
                recipient,
                f"keep_going: {agent} reached {n} UNKNOWN idle readings",
                f"T-6450 UNKNOWN-streak crossing on {agent}: {n} consecutive log-classifier "
                f"readings were UNKNOWN, so no anti-idle nudge can fire. Check "
                f"tools/harness_idle.py against the seat's live transcript schema. This mail "
                f"fires once on the crossing and re-arms after a readable verdict.",
            )
        except Exception as exc:  # noqa: BLE001 - alert failure must not break keep-going
            print(f"[keep_going] {agent}: UNKNOWN-streak mail to {recipient} failed: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)


#: T-5806 (C2): how long a seat's codex composer may read UNKNOWN (no nudge can be gated
#: safe) before one internal ERROR names it. Time-based: ticks are 15 min apart but fire
#: only while the log says IDLE, so a count would not mean a duration.
COMPOSER_STARVED_BOUND_S = 3600
#: T-6549: an UNKNOWN reading this long after the last one starts a NEW episode (the timer
#: ticks every 15 min; one missed tick is tolerated, two end the episode).
EPISODE_GAP_RESET_S = 2100


def _track_composer_starvation(agent: str, why: str, now_ts: int) -> None:
    """T-5806: alarm when the composer detector cannot see a seat for ~1h running (a too
    strict detector or a capture that lost -e would otherwise silently stop every nudge).
    ONE stderr ERROR per transition into starvation, like _track_unknown_streak (internal;
    never an operator page). "composer_unknown" starts or continues the episode; "ok"
    (EMPTY) or "composer_draft" (the detector read the seat) end it and re-arm the alarm;
    any other reason (busy, modal) leaves it untouched."""
    sp = _state_path(agent).with_name(f"keep_going_{agent}.composer_starved.json")
    if why not in ("composer_unknown", "ok", "composer_draft"):
        return
    state = read_state(sp)
    if why != "composer_unknown":
        if state:
            write_state(sp, {})
        return
    since, last = state.get("since"), state.get("last_seen")
    # T-6549: the tracker only sees IDLE ticks, so a long gap (the seat WORKING) ends the
    # old episode instead of letting the next UNKNOWN fire the bound at once.
    if not isinstance(since, (int, float)) or (
            isinstance(last, (int, float)) and now_ts - last > EPISODE_GAP_RESET_S):
        since, state = now_ts, {}
    alerted, logged = bool(state.get("alerted")), bool(state.get("logged"))
    if not alerted and now_ts - since >= COMPOSER_STARVED_BOUND_S:
        if not logged:
            logged = True
            print(f"[keep_going] ERROR {agent}: codex composer unreadable (composer_unknown) "
                  f"for {int(now_ts - since)}s - no anti-idle nudge can pass the pane gate; "
                  f"check that the capture still passes -e and tools/codex_composer."
                  f"codex_composer_state against the live pane (T-5806)", file=sys.stderr)
        # T-6549: alerted only once the mail lands; a failed send retries next tick.
        alerted = _send_episode_alert(
            agent, f"keep_going: {agent} codex composer unreadable for {int(now_ts - since)}s",
            f"T-5806 composer-starvation episode on {agent}: the composer detector has read "
            f"UNKNOWN for {int(now_ts - since)}s, so no anti-idle nudge can pass the pane gate. "
            f"Check that the capture still passes -e and tools/codex_composer."
            f"codex_composer_state against the live pane. One mail per episode; re-arms "
            f"when the detector reads the seat again (T-6549).")
    write_state(sp, {"since": since, "alerted": alerted, "logged": logged, "last_seen": now_ts})


#: T-7868: a log-IDLE claude seat whose composer holds a draft. Per episode: OUR own nudge
#: (a swallowed Enter) is re-submitted ONCE through submit_verify (never re-pasted); a draft
#: that is NOT ours never gets an Enter and is escalated ONCE after this much idle time.
DRAFT_ESCALATE_BOUND_S = 1800


def _pane_in_mode(pane_target: str) -> str | None:
    """tmux #{pane_in_mode} ("0" = normal); None when unknown (same-account tmux)."""
    try:
        r = subprocess.run(
            ["tmux", "display-message", "-p", "-t", _exact_pane(pane_target), "#{pane_in_mode}"],
            capture_output=True, text=True, timeout=10, check=False)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def resubmit_draft(pane_target: str, prompt: str, *, harness: str = "claude-code",
                   capture=None, in_mode=None, enter=None) -> bool:
    """Enter-only recovery for our own nudge already sitting in the composer, via
    submit_verify.submit_verify (its render gate sees the text already pending, so it
    sends NO text; then Enter, verify, bounded retries). Same-account tmux, like inject().

    Every Enter (the first and each retry) is guarded like send_keys_submit.sh / T-5408:
    a fresh capture must show no dialog (enter_refusal, paste_refusal), no running turn
    (busy_reason), our prompt still alone in the composer, and tmux #{pane_in_mode} must
    be "0" (an unknown mode refuses). Any refusal sends no Enter."""
    try:
        sv = _hi._sibling("submit_verify")
        cap = capture or sv.tmux_capture
        mode = in_mode or _pane_in_mode
        raw_enter = enter or sv.tmux_send_enter

        def guarded_enter(pane: str) -> bool:
            seen = cap(pane)
            if (not seen or not seen.strip() or sv.enter_refusal(seen) or sv.paste_refusal(seen)
                    or sv.busy_reason(seen) or mode(pane) != "0"
                    or not sv.composer_ends_with_prompt(seen, prompt, sv.get_profile(harness))):
                print("[keep_going] draft resubmit: Enter refused by the pre-Enter guard (T-7868)",
                      file=sys.stderr)
                return False
            return raw_enter(pane)

        res = sv.submit_verify(
            sv.get_profile(harness), pane_target, prompt,
            send_text=lambda *_: False,  # never re-paste: a no-text path or fail closed
            send_enter=guarded_enter, capture=cap)
        return bool(res.ok)
    except Exception as exc:  # noqa: BLE001
        print(f"[keep_going] draft resubmit error: {exc!r}", file=sys.stderr)
        return False


def _draft_recovery_clear(agent: str) -> None:
    sp = _state_path(agent).with_name(f"keep_going_{agent}.draft_recovery.json")
    if read_state(sp):
        write_state(sp, {})


def _draft_recovery(agent: str, pane: str, prompt: str, harness: str, pane_target: str,
                    now_ts: int, do_resubmit) -> str | None:
    """T-7868: bounded recovery for a claude seat the log says IDLE but whose composer holds
    a draft. Returns a log fragment when this tick was handled here, None when the pane is
    not that shape (the caller keeps its normal skip). State, one record per episode:
    since / last_seen / resubmitted / alerted. Bound + one escalation on transition, per the
    cadence-remediation SOP."""
    sp = _state_path(agent).with_name(f"keep_going_{agent}.draft_recovery.json")
    if harness not in ("claude-code", "claude") or not _hi.claude_composer_draft(pane):
        if read_state(sp):
            write_state(sp, {})  # composer cleared / seat busy: the episode is over
        return None
    state = read_state(sp)
    since, last = state.get("since"), state.get("last_seen")
    if not isinstance(since, (int, float)) or (
            isinstance(last, (int, float)) and now_ts - last > EPISODE_GAP_RESET_S):
        since, state = now_ts, {}
    resubmitted, alerted = bool(state.get("resubmitted")), bool(state.get("alerted"))
    ours = _hi.claude_draft_is_ours(pane, prompt)
    msg = None
    if ours and not resubmitted:
        # Claimed AND persisted BEFORE the Enter (submit_verify can take ~15 s): a kill
        # mid-resubmit, a crash or a failure never yields a second Enter. If the claim
        # cannot be read back, send nothing.
        resubmitted = True
        write_state(sp, {"since": since, "last_seen": now_ts, "resubmitted": True,
                         "alerted": alerted})
        if read_state(sp).get("resubmitted") is not True:
            return "could not persist the re-submit claim - no Enter (T-7868)"
        ok = do_resubmit(pane_target, prompt, harness=harness)
        msg = (f"composer held OUR nudge unsubmitted - re-submitted once (T-7868): "
               f"{'confirmed' if ok else 'UNCONFIRMED, no further Enter this episode'}")
    elif ours:
        msg = "composer still holds our nudge after the one re-submit - no further Enter (T-7868)"
    else:
        msg = "composer holds a draft that is not our nudge - never Enter (T-7868)"
    if not alerted and now_ts - since >= DRAFT_ESCALATE_BOUND_S:
        alerted = _send_episode_alert(
            agent, f"keep_going: {agent} composer draft stuck {int(now_ts - since)}s",
            f"T-7868 draft episode on {agent}: the session log says IDLE but the composer has "
            f"held text for {int(now_ts - since)}s, so no anti-idle nudge can pass the pane gate. "
            f"{'It is our own nudge; one verified re-submit was already spent.' if ours else 'It is NOT our nudge (a human or another sender); no Enter was pressed.'} "
            f"Look at the pane. One mail per episode; re-arms when the composer clears.")
    write_state(sp, {"since": since, "last_seen": now_ts, "resubmitted": resubmitted,
                     "alerted": alerted})
    return msg


def _send_episode_alert(agent: str, subject: str, body: str) -> bool:
    """T-6549: mail one internal episode ERROR to Recovery (Recovery's own seat goes to orchestrator,
    the T-4399 self carve-out) through the same internal mailbox seam as the usage-trip
    mail. Never an operator page. Fail-open: a mailbox fault is logged, never raised; returns
    whether the mail landed, so the caller retries next tick on False."""
    recipient = "orchestrator" if agent == "recovery" else "recovery"
    try:
        _send_usage_trip_mail(agent, recipient, subject, body)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[keep_going] {agent}: episode alert mail to {recipient} failed (retries next "
              f"tick): {type(exc).__name__}: {exc}", file=sys.stderr)
        return False


def write_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError as exc:
        print(f"[keep_going] state write failed: {exc!r}", file=sys.stderr)


def has_queued_work(cfg: dict) -> bool:
    """True if the agent has >=1 ticket in inbox/ or active/ addressed to it (T-1926).

    The "is there queued work" half of the queue-aware floor. Deliberately narrow:

      - Filesystem-only, no YAML parse and no imports beyond stdlib. This module is
        kept import-side-effect-free on purpose (see the sentinels note above), and a
        oneshot that runs every 15 min on five accounts should not pay a yaml import.
      - Reads `tickets/inbox` + `tickets/active`. This is not a new predicate: it is
        activity_monitor's ratified P1.a predicate with the persona substituted. Its
        P1.a poke (activity_monitor.p1a_poke_prompt, per recipient since T-7479) names
        the seat's queue dirs and its own targets — same dirs, same target-field match. That provenance is the point: the seat floor mirrors
        the ORG-011-ratified net rather than inventing a parallel notion of "has work".
        `active` is included precisely because the T-1926 failure is a seat PARKED
        mid-arc — a claimed-but-unfinished ticket is the signal, not just unstarted ones.
      - Mail is NOT counted: unread mailbox messages already have their own 5-min waker
        (pantheon-mailbox-wake@<agent>.timer). Counting it here would claim coverage this
        change did not add, and would double-drive a path that already works.

    Fail-SAFE (returns False) on any unreadable tree: an agent with no detectable queue
    keeps the ordinary backoff, which is the pre-T-1926 behaviour. A detector fault must
    never invent a queue and pin an idle agent at the floor forever, burning pool.
    """
    targets = cfg.get("ticket_targets") or frozenset()
    if not targets:
        return False
    root = Path(cfg["pantheon_config_path"]) / "tickets"
    try:
        for state_dir in ("inbox", "active"):
            d = root / state_dir
            if not d.is_dir():
                continue
            for path in d.glob("T-*.md"):
                try:
                    if _ticket_is_actionable(path, targets, root):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _ticket_is_actionable(path: Path, targets: frozenset, root: Path) -> bool:
    """True if this ticket is addressed to the agent AND startable now (T-1951).

    Mirrors inbox_consumer's gate semantics — THE SEMANTICS OF RECORD is
    inbox_consumer's eligibility classification (dependency_blocked +
    not_before_unmet); this is a deliberate minimal LOCAL line-parse of the two
    frontmatter gate fields, NOT an import of the consumer, because this module
    is kept import-light / yaml-free by design (see has_queued_work's docstring).
    The two implementations are pinned against each other by a cross-impl
    PARITY TEST (test_keep_going.py::GateParityWithInboxConsumer) so they cannot
    drift silently — the drift-guard is the test, not shared code (the
    import-light constraint rules out the shared-leaf shape used elsewhere).

    Gate semantics mirrored exactly, including edge behavior:
      - labels: a ticket labelled `interactive-required` is NOT actionable — the
        consumer buckets it as interactive_required and never auto-delivers it
        (inbox_consumer.list_eligible_tickets). Added T-2171: this arm was missing,
        so an agent could be pinned at the T-1926 floor by a queue the consumer
        refuses to dispatch — verbatim the harm this function exists to prevent,
        through the one bucket it did not cover. Latent when found, not active:
        every agent still had a non-interactive actionable ticket, so no floor was
        wrongly held; nearest to biting was orchestrator at 62 of 83.
      - depends_on: MET iff every dep's file exists in tickets/done/ (the
        consumer's _ticket_state_on_disk == "done" check, filesystem-only here).
      - not_before: unmet iff it parses (fromisoformat, Z→+00:00) AND is in the
        future; malformed/unparseable is FAIL-OPEN (counts as actionable), same
        as the consumer's documented malformed-treated-as-missing behavior.
    Gated tickets floor nothing: counting work the consumer itself refuses to
    dispatch pinned agents at the T-1926 floor burning pool for an empty queue.
    Fail-safe direction preserved: skipping too much → ordinary backoff
    (pre-T-1926 behavior); this only ever REMOVES reasons to floor.
    """
    from datetime import datetime, timezone  # stdlib; local to keep module import-light

    target_val: str | None = None
    not_before_val: str | None = None
    depends_raw: str | None = None
    labels_raw: str | None = None
    security_gate_val: str | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("target:"):
            target_val = line.split(":", 1)[1].strip()
        elif line.startswith("not_before:"):
            not_before_val = line.split(":", 1)[1].strip()
        elif line.startswith("depends_on:"):
            depends_raw = line.split(":", 1)[1].strip()
        elif line.startswith("labels:"):
            labels_raw = line.split(":", 1)[1].strip()
        elif line.startswith("security_gate:"):
            security_gate_val = line.split(":", 1)[1].strip()
        elif line.startswith("# "):
            break  # past the frontmatter block

    if target_val not in targets:
        return False

    # Checked before the other gates to mirror the consumer's own ordering. Split
    # on commas rather than substring-matching, so `interactive-required-followup`
    # is not mistaken for the label.
    if labels_raw:
        labels = {p.strip().strip("'\"") for p in labels_raw.strip("[]").split(",")}
        if "interactive-required" in labels:
            return False  # interactive_required

    # T-5678 / ORG-105 s4: awaiting HO's security-accept; the consumer will not dispatch it.
    if (security_gate_val or "").lower() == "pending":
        return False  # security_pending

    if depends_raw and depends_raw not in ("[]", ""):
        deps = [p.strip() for p in depends_raw.strip("[]").split(",") if p.strip()]
        for dep in deps:
            if not (root / "done" / f"{dep}.md").is_file():
                return False  # dependency_blocked

    if not_before_val:
        try:
            nb_dt = datetime.fromisoformat(not_before_val.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) < nb_dt:
                return False  # not_before_unmet
        except (ValueError, TypeError):
            pass  # malformed → fail-open, mirroring the consumer

    return True


def decide_nudge(state: dict, cur_work_ts: int | None, now_ts: int,
                 cap: int = BACKOFF_CAP_EXP,
                 floor_exp: int | None = None) -> tuple[bool, dict, str]:
    """Pure backoff decision: (should_nudge, new_state, reason).

    A nudge is DUE only after 2^min(consecutive_ineffective, cap) idle cycles
    since the last nudge (1, 2, 4, …, 2^cap). When due, the PRIOR nudge is judged:
    effective iff the work signal advanced since it (cur_work_ts > work_ts_at_last_nudge).
    Each ineffective nudge doubles the interval; an effective one resets it to 1.

    `floor_exp` (T-1926) clamps the WAIT while the agent has queued work: the exponent
    is capped at floor_exp, so the spacing cannot grow past 2^floor_exp cycles. None
    (the default) reproduces pre-T-1926 behaviour exactly — callers that do not opt in
    are bit-identical.

    Note what the floor does NOT touch: `consecutive_ineffective` still increments
    normally. The floor shortens the wait, it does not pretend the nudges are working.
    So if the queue later empties, the backoff resumes from the count it had actually
    reached rather than from zero — no free reset, no way to hold an agent at the base
    cadence by parking a ticket in its queue.

    SEMANTICS (T-1950): `consecutive_ineffective` counts nudge cycles that
    produced no ledger entry tagged with THIS agent's id — it is NOT an
    idleness or activity metric, and must not be consumed as one (dashboards,
    escalations, digests included). HO-lifted seat arcs and non-ledgered
    sub-arc work legitimately score "ineffective" while productive; the
    T-1926 floor above, not this counter, is what protects that case. See
    latest_work_ts's docstring for the full disposition.
    """
    consec = int(state.get("consecutive_ineffective", 0) or 0)
    cycles = int(state.get("cycles_since_nudge", 0) or 0) + 1
    last_nudge_ts = state.get("last_nudge_ts")
    eff_exp = min(max(consec, 0), cap)
    if floor_exp is not None:
        eff_exp = min(eff_exp, max(int(floor_exp), 0))
    threshold = 2 ** eff_exp
    if cycles < threshold:
        new = dict(state)
        new["cycles_since_nudge"] = cycles
        return (False, new, f"backed off ({cycles}/{threshold} idle cycles, consec_ineffective={consec})")
    if last_nudge_ts is None:
        new_consec, eff_note = 0, "first nudge"
    else:
        prev_work = state.get("work_ts_at_last_nudge")
        effective = cur_work_ts is not None and (prev_work is None or cur_work_ts > prev_work)
        if effective:
            new_consec, eff_note = 0, "prior nudge produced work → reset to base cadence"
        else:
            new_consec = consec + 1
            eff_note = f"prior nudge produced no work → backoff x{2 ** min(new_consec, cap)}"
    new = {
        "last_nudge_ts": now_ts,
        "work_ts_at_last_nudge": cur_work_ts,
        "consecutive_ineffective": new_consec,
        "cycles_since_nudge": 0,
    }
    return (True, new, f"nudge due ({eff_note})")


# ------------------------------------------------------------------------------- run
def is_usage_capped(cfg: dict, agent: str, now_ts: int,
                    do_read_records=None, do_find_jsonl=None) -> bool:
    """True iff the agent's live session is currently usage/capability-capped
    (T-2024). Reuses T-1980's detectors: detect_capability_cap (a recent run of
    assistant `isApiErrorMessage` spend/usage-limit records) OR
    detect_consent_fallback (the Fable weekly-credits model_consent_fallback
    system record). When either fires, keep-going must NOT nudge — a "please keep
    going" prompt into a hit cap only burns the remaining budget and can shove the
    agent deeper into the cap (the operator, TG 4174). T-1980 DETECTS the cap; this
    makes the injector RESPECT it.

    Reads the agent's newest session jsonl via context_fill_monitor's sudo-aware
    helpers (same-account → no sudo, cross-account → sudo -nu). FAIL-OPEN: any
    resolution/read/parse error returns False, so a detection miss degrades to the
    pre-T-2024 behavior (one possibly-wasted nudge), never a stalled heartbeat.
    do_read_records / do_find_jsonl are injection seams for testing."""
    find_jsonl = do_find_jsonl or _cfm.find_latest_jsonl
    read_records = do_read_records or _cfm.read_recent_records
    sudo_user = cfg["unix_user"]
    try:
        jsonl = find_jsonl(Path(cfg["projects_dir"]), sudo_user, agent)
        if jsonl is None:
            return False
        records = read_records(jsonl, sudo_user, agent)
        if not records:
            return False
        if _cfm.detect_capability_cap(records, now_ts) is not None:
            return True
        if _cfm.detect_consent_fallback(records) is not None:
            return True
        return False
    except Exception as exc:  # any surprise → fail open (nudge as before)
        print(f"[keep_going] {agent}: cap-check error {exc!r} — proceeding (fail open)",
              file=sys.stderr)
        return False


def cap_or_usage_gate(cfg: dict, agent: str, now_ts: int,
                      do_read_records=None, do_find_jsonl=None, do_fleet_gate=None):
    """The default `do_cap_check` seam (T-4510 extends T-2024's): False to nudge, truthy to skip.

    1. FLEET PRE-CAP GATE first (a cheap file read, no sudo): at/above the configured
       fraction (default 95%) of the fleet's SHARED weekly Max the periodic nudge is a
       make-work burn of the last slice, so skip until the reset. Returns the gate's
       GateDecision (truthy; carries .reason and .window_key) so run() can log it once per
       window rather than once per tick. Fails OPEN on every unknown (missing, unparseable,
       expired or unreadable reading, or any gate error) — i.e. falls through.
    2. Then T-2024's HIT-cap check, `is_usage_capped`, unchanged: returns True/False.

    do_fleet_gate is an injection seam for testing (called with now_ts)."""
    harness = active_harness(agent, cfg)
    # T-4889: Claude remains a shared pool; each Codex seat reads only the app-server
    # record for its own subscription/account. The injection seam keeps its one-arg
    # contract so fault tests and alternate policy probes stay cheap.
    gate = do_fleet_gate or (
        lambda instant: _fug.evaluate(
            instant, harness="codex" if harness == "codex" else "claude",
            seat=_appserver_seats.appserver_seat_for_account(
                REPO_ROOT, str(cfg["unix_user"])
            ) if harness == "codex" else None,
        )
    )
    try:
        decision = gate(now_ts)
    except Exception as exc:  # any surprise → fail open (fall through to the hit-cap check)
        print(f"[keep_going] {agent}: fleet-usage-gate error {exc!r} — proceeding (fail open)",
              file=sys.stderr)
        decision = None
    if decision is not None and decision.suppress:
        return decision
    if harness == "codex":
        # The legacy hit-cap detectors below consume Claude transcript/status
        # records. The Codex app-server percentage gate above is the only valid
        # subscription signal for a Codex runtime.
        return False
    return is_usage_capped(cfg, agent, now_ts, do_read_records, do_find_jsonl)


def _send_usage_trip_mail(sender: str, recipient: str, subject: str, body: str) -> None:
    """Internal mailbox delivery, split out as a hermetic test seam."""
    mailbox.send(MAILBOX_HUB / recipient, body, sender=sender, subject=subject)


def _notify_usage_trip(agent: str, decision) -> None:
    """Keep-going is a first-class consumer; it cannot rely on P1.a/P1.b also firing."""
    _fug.notify_usage_trip_once(
        agent, decision,
        lambda recipient, subject, body: _send_usage_trip_mail(
            agent, recipient, subject, body),
        log=lambda message: print(f"[keep_going] {agent}: {message}", file=sys.stderr),
    )


def _seat_hold(agent: str):
    """The EffectiveSeatState when `agent`'s intake is blocked, else None. keep_going runs
    under the seat's own manager (pantheon-keep-going@.service, %h) but effective_for is
    correct either way. Fail-open: any fault reads as 'not held' (logged)."""
    try:
        e = _seat_state.effective_for(agent)
    except Exception as exc:  # noqa: BLE001
        print(f"[keep_going] {agent}: seat-state reader fault (fail-open): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    if e.fault:
        print(f"[keep_going] {agent}: seat-state reader fault (fail-open): {e.fault}",
              file=sys.stderr)
    return e if e.intake_blocked else None


# T-5805 (a): the fresh-runtime fallback. Lever KEEP_GOING_FRESH_FALLBACK=0 restores the
# skip. FRESH_FALLBACK_MAX bounds nudges per runtime (cadence-fired-remediation-design:
# bounded attempts); the T-1500 ledger-work backoff alone is not an effectiveness signal
# for a seat that has produced no log at all.
FRESH_FALLBACK_ENV = "KEEP_GOING_FRESH_FALLBACK"
FRESH_FALLBACK_MAX = 2
#: Recovery C1 (T-5805): while the runtime controller is in one of these transition phases it
#: owns the pane (it is prompting a successor to read its handoff, T-6510 adopt /
#: _prompt_successor). No nudge of ANY kind goes in then.
TRANSITION_OWNS_PANE = frozenset({"preparing", "awaiting-successor-read"})


def fresh_fallback_enabled() -> bool:
    return os.environ.get(FRESH_FALLBACK_ENV, "1").strip() != "0"


#: Returned by _transition_phase when the record exists but cannot be read or parsed.
TRANSITION_FAULT = "<transition-record-fault>"


def _read_transition(agent: str, state_root: Path | None) -> tuple[str | None, str | None]:
    """(phase, transition_id) from the seat's transition.json. phase is None when the file
    is ABSENT, the phase string when it reads, TRANSITION_FAULT when it exists but is
    unreadable or corrupt (OSError incl. permission, bad JSON, non-object). The path comes
    from runtime_invocation_receipt._persona_state, the very function the controller's
    transition_state resolves through, and the read is direct: the controller's _read_json
    swallows every fault into {} (indistinguishable from absent) and importing the
    controller costs ~0.9 s a tick."""
    path = _rir._persona_state(agent, state_root) / "transition.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        return TRANSITION_FAULT, None
    try:
        data = json.loads(raw)
    except ValueError:
        return TRANSITION_FAULT, None
    if not isinstance(data, dict):
        return TRANSITION_FAULT, None
    phase, tid = data.get("phase"), data.get("transition_id")
    return (phase if isinstance(phase, str) else None), (str(tid) if tid is not None else None)


def _transition_phase(agent: str, *, state_root: Path | None = None) -> str | None:
    """The phase only (see _read_transition)."""
    return _read_transition(agent, state_root)[0]


def _transition_record(agent: str, *, state_root: Path | None = None) -> tuple[str | None, str | None]:
    """(phase, transition_id) for the C1 gate and its distinct skip line (Recovery D15)."""
    return _read_transition(agent, state_root)


def run(agent: str, *, prompt: str = DEFAULT_PROMPT,
        do_capture=capture_pane, do_inject=inject,
        do_work_ts=latest_work_ts, do_session_id=current_session_id,
        do_queued_work=has_queued_work,
        do_mailbox_send=send_mailbox, mailbox_inbox: Path | None = None,
        do_cap_check=cap_or_usage_gate,
        do_sleep=time.sleep,
        now_ts: int | None = None,
        adaptive: bool | None = None,
        do_seat_hold=None,
        do_idle_reading=None,
        do_transition=None,
        do_resubmit=None) -> int:
    cfg = AGENT_PANE.get(agent)
    if cfg is None:
        print(f"[keep_going] unknown agent {agent!r} (known: {list(AGENT_PANE)})", file=sys.stderr)
        return 64

    # ORG-106 L2 (T-5525): a seat whose intake is blocked (seat-state paused/sleep record,
    # maintenance, OOM hold) gets no nudge. First gate, before any pane capture, so a held
    # seat costs nothing. Fail-open inside _seat_hold.
    held = (do_seat_hold or _seat_hold)(agent)
    if held and getattr(held, "alertable", False) is True:
        # T-5868: a HALTED run_state pause is an incident, not a quiet authorised pause.
        # Intake stays blocked; activity_monitor owns the alert and its re-alerts (C3).
        print(f"[keep_going] {agent}: HALTED ({', '.join(held.sources)}) — INCIDENT, nudge "
              f"skipped; rollback: {held.rollback_cmd or '(see seat-state record)'} (T-5868)")
        return 0
    if held:
        print(f"[keep_going] {agent}: seat held ({', '.join(held.sources)}) — nudge skipped "
              f"(ORG-106 L2)")
        return 0

    source = idle_source()
    reading = None  # T-5793: the log reading (log mode only)
    fallback = False  # T-5805: fresh-runtime fallback candidate (log mode only)

    def deliver() -> bool:
        """Delivery-mode dispatch (T-1827 R1): the decision logic above is identical
        for every agent; only this final step is per-agent switchable. Fail-open to
        send-keys for any agent missing from DELIVERY_MODE."""
        if DELIVERY_MODE.get(agent, "send-keys") == "mailbox":
            return do_mailbox_send(agent, prompt, inbox=mailbox_inbox)
        if reading is not None:
            # T-5793: inject with the harness the log reading resolved (codex ->
            # the codex submit profile), the same one the pane gate was checked for.
            return do_inject(cfg["pane_target"], prompt, harness=reading.harness)
        if do_inject is inject:
            return do_inject(
                cfg["pane_target"], prompt,
                harness=active_harness(agent, cfg),
            )
        return do_inject(cfg["pane_target"], prompt)

    def landed_after_all() -> bool:
        """T-4432: a failed send-keys nudge on a pane that is now GENERATING is the
        idle->busy race (T-3554), not a failure. send_keys_submit reports 'submit
        unconfirmed (still pending)' because the composer holds the text while the
        turn starts. Measured on recovery 2026-09-30: the turn landed at 11:55:18.138,
        and the verifier gave up at 11:55:22. Generating on ANY sample means it
        landed. Idle, unknown or MODAL on every sample is still a failure: a modal
        right after a nudge is a real wedge, so this keys on generating, not on
        is_idle_at_prompt()==False. Mailbox delivery has no pane race."""
        if DELIVERY_MODE.get(agent, "send-keys") == "mailbox":
            return False
        for sample in range(RECHECK_SAMPLES):
            if sample:
                do_sleep(RECHECK_INTERVAL_SECS)
            now_pane = do_capture(cfg["pane_target"], cfg["unix_user"])
            if now_pane is not None and is_generating(now_pane):
                print(f"[keep_going] {agent}: submit unconfirmed but the pane is now GENERATING "
                      f"(idle->busy race, T-4432; re-check {sample + 1}/{RECHECK_SAMPLES}) — "
                      f"treating the nudge as landed", file=sys.stderr)
                return True
        return False

    if source == "log":
        # T-5793: idle comes from the harness's own session log; only IDLE nudges
        # (WORKING / BG_WAIT / UNKNOWN skip — UNKNOWN keeps the old None->skip fail-safe).
        reading = (do_idle_reading or idle_reading)(agent, cfg)
        _track_unknown_streak(agent, reading.verdict is _hi.Verdict.UNKNOWN)
        # T-5805 (a): UNKNOWN only because the restart kick never produced a log. The pane
        # gate below decides, exactly as pane mode would have. Adaptive mode only (the
        # per-runtime bound lives in the backoff state).
        fallback = (reading.verdict is _hi.Verdict.UNKNOWN and reading.fresh_no_log
                    and fresh_fallback_enabled() and (ADAPTIVE if adaptive is None else adaptive))
        if reading.verdict is not _hi.Verdict.IDLE and not fallback:
            print(f"[keep_going] {agent}: log says {reading.verdict.value} — skip "
                  f"({reading.reason}; harness={reading.harness} log={reading.log_path})")
            return 0
        # Recovery C1: before the pane is even captured. Applies to normal IDLE nudges too: the
        # controller owns the pane in these phases whatever the log says. Reader fault:
        # fail CLOSED for the fallback (an extra nudge), OPEN for IDLE (today's behaviour).
        fault, tid = None, None
        try:
            res = (do_transition or _transition_record)(agent)
            phase, tid = res if isinstance(res, tuple) else (res, None)
        except Exception as exc:  # noqa: BLE001
            phase, fault = None, f"{type(exc).__name__}: {exc}"
        if phase == TRANSITION_FAULT:
            phase, fault = None, "transition.json unreadable or corrupt"
        if fault and fallback:
            print(f"[keep_going] {agent}: transition reader fault — fresh-runtime fallback "
                  f"skipped (fail closed): {fault}")
            return 0
        if phase in TRANSITION_OWNS_PANE:
            # Distinct, greppable reason (Recovery D15): a seat silenced by a stuck record lines up
            # with alert_if_preparing_too_long / successor-ack-timeout.
            print(f"[keep_going] {agent}: skip:transition-owned phase={phase} "
                  f"transition_id={tid or '-'} (the controller owns the pane; T-5805 C1)")
            return 0
        # The screen is only the pre-inject safety gate (modal/dialog/busy check).
        pane = do_capture(cfg["pane_target"], cfg["unix_user"])
        if pane is None:
            print(f"[keep_going] {agent}: log says idle, pane uncapturable — skip (fail safe)",
                  file=sys.stderr)
            return 0
        safe, why = _hi.pane_inject_verdict(pane, reading.harness)
        _track_composer_starvation(agent, why, now_ts if now_ts is not None else int(time.time()))
        if not safe and why == "not_injectable":
            # T-7868: idle log + composer holding text (our swallowed nudge, or a draft).
            handled = _draft_recovery(
                agent, pane, prompt, reading.harness, cfg["pane_target"],
                now_ts if now_ts is not None else int(time.time()),
                do_resubmit or resubmit_draft)
            if handled:
                print(f"[keep_going] {agent}: log says {reading.verdict.value}, {handled}")
                return 0
        elif safe or why != "not_injectable":
            _draft_recovery_clear(agent)
        if not safe:
            print(f"[keep_going] {agent}: log says {reading.verdict.value}, pane not injectable "
                  f"[{why}] — skip (harness={reading.harness}; {reading.reason})")
            return 0
    else:
        pane = do_capture(cfg["pane_target"], cfg["unix_user"])
        if pane is None:
            print(f"[keep_going] {agent}: pane uncapturable — skip (fail safe)", file=sys.stderr)
            return 0  # not an error: a missed nudge is harmless
        idle = is_idle_at_prompt(pane)
        if idle is None:
            print(f"[keep_going] {agent}: idle state inconclusive — skip (fail safe)")
            return 0
        if idle is False:
            print(f"[keep_going] {agent}: busy or modal — skip (no nudge into active work)")
            return 0

    # T-2024: parked-at-idle is necessary but not sufficient — a usage/capability
    # cap can leave the pane LOOKING idle while every turn would just re-hit the
    # cap. Nudging then wastes the remaining budget and can push the agent deeper
    # in. Skip on cap (subtractive; fail-open, so a detection miss just nudges as
    # before). Placed before the backoff block so a capped skip does not consume
    # the adaptive-backoff budget.
    now_for_cap = now_ts if now_ts is not None else int(time.time())
    capped = do_cap_check(cfg, agent, now_for_cap)
    if capped:
        reason = getattr(capped, "reason", None)
        if isinstance(reason, str):
            # T-4510: the fleet pre-cap gate (a GateDecision), not a HIT cap. Logged ONCE per
            # window, not once per 15-min tick; nothing consumed, so nudging resumes at once
            # when the window rolls or usage falls.
            _notify_usage_trip(agent, capped)
            try:
                first = _fug.should_log_once(f"keep_going:{agent}", getattr(capped, "window_key", None))
            except Exception:  # noqa: BLE001 — best-effort marker (e.g. Path.home() RuntimeError):
                first = True   # log anyway; it must never fail the unit and fire its alert
            if first:
                print(f"[keep_going] {agent}: nudge suppressed by the fleet usage gate — {reason}; "
                      f"resumes automatically below the threshold or at the reset (T-4510)")
        else:
            print(f"[keep_going] {agent}: usage/capability cap detected — skip (no nudge into a hit cap)")
        return 0

    # Parked at the idle prompt → nudge CANDIDATE. Adaptive backoff gates whether
    # we actually nudge this cycle (legacy mode nudges every idle cycle).
    use_adaptive = ADAPTIVE if adaptive is None else adaptive
    if use_adaptive:
        # T-2583: the whole read-decide-deliver-write section is one critical
        # section per agent — held across deliver() and the final write_state,
        # not just the read/decide, or two concurrent invocations could both
        # decide should_nudge=True before either persists (a double-nudge).
        with _agent_lock(agent):
            sp = _state_path(agent)
            state = read_state(sp)
            # T-1500 (B): a restarted session voids the escalation measured against the
            # OLD session — reset to base cadence so a fresh parked agent is nudged fast.
            # T-5793: in log mode the reading names the live harness's session (a codex
            # rollout id on codex), so the reset fires on a codex restart too.
            cur_sid = reading.session_id if reading is not None else do_session_id(cfg)
            state, sess_reset = maybe_reset_for_new_session(state, cur_sid)
            fb_state = state.get("fresh_fallback") if isinstance(state.get("fresh_fallback"), dict) else {}
            fb_n = int(fb_state.get("n", 0) or 0) if fb_state.get("id") == cur_sid else 0
            if fallback and fb_n >= FRESH_FALLBACK_MAX:
                print(f"[keep_going] {agent}: fresh-runtime fallback bound reached ({fb_n} nudges, "
                      f"no log since the runtime start) — skip; the unknown-streak ERROR is the "
                      f"escalation (T-5805)")
                return 0
            cur_work = do_work_ts(cfg)
            now = now_ts if now_ts is not None else int(time.time())
            # T-1926: opt-in only. Agents without `queue_aware_backoff` pass floor_exp=None
            # and take the identical pre-T-1926 path, including skipping the queue scan.
            floor_exp = None
            if cfg.get("queue_aware_backoff") and do_queued_work(cfg):
                floor_exp = QUEUED_BACKOFF_FLOOR_EXP
            should, new_state, reason = decide_nudge(state, cur_work, now, floor_exp=floor_exp)
            if floor_exp is not None:
                reason += f" [queue non-empty — backoff floored at 2^{floor_exp} cycles]"
            new_state["session_id"] = state.get("session_id")
            if fallback:
                reason += " [fresh-runtime fallback: no post-start log, pane gate decided]"
                new_state["fresh_fallback"] = {"id": cur_sid, "n": fb_n}
            if sess_reset:
                reason += " [new session — backoff reset]"
            if not should:
                write_state(sp, new_state)
                print(f"[keep_going] {agent}: parked but {reason} — skip")
                return 0
            if deliver():
                if fallback:
                    new_state["fresh_fallback"] = {"id": cur_sid, "n": fb_n + 1}
                write_state(sp, new_state)
                print(f"[keep_going] {agent}: parked at idle prompt — nudged ({reason})")
                return 0
            # Delivery failed: do NOT persist new_state so the backoff isn't consumed by
            # a failed send — retry next cycle. That holds on the landed-after-all path
            # too (T-4432): a stale backoff only costs one extra nudge later.
            if landed_after_all():
                return 0
            print(f"[keep_going] {agent}: nudge delivery failed", file=sys.stderr)
            return 8

    # Legacy (KEEP_GOING_ADAPTIVE=0): nudge every idle cycle.
    if deliver():
        print(f"[keep_going] {agent}: parked at idle prompt — nudged to keep going (legacy)")
        return 0
    if landed_after_all():
        return 0
    print(f"[keep_going] {agent}: nudge delivery failed", file=sys.stderr)
    return 8


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Nudge a parked agent to keep going (idle-gated, adaptive backoff).")
    ap.add_argument("--agent", required=True, choices=sorted(AGENT_PANE))
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    args = ap.parse_args(argv)
    return run(args.agent, prompt=args.prompt)


if __name__ == "__main__":
    raise SystemExit(main())
