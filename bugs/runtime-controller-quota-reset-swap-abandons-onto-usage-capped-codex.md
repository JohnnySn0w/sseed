---
symptom: "At the weekly quota reset, seats parked on codex stay there: controller-usability alert 'planned quota-reset swap to claude/interactive-subscription ABANDONED -- the outgoing runtime never wrote the requested handoff', and the seat's pane answers every input with 'You've hit your usage limit'"
fix: "Operator-swap each stuck seat to claude/interactive-subscription (proactive_swap_init.py --trigger operator), which does not require the outgoing runtime to run a turn; the structural fix (skip the model-authored handoff when the outgoing runtime is usage-capped) is T-7350"
domain: "pantheon runtime-controller / codex fallback"
---

## Symptom

A seat that the planned-quota swap moved onto `codex/interactive-chatgpt` does not come back to Claude at the quota reset. The controller emits, per seat:

```
[controller-usability (<seat>)] runtime-controller <seat>: planned quota-reset swap to
claude/interactive-subscription ABANDONED -- the outgoing runtime never wrote the requested
handoff ({'problem': 'model-authored handoff has not changed since request',
'handoff_requested_at': '...', 'handoff_rerequest_count': '1'}). The seat stays on its
current runtime; re-opening is backed off.
```

The seat's codex pane shows the handoff prompt submitted twice, each followed by:

```
■ You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase
more credits or try again at <date>.
```

The seat is dark: Telegram DMs and mail land in the capped pane and get no turn. `tools/verify_startup.sh --agent <seat> --no-dewedge` still returns rc 0, so the health check does not catch it.

## Cause

The planned swap (`_await_planned_handoff`, `tools/runtime_controller.py`, from T-6494 F1) requires the OUTGOING runtime to rewrite `~/HANDOFF.md` before the swap. The controller submits the prompt (`runtime_submission_accepted`), waits `PLANNED_HANDOFF_WAIT_SECONDS` (600 s), re-requests once, waits again, then abandons and restores the fallback record. A usage-capped codex runtime accepts the input but can run no turn, so the handoff can never change, and the swap always abandons. This is exactly when the swap is most needed: the seat went to codex because Claude quota was low, and codex then ran out too.

## Fix

Immediate recovery, per stuck seat, as the system orchestrator:

```bash
python3 tools/repair_lease.py run --account <acct> -- sudo -u <acct> bash -c \
  'cd ~/pantheon-config && XDG_RUNTIME_DIR=/run/user/$(id -u) python3 tools/proactive_swap_init.py \
   --persona <seat> --destination claude/interactive-subscription --trigger operator \
   --correlation-id <id> --reason "<ticket>: codex usage-capped"' > swap.json
# after the successor reads (about 1 min), re-run the same command, then:
sudo -u <acct> bash -c 'cd ~/pantheon-config && python3 tools/proactive_swap_init.py --completion-gate \
  --expect-correlation-id <id> --expect-destination claude/interactive-subscription' < swap.json
bash tools/verify_startup.sh --agent <seat> --no-dewedge   # expect rc 0
```

Structural fix (T-7350): when the outgoing runtime is usage-capped, skip the model-authored handoff requirement and proceed with the last handoff plus chronicle. Never abandon back onto a capped runtime. Alert once when a seat is left on a runtime that cannot run turns (overlaps T-7122).

## Verification

Observed 2026-11-29 17:01-17:25Z on orchestrator, specialist and archivist. Each seat's `controller-evidence.jsonl` shows `transition_started` (codex to claude), two `runtime_submission_accepted` with the handoff prompt sha, then `planned_swap_abandoned` with the problem string above. `~/HANDOFF.md` mtimes stayed at 11-25/11-26. The orchestrator and specialist panes showed the codex usage-limit line after both prompts. The operator swap recovered all three: completion gate `ok: true` and `verify_startup` rc 0 at 17:33Z. Re-check: `grep planned_swap_abandoned ~<acct>/.local/state/pantheon/personas/<seat>/runtime-controller/controller-evidence.jsonl`, and look for the usage-limit line in the seat's pane.

## Discovered

- T-7350 (resolution ticket), related T-7122 (orchestrator dark 2h40m on capped codex, 11-23/24), T-6494 (origin of the bounded handoff wait)
- 2026-11-29, recovery; reported by the operator as "HC failover on multiple seats"

## Keywords

runtime-controller, planned swap, quota reset, planned_swap_abandoned, handoff-timeout, model-authored handoff has not changed since request, codex, usage limit, capped, interactive-chatgpt, controller-usability, seat dark, HC failover, proactive_swap_init, operator swap, T-7350
