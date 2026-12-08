#!/usr/bin/env python3
"""codex_launch_rotation.py: bounded thread rotation at a controller-owned codex seat's launch (T-7432).

Intent: threads grow without bound (cold resume ~20s at 116 MB). Rotation belongs to whoever owns
the seat lifecycle, which for every codex seat is now the runtime controller. The PRE-LAUNCH point
is not proof the seat is down (the controller builds the spec before ``respawn-pane -k``; a
replace=True launch over a live pane declines, see harness_adapter/codex.py), so a live
app-server on the seat's socket declines. No unit is stopped or started and no lease is needed.

Rotate iff ALL hold; any doubt (or any exception) resumes the old thread exactly as today:
  1. thread.json names a thread and its rollout is found;
  2. the thread is due (age > max_age_days or size > max_mb; codex_thread_rotate's thresholds);
  3. a rotation ack exists (codex_rotation_ack) naming THAT thread;
  4. the rollout's last write is at most acked_at + TRAILING_FLUSH_S (a seat writes its trailing
     flush shortly after the HANDOFF; a later write means the seat did more after the ack);
  5. (T-7452) the outgoing runtime record (runtime.json, not yet rewritten at pre-launch) names
     harness codex and is not stale against active-runtime.json, and the ack does not postdate the
     rollout's last write by more than TRAILING_FLUSH_S;
  6. the archive group is writable, the rollout archives, and Chronicle's session-end (cause
     thread-rotation) really archives it.
Then thread.json moves to thread-history/ (codex_thread_rotate._rebind) so the launch starts a
fresh thread. The rollout is archived, never deleted. The ack is cleared only after the rebind.
"""
from __future__ import annotations

import json
import re
import os
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import codex_handoff_checkpoint as chk  # noqa: E402
from tools import codex_rotation_ack as ack_mod  # noqa: E402
from tools import codex_thread_rotate as rot  # noqa: E402

TRAILING_FLUSH_S = 120.0
ROTATION_PERSONAS = tuple(rot.PERSONAS)


@dataclass(frozen=True)
class LaunchRotation:
    status: str          # rotated | declined
    reason: str = ""
    retired_thread_id: Optional[str] = None
    alertable: bool = False   # an ERROR-class decline (not a normal "not due"/"no ack")


def _decline(reason: str, *, alertable: bool = False) -> LaunchRotation:
    return LaunchRotation("declined", reason, None, alertable)


def maybe_rotate_at_launch(
    *, persona: str, home: Path, state_dir: Path, codex_home: Path,
    now: Optional[float] = None,
    max_age_days: float = 3.0, max_mb: float = 60.0,
    archive_group: Optional[str] = rot.chronicle.NATIVE_TRANSCRIPT_GROUP,
    chronicle_root: Optional[Path] = None, persona_state_root: Optional[Path] = None,
    log_dir: Optional[Path] = None,
    archive_fn=rot.default_archive, session_end_fn=rot.default_session_end,
    group_problem: Callable[[Optional[str]], Optional[str]] = rot.archive_group_problem,
    send=chk._mailbox_send,
) -> LaunchRotation:
    """Never raises; see the module docstring for the decision rule."""
    try:
        return _maybe_rotate(
            persona=persona, home=Path(home), state_dir=Path(state_dir), codex_home=Path(codex_home),
            now=time.time() if now is None else now, max_age_days=max_age_days, max_mb=max_mb,
            archive_group=archive_group, chronicle_root=chronicle_root,
            persona_state_root=persona_state_root, log_dir=log_dir, archive_fn=archive_fn,
            session_end_fn=session_end_fn, group_problem=group_problem, send=send)
    except Exception as exc:  # noqa: BLE001 -- fail open toward resuming the old thread
        return _decline(f"{type(exc).__name__}: {exc}", alertable=True)


