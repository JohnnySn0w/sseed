"""mailbox component planner (ORG-080 §2; T-5092, germination tranche GG).

An ADAPTER over tools/mailbox_onboard.py, which it does not change. The planner
reads only the executor-side observation (``request["observed"]["mailbox-organ"]``),
which carries mailbox_onboard ``verify()``'s own report; the planner runs no
tool, git or filesystem call (the planner guard refuses subprocess).

Observe-and-attest install (T-5947, the brownfield dependency path): an organ
that is already running (set up by mailbox_onboard, not by the engine) gets a
SATISFIED engine install record from ONE ``mailbox.adopt-attest`` op whose
``desired`` is the legacy verify's evidence (rc, report digest, facts digest),
so the approved plan digest binds the evidence and the op receipt records it.

``plan_install``, over the observed legacy evidence:

* hub substrate absent (group, hub-owner, hub root: host-substrate's ORG-082
  families) -> REFUSE, naming the supervised path. The engine never installs
  the legacy organ's root half through this leg.
* attested before: healthy and unchanged -> ``[]`` (closes SATISFIED);
  healthy but drifted -> re-plan the attest op with the new digests;
  UNHEALTHY -> REFUSE, never re-attested (converge first: the configure leg or
  the supervised tool).
* not attested, healthy: every present item engine-installed -> ``[]``;
  otherwise one attest op (adopting the legacy items).
* not attested, unhealthy: provisionable gaps only (a persona maildir: the
  tool's hub ``provision`` leg; a sole-wake unit gap is the seat leg's, the
  mailbox-wake component, T-6743) on a GREENFIELD organ
  (no legacy item present) -> provision ops; gaps beside legacy items (a
  partial legacy organ) -> REFUSE "configure first, then install", so one
  install run never closes SATISFIED over a half-legacy organ with no
  attestation (review F2); any other failed check (group membership, a
  foreign unit) -> REFUSE, naming the supervised path.
* a present ordinary owned maildir whose ACL is short or overbroad -> one
  closed ``mailbox.maildir-acl-converge`` op per persona.  Its desired state
  is derived only from the observed current group members; its bounded full
  three-path restore snapshot and digest are carried in the declared inverse.
* a present maildir whose mode is not mailbox_onboard's MAILBOX_DIR_MODE
  (02770) -> REFUSE attest and re-attest (review F1): ``verify_persona`` checks
  ``is_dir`` only, so a 0700 maildir the mailbox group cannot deliver into
  would otherwise attest healthy. The repair is the supervised tool's
  ``provision`` (or a chmod by the hub-owner); verify flags it as drift.

Dependency satisfaction is decided from run history, not from the live host: it
binds to the newest SATISFIED install run, the dependency's current contract
digest when one is pinned (a recorded plan with no readable digest does not
satisfy), no later remove that is not ROLLED_BACK, and no later install left
unfinished (``executor._dependency_standing`` over ``select_install_standing``,
T-5954). An attestation is a point-in-time record, so dependency standing does
not see drift after it; ``verify`` reports it (the attest op's postcondition
re-check), and a re-planned install re-attests healthy drift.
"""

from __future__ import annotations

import hashlib
import json

HANDLER = "mailbox-organ"
ATTEST_TARGET = "attestation:mailbox"
SUPERVISED = "the supervised legacy path, tools/mailbox_onboard.py (hub-setup / provision --execute, then verify)"
EVIDENCE_KEYS = ("verify_rc", "report_sha256", "facts_sha256", "hub", "group", "hub_owner", "personas")
MODE_REPAIR_KIND = "mailbox.maildir-mode-repair"
ACL_CONVERGE_KIND = "mailbox.maildir-acl-converge"
HUB_UPDATE_KIND = "mailbox.hub-update"
HUB_UPDATE_GATE = "mailbox-hub-update"
ACL_SNAPSHOT_MAX_BYTES = 256 * 1024


class PlanRefused(RuntimeError):
    """The observed mailbox organ cannot be planned for."""


