# Credential notification relay — disabled-first installation recipe (T-6504)

This recipe is an operator surface, not an activation. The repository service and timer
remain inert until an HO follows the applicable gate below, performs a supervised first fire,
and enables the timer. The relay runs as Orchestrator (`claude`), never as `pantheon-credproxy`, and
uses `usage_monitor`'s credential-proxy sender; it does not receive a Telegram bot token.

`REPO` is a clean pantheon-config checkout. `SHA` is the reviewed commit on `main`.
All installed bytes must be extracted with `git show "$SHA:<path>"`, not copied from a
working tree. The commands below are intentionally not run by this ticket.

## CURRENT HOST resume gate — run this first

Orchestrator already completed the group, modes, drop-in and proxy restart on this host. **Do not run
the generic root migration/install/restart sections again here.** Verify that completed state
read-only:

```sh
getent group pantheon-credproxy-notify
id claude
id pantheon-credproxy
stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy
stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify
systemctl cat pantheon-credential-proxy.service
systemctl is-active pantheon-credential-proxy.service
```

The checks must show both accounts in `pantheon-credproxy-notify`, state/spool modes `0710` and
`2770`, the reviewed `20-notify-relay.conf`, and an active proxy. On this host, skip from here to
**Archive the validated automatic-grant backlog**, then continue in order through the
user-account preflight and supervised first fire. Do not restart the proxy a second time.

The generic root sections below are only for a different host that has not completed those
steps.

## Preflight and backups (root)

Verify `SHA` is on `origin/main`, the proxy is healthy, and take the backups:

```sh
git -C "$REPO" merge-base --is-ancestor "$SHA" origin/main
systemctl is-active pantheon-credential-proxy.service
TS=$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 /root/t6504-$TS
cp -a /opt/pantheon-credential-proxy/credential_proxy.py \
  /etc/systemd/system/pantheon-credential-proxy.service /root/t6504-$TS/
```

Record `TS`; rollback uses that exact directory.

## Narrow spool access and reviewed bytes (root)

The existing clients group remains the socket boundary. A second group owns only the
value-free notification spool, so no other seat gains write access and Orchestrator gains no
read access to grants, requests, acquisitions, or AppRole material.

Pick exactly one branch.

**Fresh install.** The base proxy recipe (`tools/credential_proxy.install-recipe.md`) already
created the group, both memberships and the 2770 spool. This branch only checks them:

```sh
getent group pantheon-credproxy-notify | grep -q . || { echo "base install missing the notify group"; exit 1; }
id -nG claude | tr ' ' '\n' | grep -qx pantheon-credproxy-notify || exit 1
id -nG pantheon-credproxy | tr ' ' '\n' | grep -qx pantheon-credproxy-notify || exit 1
```

**Existing install migration.** The proxy was installed before this change, so the group does
not exist and the state directory is still 0700. Check for group bits BEFORE the directory
mode changes (`ls -la /var/lib/pantheon-credential-proxy`: every file must be 0600 or 0400,
none may carry group bits), then create the group, memberships and spool:

```sh
ls -la /var/lib/pantheon-credential-proxy
getent group pantheon-credproxy-notify >/dev/null || groupadd --system pantheon-credproxy-notify
usermod -aG pantheon-credproxy-notify claude
usermod -aG pantheon-credproxy-notify pantheon-credproxy
install -d -m 0710 -o pantheon-credproxy -g pantheon-credproxy-clients \
  /var/lib/pantheon-credential-proxy
install -d -m 2770 -o pantheon-credproxy -g pantheon-credproxy-notify \
  /var/lib/pantheon-credential-proxy/notify
```

For both branches, verify the spool mode AFTER the `install -d` above, never before it:

```sh
test "$(stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify)" = \
  "2770 pantheon-credproxy:pantheon-credproxy-notify"
```

Then install the reviewed bytes:

