---
symptom: "After editing a rendered SOP source (declared in tools/persona_orientation/sop-skills.yaml) or a persona-orientation source (rulebook/persona-orientation/manifest.yaml, role-deltas.yaml, an overlay, or a file they declare), main or the PR goes red on the binding drift check because the matching bindings yaml was not re-stamped in the same change."
fix: "Run `python3 tools/persona_orientation/render.py`, commit the refreshed sop-skill-bindings.yaml / rulebook/persona-orientation/source-bindings.yaml in the SAME change as the source edit. The pre-push guard (`check_stale.py --binding-push`) now refuses the push when you forget."
domain: "persona-orientation, skills render, bindings yaml, pre-push, check_stale, red main"
---

## Symptom

A source edit lands (or a PR is pushed) and the drift check goes red afterwards:

```
Orientation binding refresh required -- push refused.
  rendered source changed: <path>
  <path>: <reason the stamp no longer matches>
```

Before the guard existed there was no local refusal at all; the first sign was a red main or a red PR check.

## Cause

Each rendered source carries a stamp (byte length, git blob, sha256) in a bindings yaml. Editing the source, or declaring a new source in the manifest, without regenerating the stamp in the same change leaves the stamp stale. The edit itself looks harmless and the author's focused tests do not cover the bindings, so it is only caught downstream. Fable audit 2 (notes/2026-11-fable-audit-2-memory.md, M-03) counted seven red-main or red-PR events from this one class between 2026-10-04 and 2026-11-04 (10-04, 10-08 twice, 10-13, 10-22, 10-25, 11-04), each recorded only in a seat-private note and never as a structural check. T-6771 added the first guard for the `sop/` family; T-6429 extends the same pre-push guard to the persona-orientation family.

## Fix

1. Edit the source, run `python3 tools/persona_orientation/render.py`, commit source plus bindings together.
2. The check reads only the proposed git revisions (base and tip of the push), never the working tree, and treats manifest membership changes as triggers too (a newly declared source with no binding is refused even if the source blob is untouched).
3. Manual run: `python3 tools/persona_orientation/check_stale.py --binding-push <remote-sha> <local-sha>` (exit 3 means refresh required; T-6917 moved this from 2, which is argparse's usage-error code).

## Verification

Re-runnable repro of the failure and of the guard refusing it, in a throwaway origin and clone built by the test fixture (no live repo state touched):

    python3 -m pytest tools/test_pre_push_hook.py -q -k "OrientationBindingGuard or SopSkillBindingGuard"

`test_rulebook_source_change_without_binding_refresh_is_rejected` edits a declared source with no re-stamp and asserts the hook exits 1 naming the source; the sibling test asserts a source edit plus refreshed binding is accepted. If the rejected-case test ever passes the push, the class is back.

## Discovered

- T-6429 (Fable audit 2, M-03 item 4), 2026-12-03; earlier recurrences 2026-10-04 to 2026-11-04 as counted in the audit note.
- Guard: `.githooks/pre-push` calling `tools/persona_orientation/check_stale.py --binding-push`.

## Keywords

binding restamp, re-stamp, source-bindings.yaml, sop-skill-bindings.yaml, render.py, check_stale, stale binding, rendered skill, persona orientation, red main, pre-push, binding drift
