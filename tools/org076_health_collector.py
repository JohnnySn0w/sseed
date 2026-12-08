"""ORG-076 health-collector detector (T-5979, RFC-004 section 5.5 mapping, sections 6.11-6.14).

Serves ORG-076 (fleet health-and-repair loop) and ORG-080 (the apex controller): every component the
health collector subscribes to gets a real alert route. The collector (``tools/health_collector.py``)
publishes ONE enum-only aggregate, ``/run/pantheon-health/fleet-health.json``; this module maps each of its
entries to an episode-store verdict (RFC-004 5.5) and feeds ``episode_store.observe`` from INSIDE the recovery
store runner (``org076_store_runner.run_cycle``): no new unit, timer, sudoers rule, group or drop-dir write.
The runner already runs as the collector's account and owns the single episode store.

DARK BY DEFAULT. The detector does nothing unless ``PANTHEON_ORG076_HEALTH_COLLECTOR_DETECTOR`` is exactly
"1" (read at call time, from the runner's environment): no aggregate read, no observe, no runner-state key.
The runner fast-forwards its clone every cycle, so merged code is live on the next cycle; the switch is what
keeps it inert until Recovery's supervised first fire (a drop-in on the installed runner unit).

One detector instance per component: ``detector = "org076-health-collector"``, domain
``org076-health-collector:<component_id>``; plus ONE source domain ``org076-health-collector-source`` for
"the collector itself is unavailable" (6.14). Fault ids are ``<cid>:<reason>:<digest>`` (RFC 5.5; a null
digest is the literal token ``unbound``), ``session-bus-down:<persona>`` (6.13), ``<cid>:collector-read-<reach>``,
``<cid>:status-unreadable`` and ``collector-unavailable``.

VERDICT TABLE (``classify``; the order of evaluation IS the precedence):
  1. reach ok and ``reasons`` carries an ``owner-mismatch:*`` key -> Broken(owner-mismatch). Beats a held seat,
     a ``suppressed`` status and everything below (a security signal is never muted).
  2. persona seat is HELD (aggregate ``seat_state.state == deep-sleep``, or the seat-state record says
     ``remediation_vetoed`` and not ``alertable``/halted) -> SUPPRESSED (logged, no observe). A halted seat is
     an incident and is never suppressed. The record reader fails open: a broken reader never silences a page.
  3. component in HC-8 ``expected_unreachable`` (parsed from ``health-collector.invariants.yaml``) and reach
     != ok -> EXPECTED_UNREACHABLE (logged, no observe). An unreadable YAML yields an EMPTY set (fail closed:
     everything unreachable alerts) and a runner partial-failure error.
  4. persona controller, reach ``unreachable``, and ``user@<uid>.service`` ActiveState PROVEN not active
     (inactive/failed/deactivating) -> Broken(``session-bus-down:<persona>``). ``unreachable`` alone is not
     proof (timeouts, sudo failures), so an independent systemctl read gates it; a failed or ambiguous query
     falls through to row 5.
  5. other reach != ok -> Unknown(``<cid>:collector-read-<reach>``).
  6. reach ok, ``current_status`` unreadable -> Unknown(``<cid>:status-unreadable``).
  7. ``suppressed`` -> SUPPRESSED (logged).
  8. ``not_configured`` with ``health_leg == absent`` (the collector synthesized it; the emitter measured
     nothing) -> NOT_MEASURED (counted and surfaced in the runner's cycle line, never observed), EXCEPT
     (T-7578) when the domain's pending run / active episodes are ALL reachability faults (rows 4/5): reach
     ok then feeds Healthy, so isolated restart blips cannot accumulate across days into an open or reopen. This keys ONLY
     on ``health_leg``: the moment an emitter reports (leg ``present``) row 12 applies, no code change.
  9. ``ready`` -> Healthy.   10. ``degraded`` -> Broken(``<cid>:degraded:<digest>``).
 11. ``unhealthy`` -> Broken(``<cid>:<first sorted reason key | unhealthy>:<digest>``).
 12. ``not_configured`` (leg present) -> Broken(``<cid>:not_configured:<digest>``).
HC-8 + owner-mismatch is UNREACHABLE: the collector's ``_entry()`` leaves ``reasons`` empty when reachability
!= ok, and row 1 requires reach ok, so a forged tag on an unreadable entry never takes row 1 (pinned in tests).

COLLECTOR UNAVAILABLE (6.14, 6.12). Freshness is ``health_collector_check.check(path, 180, now)``, the ONE
staleness rule (HC-5..HC-7 and the T-5978 witness use it). Anything but ``fresh`` (missing, stale, malformed,
unreadable, future-dated): ``verdicts()`` reports Unknown(``<cid>:collector-unavailable``) for every enrolled
component (nothing is ever Healthy); the FEED puts ONE Unknown(``collector-unavailable``) into the source
domain (one episode, not one per component) and gives component domains NO sample, so their close counters
cannot advance on unobserved state. A fresh aggregate feeds the source Healthy. Each domain's sample key is
``hc:<collected_at>``: the same aggregate seen by two cycles counts once. The detector is stateless over
complete aggregates (6.11): a collector restart is a gap then a fresh full aggregate, no spurious episode.

Enrollment: runner state key ``health_collector`` = {component_id: spec info}. A component absent from a FRESH
aggregate is de-enrolled and its active episodes closed with reason ``component-unsubscribed``. A domain slug
over 64 characters or colliding with another's is REFUSED and paged once, never truncated.

Evidence is a fixed-key enum block (component_id, status, reachability, health_leg, reasons keys,
collected_at, collector_mode [, user_manager]); ``seat_state.reason`` (operator free text) is NEVER copied.

Uninstall leg (ORG-068 Remove): unset ``PANTHEON_ORG076_HEALTH_COLLECTOR_DETECTOR`` on the runner unit, run
``org076_store_runner.py --forget-health-collector`` (closes every domain, drops enrollment), delete this
module, its tests and ``tools/fixtures/org076_health_collector/``, drop the call from ``run_cycle``, and remove
``<state_dir>/episode-store/org076-health-collector-*.json`` (+ ``.lock``).

Tests: python3 -m pytest tools/test_org076_health_collector.py tools/test_org076_store_runner.py
"""
from __future__ import annotations

