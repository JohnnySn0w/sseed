#!/usr/bin/env python3
"""T-5449: the seat-local ``apply`` / ``rollback`` verbs of the persona installer.

Intent: one installer run puts a whole seat on the Pantheon control plane
(T-5446). The residue ops the host_control executor does not admit (seat
periodics, the controller, the ho-resumer decommission) are executed here,
SEAT-LOCAL, as the target account through ``LocalHostBackend`` -- never through
the broker.

``apply`` is DRY unless ``--execute`` is given. The dry run builds the plan and
runs every operation's ``HostBackend.preflight`` against the real host (the same
loop ``PersonaInstaller.apply`` runs), prints the plan digest and one verdict per
operation, and exits non-zero if anything would refuse. ``--execute`` must be
given the digest the dry run printed (``--plan-digest``), so the operator
approves exactly what runs.

Workflows (``--workflow``):
  all-in-one      default. Whole install in one run (the operator TG 12274).
  stage-prefix    install units + disabled first fire, stop before activation.
  staged-activate activate a previously staged receipt (``--receipt``).
For a seat that is ALREADY LIVE, stage-prefix then staged-activate is the
recommended pair: it leaves a rollback point and a window before the consume
fire. There is no auto-detection.

Every apply writes its receipt through the plan's receipt sink and, beside it,
``<receipt-id>.plan.json`` so ``rollback --receipt <id>`` is pinned to the plan
that actually ran, not to a plan re-derived from a repo that has since moved.
"""

from __future__ import annotations

import json
import dataclasses
import os
import pwd
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import persona_installer_bootstrap as _boot  # noqa: E402
from tools.persona_installer import _claude_mcp_needs_python_dep  # noqa: E402
from tools.persona_installer import (  # noqa: E402
    ActorContext,
    ApplyReceipt,
    EXECUTION_CONTEXT_ALL_IN_ONE,
    EXECUTION_CONTEXT_STAGE_PREFIX,
    EXECUTION_CONTEXT_STAGED_ACTIVATE,
    HostBackend,
    InstallerError,
    InstallPlan,
    LocalHostBackend,
    MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS,
    MAILBOX_WAKE_COMMENT_ADOPTION_PERSONAS,
    Manifest,
    OperationFailed,
    PreflightResult,
    PersonaInstaller,
    _all_plan_capabilities,
    _path_containment_problem,
    _plan_allowed_roots,
    preflight_in_context,
    workflow_scopes,
)

# Equals instance.yaml persona_installer.paths.state_dir (guarded by a test).
DEFAULT_STATE_DIR_RELATIVE = ".local/state/pantheon/persona-installer"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = REPO_ROOT / "instance.yaml"
WORKFLOWS = ("all-in-one", "stage-prefix", "staged-activate", "reconcile-keep-going")
_RECEIPT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
PLAN_SIDECAR_SCHEMA = "pantheon-persona-install-plan-sidecar/v1"


# T-6167 PR-6: hand-run apply is a labelled fallback. The germinate engine is the default
# seat-install path; converging a live seat (--only / staged) stays here until T-5930.
# Nothing is refused: the label is JSON + stderr only.
FALLBACK_DRIVER = "hand-run-fallback"
FALLBACK_NOTICE = (
    "persona_installer_apply: hand-run fallback driver; the default seat-install path is the "
    "germinate engine (germinate install --seat <account> --live, T-6167). Converging a live "
    "seat (--only/staged) stays here until T-5930."
)
MAILBOX_WAKE_COMMENT_ADOPTION_FLAG = "--adopt-mailbox-wake-comment-drift"


def _emit_fallback_notice() -> None:
    print(FALLBACK_NOTICE, file=sys.stderr)


class ApplyRefused(InstallerError):
    """The verb refused before any mutation."""


def actor_for_plan(plan: InstallPlan, *, uid: int | None = None) -> ActorContext:
    return ActorContext(
        uid=os.geteuid() if uid is None else uid,
        persona=plan.persona,
        role=plan.role,
        instance=plan.instance,
        capabilities=_all_plan_capabilities(plan),
    )


