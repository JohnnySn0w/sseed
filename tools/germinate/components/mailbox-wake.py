"""mailbox-wake component planner (ORG-080 §2; T-6743): the SEAT half of the mailbox lifecycle.

``mailbox`` is system-scope only and stays so: its hub-owner leg provisions maildirs and ACLs. The
sole-wake unit (``mailbox.wake-unit-install``) is the seat account's own act (it runs in that
account's ``systemctl --user`` manager), so it is planned here, in scope ``seat-<account>``, and
served by the seat's own backend (never the hub owner's: the engine takes one backend per run, one
uid per backend, and no backend changes identity). A seat-scope ``mailbox`` was rejected because the
executor resolves a seat dependent (harness-manager) onto the dependency's seat scope whenever the
dependency declares one (``Engine._dependency_scope``).

The planner reads only the seat-side observation (``request["observed"]["mailbox-organ"]``): the
manifest context (persona -> account, wake class), the maildir presence attestation, the unit's own
state and the engine-installed targets. It runs no tool, git or filesystem call.

* ``plan_install`` / ``plan_configure`` (identical, drift-based): for the ONE persona bound to the
  scope's account, plan one ``mailbox.wake-unit-install`` op unless its managed unit is already
  enabled. Refuses when the persona is not a sole-wake persona, when the hub maildir is not
  provisioned yet (hub leg first: "hub maildir not provisioned"), or when a foreign wake unit file is
  in place (never overwritten).
* ``plan_remove``: one gated ``mailbox.wake-unit-retire`` for that persona's managed unit (enabled or
  not: a managed-but-disabled unit is retired, never stranded); nothing otherwise. Never a maildir, the hub or another seat's unit.
* ``update`` and ``repair`` are not declared.
"""

from __future__ import annotations

import re

HANDLER = "mailbox-organ"
INSTALL_KIND = "mailbox.wake-unit-install"
RETIRE_KIND = "mailbox.wake-unit-retire"
RETIRE_GATE = "mailbox-retire"
SEAT_PREFIX = "seat-"
#: A persona or account name: no separators, spaces, leading dash or uppercase; the unit name and every
#: target derive from it, so a hostile name never reaches an op.
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,30}")


class PlanRefused(RuntimeError):
    """The observed seat-side mailbox state cannot be planned for."""


def _observed(request):
    observed = (request.get("observed") or {}).get(HANDLER)
    if not isinstance(observed, dict):
        raise PlanRefused(f"request carries no {HANDLER} observation")
    return observed


def _bound(request):
    """(observation, persona, entry, account): the one persona bound to this scope's account."""

    scope = request.get("scope")
    if not isinstance(scope, str) or not scope.startswith(SEAT_PREFIX) or len(scope) == len(SEAT_PREFIX):
        raise PlanRefused(f"mailbox-wake plans only in a seat-<account> scope, not {scope!r}")
    account = scope[len(SEAT_PREFIX):]
    if not NAME_RE.fullmatch(account):
        raise PlanRefused(f"scope account {account!r} is not a plain account name")
    obs = _observed(request)
    context = obs.get("context")
    personas = context.get("personas") if isinstance(context, dict) else None
    if not isinstance(personas, dict):
        raise PlanRefused("observation has no manifest persona bindings")
    matches = sorted(p for p, entry in personas.items() if isinstance(entry, dict) and entry.get("account") == account)
    if len(matches) != 1:
        raise PlanRefused(f"account {account!r} is bound to {len(matches)} personas; exactly one is required")
    persona = matches[0]
    if not isinstance(persona, str) or not NAME_RE.fullmatch(persona):
        raise PlanRefused(f"persona {persona!r} is not a plain persona name")
    return obs, persona, personas[persona], account


def _unit(obs, persona):
    unit = (obs.get("units") or {}).get(persona) if isinstance(obs.get("units"), dict) else None
    if unit is None:
        return {"file": False, "managed": False, "enabled": False}
    if not isinstance(unit, dict):
        raise PlanRefused(f"{persona}: unit entry is not an object ({type(unit).__name__})")
    return unit


def _op(op_id, kind, persona, account, precondition, desired, inverse, provenance, gate=None):
    op = {
        "operation_id": op_id[:64],
        "layer": 1,
        "kind": kind,
        "target": f"wake-unit:{persona}",
        "precondition": precondition,
        "desired": desired,
        "inverse": inverse,
        "privilege": "seat",
        "owner": account,
        "provenance": dict(provenance, planner="tools.mailbox_onboard (wrapped, unchanged)"),
        "crash_contract": "write-ahead-inverse-durable",
        "side_effect_free": False,
    }
    if gate is not None:
        op["gate"] = gate
    return op


def _plan_wake(request):
    obs, persona, entry, account = _bound(request)
    if entry.get("wake") != "sole":
        raise PlanRefused(f"{persona} is not a sole-wake persona (wake={entry.get('wake')!r}); no wake unit to install")
    maildir = (obs.get("maildirs") or {}).get(persona) if isinstance(obs.get("maildirs"), dict) else None
    if not (isinstance(maildir, dict) and maildir.get("present") is True):
        raise PlanRefused(f"hub maildir not provisioned for {persona}: run the hub-owner leg (mailbox) first, then re-plan")
    unit = _unit(obs, persona)
    if unit.get("file") and not unit.get("managed"):
        raise PlanRefused(f"{persona}: a foreign wake unit file is in place; never overwritten")
    if unit.get("enabled") is True and unit.get("managed") is True:
        return []
    return [_op(
        f"wake-unit-{persona}", INSTALL_KIND, persona, account,
        {"enabled": "false"}, {"persona": persona, "enabled": "true"}, {"enabled": "false"},
        {"legacy_leg": "provision unit leg (as the persona's account)"},
    )]


def plan_install(request):
    return _plan_wake(request)


def plan_configure(request):
    return _plan_wake(request)


def plan_remove(request):
    obs, persona, entry, account = _bound(request)
    unit = _unit(obs, persona)
    # Keyed on `managed` alone: a managed-but-disabled unit (a kill between the disable and the durable save, or an
    # out-of-band disable) is still this seat's attestation to retire; planning nothing would strand it.
    if entry.get("wake") == "sole" and unit.get("managed") is True:
        return [_op(
            f"wake-retire-{persona}", RETIRE_KIND, persona, account,
            {"enabled": "true"}, {"persona": persona, "enabled": "false"}, {"enabled": "true"},
            {"legacy_leg": "teardown unit leg (as the persona's account)"}, gate=RETIRE_GATE,
        )]
    return []