import dataclasses
import functools
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping, Protocol

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import episode_store as es  # noqa: E402
from tools import health_collector_check as hcc  # noqa: E402
from tools import org076_health_action as oha  # noqa: E402
from tools import org076_mail_delivery as omd  # noqa: E402
from tools import org076_sample_freshness as osf  # noqa: E402
from tools import repair_evidence  # noqa: E402

DETECTOR = "org076-health-collector"
DOMAIN_PREFIX = "org076-health-collector"
SOURCE_DOMAIN = "org076-health-collector-source"
SUBSYSTEM = "health-collector"
ENV_SWITCH = "PANTHEON_ORG076_HEALTH_COLLECTOR_DETECTOR"
STATE_KEY = "health_collector"
STALE_SECS = hcc.DEFAULT_MAX_AGE_SECS
INVARIANTS_REL = ("tools", "germinate", "components", "health-collector.invariants.yaml")
HC8_ID = "HC8-reachability"
SLUG_LIMIT = 64                  # episode_store.store_path truncates the domain slug here
FAULT_SOURCE = "collector-unavailable"
# The collector's closed vocabularies (health_collector.py); a test pins these equal.
STATUSES = frozenset({"ready", "degraded", "unhealthy", "not_configured", "suppressed"})
REACHABILITY = frozenset({"ok", "unreachable", "denied", "no_service"})
HEALTH_LEGS = frozenset({"present", "absent", "unreachable"})
_UNIT_STATES = frozenset({"active", "inactive", "failed", "activating", "deactivating", "reloading",
                          "maintenance", "refreshing"})
_BUS_DEAD = frozenset({"inactive", "failed", "deactivating"})
_CID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_PERSONA_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_MAX_REASONS = 16
_COUNT_KEYS = ("healthy", "broken", "unknown", "suppressed", "not_measured", "expected_unreachable")


def _log(msg: str) -> None:
    print(f"[org076_health_collector] {msg}", file=sys.stderr)