def collect_preflight_problems(
    plan: InstallPlan, backend: HostBackend, actor: ActorContext
) -> list[str]:
    """Every refusal ``PersonaInstaller._preflight_apply`` would raise, collected
    instead of stopping at the first. Read-only given a read-only
    ``backend.preflight`` (proved for LocalHostBackend by the dry-run test)."""
    return [
        f"{item['operation_id']}: {item['classification']}: {item['detail']}"
        for item in preflight_verdicts(plan, backend, actor)
        if item["state"] == "refused"
    ]


# T-5449 (HO ruling): kinds whose preflight WRITES (a transient probe). A dry run must be
# honestly read-only, so under dry_run=True these are NOT preflighted; they get the
# distinct "deferred" state below. execute keeps the probe unchanged.
WRITING_PREFLIGHT_KINDS = frozenset({"mailbox-writable-root-check"})
PROBE_DEFERRED_DETAIL = "probe deferred to execute (would write)"

# T-7753: phase-aware dry run. A phase-2 refusal whose cause is "the artifact phase 1 installs is not
# there yet" is DEFERRED (not refused) when phase 1 will actually run. Closed set of
# (kind, classification) pairs that mean exactly that; any other classification on these kinds, and
# every other kind, stays refused (fail closed). harness-check is further limited to the claude command.
# Each pair maps to the bootstrap kind that supplies the missing artifact; it must itself be going to act.
PHASE1_ABSENCE_PAIRS = {
    ("harness-check", "harness"): _boot.NPM_KIND,                       # "claude missing" (PATH lookup)
    ("claude-mcp-server-check", "dependency-missing"): _boot.PIP_USER_KIND,  # `mcp` not importable
}
# Workflows whose dry run is phase-aware. T-7769: stage_disabled now runs ALL phase-1 ops (verified)
# before the dependent preflight, exactly as apply does, so stage-prefix defers like all-in-one.
# staged-activate only re-verifies phase 1 (it never runs it); on a staged seat nothing acts, so its
# deferral is a no-op there and the dry run stays as it was.
PHASED_WORKFLOWS = frozenset({"all-in-one", "reconcile-keep-going", "staged-activate", "stage-prefix"})
PHASE1_DEFERRED_DETAIL = "checked after seat bootstrap (phase 1)"
PHASE1_DEFERRED_CLASSIFICATION = "deferred-after-bootstrap"


def _verdict(operation_id: str, kind: str, state: str, classification: str, detail: str) -> dict[str, Any]:
    """state is one of pass | refused | deferred. ``ok`` is True ONLY for pass, so a
    deferred op never reads as passed; only ``refused`` counts as a problem."""
    return {
        "operation_id": operation_id,
        "kind": kind,
        "state": state,
        "ok": state == "pass",
        "classification": classification,
        "detail": detail,
    }


def preflight_verdicts(
    plan: InstallPlan,
    backend: HostBackend,
    actor: ActorContext,
    *,
    dry_run: bool = False,
    workflow: str = "all-in-one",
) -> list[dict[str, Any]]:
    """One verdict per operation. ``dry_run`` is threaded explicitly (never read
    from the environment): when True, kinds in WRITING_PREFLIGHT_KINDS are deferred
    instead of preflighted, so nothing in the dry run writes.

    T-5472: ``workflow`` is the one execute will run under. It selects the operation
    scopes ``_preflight_apply`` preflights (all-in-one skips ``staged-cutover`` ops) and
    is handed to the backend so workflow-only refusals (the staged-activate timer-enable
    boundary) are predicted."""
    if workflow not in WORKFLOWS:
        raise ApplyRefused(f"unknown workflow {workflow!r}")
    scopes = workflow_scopes(workflow)
    context = {
        "all-in-one": EXECUTION_CONTEXT_ALL_IN_ONE,
        "reconcile-keep-going": EXECUTION_CONTEXT_ALL_IN_ONE,
        "stage-prefix": EXECUTION_CONTEXT_STAGE_PREFIX,
        "staged-activate": EXECUTION_CONTEXT_STAGED_ACTIVATE,
    }[workflow]
    verdicts: list[dict[str, Any]] = []
    for action in plan.operator_actions:
        if action.required_capability not in actor.capabilities:
            verdicts.append(
                _verdict(
                    action.action_id, "operator-action", "refused", "capability",
                    f"operator action incomplete or actor lacks capability "
                    f"{action.required_capability!r}",
                )
            )
    for operation in plan.operations:
        if operation.execution_scope not in scopes:
            continue
        capability = operation.provenance.get("required_capability", "")
        if operation.privilege != "unprivileged" and capability not in actor.capabilities:
            verdicts.append(
                _verdict(operation.operation_id, operation.kind, "refused", "capability",
                         f"actor lacks capability {capability!r}")
            )
            continue
        if dry_run and operation.kind in WRITING_PREFLIGHT_KINDS:
            verdicts.append(
                _verdict(operation.operation_id, operation.kind, "deferred", "deferred",
                         PROBE_DEFERRED_DETAIL)
            )
            continue
        try:
            result = preflight_in_context(backend, operation, context)
        except OperationFailed as exc:  # a failing read is a verdict, not a crash
            result = PreflightResult(False, "preflight-error", str(exc))
        verdicts.append(
            _verdict(operation.operation_id, operation.kind, "pass" if result.ok else "refused",
                     result.classification, result.detail)
        )
    if workflow not in PHASED_WORKFLOWS:
        return verdicts
    return _defer_after_bootstrap(plan, verdicts, scopes)


