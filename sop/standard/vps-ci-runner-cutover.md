# VPS pantheon-config runner cutover

**Status:** Adopted 2026-12-01 by Orchestrator (HO) under msg-3733 principles-as-ratification (below-goal HO-practice procedure; ORG-012: HO authors SOPs). Written for the one-off T-5421 cutover (2026-11-16) and moved here from `sop/remediation/` by T-6870, because it is a how-to procedure, not a recurring failure pattern. Kept for re-installing or rolling back the VPS runner. The operator override-available.

Use this only after the T-5421 bundle has merged and its exact commit has passed
independent review. The installer registers one repository-scoped listener with
only the custom `vps` canary label and leaves its system service disabled and
inactive. It cannot accept ordinary `hvnode` or `light` work before promotion.
Registration credentials travel only as a root-readable `0600` file; never place
them in argv, a ticket, a log, or Telegram.

## Install dark

1. Confirm at least 15 GiB is free and `pantheon-config-vps-runner.service` is
   disabled/inactive.
2. Download an explicit Actions runner release and independently obtain its
   SHA-256. Do not use `latest`.
3. Mint a repository-scoped registration token through the approved credential
   path and write it to a `0600`, single-link regular file.
4. As the D15 system owner, run:

   ```text
   python3 tools/vps_ci_runner_bundle.py execute \
     --runner-version X.Y.Z --runner-sha256 SHA256 \
     --token-file /root/PATH --live-root /
   ```

   The command is transactional for ordinary failures: it removes the exact new
   runner/helper/unit/receipt surface and reloads systemd. On success it still
   does not enable or start the service.

## Prove before soak

1. Dispatch the manual `VPS runner canary`; `vps` is the listener's only custom
   label, so ordinary `hvnode` and `light` jobs cannot match it.
2. Start (do not enable) `pantheon-config-vps-runner.service`. The canary refuses
   unless the effective service identity, slice, 150% CPU quota, 2 GiB memory
   maximum, low CPU/IO weights, nice value, and idle IO class are live.
3. The same canary runs the full unsharded tools suite through `measure`. Preserve
   its JSON log evidence: wall time, sample count, maximum host load, minimum
   available memory/swap, and maximum CPU/memory/IO pressure.
4. While it runs and immediately after it finishes, verify every live seat is
   healthy. A failed suite, a unit restart/OOM, lost seat health, or unacceptable
   host pressure ends the trial: stop the new service and investigate before any
   other job is allowed onto it.

## Promote after evidence

Preserve the canary log's `vps-runner-measurement.json` evidence on T-5421 and
record the post-run seat-health checks. Only then stop the service and use an
already authenticated HO GitHub CLI session to find the one exact runner:

```text
runner_id="$(gh api repos/example-org/pantheon-config/actions/runners \
  -H 'Accept: application/vnd.github+json' \
  -H 'X-GitHub-Api-Version: 2022-11-28' \
  --jq '[.runners[] | select(.name == "pantheon-config-vps") | .id] | if length == 1 then .[0] else error("expected exactly one runner") end')"
gh api -X PUT "repos/example-org/pantheon-config/actions/runners/${runner_id}/labels" \
  -H 'Accept: application/vnd.github+json' \
  -H 'X-GitHub-Api-Version: 2022-11-28' \
  -f 'labels[]=vps' -f 'labels[]=hvnode' -f 'labels[]=light'
custom_labels="$(gh api "repos/example-org/pantheon-config/actions/runners/${runner_id}/labels" \
  -H 'Accept: application/vnd.github+json' \
  -H 'X-GitHub-Api-Version: 2022-11-28' \
  --jq '[.labels[] | select(.type == "custom") | .name] | sort')"
test "${custom_labels}" = '["light","hvnode","vps"]'
```

The PUT replaces the complete custom-label set; naming all three labels in the
same request preserves `vps`. The fresh GET must prove the exact custom set before
the service starts for soak. This API act is the
separate promotion operation: install, first start, and the canary never add an
ordinary lane label. Keep the old hvnode runners online and workflow `runs-on`
labels unchanged, so they remain fallback capacity. Echo cargo/heavy jobs are in
another repository and stay off this listener.

Rollback promotion with the service stopped:

```text
gh api -X DELETE "repos/example-org/pantheon-config/actions/runners/${runner_id}/labels/hvnode" \
  -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28'
gh api -X DELETE "repos/example-org/pantheon-config/actions/runners/${runner_id}/labels/light" \
  -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28'
```

Verify only the `vps` custom label remains. The listener is canary-only again;
ordinary queued jobs continue on the retained hvnode runners. Do not enable the VPS
service or retire/relabel an old runner until the measured canary, promotion, and
seat-health evidence have been recorded on T-5421.