def _maybe_rotate(*, persona, home, state_dir, codex_home, now, max_age_days, max_mb, archive_group,
                  chronicle_root, persona_state_root, log_dir, archive_fn, session_end_fn,
                  group_problem, send) -> LaunchRotation:
    if persona not in ROTATION_PERSONAS:
        return _decline(f"persona {persona!r} is not covered by launch rotation")
    # T-7452: pre-launch runs before the controller persists the NEW runtime record, so runtime.json
    # still names the OUTGOING runtime. Rotate only out of a codex runtime: after a claude runtime
    # (specialist's primary) the session-end below would archive and claim the claude session's record
    # and pane log as this thread's.
    state_root = persona_state_root if persona_state_root is not None else rot.sc.persona_state_root()
    codex_out, why = ack_mod.runtime_is_codex(persona, state_root)
    if not codex_out:
        return _decline(f"outgoing runtime: {why}")
    thread_json = state_dir / "thread.json"
    old_id = rot._read_id(thread_json)
    if not old_id:
        if not thread_json.exists():
            orphan = orphaned_thread_reason(state_dir, codex_home)
            if orphan:
                return _decline(orphan, alertable=True)
        return _decline("no thread record")
    rollout = rot.find_rollout(codex_home, old_id)
    if rollout is None:
        return _decline(f"thread {old_id} has no rollout")
    age_days = (now - rot.thread_start(rollout)) / 86400.0
    st = rollout.stat()
    size_mb = st.st_size / (1024 * 1024)
    if age_days <= max_age_days and size_mb <= max_mb:
        return _decline(f"not due ({age_days:.1f}d, {size_mb:.1f}MB)")
    ack = ack_mod.read_ack(state_dir, now=now)
    if ack is None:
        return _decline("no valid rotation ack")
    if ack["thread_id"] != old_id:
        return _decline(f"ack names thread {ack['thread_id']}, bound thread is {old_id}")
    if st.st_mtime > ack["acked_at"] + TRAILING_FLUSH_S:
        return _decline("rollout written after the ack's trailing-flush window")
    # T-7452: and the ack must not postdate the thread's last write by more than that window. The
    # HANDOFF that licenses rotation is written DURING the thread's own last turn (its trailing
    # flush follows it), so an ack stamped well after the rollout went quiet was written by some
    # later runtime (specialist's claude), whose HANDOFF never captured this thread. Independent of
    # the runtime records, which can be stale.
    if ack["acked_at"] > st.st_mtime + TRAILING_FLUSH_S:
        return _decline("ack postdates the thread's last write: its HANDOFF is not this thread's")
    problem = group_problem(archive_group)
    if problem:
        return _decline(f"archive group: {problem}", alertable=True)
    cfg = rot.Config(persona=persona, home=home, state_dir=state_dir, codex_home=codex_home,
                     max_age_days=max_age_days, max_mb=max_mb, chronicle_root=chronicle_root,
                     persona_state_root=persona_state_root, log_dir=log_dir, archive_group=archive_group)
    when = datetime.fromtimestamp(now, tz=timezone.utc)
    pointer = archive_fn(cfg, old_id, rollout, when.isoformat().replace("+00:00", "Z"))
    end = session_end_fn(cfg, pointer, old_id, when)
    results = end.get("results") or []
    first = results[0] if results else {}
    if (end.get("status") == "failed" or any(r.get("status") == "failed" for r in results)
            or first.get("status") not in ("archived", "paired") or not first.get("record")):
        return _decline(f"Chronicle session-end did not archive: {end.get('error') or results}",
                        alertable=True)
    rot._rebind(cfg, old_id, rollout, pointer, now)
    ack_mod.clear_ack(state_dir)
    try:
        send(str(chk.MAILBOX_ROOT / chk.SEAT_INBOX[persona]),
             rot.SEED_TEXT.format(old=old_id, path=pointer.get("path")), rot.SEED_SUBJECT)
    except Exception as exc:  # noqa: BLE001 -- rotation stands; the seed is best effort
        print(f"[codex_launch_rotation] seed mail failed: {exc}", file=sys.stderr)
    return LaunchRotation("rotated", f"rotated {old_id}; archive {pointer.get('path')}", old_id)


DECLINE_MARKER = "rotation-decline.json"


