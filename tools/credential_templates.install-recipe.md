# T-6403: credential templates install recipe (ORG-107 B3, D15 root leg)

Status: DRAFT r2 for Orchestrator (applies) and Recovery (second-seat review before apply). **WRITE ONLY: nothing in this file has been run.** Applying is a root action under D15. Design: `notes/2026-11-10-org-107-b3-templates-design.md`. It extends the B2 install, `tools/credential_proxy.install-recipe.md` (T-6402), whose proxy account, units, config dir and transcript rules are assumed to be in place. T-6516 adds an isolated runner account/unit and two bounded AF_UNIX IPC modules. The proxy remains the only process with AppRole, store, grant, approval, audit, quarantine and authority-state access.

Two statements that bound the scope:

1. **No credential is imported and no template is defined here.** The first real `ssh-private-key` credential and the first real templates (`templates.json` entries) are T-2870. This recipe installs B3 with an **empty** template set, so every run gets `unknown_template` and every template grant gets `unknown_template`.
2. **Nothing is enabled before T-6516's cross-UID verification and T-2870.** On the target host, from the reviewed checkout, the required gate is `PANTHEON_CROSS_UID_REQUIRED=1 python3 -m pytest tools/test_credential_template_runner_ipc.py -k test_runner_uid_cannot_read_proxy_approle_or_authority_state`; the environment flag turns an unavailable Podman/subuid lane into a hard failure rather than a skip. T-6404's B4 red-team identified the shared-UID path that T-6516 closes. The B2 units and the new runner service/socket units stay `disabled`; they are started once, manually, for verification, then stopped.

Transcript rules are B2's (orchestrator is a Claude Code seat, so all tool output and argv land in its on-disk transcript): no secret in stdout or argv. This recipe never touches a credential value, a token, a role_id or a secret_id. The one throwaway key in V3 is generated inside a transient sandbox and deleted by it, and is never a fleet credential.

## Decisions and deviations (Recovery: please challenge)