def _evidence(obs, keys=EVIDENCE_KEYS):
    """The observed evidence for ``keys``, or PlanRefused: a backend may supply only part of it (T-6763)."""

    evidence = obs.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    missing = sorted(k for k in keys if k not in evidence)
    if missing:
        raise PlanRefused(
            f"mailbox evidence is incomplete: missing {', '.join(missing)}; present {', '.join(sorted(evidence)) or 'none'}"
        )
    return {k: evidence[k] for k in keys}


def _observed(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict) or "verify" not in observed:
        raise PlanRefused(f"request carries no {HANDLER} observation")
    return observed


def _require_substrate(obs):
    missing = sorted(k for k, ok in obs["substrate"].items() if not ok)
    if missing:
        raise PlanRefused(
            f"no healthy legacy mailbox: the hub substrate is absent ({', '.join(missing)}); it is host-substrate's "
            f"(ORG-082 families), never installed through this leg; supervised path: host-substrate install, or {SUPERVISED}"
        )


def _rows(report):
    """Walk a verify report once: (row, None) for a structurally valid row, (None, problem) for a malformed row or report."""

    if not isinstance(report, list):
        yield None, "malformed verify report: not a list"
        return
    for index, check in enumerate(report):
        # T-6092: a malformed row is an explicit hard failure (mirrors mailbox_handlers._partition/_failed), never a crash.
        if not isinstance(check, dict):
            yield None, f"malformed verify report row #{index}: not an object ({type(check).__name__})"
        elif not all(isinstance(check.get(k), str) and check.get(k) for k in ("persona", "name")):
            yield None, f"malformed verify report row #{index}: persona/name missing or not a non-empty string ({check!r})"
        else:
            yield check, None


def _is_junk(entry):
    """A truthy entry that is not an object (falsy means absent)."""

    return bool(entry) and not isinstance(entry, dict)


def _classify(obs):
    """mailbox_onboard verify's failed checks: (maildir gaps, wake-unit gaps, hard failures)."""

    personas = (obs.get("context") or {}).get("personas")
    personas = personas if isinstance(personas, dict) else {}
    units_obs = obs.get("units")
    units_obs = units_obs if isinstance(units_obs, dict) else {}
    maildirs, units, hard = set(), set(), []
    report = (obs.get("verify") or {}).get("report")
    for check, problem in _rows(report):
        if problem:
            hard.append(problem)
            continue
        name, persona = check["name"], check["persona"]
        ok = check.get("ok")
        if ok is True:
            continue
        if not isinstance(ok, bool):
            hard.append(f"{persona} {name}: ok is not a bool ({ok!r})")
        elif name.startswith("hub."):
            maildirs.add(persona)
        elif name == "maildir_acl":
            # T-6091: a closed typed operation owns this drift; _acl_personas
            # also catches healthy-but-overbroad ACLs that M3 alone permits.
            continue
        elif name == "wake_timer.enabled" and _is_junk(personas.get(persona)):
            hard.append(f"{persona}: persona entry is not an object ({type(personas.get(persona)).__name__})")
        elif name == "wake_timer.enabled" and (personas.get(persona) or {}).get("wake") == "sole":
            unit = units_obs.get(persona) or {}
            if not isinstance(unit, dict):
                hard.append(f"{persona}: unit entry is not an object ({type(unit).__name__})")
            elif unit.get("file") and not unit.get("managed"):
                hard.append(f"{persona}: a foreign wake unit file is in place")
            else:
                units.add(persona)
        else:
            hard.append(f"{persona} {name}: {check.get('detail', '')}")
    return sorted(maildirs), sorted(units), hard


def _acl_personas(obs):
    failed = {
        row["persona"] for row, problem in _rows((obs.get("verify") or {}).get("report"))
        if problem is None and row["name"] == "maildir_acl" and row.get("ok") is not True
    }
    for persona, entry in (obs.get("maildirs") or {}).items():
        if isinstance(entry, dict) and entry.get("present") is True and entry.get("acl_exact") is False:
            failed.add(persona)
    return sorted(failed)