def report_decline(state_dir: Path, result: LaunchRotation, alert: Callable[[str], None]) -> bool:
    """Transition-only alert for an ERROR-class decline: fires when its reason class differs from
    the last alerted one (marker beside thread.json); a non-error outcome clears the marker so a
    recurrence alerts again. Never raises. True when an alert was sent."""
    import json
    import os
    try:
        marker = Path(state_dir) / DECLINE_MARKER
        if not result.alertable:
            marker.unlink(missing_ok=True)
            return False
        klass = result.reason.split(":", 1)[0][:60]
        try:
            prior = json.loads(marker.read_text(encoding="utf-8")).get("reason_class")
        except (OSError, ValueError, AttributeError):
            prior = None
        if prior == klass:
            return False
        alert(f"codex launch rotation declined (old thread resumed): {result.reason}")
        tmp = marker.with_name(f".{DECLINE_MARKER}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps({"reason_class": klass, "ts": time.time()}) + "\n", encoding="utf-8")
        os.replace(tmp, marker)
        return True
    except Exception:  # noqa: BLE001
        return False


ALERT_VOCAB = "codex-launch-rotation-declined"


def default_alert(persona: str) -> Callable[[str], None]:
    """Route an alertable decline through the repo's failure-alert helper (lazy import, as
    session_chronicle does), falling back to stderr if the import or the route fails."""
    def _alert(msg: str) -> None:
        try:
            from tools.inbox_consumer import route_failure_alert  # lazy: heavy import, only on a real fault
            route_failure_alert(persona, msg, ALERT_VOCAB)
        except Exception as exc:  # noqa: BLE001
            print(f"[codex_launch_rotation persona={persona}] {msg} (alert route failed: {exc!r})",
                  file=sys.stderr)
    return _alert


ORPHAN_EPISODE_MARKER = "orphan-wrapper-episode.json"


def _wrapper_identity(reason: str, proc: Path) -> tuple[Optional[int], Optional[int]]:
    """(wrapper pid, its /proc starttime) for an orphan-wrapper reason; starttime None when unreadable."""
    m = re.match(re.escape(ORPHAN_REASON_PREFIX) + r"(\d+) with live codex pid", reason)
    if not m:
        return None, None
    pid = int(m.group(1))
    try:
        f = _stat_fields(pid, proc)
    except Exception:  # noqa: BLE001
        return pid, None
    return pid, (f[1] if f else None)


def _read_marker(marker: Path) -> Optional[dict]:
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or type(doc.get("wrapper_pid")) is not int:
        return None                                   # unreadable or malformed reads as absent
    return doc


def report_orphan_wrapper(state_dir: Path, reason: Optional[str], alert: Callable[[str], None],
                          persona: str = "", proc_root: Path = Path("/proc")) -> bool:
    """T-7723: edge-triggered episode alert for 'rotation blocked by an orphaned wrapper'. The marker
    records the wrapper pid and its starttime. An orphan reason naming a wrapper that is not the
    recorded live one writes the marker (atomically) and THEN alerts; the same wrapper stays quiet
    (even with a new codex pid). The episode ends ONLY when the reason is None (down) or the recorded
    wrapper is gone (dead, or its starttime changed: pid reuse); a generic or unsure alive reading
    while it is still live leaves the marker alone. Never raises. True when an alert was sent."""
    try:
        marker = Path(state_dir) / ORPHAN_EPISODE_MARKER
        prior = _read_marker(marker)
        if not is_orphan_wrapper_reason(reason):
            if reason is None:
                marker.unlink(missing_ok=True)
            elif prior is not None:
                try:
                    now = _stat_fields(prior["wrapper_pid"], proc_root)
                    gone = (now is None or not _live(prior["wrapper_pid"], proc_root)
                            or now[1] != prior.get("wrapper_start"))
                except Exception:  # noqa: BLE001 -- unsure: the episode is not proven over
                    gone = False
                if gone:
                    marker.unlink(missing_ok=True)
            elif marker.exists():
                marker.unlink(missing_ok=True)         # malformed leftover
            return False
        pid, start = _wrapper_identity(reason, proc_root)
        if pid is None:
            return False
        if prior is not None and prior["wrapper_pid"] == pid and prior.get("wrapper_start") == start:
            return False
        tmp = marker.with_name(f".{ORPHAN_EPISODE_MARKER}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps({"reason": reason, "wrapper_pid": pid, "wrapper_start": start,
                                   "ts": time.time()}) + "\n", encoding="utf-8")
        os.replace(tmp, marker)
        who = f"persona {persona}: " if persona else ""
        try:
            alert(f"codex launch rotation blocked ({who}{reason}): the wrapper is outside the seat pane "
                  "and the tmux, so the controller cannot stop it. Rotation stays blocked (old thread "
                  "resumes) until the wrapper exits; the operator must stop it by hand.")
        except Exception:  # noqa: BLE001 -- alert lost: re-arm so the next launch retries
            marker.unlink(missing_ok=True)
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