```sh
find /var/lib/pantheon-credential-proxy/notify -maxdepth 1 -type f -name '*.json' \
  -exec chown pantheon-credproxy:pantheon-credproxy-notify {} + \
  -exec chmod 0660 {} +
git -C "$REPO" show "$SHA:tools/credential_proxy.py" \
  | install -m 0755 -o root -g root /dev/stdin /opt/pantheon-credential-proxy/credential_proxy.py
install -d -m 0755 /etc/systemd/system/pantheon-credential-proxy.service.d
git -C "$REPO" show \
  "$SHA:tools/systemd/pantheon-credential-proxy.service.d/20-notify-relay.conf" \
  | install -m 0644 -o root -g root /dev/stdin \
      /etc/systemd/system/pantheon-credential-proxy.service.d/20-notify-relay.conf
```

The reviewed drop-in clears the original 0700 `ExecStartPre`, installs the spool as 2770,
sets `StateDirectoryMode=0710`, and adds only the dedicated supplementary group. On a different
host following this generic migration path, run `systemd-analyze verify`, then restart the proxy
once. Verify its data and admin
sockets retain their prior modes, every non-notify state file remains `0600`, the notify
directory is `2770 pantheon-credproxy:pantheon-credproxy-notify`, and a newly generated
dummy/no-secret notification is `0660` in that group. Before the proxy restart makes the
`0710` `StateDirectoryMode` live, run `ls -la /var/lib/pantheon-credential-proxy` and confirm no
file there carries group bits: everything must be 0600 or 0400, except `notify/`, which is
2770 `pantheon-credproxy:pantheon-credproxy-notify`. Do not enable the relay yet.

## Archive the validated automatic-grant backlog (root, T-7288)

The spool already holds undelivered records from before the relay existed (148 on 2026-11-25,
nearly all automatic grants). Archive only records that pass the complete producer/relay contract
for an automatic `grant_issued` record. Immediate-class records stay in the spool for the
supervised first fire. One operation snapshots the candidate names, keeps each validated inode
open through its move, and rolls every move back if a candidate changes or any other step fails.
A newly arrived name is not part of that snapshot and stays in the spool.

On this host this archive is the only root mutation left. Run it while the relay timer is not
enabled and no relay service is running:

```sh
set -eu
python3 - /var/lib/pantheon-credential-proxy/notify \
  /var/lib/pantheon-credential-proxy/notify-archive-$(date -u +%Y%m%dT%H%M%SZ) <<'PY'
from datetime import datetime
import json
import os
import re
import stat
import sys

spool, archive = sys.argv[1:]
producer_name = re.compile(r"^[0-9]{20}-[0-9]{6}-grant_issued[.]json$")
seat_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
cred_re = re.compile(r"^(?:cred|tmpl):[a-z0-9][a-z0-9-]{0,47}/[a-z0-9][a-z0-9-]{0,47}$")
grant_re = re.compile(r"^g_[0-9a-f]{24}$")
keys = {"schema", "event", "seat", "cred", "decision", "ttl_s", "reason", "ts", "grant_id"}
maximum = 16 * 1024

def validate(doc):
    if not isinstance(doc, dict) or set(doc) != keys:
        raise ValueError("bad notify schema")
    if doc["schema"] != "pantheon-credproxy-notify/v1" or doc["event"] != "grant_issued":
        raise ValueError("not a grant notification")
    if (not isinstance(doc["seat"], str) or not seat_re.fullmatch(doc["seat"])
            or not isinstance(doc["cred"], str) or not cred_re.fullmatch(doc["cred"])
            or doc["decision"] != "auto"
            or type(doc["ttl_s"]) is not int or not 0 < doc["ttl_s"] <= 72 * 3600
            or not isinstance(doc["reason"], str) or not doc["reason"] or len(doc["reason"]) > 200
            or not isinstance(doc["grant_id"], str) or not grant_re.fullmatch(doc["grant_id"])
            or not isinstance(doc["ts"], str) or len(doc["ts"]) > 40):
        raise ValueError("bad grant fields")
    datetime.fromisoformat(doc["ts"].replace("Z", "+00:00"))

opened = []
moved = []
made_archive = False
try:
    with os.scandir(spool) as entries:
        names = sorted(entry.name for entry in entries
                       if entry.name.endswith("-grant_issued.json"))
    for name in names:
        if not producer_name.fullmatch(name):
            raise ValueError(f"bad producer filename: {name}")
        source = os.path.join(spool, name)
        before = os.stat(source, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            raise ValueError(f"unsafe candidate: {name}")
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened.append((name, fd))
        current = os.fstat(fd)
        if ((current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)
                or not stat.S_ISREG(current.st_mode) or current.st_size > maximum):
            raise ValueError(f"raced candidate: {name}")
        raw = os.read(fd, maximum + 1)
        if len(raw) != current.st_size:
            raise ValueError(f"raced candidate: {name}")
        validate(json.loads(raw.decode("utf-8")))

    os.mkdir(archive, 0o700)
    os.chmod(archive, 0o700)
    made_archive = True
    for name, fd in opened:
        source = os.path.join(spool, name)
        destination = os.path.join(archive, name)
        expected = os.fstat(fd)
        current = os.stat(source, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError(f"candidate changed before move: {name}")
        os.rename(source, destination)
        moved.append((source, destination, expected.st_dev, expected.st_ino))
        archived = os.stat(destination, follow_symlinks=False)
        if (archived.st_dev, archived.st_ino) != (expected.st_dev, expected.st_ino):
            if os.path.lexists(source):
                raise RuntimeError(f"cannot restore changed candidate: {name}")
            os.rename(destination, source)
            moved.pop()  # the mismatch path restored this move itself
            raise ValueError(f"candidate changed during move: {name}")
    with os.scandir(archive) as entries:
        archived_names = sorted(entry.name for entry in entries)
    if archived_names != names:
        raise ValueError("archive completeness check failed")
except BaseException:
    for source, destination, device, inode in reversed(moved):
        try:
            archived = os.stat(destination, follow_symlinks=False)
            if (archived.st_dev, archived.st_ino) != (device, inode) or os.path.lexists(source):
                raise RuntimeError(f"cannot safely restore {os.path.basename(source)}")
            os.rename(destination, source)
        except OSError as error:
            raise RuntimeError(f"archive rollback failed for {os.path.basename(source)}") from error
    if made_archive:
        os.rmdir(archive)
    raise
finally:
    for _, fd in opened:
        os.close(fd)

print("archived automatic grants:", len(moved))
PY
python3 - <<'PY'
import os

spool = "/var/lib/pantheon-credential-proxy/notify"
with os.scandir(spool) as entries:
    remaining = sorted(entry.name for entry in entries if entry.name.endswith(".json"))
if any(name.endswith("-grant_issued.json") for name in remaining):
    raise SystemExit("post-archive check failed: automatic-grant candidate remains")
print("remaining immediate/post-archive JSON:", len(remaining))
for name in remaining:
    print(name)
PY
```

The controlled operation validates the complete relay contract before it creates the archive.
It then inode-checks every rename against the still-open validated file and restores every prior
move if anything changes or fails. Its final name-set check proves the snapshot was archived
completely. The following inventory exposes any post-snapshot arrival and lists the
immediate-class JSON left for supervised delivery. No shell glob is used. `*.rejected`
quarantine files are not touched. The archive is root-only (0700) and stays outside the spool,
so the relay never sees it.