def _defer_after_bootstrap(
    plan: InstallPlan, verdicts: list[dict[str, Any]], scopes: Any
) -> list[dict[str, Any]]:
    """T-7753: make the dry run phase-aware without simulating or mutating anything. Only when the
    in-scope plan has a bootstrap op that will ACT (it preflighted ok and is not already "matching") are
    the phase-1-dependent absence refusals turned into the non-failing "deferred" state. A plan with no
    bootstrap op, or an already-bootstrapped seat, is returned untouched."""
    by_id = {v["operation_id"]: v for v in verdicts}
    in_scope = [o for o in plan.operations if o.execution_scope in scopes]
    acting = [
        o for o in in_scope
        if o.kind in _boot.BOOTSTRAP_KINDS
        and by_id.get(o.operation_id, {}).get("state") == "pass"
        and by_id[o.operation_id]["classification"] != "matching"
    ]
    if not acting:
        return verdicts
    ops = {o.operation_id: o for o in in_scope}
    out = []
    for v in verdicts:
        op = ops.get(v["operation_id"])
        if (
            op is not None
            and v["state"] == "refused"
            and op.kind not in _boot.BOOTSTRAP_KINDS
            and _supplied_by_acting_phase1(op, v["classification"], acting)
        ):
            v = _verdict(v["operation_id"], v["kind"], "deferred", PHASE1_DEFERRED_CLASSIFICATION,
                         PHASE1_DEFERRED_DETAIL)
        out.append(v)
    return out


def _supplied_by_acting_phase1(op: Any, classification: str, acting: Sequence[Any]) -> bool:
    """True only when this refusal is exactly "the artifact an ACTING phase-1 op installs is absent"."""
    supplier = PHASE1_ABSENCE_PAIRS.get((op.kind, classification))
    if supplier is None:
        return False
    if op.kind == "harness-check":
        # the npm kind also installs bun; only the claude install supplies the claude command
        return op.target == "claude" and any(o.operation_id == _boot.CLAUDE_NPM_OP_ID for o in acting)
    if op.kind == "claude-mcp-server-check":
        # the pip op installs `mcp` for ONE interpreter in ONE home; this server must use that pair
        needed = _claude_mcp_needs_python_dep(str(op.desired.get("expected", "")))
        return needed is not None and any(
            o.kind == supplier
            and o.desired.get("interpreter") == needed
            and o.desired.get("home") == op.desired.get("home")
            for o in acting
        )
    return False


# desired keys naming another operation this one relies on having run (T-6099 review).
_CROSS_OP_KEYS = ("residue_cleared_by", "trust_set_by")


def _prerequisites(operation: Any) -> set[str]:
    """Ids/events an operation relies on: its desired/precondition ``after`` lists plus the
    cross-op ``residue_cleared_by`` / ``trust_set_by`` references. Event names (e.g.
    ``direct-fire``) are not op ids, so --only refuses them too (fail-closed)."""
    out: set[str] = set()
    for source in (operation.desired, operation.precondition):
        out.update(item.strip() for item in str(source.get("after", "")).split(",") if item.strip())
    out.update(str(operation.desired[key]) for key in _CROSS_OP_KEYS if operation.desired.get(key))
    return out


