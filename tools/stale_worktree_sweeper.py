#!/usr/bin/env python3
"""Stale git-worktree sweeper (T-1324 part b / 2026-06-25 VPS disk-full).

The recurring disk consumer: agents spawn throwaway build worktrees (e.g.
/tmp/echo-T-1312) during arcs, each carrying a 10-20G Rust `target/`. If the arc
closes without removing them, they accumulate until the root FS fills — which on
2026-06-25 hit 100% and silently failed cargo/git writes across every account. The
disk monitor (T-1324 part a) alerts after the fact; this sweeps the cause.

It is CONSERVATIVE by construction — it removes a worktree only when ALL hold:
  1. it is NOT the repo's main/canonical checkout;
  2. its path is a throwaway location (default: under /tmp);
  3. its working tree is CLEAN: no uncommitted tracked changes AND no untracked,
     non-ignored files (`git status --porcelain --untracked-files=normal` empty;
     build artifacts under a gitignored `target/` don't count, but notes or a
     half-written new file do — T-4675);
  4. its HEAD is an ANCESTOR of origin/main (i.e. fully merged), OR (T-4674, squash
     merges) merging HEAD into origin/main would change nothing, so its content is
     already in main — so removing it can never lose unmerged work;
  5. no installed or loaded system/user service names the worktree (or a child)
     in WorkingDirectory or ExecStart. The systemd inventory is all-or-nothing:
     any unreadable manager keeps every worktree (T-5764).

T-2616 (2026-08-06): a worktree younger than PANTHEON_WORKTREE_MIN_AGE_MIN minutes
(default 60) is EXEMPT even when 3+4 both hold — a freshly pre-staged agent
worktree (HO dispatch discipline: `git worktree add` on `agent/<task>` before an
implementer writes any code) is empty, clean, and sits on origin/main HEAD,
otherwise indistinguishable from an abandoned merged worktree. See
`_worktree_age_minutes` for the age signal and its fail-safe-toward-sweeping
direction when unmeasurable.

Cross-account: each repo and user manager is read as its owning unix user via
`sudo -n`. Dry-run by DEFAULT (lists what would go + reclaimable size); pass --clean
to actually remove via `git worktree remove --force` (force only discards the
gitignored build cache, never tracked/unmerged work — guards 3–5 proved those safe).
Exit 0 always.

T-6670: standalone full clones under /tmp (invisible to `git worktree list`) are
REPORT-ONLY. They are classified and listed (`STANDALONE <path> owner=<u>
verdict=<removable-candidate|keep> reason=<...>`), in dry-run and --clean alike,
but NEVER removed by the central sweeper: that would need a privileged cross-user
process probe.

T-6798: removal of standalone clones is done instead by a PER-SEAT self-sweep
(`--standalone-self`, user unit pantheon-standalone-sweeper), no sudoers, no root.
Each seat removes only clones its own uid owns; an owner mismatch is report-only.
  * Order: local guards -> network (ls-remote, fetch, verify) -> local guards AGAIN
    -> (clean only) local guards once more -> rename.  Anything that changed during
    the network step keeps the clone.  Linked worktrees (.git file) are the central
    sweeper's domain: not candidates, and the guard runs before the process probe.
  * Process probe: every same-uid process is inspected fully and fails closed on any
    unreadable state, EXCEPT a process whose four Uid fields are all ours that gives
    PermissionError is resolved by its Gid line: all gids ours -> non-dumpable
    (systemd --user, dbus, gpg-agent ...), skipped and counted; all gids one other
    group we belong to -> re-probed from inside that gid via the system `sg` (the
    kernel's /proc check needs a gid match, so agent shells under a secondary group
    are denied to a primary-group unit); anything else fails closed.  Processes whose
    Uid fields are all foreign are skipped by uid; a Uid mix fails closed.  One
    path-independent blocker (e.g. a sudo child) short-circuits the run
    (PROBE-BLOCKED).  See `_process_references`.
  * Preservation is checked against the live remote (`ls-remote --heads`, then a
    fetch whose tracking refs must equal the ls-remote shas), never cached refs.
    EVERY ref outside refs/remotes/origin/* (heads, tags, ...) must be contained in a
    verified live origin head; a stash or any unknown namespace (notes, backup,
    another remote's tracking refs) keeps.  An agent/T-N branch is removable only
    when its ticket is in tickets/done of origin/main of the running checkout AND it
    is either on the live remote or its content is already in live main (squash).
  * Also keeps: submodules, skip-worktree/assume-unchanged files, a non-network
    origin (local path, file://), a mount inside the clone, a .git entry or .env*
    name inside a cache dir, and any clone active within MIN_INACTIVE_MIN (24h; the
    newest of index/HEAD/logs/heads mtimes and every directory mtime of the tree,
    build output included).
  * Ignored entries are acceptable only when regenerable build caches (CACHE_DIRS).
  * Removal renames the clone into a 0700 per-uid trash on the same filesystem, then
    rmtrees it there; leftovers are emptied at the start of each --clean run.
  * A report-only run mutates nothing except the two accepted fetches: `git fetch
    origin` in each candidate clone (live-remote ancestry) and `git fetch origin
    main` in the running checkout (ticket state).
ACCEPTED LOSSES (a removed clone is gone for good): custom hooks and local
.git/config, commits reachable only from the reflog, ignored content inside the cache
allowlist (other than .git/.env*), a `git clone --shared` borrower of a removed clone,
for a done agent/T-N branch removed by the squash rule the intermediate unpushed
commits (only the tip's content is proven to be in main), a same-device bind mount
inside the clone (it passes the st_dev check), and the foreign-uid / non-dumpable process residual (a process of that kind whose cwd
is inside our clone is invisible; its worst case is an ENOENT in that process, never
data loss, because removal also needs a clean tree and every ref preserved live).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import grp
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import agent_role_map

# (owner_unix_user, main_checkout_path) repos that spawn throwaway worktrees.
REPOS = [
    ("claude", "/home/claude/echo-prismatic"),
    ("claude", "/home/claude/pantheon-config"),
    ("agent-specialist", "/home/agent-specialist/pantheon-config"),
    ("agent-recovery", "/home/agent-recovery/pantheon-config"),
    # T-4674: pantheon-pwa clones spawn /tmp agent and review worktrees too.
    ("claude", "/home/claude/pantheon-pwa"),
    ("agent-recovery", "/home/agent-recovery/work/pantheon-pwa"),
]

# Where standalone clones are scanned for (report-only; T-6670).
STANDALONE_ROOT = "/tmp"

# A worktree is "throwaway" (eligible) only if its path starts with one of these.
THROWAWAY_PREFIXES = tuple(
    os.environ.get("PANTHEON_WORKTREE_THROWAWAY_PREFIXES", "/tmp/").split(",")
)

# Don't alert/sweep worktrees smaller than this (GiB) in the size summary — tiny
# ones aren't worth the churn (still removed if eligible; this is just reporting).
MIN_REPORT_GIB = float(os.environ.get("PANTHEON_WORKTREE_MIN_REPORT_GIB", "1"))

# T-2616: a worktree younger than this (minutes) is EXEMPT from removal even when
# guards 3+4 both pass — see `_worktree_age_minutes` / `classify`.
MIN_AGE_MIN = float(os.environ.get("PANTHEON_WORKTREE_MIN_AGE_MIN", "60"))


@dataclass(frozen=True)
class UnitReference:
    """One installed or loaded systemd service's path-bearing directives."""

    manager: str
    unit: str
    working_directory: str
    exec_start: str


def _run(user: str, args: list[str], *, cwd: str | None = None, timeout: int = 60):
    """Run a command as `user` (self → direct, sibling → sudo -n). Returns CompletedProcess."""
    me = getpass.getuser()
    cmd = args if user == me else ["sudo", "-n", "-u", user, *args]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


def _git(user: str, repo: str, *args: str, timeout: int = 60):
    return _run(user, ["git", "-C", repo, *args], timeout=timeout)


def _systemctl(user: str | None, user_manager: bool, args: list[str]):
    """Read one systemd manager, including sibling user managers.

    The bash wrapper expands only ``id -u`` after sudo has changed identity;
    every systemctl argument remains an argv item, so a unit name is never shell
    text.  System-manager reads run directly under the sweeper account.
    """
    if not user_manager:
        return _run(getpass.getuser(), ["systemctl", *args])
    assert user is not None
    return _run(
        user,
        [
            "bash", "-c",
            'XDG_RUNTIME_DIR=/run/user/$(id -u) exec systemctl --user "$@"',
            "systemctl", *args,
        ],
    )


def _unit_names(text: str) -> set[str]:
    """First-column service names from list-unit-files/list-units output."""
    names: set[str] = set()
    for raw in text.splitlines():
        fields = raw.strip().split()
        if not fields:
            continue
        if fields[0] in {"●", "*"}:
            fields = fields[1:]
        if fields and fields[0].endswith(".service"):
            names.add(fields[0])
    return names