def enabled(env: "Mapping[str, str]") -> bool:
    """The dark switch: exactly "1" (no truthy aliases)."""
    return env.get(ENV_SWITCH) == "1"


# --------------------------------------------------------------------------- #
# Ports
# --------------------------------------------------------------------------- #
class UserManagerPort(Protocol):
    def active_state(self, uid: int) -> "str | None": ...


Runner = Callable[[list], "tuple[int, str, str]"]


def _subprocess_runner(argv: list) -> "tuple[int, str, str]":
    r = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    return r.returncode, r.stdout, r.stderr


class SystemctlUserManager:
    """``systemctl show -p ActiveState --value user@<uid>.service`` (a system-bus read, no privilege).
    Any failure reads None ("cannot tell"); a caller only ever acts on a PROVEN dead state."""

    def __init__(self, runner: Runner = _subprocess_runner):
        self._run = runner

    def active_state(self, uid: int) -> "str | None":
        try:
            rc, out, _err = self._run(["systemctl", "show", "-p", "ActiveState", "--value", f"user@{int(uid)}.service"])
        except Exception:  # noqa: BLE001 -- timeout / spawn failure: unknown, never "dead"
            return None
        state = (out or "").strip()
        return state if rc == 0 and state in _UNIT_STATES else None


@dataclasses.dataclass
class Ctx:
    expected: dict                       # component_id -> ticket (HC-8 expected_unreachable)
    seat_reader: Callable                # persona -> seat_state.EffectiveSeatState | None (fail-open)
    user_manager: UserManagerPort
    uid_of: Callable                     # account -> uid | None
    collected_at: int = 0                # of the aggregate being judged (evidence only)
    mode: str = "poll"


@dataclasses.dataclass
class Settings:
    """Runner seam (``Config.health_collector``). Every field None => the production default."""
    env: "Mapping[str, str] | None" = None
    aggregate_path: "str | None" = None
    user_manager: "UserManagerPort | None" = None
    seat_reader: "Callable | None" = None
    uid_of: "Callable | None" = None


def load_expected_unreachable(repo) -> "tuple[dict, str | None]":
    """HC-8's ``expected_unreachable`` as {component_id: ticket}, from the clone's invariants YAML (the single
    source). Unreadable/absent/malformed => ({}, reason): the caller treats the empty set as fail-closed."""
    path = Path(repo).joinpath(*INVARIANTS_REL)
    try:
        import yaml
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        items = [i for i in (doc or {}).get("invariants") or [] if isinstance(i, dict) and i.get("id") == HC8_ID]
        rows = items[0].get("expected_unreachable") if items else None
        if not isinstance(rows, list):
            return {}, f"{path.name}: no {HC8_ID} expected_unreachable list"
        out = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("component_id"), str):
                return {}, f"{path.name}: malformed expected_unreachable row"
            out[row["component_id"]] = str(row.get("ticket") or "")
        return out, None
    except Exception as exc:  # noqa: BLE001 -- OSError, YAMLError, ImportError, odd shapes
        return {}, f"cannot load {path.name}: {type(exc).__name__}"


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Outcome:
    cid: str
    kind: str                            # healthy|broken|unknown|suppressed|not_measured|expected_unreachable
    verdict: object = None               # es.Healthy | es.Broken | es.Unknown | None (nothing observed)
    note: str = ""
    info: "dict | None" = None           # enrollment record (spec inputs)


def _enum(value, allowed) -> str:
    return value if isinstance(value, str) and value in allowed else "none"


def _reason_keys(entry: dict) -> list:
    rs = entry.get("reasons")
    if not isinstance(rs, list):
        return []
    return sorted({r for r in rs if isinstance(r, str) and _KEY_RE.match(r)})[:_MAX_REASONS]


def _evidence(entry: dict, c: Ctx, extra: "list | None" = None) -> str:
    lines = [f"component_id: {entry['component_id']}",
             f"status: {_enum(entry.get('current_status'), STATUSES)}",
             f"reachability: {_enum(entry.get('reachability'), REACHABILITY)}",
             f"health_leg: {_enum(entry.get('health_leg'), HEALTH_LEGS)}",
             f"reasons: {','.join(_reason_keys(entry)) or '-'}",
             f"collected_at: {int(c.collected_at)}",
             f"collector_mode: {_enum(c.mode, hcc.MODES)}", *(extra or [])]
    return "\n".join(lines) + "\n"


