"""Engine glue for published standing (T-6738 / T-6167 F5). No filesystem access here: every byte of the tree
goes through ``standing_fs`` (the module Recovery co-signs); this module decides WHEN and WHAT.

Writer side: a run that mutates a component's install (install/remove/repair/update) first WITHDRAWS (publishes
``in-flight``; a failed withdraw refuses admission), and after every state change republishes the standing
recomputed from the engine's own store. A failed late publish never fails the run: the projection stays
``in-flight``/older (fail closed) and the next state change republishes. ``plan`` never publishes.

Reader side: only when a table entry exists for (component, scope) AND its resolved writer uid differs from the
engine's own uid; otherwise the caller's own-store path runs exactly as before.
"""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path
from typing import Any, Callable

import yaml

from tools.germinate.engine import standing as S
from tools.germinate.engine import standing_fs as FS
from tools.germinate.engine.run_state import MAX_PLAN_BYTES, RunStore, RunTuple, now_iso, select_install_standing
from tools.germinate.host_substrate import manifest_merge as MM
from tools.germinate.planner_sandbox.wal import canonical_json_bytes

#: The legs whose runs can change what ``select_install_standing`` says.
MUTATING_LEGS = frozenset({"install", "remove", "repair", "update"})


HOST_SUBSTRATE_MANIFEST = "tools/germinate/components/host-substrate.manifest.yaml"


def host_substrate_manifest_sha256(repo_root: Path) -> str:
    """The merged host-substrate manifest digest of this checkout, read-only (T-6809, Orchestrator Q6).

    The same value the planner records and ``_step`` compares: base manifest + the instance's seat fragments
    (``MM.merge_seat_fragments``, the pure part of ``seat_merge``) through the one digest (``MM.manifest_digest``).
    Needs no observation, so it is host-state independent. It imports only the pure ``manifest_merge`` module, so
    it works inside the seat copy, which has no root-side code. Raises on any unreadable or refused input; the
    caller fails closed."""

    root = Path(repo_root)
    base_doc = yaml.safe_load((root / HOST_SUBSTRATE_MANIFEST).read_text(encoding="utf-8"))
    instance = MM.load_instance(root / "instance.yaml")
    if instance is None:
        return MM.manifest_digest(MM.merge_seat_fragments(base_doc, None).doc)

    def lookup(account: str) -> str:
        # T-7833: the planner's appserver-seat lookup over THIS copy (stdlib-only module; the framework copy carries
        # it and harness/codex/appserver_seats.json, since the launcher resolves codex seats from it too, T-7745).
        from tools.appserver_seats import appserver_seat_for_account
        return appserver_seat_for_account(root, account)

    merged = MM.merge_seat_fragments(base_doc, instance, MM.codex_seats(instance, lookup))
    return MM.manifest_digest(merged.doc)


def host_substrate_bound(repo_root: Path) -> Callable[[str, str], dict[str, str] | None]:
    """The reader's ``current_bound`` provider: a map ONLY for host-substrate, None for every other component."""

    def current(component: str, scope: str) -> dict[str, str] | None:
        if component != "host-substrate":
            return None
        return {"manifest_sha256": host_substrate_manifest_sha256(repo_root)}

    return current


def config_for(engine: Any) -> S.StandingConfig | None:
    if engine.standing_config is not None:
        return engine.standing_config
    cfg = S.config_from_backend(engine.backend)
    if cfg is None:
        return None
    return dataclasses.replace(cfg, current_bound=host_substrate_bound(engine.repo_root))


def _own_writer(engine: Any, cfg: S.StandingConfig | None, component: str, scope: str) -> S.Writer | None:
    """The writer when this engine owns (component, scope)'s published standing; None when it is not ours.

    "Not ours" is ONLY: no table entry, no config at all (no standing root), or a resolved writer with another uid. A table entry whose writer cannot
    be resolved (the resolver returns nothing) raises StandingError: skipping would leave a prior
    ``ok`` projection standing across a mutation (T-6738 review F2; design rule 1 fails closed).
    """

    if S.writer_for(component, scope, engine.standing_table) is None:
        return None
    if cfg is None:
        return None  # no standing root (backend: None = off): own store only, no live projection to leave stale
    writer = cfg.resolve(component, scope)
    if writer is None:
        raise S.StandingError(f"the writer of {component} in {scope} cannot be resolved")
    return writer if writer.uid == engine.uid else None


# --- reader ---------------------------------------------------------------------------------------------------


def foreign_reader(engine: Any, component: str, scope: str) -> tuple[S.StandingConfig, S.Writer] | None:
    """(config, writer) when ``component``'s standing in ``scope`` must be read from the published tree."""

    if not S.STANDING_READ_ENABLED or S.writer_for(component, scope, engine.standing_table) is None:
        return None
    cfg = config_for(engine)
    if cfg is None:
        return None
    writer = cfg.resolve(component, scope)
    if writer is None or writer.uid == engine.uid:
        return None  # unresolvable or our own: the own-store path (today's behavior; absent stays absent)
    return cfg, writer


