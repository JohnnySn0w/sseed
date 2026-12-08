"""T-6167 PR-2: the coverage tripwire for harness-manager's install leg.

Every op kind the persona installer can plan has a live-seat handler, the engine's
kind map, the installer's ``OperationKind`` literal and the live handlers agree
exactly, and the read-only (``none``) pin equals the registry's ``none`` set. A new
installer kind (or a re-privileged one) fails here until a handler and a reviewed
pin change land together. Read-only: it plans, it never actuates.
"""

from __future__ import annotations

import typing
from pathlib import Path

import pytest

from tools import persona_installer as PI
from tools.germinate.engine.components import load_repo_op_registry
from tools.germinate.seat_backend import install_handlers as IH
from tools.germinate.seat_backend.backend import READ_ONLY_NONE_KINDS

from tools.germinate.components.tests import test_harness_manager_install as HMI

REPO_ROOT = Path(__file__).resolve().parents[4]
REV = HMI.REV

#: operator actions are NOT ops: the engine ignores them and the operator performs them.
#: Pinned so a new action category is a reviewed addition (credential actions are per reference).
PINNED_OPERATOR_ACTIONS = {
    "operator.host-identity", "operator.user-systemd", "operator.mailbox-acl",
    # T-7654 (B7): typed human gates (tools/seat_human_gates.py), plan metadata only.
    "operator.claude-login", "operator.codex-device-auth", "operator.telegram-pairing",
}
PINNED_OPERATOR_ACTION_PREFIX = "operator.credential."


def _plans():
    manifest = HMI._manifest()
    installer = PI.PersonaInstaller()
    return [installer.plan(manifest, persona, source_revision=REV) for persona in HMI.PERSONAS]


def _live_kinds():
    return IH.SEAT_INSTALL_KINDS | READ_ONLY_NONE_KINDS


def test_every_persona_plan_kind_has_a_live_handler():
    plans = _plans()
    assert len(plans) == 9  # T-7517: + herald
    planned = {op.kind for plan in plans for op in plan.operations}
    assert planned, "no ops planned"
    assert planned <= _live_kinds(), sorted(planned - _live_kinds())
    ro, seat = IH.ReadOnlyInstallHandler.kinds, IH.MutatingInstallHandler.kinds
    assert not (ro & seat) and (ro | seat) == _live_kinds()


def test_kind_sets_are_equal():
    literal = set(typing.get_args(PI.OperationKind))
    engine_map = set(HMI.HM._INSTALL_KIND_MAP)
    assert literal == engine_map == set(_live_kinds())
    # T-7650: +8 seat bootstrap kinds (37 -> 45; seat kinds 25 -> 33); T-7651: +1 settings-merge (46 / 34); S2: +1 hook-install (47 / 35)
    assert len(literal) == 47 and len(READ_ONLY_NONE_KINDS) == 12 and len(IH.SEAT_INSTALL_KINDS) == 35


def test_read_only_pin_equals_registry_none_set():
    registry = load_repo_op_registry(REPO_ROOT)
    none_kinds = {k for k, e in registry.entries.items() if e.privilege == "none"}
    assert none_kinds == set(READ_ONLY_NONE_KINDS)
    seat_kinds = {k for k, e in registry.entries.items() if e.privilege == "seat"}
    assert set(IH.SEAT_INSTALL_KINDS) <= seat_kinds


def test_read_only_pin_is_the_exact_literal_twelve():
    assert READ_ONLY_NONE_KINDS == frozenset({
        "brief-check", "claude-mcp-server-check", "codex-standing-instructions-override-check",
        "codex-standing-instructions-source-check", "codex-standing-instructions-target-check",
        "codex-telegram-disabled-first", "harness-check", "identity-check", "manager-check",
        "policy-check", "source-check", "timer-enablement-absence-check",
    })


def test_operator_action_pending_allowlist_is_pinned():
    seen = {action.action_id for plan in _plans() for action in plan.operator_actions}
    exact = {a for a in seen if not a.startswith(PINNED_OPERATOR_ACTION_PREFIX)}
    assert exact == PINNED_OPERATOR_ACTIONS
    assert any(a.startswith(PINNED_OPERATOR_ACTION_PREFIX) for a in seen)


def test_human_gate_actions_follow_the_declaration_and_are_structurally_ordered():
    """T-7654: gates come from the seat's declared runtimes/channels; claude-login sorts at a
    lower layer than telegram-pairing (order is structural, not reason text); no new kind."""
    by_persona = {plan.persona: {a.action_id: a for a in plan.operator_actions} for plan in _plans()}
    herald = by_persona["herald"]
    assert {"operator.claude-login", "operator.codex-device-auth", "operator.telegram-pairing"} <= set(herald)
    assert herald["operator.claude-login"].layer < herald["operator.telegram-pairing"].layer
    # a codex-only seat has a device-auth gate and no claude login or telegram pairing
    assert "operator.claude-login" not in by_persona["codex"]
    assert "operator.telegram-pairing" not in by_persona["codex"]
    for actions in by_persona.values():
        for action in actions.values():
            if action.action_id.startswith("operator.") and action.action_id in PINNED_OPERATOR_ACTIONS:
                assert action.required_capability


def test_op_privileges_map_to_pinned_sets():
    for kind, (engine_kind, privilege, _crash) in HMI.HM._INSTALL_KIND_MAP.items():
        assert engine_kind == kind
        assert (privilege == "none") == (kind in READ_ONLY_NONE_KINDS)
        assert (privilege == "seat") == (kind in IH.SEAT_INSTALL_KINDS)
    registry = load_repo_op_registry(REPO_ROOT)
    for kind in _live_kinds():
        assert registry.get(kind).privilege == HMI.HM._INSTALL_KIND_MAP[kind][1]


@pytest.mark.parametrize("persona", HMI.PERSONAS)
def test_every_planned_target_is_inside_the_manifest_derived_roots(persona):
    """The bridge pins roots from the manifest; the real plans must satisfy them lexically, so
    no kind's installer path reaches outside the seat home / mailbox hub / chronicle export."""

    manifest = HMI._manifest()
    plan = PI.PersonaInstaller().plan(manifest, persona, source_revision=REV)
    roots = PI._derive_allowed_roots(manifest, plan.account, Path("/")).split(",")
    # T-6810: the fleet-usage top level is reachable only through the manifest-derived exact pin
    pins = PI._manifest_pinned_entries(manifest, Path("/"))
    assert PI._target_path_violations(plan.operations, roots, pins) == []
    assert {op.provenance.get("install_root") for op in plan.operations} == {"/"}