def _info(entry: dict) -> dict:
    persona = entry.get("persona") if isinstance(entry.get("persona"), str) else None
    seat = omd.seat_for(persona) if persona and entry.get("kind") == "persona_controller" else None
    ref_id, digest = entry.get("invariant_list_id"), entry.get("invariant_list_digest")
    return {"kind": entry.get("kind") if entry.get("kind") in ("persona_controller", "host_service") else "host_service",
            "persona": persona, "harness": seat[0] if seat else "claude",
            "invariant_list_id": ref_id if isinstance(ref_id, str) and ref_id else None,
            "invariant_list_digest": digest if isinstance(digest, str) and digest else None}


def _seat_held(entry: dict, persona: "str | None", c: Ctx) -> bool:
    if not persona or entry.get("kind") != "persona_controller":
        return False
    ss = entry.get("seat_state")
    if isinstance(ss, dict) and ss.get("state") == "deep-sleep":
        return True
    try:
        eff = c.seat_reader(persona)
    except Exception:  # noqa: BLE001 -- fail open (ORG-106 L4b): a broken reader never silences a page
        return False
    return bool(eff is not None and eff.remediation_vetoed and not eff.alertable)


def _bus_dead(entry: dict, persona: str, c: Ctx) -> "str | None":
    """The user manager's proven-dead ActiveState, else None (cannot tell / alive)."""
    try:
        account = entry.get("account")
        uid = c.uid_of(account) if isinstance(account, str) else None
        state = c.user_manager.active_state(uid) if uid is not None else None
    except Exception:  # noqa: BLE001
        return None
    return state if state in _BUS_DEAD else None


def classify(entry: dict, c: Ctx) -> Outcome:
    """One aggregate entry -> Outcome (module docstring: the verdict table). Never raises on odd values."""
    cid = entry["component_id"]
    info = _info(entry)
    persona = info["persona"] if info["persona"] and _PERSONA_RE.match(info["persona"]) else None
    tok = info["invariant_list_digest"] or "unbound"
    reach = entry.get("reachability")
    ok = reach == "ok"
    status = entry.get("current_status") if entry.get("current_status") in STATUSES else None
    reasons = _reason_keys(entry)

    def out(kind, verdict=None, note=""):
        return Outcome(cid, kind, verdict, note, info)

    if ok and any(r.startswith("owner-mismatch:") for r in reasons):                              # 1
        return out("broken", es.Broken(f"{cid}:owner-mismatch:{tok}", _evidence(entry, c)))
    if _seat_held(entry, persona, c):                                                              # 2
        return out("suppressed", note="held seat (deep-sleep / maintenance)")
    if cid in c.expected and not ok:                                                               # 3
        return out("expected_unreachable", note=f"expected-unreachable:{c.expected[cid]}")
    if not ok:
        if entry.get("kind") == "persona_controller" and reach == "unreachable" and persona:      # 4
            dead = _bus_dead(entry, persona, c)
            if dead:
                return out("broken", es.Broken(f"session-bus-down:{persona}",
                                               _evidence(entry, c, [f"user_manager: {dead}"])))
        why = reach if reach in REACHABILITY else "unreachable"                                    # 5
        return out("unknown", es.Unknown(f"{cid}:collector-read-{why}", _evidence(entry, c)))
    if status is None:                                                                             # 6
        return out("unknown", es.Unknown(f"{cid}:status-unreadable", _evidence(entry, c)))
    if status == "suppressed":                                                                     # 7
        return out("suppressed", note="status suppressed")
    if status == "not_configured" and entry.get("health_leg") == "absent":                         # 8
        return out("not_measured", note="not_configured, health leg absent (emitter measured nothing)")
    if status == "ready":                                                                          # 9
        return out("healthy", es.Healthy())
    if status == "degraded":                                                                       # 10
        fault = f"{cid}:degraded:{tok}"
    elif status == "unhealthy":                                                                    # 11
        fault = f"{cid}:{reasons[0] if reasons else 'unhealthy'}:{tok}"
    else:                                                                                          # 12
        fault = f"{cid}:not_configured:{tok}"
    return out("broken", es.Broken(fault, _evidence(entry, c)))


