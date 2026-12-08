# SOP: Pin-to-structure (a memory pin that fires twice becomes structure)

**Status:** Adopted 2026-12-03 by Orchestrator (HO) under msg-3733 principles-as-ratification (below-goal org-practice methodology; ORG-012: HO authors SOPs and owns the memory-pin sweep). Filed under T-6429, from Fable audit 2 finding M-03 (`notes/2026-11-fable-audit-2-memory.md`). The rule text was drafted by Mason on T-6429 and adopted as written, with light edits. It operationalizes ORG-012 §Cadence item 5 (the weekly memory-pin sweep) across every seat, not only the HO. The operator override-available.

## When to use this

- You are writing or updating a memory pin (`feedback_*`, `reference_*` or a seat's equivalent) that records a technical failure, and the pin already has a dated incident: this is the second firing.
- You are running the weekly memory-pin sweep or the weekly arc review and checking the pin-promotion list.
- A structural cover for a pinned failure class has just merged, and the pin should be retired.

## Why

A memory pin records a failure so that it is not repeated. It is not the fix. Pins are private to a seat, load only when recalled, and decay. Between July and November 2026, lessons/ and bugs/ intake fell from 30-70 per month to 3-5, while pins grew from 199 to 259 with none deleted. The skill re-stamp failure class turned main or PRs red seven times, and the only thing covering it was two pins with no hook. P1 (structure over "remember to do X") and P4 (the evidence lives in a shared, traceable record) both point the same way.

## Procedure

1. **Two firings means structure.** A pin records a second firing of the same failure class when its body or its "Recurrence" line shows two or more dated incidents, whether at the same seat or another. The seat that observes the second firing files a ticket in the same session, labelled `pin-promotion`. The ticket asks for ONE structural cover:
   - a hook or lint (preferred, P1);
   - an SOP edit, where the failure is a procedure step a hook cannot see; or
   - a test or guard in the affected tool.

   The ticket also asks for a `bugs/` entry with a re-runnable `## Verification` section (the bugs_entry_lint rule). It names the pin slug(s) and the dated firings as evidence. A pin with two or more firings and no open or closed `pin-promotion` ticket is a sweep finding.
2. **Detection is mechanical.** The fleet scan in `tools/promote_lessons.py` reads each seat's exported index. The index carries the slug, detector metadata (check kind, confidence, a one-line bounded detector rationale, boolean signals, a non-reversible fingerprint), the ticket ids the pin cites and, once T-7549 lands, its firing count. It never carries a pin body. It lists pins whose firing count is two or more and that have no linked `pin-promotion` ticket, and files them to the existing review surface. The weekly arc review (`sop/standard/weekly-arc-reconciliation.md`, T-3458) checks that the list is empty or ticketed. (The per-seat export lands with T-6429 items 1 and 4. Until it does, each seat checks its own pins by hand at its weekly sweep.)
3. **Retire once covered.** When the structural cover merges, the owning seat replaces the pin body with a one-line pointer: `Covered by <hook|lint|SOP path> (T-NNNN, <merge sha>); bugs/<file>.` A pointer pin may be deleted at the next weekly sweep if nothing recalled it in the last 30 days. Deleting a pin that has no structural cover needs a one-line reason: it was genuinely one-off, or it is obsolete.
4. **Personal pins are exempt.** Pins about a seat's own preferences, relationships or working style are not subject to steps 1-3, because they do not describe a reproducible technical failure. Neither are pins that record the operator's preferences or rulings.
5. **Ownership.** Each seat owns its own pins. No seat edits another's memory: the 0750 homes stay closed, and the exported index is the only cross-seat surface. The HO owns this rule and the weekly check.

## Common failure modes

- Recording the second firing as a sharper pin ("REALLY don't do X") instead of filing the promotion ticket. A sharper pin is still a pin.
- Filing the promotion ticket without the `bugs/` entry, so the next seat to hit the class finds nothing when it greps `bugs/`.
- Leaving the full pin body in place after the cover merges, so the pin keeps loading and the index never shrinks.
- Deleting an uncovered pin to tidy the index, with no reason recorded.

## Cross-references

- `architecture/adr/ORG-012-information-inflow-bubble-up-methodology.md` §Cadence (item 5, the weekly memory-pin sweep) and §Promotion criteria.
- `sop/standard/org-012-per-agent-portions.md` (which seat runs which part of ORG-012).
- `bugs/README.md` (entry format and the Verification section).
- T-6429 (this rule and the fleet scan), T-0872 (the earlier promotion design whose fallback condition M-03 met), T-7435 (the 2026-12 consolidation pass that seeded the first list).