_ANCESTRY_MAX = 64          # T-7639: bounded /proc ppid walk


def _peer_pid(s: socket.socket) -> Optional[int]:
    """The listener's pid via SO_PEERCRED on a CONNECTED AF_UNIX client socket (Linux), or None."""
    try:
        raw = s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid = struct.unpack("3i", raw)[0]
        return pid if pid > 0 else None
    except OSError:
        return None


def _stat_fields(pid: int, proc: Path) -> Optional[tuple[int, int]]:
    """(ppid, starttime) from /proc/<pid>/stat; None when the pid is gone. Other read errors raise."""
    try:
        tail = (proc / str(pid) / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    except ProcessLookupError:
        return None
    return int(tail[1]), int(tail[19])


def _live(pid: int, proc: Path) -> bool:
    """True when ``pid`` exists and is not a zombie/dead entry (an exited, unreaped binder is gone)."""
    try:
        state = (proc / str(pid) / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in ("Z", "X", "x")


def _default_pane_pid(target: str) -> tuple[str, Optional[int]]:
    """('pid', n) for the EXACT target pane with a live process; ('none', None) when tmux positively
    reports no such pane, no server, or a dead pane (remain-on-exit); ('unknown', None) otherwise.
    T-7639 review S3: tmux falls back to ANOTHER pane for a missing target, so the reply's session,
    window and pane index must equal the target's (as _probe_pane's T-5166 check does)."""
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", target,
                            "#{session_name}\t#{window_name}\t#{window_index}\t#{pane_index}\t#{pane_pid}\t#{pane_dead}"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if r.returncode == 0:
        try:
            sess, win, win_idx, idx, pid, dead = r.stdout.rstrip("\n").split("\t")
            want_sess, rest = target.split(":", 1)
            want_win, want_idx = rest.rsplit(".", 1)
        except ValueError:
            return "unknown", None
        if (sess, idx) != (want_sess, want_idx) or want_win not in (win, win_idx):   # window by name or index
            return "unknown", None
        if dead == "1":
            return "none", None
        try:
            return "pid", int(pid)
        except ValueError:
            return "unknown", None
    err = (r.stderr or "").lower()
    if "can't find" in err or "no server running" in err or ("error connecting" in err and "no such file" in err):
        return "none", None
    return "unknown", None


def _argv(pid: int, proc: Path) -> Optional[tuple[str, ...]]:
    try:
        raw = (proc / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    parts = tuple(p.decode("utf-8", "replace") for p in raw.split(b"\0") if p)
    return parts or None


def _is_controller_wrapper(argv: tuple[str, ...]) -> bool:
    """The controller-owned codex wrapper: by construction it lives in the controller's seat pane."""
    return "--controller-owned" in argv and any(Path(a).name == "appserver_supervise.py" for a in argv)


def _in_some_tmux(pid: int, proc: Path) -> Optional[bool]:
    """True when ``pid`` or an ancestor is a tmux server (it lives in SOME tmux session, maybe not the
    seat's controller pane: a bare seat); False when the walk reaches pid 1/0 without one (an orphan);
    None when unsure."""
    cur = pid
    for _ in range(_ANCESTRY_MAX):
        try:
            comm = (proc / str(cur) / "comm").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        if comm.startswith("tmux"):
            return True
        f = _stat_fields(cur, proc)
        if f is None:
            return None
        if f[0] in (0, 1) or f[0] == cur:
            return False
        cur = f[0]
    return None


def _under(pid: int, ancestor: int, proc: Path) -> Optional[bool]:
    """True when ``ancestor`` is ``pid`` or one of its ancestors; False when the walk reaches pid 1/0
    without it; None when unsure. T-7639 condition 3: pid reuse is guarded by re-reading every walked
    pid's starttime after the walk; any change is 'unsure'."""
    seen: list[tuple[int, int]] = []
    cur = pid
    for _ in range(_ANCESTRY_MAX):
        f = _stat_fields(cur, proc)
        if f is None:
            return None if cur != pid else False   # the start pid vanishing mid-walk is handled by the caller
        seen.append((cur, f[1]))
        if cur == ancestor:
            break
        if f[0] in (0, 1) or f[0] == cur:
            cur = -1
            break
        cur = f[0]
    else:
        return None
    for walked, start in seen:
        again = _stat_fields(walked, proc)
        if again is None or again[1] != start:
            return None
    return cur == ancestor


def _listener_inode(public_socket: Path, proc: Path) -> Optional[int]:
    """The inode of THE listening unix socket bound at ``public_socket`` (/proc/net/unix); None when
    there is none, or more than one (T-7639 review S4: a stale listener keeps the path after unlink,
    so a duplicate is ambiguous)."""
    want, found = str(public_socket), []
    for line in (proc / "net" / "unix").read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split()
        # Num RefCount Protocol Flags Type St Inode Path ; Flags 00010000 = __SO_ACCEPTCON (listening)
        if len(parts) >= 8 and parts[7] == want and int(parts[3], 16) & 0x10000:
            found.append(int(parts[6]))
    return found[0] if len(found) == 1 else None


_HOLDER_SCAN_MAX = 4096     # T-7639: bounded scan of the seat uid's processes


def _inode_holders(inode: int, proc: Path, uid: int) -> Optional[list[int]]:
    """Every process of ``uid`` holding socket:[inode]; None when unsure (T-7639 review S1: the WHOLE
    uid, not just the pane, so a forked holder in another session is seen; S2: one fd closing
    mid-scan skips only that fd). as.sock is a 0600 seat-owned socket served by the seat's own uid,
    so other uids' (unreadable) fd tables are out of scope."""
    want, held, scanned = f"socket:[{inode}]", [], 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except FileNotFoundError:
            continue
        scanned += 1
        if scanned > _HOLDER_SCAN_MAX:
            return None
        pid = int(entry.name)
        try:
            fds = list((entry / "fd").iterdir())
        except FileNotFoundError:
            continue
        except OSError:
            if _could_hold_as_sock(pid, proc):
                return None
            continue
        for fd in fds:
            try:
                if os.readlink(fd) == want:
                    held.append(pid)
                    break
            except FileNotFoundError:
                continue
            except OSError:
                if _could_hold_as_sock(pid, proc):
                    return None
                break
    return held


def _could_hold_as_sock(pid: int, proc: Path) -> bool:
    """For a same-uid process whose fd table cannot be read (non-dumpable, or a sandboxed unit: here
    (sd-pam), gpg-agent, dbus, the runtime controller, the watchers): could it hold as.sock's listening
    inode? Only the wrapper binds it, and the wrapper starts its children with close_fds, so a process
    is a possible holder when an argument is appserver_supervise.py or argv[0] is a codex binary. An
    unreadable argv on a LIVE process is a possible holder (unsure); a dead/zombie entry is not."""
    argv = _argv(pid, proc)
    if argv is None:
        return _live(pid, proc)
    return (Path(argv[0]).name.startswith("codex")
            or any(Path(a).name == "appserver_supervise.py" for a in argv))


def _orphan_wrapper(pid: int, pane_pid: Optional[int], proc: Path) -> Optional[bool]:
    """T-7639 review B1. True ONLY for a live controller-owned wrapper that is neither under the seat
    pane nor inside any tmux session (that mode's invariant is that it lives in the controller pane).
    False when it is provably a live runtime: under the pane, inside some tmux session, or any other
    argv (a systemd-unit-mode wrapper, a manual run, anything unknown). None when unsure."""
    if pane_pid is not None:
        under = _under(pid, pane_pid, proc)
        if under is None:
            return None
        if under:
            return False
    argv = _argv(pid, proc)
    if argv is None:
        return None
    if not _is_controller_wrapper(argv):
        return False
    in_tmux = _in_some_tmux(pid, proc)
    if in_tmux is None:
        return None
    if in_tmux:
        return False
    # review (design): an orphaned wrapper whose codex app-server child is still alive may still be
    # writing the rollout, so it is NOT an orphan for rotation's purposes.
    busy = _has_live_codex_descendant(pid, proc)
    return None if busy is None else not busy


def _live_codex_descendant(pid: int, proc: Path) -> Optional[int]:
    """T-7723: the pid of a live descendant of ``pid`` running a codex binary (argv[0] basename codex*);
    0 when there is none; None if unsure."""
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            f = _stat_fields(int(entry.name), proc)
        except OSError:
            continue
        if f is not None:
            children.setdefault(f[0], []).append(int(entry.name))
    todo, seen = list(children.get(pid, [])), 0
    while todo:
        child = todo.pop()
        seen += 1
        if seen > _HOLDER_SCAN_MAX:
            return None
        if _live(child, proc):
            argv = _argv(child, proc)
            if argv is None:
                return None
            if Path(argv[0]).name.startswith("codex"):
                return child
        todo += children.get(child, [])
    return 0


def _has_live_codex_descendant(pid: int, proc: Path) -> Optional[bool]:
    """True when a live descendant of ``pid`` runs a codex binary (argv[0] basename codex*); None if unsure."""
    found = _live_codex_descendant(pid, proc)
    return None if found is None else found != 0


ORPHAN_REASON_PREFIX = "orphan wrapper pid "
GENERIC_ALIVE_REASON = "seat runtime is alive"


def is_orphan_wrapper_reason(reason: Optional[str]) -> bool:
    return isinstance(reason, str) and reason.startswith(ORPHAN_REASON_PREFIX)


def _orphan_codex_child(pid: int, pane_pid: Optional[int], proc: Path) -> Optional[int]:
    """T-7723: the live codex pid behind a controller-owned wrapper that is neither under the seat pane
    nor in any tmux (the controller's graceful stop cannot reach it); None for anything else or unsure.
    Diagnostic only: it never decides alive/down."""
    try:
        if pane_pid is not None and _under(pid, pane_pid, proc) is not False:
            return None
        argv = _argv(pid, proc)
        if argv is None or not _is_controller_wrapper(argv) or _in_some_tmux(pid, proc) is not False:
            return None
        child = _live_codex_descendant(pid, proc)
        return child or None
    except Exception:  # noqa: BLE001
        return None


def runtime_alive_reason(public_socket: Path, *, timeout: float = 1.0, pane_target: Optional[str] = None,
                  pane_pid_of: Optional[Callable[[str], tuple[str, Optional[int]]]] = None,
                  proc_root: Path = Path("/proc")) -> Optional[str]:
    """T-7723: None when down, else the reason it reads alive (``orphan wrapper pid N with live codex pid M``
    for an unreachable orphan, else the generic text). Semantics are exactly ``runtime_alive``.

    True when a codex app-server supervisor is serving ``public_socket`` (its as.sock). A live
    outgoing runtime is still writing the rollout, so launch rotation must not archive it.
    Only ENOENT / ECONNREFUSED prove the runtime is down; any other outcome (success, timeout,
    EACCES, ...) reads as alive, because unknown must not stand in for 'down'.

    T-7639: with ``pane_target`` (the seat's controller tmux pane), a listener that answers is
    DOWN only on positive proof that nothing live is behind it: the SO_PEERCRED pid is dead (or a
    zombie) or an orphaned controller-owned wrapper (_orphan_wrapper), AND every live process of the
    seat uid holding the listening inode is such an orphan too. Any other live listener or holder (in
    the pane, in any tmux session, a unit-mode or unknown argv) and every unknown read ALIVE.
    Without ``pane_target`` the behaviour is unchanged."""
    alive = GENERIC_ALIVE_REASON
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(str(public_socket))
        peer = _peer_pid(s) if pane_target else None
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    except OSError:
        return alive
    finally:
        s.close()
    if not pane_target or peer is None:
        return alive
    try:
        kind, pane_pid = (pane_pid_of or _default_pane_pid)(pane_target)   # looked up at call time (patchable)
        if kind == "unknown":
            return alive
        pane = pane_pid if kind == "pid" else None
        if _live(peer, proc_root) and _orphan_wrapper(peer, pane, proc_root) is not True:
            return _alive_reason(peer, pane, proc_root)
        inode = _listener_inode(public_socket, proc_root)
        if inode is None:
            return alive
        holders = _inode_holders(inode, proc_root, os.getuid())
        if holders is None:
            return alive
        if not holders:
            return alive                        # it answered, so SOMETHING holds it; unseen = unknown (review S-b)
        for h in holders:
            if _live(h, proc_root) and _orphan_wrapper(h, pane, proc_root) is not True:
                return _alive_reason(h, pane, proc_root)
        return None
    except Exception:  # noqa: BLE001 -- any surprise is 'unsure', never 'down'
        return alive


def _alive_reason(pid: int, pane_pid: Optional[int], proc: Path) -> str:
    child = _orphan_codex_child(pid, pane_pid, proc)
    return GENERIC_ALIVE_REASON if child is None else f"{ORPHAN_REASON_PREFIX}{pid} with live codex pid {child}"


def runtime_alive(public_socket: Path, *, timeout: float = 1.0, pane_target: Optional[str] = None,
                  pane_pid_of: Optional[Callable[[str], tuple[str, Optional[int]]]] = None,
                  proc_root: Path = Path("/proc")) -> bool:
    """True when a codex app-server supervisor is serving ``public_socket`` (see runtime_alive_reason)."""
    return runtime_alive_reason(public_socket, timeout=timeout, pane_target=pane_target,
                                pane_pid_of=pane_pid_of, proc_root=proc_root) is not None




# ------------------------------------------------------------------ launch expectation
@dataclass(frozen=True)
class Expectation:
    """What the adapter should expect the launched writer to report as its thread.

    strict: the supervisor will RESUME (or refuse) ``thread_id``; the receipt must name it.
    fresh:  the supervisor will START a fresh thread; the receipt must name the thread recorded in
            thread.json when it is checked, and none of ``retired``."""
    mode: str
    thread_id: Optional[str]
    retired: frozenset


def _history_ids(state_dir: Path) -> tuple[list[str], Optional[str]]:
    """(all retired thread ids, the newest entry's id) from thread-history/*.json."""
    ids: list[str] = []
    for hist in sorted((state_dir / rot.HISTORY_DIR).glob("*.json")):
        try:
            doc = json.loads(hist.read_text(encoding="utf-8"))
            tid = doc.get("old_thread_id")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(tid, str) and tid:
            ids.append(tid)
    return ids, (ids[-1] if ids else None)


ROTATION_SKEW_S = 5.0


def _newest_rotated_at(state_dir: Path) -> tuple[bool, Optional[float]]:
    """(has_history, newest entry's rotated_at as epoch seconds or None when unparseable)."""
    for hist in sorted((state_dir / rot.HISTORY_DIR).glob("*.json"), reverse=True):
        try:
            doc = json.loads(hist.read_text(encoding="utf-8"))
            if not (isinstance(doc.get("old_thread_id"), str) and doc["old_thread_id"]):
                continue
        except (OSError, ValueError, AttributeError):
            continue
        stamp = doc.get("rotated_at")
        try:
            if isinstance(stamp, str):
                return True, datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        return True, None
    return False, None


SUPERVISOR_ORIGINATOR = "pantheon_codex_supervisor"  # appserver_supervise client_name
_META_READ_LIMIT = 1 << 20


def _may_be_supervisor_thread(rollout: Path) -> bool:
    """False only when the rollout's session_meta PROVES another codex client wrote it (a
    `codex exec`/TUI audit or probe under the same account: originator != the supervisor's
    client_name). Anything unreadable or unparseable counts as a possible orphan (fail closed)."""
    try:
        with open(rollout, "rb") as fh:
            first = fh.readline(_META_READ_LIMIT)
        meta = json.loads(first)
        payload = meta.get("payload") if isinstance(meta, dict) else None
        originator = payload.get("originator") if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 -- unknown must not stand in for 'foreign'
        return True
    if meta.get("type") != "session_meta" or not isinstance(originator, str) or not originator:
        return True
    return originator == SUPERVISOR_ORIGINATOR


def orphaned_thread_reason(state_dir: Path, codex_home: Path) -> Optional[str]:
    """T-7454: why a MISSING thread.json is NOT a legal fresh launch, else None.

    Fresh is legal after a rotation (thread.json moved to thread-history/) only while no rollout
    under codex_home/sessions was written after the newest entry's rotated_at (+ skew): a newer
    rollout is a live thread the supervisor would orphan by starting fresh. Unknown stands for
    'not proven fresh': an unparseable rotated_at with any rollout present also refuses."""
    has_history, rotated_at = _newest_rotated_at(Path(state_dir))
    if not has_history:
        return None
    for rollout in sorted((Path(codex_home) / "sessions").glob("*/*/*/rollout-*.jsonl")):
        try:
            mtime = rollout.stat().st_mtime
        except OSError:
            continue
        if not _may_be_supervisor_thread(rollout):
            continue
        if rotated_at is None:
            return f"orphan risk: rotation time of the newest thread-history entry is unreadable and {rollout.name} exists"
        if mtime > rotated_at + ROTATION_SKEW_S:
            return f"orphan risk: {rollout.name} was written after the last rotation and thread.json is missing"
    return None


def supervisor_decision(record: Optional[dict], has_rollout: Callable[[str], bool]) -> tuple[str, str]:
    """MIRRORS harness/codex/appserver_supervise.decide_thread exactly (a drift test pins it):
    ('resume', id) | ('fresh', reason) | ('refuse', reason)."""
    if record is None:
        return "fresh", "no recorded thread"
    tid = record["thread_id"]
    if has_rollout(tid):
        return "resume", tid
    if record.get("materialized"):
        return "refuse", f"recorded thread {tid} was materialized but its rollout is gone"
    return "fresh", f"recorded thread {tid} never materialized (no rollout); nothing to lose"


def launch_expectation(state_dir: Path, codex_home: Path) -> Expectation:
    """Derive the readiness expectation with the supervisor's own rule. ValueError when the seat
    has no record AND no rotation history (no legal launch: unchanged from before T-7432)."""
    state_dir = Path(state_dir)
    history, newest = _history_ids(state_dir)
    try:
        doc = json.loads((state_dir / "thread.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        if newest is None:
            raise ValueError("no thread record and no rotation history")
        orphan = orphaned_thread_reason(state_dir, codex_home)
        if orphan:
            raise ValueError(orphan)
        # A rotated launch that died before the supervisor recorded the fresh thread: still a
        # legal fresh launch, durable across adapters and restarts.
        return Expectation("fresh", None, frozenset(history))
    if not isinstance(doc, dict) or type(doc.get("thread_id")) is not str or not doc["thread_id"]:
        raise ValueError("invalid recorded thread")
    action, detail = supervisor_decision(doc, lambda t: rot.find_rollout(Path(codex_home), t) is not None)
    if action == "fresh":
        return Expectation("fresh", None, frozenset(history) | {doc["thread_id"]})
    # resume, or refuse (the supervisor exits; readiness then never matches, which is loud)
    return Expectation("strict", doc["thread_id"], frozenset())