def _acl_entries(members, owner):
    named = [member for member in members if member != owner]
    entries = ["user::rwx", *(f"user:{member}:rwx" for member in named),
               "group::---", "mask::rwx", "other::---",
               "default:user::rwx", *(f"default:user:{member}:rwx" for member in named),
               "default:group::---", "default:mask::rwx", "default:other::---"]
    return ",".join(entries)


def _acl_digest(snapshot):
    return "sha256:" + hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def _acl_ops(obs, personas):
    if not personas:
        return []
    ctx = obs.get("context") or {}
    bindings = ctx.get("personas")
    maildirs = obs.get("maildirs")
    members = obs.get("members")
    if not isinstance(bindings, dict) or not isinstance(maildirs, dict):
        raise PlanRefused("mailbox ACL convergence refuses malformed persona or maildir observations")
    if (not isinstance(members, list) or not members
            or any(not isinstance(member, str) or not member for member in members)
            or members != sorted(set(members))):
        raise PlanRefused("mailbox ACL convergence refuses missing, malformed or duplicate group members")
    owner = ctx.get("hub_owner")
    if not isinstance(owner, str) or not owner:
        raise PlanRefused("mailbox ACL convergence refuses a missing hub owner")
    ops = []
    for persona in personas:
        if persona not in bindings:
            raise PlanRefused(f"mailbox ACL convergence refuses unowned persona {persona!r}")
        entry = maildirs.get(persona)
        if not isinstance(entry, dict):
            raise PlanRefused(f"mailbox ACL convergence refuses missing or malformed {persona} maildir observation")
        if entry.get("present") is not True or entry.get("kind") != "directory" or entry.get("owned") is not True:
            raise PlanRefused(f"mailbox ACL convergence refuses absent, hostile or unowned {persona} maildir")
        digest = entry.get("acl_sha256")
        snapshot = entry.get("acl_snapshot")
        if (not isinstance(digest, str) or not digest.startswith("sha256:") or len(digest) != 71
                or any(char not in "0123456789abcdef" for char in digest[7:])):
            raise PlanRefused(f"mailbox ACL convergence refuses {persona} without an exact ACL digest")
        if (not isinstance(snapshot, str) or not snapshot
                or len(snapshot.encode("utf-8")) > ACL_SNAPSHOT_MAX_BYTES
                or _acl_digest(snapshot) != digest):
            raise PlanRefused(f"mailbox ACL convergence refuses {persona} without its exact ACL snapshot")
        ops.append(_op(
            f"maildir-acl-{persona}", ACL_CONVERGE_KIND, f"maildir-acl:{persona}", owner,
            {"present": "true", "kind": "directory", "owned": "true", "acl_sha256": digest},
            {"persona": persona, "members": json.dumps(members, separators=(",", ":")),
             "entries": _acl_entries(members, owner)},
            {"acl_sha256": digest, "acl_snapshot": snapshot},
            dict(_provenance(obs), legacy_leg="typed closed maildir ACL convergence"),
        ))
    return ops


def _op(op_id, kind, target, owner, precondition, desired, inverse, provenance, gate=None):
    op = {
        "operation_id": op_id[:64],
        "layer": 1,
        "kind": kind,
        "target": target,
        "precondition": precondition,
        "desired": desired,
        "inverse": inverse,
        "privilege": "seat",
        "owner": owner,
        "provenance": dict(provenance, planner="tools.mailbox_onboard.verify (wrapped, unchanged)"),
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }
    if gate is not None:
        op["gate"] = gate
    return op


def _provenance(obs):
    return {"verify_rc": str(obs["verify"]["rc"]), "verify_report_sha256": _evidence(obs, ("report_sha256",))["report_sha256"]}


def _provision_ops(obs, maildirs, units):
    ctx = obs["context"]
    ops = []
    for persona in maildirs:
        ops.append(_op(
            f"maildir-{persona}", "mailbox.maildir-provision", f"maildir:{persona}", ctx["hub_owner"],
            {"present": "false"}, {"persona": persona, "mode": ctx["maildir_mode"]}, {"present": "false"},
            dict(_provenance(obs), legacy_leg="provision hub leg (as the hub-owner)"),
        ))
    for persona in units:
        ops.append(_op(
            f"wake-unit-{persona}", "mailbox.wake-unit-install", f"wake-unit:{persona}", ctx["personas"][persona]["account"],
            {"enabled": "false"}, {"persona": persona, "enabled": "true"}, {"enabled": "false"},
            dict(_provenance(obs), legacy_leg="provision unit leg (as the persona's account)"),
        ))
    return ops