def read_forward(engine: Any, cfg: S.StandingConfig, writer: S.Writer, component: str, scope: str, current_digest: str | None) -> tuple[str, str]:
    res = FS.read_projection(cfg, engine.instance, scope, component, current_digest=current_digest)
    kind, detail = res.kind, res.detail
    if kind == "ok" and engine.dependency_verify_max_age_s is not None:
        kind, detail = "stale", "the dependency's verify receipt is not visible across principals (published standing carries none)"
    engine._attestation = {
        "component": component, "scope": scope, "source": "attestation", "standing": kind, "writer_uid": writer.uid,
        "install_run_id": (res.body or {}).get("install_run_id", ""),
    }
    return kind, detail


# --- writer ---------------------------------------------------------------------------------------------------


def _bound(plan: Any) -> dict[str, str]:
    """The digests the plan was made under: the NODE-level provenance, never an op's (a converged plan has no op).
    Absent binds ``{}``, which reads stale (fail closed)."""

    prov = (plan or {}).get("node", {}).get("provenance")
    if isinstance(prov, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in prov.items()):
        return dict(prov)
    return {}


def plan_bound(engine: Any, component: str, scope: str, leg: str) -> dict[str, str]:
    """T-6809: the node-level provenance for a plan about to be made: ``{}`` while the publish pin is off, for a
    component that is not in ``BOUND_COMPONENTS`` and for a leg that does not change the standing; otherwise the
    current digest through the same provider the reader uses. Raises when it cannot be computed (the caller
    refuses the plan)."""

    if not S.STANDING_PUBLISH_ENABLED or component not in S.BOUND_COMPONENTS or leg not in MUTATING_LEGS:
        return {}
    want = host_substrate_bound(engine.repo_root)(component, scope)
    if not want:
        raise S.StandingError(f"{component} is a bound component but has no current digest provider")
    return dict(want)


def _body(writer: S.Writer, instance: str, component: str, scope: str, **fields: Any) -> dict[str, Any]:
    body = {
        "schema": S.SCHEMA, "instance": instance, "component": component, "scope": scope, "standing": "absent", "detail": "",
        "install_run_id": "", "contract_digest": "", "plan_sha256": "", "record_state": "", "writer_uid": writer.uid,
        "writer_account": writer.account, "bound": {}, "published_at": now_iso(),
    }
    body.update(fields)
    return body


def project(engine: Any, writer: S.Writer, store: RunStore, component: str, scope: str) -> dict[str, Any]:
    """The projection of this store's standing of (component, scope): the same selection the engine reads."""

    records = []
    for tup in store.all_tuples():
        if (tup.instance, tup.component, tup.scope) == (engine.instance, component, scope):
            with store.open(tup) as handle:
                records.append((tup, handle.read_record()))
    st = select_install_standing(store, instance=engine.instance, component=component, scope=scope, records=records)
    fields: dict[str, Any] = {"standing": st.status, "detail": st.detail}
    if st.status == "ok" and st.run is not None and st.plan is not None:
        fields.update(
            install_run_id=st.run.run_id,
            contract_digest=str(st.plan["node"]["contract_digest"]),
            plan_sha256=hashlib.sha256(canonical_json_bytes(dict(st.plan), max_bytes=MAX_PLAN_BYTES)).hexdigest(),
            record_state=str(st.record["state"]) if st.record else "",
            bound=_bound(st.plan) if component in S.BOUND_COMPONENTS else {},
        )
    return _body(writer, engine.instance, component, scope, **fields)


def publisher(engine: Any) -> Callable[[RunStore, RunTuple], None] | None:
    """The ``RunStore.on_state`` hook, or None while the publish pin is off (byte-identical)."""

    if not S.STANDING_PUBLISH_ENABLED:
        return None

    def on_state(store: RunStore, tup: RunTuple) -> None:
        if tup.leg not in MUTATING_LEGS:
            return
        try:
            cfg = config_for(engine)
            writer = _own_writer(engine, cfg, tup.component, tup.scope)
            if writer is not None:
                FS.publish_projection(cfg, project(engine, writer, store, tup.component, tup.scope))
        except Exception as exc:  # noqa: BLE001 -- never fail a committed run; the withdrawn projection fails closed
            engine.standing_publish_errors.append(f"{tup.component}@{tup.scope} run {tup.run_id}: {exc}")

    return on_state


def withdraw(engine: Any, node: Any, run_id: str) -> None:
    """Publish ``in-flight`` BEFORE the run record exists. Raises StandingError when that cannot be done."""

    if not S.STANDING_PUBLISH_ENABLED or node.leg not in MUTATING_LEGS:
        return
    cfg = config_for(engine)
    writer = _own_writer(engine, cfg, node.component, node.scope)  # raises StandingError: refuse admission
    if writer is None:
        return
    try:
        FS.publish_projection(
            cfg, _body(writer, engine.instance, node.component, node.scope, standing="in-flight", install_run_id=run_id,
                       detail=f"run {run_id} ({node.leg}) is in flight"),
        )
    except OSError as exc:
        raise S.StandingError(str(exc)) from None