def _parse_show_references(
    text: str, manager: str, account: str | None, requested: list[str],
) -> tuple[list[UnitReference], str | None]:
    """Parse a complete ``systemctl show`` batch or return a fail-closed error."""
    refs: list[UnitReference] = []
    blocks = re.split(r"\n\s*\n", text.strip()) if text.strip() else []
    if len(blocks) != len(requested):
        return [], f"show returned {len(blocks)}/{len(requested)} unit blocks"

    required = {
        "Id", "Names", "LoadState", "ActiveState", "WorkingDirectory",
    }
    returned_names: set[str] = set()
    home = f"/home/{account}" if account else ""
    for block_number, block in enumerate(blocks, start=1):
        values: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if not sep or not key:
                return [], f"show block {block_number} has malformed property output"
            if key in values:
                if key == "ExecStart":
                    values[key] += "\n" + value
                    continue
                return [], f"show block {block_number} repeats property {key}"
            values[key] = value
        missing = sorted(required - values.keys())
        if missing:
            return [], (
                f"show block {block_number} missing properties: {', '.join(missing)}"
            )
        unit = values["Id"]
        if not unit:
            return [], f"show block {block_number} has empty Id"
        try:
            names = set(shlex.split(values["Names"]))
        except ValueError as exc:
            return [], f"show block {block_number} has malformed Names: {exc}"
        if unit not in names:
            return [], f"show block {block_number} Id {unit} absent from Names"
        returned_names.update(names)
        working = values["WorkingDirectory"]
        # systemd legitimately omits ExecStart for services with only ExecStop
        # (for example blk-availability.service) and for not-found/masked unit
        # file entries.  Absence is therefore semantically empty, not evidence
        # of a truncated response; the identity/state/path keys above are the
        # required response envelope.
        exec_start = values.get("ExecStart", "")
        if account:
            working = working.replace("%h", home).replace("%u", account)
            exec_start = exec_start.replace("%h", home).replace("%u", account)
        refs.append(UnitReference(manager, unit, working, exec_start))
    missing_units = sorted(set(requested) - returned_names)
    if missing_units:
        return [], f"show omitted requested units: {', '.join(missing_units)}"
    return refs, None


def _parse_cat_reference(
    text: str, manager: str, unit: str, account: str | None,
) -> tuple[UnitReference | None, str | None]:
    """Conservative path directives from an installed template's merged files."""
    logical_lines: list[str] = []
    pending: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if pending and (not line or line.startswith(("#", ";"))):
            # systemd.syntax: comments/blank lines between continued physical
            # lines do not terminate the logical line.
            continue
        if not pending and (not line or line.startswith(("#", ";"))):
            continue
        continued = line.endswith("\\")
        segment = line[:-1].rstrip() if continued else line
        pending.append(segment)
        if not continued:
            logical_lines.append(" ".join(pending))
            pending = []
    if pending:
        return None, "dangling continuation in merged unit definition"

    working: list[str] = []
    exec_start: list[str] = []
    for line in logical_lines:
        if line.startswith("WorkingDirectory="):
            working.append(line.partition("=")[2])
        elif line.startswith("ExecStart="):
            exec_start.append(line.partition("=")[2])
        elif not (line.startswith("[") and line.endswith("]")) and "=" not in line:
            return None, f"malformed logical line in merged unit definition: {line[:80]}"
    home = f"/home/{account}" if account else ""
    working_text = "\n".join(working)
    exec_text = "\n".join(exec_start)
    if account:
        working_text = working_text.replace("%h", home).replace("%u", account)
        exec_text = exec_text.replace("%h", home).replace("%u", account)
    # Keeping reset/overridden directives over-approximates references.  That
    # can retain an extra worktree; discarding one from an imperfect parser is
    # the unsafe direction.
    return UnitReference(manager, unit, working_text, exec_text), None


def systemd_unit_references(
    *, accounts: tuple[str, ...] | None = None, include_system: bool = True,
) -> tuple[tuple[UnitReference, ...], str | None]:
    """Inventory installed OR loaded service paths across the fleet.

    Returns ``(references, None)`` only after every selected manager answered
    both inventory probes and every batched ``show``.  Any missing manager or
    command failure returns an error; ``sweep`` then keeps every worktree.  A
    partial inventory must never authorize deletion.
    """
    accounts = accounts if accounts is not None else agent_role_map.fleet_accounts()
    scopes: list[tuple[str | None, bool, str]] = []
    if include_system:
        scopes.append((None, False, "system"))
    scopes.extend((account, True, f"user:{account}") for account in accounts)
    refs: list[UnitReference] = []
    for account, user_manager, label in scopes:
        names: set[str] = set()
        inventories = (
            ["list-unit-files", "--type=service", "--no-legend", "--no-pager", "--full"],
            ["list-units", "--type=service", "--all", "--no-legend", "--no-pager",
             "--plain", "--full"],
        )
        for args in inventories:
            result = _systemctl(account, user_manager, args)
            if result.returncode != 0:
                return (), f"{label} {args[0]} rc={result.returncode}"
            names.update(_unit_names(result.stdout))
        # An uninstantiated template (foo@.service) cannot be passed to `show`;
        # systemd rejects the entire batch.  `cat` is the authoritative merged
        # installed definition for those.  Instantiated/ordinary units use show,
        # which also includes generated/transient active services.
        templates = sorted(name for name in names if "@." in name)
        for unit in templates:
            result = _systemctl(account, user_manager, ["cat", "--", unit])
            if result.returncode != 0:
                return (), f"{label} cat {unit} rc={result.returncode}"
            ref, parse_error = _parse_cat_reference(result.stdout, label, unit, account)
            if parse_error is not None:
                return (), f"{label} cat {unit}: {parse_error}"
            assert ref is not None
            refs.append(ref)
        ordered = sorted(name for name in names if "@." not in name)
        for start in range(0, len(ordered), 64):
            chunk = ordered[start:start + 64]
            args = [
                "show", "--all",
                "--property=Id", "--property=Names",
                "--property=LoadState", "--property=ActiveState",
                "--property=WorkingDirectory", "--property=ExecStart", "--",
                *chunk,
            ]
            result = _systemctl(account, user_manager, args)
            if result.returncode != 0:
                return (), f"{label} show rc={result.returncode}"
            parsed, parse_error = _parse_show_references(
                result.stdout, label, account, chunk
            )
            if parse_error is not None:
                return (), f"{label} {parse_error}"
            refs.extend(parsed)
    return tuple(refs), None


def _reference_for_path(path: str, references: tuple[UnitReference, ...]) -> UnitReference | None:
    """First unit whose WorkingDirectory/ExecStart names path or a child of it."""
    needle = os.path.realpath(path).rstrip("/")
    # Boundary after the path rejects a sibling prefix such as /tmp/wt-other.
    pattern = re.compile(re.escape(needle) + r"(?=$|[/\s;,}\"'])")
    for ref in references:
        if pattern.search(ref.working_directory) or pattern.search(ref.exec_start):
            return ref
    return None