# --------------------------------------------------------------------------- #
# Snapshot (aggregate -> outcomes)
# --------------------------------------------------------------------------- #
@dataclasses.dataclass
class Snapshot:
    status: str                          # fresh | stale | missing | unreadable | malformed
    outcomes: dict                       # component_id -> Outcome
    collected_at: "int | None" = None
    invalid: int = 0                     # entries with no usable component_id (never fed)
    doc: "dict | None" = None            # the fresh document, else None (= collector unavailable)


def _unavailable(cid: str, res: dict) -> Outcome:
    ev = (f"collector_status: {res['status']}\nage_secs: {res.get('age_secs')}\n"
          f"max_age_secs: {res.get('max_age_secs')}\n")
    return Outcome(cid, "unknown", es.Unknown(f"{cid}:collector-unavailable", ev), f"collector {res['status']}")


def verdicts(path, now: float, c: Ctx, enrolled=()) -> Snapshot:
    """Judge the aggregate at ``path``. FRESH: one Outcome per entry. Anything else (the ONE staleness rule,
    ``health_collector_check``): Unknown(``<cid>:collector-unavailable``) for every ENROLLED component."""
    res = hcc.check(str(path), STALE_SECS, now)
    doc = None
    if res["status"] == "fresh":
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
            res = hcc.check_doc(doc, STALE_SECS, now, str(path))   # re-judge the bytes actually parsed
        except (OSError, ValueError, RecursionError):
            res = {"status": "unreadable", "age_secs": None, "max_age_secs": STALE_SECS}
        if res["status"] != "fresh":
            doc = None
    if doc is None:
        return Snapshot(res["status"], {cid: _unavailable(cid, res) for cid in sorted(enrolled)})
    cc = dataclasses.replace(c, collected_at=doc["collected_at"], mode=doc["collector"]["mode"])
    outcomes, invalid = {}, 0
    for e in doc["entries"]:
        cid = e.get("component_id")
        if not (isinstance(cid, str) and _CID_RE.match(cid)) or cid in outcomes:
            invalid += 1
            continue
        outcomes[cid] = classify(e, cc)
    return Snapshot("fresh", outcomes, doc["collected_at"], invalid, doc)


# --------------------------------------------------------------------------- #
# Specs, enrollment, feed
# --------------------------------------------------------------------------- #
def domain_key(cid: str) -> str:
    return f"{DOMAIN_PREFIX}:{cid}"


def spec_for(cid: str, info: dict, account: str) -> "es.DetectorSpec":
    """``account`` is the account the detector runs under (the runner's), for the evidence redactor."""
    return es.DetectorSpec(
        detector=DETECTOR, domain_key=domain_key(cid), subsystem=SUBSYSTEM, requester="recovery",
        harness=info.get("harness") or "claude", account=account, candidates=repair_evidence.REPAIR_CANDIDATES,
        redactor=repair_evidence.make_default_redactor(account), action=functools.partial(oha.action_for, cid),
        invariant_list_id=info.get("invariant_list_id"), invariant_list_digest=info.get("invariant_list_digest"))


def source_spec(account: str) -> "es.DetectorSpec":
    return es.DetectorSpec(
        detector=DETECTOR, domain_key=SOURCE_DOMAIN, subsystem=SUBSYSTEM, requester="recovery", harness="claude",
        account=account, candidates=repair_evidence.REPAIR_CANDIDATES,
        redactor=repair_evidence.make_default_redactor(account), action=functools.partial(oha.action_for, oha.SOURCE_CID))