def select_only(plan: InstallPlan, only: Sequence[str]) -> InstallPlan:
    """T-6099: the digest-bound sub-plan of exactly the named operations, in plan order.

    Fail-closed: refuses an empty selection, an id not in the full plan, and a named
    operation with any prerequisite (see ``_prerequisites``) that is not itself named (a
    prerequisite outside the subset cannot be shown satisfied by this plan). The full
    plan's operator actions are not carried: they belong to the operations left out.
    Drift on operations outside the subset does not block, because they are not in the
    plan. The digest is the ordinary plan digest of the sub-plan, so --execute must name
    the same subset.
    """
    wanted = [item.strip() for item in only if item.strip()]
    if not wanted:
        raise ApplyRefused("--only names no operation")
    ids = [operation.operation_id for operation in plan.operations]
    unknown = sorted(set(wanted) - set(ids))
    if unknown:
        raise ApplyRefused(f"--only: not in the {plan.persona!r} plan: {', '.join(unknown)}")
    selected = tuple(operation for operation in plan.operations if operation.operation_id in set(wanted))
    missing = sorted(
        f"{operation.operation_id} needs {need}"
        for operation in selected
        for need in _prerequisites(operation)
        if need not in set(wanted)
    )
    if missing:
        raise ApplyRefused(
            "--only: prerequisite not in the subset (name it too, or apply the full plan): "
            + "; ".join(missing)
        )
    return InstallPlan.create(
        schema=plan.schema,
        manifest_version=plan.manifest_version,
        instance=plan.instance,
        role=plan.role,
        persona=plan.persona,
        account=plan.account,
        configured_harness=plan.configured_harness,
        selected_harness=plan.selected_harness,
        root=plan.root,
        operations=selected,
        operator_actions=(),
        provenance=plan.provenance,
    )


def build_plan(
    manifest_path: Path,
    persona: str,
    *,
    harness: str | None = None,
    repo_root: Path = REPO_ROOT,
    root: Path = Path("/"),
    maintenance_bypass: bool = False,
    adopt_mailbox_wake_comment_drift: bool = False,
    workflow: str = "all-in-one",
    only: Sequence[str] | None = None,
    live_probe: Callable[[str], bool] | None = None,
) -> tuple[PersonaInstaller, InstallPlan, Manifest]:
    if adopt_mailbox_wake_comment_drift:
        requested = None if only is None else [item.strip() for item in only]
        if workflow != "all-in-one":
            raise ApplyRefused(
                f"{MAILBOX_WAKE_COMMENT_ADOPTION_FLAG} applies to the all-in-one workflow only"
            )
        if persona not in MAILBOX_WAKE_COMMENT_ADOPTION_PERSONAS:
            raise ApplyRefused(
                f"{MAILBOX_WAKE_COMMENT_ADOPTION_FLAG} is limited to codex and watchman"
            )
        if (
            requested is None
            or len(requested) != len(MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS)
            or set(requested) != set(MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS)
        ):
            raise ApplyRefused(
                f"{MAILBOX_WAKE_COMMENT_ADOPTION_FLAG} requires --only exactly "
                + ",".join(MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS)
            )
    if only is not None and workflow != "all-in-one":
        raise ApplyRefused("--only applies to the all-in-one workflow only")
    manifest = Manifest.load(manifest_path)
    installer = PersonaInstaller(repo_root=repo_root)
    # T-5475: the flag is a plan input (digest-bound); only passed when set so every default
    # call is the exact pre-T-5475 call
    extra: dict[str, bool] = {"maintenance_bypass": True} if maintenance_bypass else {}
    if adopt_mailbox_wake_comment_drift:
        extra["adopt_mailbox_wake_comment_drift"] = True
    # T-6140: --only plans on an already-live seat drop the periodic enables' bootstrap edges.
    # Probed only for --only (full plans/digests stay byte-identical); a probe error or no
    # probe means fresh edges. The bool is digest-bound through the enables' `after`.
    if only is not None and live_probe is not None:
        try:
            live = bool(live_probe(f"pantheon-persona-consume@{persona}.timer"))
        except Exception:  # unknown is not live: keep the full edges
            live = False
        if live:
            extra["consume_timer_live"] = True
    if only is not None:
        extra["scoped_only"] = True  # T-6844: bootstrap-independent periodics drop their edges
    plan = installer.plan(manifest, persona, harness_override=harness, root=root, **extra)
    if workflow == "reconcile-keep-going":
        keep_ids = {
            "connective.config-dir",
            "connective.systemd-dir",
            "connective.unit-dir",
            "connective.local-dir",
            "connective.local-state-dir",
            "connective.pantheon-state-dir",
            "connective.installer-state-dir",
            "connective.state-dir",
            "connective.receipt-dir",
            "periodic.keep-going.service-unit",
            "periodic.keep-going.timer-unit",
            "periodic.daemon-reload",
            "periodic.keep-going.timer-enable",
            "periodic.keep-going.timer-observe",
        }
        selected = (
            operation
            for operation in plan.operations
            if operation.operation_id in keep_ids
            or (
                operation.kind == "seat-service-decommission"
                and operation.operation_id.endswith("codex-keep-going.decommission")
            )
        )
        operations = tuple(
            dataclasses.replace(
                operation,
                desired={**operation.desired, "after": "periodic.daemon-reload"},
            )
            if operation.kind == "seat-periodic-timer-enable"
            else operation
            for operation in selected
        )
        plan = InstallPlan.create(
            schema=plan.schema,
            manifest_version=plan.manifest_version,
            instance=plan.instance,
            role=plan.role,
            persona=plan.persona,
            account=plan.account,
            configured_harness=plan.configured_harness,
            selected_harness=plan.selected_harness,
            root=plan.root,
            operations=operations,
            operator_actions=(),
            provenance=plan.provenance,
        )
    if only is not None:
        plan = select_only(plan, only)
    return installer, plan, manifest


