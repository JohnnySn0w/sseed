"""T-6011: /var/lib/codex-recovery-public is a declared host-substrate path (owner_mode.set),
converged on a fresh host through the engine, no longer a legacy_requirement.

Runs the REAL manifest over the simulated host (tmp_path checkout; nothing live).
"""

from __future__ import annotations

import shutil

import yaml

from tools.germinate.engine.tests import helpers as H
from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate import invariants as I

from tools.germinate.components.tests.test_host_substrate_component import (
    CID, COMPONENTS, REPO_ROOT, _install, _repo, _subjects)

PATH = "/var/lib/codex-recovery-public"
SUBJECT = f"owner_mode:{PATH}"
AFTER = {"owner": "root", "group": "pantheon-health", "mode": "2750"}


def _real_engine(tmp_path):
    doc = yaml.safe_load((COMPONENTS / "host-substrate.manifest.yaml").read_text(encoding="utf-8"))
    repo = _repo(tmp_path, doc)
    for unit in doc["units"].values():  # the pinned sources the real manifest hashes
        dest = repo / unit["source"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / unit["source"], dest)
    # T-7648: the real manifest's reference-only group names credential-broker, which must be a registry component
    _p, broker = H.write_contract(repo, "credential-broker", ops={"install": [H.dir_op("cb-1", "/srv/pantheon/x")]},
                                  scopes=["system"])
    hs = yaml.safe_load((repo / "tools/germinate/components/host-substrate.yaml").read_text())["component"]["contract_digest"]
    H.make_checkout(repo, [H.row(CID, hs), H.row("credential-broker", broker)])
    return F.load_manifest(doc, repo_root=repo), H.engine(tmp_path, repo)


def test_real_manifest_fresh_host_plans_exactly_one_owner_mode_op_for_the_dir(tmp_path):
    _m, eng = _real_engine(tmp_path)
    plan = eng.plan("install", "system", CID)
    ops = [op for op in plan.nodes[0].operations if op.target == SUBJECT]
    assert [op.kind for op in ops] == ["owner_mode.set"]
    assert [op.kind for op in plan.nodes[0].operations if op.kind in ("owner_mode.set", "acl.converge")] == ["owner_mode.set"]


def test_real_manifest_verify_hs5_passes_then_rerun_plans_nothing_and_hs10_no_longer_requires_it(tmp_path):
    m, eng = _real_engine(tmp_path)
    _install(eng)
    assert _subjects(eng)[SUBJECT] == AFTER
    results = {r["id"]: r for r in I.evaluate(m, _subjects(eng))}
    assert results["HS5-owned-paths"]["ok"]
    assert results["HS10-legacy-requirements"]["drift"] == sorted(r["path"] for r in m.doc["legacy_requirements"])
    assert PATH not in results["HS10-legacy-requirements"]["drift"]
    assert eng.plan("install", "system", CID).nodes[0].operations == ()


def test_remove_and_retire_leave_the_dir_untouched(tmp_path):
    import importlib.util

    m, eng = _real_engine(tmp_path)
    _install(eng)
    plan = eng.plan("remove", "system", CID)
    assert not [op for op in plan.nodes[0].operations if op.target == SUBJECT]
    eng.apply("remove", "system", CID, plan_digest=plan.digest, accept_gates=frozenset())
    assert _subjects(eng)[SUBJECT] == AFTER
    spec = importlib.util.spec_from_file_location("_t6011_host_substrate_probe", COMPONENTS / "host-substrate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert not [s for s in mod.retire_steps(m) if s[0] in ("owner_mode.set", "acl.converge")]