def enrolled_specs(state: dict, me: str) -> list:
    """Specs of every enrolled component (+ the source domain once any cycle has run): reconcile + sweeps."""
    if STATE_KEY not in state:
        return []
    out = [source_spec(me)]
    entries = state.get(STATE_KEY)
    if not isinstance(entries, dict):  # a hand-corrupted state key must not crash the runner (recovery D15 nit)
        entries = {}
    for cid, info in sorted(entries.items()):
        if isinstance(info, dict):
            out.append(spec_for(cid, info, me))
    return out


def _slug_problem(domain: str, claimed: dict) -> "str | None":
    slug = es._slug(domain, 10_000)           # the UNTRUNCATED slug
    if len(slug) > SLUG_LIMIT:
        return f"store slug is {len(slug)} chars (> {SLUG_LIMIT}); episode_store would truncate it"
    if claimed.get(slug, domain) != domain:
        return f"store slug {slug!r} collides with domain {claimed[slug]!r}"
    claimed[slug] = domain
    return None


def _reach_fault(cid: str, fault_id: object) -> bool:
    """T-7578: a reachability fault of component ``cid`` (rows 4/5): ``<cid>:collector-read-*`` or
    ``session-bus-down:*``. Not ``status-unreadable`` (row 6, reach ok) and no status fault."""
    return isinstance(fault_id, str) and (fault_id.startswith(f"{cid}:collector-read-")
                                          or fault_id.startswith("session-bus-down:"))


def _only_reach_faults(cid: str, state_dir) -> bool:
    """T-7578: True when the domain has a pending run or an active episode, and EVERY one is a reachability
    fault. Read-only (episode_store.load_domain); any read error is False (no healthy is fed: fail safe)."""
    try:
        doc = es.load_domain(domain_key(cid), state_dir)
    except Exception:  # noqa: BLE001
        return False
    ids = [r.get("fault_id") for r in (doc.get("runs") or {}).values() if isinstance(r, dict)]
    ids += [ep.get("fault_id") for ep in (doc.get("episodes") or {}).values()
            if isinstance(ep, dict) and ep.get("state") != es.RESOLVED]
    return bool(ids) and all(_reach_fault(cid, f) for f in ids)


def feed(state: dict, *, path, now_epoch: float, ctx: Ctx, ports: "es.Ports", state_dir, runner_account: str,
         page_once: "Callable | None" = None, errors: "list | None" = None, log: Callable = _log) -> dict:
    """One runner cycle's worth of observes. Mutates ``state`` (enrollment); the caller saves it. Returns the
    counts dict the runner surfaces in its cycle line."""
    enrolled = state.setdefault(STATE_KEY, {})
    snap = verdicts(path, now_epoch, ctx, enrolled)
    counts = {"fed": 0, **{k: 0 for k in _COUNT_KEYS}, "deduped": 0, "refused": 0, "unsubscribed": 0,
              "reach_cleared": 0, "source": snap.status}
    errs = errors if errors is not None else []

    def observe(spec, verdict, key=None):
        try:
            return es.observe(spec, verdict, ports=ports, state_dir=state_dir, sample_key=key)
        except Exception as exc:  # noqa: BLE001 -- per-domain: one bad store never stops the rest
            errs.append(f"health-collector {spec.domain_key}: {type(exc).__name__}: {exc}")
            return None

    src = source_spec(runner_account)
    if snap.doc is None:                                    # 6.14: one source episode, components frozen
        log(f"collector unavailable ({snap.status}): feeding Unknown to the source domain only")
        observe(src, es.Unknown(FAULT_SOURCE, f"collector_status: {snap.status}\n"))
        return counts
    key = f"hc:{snap.collected_at}"
    observe(src, es.Healthy(), key)
    if snap.invalid and page_once:
        counts["refused"] += snap.invalid
        page_once("hc-invalid-entry", "ORG-076 health-collector: aggregate entry refused",
                  f"{snap.invalid} entr(y/ies) with no usable component_id were not fed")
    claimed = {es._slug(SOURCE_DOMAIN, 10_000): SOURCE_DOMAIN}
    for cid, o in sorted(snap.outcomes.items()):
        problem = _slug_problem(domain_key(cid), claimed)
        if problem:
            counts["refused"] += 1
            log(f"REFUSED {cid}: {problem}")
            if page_once:
                page_once(f"hc-slug:{cid}", "ORG-076 health-collector: component refused",
                          f"{cid}: {problem}. Not fed; never truncated.")
            continue
        counts[o.kind] += 1
        if o.kind == "not_measured" and _only_reach_faults(cid, state_dir):
            # T-7578: reach ok IS a measurement of the only faults this domain can hold while its status is
            # unmeasured. Without it, isolated no_service blips (a controller's normal session-end restart)
            # accumulated across days into an open (n) and a stale-watch reopen chain (nh_run), because no
            # healthy sample ever reset either counter. Fed ONLY when every pending run / active episode is
            # a reachability fault, so an unmeasured sample can never close a status (degraded/unhealthy) one.
            enrolled[cid] = o.info
            observe(spec_for(cid, o.info, runner_account), es.Healthy(), key)
            counts["reach_cleared"] += 1
            counts["fed"] += 1
            continue
        if o.verdict is None:
            log(f"{o.kind} {cid}: {o.note}")
            continue
        enrolled[cid] = o.info
        res = observe(spec_for(cid, o.info, runner_account), o.verdict, key)
        counts["fed"] += 1
        if res is not None and res.status == "deduped":
            counts["deduped"] += 1
    for cid in sorted(set(enrolled) - set(snap.outcomes)):  # left the subscription set
        try:
            es.close_domain_episodes(domain_key(cid), "component-unsubscribed", ports=ports, state_dir=state_dir)
        except Exception as exc:  # noqa: BLE001 -- keep the enrollment so the next cycle retries
            errs.append(f"health-collector unsubscribe {cid}: {type(exc).__name__}: {exc}")
            continue
        del enrolled[cid]
        counts["unsubscribed"] += 1
    return counts