def _require_maildir_modes(obs):
    """Review F1: attest only maildirs at mailbox_onboard's own mode (02770)."""

    context, maildirs = obs.get("context"), obs.get("maildirs")
    want = context.get("maildir_mode") if isinstance(context, dict) else None
    if not isinstance(want, str) or not want:
        raise PlanRefused("maildir-mode-degraded: observation has no exact mailbox mode contract")
    if not isinstance(maildirs, dict):
        raise PlanRefused("maildir-mode-degraded: maildir observations are malformed")
    if any(not isinstance(md, dict) for md in maildirs.values()):
        raise PlanRefused("maildir-mode-degraded: a maildir observation is not an object")
    wrong = sorted(f"{p} {md.get('mode')}" for p, md in maildirs.items() if md.get("present") and md.get("mode") != want)
    if wrong:
        raise PlanRefused(
            f"maildir-mode-degraded: {', '.join(wrong)} (mailbox_onboard requires {want}; the mailbox group cannot "
            f"deliver otherwise); never attested; repair: restore mode {want} as the hub-owner ({SUPERVISED}), then re-plan"
        )


def _legacy_present(obs):
    """Present maildirs / enabled sole-path units the engine did not install."""

    installed = set(obs["installed"])
    present = {f"maildir:{p}" for p, md in obs["maildirs"].items() if md.get("present")}
    present |= {f"wake-unit:{p}" for p, u in obs["units"].items() if u.get("enabled") and obs["context"]["personas"].get(p, {}).get("wake") == "sole"}
    return sorted(present - installed)


def _attest_op(obs):
    _require_maildir_modes(obs)
    evidence = _evidence(obs)
    prior = obs["attestation"]
    return _op(
        "adopt-attest-mailbox", "mailbox.adopt-attest", ATTEST_TARGET, obs["context"]["hub_owner"],
        {"attested_report_sha256": (prior or {}).get("report_sha256", "none")}, evidence,
        {"attested_report_sha256": (prior or {}).get("report_sha256", "none")},
        dict(_provenance(obs), basis="observed-legacy", re_attest="true" if prior else "false"),
    )


def _engine_owned(obs):
    """Every present maildir and enabled sole-path unit was installed by the engine."""

    installed = set(obs["installed"])
    present = {f"maildir:{p}" for p, md in obs["maildirs"].items() if md.get("present")}
    present |= {f"wake-unit:{p}" for p, u in obs["units"].items() if u.get("enabled") and obs["context"]["personas"].get(p, {}).get("wake") == "sole"}
    return present <= installed


def plan_install(request):
    obs = _observed(request)
    _require_substrate(obs)
    healthy = obs["verify"]["rc"] == 0
    attested = obs["attestation"]
    maildirs, _seat_units, hard = _classify(obs)
    units = []  # T-6743: the sole-wake unit is the seat account's act (mailbox-wake, seat scope), never this hub leg's
    acl_ops = _acl_ops(obs, _acl_personas(obs))
    if attested is not None:
        if hard or maildirs or units:
            failed = [problem or f"{c['persona']} {c['name']}" for c, problem in _rows(obs["verify"]["report"]) if problem or c.get("ok") is not True]
            raise PlanRefused(
                f"the attested mailbox is UNHEALTHY now ({'; '.join(failed)}); unhealthy evidence is never re-attested: "
                f"converge it first (the configure leg, or {SUPERVISED}), then re-plan"
            )
        # Mode is a hard delivery-safety gate for every install/re-attest path,
        # including when concurrent ACL drift would otherwise produce a typed op.
        _require_maildir_modes(obs)
        if acl_ops:
            return acl_ops
        if not healthy:
            raise PlanRefused(
                f"the attested mailbox is UNHEALTHY now; unhealthy evidence is never re-attested: "
                f"converge it first (the configure leg, or {SUPERVISED}), then re-plan"
            )
        evidence = _evidence(obs)
        if all(attested.get(k) == evidence[k] for k in EVIDENCE_KEYS):
            return []
        return [_attest_op(obs)]
    if hard:
        raise PlanRefused(f"no healthy legacy mailbox install: {'; '.join(hard)}; supervised path: {SUPERVISED}")
    _require_maildir_modes(obs)
    if healthy:
        if acl_ops:
            return acl_ops
        return [] if _engine_owned(obs) else [_attest_op(obs)]
    if acl_ops and not (maildirs or units):
        return acl_ops
    legacy = _legacy_present(obs)
    if legacy:
        gaps = [f"maildir:{p}" for p in maildirs] + [f"wake-unit:{p}" for p in units]
        raise PlanRefused(
            f"partial legacy mailbox: legacy items {', '.join(legacy)} beside gaps ({', '.join(gaps)}); "
            "configure first (it provisions the gaps), then install (it attests the whole organ)"
        )
    return _provision_ops(obs, maildirs, units)