To replay an archive, type its exact timestamp in every literal path below; do not introduce an
archive-path variable. The guard must show the expected root-only directory. Replay snapshots
every archive name and refuses before any ownership change if even one destination name exists.
It creates and verifies each independent bounded copy under a unique staging name inside the
root-only archive, then publishes the complete inode with an atomic no-clobber link. The original
archive record remains independent recovery evidence. Replay never deletes a spool path: a later
failure may leave a safe partial publication, reports a complete current reconciliation of
confirmed, changed/visible and missing destinations, and halts activation for operator inventory.
Files return with the proxy owner/group and mode:

```sh
set -eu
test "$(stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify-archive-YYYYMMDDTHHMMSSZ)" = \
  '700 root:root'
python3 - /var/lib/pantheon-credential-proxy/notify-archive-YYYYMMDDTHHMMSSZ \
  /var/lib/pantheon-credential-proxy/notify <<'PY'
import grp
import os
import pwd
import re
import secrets
import stat
import sys

archive, spool = sys.argv[1:]
producer_name = re.compile(r"^[0-9]{20}-[0-9]{6}-grant_issued[.]json$")
with os.scandir(archive) as entries:
    names = sorted(entry.name for entry in entries)
if any(not producer_name.fullmatch(name) for name in names):
    raise SystemExit("replay refused: archive contains an unexpected name")
collisions = [name for name in names if os.path.lexists(os.path.join(spool, name))]
if collisions:
    raise SystemExit(f"replay refused before any change: {len(collisions)} name collision(s)")

uid = pwd.getpwnam("pantheon-credproxy").pw_uid
gid = grp.getgrnam("pantheon-credproxy-notify").gr_gid
maximum = 16 * 1024
staging = []
associations = []
try:
    for name in names:
        source = os.path.join(archive, name)
        destination = os.path.join(spool, name)
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            expected = os.fstat(source_fd)
            if not stat.S_ISREG(expected.st_mode) or expected.st_size > maximum:
                raise ValueError(f"unsafe archived record: {name}")
            chunks = []
            total = 0
            while True:
                chunk = os.read(source_fd, min(4096, maximum + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > maximum:
                    raise ValueError(f"oversized archived record: {name}")
            after = os.fstat(source_fd)
            if ((after.st_dev, after.st_ino, after.st_size)
                    != (expected.st_dev, expected.st_ino, expected.st_size)
                    or total != expected.st_size):
                raise ValueError(f"archive source changed during replay: {name}")
        finally:
            os.close(source_fd)

        stage = os.path.join(archive, f".replay-stage-{os.getpid()}-{secrets.token_hex(8)}.tmp")
        stage_fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                           | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        staging.append(stage)  # root-only name: safe to clean even if the first fstat fails
        try:
            stage_info = os.fstat(stage_fd)
            if not stat.S_ISREG(stage_info.st_mode) or stage_info.st_size != 0:
                raise ValueError(f"unsafe replay staging file: {name}")
            view = memoryview(b"".join(chunks))
            while view:
                written = os.write(stage_fd, view)
                if written <= 0:
                    raise OSError("short replay write")
                view = view[written:]
            copied = os.fstat(stage_fd)
            if ((copied.st_dev, copied.st_ino) != (stage_info.st_dev, stage_info.st_ino)
                    or copied.st_size != total):
                raise OSError(f"incomplete replay copy: {name}")
            os.fchown(stage_fd, uid, gid)
            os.fchmod(stage_fd, 0o660)
            os.fsync(stage_fd)
        finally:
            os.close(stage_fd)

        associations.append((name, stage, destination, stage_info.st_dev, stage_info.st_ino))
        os.link(stage, destination, follow_symlinks=False)  # atomic no-clobber publication
    for stage in list(staging):
        os.unlink(stage)  # root-only archive name; never unlink a group-writable spool path
        staging.remove(stage)
    with os.scandir(archive) as entries:
        if sorted(entry.name for entry in entries) != names:
            raise ValueError("replay archive completeness check failed")
except BaseException as failure:
    confirmed = []
    changed = []
    missing = []
    for name, stage, destination, device, inode in associations:
        try:
            visible = os.stat(destination, follow_symlinks=False)
        except FileNotFoundError:
            missing.append(name)
        except OSError:
            changed.append(name + " (unreadable)")
        else:
            if (visible.st_dev, visible.st_ino) == (device, inode):
                confirmed.append(name)
            else:
                changed.append(name)

    cleanup_failed = []
    for stage in staging:
        try:
            os.unlink(stage)  # safe: archive is 0700 root:root
        except OSError:
            cleanup_failed.append(os.path.basename(stage))
    confirmed_text = ", ".join(confirmed) if confirmed else "(none)"
    changed_text = ", ".join(changed) if changed else "(none)"
    missing_text = ", ".join(missing) if missing else "(none)"
    cleanup_text = (f"; staging cleanup failed: {', '.join(cleanup_failed)}"
                    if cleanup_failed else "")
    raise RuntimeError(f"replay halted; confirmed publications {len(confirmed)}: {confirmed_text}; "
                       f"changed/visible destinations {len(changed)}: {changed_text}; "
                       f"missing destinations {len(missing)}: {missing_text}{cleanup_text}") from failure

print("replayed automatic grants:", len(associations))
PY
find /var/lib/pantheon-credential-proxy/notify -maxdepth 1 -type f -name '*.json' -printf '%f\n'
```

