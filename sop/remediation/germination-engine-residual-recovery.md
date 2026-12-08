# germination-engine residual recovery (R1 halted bootstrap, E5 post-unlink kill)

**Status:** Draft 2026-11-10 (T-6466; Author: Artisan; Recovery D15 sign-off 2026-11-10 at 6ba21879a5, which discharged his T-5106 binding for the simulated tier; text ratified by Orchestrator as HO; every command executed literally on throwaway simulated hosts). The simulated tier only; live use waits on T-6376. Pending the operator ratification per the sop/remediation per-SOP ratification rule.

## Failure shape

Two germination-engine runs can strand the engine's claim in a state the executor refuses to touch.

- **R1:** an `install --bootstrap` run halted before it wrote the postboot marker. The run is HALTED and still holds the engine claim. There is no marker.
- **E5:** a `remove` run was killed after it unlinked the postboot marker and before it wrote its record. The run is ACTIVE and still holds the engine claim.

In both cases `rollback` and `reconcile` refuse with `postboot-unmet`, because both need the marker: `Engine.rollback` and `Engine.reconcile_run` (tools/germinate/engine/executor.py) each call `Engine.require_postboot()` first, and that method is the only place that raises `postboot-unmet`. Every other leg refuses first with `postboot-unmet` (the same `require_postboot()` precondition, ORG-080 C3: the first act of every verb) or `claim-held` (the claim checks in `Engine._plan`). Symbols verified against pantheon-config 3e9c27a5aa. So the engine has no native path out, and `repair` cannot reach either state.

## Precedent cases

- T-5106 (2026-11-10): Recovery's D15 pinned R1 as a binding residual and E5 as a new one. Both are recorded in the contract's BINDING PRE-LIVE CONDITION.
- T-6466 (2026-11-10): the residuals were reproduced and recovered on the simulated tier. R1 was covered at 4 halt points (locks-dir, lock-leaf, gates-tree, marker-op) and E5 at 4 kill points (after-execute, after-receipt, after-manifest, after-record), both same-boot and after a reboot. The tests are in tools/germinate/components/tests/test_germination_engine_recovery.py.

## Recommended remediation

`H` is the simulated host root, and `RID` is the residual run id. Run every command from the pantheon-config checkout root.

### Step 0: precheck (mandatory; it must exit 0)

    python3 -m tools.germinate.engine.recovery_precheck --simulated-host-root H --run RID

If the result is `ok: false`, STOP. Another run or lock is in flight, or the state cannot be read. The step-2 marker write makes the postboot gate read as met while the engine is half-built, so this window must not overlap any other germinate run.

### Step 1: confirm the dead end

- **R1:** `python3 -m tools.germinate rollback --run RID --simulated-host-root H` must refuse with `postboot-unmet`.
- **E5:** this must refuse with `postboot-unmet`:

      python3 -c "from pathlib import Path; from tools.germinate.engine.executor import Engine; print(Engine.from_checkout(Path('H'), repo_root=Path('.')).reconcile_run('RID', executor_dead=True).state)"

### Step 2: write the postboot marker for the current boot

This step is the same whether or not the host rebooted.

    python3 -c "from pathlib import Path; from tools.germinate.engine.backend import SimulatedHostBackend as B; B(Path('H')).simulate_postboot()"

The live equivalent is `germinate-postboot.service`. Its wrapper is T-6376 and is not built yet.

### R1 (same boot or after a reboot)

1. **Roll back:** `python3 -m tools.germinate rollback --run RID --simulated-host-root H`. It must end ROLLED_BACK, which releases the claim.
2. **Remove any remaining marker:**

       python3 -c "from pathlib import Path; Path('H/run/postboot-complete.marker').unlink(missing_ok=True)"

   - If the run halted at the marker op on the same boot, rollback already unlinked the marker.
   - In every other case, including all reboot cases, the marker is still present and must be removed here.
3. **Re-bootstrap.** Run the idle precheck first:

       python3 -m tools.germinate.engine.recovery_precheck --simulated-host-root H --idle

   It must exit 0: no claim is held and every lock is takeable. Then plan:

       python3 -m tools.germinate plan install --system germination-engine --bootstrap --simulated-host-root H

   Then apply, using the full `sha256:...` value of `plan_digest` from the plan output:

       python3 -m tools.germinate apply install --system germination-engine --bootstrap --plan-digest <digest> --simulated-host-root H

   The apply must end SATISFIED, and it writes the marker last.
4. **Check:** `python3 -m tools.germinate verify --system germination-engine --simulated-host-root H`. GE-1..4 and GE-8..11 must pass. GE-5..7 show `fail` until `configure` runs, so verify exits 1 at this point. That is expected.
5. **Expected residue, reboot variant only.** After a reboot-variant R1 (halt at lock-leaf, gates-tree or marker-op), an old-boot lock record is expected. Rollback skips lock ops that read as absent under the new boot, so the record stays. It is invisible to `observe`, it does not block the next operation (the step-3 idle precheck passes and the lock can still be taken), and the step-3 re-bootstrap overwrites it.

### E5 (same boot or after a reboot)

1. **Reconcile.** Run the step-1 one-liner again, now after step 2. The result depends on the kill point:
   - **HALTED** (killed after-execute or after-receipt): run `python3 -m tools.germinate rollback --run RID --simulated-host-root H`. It must end ROLLED_BACK, which fully restores the pre-remove state. To retire the engine afterwards, re-run remove; that needs a fresh decommission grant.
   - **SATISFIED** (killed after-manifest or after-record): the remove had finished and the claim is released. Unlink the manual marker (do NOT re-run step 2):

           python3 -c "from pathlib import Path; Path('H/run/postboot-complete.marker').unlink(missing_ok=True)"

     The host is now a clean removed host.
2. **After a reboot:** during rollback, the boot-aware rule (Recovery D15) leaves the step-2 marker in place. It does so only when the marker is byte-exact for the current boot and the op recorded a different boot id. Anything else is drifted, which stops the recovery and pages.

### Repair-only recovery

`repair` re-lays locks, gates and subtrees once the postboot gate is met. It does not re-run the bootstrap, so GE-11 stays degraded afterwards. The GE list is unchanged, and that is expected.

### Never

- Hand-edit WAL or record files.
- Write a marker for a boot other than the current one.
- Skip step 0.
- Run any of this on a live host before T-6376 lands.

## Autonomous-vs-bubble-up D3 placement

- **Simulated tier:** autonomous for Recovery, Watchman and HO once the operator ratifies this SOP. Until then, run it only with Recovery's or Orchestrator's explicit go-ahead.
- **Live host:** bubble-up. There is no live path until T-6376. A live engine remove or update stays gated on T-6376, and this SOP does not lift that.
- **Any `ok: false` at step 0, or any drifted rollback:** STOP and bubble to Recovery.
