"""T-3339 Phase 1 -- persona-orientation freshness detector.

Reads rulebook/persona-orientation/source-bindings.yaml (the renderer's
write-only stamp record) and, for every recorded source path, compares the
stamped `git_blob` to the blob currently at that path on HEAD. Any mismatch
means the source changed since the last `render.py` invocation and the
rendered artifacts may now be stale -- a ratified rulebook/SOP change should
always be followed by a manual re-render (RATIFY-POINT-2: manual trigger,
not automated, to avoid a merge-race rendering inconsistent orientation).

Also covers the SOP-skill stamps (T-4465): tools/persona_orientation/
sop-skill-bindings.yaml, written by render.py from sop-skills.yaml, in the same
record format. check_sop_skills() is the SOP-skills-only slice that the CI test
(tools/test_persona_orientation_sop_skills.py) gates on.

Scope: REPO-level only. The stamps are committed, so once any one seat
re-renders and pushes, every other clone at that HEAD reads FRESH here even
if its own ~/.claude/skills/pantheon-* artifacts were never re-rendered
(T-3997). Per-seat artifact freshness is `render.py --check`, run as that
seat's user.

Exit codes:
    0 -- all sources fresh (or nothing to check)
    2 -- at least one source has drifted, or source-bindings.yaml is missing
         (non-push check only; also argparse's usage-error code)
    3 -- push modes (--binding-push / --sop-skill-push) only: stale or missing
         bindings in the proposed push range (T-6917; the pre-push hook blocks
         on 3 alone, so a usage error's 2 can never read as stale)

CLI:
    check_stale.py            human-readable report
    check_stale.py --json     machine-readable report on stdout
    check_stale.py --threshold N   reserved for future automation (currently
                                    any drift beyond N sources exits 2; default
                                    N=0, i.e. any drift at all)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import yaml


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def load_bindings(root: Path) -> dict | None:
    path = root / "rulebook" / "persona-orientation" / "source-bindings.yaml"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def current_blob(root: Path, rel_path: str) -> str | None:
    try:
        return _git(root, "rev-parse", f"HEAD:{rel_path}")
    except subprocess.CalledProcessError:
        return None


# Kept equal to render.SOP_SKILLS_MANIFEST / render.SOP_SKILL_BINDINGS (a test pins
# the pair); duplicated because this file also runs as a script, where importing
# render through the tools package is not available.
SOP_SKILLS_MANIFEST = "tools/persona_orientation/sop-skills.yaml"
SOP_SKILL_BINDINGS = "tools/persona_orientation/sop-skill-bindings.yaml"
ORIENTATION_MANIFEST = "rulebook/persona-orientation/manifest.yaml"
ORIENTATION_ROLE_DELTAS = "rulebook/persona-orientation/role-deltas.yaml"
ORIENTATION_BINDINGS = "rulebook/persona-orientation/source-bindings.yaml"
ORIENTATION_OVERLAYS = "tools/persona_orientation/overlays"
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_ZERO_OID = "0" * 40
# Push modes exit 3 for stale/missing bindings: 2 is argparse's usage-error code,
# so the pre-push hook must not read 2 as "stale" (T-6917).
EXIT_STALE_BINDINGS = 3


def _read_at_revision(root: Path, revision: str, path: str) -> bytes | None:
    entry = subprocess.run(
        ["git", "ls-tree", "-z", "--name-only", revision, "--", path],
        cwd=root, capture_output=True, check=True,
    )
    if not entry.stdout:
        return None
    return subprocess.run(
        ["git", "show", f"{revision}:{path}"],
        cwd=root, capture_output=True, check=True,
    ).stdout


def _sop_skill_state_at_revision(root: Path, revision: str) -> dict:
    """Return manifest membership and binding records from ``revision``."""
    _git(root, "cat-file", "-e", f"{revision}^{{commit}}")

    manifest_blob = _read_at_revision(root, revision, SOP_SKILLS_MANIFEST)
    if manifest_blob is None:
        return {"status": "not-configured", "declared": set(), "bindings": {},
                "controls": {SOP_SKILLS_MANIFEST, SOP_SKILL_BINDINGS}}
    manifest = yaml.safe_load(manifest_blob.decode("utf-8")) or {}
    if not isinstance(manifest, dict):
        raise ValueError(f"{SOP_SKILLS_MANIFEST} must contain a mapping")
    skills = manifest.get("skills") or []
    if not isinstance(skills, list):
        raise ValueError(f"{SOP_SKILLS_MANIFEST}: skills must be a list")
    declared: set[str] = set()
    for entry in skills:
        if not isinstance(entry, dict) or not isinstance(entry.get("sop"), str):
            raise ValueError(f"{SOP_SKILLS_MANIFEST}: every skills entry needs a string sop path")
        declared.add(entry["sop"])

    bindings_blob = _read_at_revision(root, revision, SOP_SKILL_BINDINGS)
    if bindings_blob is None:
        return {"status": "missing-bindings", "declared": declared, "bindings": {},
                "controls": {SOP_SKILLS_MANIFEST, SOP_SKILL_BINDINGS}}
    bindings = yaml.safe_load(bindings_blob.decode("utf-8")) or {}
    if not isinstance(bindings, dict):
        raise ValueError(f"{SOP_SKILL_BINDINGS} must contain a mapping")
    for path, stamp in bindings.items():
        if not isinstance(path, str) or not isinstance(stamp, dict):
            raise ValueError(f"{SOP_SKILL_BINDINGS}: every binding must map a path to a record")
    return {"status": "configured", "declared": declared, "bindings": bindings,
            "controls": {SOP_SKILLS_MANIFEST, SOP_SKILL_BINDINGS}}


def _collect_declared_sources(node) -> set[str]:
    """Collect renderer source paths from manifest/delta descriptor trees."""
    declared: set[str] = set()
    if isinstance(node, dict):
        source = node.get("source")
        if isinstance(source, str):
            declared.add(source)
        sources = node.get("sources")
        if isinstance(sources, list):
            for item in sources:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    declared.add(item["path"])
        for value in node.values():
            declared.update(_collect_declared_sources(value))
    elif isinstance(node, list):
        for value in node:
            declared.update(_collect_declared_sources(value))
    return declared


def _orientation_state_at_revision(root: Path, revision: str) -> dict:
    """Return persona-orientation membership and stamps from one Git revision."""
    _git(root, "cat-file", "-e", f"{revision}^{{commit}}")
    manifest_blob = _read_at_revision(root, revision, ORIENTATION_MANIFEST)
    controls = {ORIENTATION_MANIFEST, ORIENTATION_ROLE_DELTAS, ORIENTATION_BINDINGS}
    if manifest_blob is None:
        return {"status": "not-configured", "declared": set(), "bindings": {},
                "controls": controls}
    manifest = yaml.safe_load(manifest_blob.decode("utf-8")) or {}
    if not isinstance(manifest, dict):
        raise ValueError(f"{ORIENTATION_MANIFEST} must contain a mapping")
    declared = _collect_declared_sources(manifest)

    role_blob = _read_at_revision(root, revision, ORIENTATION_ROLE_DELTAS)
    if role_blob is not None:
        role_deltas = yaml.safe_load(role_blob.decode("utf-8")) or {}
        declared.update(_collect_declared_sources(role_deltas))

    overlay_result = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", revision, "--", ORIENTATION_OVERLAYS],
        cwd=root, capture_output=True, text=True, check=True,
    )
    for overlay_path in overlay_result.stdout.splitlines():
        if not overlay_path.endswith((".yaml", ".yml")):
            continue
        controls.add(overlay_path)
        overlay_blob = _read_at_revision(root, revision, overlay_path)
        if overlay_blob is not None:
            declared.update(_collect_declared_sources(
                yaml.safe_load(overlay_blob.decode("utf-8")) or {}
            ))

    bindings_blob = _read_at_revision(root, revision, ORIENTATION_BINDINGS)
    if bindings_blob is None:
        return {"status": "missing-bindings", "declared": declared, "bindings": {},
                "controls": controls}
    bindings = yaml.safe_load(bindings_blob.decode("utf-8")) or {}
    if not isinstance(bindings, dict):
        raise ValueError(f"{ORIENTATION_BINDINGS} must contain a mapping")
    for path, stamp in bindings.items():
        if not isinstance(path, str) or not isinstance(stamp, dict):
            raise ValueError(f"{ORIENTATION_BINDINGS}: every binding must map a path to a record")
    return {"status": "configured", "declared": declared, "bindings": bindings,
            "controls": controls}


def _changed_paths_in_range(root: Path, base: str, tip: str) -> set[str]:
    """Return both sides of every path changed from ``base`` to ``tip``."""
    diff_base = _EMPTY_TREE if base == _ZERO_OID else base
    result = subprocess.run(
        ["git", "diff", "--name-status", "-M", "--diff-filter=ACDMR", "-z", diff_base, tip],
        cwd=root,
        capture_output=True,
        check=True,
    )
    tokens = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    changed: set[str] = set()
    i = 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i][0]
        if status in "RC":
            if i + 2 >= len(tokens) or not tokens[i + 1] or not tokens[i + 2]:
                raise ValueError("truncated rename/copy record in git diff --name-status -z")
            changed.update((tokens[i + 1], tokens[i + 2]))
            i += 3
        else:
            if i + 1 >= len(tokens) or not tokens[i + 1]:
                raise ValueError("truncated record in git diff --name-status -z")
            changed.add(tokens[i + 1])
            i += 2
    return changed


def _check_binding_family_push(root: Path, base: str, tip: str, state_reader) -> dict:
    """Check one binding family using only explicit proposed Git revisions."""
    tip_state = state_reader(root, tip)
    if tip_state["status"] == "not-configured":
        return {"status": "not-configured", "drifted": [], "changed_rendered": [], "checked": 0}

    base_state = (
        {"status": "not-configured", "declared": set(), "bindings": {}}
        if base == _ZERO_OID
        else state_reader(root, base)
    )
    changed = _changed_paths_in_range(root, base, tip)
    membership = (
        set(base_state["declared"])
        | set(base_state["bindings"])
        | set(tip_state["declared"])
        | set(tip_state["bindings"])
    )
    controls = set(base_state.get("controls", ())) | set(tip_state.get("controls", ()))
    # Control files (manifests, bindings yaml, overlays) TRIGGER the check but are
    # not reported as rendered sources.
    changed_rendered = sorted(changed & membership)
    if not (changed & (membership | controls)):
        return {"status": "irrelevant", "drifted": [], "changed_rendered": [], "checked": 0}
    if tip_state["status"] == "missing-bindings":
        return {
            "status": "missing-bindings",
            "drifted": [],
            "changed_rendered": changed_rendered,
            "checked": 0,
        }

    def blob_oid(path: str) -> str | None:
        result = subprocess.run(
            ["git", "rev-parse", f"{tip}:{path}"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else None

    declared = set(tip_state["declared"])
    bindings = tip_state["bindings"]
    drifted: list[dict] = []
    for rel_path, stamp in bindings.items():
        current = blob_oid(rel_path)
        stamped = stamp.get("git_blob")
        if current is None:
            drifted.append({"path": rel_path, "reason": "source file no longer resolves at pushed tip"})
        elif current != stamped:
            drifted.append(
                {"path": rel_path, "reason": "blob changed", "stamped": stamped, "current": current}
            )
    for rel_path in sorted(declared - set(bindings)):
        drifted.append({"path": rel_path, "reason": "no stamp recorded for this manifest entry (run render.py)"})
    for rel_path in sorted(set(bindings) - declared):
        drifted.append({"path": rel_path, "reason": "stamp for an SOP the manifest no longer names (run render.py)"})
    return {
        "status": "stale" if drifted else "fresh",
        "drifted": drifted,
        "changed_rendered": changed_rendered,
        "checked": len(bindings),
    }


def check_sop_skill_push(root: Path, base: str, tip: str) -> dict:
    """Check one proposed push range for an unrefreshed rendered SOP source."""
    return _check_binding_family_push(root, base, tip, _sop_skill_state_at_revision)


def check_binding_push(root: Path, base: str, tip: str) -> dict:
    """Check SOP-skill and persona-orientation binding families together."""
    reports = [
        check_sop_skill_push(root, base, tip),
        _check_binding_family_push(root, base, tip, _orientation_state_at_revision),
    ]
    active = [report for report in reports if report["status"] not in ("irrelevant", "not-configured")]
    if not active:
        return {"status": "irrelevant", "drifted": [], "changed_rendered": [], "checked": 0}
    status = "fresh"
    if any(report["status"] == "missing-bindings" for report in active):
        status = "missing-bindings"
    elif any(report["status"] == "stale" for report in active):
        status = "stale"
    return {
        "status": status,
        "drifted": [item for report in active for item in report["drifted"]],
        "changed_rendered": sorted({
            path for report in active for path in report["changed_rendered"]
        }),
        "checked": sum(report["checked"] for report in active),
    }


def _drift(root: Path, bindings: dict) -> list[dict]:
    drifted = []
    for rel_path, stamp in bindings.items():
        blob_now = current_blob(root, rel_path)
        stamped_blob = stamp.get("git_blob")
        if blob_now is None:
            drifted.append({"path": rel_path, "reason": "source file no longer resolves at HEAD"})
        elif blob_now != stamped_blob:
            drifted.append({"path": rel_path, "reason": "blob changed", "stamped": stamped_blob, "current": blob_now})
    return drifted


def _render_module():
    try:
        from tools.persona_orientation import render
    except ImportError:  # run as a script: render.py is a sibling
        import render
    return render


def check_orientation_stamps(root: Path) -> list[dict]:
    """T-4743: drift entries where the stamp set and the manifest disagree, mirroring
    check_sop_skills' no-stamp / retired-entry checks. The expected set is exactly what
    render.py would stamp (every non-inline source the manifest + role-deltas pull in),
    so a section added to the manifest but never rendered fails closed here. No manifest
    in the repo -> nothing to check."""
    if not (root / "rulebook" / "persona-orientation" / "manifest.yaml").exists():
        return []
    bindings = load_bindings(root)
    if bindings is None:
        return []
    try:
        declared = set(_render_module().render_all(root)[1])
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        return [{"path": "rulebook/persona-orientation/manifest.yaml",
                 "reason": f"manifest does not render: {type(exc).__name__}: {exc}"}]
    drifted = []
    for rel_path in sorted(declared - set(bindings)):
        drifted.append({"path": rel_path, "reason": "no stamp recorded for this manifest entry (run render.py)"})
    for rel_path in sorted(set(bindings) - declared):
        drifted.append({"path": rel_path, "reason": "stamp for a source the manifest no longer names (run render.py)"})
    return drifted


def check_sop_skills(root: Path) -> dict:
    """Freshness of the SOP-skill stamps (T-4465) alone: {"status": "fresh"|"stale"|
    "missing-bindings"|"not-configured", "drifted": [...], "checked": N}. Beyond
    the blob comparison it fails closed on a manifest entry with no stamp (added,
    never rendered) and on a stamp whose SOP the manifest no longer names."""
    manifest_path = root / SOP_SKILLS_MANIFEST
    if not manifest_path.exists():
        return {"status": "not-configured", "drifted": [], "checked": 0}
    bindings_path = root / SOP_SKILL_BINDINGS
    if not bindings_path.exists():
        return {"status": "missing-bindings", "drifted": [], "checked": 0}
    with open(bindings_path, encoding="utf-8") as f:
        bindings = yaml.safe_load(f) or {}
    with open(manifest_path, encoding="utf-8") as f:
        declared = {e["sop"] for e in (yaml.safe_load(f) or {}).get("skills") or []}

    drifted = _drift(root, bindings)
    for rel_path in sorted(declared - set(bindings)):
        drifted.append({"path": rel_path, "reason": "no stamp recorded for this manifest entry (run render.py)"})
    for rel_path in sorted(set(bindings) - declared):
        drifted.append({"path": rel_path, "reason": "stamp for an SOP the manifest no longer names (run render.py)"})
    return {"status": "stale" if drifted else "fresh", "drifted": drifted, "checked": len(bindings)}


def check(root: Path) -> dict:
    """Returns a report dict: {"status": "fresh"|"stale"|"missing-bindings",
    "drifted": [...], "checked": N}. Covers the persona-orientation stamps and,
    when the repo has an SOP-skills manifest, the SOP-skill stamps."""
    bindings = load_bindings(root)
    if bindings is None:
        return {"status": "missing-bindings", "drifted": [], "checked": 0}

    drifted = _drift(root, bindings) + check_orientation_stamps(root)
    checked = len(bindings)

    sop = check_sop_skills(root)
    if sop["status"] == "missing-bindings":
        return {"status": "missing-bindings", "drifted": [], "checked": 0}
    drifted += sop["drifted"]
    checked += sop["checked"]

    status = "stale" if drifted else "fresh"
    return {"status": status, "drifted": drifted, "checked": checked}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--threshold", type=int, default=0, help="drift count above which exit 2 fires (default 0: any drift)")
    parser.add_argument("--repo-root", type=Path, default=None, help="override repo root (tests only; defaults to this file's repo)")
    parser.add_argument(
        "--sop-skill-push",
        nargs=2,
        metavar=("BASE", "TIP"),
        help="check one proposed push range for an unrefreshed rendered SOP source",
    )
    parser.add_argument(
        "--binding-push",
        nargs=2,
        metavar=("BASE", "TIP"),
        help="check proposed push revisions for both orientation binding families",
    )
    args = parser.parse_args(argv)

    root = args.repo_root if args.repo_root is not None else repo_root()
    push_range = args.binding_push or args.sop_skill_push
    if push_range:
        base, tip = push_range
        report = (check_binding_push(root, base, tip) if args.binding_push
                  else check_sop_skill_push(root, base, tip))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        elif report["status"] in ("stale", "missing-bindings"):
            print("Orientation binding refresh required -- push refused.", file=sys.stderr)
            for path in report["changed_rendered"]:
                print(f"  rendered source changed: {path}", file=sys.stderr)
            for item in report["drifted"]:
                print(f"  {item['path']}: {item['reason']}", file=sys.stderr)
            print(
                "Run `python3 tools/persona_orientation/render.py`, then commit the updated "
                "matching source-bindings.yaml / sop-skill-bindings.yaml in the same change before retrying the push.",
                file=sys.stderr,
            )
        elif report["status"] == "fresh":
            print(f"OK -- {len(report['changed_rendered'])} orientation binding input change(s) have fresh bindings.")
        else:
            print(f"OK -- orientation binding push check {report['status']}.")
        return EXIT_STALE_BINDINGS if report["status"] in ("stale", "missing-bindings") else 0

    report = check(root)

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        if report["status"] == "missing-bindings":
            print("No source-bindings.yaml (or sop-skill-bindings.yaml, when an SOP-skills manifest exists) "
                  "found -- run `render.py` at least once first.", file=sys.stderr)
        elif report["status"] == "fresh":
            print(f"OK -- {report['checked']} source binding(s) fresh.")
            print("(repo-level stamps only; per-seat artifacts: render.py --check)")
        else:
            print(f"STALE -- {len(report['drifted'])} of {report['checked']} source binding(s) drifted:", file=sys.stderr)
            for item in report["drifted"]:
                print(f"  {item['path']}: {item['reason']}", file=sys.stderr)

    if report["status"] == "missing-bindings":
        return 2
    if len(report["drifted"]) > args.threshold:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
