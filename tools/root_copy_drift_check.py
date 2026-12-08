#!/usr/bin/env python3
"""root_copy_drift_check.py — T-6424 (Fable audit 1 F-16): merge != install for ROOT copies.

Root-owned units run copies under /usr/local (sbin scripts, the vps-backup mirror-leg lib),
never the claude-writable checkout. A merge changes the repo; the live copy stays old until
someone with root reinstalls it, and nothing says so. The audit on 2026-11-10 found the
codex-recovery broker, the OOM killer, the OOM shield, sysorch_restart and the backup lib's
remote_resolve.py all behind their merged sources.

Each run compares every MANIFEST entry with its tracked source, using
backup_staleness_check.installed_copy_drift: O_NOFOLLOW read, regular file, owned by root,
no group/other write bit, byte-identical. It also lists any /usr/local/{sbin,lib} file that
is neither in the manifest nor a .bak*/__pycache__/python3.x leftover ("unmapped": installed
by hand with no tracked source).

Alerting is transition-only (cadence SOP). One alert covers every finding that is NEW since
the last run, routed by route_failure_alert (T-4399) to the seat that can
reinstall. A finding that persists stays silent, and one that clears re-arms. An
alert that fails to send is not recorded, so the next run retries it. Exit 0 always: the alert
is the output (a non-zero exit would add an OnFailure alert about the monitor itself).
Long-term home: install via germination (T-5229).

Usage: root_copy_drift_check.py [--dry-run] [--json] [--state-dir DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.backup_staleness_check import installed_copy_drift  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
_DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "pantheon"
_STATE_NAME = "root-copy-drift.json"
SCAN_DIRS = ("usr/local/sbin", "usr/local/lib")
_IGNORED = re.compile(r"(\.bak[^/]*$|/__pycache__/|^usr/local/lib/python3[^/]*/)")


@dataclass(frozen=True)
class Entry:
    installed: str           # absolute path of the root-owned copy
    source: str              # repo-relative tracked source
    sop_heading: str | None = None   # source is the ```bash block under this "### `...`" heading


MANIFEST: tuple[Entry, ...] = (
    Entry("/usr/local/sbin/codex-recovery", "tools/codex_recovery.py"),
    Entry("/usr/local/sbin/pantheon-claude-exe-sync", "tools/claude_exe_sync.py"),
    Entry("/usr/local/sbin/pantheon-vps-state-backup", "tools/vps_state_backup.sh"),
    Entry("/usr/local/sbin/pantheon-mailer-backup-encrypt", "tools/mailer_backup_encrypt.sh"),  # T-7875
    Entry("/usr/local/lib/pantheon-mailer-backup/t7875-mailer-backup.pub.asc", "tools/keys/t7875-mailer-backup.pub.asc"),
    Entry("/usr/local/sbin/pantheon_oom_killer.py", "tools/oom/pantheon_oom_killer.py"),
    Entry("/usr/local/sbin/pantheon_oom_shield.sh", "tools/pantheon_oom_shield.sh"),
    Entry("/usr/local/sbin/pantheon-oom-release", "tools/oom/pantheon-oom-release"),  # T-6685
    Entry("/usr/local/sbin/pantheon_reboot_backoff.py", "tools/host_resilience/pantheon_reboot_backoff.py"),
    Entry("/usr/local/sbin/pantheon_sysorch_restart.py", "tools/oom/sysorch_restart.py"),
    Entry("/usr/local/sbin/pantheon_sysorch_watch.py", "tools/oom/sysorch_watch.py"),
    Entry("/usr/local/sbin/pantheon-disk-breakdown", "tools/pantheon-disk-breakdown.sh"),
    Entry("/usr/local/sbin/openbao-snapshot", "tools/openbao/openbao-snapshot"),
    Entry("/usr/local/sbin/openbao-install-snapshot-token", "tools/openbao/openbao-install-snapshot-token"),
    Entry("/usr/local/sbin/tailscale-serve-restore", "sop/standard/adding-a-new-tailscale-service.md",
          sop_heading="/usr/local/sbin/tailscale-serve-restore"),
    Entry("/usr/local/lib/pantheon-vps-backup/tools/_git_utils.py", "tools/_git_utils.py"),
    Entry("/usr/local/lib/pantheon-vps-backup/tools/remote_resolve.py", "tools/remote_resolve.py"),
    Entry("/usr/local/lib/pantheon-vps-backup/tools/manifest_pin.py", "tools/manifest_pin.py"),  # T-6617
    Entry("/usr/local/lib/pantheon-vps-backup/repos.yaml", "repos.yaml"),
    # T-7261: the credential proxy runs a root copy under /opt (python3 -I, never the checkout).
    # Drift here is EXPECTED between a merge and the next planned deploy; it pages once so the
    # gap is visible, and the hint below points at the planned deploy, not a bare install.
    Entry("/opt/pantheon-credential-proxy/credential_proxy.py", "tools/credential_proxy.py"),
    Entry("/opt/pantheon-credential-proxy/policy/credential_proxy.policy.hcl",
          "tools/credential_proxy.policy.hcl"),
    Entry("/opt/pantheon-credential-proxy/policy/credential_proxy.approver-policy.hcl",
          "tools/credential_proxy.approver-policy.hcl"),
    Entry("/opt/pantheon-credential-proxy/policy/credential_proxy.agent-writer-policy.hcl",
          "tools/credential_proxy.agent-writer-policy.hcl"),
)


def source_bytes(entry: Entry, repo: Path) -> bytes | None:
    """The tracked bytes the installed copy must equal, or None if unreadable/absent."""
    try:
        text = (repo / entry.source).read_bytes()
    except OSError:
        return None
    if entry.sop_heading is None:
        return text
    pat = re.escape(f"### `{entry.sop_heading}`").encode() + rb".*?```bash\n(.*?)```"
    match = re.search(pat, text, re.S)
    return match.group(1) if match else None


def reinstall_hint(entry: Entry) -> str:
    if entry.installed.startswith("/opt/pantheon-credential-proxy/"):
        # T-7261: a root-installed security component, so never a one-line install: install from a
        # named main sha with a backup, update the SHA file, verify. A policy .hcl change also needs
        # its OpenBao policy write, which a file copy does not do. Grants PERSIST across a restart
        # (reloaded at startup; T-7261, 2026-11-25), so no fleet-wide window: a courtesy note is enough.
        return ("planned deploy (see T-7261): back up /opt/pantheon-credential-proxy, install from a named "
                "main sha per tools/credential_proxy.install-recipe.md Step 2, update SHA, restart "
                "pantheon-credential-proxy.service (grants persist; tell the seats), then verify; a policy "
                ".hcl change also needs its OpenBao policy write")
    if entry.installed.startswith("/usr/local/lib/pantheon-vps-backup/"):
        # T-6152: the backup lib reinstalls as a group through one checked root command
        return ("~/pantheon-config/tools/pantheon-sudo python3 ~/pantheon-config/tools/"
                "root_copy_reinstall.py --group backup-lib [--apply] [--repos-sha ...]")
    mode = "0644" if entry.installed.startswith("/usr/local/lib/") else "0755"
    src = f"/home/claude/pantheon-config/{entry.source}"
    if entry.sop_heading:
        src = f"<the ```bash block under '### `{entry.sop_heading}`' in {src}>"
    return f"sudo install -o root -g root -m {mode} {src} {entry.installed}"


def entry_drift(entry: Entry, root: Path, repo: Path, owner_uid: int) -> str | None:
    want = source_bytes(entry, repo)
    if want is None:
        return f"cannot read the tracked source {entry.source}"
    installed = root / entry.installed.lstrip("/")
    with tempfile.NamedTemporaryFile() as tmp:   # installed_copy_drift compares against a path
        tmp.write(want)
        tmp.flush()
        why = installed_copy_drift(installed, Path(tmp.name), owner_uid=owner_uid)
    return why.replace(tmp.name, entry.source).replace(str(installed), entry.installed) if why else None


def unmapped(root: Path, entries, scan_dirs) -> list[str]:
    known = {e.installed for e in entries}
    out = []
    for d in scan_dirs:
        base = root / d
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames.sort()
            for name in sorted(filenames):
                rel = os.path.relpath(os.path.join(dirpath, name), root)
                if _IGNORED.search(rel):
                    continue
                path = "/" + rel
                if path not in known:
                    out.append(path)
    return sorted(out)


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check(*, entries=MANIFEST, root: Path = Path("/"), repo: Path = REPO,
          state_dir: Path = _DEFAULT_STATE_DIR, owner_uid: int = 0,
          alert: Callable[[str], None] | None = None, dry_run: bool = False,
          scan_dirs=SCAN_DIRS) -> dict:
    drift = {}
    for e in entries:
        why = entry_drift(e, Path(root), Path(repo), owner_uid)
        if why:
            drift[e.installed] = why
    loose = unmapped(Path(root), entries, scan_dirs)
    findings = {**drift, **{p: "unmapped: no tracked source in the drift manifest" for p in loose}}
    state_path = Path(state_dir) / _STATE_NAME
    held = set(_read_state(state_path).get("held") or [])
    new = sorted(set(findings) - held)
    result = {"drift": drift, "unmapped": loose, "new": new, "alerted": False}
    if new and not dry_run:
        by_path = {e.installed: e for e in entries}
        lines = [f"[root-copy-drift] {len(new)} root-installed cop{'y' if len(new) == 1 else 'ies'} "
                 f"no longer match the repo (merge != install; T-6424). Reinstall as root:"]
        for p in new:
            lines.append(f"- {p}: {findings[p]}")
            if p in by_path:
                lines.append(f"    {reinstall_hint(by_path[p])}")
        try:
            (alert or (lambda msg: _route_alert(msg, new)))("\n".join(lines))
            result["alerted"] = True
        except Exception as exc:  # noqa: BLE001 - an unsent alert stays unheld and is retried
            print(f"[root_copy_drift_check] alert delivery FAILED ({exc!r})", file=sys.stderr)
            new = []
    if not dry_run:
        keep = (held & set(findings)) | set(new)
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"held": sorted(keep)}))
        except OSError as exc:
            print(f"[root_copy_drift_check] state write failed: {exc!r}", file=sys.stderr)
    return result


def alert_vocab(new: list[str]) -> str:
    """route_failure_alert backs a Recovery-self vocab off for hours (1h/4h/24h) and returns
    silently while backed off. A constant vocab would let a second, DIFFERENT set of new
    findings be swallowed yet recorded as held, so the vocab names the exact set."""
    import hashlib
    digest = hashlib.sha256("\n".join(sorted(new)).encode()).hexdigest()[:12]
    return f"root-copy-drift (DRIFT {digest})"


def _route_alert(msg: str, new: list[str]) -> None:
    from tools.inbox_consumer import route_failure_alert   # late: heavy side-effect surface
    route_failure_alert("recovery", msg, vocab=alert_vocab(new))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="decide and print; never alert or write state")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--state-dir", default=None)
    args = ap.parse_args(argv)
    r = check(state_dir=Path(args.state_dir) if args.state_dir else _DEFAULT_STATE_DIR, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(r, indent=1))
    else:
        for p, why in sorted(r["drift"].items()):
            print(f"DRIFT {p}: {why}")
        for p in r["unmapped"]:
            print(f"UNMAPPED {p}")
        print(f"root_copy_drift_check: drift={len(r['drift'])} unmapped={len(r['unmapped'])} "
              f"new={len(r['new'])} alerted={r['alerted']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