The replay intentionally leaves the archive and every original record in place. Inventory it and
the spool with exact typed-out paths, supervise delivery, and retain it until the operator has
verified the replayed records. If replay fails, do not start or enable the relay: use the reported
confirmed, changed/visible and missing destination names plus both inventories to resolve the
partial publication first. The reconciliation describes current names and inodes, not unprovable
prior history. To delete only after verification, repeat the root/mode `stat` guard above, then use
the exact literal timestamp in both commands (never a variable or wildcard):

```sh
find /var/lib/pantheon-credential-proxy/notify-archive-YYYYMMDDTHHMMSSZ -maxdepth 1 \
  -type f -name '*-grant_issued.json' -delete
rmdir -- /var/lib/pantheon-credential-proxy/notify-archive-YYYYMMDDTHHMMSSZ
```

## OnFailure route preflight (as `claude`)

The relay service names `OnFailure=pantheon-unit-failure-alert@%n.service`. That template is
"Recovery-only today; install per account", so check it exists for the `claude` user and install it
from the reviewed bytes if not. Without it the one escalation silently goes nowhere.

```sh
systemctl --user cat pantheon-unit-failure-alert@.service >/dev/null 2>&1 \
  || ls ~/.config/systemd/user/pantheon-unit-failure-alert@.service >/dev/null 2>&1 \
  || {
    install -d -m 0755 ~/.config/systemd/user
    git -C "$REPO" show "$SHA:tools/systemd/pantheon-unit-failure-alert@.service" \
      > ~/.config/systemd/user/pantheon-unit-failure-alert@.service
    systemctl --user daemon-reload
  }
systemctl --user cat pantheon-unit-failure-alert@.service   # must now print the unit
```

Do not enable or start it; `OnFailure=` activates it.

## Install disabled and supervised first fire (as `claude` unless marked root)

```sh
install -d -m 0755 ~/.config/systemd/user
git -C "$REPO" show "$SHA:tools/systemd/pantheon-credential-notify-relay.service" \
  > ~/.config/systemd/user/pantheon-credential-notify-relay.service
git -C "$REPO" show "$SHA:tools/systemd/pantheon-credential-notify-relay.timer" \
  > ~/.config/systemd/user/pantheon-credential-notify-relay.timer
systemctl --user daemon-reload
systemctl --user is-enabled pantheon-credential-notify-relay.timer  # disabled
systemctl --user start pantheon-credential-notify-relay.service
systemctl --user show pantheon-credential-notify-relay.service -p Result -p ExecMainStatus
```