def _live_probe(backend: Any) -> Callable[[str], bool] | None:
    """T-6140: the backend's already-live read (None for a backend that has none)."""
    return getattr(backend, "consume_timer_live", None)


def _account_uid(account: str) -> int | None:
    try:
        return pwd.getpwnam(account).pw_uid
    except KeyError:
        return None


def require_target_account(
    plan: InstallPlan,
    *,
    euid: int | None = None,
    uid_of: Callable[[str], int | None] = _account_uid,
) -> None:
    """The verb runs AS the target account (sudo -u <account> from its own clone)."""
    effective = os.geteuid() if euid is None else euid
    wanted = uid_of(plan.account)
    if wanted is None:
        raise ApplyRefused(f"target account {plan.account!r} does not exist on this host")
    if wanted != effective:
        raise ApplyRefused(
            f"must run as {plan.account!r} (uid {wanted}); effective uid is {effective}"
        )


def ensure_account_path(account_home: Path, environ: dict[str, str] | None = None) -> None:
    """T-2611 attempt-2 lesson: harness-check resolves the harness on PATH, and a
    sudo -u shell may lack the account's npm-global bin."""
    env = os.environ if environ is None else environ
    bin_dir = str(account_home / ".npm-global" / "bin")
    parts = [item for item in env.get("PATH", "").split(os.pathsep) if item]
    if bin_dir not in parts:
        env["PATH"] = os.pathsep.join([bin_dir, *parts])


def _account_home(plan: InstallPlan) -> Path:
    receipt_dir = Path(plan.provenance["receipt_dir"])
    for parent in receipt_dir.parents:
        if parent.name == ".local":
            return parent.parent
    return Path("/home") / plan.account


def _default_backend() -> HostBackend:
    return LocalHostBackend(command_timeout=30, timed_fire_timeout=240)


def _mailbox_wake_adoption_recipe(
    plan: InstallPlan, *, receipt_id: str | None = None
) -> dict[str, Any]:
    only = ",".join(MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS)
    base = (
        f"python3 tools/persona_installer.py apply --persona {plan.persona} "
        f"{MAILBOX_WAKE_COMMENT_ADOPTION_FLAG} --only {only}"
    )
    return {
        "source_revision": plan.provenance.get("source_revision", "unknown"),
        "run_as_account": plan.account,
        "dry_run": base,
        "execute": f"{base} --execute --plan-digest {plan.digest}",
        "expected_operation_ids": list(MAILBOX_WAKE_COMMENT_ADOPTION_OP_IDS),
        "expected_changed": 2,
        "receipt_required": True,
        "verify": f"python3 tools/persona_installer.py verify-seat --persona {plan.persona}",
        "rollback": (
            f"python3 tools/persona_installer.py rollback --persona {plan.persona} "
            f"--receipt {receipt_id or '<receipt-id>'}"
        ),
    }