| Item | Choice | Why |
|---|---|---|
| Code location | The proxy, templates, runner, IPC and runner-service modules are staged **next to** one another in `/opt/pantheon-credential-proxy/`, from reviewed git objects | Both units execute root-installed code, never a seat-writable checkout. The runner service has no proxy config, AppRole or store access. |
| `templates.json` | `/etc/pantheon/credential-proxy/templates.json`, root:root 0644, **empty set first** | Non-secret, PR-reviewed, root-installed under D15, like `credentials.json`. |
| `config.json` | Adds `templates`, `runner_socket` and numeric `runner_peer_uid` | Omitting `templates` still disables B3 exactly. `runner_peer_uid` pins the root socket activator observed through `SO_PEERCRED` (uid 0), not the unprivileged acceptor. A missing/mismatched runner fails closed as `runner_unavailable`; there is no in-process fallback. |
| Runner account/state | `pantheon-cred-runner`, home `/nonexistent`, state `/var/lib/pantheon-credential-template-runner`; root-owned control path `/run/pantheon-credential-template-control/runner.sock` | The runner owns only mirrors, run scratch and bounded replay markers in 0700 state. The socket unit owns the non-runner-writable 0755 control directory and root:`pantheon-cred-runner` 0660 socket, so a compromised runner child can connect but cannot unlink/rebind it; the service accepts only the inherited listener. Both proxy config/state roots are `InaccessiblePaths`; the unit has no `LoadCredential`, AppRole or store configuration. |
| `KillMode=control-group` (explicit) | Added | It is systemd's default, so this changes nothing today. It is written down because B3 starts `ssh-agent` and `git` children: if the proxy dies without cleaning up, stopping the unit must kill every orphaned agent, and an `ExecStop` or `KillMode=process` edit later would silently break that. |
| `TasksMax=256` | Added | Bounds a fork storm from a hostile bundle or remote. The designed worst case is 2 concurrent runs per seat, 8 seats, about 4 processes per run (git, ssh, ssh-add, ssh-agent) = about 64, plus the proxy's threads. |
| `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6` | **Unchanged, and sufficient.** `ssh-agent` and `ssh-add` use `AF_UNIX`; `ssh` uses `AF_INET`/`AF_INET6` | The B2 note about `AF_NETLINK` stands: `getaddrinfo` degrades gracefully without it, but that is **UNVERIFIED** until a real remote resolves. V3 checks resolution of `localhost` only. If a real name fails to resolve at T-2870, adding `AF_NETLINK` is the first thing to try. |
| `PrivateDevices=yes` | **Unchanged.** `/dev/null` (used for `GIT_CONFIG_GLOBAL`, `-F /dev/null`, `core.hooksPath` and every child's stdin) and `/dev/urandom` exist in a private `/dev`. `/dev/tty` doesn't, and `BatchMode=yes` never asks for one | Checked by V3, which runs ssh-keygen, ssh-agent, ssh-add and `ssh -G` inside the same sandbox properties. |
| `MemoryDenyWriteExecute` | **Not added** | B2 doesn't set it and it is untested against Python 3.12's `ssl`/`ctypes`; the new children are `git` and `ssh`, which don't need it either way. Out of scope for B3. |
| `NoNewPrivileges`, `CapabilityBoundingSet=`, `RestrictNamespaces`, `LockPersonality`, `ProtectHome`, `PrivateTmp`, `LimitCORE=0`, `MemorySwapMax=0` | **Unchanged.** None of git, ssh, ssh-agent or ssh-add needs a capability, a namespace, home access or a core file; `MemorySwapMax=0` keeps the agent's key out of swap | The runner service locks the process-wide soft and hard `RLIMIT_CORE` to zero before starting threads; every child inherits that limit without a threaded `preexec_fn`. |
| passwd entry | A distinct locked system user is required. The existing proxy account joins the runner's group only to connect to the 0660 socket; runner state remains 0700 | A compromised git/ssh/ssh-agent child cannot traverse either proxy config or authority state. V3 runs child tools as the runner account. |
| Host keys | Every `host_keys` entry of a GitHub remote must be **byte-identical to a key printed by `https://api.github.com/meta` (`ssh_keys`)**. This is a **blocking** step at install (see "Enabling"), and `templates.json` is not installed until it passes (D11) | The example file carries GitHub's published ed25519 key. That key matched `/meta` when the T-6403 reviewer checked it on 2026-11-10 ("verified 2026-11-10 by the T-6403 reviewer"), but host keys can be rotated, so the check is repeated at install and never skipped on the strength of that date. |

## Recipe

`REPO` is a checkout of pantheon-config. `SHA` is the exact reviewed T-6516 implementation commit recorded on the ticket at review time. `P=/opt/pantheon-credential-proxy` and `C=/etc/pantheon/credential-proxy`.

### Step 0: preflight (root, read-only)
1. B2 is installed per its recipe: `test -f $P/credential_proxy.py && test -d $C && systemctl is-enabled pantheon-credential-proxy.socket` prints `disabled`, and `systemctl is-active pantheon-credential-proxy.service` prints `inactive`.
2. `git -C "$REPO" cat-file -e "$SHA^{commit}"` succeeds, and Recovery has reviewed that exact T-6516 `SHA`.
3. The tools exist where the runner hardcodes them: `test -x /usr/bin/git -a -x /usr/bin/ssh -a -x /usr/bin/ssh-agent -a -x /usr/bin/ssh-add`, and `git --version` reports 2.43 or newer (the runner relies on `--end-of-options` and `index-pack --strict`). Confirm neither the `pantheon-cred-runner` account/group nor either `pantheon-credential-template-runner.{service,socket}` unit exists before first install.
4. Keep the B2 code for rollback: `cp -p $P/credential_proxy.py $P/credential_proxy.py.b2`, and `cp -p $C/config.json $C/config.json.b2`.

### Step 1: stage the code (root)
From git objects, not from a working tree:
```
for f in credential_proxy.py credential_templates.py credential_template_ipc.py credential_template_runner.py credential_template_runner_service.py; do
  git -C "$REPO" show "$SHA:tools/$f" > "$P/$f"
done
chown root:root $P/credential_proxy.py $P/credential_templates.py $P/credential_template_ipc.py $P/credential_template_runner.py $P/credential_template_runner_service.py
chmod 0755 $P/credential_proxy.py $P/credential_template_runner_service.py
chmod 0644 $P/credential_templates.py $P/credential_template_ipc.py $P/credential_template_runner.py
```
The five Python modules and two units are hashed together after step 3; all seven installed objects must match the reviewed commit.

### Step 2: the empty template set and the config key (root)
`$C/templates.json`, root:root 0644. **Empty set: no template is defined here.**
```
{"schema": "pantheon-credproxy-templates/v1", "remotes": {}, "templates": {}}
```
Create the locked runner account, then let the proxy connect to its group-owned socket. This does not grant the runner membership in any proxy group:
```
groupadd --system pantheon-cred-runner
useradd --system --gid pantheon-cred-runner --home-dir /nonexistent --shell /usr/sbin/nologin pantheon-cred-runner
usermod -aG pantheon-cred-runner pantheon-credproxy
systemctl try-restart pantheon-credential-proxy.service
SOCKET_PEER_UID=$(id -u root)
```
`try-restart` is deliberately used here: the clean-install preflight requires the proxy service to be inactive, so this does not start it early, while a repair/replay with an already-running proxy restarts that process so it acquires the new supplementary group before it can use the runner's 0660 socket.

Add these keys to `$C/config.json` next to `"credentials"` (write the decimal value printed by `id -u root`, not the shell token):
```
  "templates": "/etc/pantheon/credential-proxy/templates.json",
  "runner_socket": "/run/pantheon-credential-template-control/runner.sock",
  "runner_peer_uid": SOCKET_PEER_UID,
```
Check it still parses: `python3 -c 'import json; json.load(open("/etc/pantheon/credential-proxy/config.json"))'`.

### Step 3: units (root)
Install both reviewed runner units verbatim and keep them disabled:
```
for u in pantheon-credential-template-runner.service pantheon-credential-template-runner.socket; do
  git -C "$REPO" show "$SHA:tools/systemd/$u" > "/etc/systemd/system/$u"
  chown root:root "/etc/systemd/system/$u"
  chmod 0644 "/etc/systemd/system/$u"
done
sha256sum \
  $P/credential_proxy.py $P/credential_templates.py $P/credential_template_ipc.py \
  $P/credential_template_runner.py $P/credential_template_runner_service.py \
  /etc/systemd/system/pantheon-credential-template-runner.service \
  /etc/systemd/system/pantheon-credential-template-runner.socket
```
Record all seven hashes on the ticket. The service must retain `KillMode=control-group`, private state, both proxy roots in `InaccessiblePaths`, no `LoadCredential`, and no direct-bind argument. The socket unit must retain root ownership, `DirectoryMode=0755`, `SocketMode=0660`, and the fixed control path. The proxy no longer starts git/ssh children. Keep these B4 lines in the proxy unit:
```
KillMode=control-group
TasksMax=256
ProtectProc=invisible
ProcSubset=pid
```
Then `systemctl daemon-reload`, and `systemd-analyze verify /etc/systemd/system/pantheon-credential-proxy.service /etc/systemd/system/pantheon-credential-template-runner.service /etc/systemd/system/pantheon-credential-template-runner.socket` prints nothing. **Do not `enable` or `start` yet.**

### Step 4: verification (root; `start`, never `enable`)
```
systemctl start pantheon-credential-proxy.socket pantheon-credential-proxy-admin.socket
systemctl start pantheon-credential-template-runner.socket
systemctl start pantheon-credential-template-runner.service
```
`A=claude` is a mapped seat account (orchestrator); S is `/run/pantheon-credential-proxy/proxy.sock`.
- **V1 B3 is live and empty.** `sudo -u "$A" curl -sS --unix-socket $S http://credproxy.invalid/v1/templates` prints `{"templates":[]}`. The first request starts the service (socket activation); `systemctl is-active pantheon-credential-proxy.service` is then `active`.
- **V2 every run and template grant is refused.** `sudo -u "$A" curl -sS --unix-socket $S -X POST -H 'Content-Type: application/json' -d '{"template":"tmpl:x/y","params":{}}' http://credproxy.invalid/v1/runs` prints `{"error":"unknown_template"}` (HTTP 403). The same for `/v1/grants` with `{"template":"tmpl:x/y","reason":"T-6403 install verify"}`: `unknown_template`. A grant body that names both `cred` and `template` prints `{"error":"bad_request"}`.
- **V3 the sandbox runs the child tools.** A transient unit with the runner service's sandbox properties starts a throwaway agent and loads a throwaway key (generated inside it, never a fleet key) from stdin, as the runner does:
  ```
  systemd-run --wait --collect --pipe -p User=pantheon-cred-runner -p PrivateDevices=yes -p PrivateTmp=yes \
    -p ProtectHome=yes -p ProtectSystem=strict -p NoNewPrivileges=yes -p CapabilityBoundingSet= \
    -p RestrictAddressFamilies="AF_UNIX AF_INET AF_INET6" -p RestrictNamespaces=yes -p LockPersonality=yes \
    -p LimitCORE=0 -p RuntimeDirectory=t6403-probe -p RuntimeDirectoryMode=0700 /bin/sh -c '
      set -eu; d=/run/t6403-probe; export HOME=$d PATH=/usr/bin:/bin
      ssh-keygen -q -t ed25519 -N "" -C t6403-probe -f $d/probekey
      ssh-agent -D -a $d/sock >/dev/null 2>&1 & a=$!
      i=0; while [ ! -S $d/sock ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
      SSH_AUTH_SOCK=$d/sock ssh-add -t 30 - < $d/probekey
      SSH_AUTH_SOCK=$d/sock ssh-add -l | grep -c ED25519
      ssh -F /dev/null -G localhost >/dev/null && echo ssh-starts
      getent hosts localhost >/dev/null && echo resolves
      git --version
      kill $a; rm -f $d/probekey $d/probekey.pub'
  ```
  Expected: `Identity added: (stdin)`, `1`, `ssh-starts`, `resolves` and the git version. The unit's `RuntimeDirectory` removes `$d` afterwards. Any `Permission denied`, `Operation not permitted` or `Address family not supported` is a hardening problem to report before enabling anything.
- **V4 B3 can be switched off.** Remove the `templates` key from `config.json`, `systemctl restart pantheon-credential-proxy.service`, then `curl ... /v1/templates` prints `{"error":"templates_disabled"}` (HTTP 404) and `/v1/whoami` still answers. Restore the key and restart.
- **V5 a bad templates file fails closed.** Put `{}` in `$C/templates.json`, `systemctl restart pantheon-credential-proxy.service` leaves the unit failed, and the audit log has a `config_rejected` line naming `templates file: wrong schema`. Restore the file from step 2, restart, and re-run V1.
- **V6 the audit log has the startup line and no value.** `sudo -u "$A" tail -n 5 /var/log/pantheon-credential-proxy/audit.jsonl` shows `startup` and the V2 refusals (`grant_denied` with `error: unknown_template`).
- **V7 state and control are separated.** `/var/lib/pantheon-credential-template-runner/{runs,mirrors,replay}` are mode 0700 under `pantheon-cred-runner`; `sudo -u pantheon-cred-runner test -r /etc/pantheon/credential-proxy` and the same check for `/var/lib/pantheon-credential-proxy` are false. `/run/pantheon-credential-template-control` is root-owned 0755 and its socket is root:`pantheon-cred-runner` 0660. `sudo -u pantheon-cred-runner test ! -w /run/pantheon-credential-template-control` succeeds (the verification never attempts to unlink the live socket); the proxy cannot read runner state. The proxy state contains no `runs` or `mirrors` directory.
- **V8 hardening score didn't regress.** `systemd-analyze security pantheon-credential-proxy.service --no-pager`: the overall score is the same as or better than the B2 recording on that ticket.

Then stop everything and leave it disabled:
```
systemctl stop pantheon-credential-proxy.socket pantheon-credential-proxy-admin.socket pantheon-credential-proxy.service pantheon-credential-template-runner.service pantheon-credential-template-runner.socket
systemctl is-enabled pantheon-credential-proxy.socket pantheon-credential-proxy-admin.socket pantheon-credential-template-runner.socket   # all: disabled
```

### Enabling (NOT part of this recipe)
`systemctl enable --now` of the two proxy sockets and the runner socket happens only after the reviewed T-6516 cross-UID lane clears on the target host **and** T-2870 has a reviewed first `credentials.json` entry (an `ssh-private-key`, value stored in OpenBao by the operator's route) and a reviewed `templates.json`. From the exact reviewed checkout, run:
```
PANTHEON_CROSS_UID_REQUIRED=1 python3 -m pytest tools/test_credential_template_runner_ipc.py -k test_runner_uid_cannot_read_proxy_approle_or_authority_state
```
The command must pass with no skip; if Podman or the subuid/subgid mappings are unavailable, the environment flag makes the test fail. Record the tested commit and result on T-6516 before enabling anything. Until then the install stays stopped and disabled.

**BLOCKING gate: GitHub host-key verification (D11).** Before any non-empty `templates.json` is installed (T-2870 and every later change), and again before enabling, run this on the host that will serve it. The proxy pins these keys and does no trust-on-first-use, so a wrong key either breaks every run or trusts an impostor.
```
umask 077
curl -fsS https://api.github.com/meta | jq -r '.ssh_keys[]' | sort > /root/gh-meta-hostkeys.txt
jq -r '.remotes[] | select(.host == "github.com") | .host_keys[]' /path/to/candidate/templates.json | sort > /root/tpl-hostkeys.txt
test -s /root/gh-meta-hostkeys.txt && test -s /root/tpl-hostkeys.txt && echo "have both lists"
comm -13 /root/gh-meta-hostkeys.txt /root/tpl-hostkeys.txt
echo "unmatched=$(comm -13 /root/gh-meta-hostkeys.txt /root/tpl-hostkeys.txt | wc -l)"
rm -f /root/gh-meta-hostkeys.txt /root/tpl-hostkeys.txt
```
Expected output: `have both lists`, then **no key lines at all**, then `unmatched=0`. Any key line printed, or `unmatched` above 0, or no `have both lists`, **stops the install**: `templates.json` is not installed until every `host_keys` entry of every GitHub remote is byte-identical to a line from `/meta`. Record the `/meta` fetch time and `unmatched=0` on the ticket. (A non-GitHub remote needs the equivalent check against that provider's published key, recorded the same way.)

D15 live-seat note: this recipe touches no running seat (the daemon is stopped and disabled, and no seat's group membership or session changes). When enabling is eventually approved, inform each seat that gains a template grant path before the first grant.

## Rollback (before any credential is stored)
1. `systemctl stop pantheon-credential-proxy.socket pantheon-credential-proxy-admin.socket pantheon-credential-proxy.service pantheon-credential-template-runner.service pantheon-credential-template-runner.socket`.
2. Restore the B2 files: `cp -p $P/credential_proxy.py.b2 $P/credential_proxy.py` and `cp -p $C/config.json.b2 $C/config.json`.
3. Return to the assumed B2 baseline exactly: remove the B3 `credential_templates.py` and `credential_template_runner.py` modules, the T-6516 `credential_template_ipc.py` and `credential_template_runner_service.py` additions, `$C/templates.json`, the two `.b2` backups after restoration, and both `/etc/systemd/system/pantheon-credential-template-runner.{service,socket}` units. The fifth staged module, `credential_proxy.py`, was restored in step 2; do not delete it.
4. Run `systemctl daemon-reload`; the B4 hardening lines in the proxy unit remain in place.
5. After verifying the unit is stopped: remove `/var/lib/pantheon-credential-template-runner` (only mirrors, run scratch and non-secret replay markers), run `gpasswd -d pantheon-credproxy pantheon-cred-runner`, then `userdel pantheon-cred-runner`. Finally run `if getent group pantheon-cred-runner >/dev/null; then groupdel pantheon-cred-runner; fi`: this handles both `userdel` policies (auto-remove or retain a same-name primary group) without hiding a real `groupdel` failure.
6. Confirm `systemctl is-enabled` of all three sockets is `disabled`.

The full rollback already stops the proxy before removing its supplementary group. If a partial rollback instead keeps the B2 proxy service running while removing `pantheon-credproxy` from `pantheon-cred-runner`, restart `pantheon-credential-proxy.service` immediately after `gpasswd -d` so the live process drops the removed group.

Dropping only B3 while keeping B2 running is step 2 (config only: delete the `templates` key and restart); that is V4's switch-off.

## Verification checklist (Recovery, for the second-seat review)
- [ ] `SHA` is the reviewed commit, and all seven staged hashes (five Python modules plus two units) match the corresponding `git show "$SHA:tools/<file>" | sha256sum`.
- [ ] `templates.json` is the empty set, so no template and no credential is defined (T-2870 stays open).
- [ ] V1-V8 each produced the expected output above; V3 shows no sandbox denial.
- [ ] The units are stopped and `disabled` at the end; T-2870 has not enabled a real template path.
- [ ] The proxy retains the B4 hardening lines; the runner service has the reviewed account, 0700 private state, inherited-listener-only startup, `InaccessiblePaths` and no `LoadCredential`; the socket unit has the root-owned 0755 control directory and 0660 group socket; no directive was weakened.
- [ ] **BLOCKING:** for any non-empty `templates.json`, the host-key gate in "Enabling" printed `have both lists` and `unmatched=0` (every GitHub `host_keys` entry byte-identical to a key from `https://api.github.com/meta`), with the fetch time recorded on the ticket. The empty set installed here has no keys to check; the gate applies at T-2870.
- [ ] No secret appears in any transcript or log, and the V3 probe key left nothing behind.

## Notes for the reviewer
- **Cross-UID boundary.** The runner authenticates the proxy with `SO_PEERCRED`; the proxy authenticates the root socket activator (the measured peer of a systemd-created listener) and protected pathname with `SO_PEERCRED` before VALUE transport. The unprivileged service refuses direct bind. One connection carries one bound run and one bounded VALUE; disconnect/CANCEL kills every tracked process group. The runner has no AppRole, approval/store path or proxy authority state, and children inherit no control descriptor.
- **Mirror hygiene (S1).** A push run writes a `credproxy-dirty` marker in the mirror before it imports any seat bytes. Unless the push landed (then `refs/heads/<branch>` is set to the pushed commit, so those objects are upstream truth), the run deletes `refs/incoming/<run_id>` and runs `git gc --prune=now` under the mirror lock, then clears the marker. A run that finds the marker at the start (a crash) prunes first. So at import time the mirror holds only objects reachable from upstream tips, and a bundle cannot link to, or build on, another seat's refused objects. The cost is a repack of the mirror on every refused push; watch push latency, lock waits and `/var/lib/pantheon-credential-template-runner/mirrors` in the first live weeks. The settle-time prune after a refused push runs outside the run's supervision, can take up to 15 minutes (`PRUNE_S`) on a large mirror and **cannot be killed by a revoke**, while every other fetch or push on that remote waits for the lock, so a long prune shows up as push latency and lock waits (`gc.auto=0` is set on every git call, so nothing else repacks).
- **Pushes can land after a lease ends.** If a lease dies after the push process has launched, the audit record carries `pushed` with `pushed_confirmed: false` ("may have landed"); the credential is never used after revoke or expiry to find out. A push that ends normally is recorded exactly (`pushed_confirmed: true`).
- **Remote host keys.** `known_hosts` is written from `host_keys` only, with no trust on first use. For port 22 the line is a bare `host key`; for any other port it is `[host]:port key`.

## Follow-ups (not in this recipe)
SHA-256 repositories; the deferred templates (`forgejo-create-pull-mirror`, `remote-power-cycle`, `gh-repo-create`); migrating callers (T-2870).