def plan_configure(request):
    """Converge provisionable drift (a new persona's maildir) and maildir ACLs. A sole-path wake unit gap is the seat
    account's act (mailbox-wake, seat scope, T-6743) and is not planned here."""

    obs = _observed(request)
    _require_substrate(obs)
    maildirs, _seat_units, hard = _classify(obs)  # T-6743: unit gaps belong to mailbox-wake (seat scope)
    if hard:
        raise PlanRefused(f"mailbox drift the engine does not converge: {'; '.join(hard)}; supervised path: {SUPERVISED}")
    return _provision_ops(obs, maildirs, []) + _acl_ops(obs, _acl_personas(obs))


def plan_repair(request):
    """Repair only the two owned maildir states this component can prove.

    An absent persona directory reuses the legacy provision operation.  A
    present ordinary owned directory at the wrong mode gets a separate typed
    operation carrying the exact prior mode.  ACL convergence is deliberately
    not claimed here: mailbox_onboard's provision path does not provide it.
    """

    obs = _observed(request)
    _require_substrate(obs)
    ctx = obs.get("context") or {}
    personas = ctx.get("personas")
    maildirs = obs.get("maildirs")
    if not isinstance(personas, dict) or not personas or not isinstance(maildirs, dict):
        raise PlanRefused("mailbox repair refuses malformed persona or maildir observations")
    unknown = sorted(persona for persona in maildirs if persona not in personas)
    if unknown:
        raise PlanRefused(f"mailbox repair refuses unowned persona observations: {', '.join(unknown)}")

    mode_ops, missing = [], []
    want = ctx.get("maildir_mode")
    if not isinstance(want, str) or not want:
        raise PlanRefused("mailbox repair refuses a missing maildir mode contract")
    for persona in sorted(personas):
        if persona not in maildirs or not isinstance(maildirs[persona], dict):
            raise PlanRefused(f"mailbox repair refuses missing or malformed {persona} maildir observation")
        entry = maildirs[persona]
        present = entry.get("present")
        if not isinstance(present, bool):
            raise PlanRefused(f"mailbox repair refuses {persona} maildir without an exact present fact")
        if present is False:
            if entry.get("kind") != "absent":
                raise PlanRefused(f"mailbox repair refuses malformed absent {persona} maildir observation")
            missing.append(persona)
            continue
        if entry.get("owned") is not True:
            raise PlanRefused(f"mailbox repair refuses unowned {persona} maildir")
        if entry.get("kind") != "directory":
            raise PlanRefused(f"mailbox repair refuses hostile {persona} maildir kind {entry.get('kind')!r}")
        prior = entry.get("mode")
        if not isinstance(prior, str) or not prior or any(char not in "01234567" for char in prior):
            raise PlanRefused(f"mailbox repair refuses {persona} maildir without an exact mode")
        if prior != want:
            mode_ops.append(_op(
                f"maildir-mode-{persona}", MODE_REPAIR_KIND, f"maildir:{persona}", ctx["hub_owner"],
                {"present": "true", "kind": "directory", "owned": "true", "mode": prior},
                {"persona": persona, "mode": want}, {"mode": prior},
                dict(_provenance(obs), legacy_leg="typed top-level maildir mode repair"),
            ))
    provision_ops = _provision_ops(obs, missing, [])
    for op in provision_ops:
        op["precondition"] = {"present": "false", "kind": "absent"}
    return mode_ops + provision_ops


