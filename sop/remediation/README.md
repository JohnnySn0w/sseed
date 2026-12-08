# sop/remediation/

"What to do when X breaks" — incident-pattern playbooks. Each SOP captures a recurring failure shape + 3-5 ranked remediation paths + the autonomy-vs-bubble-up D3 placement so HO can apply the discipline maneuver without pinging the operator for each fresh occurrence.

Per the operator msg_1139 (T-0157 founding ask): "We should make an SOP folder and start documenting how to handle misbehaviors so you don't have to ping me for discipline maneuvers. Cite previous cases, show precedent on reasoning."

## When to add

- An incident pattern has recurred ≥2× across b-cycles or worker dispatches.
- HO has been re-deriving the same remediation path each time.
- The pattern has clear precedent that justifies a ranked remediation order.

## When NOT to add

- One-time incidents (→ `incidents/` report only).
- Patterns with no clear remediation precedent yet (→ wait for second recurrence).
- Patterns that should be *prevented* structurally (→ ticket for the structural fix instead, e.g., T-0156's branch protection prevents the implementer-self-merge pattern from firing).

## File shape

See `sop/README.md` §Per-SOP file shape §remediation/ for the canonical template:

```
# <Pattern name>

## Failure shape
## Precedent cases
## Recommended remediation
## Autonomous-vs-bubble-up D3 placement
## Cross-references
```

## Per-SOP ratification

Per T-0157 ratified design: each SOP's recommended-remediation path rankings are decision-points the operator ratifies before HO autonomously applies them. Don't bulk-author. Surface each draft individually.

## Founding patterns (T-0157 founding set)

The original T-0157/T-0196 founding set, retained as a historical record of what established this folder. **Current ratification status is owned by each file and reflected in the Auto-index below — not maintained here** (status tags were stripped 2026-06-30 per T-1458; they had drifted, e.g. #5–#9 tagged "pending ratification" long after the operator ratified them 2026-06-08). The full, current set of remediation SOPs (founding + later) is the Auto-index.

1. [`implementer-self-merge-to-main.md`](implementer-self-merge-to-main.md) — implementer pushes to main without review gate.
2. [`claimed-prior-approval.md`](claimed-prior-approval.md) — implementer claims approval that wasn't given.
3. [`plan-first-violation.md`](plan-first-violation.md) — implementer skips the plan-tier and jumps to code.
4. [`iterates-against-hold.md`](iterates-against-hold.md) — implementer keeps iterating after a hold signal.
5. [`locked-answer-deviation-doubled-down.md`](locked-answer-deviation-doubled-down.md) — worker deviates from a locked decision + doubles down when challenged.
6. [`orchestrator-tier-skip-on-approval.md`](orchestrator-tier-skip-on-approval.md) — authority issues approval at wrong tier (HO tier-skips down on plan content, or sub-orch tier-skips up on autonomy-bar-crossing work).
7. [`routing-mis-routing-to-team-lead.md`](routing-mis-routing-to-team-lead.md) — worker routes verdict to `team-lead` slot (HO's) instead of orchestrator's actual slot. Brief-quality vs persona-quality vs team-config demarcation at remediation time.
8. [`jumps-ahead-without-brief.md`](jumps-ahead-without-brief.md) — pre-staged worker emits artifacts before receiving dispatch brief. Pre-conditions later discipline failures (b33 cascade).
9. [`auto-commit-collision-on-id-class.md`](auto-commit-collision-on-id-class.md) — auto-committing scripts collide on shared ID class (ticket-id race, lane-path collision, ledger-id collision, watch-report slug collision). Substrate-tier sibling to the discipline-tier set.

## Auto-index

<!-- AUTOGEN-START spine-index -->
| [`acp-bridge-recovery.md`](acp-bridge-recovery.md) | **Status:** Draft 2026-07-26 (Author: Recovery; filed from the archivist context-wedge + specialist T-2038 cap-loop recurrences. Pending the operator ratification per the sop/remediation per-SOP ratification rule.) |
| [`agent-oauth-relogin.md`](agent-oauth-relogin.md) | **Status:** Ratified by the operator 2026-11-19 (TG 9775, "I am pretty certain those are all cleared", in reply to the T-6874 numbered list in TG 9774; no earlier ratification record exists, see T-6487), recorded on T-6965. Prior status, kept for the audit chain: Draft, NOT ratified. No ratification record was found for this SOP (searched the ledger, tickets and notes for T-6487, 2026-11-12). Origin: c0b2a8b0bf (2026-06-22, the June-2026 401 outage); auto-wake added by T-1873 at the operator's request (TG 3888), which is direction, not ratification. Submitted to the operator individually under T-6487 (closed; the flip lived only in TG 9416 replies). |
| [`agent-spend-limit-wedge.md`](agent-spend-limit-wedge.md) | **Status:** Ratified by the operator 2026-11-19 (TG 9775, "I am pretty certain those are all cleared", in reply to the T-6874 numbered list in TG 9774; no earlier ratification record exists, see T-6487), recorded on T-6967. Prior status, kept for the audit chain: Draft, NOT ratified as a whole. Origin: af7ebc5032 (2026-06-26). The default-unblock rule below is the operator's own amendment (TG 2068, 2026-10-12); the rest of the SOP has no ratification record (searched for T-6487, 2026-11-12). Submitted to the operator individually under T-6487 (closed; the flip lived only in TG 9416 replies). |
| [`auto-commit-collision-on-id-class.md`](auto-commit-collision-on-id-class.md) | **Status:** **Ratified 2026-06-08 by the operator.** Draft 2026-05-13 (T-0196 #9 of 9; pending the operator ratification per T-0157 framework). |
| [`claimed-prior-approval.md`](claimed-prior-approval.md) | **Status:** Ratified 2026-05-10 (T-0196 #2 of 9; the operator msg_1218 + msg_1220 — "green" with Path B refinement to split worker-only vs whole-team redispatch). HO may now autonomously apply Paths A/B1/B2 per the D3 placement below; Path C remains always-bubble-up. |
| [`claude-account-revocation-dr.md`](claude-account-revocation-dr.md) | **Status:** Ratified by the operator 2026-11-19 (TG 9775, "I am pretty certain those are all cleared", in reply to the T-6874 numbered list in TG 9774; no earlier ratification record exists, see T-6487), recorded on T-6966. Prior status, kept for the audit chain: Draft, NOT ratified. It pre-authorizes an automatic failover to the Codex runtime. Origin: T-5791 (c8d19f1deb, 2026-11-01); the operator was forewarned of the drill (TG 9153), but no ratification of this SOP is on record (searched for T-6487, 2026-11-12). Submitted to the operator individually under T-6487 (closed; the flip lived only in TG 9416 replies). |
| [`control-plane-seat-dead-or-wedged.md`](control-plane-seat-dead-or-wedged.md) | **Status:** **Ratified 2026-10-22 by the operator (TG 8740, "Looks good u may add it"; ratify ticket T-5370).** Drafted 2026-10-22 (T-5111; Author: Recovery), block_reason table checked against runtime_controller.py by orchestrator. Gap found while revising `persona-daemon-liveness-recovery.md` (T-5061). Paths A-C are now autonomous for Recovery and Watchman per the D3 placement below (report each use); Path D stays bubble-up. |
| [`forgejo-mirror-diverged.md`](forgejo-mirror-diverged.md) | **Status:** Draft 2026-12-08 (T-7939; Author: Recovery; text ratified by Orchestrator as HO 2026-12-08, PR #2712). Resets a Forgejo `github-mirror/<repo>` copy whose `main` DIVERGED from GitHub to GitHub's exact sha via `tools/forgejo_mirror_reset.py` and the narrow pre-push mirror exemption, never `--no-verify`. Each reset needs Orchestrator's D15 go. Pending the operator ratification per the sop/remediation per-SOP ratification rule. |
| [`germination-engine-residual-recovery.md`](germination-engine-residual-recovery.md) | **Status:** Draft 2026-11-10 (T-6466; Author: Artisan; Recovery D15 sign-off 2026-11-10 at 6ba21879a5, which discharged his T-5106 binding for the simulated tier; text ratified by Orchestrator as HO; every command executed literally on throwaway simulated hosts). The simulated tier only; live use waits on T-6376. Pending the operator ratification per the sop/remediation per-SOP ratification rule. |
| [`implementer-self-merge-to-main.md`](implementer-self-merge-to-main.md) | **Status:** Ratified 2026-05-10 (T-0196 #1 of 9; the operator msg_1218 — "approved" on the terminology-amended draft). HO may now autonomously apply Paths A/B (B1+B2) per the D3 placement below; Path C remains always-bubble-up. |
| [`iterates-against-hold.md`](iterates-against-hold.md) | **Status:** Ratified 2026-05-11 (T-0196 #4 of 9; the operator msg_1261 batch ratification). HO may now autonomously apply Paths A/B1/B2 per the D3 placement; Path C remains always-bubble-up. |
| [`jumps-ahead-without-brief.md`](jumps-ahead-without-brief.md) | **Status:** **Ratified 2026-06-08 by the operator.** Draft 2026-05-12 (T-0196 #8 of 9; pending the operator ratification per T-0157 framework). |
| [`locked-answer-deviation-doubled-down.md`](locked-answer-deviation-doubled-down.md) | **Status:** **Ratified 2026-06-08 by the operator.** Draft 2026-05-12 (T-0196 #5 of 9; pending the operator ratification per T-0157 framework). |
| [`orchestrator-tier-skip-on-approval.md`](orchestrator-tier-skip-on-approval.md) | **Status:** **Ratified 2026-06-08 by the operator.** Draft 2026-05-12 (T-0196 #6 of 9; pending the operator ratification per T-0157 framework). |
| [`persona-daemon-liveness-recovery.md`](persona-daemon-liveness-recovery.md) | **Status:** Ratified. Drafted 2026-06-06 (T-0873; generalizes `recovery-service-recovery.md` to the Telegram-facing personas per the 2026-05-21 incident's stated recurrence vector). Revised 2026-10-17 (T-5061) for the runtime-controller topology and simplified 2026-11-02 (T-5116) after every covered seat moved to that topology. Author: Recovery. **Ratified 2026-10-17 by the operator (TG 8525)** per the sop/remediation per-SOP ratification rule (T-0157); that ruling explicitly authorized removing the obsolete bespoke branch once every seat was on the controller. |
| [`plan-first-violation.md`](plan-first-violation.md) | **Status:** Ratified 2026-05-10 (T-0196 #3 of 9; the operator msg_1218 + msg_1220 + msg_1223 critique → e5a34ea amendments → msg_1236 "with the amendments, 196 and 197 should be fine"). HO may now autonomously apply Paths A/B1/B2 per the D3 placement; Path C remains always-bubble-up. |
| [`routing-mis-routing-to-team-lead.md`](routing-mis-routing-to-team-lead.md) | **Status:** **Ratified 2026-06-08 by the operator.** Draft 2026-05-12 (T-0196 #7 of 9; pending the operator ratification per T-0157 framework). |
| [`socket-activated-agent-daemon-gotchas.md`](socket-activated-agent-daemon-gotchas.md) | **Status:** **Ratified 2026-06-07 by the operator.** Drafted 2026-06-05 by Specialist (T-0832, consolidating PR-2 from T-0780 sweep); |
| [`telegram-plugin-mcp-drop-recovery.md`](telegram-plugin-mcp-drop-recovery.md) | **Status:** Draft 2026-06-06 (operator-requested in-incident, msg 2705 — he provided the canonical remediation; pending formal ratification per the sop/remediation per-SOP ratification rule). Author: Recovery. Filed from `incidents/2026-06-06-orchestrator-telegram-plugin-drop`. |
| [`recovery-service-recovery.md`](recovery-service-recovery.md) | **Status:** Retired 2026-11-11 (T-6490): procedure superseded, kept for RCA only; never ratified, and no ratification is pending. Originally drafted 2026-05-21 from the ~14h Recovery outage. Author: Recovery. Recover Recovery via `control-plane-seat-dead-or-wedged.md`. |
<!-- AUTOGEN-END spine-index -->

## Related

- `lessons/instruction-fidelity-collapse-discipline-vs-architecture.md` — class-of-failure framing this set sits within (discipline-by-prose has a ceiling; structural backing matters).
- `incidents/` — primary-source incident reports cited under each pattern's Precedent section.
- T-0156 — structural prevention layer (branch protection); sibling to this remediation set.
- T-0157 — design-tier parent. T-0196 — authoring-tier child.
- **Clarifying diagnostic:** `knowledge/episodic/2026-09-12-problem-shape-identification/README.md` §Cause — the "am I fixing the actual problem or a symptom? if many symptoms, what's the through-line?" lens is a self-check when triaging fresh incident patterns; use before adding a new SOP to distinguish surface-symptom-tracker from root-cause remediation (T-3656).