If the post-archive inventory shows no immediate-class records and no new records arrive before
the supervised fire, that fire sends nothing. Otherwise it must deliver the remaining immediate
records and leave automatic grants for their digest. In either case it finishes `Result=success`,
`ExecMainStatus=0`, leaving no credential value in the journal; a no-op second fire sends nothing.
Automatic grants go out as ONE daily digest at the fixed 14:00 UTC window, or earlier when 150
are pending. Approval requests and outcomes, value reflections, rejection reports and audit
failures stay immediate.

Then, still before the timer is enabled, prove the OnFailure route with a supervised forced
failure. Tell Recovery first, because this raises one real alert. `systemd-run` applies no `%`
specifier expansion to `-p` properties, so the instance name is spelled out (the alert instance
is the failed unit's full name, `t6504-onfailure-probe.service`):

```sh
if systemd-run --user --unit=t6504-onfailure-probe --wait --collect \
  -p OnFailure=pantheon-unit-failure-alert@t6504-onfailure-probe.service.service /bin/false; then
  echo "forced failure did not fail"; exit 1
fi
journalctl --user -u 'pantheon-unit-failure-alert@t6504-onfailure-probe.service.service' -n 20 --no-pager
```

`systemd-run` must exit non-zero, and the journal must show the alert unit ran for
`t6504-onfailure-probe.service`. Only after all of those checks may the HO run:

```sh
systemctl --user enable --now pantheon-credential-notify-relay.timer
```

The tool retries a failed send on the next fire. The second consecutive ineffective fire fails
once (the only escalation of the episode, via the unit's `OnFailure` route), then suppresses
sends. While suppressed it re-probes when new immediate-class spool entries or new
`notify_failed` audit rows arrive, or 60 minutes after the last attempt. Digest-class arrivals do
not trigger freshness. A successful re-probe ends the episode and notes "relay recovered after N min
suppressed". A failed re-probe exits 0 and does not escalate again. Other failures (corrupt
state, unreadable, missing or non-directory spool, unreadable audit, lock, quarantine, state write)
escalate once per condition, then log quietly. A condition is forgotten only after 3 consecutive
clean cycles, so a flapping fault does not re-page on every flip. Exception: if the state file
cannot be written at all, no marker can be remembered, so every fire exits 1 until an operator
repairs it; audit-derived notices are held (not repeated) and spool entries still deliver once
each. A corrupt state file is moved aside as
`state.json.corrupt-<ts>` and the audit tail restarts at end of file, so removing the state file
never replays history. A spool entry the relay cannot read, validate or render is renamed
`<name>.rejected` in the spool and reported once by name and reason. Accumulated `.rejected`
files are evidence: an operator reviews them, then deletes them.

## Rollback

Disable the user timer first. Restore the exact backed-up proxy code and unit, reload and
restart the proxy, then restore the state directory to `0700` only after moving any pending
spool JSON to a root-owned `0700` recovery directory. Remove the user units and relay state,
then remove both accounts from the relay group and delete the group.

```sh
systemctl --user disable --now pantheon-credential-notify-relay.timer
rm -f ~/.config/systemd/user/pantheon-credential-notify-relay.service \
  ~/.config/systemd/user/pantheon-credential-notify-relay.timer
systemctl --user daemon-reload
# root: remove /etc/systemd/system/pantheon-credential-proxy.service.d/20-notify-relay.conf
# root: restore /root/t6504-$TS/{credential_proxy.py,pantheon-credential-proxy.service}
# root: systemctl daemon-reload && systemctl restart pantheon-credential-proxy.service
# root: gpasswd -d claude pantheon-credproxy-notify
# root: gpasswd -d pantheon-credproxy pantheon-credproxy-notify
# root: groupdel pantheon-credproxy-notify
rm -rf ~/.local/state/pantheon/credential-notify-relay
```

Rollback never deletes an undelivered spool record. Archive or replay it before restoring
the private proxy-only directory mode.