def cycle(state: dict, settings: Settings, *, repo, ports: "es.Ports", state_dir, now_epoch: float,
          runner_account: str, page_once: "Callable | None" = None, errors: "list | None" = None) -> "dict | None":
    """The runner's single call. None when the dark switch is off: nothing read, observed or stored."""
    import os
    if not enabled(os.environ if settings.env is None else settings.env):
        return None
    expected, err = load_expected_unreachable(repo)
    if err and errors is not None:
        errors.append(f"health-collector expected_unreachable: {err}")
    seat_reader = settings.seat_reader
    if seat_reader is None:
        from tools import seat_state
        seat_reader = seat_state.safe_effective_for
    c = Ctx(expected=expected, seat_reader=seat_reader,
            user_manager=settings.user_manager or SystemctlUserManager(), uid_of=settings.uid_of or osf.resolve_uid)
    return feed(state, path=settings.aggregate_path or hcc.DEFAULT_PATH, now_epoch=now_epoch, ctx=c, ports=ports,
                state_dir=state_dir, runner_account=runner_account, page_once=page_once, errors=errors)


def forget(state: dict, *, ports: "es.Ports", state_dir, reason: str = "health-collector-forgotten",
           log: Callable = _log) -> "tuple[list, list]":
    """Remove leg: close every health-collector domain (enrolled, the source, and any on disk), drop the
    enrollment. Returns (closed episode ids, domains that could not be closed)."""
    domains = {SOURCE_DOMAIN, *(domain_key(c) for c in state.get(STATE_KEY) or {})}
    store = es.resolve_state_dir(state_dir) / "episode-store"
    for p in sorted(store.glob(f"{DOMAIN_PREFIX}-*.json")) if store.is_dir() else []:
        try:
            dk = json.loads(p.read_text(encoding="utf-8")).get("domain_key")
        except (OSError, ValueError):
            continue
        if isinstance(dk, str) and (dk == SOURCE_DOMAIN or dk.startswith(DOMAIN_PREFIX + ":")):
            domains.add(dk)
    state.pop(STATE_KEY, None)
    closed, failed = [], []
    for dom in sorted(domains):
        try:
            closed += es.close_domain_episodes(dom, reason, ports=ports, state_dir=state_dir)
        except es.StoreCorruptionError as exc:
            failed.append(dom)
            log(f"cannot close {dom}: {exc}")
    return closed, failed