def plan_update(request):
    """Move the simulated active hub identity to the manifest-bound target.

    The executor-side handler supplies both the active identity and a digest
    of the complete projected after-state.  Planning is allowed only from a
    healthy, current attestation; the single gated operation therefore binds
    the maildir/ACL preimage and the replacement attestation as one rollback-
    backed transition.  No production handler selects this operation.
    """

    obs = _observed(request)
    _require_substrate(obs)
    current = obs.get("context")
    desired = obs.get("desired_hub")
    if not isinstance(current, dict) or not isinstance(desired, dict):
        raise PlanRefused("mailbox hub update refuses missing active or manifest-bound hub identity")
    fields = ("hub", "hub_owner")
    if any(not isinstance(row.get(key), str) or not row.get(key) for row in (current, desired) for key in fields):
        raise PlanRefused("mailbox hub update refuses malformed active or manifest-bound hub identity")
    if current["hub"] == desired["hub"] and current["hub_owner"] == desired["hub_owner"]:
        return []
    if obs.get("verify", {}).get("rc") != 0:
        raise PlanRefused("mailbox hub update needs a healthy current organ; converge it before update")
    attested = obs.get("attestation")
    if not isinstance(attested, dict):
        raise PlanRefused("mailbox hub update needs an attested current organ; run install first")
    evidence = _evidence(obs)
    if any(attested.get(key) != evidence[key] for key in EVIDENCE_KEYS):
        raise PlanRefused("mailbox hub update refuses drift from the current attestation; converge and re-attest first")
    projection = obs.get("hub_update")
    if not isinstance(projection, dict):
        raise PlanRefused("mailbox hub update has no executor projection")
    current_sha = projection.get("current_state_sha256")
    projected_sha = projection.get("projected_state_sha256")
    if any(
        not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value)
        for value in (current_sha, projected_sha)
    ):
        raise PlanRefused("mailbox hub update refuses malformed executor projection digests")
    provenance = dict(
        _provenance(obs),
        legacy_leg="typed simulated hub move/rename",
        source_rev_from=str(request.get("source_rev_from") or "none"),
        source_rev_to=str(request.get("source_rev_to") or "none"),
    )
    return [_op(
        "hub-update", HUB_UPDATE_KIND, "hub:mailbox", current["hub_owner"],
        {
            "hub": current["hub"], "hub_owner": current["hub_owner"],
            "verify_rc": "0", "state_sha256": current_sha,
        },
        {
            "hub": desired["hub"], "hub_owner": desired["hub_owner"],
            "state_sha256": projected_sha,
        },
        {
            "hub": current["hub"], "hub_owner": current["hub_owner"],
            "state_sha256": current_sha,
        },
        provenance,
        gate=HUB_UPDATE_GATE,
    )]


def plan_remove(request):
    """Retire the engine's attestation only. A seat's sole-path wake unit is mailbox-wake's to retire (T-6743); never
    a maildir or the hub (ORG-052 gate 34; mailbox_onboard teardown's purge stays an opt-in operator act)."""

    obs = _observed(request)
    ctx = obs["context"]
    ops = []  # T-6743: a seat's wake unit is retired only by mailbox-wake (seat scope), never by this hub leg
    if obs["attestation"] is not None:
        ops.append(_op(
            "attest-retire-mailbox", "mailbox.attest-retire", ATTEST_TARGET, ctx["hub_owner"],
            {"attested_report_sha256": obs["attestation"].get("report_sha256", "none")}, {"attested": "false"},
            {"attested_report_sha256": obs["attestation"].get("report_sha256", "none")},
            {"basis": "engine attestation record only"}, gate="mailbox-retire",
        ))
    return ops