def _du_bytes(user: str, path: str) -> int:
    """Apparent size via `du -s -B1` (report-only); 0 when unmeasurable."""
    try:
        res = _run(user, ["du", "-s", "-B1", path], timeout=120)
        if res.stdout.strip():
            return int(res.stdout.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0


def _du_gib(user: str, path: str) -> float:
    try:
        res = _run(user, ["du", "-sb", path], timeout=120)
        # du prints a valid grand total even when it exits NONZERO from an
        # unreadable subdir; use the total rather than discarding it for rc!=0
        # (same du semantics fixed in disk_usage_monitor per T-3441). This is
        # report-only (size never gates removal), so the effect is just a more
        # honest reclaim-size summary when a worktree has an unreadable subdir.
        if res.stdout.strip():
            return int(res.stdout.split()[0]) / (1024 ** 3)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0.0


def list_worktrees(user: str, repo: str) -> list[dict]:
    """Parse `git worktree list --porcelain` into dicts: {path, head, branch, bare, main}."""
    res = _git(user, repo, "worktree", "list", "--porcelain")
    if res.returncode != 0:
        return []
    trees, cur = [], {}
    for line in res.stdout.splitlines():
        if not line.strip():
            if cur:
                trees.append(cur)
                cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur = {"path": val, "head": None, "branch": None, "detached": False}
        elif key == "HEAD":
            cur["head"] = val
        elif key == "branch":
            cur["branch"] = val
        elif key == "detached":
            cur["detached"] = True
    if cur:
        trees.append(cur)
    # First entry is the main checkout.
    for i, t in enumerate(trees):
        t["main"] = (i == 0) or (os.path.realpath(t["path"]) == os.path.realpath(repo))
    return trees


def _standalone_candidates(
    root: str = "/tmp", *, registered: set[str] = (), skip_linked: bool = False,
) -> list[str]:
    """Find direct child git checkouts that are not registered worktrees.

    Only real directories are considered.  A linked worktree whose ``.git``
    file points at a vanished administrative directory is returned as an
    orphan candidate so the caller can report it, but it is never implicitly
    treated as removable without provenance.  ``skip_linked`` (self-sweep, T-6798):
    a .git FILE whose admin dir exists is a live linked worktree, the central
    sweeper's domain, so it is not a candidate at all; an orphan stays reported.
    """
    out: list[str] = []
    base = Path(root)
    try:
        children = list(base.iterdir())
    except OSError:
        return []
    registered_real = {os.path.realpath(p) for p in registered}
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            real = os.path.realpath(str(child))
            if real in registered_real:
                continue
            git = child / ".git"
            if git.is_dir():
                out.append(str(child))
            elif git.is_file():
                if skip_linked and _linked_admin_exists(git):
                    continue
                out.append(str(child))  # classify reports orphaned provenance
        except OSError:
            continue
    return sorted(out)


def _linked_admin_exists(gitfile: Path) -> bool:
    try:
        text = gitfile.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return text.startswith("gitdir:") and Path(text.split(":", 1)[1].strip()).exists()


def _under(target: str, needle: str) -> bool:
    if target.endswith(" (deleted)"):
        target = target[: -len(" (deleted)")]
    return target == needle or target.startswith(needle + "/")


def _uid_class(entry: Path, only_uid: int, gone) -> tuple[str, str | None]:
    """Classify /proc/<pid>/status Uid fields: ours / foreign / mixed / gone.

    ``("error", msg)`` for anything unreadable or malformed (fail closed)."""
    try:
        text = (entry / "status").read_text(encoding="utf-8", errors="replace")
    except gone:
        return "gone", None
    except OSError as exc:
        return "error", f"cannot inspect {entry}/status: {exc.strerror or exc}"
    for line in text.splitlines():
        if line.startswith("Uid:"):
            try:
                uids = [int(x) for x in line.split()[1:]]
            except ValueError:
                uids = []
            if len(uids) != 4:
                return "error", f"cannot inspect {entry}/status: malformed Uid line"
            ours = [u == only_uid for u in uids]
            if all(ours):
                return "ours", None
            if not any(ours):
                return "foreign", None
            return "error", f"cannot inspect {entry}/status: mixed Uid fields {uids}"
    return "error", f"cannot inspect {entry}/status: no Uid line"


def _inspect_process(entry: Path, needle: str, gone, *, tolerate_denied: bool):
    """-> (kind, reason): kind is None (free), "busy", "error" or "denied".

    "denied" (only when tolerate_denied) is a PermissionError on cwd/root/fd/environ."""
    for field in ("cwd", "root"):
        try:
            target = os.readlink(str(entry / field))
        except gone:
            break
        except PermissionError as exc:
            if tolerate_denied:
                return "denied", None
            return "error", f"cannot inspect {entry}/{field}: {exc.strerror or exc}"
        except OSError as exc:
            return "error", f"cannot inspect {entry}/{field}: {exc.strerror or exc}"
        if _under(target, needle):
            return "busy", f"process {entry.name} {field} references path"
    try:
        fds = os.listdir(str(entry / "fd"))
    except gone:
        return None, None
    except PermissionError as exc:
        if tolerate_denied:
            return "denied", None
        return "error", f"cannot inspect {entry}/fd: {exc.strerror or exc}"
    except OSError as exc:
        return "error", f"cannot inspect {entry}/fd: {exc.strerror or exc}"
    for fd in fds:
        try:
            target = os.readlink(str(entry / "fd" / fd))
        except gone:
            continue
        except PermissionError as exc:
            if tolerate_denied:
                return "denied", None
            return "error", f"cannot inspect {entry}/fd/{fd}: {exc.strerror or exc}"
        except OSError as exc:
            return "error", f"cannot inspect {entry}/fd/{fd}: {exc.strerror or exc}"
        if _under(target, needle):
            return "busy", f"process {entry.name} has fd open under path"
    try:
        environ = (entry / "environ").read_bytes()
    except gone:
        return None, None
    except PermissionError as exc:
        if tolerate_denied:
            return "denied", None
        return "error", f"cannot inspect {entry}/environ: {exc.strerror or exc}"
    except OSError as exc:
        return "error", f"cannot inspect {entry}/environ: {exc.strerror or exc}"
    for item in environ.split(b"\0"):
        if item.startswith(b"CARGO_TARGET_DIR="):
            value = os.fsdecode(item.split(b"=", 1)[1])
            if _under(os.path.realpath(value), needle):
                return "busy", f"process {entry.name} CARGO_TARGET_DIR points into path"
    return None, None


def _read_gids(entry: Path) -> tuple[int | None, str | None]:
    """The single gid G when all four Gid fields agree, else (None, reason)."""
    try:
        text = (entry / "status").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"cannot inspect {entry}/status: {exc.strerror or exc}"
    for line in text.splitlines():
        if line.startswith("Gid:"):
            try:
                gids = [int(x) for x in line.split()[1:]]
            except ValueError:
                gids = []
            if len(gids) != 4:
                return None, f"cannot inspect {entry}/status: malformed Gid line"
            if len(set(gids)) != 1:
                return None, f"cannot inspect {entry}/status: mixed Gid fields {gids}"
            return gids[0], None
    return None, f"cannot inspect {entry}/status: no Gid line"


def _gid_reprobe(group: str, path: str, proc_root: str, pids: list[int]) -> dict | None:
    """Re-probe `pids` from inside gid of `group` via the system `sg` (the seat's own
    group membership; not a privilege grant).  One batched helper call; None on any
    failure, timeout or bad output (the caller fails closed)."""
    blob = json.dumps({"path": path, "proc_root": proc_root, "pids": sorted(pids)})
    cmd = shlex.join([sys.executable or "python3", "-I", str(Path(__file__).resolve()),
                      "--probe-pids-json", blob])
    try:
        r = subprocess.run(["sg", group, "-c", cmd], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _probe_pids_main(blob: str) -> int:
    """Helper entry (`--probe-pids-json`): inspect only the given pids, print JSON."""
    req = json.loads(blob)
    needle = os.path.realpath(req["path"]).rstrip("/")
    gone = (FileNotFoundError, ProcessLookupError)
    out: dict = {"checked": [], "referenced": [], "denied": [], "errors": []}
    for pid in req["pids"]:
        kind, reason = _inspect_process(
            Path(req["proc_root"]) / str(pid), needle, gone, tolerate_denied=True)
        out["checked"].append(pid)
        if kind == "busy":
            out["referenced"].append(reason)
        elif kind == "error":
            out["errors"].append(reason)
        elif kind == "denied":
            out["denied"].append(pid)
    print(json.dumps(out))
    return 0


def _comm(proc_root: str, pid: str) -> str:
    try:
        return (Path(proc_root) / pid / "comm").read_text().strip() or "?"
    except OSError:
        return "?"


# Setgid system helpers whose saved gid differs from ours (so the kernel denies us
# and the Gid line is "mixed"), and which never work inside a clone.  Entries are
# (comm, binary path).  ADDING AN ENTRY NEEDS REVIEW: every entry is a blind spot.
SETGID_SYSTEM_HELPERS = frozenset({("ssh-agent", "/usr/bin/ssh-agent")})


def _setgid_helper_exempt(entry: Path, only_uid: int, egid: int, groups: list[int]) -> bool:
    """True only for a denied process that is a listed setgid system helper: comm
    matches, all four Uid fields ours, real == effective gid and reachable (ours or in
    our groups), saved gid S different, the listed binary exists with S_ISGID and
    st_gid == S, and argv[0]'s basename is the same helper.  Any doubt -> False."""
    try:
        comm = (entry / "comm").read_text().strip()
        binary = {c: b for c, b in SETGID_SYSTEM_HELPERS}.get(comm)
        if binary is None:
            return False
        status = (entry / "status").read_text(encoding="utf-8", errors="replace")
        uids = gids = None
        for line in status.splitlines():
            if line.startswith("Uid:"):
                uids = [int(x) for x in line.split()[1:]]
            elif line.startswith("Gid:"):
                gids = [int(x) for x in line.split()[1:]]
        if not uids or len(uids) != 4 or any(u != only_uid for u in uids):
            return False
        if not gids or len(gids) != 4:
            return False
        real, eff, saved, _fs = gids
        if real != eff or not (real == egid or real in groups) or saved == real:
            return False
        st = os.stat(binary)
        if not (st.st_mode & stat.S_ISGID) or st.st_gid != saved:
            return False
        argv0 = (entry / "cmdline").read_bytes().split(b"\0")[0]
        return os.path.basename(os.fsdecode(argv0)) == comm
    except (OSError, ValueError):
        return False


def _resolve_denied(denied: list[Path], path: str, proc_root: str, only_uid: int,
                    counts: dict) -> tuple[bool | None, str | None]:
    """Same-uid processes that gave PermissionError -> (blocked, reason).

    blocked None = all resolved (counts["nondumpable"]/["helpers"] updated);
    True = fail closed with `reason`; False = a reference was found.

    0. a listed setgid system helper (SETGID_SYSTEM_HELPERS): skipped, counted apart;
    a. all four gids == our gid (real/effective/saved too): truly non-dumpable, skip+count;
    b. all four gids one value G != ours but in os.getgroups(): the kernel's gid check
       denied us, so re-probe from inside gid G (batched `sg`);
    c. anything else fails closed naming the pid."""
    egid, res, groups = os.getegid(), os.getresgid(), os.getgroups()
    batches: dict[int, list[Path]] = {}
    for entry in denied:
        if _setgid_helper_exempt(entry, only_uid, egid, groups):
            counts["helpers"] += 1
            continue
        g, err = _read_gids(entry)
        if err is not None:
            if (entry / "status").exists():
                return True, f"pid {entry.name}: {err}"
            continue  # vanished
        if g == egid and all(x == g for x in res):
            counts["nondumpable"] += 1
        elif g != egid and g in groups:
            batches.setdefault(g, []).append(entry)
        else:
            return True, (f"pid {entry.name}: gid {g} unreachable (egid {egid}, "
                          f"resgid {list(res)}, groups {groups})")
    for g, entries in sorted(batches.items()):
        pids = sorted(int(e.name) for e in entries)
        try:
            group = grp.getgrgid(g).gr_name
        except KeyError:
            return True, f"pid {pids[0]}: gid {g} has no group name"
        data = _gid_reprobe(group, path, proc_root, pids)
        ok_shape = (isinstance(data, dict)
                    and all(isinstance(data.get(k), list)
                            for k in ("checked", "referenced", "denied", "errors"))
                    and set(data["checked"]) == set(pids))
        if not ok_shape:
            return True, f"pid {pids[0]}: gid {g} ({group}) re-probe failed"
        if data["referenced"]:
            return False, f"{data['referenced'][0]} (seen from gid {g})"
        if data["errors"]:
            return True, f"pid {pids[0]}: {data['errors'][0]} (from gid {g})"
        counts["nondumpable"] += len(data["denied"])
    return None, None


def _process_references(
    path: str, proc_root: str = "/proc", *, only_uid: int | None = None,
    stats: dict | None = None, _pids=None,
) -> tuple[bool, str | None]:
    """Return (referenced, reason); anything unreadable fails closed (referenced).

    ``_pids`` is TEST-ONLY: restrict the scan to these pids (still reading
    ``proc_root``).  Production never passes it (a test asserts that).

    Per process it inspects the cwd and root links, every /proc/<pid>/fd target
    and a CARGO_TARGET_DIR in environ that points into the candidate.  Only a
    process that vanished mid-scan (ENOENT/ESRCH) is skipped; a permission error
    on another account's process means "cannot prove it is free" -> keep.
    os.readlink keeps the fail-closed behaviour explicit: an unreadable link
    raises here and is reported, rather than relying on how realpath handles it.

    ``only_uid`` (T-6798 self-sweep) changes exactly these things, nothing else:
      * a process whose four Uid fields are ALL foreign is skipped by uid (never by
        swallowing EACCES); a mix of ours and foreign fails closed;
      * a process whose four Uid fields are ALL ours and which gives PermissionError
        is resolved by its Gid line (`_resolve_denied`).  The kernel's /proc read
        check needs our gid to equal the target's real, effective and saved gid, so
        most such denials are a GID MISMATCH (agent shells run under a secondary
        group via sg, user units under the primary group), not non-dumpability.
        (a) all four gids == ours: genuinely non-dumpable (systemd --user, dbus,
        gpg-agent ...), skipped and counted in ``stats["nondumpable"]``;
        (b) all four gids one value G in os.getgroups(): re-probed from inside gid G
        by one batched `sg <group>` helper (the seat's own membership, no new
        privilege); a reference keeps, still-denied there is non-dumpable, any
        helper failure keeps;
        (c) anything else (mixed gids, G not ours, malformed line) fails closed
        naming the pid.
      * a denied process that is a listed setgid system helper (SETGID_SYSTEM_HELPERS:
        only ssh-agent, validated by comm, uids, gids, the binary's setgid bit and
        gid, and argv[0]) is skipped and counted apart in ``stats["setgid_helpers"]``;
      * ``stats["blocked"]`` records the first path-independent fail-closed pid so
        the caller can short-circuit later clones (PROBE-BLOCKED).
    RESIDUAL (accepted): foreign-uid processes and non-dumpable ones are invisible,
    so one whose cwd is inside our clone goes unseen.  Its worst case is an ENOENT in
    that process, never data loss, because removal also needs a clean tree and every
    ref preserved on the live remote.
    """
    needle = os.path.realpath(path).rstrip("/")
    counts = {"nondumpable": 0, "helpers": 0}

    def done(result):
        if stats is not None:
            stats["nondumpable"] = counts["nondumpable"]
            stats["setgid_helpers"] = counts["helpers"]
        return result

    def block(pid: str, reason: str):
        if stats is not None and "blocked" not in stats:
            stats["blocked"] = {"pid": pid, "comm": _comm(proc_root, pid), "reason": reason}
        return done((True, reason))

    try:
        entries = list(Path(proc_root).iterdir())
    except OSError as exc:
        return done((True, f"cannot inspect {proc_root}: {exc}"))
    if _pids is not None:
        wanted = {str(x) for x in _pids}
        entries = [e for e in entries if e.name in wanted]
    gone = (FileNotFoundError, ProcessLookupError)
    denied: list[Path] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        tolerate = False
        if only_uid is not None:
            kind, err = _uid_class(entry, only_uid, gone)
            if kind == "error":
                return block(entry.name, err)
            if kind in ("gone", "foreign"):
                continue
            tolerate = True
        kind, reason = _inspect_process(entry, needle, gone, tolerate_denied=tolerate)
        if kind == "denied":
            denied.append(entry)
        elif kind == "error":
            return block(entry.name, reason)
        elif kind == "busy":
            return done((True, reason))
    if denied:
        blocked, reason = _resolve_denied(denied, path, proc_root, only_uid, counts)
        if blocked is None:
            return done((False, None))
        if blocked:
            pid = reason.split()[1].rstrip(":") if reason.startswith("pid ") else "?"
            return block(pid, reason)
        return done((True, reason))
    return done((False, None))


def _owner_name(path: str) -> tuple[str | None, str | None]:
    try:
        return pwd.getpwuid(os.stat(path).st_uid).pw_name, None
    except (OSError, KeyError) as exc:
        return None, f"ownership unreadable: {exc}"


def _git_out(user: str, path: str, *args: str):
    # --no-optional-locks == GIT_OPTIONAL_LOCKS=0 and survives `sudo -n -u`, which
    # would drop an env var: a report must not race a live user's index.lock.
    return _run(user, ["git", "--no-optional-locks", "-C", path, *args])


CACHE_DIRS = frozenset({
    "target", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "build", "dist", ".venv",
})


def _ignored_non_cache(lines: list[str]) -> list[str]:
    """Ignored `git status --porcelain --ignored` paths with NO regenerable-cache
    component (self-sweep guard g).  Odd quoting never matches, so it keeps."""
    out: list[str] = []
    for ln in lines:
        p = ln[3:].strip().strip('"')
        if not any(c in CACHE_DIRS for c in p.split("/") if c):
            out.append(p)
    return out


def _git_live(user: str, path: str, *args: str, timeout: int = 60):
    """git against the network from a clone we own (self mode only): no prompts."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=20")
    try:
        return subprocess.run(["git", "--no-optional-locks", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                               "-C", path, *args],
                              capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 124, "", repr(exc))


def _ticket_done_checker(main_checkout: str):
    """Callable T-N -> True (in tickets/done of origin/main) / False / None (unknown).

    One `git fetch --quiet origin main` in the running checkout, lazily; a failed
    fetch makes every answer None (stale state is never trusted)."""
    state: dict = {}

    def check(ticket: str):
        if "fetched" not in state:
            r = _git_live("", main_checkout, "fetch", "--quiet", "origin", "main", timeout=120)
            state["fetched"] = r.returncode == 0
        if not state["fetched"]:
            return None
        r = _git_live("", main_checkout, "ls-tree", "--name-only", "origin/main", "--",
                      f"tickets/done/{ticket}.md")
        if r.returncode != 0:
            return None
        return bool(r.stdout.strip())
    return check


def _git_supports_no_write_fetch_head() -> bool:
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True,
                             timeout=10).stdout
        m = re.search(r"(\d+)\.(\d+)", out)
        return bool(m) and (int(m.group(1)), int(m.group(2))) >= (2, 29)
    except (OSError, subprocess.SubprocessError):
        return False


MIN_INACTIVE_MIN = float(os.environ.get("PANTHEON_STANDALONE_MIN_INACTIVE_MIN", str(24 * 60)))

_NETWORK_SCHEME = re.compile(r"^(?:ssh|https?|git)://\S+$")


def _is_network_url(url: str) -> bool:
    """True for ssh://, http(s)://, git://, scp-like user@host:path, or an ssh host
    alias in scp form without user@ (`alias:Owner/repo.git`: host has no '/', is longer
    than one char, string does not start with '/' or '.').  A local path (even one
    containing ':'), file:// or anything else is not a network remote (tests patch)."""
    u = url.strip()
    if not u or re.search(r"\s", u):
        return False
    if _NETWORK_SCHEME.match(u):
        return True
    if u[0] in "/." or "://" in u:
        return False
    host, sep, rest = u.partition(":")
    if not sep or not rest or "/" in host:
        return False
    if "@" in host:
        user, _, h = host.rpartition("@")
        return bool(user) and bool(h)
    return len(host) > 1


def _refs_outside_origin(user: str, path: str) -> tuple | None:
    """Sorted (refname, sha) of EVERY ref except refs/remotes/origin/*; None on error."""
    r = _git_out(user, path, "for-each-ref", "--format=%(refname) %(objectname)")
    if r.returncode != 0:
        return None
    out = []
    for ln in r.stdout.splitlines():
        name, _, sha = ln.partition(" ")
        if name and not name.startswith("refs/remotes/origin/"):
            out.append((name, sha))
    return tuple(sorted(out))


def _newest_activity(path: str) -> float | None:
    """Newest mtime of .git/index, .git/HEAD, .git/logs/HEAD (if present), the
    clone's top-level dir and the directory mtimes of a walk of the whole clone
    (build and test output update directory mtimes, so `target/` counts).

    Excluded: .git/objects, .git/refs/remotes, .git/logs/refs/remotes, FETCH_HEAD,
    and the `.git` directory's own mtime (creating FETCH_HEAD touches it), so our own
    fetch cannot move the floor.  None = unreadable (caller keeps)."""
    git = os.path.join(path, ".git")
    skip = {os.path.join(git, "objects"), os.path.join(git, "refs", "remotes"),
            os.path.join(git, "logs", "refs", "remotes")}
    times: list[float] = []

    def boom(exc):
        raise exc
    try:
        for p, required in ((os.path.join(git, "index"), False), (os.path.join(git, "HEAD"), True),
                            (os.path.join(git, "logs", "HEAD"), False), (path, True)):
            try:
                times.append(os.lstat(p).st_mtime)
            except FileNotFoundError:
                if required:
                    return None
        heads = os.path.join(git, "refs", "heads")
        for dirpath, dirs, files in os.walk(path, topdown=True, followlinks=False, onerror=boom):
            dirs[:] = [d for d in dirs if os.path.join(dirpath, d) not in skip]
            if dirpath != git:
                times.append(os.lstat(dirpath).st_mtime)
            if dirpath == heads or dirpath.startswith(heads + os.sep):  # branch files too
                times.extend(os.lstat(os.path.join(dirpath, f)).st_mtime for f in files)
    except OSError:
        return None
    return max(times)


def _walk_checks(path: str) -> tuple[bool, str]:
    """One topdown, non-following walk: a directory on another device (MOUNT-INSIDE),
    or a .git entry / .env* name inside an allowlisted cache dir
    (CACHE-HOLDS-REPO-OR-ENV), keeps the clone."""
    try:
        root_dev = os.lstat(path).st_dev

        def boom(exc):
            raise exc
        for dirpath, dirs, files in os.walk(path, topdown=True, followlinks=False, onerror=boom):
            rel = os.path.relpath(dirpath, path)
            in_cache = rel != "." and any(c in CACHE_DIRS for c in rel.split(os.sep))
            for d in dirs:
                if os.lstat(os.path.join(dirpath, d)).st_dev != root_dev:
                    return False, f"MOUNT-INSIDE ({os.path.join(rel, d)})"
            if in_cache:
                for name in dirs + files:
                    if name == ".git" or name.startswith(".env"):
                        return False, f"CACHE-HOLDS-REPO-OR-ENV ({os.path.join(rel, name)})"
    except OSError as exc:
        return False, f"WALK-ERROR ({exc})"
    return True, ""


def _local_pass_live(
    user: str, path: str, *, unit_references, proc_root: str, only_uid: int | None,
    stats: dict | None, final: bool, probe_pids=None,
) -> tuple[bool, str, tuple | None]:
    """Every LOCAL guard of the self-sweep -> (ok, reason, all-refs snapshot).

    Run before the network step, again after it, and once more right before the
    rename (`final`=True adds the cache-dir/mount walk).  The linked-worktree guard
    runs ahead of the process probe."""
    if not any(os.path.realpath(path).startswith(os.path.realpath(p).rstrip("/") + "/")
               for p in THROWAWAY_PREFIXES):
        return False, "not a throwaway path", None
    owner, owner_error = _owner_name(path)
    if owner_error:
        return False, owner_error, None
    if owner != user:
        return False, f"OWNER-MISMATCH ({owner or 'unknown'} != {user})", None
    gitfile = Path(path) / ".git"
    if gitfile.is_file():  # (f) before the probe: the central sweeper's domain
        if _linked_admin_exists(gitfile):
            return False, "LINKED-WORKTREE (.git is a file; its parent repository owns the data)", None
        return False, "ORPHANED-LINKED (parent repository missing or gitdir unreadable)", None
    if not gitfile.is_dir():
        return False, "PROVENANCE-UNKNOWN (no .git)", None
    ref = _reference_for_path(path, unit_references)
    if ref is not None:
        return False, f"SYSTEMD-REFERENCED by {ref.manager} {ref.unit}", None
    if stats is not None and stats.get("blocked"):
        return False, f"PROBE-BLOCKED (pid {stats['blocked']['pid']})", None
    extra = {} if probe_pids is None else {"_pids": probe_pids}  # test-only; never in production
    busy, busy_reason = _process_references(
        path, proc_root, only_uid=only_uid, stats=stats, **extra)
    if busy:
        return False, f"PROCESS-REFERENCED ({busy_reason})", None
    age = _worktree_age_minutes(user, path)
    if age is None:
        return False, "PROVENANCE-UNKNOWN (age unreadable)", None
    if age < MIN_AGE_MIN:
        return False, f"too young ({age:.1f}m < {MIN_AGE_MIN:.0f}m threshold)", None
    newest = _newest_activity(path)
    if newest is None:
        return False, "PROVENANCE-UNKNOWN (activity unreadable)", None
    idle = (time.time() - newest) / 60.0
    if idle < MIN_INACTIVE_MIN:
        return False, f"RECENTLY-ACTIVE (idle {idle:.0f}m < {MIN_INACTIVE_MIN:.0f}m floor)", None
    st = _git_out(user, path, "status", "--porcelain", "--ignored", "--untracked-files=normal")
    if st.returncode != 0:
        return False, f"status failed (rc={st.returncode})", None
    lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
    if [ln for ln in lines if not ln.startswith("!!")]:
        return False, "dirty (uncommitted changes or untracked files)", None
    bad = _ignored_non_cache([ln for ln in lines if ln.startswith("!!")])
    if bad:
        return False, "IGNORED-CONTENT (non-cache ignored entries: " + ", ".join(bad[:5]) + ")", None
    remote = _git_out(user, path, "remote", "get-url", "origin")
    url = remote.stdout.strip()
    if remote.returncode != 0 or not url:
        return False, "REMOTE-UNKNOWN (origin unavailable)", None
    if not _is_network_url(url):
        return False, f"ORIGIN-LOCAL (origin url is not a network url: {url})", None
    if _git_out(user, path, "symbolic-ref", "--quiet", "--short", "HEAD").returncode != 0:
        return False, "HEAD-DETACHED (no branch records what this checkout is for)", None
    wts = _git_out(user, path, "worktree", "list", "--porcelain")
    if wts.returncode != 0:
        return False, f"WORKTREES-UNREADABLE (rc={wts.returncode})", None
    linked = sum(1 for ln in wts.stdout.splitlines() if ln.startswith("worktree ")) - 1
    if linked > 0:
        return False, f"HAS-LINKED-WORKTREES ({linked})", None
    if (gitfile / "objects" / "info" / "alternates").exists():
        return False, "ALTERNATES (objects/info/alternates borrows from another repo)", None
    try:
        modules = os.listdir(gitfile / "modules")
    except FileNotFoundError:
        modules = []
    except OSError:
        return False, "SUBMODULES (.git/modules unreadable)", None
    if (Path(path) / ".gitmodules").exists() or modules:
        return False, "SUBMODULES (.gitmodules or .git/modules present)", None
    lsv = _git_out(user, path, "ls-files", "-v")
    if lsv.returncode != 0:
        return False, f"SKIP-WORKTREE-UNKNOWN (ls-files rc={lsv.returncode})", None
    flagged = [ln for ln in lsv.stdout.splitlines() if ln and (ln[0] == "S" or ln[0].islower())]
    if flagged:
        return False, f"SKIP-WORKTREE-OR-ASSUME-UNCHANGED ({flagged[0][2:]})", None
    if final:
        ok, why = _walk_checks(path)
        if not ok:
            return False, why, None
    refs = _refs_outside_origin(user, path)
    if refs is None:
        return False, "REFS-UNREADABLE (for-each-ref)", None
    head = _git_out(user, path, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
    return True, "", (refs, head)


def _live_remote_preservation(
    user: str, path: str, refs: tuple, ticket_done,
) -> tuple[bool, str]:
    """(ok, reason): every ref outside refs/remotes/origin/* is preserved on the
    LIVE remote (self mode).

    ``refs`` is ALL refs from `git for-each-ref` minus refs/remotes/origin/*.
    refs/heads/* and refs/tags/* must be contained in a verified live origin head;
    refs/stash and any other namespace (notes, backup, another remote's tracking
    refs, ...) means KEEP.  ACCEPTED LOSS: commits reachable only from the reflog
    are a deliberate discard."""
    agent: set[str] = set()
    for name, _sha in refs:  # cheap local rules first
        if name == "refs/stash":
            return False, "STASH-PRESENT (refs/stash cannot be on the remote)"
        if name.startswith("refs/heads/"):
            m = re.fullmatch(r"refs/heads/agent/(T-\d+)(-.+)?", name)
            if m:
                state = ticket_done(m.group(1)) if ticket_done else None
                if state is not True:
                    note = "" if state is False else "; ticket state unknown"
                    return False, f"OPEN-BRANCH ({name[len('refs/heads/'):]}{note})"
                agent.add(name)
        elif not name.startswith("refs/tags/"):
            return False, f"UNKNOWN-REF-NAMESPACE ({name})"
    ls = _git_live(user, path, "ls-remote", "--heads", "origin", timeout=60)
    live: dict[str, str] = {}
    for ln in ls.stdout.splitlines() if ls.returncode == 0 else []:
        sha, _, ref = ln.partition("\t")
        if ref.startswith("refs/heads/") and sha:
            live[ref[len("refs/heads/"):]] = sha.strip()
    if not live:
        return False, "LIVE-REMOTE-UNREACHABLE (ls-remote failed or empty)"
    fetch = ["fetch", "--quiet", "--no-tags"]
    if _git_supports_no_write_fetch_head():
        fetch.append("--no-write-fetch-head")
    if _git_live(user, path, *fetch, "origin", timeout=120).returncode != 0:
        return False, "LIVE-REMOTE-UNREACHABLE (fetch failed)"
    tr = _git_out(user, path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin")
    if tr.returncode != 0:
        return False, "REFS-UNREADABLE (refs/remotes/origin)"
    tracked = dict(ln.split(" ", 1) for ln in tr.stdout.splitlines() if " " in ln)
    for n, sha in live.items():
        if tracked.get(f"refs/remotes/origin/{n}") != sha:
            return False, f"FETCH-MISMATCH (origin/{n} != ls-remote)"
    verified = {f"refs/remotes/origin/{n}" for n in live}
    unpushed = []
    for name, _sha in refs:
        sha = _git_out(user, path, "rev-parse", "--verify", f"{name}^{{commit}}")
        if sha.returncode != 0:
            return False, f"REFS-UNREADABLE ({name})"
        cont = _git_out(user, path, "for-each-ref", "--format=%(refname)",
                        "--contains", sha.stdout.strip(), "refs/remotes/origin")
        if cont.returncode != 0:
            return False, f"REFS-UNREADABLE (--contains {name})"
        if verified & set(cont.stdout.split()):
            continue
        if name in agent and "main" in live and _content_in_origin_main(user, path, sha.stdout.strip()):
            continue  # squash-merged: content already in live main, ticket done
        unpushed.append(name)
    if unpushed:
        return False, "UNPUSHED-REFS (not on the live remote: " + ", ".join(unpushed) + ")"
    return True, ""


def _classify_live(
    user: str, path: str, *, unit_references, proc_root: str, only_uid: int | None,
    ticket_done, stats: dict | None, probe_pids=None,
) -> tuple[bool, str]:
    """Self-sweep verdict: local guards -> NETWORK (ls-remote, fetch, verify) -> local
    guards AGAIN (incl. the process probe, status, the all-refs snapshot unchanged and
    the inactivity floor).  A change made during the network step keeps the clone."""
    kw = dict(unit_references=unit_references, proc_root=proc_root, only_uid=only_uid,
              stats=stats, probe_pids=probe_pids)
    ok, reason, snap = _local_pass_live(user, path, final=False, **kw)
    if not ok:
        return False, reason
    ok, reason = _live_remote_preservation(user, path, snap[0], ticket_done)
    if not ok:
        return False, reason
    ok, reason, snap2 = _local_pass_live(user, path, final=True, **kw)
    if not ok:
        if reason.startswith(("MOUNT-INSIDE", "CACHE-HOLDS-REPO-OR-ENV", "WALK-ERROR")):
            return False, reason
        return False, f"CHANGED-DURING-NETWORK-STEP ({reason})"
    if snap2 != snap:
        return False, "CHANGED-DURING-NETWORK-STEP (refs or HEAD differ)"
    if stats is not None:
        stats.setdefault("snapshots", {})[path] = snap
    return True, "standalone clone clean, aged, idle, process-free, live-remote-preserved"


def recheck_standalone_live(
    user: str, path: str, *, unit_references, proc_root: str, only_uid: int | None,
    stats: dict | None = None, snapshot: tuple | None = None,
) -> tuple[bool, str]:
    """The local guards once more, immediately before the rename; the all-refs plus
    HEAD snapshot of the classification must be unchanged."""
    ok, reason, snap = _local_pass_live(
        user, path, unit_references=unit_references, proc_root=proc_root,
        only_uid=only_uid, stats=stats, final=True)
    if ok and snapshot is not None and snap != snapshot:
        return False, "CHANGED-BEFORE-RENAME (refs or HEAD differ)"
    return ok, reason


def classify_standalone(
    user: str, path: str, *, unit_references: tuple[UnitReference, ...] = (),
    live_remote: bool = False, proc_root: str = "/proc", only_uid: int | None = None,
    ticket_done=None, stats: dict | None = None, _probe_pids=None,
) -> tuple[bool, str]:
    """Verdict for an unregistered standalone checkout: (removable-candidate, reason).

    REPORT-ONLY (T-6670): nothing here authorises deletion.  True means "every
    guard below passed", False carries the first specific reason it must be kept.

    Known limit: another repo may borrow objects from this clone through its own
    objects/info/alternates.  That is not detectable from here without scanning
    every repo on the host, so a removable-candidate verdict cannot rule it out.
    (The reverse direction, this clone borrowing from another, is guard (e).)

    ``live_remote=True`` is the per-seat self-sweep (T-6798): see `_classify_live`.
    """
    if live_remote:
        return _classify_live(
            user, path, unit_references=unit_references, proc_root=proc_root,
            only_uid=only_uid, ticket_done=ticket_done, stats=stats, probe_pids=_probe_pids)
    if not any(os.path.realpath(path).startswith(os.path.realpath(p).rstrip("/") + "/")
               for p in THROWAWAY_PREFIXES):
        return False, "not a throwaway path"
    owner, owner_error = _owner_name(path)
    if owner_error:
        return False, owner_error
    if owner != user:
        return False, f"OWNER-MISMATCH ({owner or 'unknown'} != {user})"
    ref = _reference_for_path(path, unit_references)
    if ref is not None:
        return False, f"SYSTEMD-REFERENCED by {ref.manager} {ref.unit}"
    busy, busy_reason = _process_references(path)  # (h) fail-closed probe
    if busy:
        return False, f"PROCESS-REFERENCED ({busy_reason})"
    age = _worktree_age_minutes(user, path)
    if age is None:
        return False, "PROVENANCE-UNKNOWN (age unreadable)"
    if age < MIN_AGE_MIN:
        return False, f"too young ({age:.1f}m < {MIN_AGE_MIN:.0f}m threshold)"
    gitfile = Path(path) / ".git"
    if gitfile.is_file():  # (f) a linked worktree, whatever its parent is
        try:
            text = gitfile.read_text(encoding="utf-8").strip()
        except OSError:
            return False, "PROVENANCE-UNKNOWN (gitdir unreadable)"
        if not text.startswith("gitdir:") or not Path(text.split(":", 1)[1].strip()).exists():
            return False, "ORPHANED-LINKED (parent repository missing)"
        return False, "LINKED-WORKTREE (.git is a file; its parent repository owns the data)"
    if not gitfile.is_dir():
        return False, "PROVENANCE-UNKNOWN (no .git)"
    st = _git_out(user, path, "status", "--porcelain", "--ignored", "--untracked-files=normal")
    if st.returncode != 0:
        return False, f"status failed (rc={st.returncode})"
    lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
    dirty = [ln for ln in lines if not ln.startswith("!!")]
    ignored = [ln for ln in lines if ln.startswith("!!")]
    if dirty:
        return False, "dirty (uncommitted changes or untracked files)"
    remote = _git_out(user, path, "remote", "get-url", "origin")
    if remote.returncode != 0 or not remote.stdout.strip():
        return False, "REMOTE-UNKNOWN (origin unavailable)"
    branch = _git_out(user, path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:  # (b)
        return False, "HEAD-DETACHED (no branch records what this checkout is for)"
    refs = _git_out(user, path, "for-each-ref", "--format=%(refname)", "refs/heads")
    if refs.returncode != 0:
        return False, f"REFS-UNREADABLE (for-each-ref rc={refs.returncode})"
    heads = [r.strip() for r in refs.stdout.splitlines() if r.strip()]
    for name in heads:  # (c) any agent/T-NNN[-suffix] branch, checked out or not
        if re.fullmatch(r"refs/heads/agent/T-\d+(-.+)?", name):
            return False, f"OPEN-BRANCH ({name[len('refs/heads/'):]})"
    wts = _git_out(user, path, "worktree", "list", "--porcelain")  # (d)
    if wts.returncode != 0:
        return False, f"WORKTREES-UNREADABLE (rc={wts.returncode})"
    linked = sum(1 for ln in wts.stdout.splitlines() if ln.startswith("worktree ")) - 1
    if linked > 0:
        return False, f"HAS-LINKED-WORKTREES ({linked})"
    if (gitfile / "objects" / "info" / "alternates").exists():  # (e)
        return False, "ALTERNATES (objects/info/alternates borrows from another repo)"
    stash = _git_out(user, path, "rev-parse", "--quiet", "--verify", "refs/stash")
    to_check = list(heads) + (["refs/stash"] if stash.returncode == 0 else [])
    unpushed = []
    for name in to_check:  # (a) every local ref must be inside some origin ref
        sha = _git_out(user, path, "rev-parse", "--verify", name)
        if sha.returncode != 0:
            return False, f"REFS-UNREADABLE ({name})"
        cont = _git_out(user, path, "for-each-ref", "--format=%(refname)",
                        "--contains", sha.stdout.strip(), "refs/remotes/origin")
        if cont.returncode != 0:
            return False, f"REFS-UNREADABLE (--contains {name})"
        if not cont.stdout.strip():
            unpushed.append(name)
    if unpushed:
        return False, "UNPUSHED-REFS (not contained in any origin ref: " + ", ".join(unpushed) + ")"
    if ignored:  # (g) build caches and notes git cannot restore
        return False, f"IGNORED-CONTENT ({len(ignored)} gitignored entr{'y' if len(ignored) == 1 else 'ies'})"
    return True, "standalone clone clean, aged, process-free, origin-preserved"


def _worktree_age_minutes(user: str, path: str) -> float | None:
    """Age of the worktree at `path`, in minutes, or None if unmeasurable.

    Uses the birth time of `<path>/.git` — the gitlink file `git worktree add`
    writes once and never rewrites afterward. That rules out two signals the
    T-2616 incident showed are unstable: the `.git/worktrees/<name>/` admin-dir
    mtime (bumped by a sweep run itself) and its `index` file (rewritten by
    every `git add`/`commit`). Birth time isn't exposed by Python's os.stat()
    on Linux, so this shells out via the existing cross-account `_run()` path,
    same as the git status/merge-base calls below.

    Returns None — "unknown", never "young" — when birth time can't be read
    (stat failure) or the filesystem/kernel doesn't expose it (`%W` == 0).
    Callers must treat None as falling through to the pre-T-2616 behavior.
    """
    res = _run(user, ["stat", "-c", "%W", f"{path}/.git"])
    if res.returncode != 0:
        return None
    try:
        birth = int(res.stdout.strip())
    except ValueError:
        return None
    if birth <= 0:
        return None
    return (time.time() - birth) / 60.0


def classify(
    user: str, repo: str, wt: dict, *,
    unit_references: tuple[UnitReference, ...] = (),
) -> tuple[bool, str]:
    """Return (removable, reason). Conservative — removable only if every guard passes."""
    path = wt["path"]
    if wt.get("main"):
        return False, "main checkout"
    if not path.startswith(THROWAWAY_PREFIXES):
        return False, f"not a throwaway path ({path})"
    ref = _reference_for_path(path, unit_references)
    if ref is not None:
        return False, f"SYSTEMD-REFERENCED by {ref.manager} {ref.unit}"
    # T-2616 age guard: a freshly pre-staged agent worktree is empty+clean with
    # HEAD == origin/main, satisfying guards 3+4 below — indistinguishable from
    # an abandoned merged worktree without age as a discriminator. Exempt only
    # when age is KNOWN and below threshold; unmeasurable age falls through to
    # guards 3+4 unchanged (never grants exemption on missing data), but warns
    # loudly — a silently-unmeasurable signal would make this guard a no-op.
    age_min = _worktree_age_minutes(user, path)
    if age_min is None:
        print(
            f"[WARN] {path}: worktree age unmeasurable (stat -c %W of .git "
            f"failed or unsupported) — NOT exempting from sweep guards; if "
            f"this fires broadly the T-2616 age guard is a silent no-op.",
            file=sys.stderr, flush=True,
        )
    elif age_min < MIN_AGE_MIN:
        return False, f"too young ({age_min:.1f}m < {MIN_AGE_MIN:.0f}m threshold)"
    # Guard 3: working tree must be clean (run git IN the worktree path). Untracked
    # non-ignored files count as dirty; ask for them explicitly (T-4675) so a
    # `status.showUntrackedFiles=no` config can't silently make scratch sweepable.
    st = _run(user, ["git", "-C", path, "status", "--porcelain", "--untracked-files=normal"])
    if st.returncode != 0:
        return False, f"status failed (rc={st.returncode})"
    if st.stdout.strip():
        return False, "dirty (uncommitted changes or untracked files)"
    # Guard 4: HEAD merged into origin/main (ancestor) OR branch gone.
    head = wt.get("head")
    if not head:
        return False, "no HEAD"
    anc = _run(user, ["git", "-C", path, "merge-base", "--is-ancestor", head, "origin/main"])
    if anc.returncode == 0:
        return True, "merged (HEAD is ancestor of origin/main)"
    # T-4674: a SQUASH-merged branch is never an ancestor of main, so the test above kept
    # every post-squash agent/<ticket> worktree forever (pantheon-config squash-merges by
    # default). Squash-safe test: merging HEAD into origin/main changes nothing, i.e. the
    # clean merge result IS origin/main's own tree, so all of HEAD's content is already in
    # main. Extra work after the squash yields a different tree; a conflict (main later
    # rewrote the same lines) exits non-zero. Both keep the worktree: fail toward keeping.
    if _content_in_origin_main(user, path, head):
        return True, "merged (squash: merging HEAD into origin/main changes nothing)"
    # Has content not in main → could lose work. Conservative: keep, surface for review.
    return False, "UNMERGED (HEAD's content not in origin/main) — keep for review"


def _content_in_origin_main(user: str, path: str, head: str) -> bool:
    """True iff `git merge-tree --write-tree origin/main <head>` merges cleanly to exactly
    origin/main's tree (git >= 2.38). Any error or conflict → False (keep)."""
    mt = _run(user, ["git", "-C", path, "merge-tree", "--write-tree", "origin/main", head])
    if mt.returncode != 0 or not mt.stdout.strip():
        return False
    merged_tree = mt.stdout.split()[0]
    main_tree = _run(user, ["git", "-C", path, "rev-parse", "origin/main^{tree}"])
    return main_tree.returncode == 0 and merged_tree == main_tree.stdout.strip()


def heal_stale_gc_log(user: str, repo: str, *, clean: bool) -> str | None:
    """Clear a stale .git/gc.log that blocks all future auto-gc (T-1691).

    A worktree dying mid-gc leaves a corrupt HEAD; git's failed gc writes
    .git/gc.log ('bad object … / failed to run repack') which then BLOCKS every
    subsequent auto-gc until removed — silent repo-maintenance degradation. This
    heals it, but ONLY when the underlying cause is proven resolved:
      1. in clean mode, `git worktree prune` has run before calling us;
      2. `git fsck --connectivity-only` PASSES — so we never clear a log that
         reflects REAL ongoing corruption (that must stay loud for a human).
    Returns a status string when it acts/would-act, else None. Best-effort:
    any probe error → None (leave the log; a backstop must not mask problems)."""
    gc_log = f"{repo}/.git/gc.log"
    if _run(user, ["test", "-f", gc_log]).returncode != 0:
        return None  # no stale log — nothing to heal
    # Gate: fsck must pass (connectivity-only is fast; --no-progress keeps output clean).
    fsck = _git(user, repo, "fsck", "--connectivity-only", "--no-progress", timeout=120)
    if fsck.returncode != 0:
        return (f"[gc.log KEPT] {repo}: fsck FAILED (rc={fsck.returncode}) — "
                f"real corruption, leaving gc.log for a human")
    if not clean:
        return f"[gc.log would-clear] {repo}: stale (fsck clean) — pass --clean to remove"
    rm = _run(user, ["rm", "-f", gc_log])
    if rm.returncode != 0:
        return f"[gc.log FAILED] {repo}: rm rc={rm.returncode} {rm.stderr.strip()[:80]}"
    return f"[gc.log cleared] {repo}: stale log removed (fsck clean); auto-gc can resume"


def sweep(*, clean: bool) -> int:
    """Scan all repos; report (and with --clean, remove) eligible stale worktrees."""
    unit_references, scan_error = systemd_unit_references()
    if scan_error is not None:
        print(
            f"[stale_worktree_sweeper] FAIL-CLOSED: systemd reference inventory "
            f"incomplete ({scan_error}); keeping every worktree.",
            flush=True,
        )
        return 0
    eligible, reclaim_gib = [], 0.0
    registered: set[str] = set()
    for user, repo in REPOS:
        # list_worktrees runs `git -C repo` as the owner; a missing repo → rc!=0 → [].
        for wt in list_worktrees(user, repo):
            registered.add(wt["path"])
            removable, reason = classify(
                user, repo, wt, unit_references=unit_references
            )
            tag = "REMOVABLE" if removable else "keep"
            if removable:
                sz = _du_gib(user, wt["path"])
                reclaim_gib += sz
                eligible.append((user, repo, wt["path"], sz))
                print(f"[{tag}] {wt['path']} ({sz:.1f}G) — {reason}", flush=True)
            else:
                # Only print kept non-main worktrees (skip noise from the main checkout).
                if not wt.get("main"):
                    print(f"[{tag}] {wt['path']} — {reason}", flush=True)
    n = _remove_eligible(eligible, reclaim_gib, clean=clean)
    # Standalone clones are invisible to `git worktree list`.  REPORT-ONLY
    # (T-6670): classified and listed, never added to `eligible`, never removed.
    # Runs AFTER the reclaim above and is exception-safe, so a report failure can
    # never abort the existing worktree removal.
    try:
        _report_standalone(registered, {user for user, _ in REPOS}, unit_references)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"STANDALONE report error: {exc!r}", flush=True)
    return n


def _remove_eligible(eligible: list, reclaim_gib: float, *, clean: bool) -> int:
    if not eligible:
        print("[stale_worktree_sweeper] no stale worktrees found.", flush=True)
        return 0
    print(f"[stale_worktree_sweeper] {len(eligible)} stale worktree(s), ~{reclaim_gib:.1f}G reclaimable.", flush=True)
    if not clean:
        print("[stale_worktree_sweeper] dry-run (default) — pass --clean to remove.", flush=True)
        return len(eligible)
    removed = 0
    for user, repo, path, sz in eligible:
        res = _git(user, repo, "worktree", "remove", "--force", path)
        if res.returncode == 0:
            removed += 1
            print(f"[removed] {path} (~{sz:.1f}G)", flush=True)
        else:
            print(f"[FAILED] {path}: rc={res.returncode} {res.stderr.strip()[:80]}", flush=True)
    print(f"[stale_worktree_sweeper] removed {removed}/{len(eligible)}; pruning refs.", flush=True)
    for user, repo in REPOS:
        _git(user, repo, "worktree", "prune")
    return len(eligible)


def _report_standalone(
    registered: set[str], users: set[str], unit_references: tuple[UnitReference, ...],
) -> None:
    """Print one STANDALONE line per candidate clone plus a summary.  Never deletes."""
    candidates = _standalone_candidates(STANDALONE_ROOT, registered=registered)
    n_cand = 0
    cand_bytes = 0
    for path in candidates:
        owner, owner_error = _owner_name(path)
        if owner_error or owner not in users:
            ok, reason = False, owner_error or f"OWNER-NOT-SWEPT ({owner} not in REPOS owners)"
        else:
            ok, reason = classify_standalone(owner, path, unit_references=unit_references)
        if ok:
            n_cand += 1
            cand_bytes += _du_bytes(owner, path)
        verdict = "removable-candidate" if ok else "keep"
        print(f"STANDALONE {path} owner={owner or 'unknown'} verdict={verdict} reason={reason}",
              flush=True)
    print(f"[stale_worktree_sweeper] STANDALONE summary: {n_cand} removable-candidate(s) "
          f"of {len(candidates)}, {cand_bytes / (1024 ** 2):.1f} MiB (du -s); "
          f"REPORT-ONLY, standalone clones are never removed.", flush=True)


class TrashRefused(Exception):
    """The per-uid trash dir is missing-and-uncreatable, a symlink, foreign or not 0700."""


def _trash_dir(root: str, uid: int) -> str:
    return os.path.join(root, f".pantheon-sweeper-trash-{uid}")


def _ensure_trash(trash_dir: str, uid: int, *, create: bool) -> bool:
    """Validate (and with create=True make) the 0700 trash dir.  Returns whether it
    exists.  Raises TrashRefused for a symlink, non-dir, foreign owner or non-0700."""
    try:
        st = os.lstat(trash_dir)
    except FileNotFoundError:
        if not create:
            return False
        try:
            os.mkdir(trash_dir, 0o700)
            os.chmod(trash_dir, 0o700)
            st = os.lstat(trash_dir)
        except OSError as exc:
            raise TrashRefused(f"cannot create: {exc}") from exc
    except OSError as exc:
        raise TrashRefused(f"cannot stat: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise TrashRefused("not a real directory (symlink or file)")
    if st.st_uid != uid:
        raise TrashRefused(f"owned by uid {st.st_uid}, not {uid}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise TrashRefused(f"mode {oct(stat.S_IMODE(st.st_mode))}, not 0o700")
    return True


def _inside(path: str, trash_dir: str) -> bool:
    ap, at = os.path.abspath(path), os.path.abspath(trash_dir)
    return ap != at and ap.startswith(at + os.sep)


def _fix_perms(path: str, trash_dir: str) -> None:
    """chmod u+rwx every real directory under `path` (never a symlink, never outside
    the trash dir) so a second rmtree can list and unlink read-only trees."""
    if not _inside(path, trash_dir):
        return
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode):
        return
    try:
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
        children = os.listdir(path)
    except OSError:
        return
    for child in children:
        _fix_perms(os.path.join(path, child), trash_dir)


def _rmtree_in_trash(entry: str, trash_dir: str) -> None:
    """Remove one trash entry.  rmtree never follows symlinks; on failure (e.g. a
    directory without write permission, as Go modules create) fix perms inside the
    trash only and retry once."""
    if not _inside(entry, trash_dir):
        raise OSError(f"refusing to remove outside the trash dir: {entry}")
    st = os.lstat(entry)
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(entry)
        return
    try:
        shutil.rmtree(entry)
    except OSError:
        _fix_perms(entry, trash_dir)
        shutil.rmtree(entry)


def _empty_trash(trash_dir: str) -> list[str]:
    """Empty our own trash (leftovers of an interrupted rm).  Returns failures."""
    failures: list[str] = []
    try:
        names = os.listdir(trash_dir)
    except OSError as exc:
        return [f"{trash_dir}: {exc}"]
    for name in names:
        entry = os.path.join(trash_dir, name)
        try:
            _rmtree_in_trash(entry, trash_dir)
        except OSError as exc:
            failures.append(f"{entry}: {exc}")
    return failures


def _trash_and_remove(path: str, trash_dir: str) -> tuple[bool, str]:
    """rename the clone into the trash (same fs), then rmtree it there."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(trash_dir, f"{os.path.basename(path)}-{stamp}")
    if os.path.lexists(dest):
        dest += f"-{os.getpid()}"
    try:
        os.rename(path, dest)
    except OSError as exc:
        return False, f"RENAME-FAILED {path}: {exc} (kept)"
    try:
        _rmtree_in_trash(dest, trash_dir)
    except OSError as exc:
        return False, f"RM-FAILED {dest}: {exc} (clone already out of {path}; next run empties it)"
    return True, f"removed {path}"


def _owned_by(path: str, uid: int) -> bool:
    try:
        return os.lstat(path).st_uid == uid
    except OSError:
        return False


def sweep_standalone_self(
    *, clean: bool, root: str = STANDALONE_ROOT, proc_root: str = "/proc",
    trash_root: str | None = None, main_checkout: str | None = None,
    unit_references: tuple[UnitReference, ...] | None = None,
) -> int:
    """Per-seat self-sweep (T-6798): report, and with clean=True remove, standalone
    clones under `root` that THIS uid owns.  See the module docstring for the rules
    and residuals.  Returns the number of clones removed."""
    me, uid = getpass.getuser(), os.getuid()
    if unit_references is None:
        unit_references, scan_error = systemd_unit_references(accounts=(me,), include_system=True)
        if scan_error is not None:
            print(f"[stale_worktree_sweeper] FAIL-CLOSED: systemd inventory incomplete "
                  f"({scan_error}); keeping every standalone clone.", flush=True)
            return 0
    trash = _trash_dir(trash_root or root, uid)
    trash_ok = True
    try:
        exists = _ensure_trash(trash, uid, create=clean)
    except TrashRefused as exc:
        trash_ok, exists = False, False
        print(f"TRASH-REFUSED {trash}: {exc}; no removals this run.", flush=True)
    if trash_ok and exists:
        if clean:
            for failure in _empty_trash(trash):
                print(f"TRASH-EMPTY-FAILED {failure}", flush=True)
        else:
            print(f"TRASH leftovers: {len(os.listdir(trash))} (emptied on --clean)", flush=True)
    ticket_done = _ticket_done_checker(
        main_checkout or str(Path(__file__).resolve().parent.parent))
    removed = cand = 0
    cand_bytes = 0
    stats: dict = {}
    probe = dict(unit_references=unit_references, proc_root=proc_root, only_uid=uid)

    candidates = _standalone_candidates(root, registered=set(), skip_linked=True)
    for path in candidates:
        ok, reason = classify_standalone(
            me, path, live_remote=True, ticket_done=ticket_done, stats=stats, **probe)
        blocked = stats.get("blocked")
        if blocked and not stats.get("blocked_printed"):
            stats["blocked_printed"] = True
            print(f"[stale_worktree_sweeper] probe blocked by pid {blocked['pid']} "
                  f"({blocked['comm']}): all clones kept ({blocked['reason']})", flush=True)
        owner, _ = _owner_name(path)
        mine = _owned_by(path, uid)
        size = _du_bytes(me, path) if (ok and mine) else None  # only for removable ones
        size_txt = f"{size / (1024 ** 2):.1f}MiB" if size is not None else "-"
        print(f"STANDALONE {path} owner={owner or 'unknown'} verdict="
              f"{'removable-candidate' if ok else 'keep'} size={size_txt} reason={reason}",
              flush=True)
        if not ok:
            continue
        cand += 1
        cand_bytes += size or 0
        if not (clean and trash_ok and mine):
            continue
        # local guards once more (probe, status, refs, walk) right before the rename
        ok2, reason2 = recheck_standalone_live(
            me, path, stats=stats, snapshot=stats.get("snapshots", {}).get(path), **probe)
        if not ok2:
            print(f"RECHECK-KEEP {path}: {reason2}", flush=True)
            continue
        done, msg = _trash_and_remove(path, trash)
        print(f"[removed] {path} (~{(size or 0) / (1024 ** 2):.1f}MiB)" if done else f"[FAILED] {msg}",
              flush=True)
        removed += done
    print(f"[stale_worktree_sweeper] STANDALONE-SELF summary: {cand} removable-candidate(s) of "
          f"{len(candidates)}, {cand_bytes / (1024 ** 2):.1f} MiB; removed {removed} "
          f"({'--clean' if clean else 'report-only'}); skipped "
          f"{stats.get('nondumpable', 0)} non-dumpable same-uid processes, exempted "
          f"{stats.get('setgid_helpers', 0)} setgid system helper processes.", flush=True)
    return removed


def sweep_gc_logs(*, clean: bool) -> None:
    """Inspect stale gc.logs across all repos (T-1691), and heal in clean mode.

    A clean sweep prunes stale worktree refs before healing because a dead
    worktree can be the cause of the gc.log.  The default dry-run is strictly
    observational: it inspects and reports gc.log state without pruning refs.
    Best-effort per repo.
    """
    for user, repo in REPOS:
        if clean:
            _git(user, repo, "worktree", "prune")  # ensure cause is pruned before healing
        try:
            msg = heal_stale_gc_log(user, repo, clean=clean)
        except (OSError, subprocess.SubprocessError) as exc:
            msg = f"[gc.log probe error] {repo}: {exc!r} (non-fatal)"
        if msg:
            print(msg, flush=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--clean", action="store_true", help="actually remove (default: dry-run report)")
    p.add_argument("--standalone-self", action="store_true",
                   help="per-seat self-sweep of standalone /tmp clones this uid owns (T-6798)")
    p.add_argument("--probe-pids-json", metavar="JSON", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.probe_pids_json is not None:  # internal: gid re-probe helper (run under sg)
        return _probe_pids_main(args.probe_pids_json)
    if args.standalone_self:
        sweep_standalone_self(clean=args.clean)
        return 0
    sweep(clean=args.clean)
    sweep_gc_logs(clean=args.clean)  # T-1691: heal gc-blocking stale logs too
    return 0  # Exit 0 always: a backstop sweeper must not fail its own timer.


if __name__ == "__main__":
    raise SystemExit(main())