def dry_run(
    manifest_path: Path,
    persona: str,
    *,
    workflow: str = "all-in-one",
    harness: str | None = None,
    repo_root: Path = REPO_ROOT,
    root: Path = Path("/"),
    backend: HostBackend | None = None,
    euid: int | None = None,
    uid_of: Callable[[str], int | None] = _account_uid,
    maintenance_bypass: bool = False,
    adopt_mailbox_wake_comment_drift: bool = False,
    only: Sequence[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Plan + full preflight. Never mutates (see the module docstring and
    test_persona_installer_apply_cli.DryRunIsReadOnlyTests). Operations whose
    preflight would write (the mailbox writable-root probe) are DEFERRED to execute:
    a distinct state that is neither a pass nor a refusal and does not fail the run."""
    _emit_fallback_notice()
    backend = backend or _default_backend()
    _installer, plan, _manifest = build_plan(
        manifest_path, persona, harness=harness, repo_root=repo_root, root=root,
        maintenance_bypass=maintenance_bypass, workflow=workflow, only=only,
        adopt_mailbox_wake_comment_drift=adopt_mailbox_wake_comment_drift,
        live_probe=_live_probe(backend),
    )
    require_target_account(plan, euid=euid, uid_of=uid_of)
    ensure_account_path(_account_home(plan))
    verdicts = preflight_verdicts(
        plan, backend, actor_for_plan(plan, uid=euid), dry_run=True,
        workflow=workflow,
    )
    problems = [v for v in verdicts if v["state"] == "refused"]
    deferred = [v for v in verdicts if v["state"] == "deferred"]
    # T-4835: the same classification the apply gate uses, so a green dry-run cannot be
    # refused at --execute for a credential ref. Refusing classes make the dry run not-ok.
    credentials = (_installer or PersonaInstaller(repo_root)).credential_resolution(plan)
    credential_warnings = [credentials.refusal] if credentials.refusal else []
    report = {
        "mode": "dry-run",
        "driver": FALLBACK_DRIVER,
        "persona": plan.persona,
        "account": plan.account,
        "workflow": workflow,
        "only": list(only) if only is not None else None,
        "plan_digest": plan.digest,
        "operation_count": len(plan.operations),
        "operations": verdicts,
        "problems": [f"{v['operation_id']}: {v['classification']}: {v['detail']}" for v in problems]
        + credential_warnings,
        "deferred": [f"{v['operation_id']}: {v['detail']}" for v in deferred],
        "credential_resolution": [dict(item) for item in credentials.entries],
        "credential_warnings": credential_warnings,
        "ok": not problems and not credential_warnings,
        **(
            {"staged_operations": [item.operation_id for item in _installer._staged_operations(plan)]}
            if workflow == "stage-prefix" and _installer is not None
            else {}
        ),
        "next": (
            f"re-run with --execute --plan-digest {plan.digest}"
            + (f" --only {','.join(only)}" if only is not None else "")
            + (f" {MAILBOX_WAKE_COMMENT_ADOPTION_FLAG}" if adopt_mailbox_wake_comment_drift else "")
            + " to apply exactly this plan"
            if not problems and not credential_warnings
            else "resolve the problems above; nothing was changed"
        ),
    }
    if adopt_mailbox_wake_comment_drift:
        report["operator_recipe"] = _mailbox_wake_adoption_recipe(plan)
    return (0 if not problems and not credential_warnings else 1), report


def _atomic_json(directory: Path, name: str, payload: Mapping[str, Any]) -> Path:
    path = directory / name
    content = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".plan-sidecar.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def _write_plan_sidecar(plan: InstallPlan, receipt: ApplyReceipt) -> Path:
    problem = _path_containment_problem(
        "receipt_dir", plan.provenance["receipt_dir"], "dir", _plan_allowed_roots(plan)
    )
    if problem:
        raise ApplyRefused(f"plan sidecar target path check: {problem}")
    directory = Path(plan.provenance["receipt_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    return _atomic_json(
        directory,
        f"{receipt.receipt_id}.plan.json",
        {
            "schema": PLAN_SIDECAR_SCHEMA,
            "driver": FALLBACK_DRIVER,
            "receipt_id": receipt.receipt_id,
            "plan": plan.to_dict(),
        },
    )


def _load_receipt_and_plan(plan_for_dir: InstallPlan, receipt_id: str) -> tuple[ApplyReceipt, InstallPlan]:
    return _load_receipt_and_plan_from_dir(Path(plan_for_dir.provenance["receipt_dir"]), receipt_id)


def _load_receipt_and_plan_from_dir(directory: Path, receipt_id: str) -> tuple[ApplyReceipt, InstallPlan]:
    if not _RECEIPT_ID_RE.fullmatch(receipt_id):
        raise ApplyRefused("receipt id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
    try:
        receipt = ApplyReceipt.from_dict(json.loads((directory / f"{receipt_id}.json").read_text("utf-8")))
        sidecar = json.loads((directory / f"{receipt_id}.plan.json").read_text("utf-8"))
    except (OSError, ValueError, KeyError) as exc:
        raise ApplyRefused(f"receipt or plan sidecar unreadable for {receipt_id!r}: {exc}") from exc
    if sidecar.get("schema") != PLAN_SIDECAR_SCHEMA or not isinstance(sidecar.get("plan"), Mapping):
        raise ApplyRefused("plan sidecar schema mismatch")
    return receipt, InstallPlan.from_dict(sidecar["plan"])


def execute(
    manifest_path: Path,
    persona: str,
    *,
    plan_digest: str,
    workflow: str = "all-in-one",
    receipt_id: str | None = None,
    harness: str | None = None,
    repo_root: Path = REPO_ROOT,
    root: Path = Path("/"),
    backend: HostBackend | None = None,
    euid: int | None = None,
    uid_of: Callable[[str], int | None] = _account_uid,
    maintenance_bypass: bool = False,
    adopt_mailbox_wake_comment_drift: bool = False,
    only: Sequence[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    _emit_fallback_notice()
    if workflow not in WORKFLOWS:
        raise ApplyRefused(f"unknown workflow {workflow!r}")
    backend = backend or _default_backend()
    installer, plan, manifest = build_plan(
        manifest_path, persona, harness=harness, repo_root=repo_root, root=root,
        maintenance_bypass=maintenance_bypass, workflow=workflow, only=only,
        adopt_mailbox_wake_comment_drift=adopt_mailbox_wake_comment_drift,
        live_probe=_live_probe(backend),
    )
    require_target_account(plan, euid=euid, uid_of=uid_of)
    if plan_digest != plan.digest:
        raise ApplyRefused(
            f"--plan-digest {plan_digest!r} does not match the freshly built plan "
            f"{plan.digest!r}; re-run the dry run from this commit and approve its digest"
        )
    ensure_account_path(_account_home(plan))
    actor = actor_for_plan(plan, uid=euid)
    if workflow in {"all-in-one", "reconcile-keep-going"}:
        report = installer.apply(plan, plan.digest, backend, actor, manifest=manifest)
    elif workflow == "stage-prefix":
        report = installer.stage_disabled(plan, plan.digest, backend, actor, manifest=manifest)
    else:
        if not receipt_id:
            raise ApplyRefused("staged-activate requires --receipt <staged receipt id>")
        staged, staged_plan = _load_receipt_and_plan(plan, receipt_id)
        if staged_plan.digest != plan.digest:
            raise ApplyRefused("staged plan digest does not match the freshly built plan")
        if staged.phase != "staged":
            raise ApplyRefused(f"receipt {receipt_id!r} is phase {staged.phase!r}, not 'staged'")
        report = installer.activate_staged(plan, plan.digest, staged, backend, actor, manifest=manifest)
    sidecar = None
    if report.receipt is not None:
        sidecar = str(_write_plan_sidecar(plan, report.receipt))
    summary = {
        "mode": "execute",
        "driver": FALLBACK_DRIVER,
        "persona": plan.persona,
        "workflow": workflow,
        "only": list(only) if only is not None else None,
        "plan_digest": plan.digest,
        "status": report.status,
        "changed": report.changed,
        "errors": list(report.errors),
        "rollback": list(report.rollback),
        "reason": report.reason,
        "bootstrap_rolled_back": list(report.bootstrap_rolled_back),
        "bootstrap_rollback_incomplete": list(report.bootstrap_rollback_incomplete),
        "receipt_id": report.receipt.receipt_id if report.receipt else None,
        "plan_sidecar": sidecar,
    }
    if adopt_mailbox_wake_comment_drift:
        summary["operator_recipe"] = _mailbox_wake_adoption_recipe(
            plan, receipt_id=report.receipt.receipt_id if report.receipt else None
        )
    return (0 if report.status in {"applied", "noop"} else 1), summary


def _account_of_euid(euid: int) -> tuple[str, Path]:
    try:
        entry = pwd.getpwuid(euid)
    except KeyError as exc:
        raise ApplyRefused(f"effective uid {euid} has no passwd entry") from exc
    return entry.pw_name, Path(entry.pw_dir)


def _break_glass_receipt_dir(
    persona: str,
    receipt_dir: Path | None,
    *,
    root: Path,
    euid: int,
    account_of_euid: Callable[[int], tuple[str, Path]],
) -> tuple[str, Path]:
    """(effective account, receipt dir) with no manifest. The dir is bounded to the
    effective account's home (trusted: from passwd, not from the untrusted sidecar)."""
    account, home = account_of_euid(euid)
    if root != Path("/"):
        home = root / home.relative_to("/")
    directory = receipt_dir or (home / DEFAULT_STATE_DIR_RELATIVE / persona / "receipts")
    problem = _path_containment_problem("receipt_dir", str(directory), "dir", (str(home),))
    if problem:
        raise ApplyRefused(f"break-glass receipt dir check: {problem}")
    return account, directory


def rollback_receipt(
    manifest_path: Path,
    persona: str,
    receipt_id: str,
    *,
    break_glass: bool = False,
    repo_root: Path = REPO_ROOT,
    root: Path = Path("/"),
    backend: HostBackend | None = None,
    euid: int | None = None,
    uid_of: Callable[[str], int | None] = _account_uid,
    receipt_dir: Path | None = None,
    account_of_euid: Callable[[int], tuple[str, Path]] = _account_of_euid,
) -> tuple[int, dict[str, Any]]:
    """Roll back one receipt. With ``break_glass`` the manifest is NEVER loaded, even
    if it would load: break-glass is an explicit operator opt-in for when instance.yaml
    is the broken thing, and one deterministic path beats try-then-fallback. The
    receipt dir comes from the effective account's home (+ ``receipt_dir`` override),
    the account from the digest-checked sidecar plan, and the euid guard still runs
    against that account before any mutation. Without it, behaviour is unchanged."""
    if receipt_dir is not None and not break_glass:
        raise ApplyRefused("receipt_dir override is only valid with break_glass")
    if break_glass:
        installer = PersonaInstaller(repo_root=repo_root)
        effective = os.geteuid() if euid is None else euid
        account, directory = _break_glass_receipt_dir(
            persona, receipt_dir, root=root, euid=effective, account_of_euid=account_of_euid
        )
        receipt, plan = _load_receipt_and_plan_from_dir(directory, receipt_id)
        if plan.account != account:
            raise ApplyRefused(
                f"sidecar plan account {plan.account!r} does not match effective account {account!r}"
            )
        require_target_account(plan, euid=euid, uid_of=uid_of)
        manifest = None
    else:
        installer, plan_now, manifest = build_plan(manifest_path, persona, repo_root=repo_root, root=root)
        require_target_account(plan_now, euid=euid, uid_of=uid_of)
        receipt, plan = _load_receipt_and_plan(plan_now, receipt_id)
    if plan.persona != persona:
        raise ApplyRefused("receipt persona mismatch")
    ensure_account_path(_account_home(plan))
    result = installer.rollback(
        receipt,
        backend or _default_backend(),
        actor_for_plan(plan, uid=euid),
        plan=plan,
        manifest=manifest,
        break_glass=break_glass,
    )
    summary = {
        "mode": "rollback",
        "persona": persona,
        "receipt_id": receipt_id,
        "status": result.status,
        "restored": result.restored,
        "errors": list(result.errors),
        "break_glass": result.break_glass,
    }
    return (0 if result.status in {"rolled-back", "noop"} else 1), summary


__all__ = [
    "ApplyRefused",
    "DEFAULT_STATE_DIR_RELATIVE",
    "FALLBACK_DRIVER",
    "FALLBACK_NOTICE",
    "WORKFLOWS",
    "actor_for_plan",
    "build_plan",
    "collect_preflight_problems",
    "dry_run",
    "execute",
    "preflight_verdicts",
    "require_target_account",
    "rollback_receipt",
]
