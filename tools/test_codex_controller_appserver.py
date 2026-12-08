"""T-5740 controller-owned launch selection and controller-safe rollback."""
from __future__ import annotations

import json
import os
import base64
import hashlib
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from unittest import mock
from pathlib import Path

from tools.harness_adapter.codex import CodexHarnessAdapter
from tools.persona_bringup import load_binding
from tools import runtime_controller


REPO = Path(__file__).resolve().parent.parent
REAL_WRAPPER_READINESS_TIMEOUT_SECONDS = 120


def _read_exact(conn, count):
    out = b""
    while len(out) < count:
        chunk = conn.recv(count - len(out))
        if not chunk:
            raise EOFError
        out += chunk
    return out


class ManagedWriterServer:
    """Minimal real AF_UNIX WebSocket app-server for the writer CLI subprocess."""

    def __init__(self, path: Path, *, thread_id: str, cwd: str,
                 model: str = "gpt-fake", hold_loaded_list: bool = False):
        self.path, self.thread_id, self.cwd, self.model = path, thread_id, cwd, model
        self.methods = []
        self.loaded_list_request = threading.Event()
        self.release_loaded_list_response = threading.Event()
        if not hold_loaded_list:
            self.release_loaded_list_response.set()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        self.sock.listen(1)
        self.sock.settimeout(0.1)
        self.stopping = threading.Event()
        self.connection_lock = threading.Lock()
        self.connections = set()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        self.release_loaded_list_response.set()
        self.sock.close()
        with self.connection_lock:
            connections = list(self.connections)
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.thread.join(1)
        self.path.unlink(missing_ok=True)
        if self.thread.is_alive():
            raise RuntimeError("managed writer listener thread did not stop")

    def _send(self, conn, doc):
        body = json.dumps(doc).encode()
        if len(body) < 126:
            header = bytes([0x81, len(body)])
        else:
            header = bytes([0x81, 126]) + struct.pack(">H", len(body))
        conn.sendall(header + body)

    def _serve(self):
        try:
            while not self.stopping.is_set():
                try:
                    conn, _ = self.sock.accept()
                except socket.timeout:
                    continue
                if self.stopping.is_set():
                    conn.close()
                    return
                with self.connection_lock:
                    self.connections.add(conn)
                try:
                    self._serve_connection(conn)
                finally:
                    with self.connection_lock:
                        self.connections.discard(conn)
        except (EOFError, OSError):
            return

    def _serve_connection(self, conn):
        with conn:
            request = b""
            while b"\r\n\r\n" not in request:
                request += conn.recv(4096)
            key = next(line.split(b":", 1)[1].strip() for line in request.splitlines()
                       if line.lower().startswith(b"sec-websocket-key:"))
            accept = base64.b64encode(hashlib.sha1(
                key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                         b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            while True:
                b0, b1 = _read_exact(conn, 2)
                length = b1 & 0x7f
                if length == 126:
                    length = struct.unpack(">H", _read_exact(conn, 2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", _read_exact(conn, 8))[0]
                mask = _read_exact(conn, 4) if b1 & 0x80 else b""
                payload = _read_exact(conn, length)
                if mask:
                    payload = bytes(value ^ mask[i % 4] for i, value in enumerate(payload))
                if b0 & 0x0f == 0x8:
                    return
                doc = json.loads(payload)
                method = doc.get("method")
                self.methods.append(method)
                if "id" not in doc:
                    continue
                if method == "thread/resume":
                    result = {"thread": {"id": self.thread_id, "status": {"type": "idle"}},
                              "cwd": self.cwd, "model": self.model}
                elif method == "account/read":
                    result = {"account": {"email": "watchman@example.test"}}
                elif method == "thread/loaded/list":
                    result = {"data": [self.thread_id], "nextCursor": None}
                else:
                    result = {}
                if method == "thread/loaded/list":
                    self.loaded_list_request.set()
                    self.release_loaded_list_response.wait()
                self._send(conn, {"id": doc["id"], "result": result})


@dataclass(frozen=True)
class _ProcessGroupIdentity:
    pid: int
    pgrp: int
    sid: int
    starttime: int


def _process_identity(pid: int) -> _ProcessGroupIdentity | None:
    try:
        tail = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        return _ProcessGroupIdentity(pid, int(tail[2]), int(tail[3]), int(tail[19]))
    except (FileNotFoundError, ProcessLookupError):
        return None


def _record_fake_identity(pidfile: Path) -> None:
    identity = _process_identity(os.getpid())
    if identity is None:
        raise RuntimeError("fake process disappeared before recording its identity")
    role = "app-server" if len(sys.argv) > 1 and sys.argv[1] == "app-server" else "tui"
    record = {
        "pid": identity.pid,
        "pgrp": identity.pgrp,
        "sid": identity.sid,
        "starttime": identity.starttime,
        "role": role,
    }
    with open(pidfile, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _run_fake_codex() -> int:
    """Disposable app-server/TUI process for the real wrapper boundary test."""
    pidfile = Path(os.environ["T5740_FAKE_PIDFILE"])
    _record_fake_identity(pidfile)
    if len(sys.argv) > 1 and sys.argv[1] == "app-server":
        listen = sys.argv[sys.argv.index("--listen") + 1]
        server = ManagedWriterServer(
            Path(listen.removeprefix("unix://")),
            thread_id=os.environ["T5740_FAKE_THREAD"],
            cwd=os.environ["T5740_FAKE_CWD"],
            model=os.environ["T5740_FAKE_MODEL"],
        )
        signal.signal(signal.SIGTERM, lambda *_: raise_system_exit())
        signal.signal(signal.SIGINT, lambda *_: raise_system_exit())
        try:
            while True:
                signal.pause()
        finally:
            server.close()
    signal.signal(signal.SIGTERM, lambda *_: raise_system_exit())
    signal.signal(signal.SIGINT, lambda *_: raise_system_exit())
    while True:
        signal.pause()


def raise_system_exit() -> None:
    raise SystemExit(0)


def _pid_alive(pid: int) -> bool:
    """True while ``pid`` is running; a zombie (state Z) counts as dead."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    # comm may contain spaces/parens; the state letter follows the last ")".
    return stat.rpartition(")")[2].split()[0] != "Z"


def _proc_stat(pid: int):
    """(state, ppid, pgrp, sid, starttime) for ``pid`` or None when it is gone."""
    try:
        tail = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        return tail[0], int(tail[1]), int(tail[2]), int(tail[3]), int(tail[19])
    except (OSError, IndexError, ValueError):
        return None


def _proc_table() -> dict[int, tuple]:
    table = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            stat = _proc_stat(int(entry.name))
            if stat is not None:
                table[int(entry.name)] = stat
    return table


def _descendant_pids(table: dict[int, tuple], root: int) -> list[int]:
    """Transitive children of ``root`` by the ppid chain (any session/group)."""
    children: dict[int, list[int]] = {}
    for pid, stat in table.items():
        children.setdefault(stat[1], []).append(pid)
    found, queue = [], [root]
    while queue:
        for pid in children.get(queue.pop(), ()):
            found.append(pid)
            queue.append(pid)
    return found


def _alive_identity(pid: int, starttime: int) -> bool:
    """True while exactly this (pid, starttime) process runs; zombies and reuse are dead."""
    stat = _proc_stat(pid)
    return stat is not None and stat[0] != "Z" and stat[4] == starttime


class _GuardTerminated(BaseException):
    """SIGTERM delivered to the guard; unwinds into the cleanup ``finally``."""


def _guard_child_preexec(expected_parent: int):
    """Build a preexec_fn arming PR_SET_PDEATHSIG(SIGKILL) for the fixture child."""
    def arm() -> None:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            os._exit(127)
        # Close the fork race: the guard may have died before the prctl landed.
        if os.getppid() != expected_parent:
            os._exit(127)
    return arm


def _guard_reap_child(child: subprocess.Popen) -> None:
    """SIGTERM then SIGKILL a still-running child's session; always reaps it."""
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _guard_reap_tree(child: subprocess.Popen, guard_pid: int) -> bool:
    """TERM then KILL every live descendant of the guard, whatever its session.

    The guard is a child subreaper, so descendants orphaned by a dying wrapper
    reparent to it and stay in the ppid closure.  Each signal goes through a
    pidfd opened before the (pid, starttime) re-check, so a recycled pid is never
    signalled.  Non-direct zombies are reaped one pid at a time: waitpid(-1) could
    steal the direct child's status from ``child`` (Popen would then report 0).
    Returns True once no descendant remains.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + 2
        signalled: set[tuple[int, int]] = set()
        while True:
            table = _proc_table()
            members = _descendant_pids(table, guard_pid)
            for pid in members:
                if table[pid][0] == "Z" and pid != child.pid and table[pid][1] == guard_pid:
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
            child.poll()
            live = [pid for pid in members if table[pid][0] != "Z"]
            if not live:
                return True
            for pid in live:
                key = (pid, table[pid][4])
                if key in signalled:
                    continue
                signalled.add(key)
                try:
                    fd = os.pidfd_open(pid, 0)
                except OSError:
                    continue
                try:
                    current = _proc_stat(pid)
                    if current is not None and current[4] == table[pid][4]:
                        signal.pidfd_send_signal(fd, sig)
                except OSError:
                    pass
                finally:
                    os.close(fd)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    return False


def _fixture_guard_main(config_json: str, lease_fd: int, ready_fd: int) -> int:
    """Own one real fixture subprocess until its creating test process disappears.

    The write side of ``lease_fd`` exists only in the test parent.  EOF therefore
    survives SIGKILL, unittest teardown being skipped, and a transient scope's
    original command exiting.  The guard owns a fresh child session, reaps it,
    and removes only the disposable roots named by the test.
    """
    config = json.loads(config_json)
    temp_root = Path(tempfile.gettempdir()).resolve()
    cleanup_paths = [Path(raw).resolve() for raw in config.get("cleanup_paths", [])]
    if any(path == temp_root or temp_root not in path.parents for path in cleanup_paths):
        raise ValueError("fixture cleanup path must be a child of the temporary directory")
    own_tree = bool(config.get("own_tree"))
    child = None
    if own_tree:
        import ctypes
        # PR_SET_CHILD_SUBREAPER: orphaned descendants reparent to this guard.
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
            raise OSError("PR_SET_CHILD_SUBREAPER failed")
    # The guard shares the test parent's process group, so a terminal Ctrl-C or
    # a group kill reaches it; cleanup must still run (SIGINT) or be reachable
    # (SIGTERM unwinds into the finally below).
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    def terminated(*_):
        raise _GuardTerminated()
    signal.signal(signal.SIGTERM, terminated)
    try:
        readable, _, _ = select.select([lease_fd], [], [], 0)
        if readable and os.read(lease_fd, 1) == b"":
            return 0
        child = subprocess.Popen(
            config["argv"], cwd=config["cwd"], env={**os.environ, **config.get("env", {})},
            start_new_session=True, stdout=sys.stdout, stderr=subprocess.STDOUT,
            preexec_fn=_guard_child_preexec(os.getpid()),
        )
        os.write(ready_fd, (json.dumps({
            "guard_pid": os.getpid(), "child_pid": child.pid,
        }, sort_keys=True) + "\n").encode())
        if not own_tree:
            os.close(ready_fd)
            ready_fd = -1
        while child.poll() is None:
            readable, _, _ = select.select([lease_fd], [], [], 0.05)
            if not readable:
                continue
            if os.read(lease_fd, 4096) == b"":
                break
        return 0
    except _GuardTerminated:
        return 143
    finally:
        # Cleanup must not itself be interrupted by a late signal.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        # Reap the child BEFORE removing its tree, on every exit path.
        if child is not None:
            if own_tree:
                _guard_reap_tree(child, os.getpid())
            _guard_reap_child(child)
        if ready_fd >= 0:
            if own_tree and child is not None:
                # Carry the child's real termination status to the proxy (-sig stays -sig).
                try:
                    os.write(ready_fd, (json.dumps(
                        {"child_returncode": child.returncode}) + "\n").encode())
                except OSError:
                    pass
            try:
                os.close(ready_fd)
            except OSError:
                pass
        try:
            os.close(lease_fd)
        except OSError:
            pass
        for path in cleanup_paths:
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


class _OrphanSafeFixtureProcess:
    """Popen-shaped test helper whose lease cleanup survives parent death."""

    def __init__(self, argv, *, cwd: Path, cleanup_paths=(), env=None, stdout=None,
                 own_tree: bool = False, text: bool = False):
        lease_read, lease_write = os.pipe()
        ready_read, ready_write = os.pipe()
        config = json.dumps({
            "argv": [os.fspath(arg) for arg in argv],
            "cwd": os.fspath(cwd),
            "cleanup_paths": [os.fspath(path) for path in cleanup_paths],
            "env": dict(env or {}),
            "own_tree": own_tree,
        }, sort_keys=True)
        self._own_tree = own_tree
        self._status_fd = -1
        self._child_returncode = None
        guard_argv = [
            sys.executable, "-m", "tools.test_codex_controller_appserver", "--fixture-guard",
            config, str(lease_read), str(ready_write),
        ]
        self._lease_write = lease_write
        self._guard = subprocess.Popen(
            guard_argv, cwd=REPO, pass_fds=(lease_read, ready_write),
            stdout=stdout, stderr=subprocess.STDOUT, text=text,
        )
        os.close(lease_read)
        os.close(ready_write)
        try:
            readable, _, _ = select.select([ready_read], [], [], 10)
            if not readable:
                raise RuntimeError("fixture guard did not report its child")
            raw = os.read(ready_read, 4096)
            if own_tree:
                self._status_fd, ready_read = ready_read, -1
            if not raw:
                raise RuntimeError(f"fixture guard exited before launch (rc={self._guard.poll()})")
            ready = json.loads(raw)
            self.pid = int(ready["child_pid"])
            self.guard_pid = int(ready["guard_pid"])
        except BaseException:
            self.close()
            raise
        finally:
            if ready_read >= 0:
                os.close(ready_read)
        self.stdout = self._guard.stdout

    @property
    def child_returncode(self):
        """The fixture child's real status (-sig when signalled); None while running."""
        if not self._own_tree:
            return self._guard.returncode
        if self._guard.returncode is None:
            return None
        if self._child_returncode is None and self._status_fd >= 0:
            # The guard has exited: its status record (or EOF) is already in the pipe.
            raw = os.read(self._status_fd, 4096)
            try:
                self._child_returncode = json.loads(raw)["child_returncode"]
            except (ValueError, KeyError, TypeError):
                self._child_returncode = self._guard.returncode
            os.close(self._status_fd)
            self._status_fd = -1
        return self._child_returncode

    @property
    def returncode(self):
        return self.child_returncode

    def poll(self):
        self._guard.poll()
        return self.returncode

    def wait(self, timeout=None):
        self._guard.wait(timeout=timeout)
        return self.returncode

    def communicate(self, timeout=None):
        result = self._guard.communicate(timeout=timeout)
        self.returncode  # collect the child status record
        return result

    def close(self):
        if self._lease_write >= 0:
            os.close(self._lease_write)
            self._lease_write = -1
        try:
            self._guard.wait(timeout=6)
        except subprocess.TimeoutExpired:
            child_pid = getattr(self, "pid", None)
            if child_pid is not None:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self._guard.kill()
            self._guard.wait(timeout=2)
        if self._status_fd >= 0:
            self.returncode  # drain + close the status pipe (guard has exited)
            if self._status_fd >= 0:
                os.close(self._status_fd)
                self._status_fd = -1

    def terminate(self):
        self.close()

    def kill(self):
        self.close()


_ISOLATED_WRITER_CODE = r"""
import json
import sys
from pathlib import Path
from tools import codex_seat_delivery as writer

sink = Path(sys.argv[1])
def isolated_pager(key, subject, body):
    sink.parent.mkdir(parents=True, exist_ok=True)
    with sink.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"key": key, "subject": subject, "body": body}, sort_keys=True) + "\n")
writer._mailbox_pager = isolated_pager
raise SystemExit(writer._cli(sys.argv[2:]))
"""


def _isolated_writer_argv(pager_sink: Path, *args: str) -> list[str]:
    """Real writer CLI with its only outward alert seam redirected to test state."""
    return [sys.executable, "-c", _ISOLATED_WRITER_CODE, str(pager_sink), *args]


def _run_isolated_supervisor(pager_sink: Path, argv: list[str]) -> int:
    """Real supervisor whose writer child is forced through the test pager sink."""
    from harness.codex import appserver_supervise

    real_popen = subprocess.Popen

    def isolated_popen(child_argv, **kwargs):
        child_argv = list(child_argv)
        if any(str(part).endswith("/tools/codex_seat_delivery.py") for part in child_argv):
            child_argv = _isolated_writer_argv(pager_sink, *child_argv[2:])
        return real_popen(child_argv, **kwargs)

    supervisor_type = appserver_supervise.Supervisor

    class IsolatedSupervisor(supervisor_type):
        def __init__(self, args):
            super().__init__(args, popen=isolated_popen)

    appserver_supervise.Supervisor = IsolatedSupervisor
    return appserver_supervise.main(argv)


def _run_orphan_guard_probe(root: Path, status: Path, pager_sink: Path) -> int:
    """Real writer fixture used by the transient-scope interruption regression."""
    state = root / "codex-appserver"
    state.mkdir(parents=True)
    (state / "thread.json").write_text(json.dumps({"thread_id": "thread-current"}))
    sock = root / "as.sock"
    receipt = state / "input-ready.json"
    server = ManagedWriterServer(sock, thread_id="thread-current", cwd=str(REPO))
    proc = _OrphanSafeFixtureProcess(_isolated_writer_argv(
        pager_sink, "run",
        "--state-dir", str(state), "--sock", str(sock), "--seat", "consultant",
        "--sandbox", "danger-full-access", "--approval-policy", "never",
        "--model", "gpt-fake", "--cwd", str(REPO),
        "--account-email", "watchman@example.test",
        "--readiness-receipt", str(receipt), "--launch-nonce", "t6674-probe",
    ), cwd=REPO, cleanup_paths=(root,))
    if not server.loaded_list_request.wait(10):
        return 2
    deadline = time.monotonic() + 10
    while not receipt.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not receipt.exists():
        return 3
    if pager_sink.exists():
        return 4
    status.write_text(json.dumps({
        "parent_pid": os.getpid(), "guard_pid": proc.guard_pid, "child_pid": proc.pid,
    }, sort_keys=True))
    while True:
        signal.pause()


def _fixture_scope_present(unit: str, *, run=subprocess.run) -> bool:
    try:
        result = run(
            ["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend",
             f"{unit}.scope"], text=True, capture_output=True, timeout=3,
        )
    except subprocess.TimeoutExpired:
        return True
    if result.returncode != 0:
        return True
    return any(
        line.split(maxsplit=1)[0] == f"{unit}.scope"
        for line in result.stdout.splitlines() if line.strip()
    )


def _run_controller_tree_probe(outer: Path, status: Path) -> int:
    """Test parent for T-6794: build the real controller-launch fixture, then idle."""
    tempfile.tempdir = str(outer)  # the probe's fixture root dies with the test's outer dir
    case = ControllerAppServerLaunchTests("test_real_wrapper_readiness_guard_has_loaded_host_budget")
    case.setUp()
    fixture, _spec, pidfile = case._launch_real_wrapper_fixture("t6794-probe")
    if not case._wait_for_real_wrapper_readiness(fixture.wrapper):
        return 2
    steady = case._wait_for_real_fixture_steady(fixture, pidfile)
    if not steady:
        return 3
    table = _proc_table()
    tree = [{"pid": pid, "starttime": table[pid][4], "sid": table[pid][3]}
            for pid in _descendant_pids(table, os.getpid())]
    document = {
        "parent_pid": os.getpid(),
        "wrapper": {"pid": fixture.wrapper_identity.pid,
                    "starttime": fixture.wrapper_identity.starttime,
                    "sid": fixture.wrapper_identity.sid},
        "fakes": steady["records"],
        "writer_pids": steady["writer_pids"],
        "tree": tree,
        "pager_sink": str(fixture.pager_sink),
    }
    tmp = status.with_suffix(".tmp")
    tmp.write_text(json.dumps(document))
    tmp.rename(status)
    while True:
        signal.pause()


def _cleanup_fixture_scope(unit: str, launcher: subprocess.Popen, *, run=subprocess.run,
                           monotonic=time.monotonic, sleep=time.sleep) -> bool:
    """Bounded cleanup that reaches kill-all even when stop or launcher wait fails."""
    try:
        run(["systemctl", "--user", "stop", f"{unit}.scope"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except subprocess.TimeoutExpired:
        pass
    if launcher.poll() is None:
        try:
            launcher.wait(timeout=5)
        except subprocess.TimeoutExpired:
            launcher.kill()
            try:
                launcher.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
    deadline = monotonic() + 5
    while _fixture_scope_present(unit, run=run) and monotonic() < deadline:
        sleep(0.02)
    if _fixture_scope_present(unit, run=run):
        for command in (
            ["kill", "--kill-whom=all", "--signal=KILL", f"{unit}.scope"],
            ["stop", f"{unit}.scope"],
        ):
            try:
                run(["systemctl", "--user", *command], stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=3)
            except subprocess.TimeoutExpired:
                pass
        deadline = monotonic() + 3
        while _fixture_scope_present(unit, run=run) and monotonic() < deadline:
            sleep(0.02)
    return not _fixture_scope_present(unit, run=run)


class _ControllerOwnedFixtureCleanup:
    """Own every disposable process group and socket even if its wrapper dies."""

    def __init__(self, *, wrapper: subprocess.Popen, wrapper_identity: _ProcessGroupIdentity,
                 switch: Path, pidfile: Path, rundir: Path, fake: Path, pager_sink: Path):
        self.wrapper = wrapper
        self.wrapper_identity = wrapper_identity
        self.switch = switch
        self.pidfile = pidfile
        self.rundir = rundir
        self.fake = fake
        self.pager_sink = pager_sink
        self.closed = False

    def _fake_identities(self) -> list[_ProcessGroupIdentity]:
        records = {}
        if self.pidfile.exists():
            for line in self.pidfile.read_text(encoding="utf-8").splitlines():
                try:
                    doc = json.loads(line)
                    identity = _ProcessGroupIdentity(
                        int(doc["pid"]), int(doc["pgrp"]), int(doc["sid"]),
                        int(doc["starttime"]),
                    )
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    continue
                records[identity.pgrp] = identity
        # The exact private executable path is a fallback if interruption lands
        # while its append-only identity record is being written.
        expected = os.fsencode(self.fake)
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if expected not in argv:
                continue
            identity = _process_identity(int(entry.name))
            if identity is None:
                continue
            if identity.pid != identity.pgrp or identity.pid != identity.sid:
                raise RuntimeError(f"fake pid {identity.pid} is not its recorded session leader")
            records[identity.pgrp] = identity
        return list(records.values())

    @staticmethod
    def _members(group: _ProcessGroupIdentity) -> dict[int, _ProcessGroupIdentity]:
        members = {}
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            identity = _process_identity(int(entry.name))
            if identity is None or identity.pgrp != group.pgrp:
                continue
            if identity.sid != group.sid or identity.starttime < group.starttime:
                raise RuntimeError(
                    f"fixture process group {group.pgrp} was reused or changed identity"
                )
            if identity.pid == group.pid and identity.starttime != group.starttime:
                raise RuntimeError(f"fixture group leader {group.pid} changed identity")
            members[identity.pid] = identity
        return members

    @classmethod
    def _signal_members(cls, group: _ProcessGroupIdentity, sig: signal.Signals) -> None:
        handles = []
        try:
            for pid, identity in cls._members(group).items():
                try:
                    fd = os.pidfd_open(pid, 0)
                except ProcessLookupError:
                    continue  # exited and reaped after enumeration: already extinguished
                handles.append((fd, identity))
            for fd, expected in handles:
                current = _process_identity(expected.pid)
                if current is None:
                    continue  # exited after the pidfd was opened: already extinguished
                # A pid recycled between enumeration and pidfd_open shows up here as
                # alive with a different identity, so it raises instead of being
                # signalled (fails closed).  Deliberate, and vanishingly rare.
                if current != expected:
                    raise RuntimeError(f"fixture pid {expected.pid} changed identity before signal")
                try:
                    signal.pidfd_send_signal(fd, sig)
                except ProcessLookupError:
                    continue  # exited between the re-check and the send
        finally:
            for fd, _identity in handles:
                os.close(fd)

    @classmethod
    def _wait_empty(cls, group: _ProcessGroupIdentity, timeout: float,
                    reaper: subprocess.Popen | None = None) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if reaper is not None:
                reaper.poll()
            if not cls._members(group):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    @classmethod
    def _extinguish(cls, group: _ProcessGroupIdentity,
                    reaper: subprocess.Popen | None = None) -> None:
        if not cls._members(group):
            return
        cls._signal_members(group, signal.SIGTERM)
        if cls._wait_empty(group, 2, reaper):
            return
        cls._signal_members(group, signal.SIGKILL)
        if not cls._wait_empty(group, 2, reaper):
            raise RuntimeError(f"fixture process group {group.pgrp} survived TERM/KILL")

    def close(self) -> None:
        if self.closed:
            return
        errors: list[BaseException] = []
        try:
            self.switch.unlink(missing_ok=True)
        except OSError as exc:
            # Continue extinguishing every owned process.  A failed first close
            # remains retryable; it must never turn the rest of cleanup into a
            # no-op merely because one path operation failed.
            errors.append(exc)
        try:
            # Extinguish and reap the only process that can launch a new fake
            # session before taking the final inventory. Inventory-first has a
            # real race: start_pane() can cross it and orphan a late TUI.
            self._extinguish(self.wrapper_identity, self.wrapper)
        except (OSError, RuntimeError) as exc:
            errors.append(str(exc))
        for _attempt in range(3):
            try:
                fake_groups = [
                    group for group in self._fake_identities() if self._members(group)
                ]
            except (OSError, RuntimeError) as exc:
                errors.append(f"cannot inventory fake fixture groups: {exc}")
                break
            if not fake_groups:
                break
            for group in fake_groups:
                try:
                    self._extinguish(group)
                except (OSError, RuntimeError) as exc:
                    errors.append(str(exc))
            time.sleep(0.02)
        else:
            errors.append("fake fixture groups kept appearing after wrapper teardown")
        try:
            self.wrapper.wait(timeout=2)
        except subprocess.TimeoutExpired:
            errors.append(f"wrapper pid {self.wrapper.pid} was not reaped")
        release = getattr(self.wrapper, "close", None)
        if release is not None:  # lease-guarded wrapper: drop the lease, join the guard
            try:
                release()
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(exc)
        if self.wrapper.stdout is not None:
            try:
                self.wrapper.stdout.close()
            except OSError as exc:
                errors.append(exc)
        for name in (".server.sock", "as.sock"):
            try:
                (self.rundir / name).unlink(missing_ok=True)
            except OSError as exc:
                errors.append(exc)
        if self.pager_sink.exists():
            errors.append(f"real writer fixture attempted a Recovery page: {self.pager_sink}")
        if errors:
            if len(errors) == 1 and isinstance(errors[0], OSError):
                raise errors[0]
            raise RuntimeError("; ".join(str(error) for error in errors))
        self.closed = True


class ControllerOwnedFixtureCleanupRaceTests(unittest.TestCase):
    """Deterministic races in the fixture's member signalling (T-7642).

    No real pid is touched: every /proc and pidfd surface is mocked.
    """

    GROUP = _ProcessGroupIdentity(100, 100, 100, 5000)
    MEMBER = _ProcessGroupIdentity(101, 100, 100, 5001)
    OTHER = _ProcessGroupIdentity(102, 100, 100, 5002)

    def _signal(self, members, *, identity, pidfd_open, send):
        cls = _ControllerOwnedFixtureCleanup
        with mock.patch.object(cls, "_members", return_value=members), \
                mock.patch(f"{__name__}._process_identity", side_effect=identity), \
                mock.patch("os.pidfd_open", side_effect=pidfd_open) as opened, \
                mock.patch("signal.pidfd_send_signal", side_effect=send) as sent, \
                mock.patch("os.close") as closed:
            cls._signal_members(self.GROUP, signal.SIGTERM)
        return opened, sent, closed

    def test_member_gone_at_pidfd_open_is_skipped(self):
        _opened, sent, _closed = self._signal(
            {101: self.MEMBER}, identity=lambda pid: self.MEMBER,
            pidfd_open=ProcessLookupError(3, "No such process"), send=None)
        sent.assert_not_called()

    def test_member_gone_at_identity_recheck_is_skipped(self):
        _opened, sent, closed = self._signal(
            {101: self.MEMBER}, identity=lambda pid: None,
            pidfd_open=lambda pid, flags: 7, send=None)
        sent.assert_not_called()
        closed.assert_called_once_with(7)

    def test_member_gone_at_send_is_skipped(self):
        _opened, sent, closed = self._signal(
            {101: self.MEMBER}, identity=lambda pid: self.MEMBER,
            pidfd_open=lambda pid, flags: 7,
            send=ProcessLookupError(3, "No such process"))
        sent.assert_called_once()
        closed.assert_called_once_with(7)

    def test_gone_member_does_not_stop_live_member_being_signalled(self):
        def pidfd_open(pid, flags):
            if pid == 101:
                raise ProcessLookupError(3, "No such process")
            return 8
        _opened, sent, closed = self._signal(
            {101: self.MEMBER, 102: self.OTHER},
            identity=lambda pid: self.OTHER, pidfd_open=pidfd_open, send=None)
        sent.assert_called_once_with(8, signal.SIGTERM)
        closed.assert_called_once_with(8)

    def test_alive_member_with_changed_identity_still_raises(self):
        recycled = _ProcessGroupIdentity(101, 999, 999, 9999)
        cls = _ControllerOwnedFixtureCleanup
        with mock.patch.object(cls, "_members", return_value={101: self.MEMBER}), \
                mock.patch(f"{__name__}._process_identity", return_value=recycled), \
                mock.patch("os.pidfd_open", return_value=7), \
                mock.patch("signal.pidfd_send_signal") as sent, \
                mock.patch("os.close") as closed:
            with self.assertRaisesRegex(RuntimeError, "changed identity"):
                cls._signal_members(self.GROUP, signal.SIGTERM)
        sent.assert_not_called()
        closed.assert_called_once_with(7)

    def test_non_esrch_error_at_pidfd_open_propagates(self):
        with self.assertRaises(PermissionError):
            self._signal(
                {101: self.MEMBER}, identity=lambda pid: self.MEMBER,
                pidfd_open=PermissionError(1, "Operation not permitted"), send=None)

    def test_non_esrch_error_at_send_propagates_and_closes_fd(self):
        cls = _ControllerOwnedFixtureCleanup
        with mock.patch.object(cls, "_members", return_value={101: self.MEMBER}), \
                mock.patch(f"{__name__}._process_identity", return_value=self.MEMBER), \
                mock.patch("os.pidfd_open", return_value=7), \
                mock.patch("signal.pidfd_send_signal",
                           side_effect=PermissionError(1, "Operation not permitted")), \
                mock.patch("os.close") as closed:
            with self.assertRaises(PermissionError):
                cls._signal_members(self.GROUP, signal.SIGTERM)
        closed.assert_called_once_with(7)

    def test_extinguish_treats_vanished_member_as_extinguished(self):
        cls = _ControllerOwnedFixtureCleanup
        with mock.patch.object(
                cls, "_members",
                side_effect=[{101: self.MEMBER}, {101: self.MEMBER}, {}]), \
                mock.patch("os.pidfd_open", side_effect=ProcessLookupError(3, "x")), \
                mock.patch("signal.pidfd_send_signal") as sent:
            cls._extinguish(self.GROUP)
        sent.assert_not_called()


class ControllerAppServerLaunchTests(unittest.TestCase):
    def test_real_wrapper_readiness_guard_has_loaded_host_budget(self):
        self.assertGreaterEqual(REAL_WRAPPER_READINESS_TIMEOUT_SECONDS, 60)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "codex-fallback"
        self.home.mkdir()
        self.binding = load_binding(REPO / "instance.yaml", "watchman")
        self.adapter = CodexHarnessAdapter(
            "system-orchestrator-1", codex_home=self.home, launch=self.binding.launch,
        )

    def _switch(self, **updates):
        doc = {
            "enabled": True,
            "seat": "watchman",
            "state_dir": "~/.local/state/pantheon/codex-appserver",
            "socket": str(self.root / "run/codex-appserver/as.sock"),
        }
        doc.update(updates)
        path = self.home / ".config/pantheon/codex-appserver-route.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(doc))
        state = self.home / ".local/state/pantheon/codex-appserver"
        state.mkdir(parents=True, exist_ok=True)
        (state / "thread.json").write_text(json.dumps({"thread_id": "thread-current"}))
        # T-7432: a seat that RESUMES its thread has a rollout (the supervisor's decide_thread
        # starts a thread without one fresh, and readiness then follows thread.json instead).
        rollout = self.home / ".codex/sessions/2026/10/29"
        rollout.mkdir(parents=True, exist_ok=True)
        (rollout / "rollout-fixture-thread-current.jsonl").write_text("{}\n")
        return path

    def _launch_real_wrapper_fixture(self, raw_nonce: str):
        switch = self._switch()
        rollout = self.home / ".codex/sessions/2026/10/29"
        rollout.mkdir(parents=True, exist_ok=True)
        (rollout / "rollout-fixture-thread-current.jsonl").write_text("{}\n")
        with mock.patch("tools.harness_adapter.codex.secrets.token_urlsafe",
                        return_value=raw_nonce):
            spec = self.adapter.build_interactive_launch(
                self.binding.controller.tmux, cwd=self.binding.launch_cwd,
            )
        fake = self.root / "fake-codex"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "from tools.test_codex_controller_appserver import _run_fake_codex\n"
            "raise SystemExit(_run_fake_codex())\n"
        )
        fake.chmod(0o700)
        argv = list(spec.argv)
        argv[argv.index("--codex-bin") + 1] = str(fake)
        argv[argv.index("--account") + 1] = "fixture-unbound"
        argv += ["--poll", "0.02"]
        pager_sink = self.root / "real-wrapper-recovery-pages.jsonl"
        argv = [
            sys.executable, "-m", "tools.test_codex_controller_appserver",
            "--fixture-isolated-supervisor", str(pager_sink), *argv[2:],
        ]
        pidfile = self.root / "fake-pids"
        env = {
            **os.environ, **spec.env,
            "T5740_FAKE_PIDFILE": str(pidfile),
            "T5740_FAKE_THREAD": "thread-current",
            "T5740_FAKE_CWD": str(self.binding.launch_cwd),
            "T5740_FAKE_MODEL": "gpt-6.2-sol",
            "PYTHONPATH": str(REPO),
        }
        # T-6794: the lease guard (subreaper) owns the whole multi-session tree, so a
        # SIGKILL of this test process cannot orphan the wrapper, app-server or TUI.
        proc = _OrphanSafeFixtureProcess(
            argv, cwd=spec.cwd, env=env, stdout=subprocess.PIPE, text=True, own_tree=True,
        )
        wrapper_identity = _process_identity(proc.pid)
        if (wrapper_identity is None or wrapper_identity.pgrp != proc.pid or
                wrapper_identity.sid != proc.pid):
            proc.kill()
            proc.wait(2)
            self.fail("fixture wrapper did not become its own process-group/session leader")
        rundir = Path(argv[argv.index("--rundir") + 1])
        fixture = _ControllerOwnedFixtureCleanup(
            wrapper=proc, wrapper_identity=wrapper_identity, switch=switch,
            pidfile=pidfile, rundir=rundir, fake=fake, pager_sink=pager_sink,
        )
        self.addCleanup(fixture.close)
        return fixture, spec, pidfile

    def _wait_for_real_wrapper_readiness(
        self, proc: subprocess.Popen, *, timeout: float = REAL_WRAPPER_READINESS_TIMEOUT_SECONDS,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.adapter.appserver_input_ready():
                return True
            if proc.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def _wait_for_writer_receipt(self, proc: subprocess.Popen, *, timeout: float = 120) -> None:
        """Wait on the writer's exact current-launch receipt, not scheduler luck.

        The generous deadline is only a hung-fixture guard.  Tests that use this
        handshake run the controller assertion with a zero-second readiness
        timeout, so host load cannot decide whether the assertion itself passes.
        """
        deadline = time.monotonic() + timeout
        while True:
            if self.adapter.appserver_input_ready():
                return
            returncode = proc.poll()
            if returncode is not None:
                self.fail(f"writer exited before publishing readiness (rc {returncode})")
            if time.monotonic() >= deadline:
                self.fail("writer did not publish the current-launch readiness receipt")
            time.sleep(0.02)

    def _wait_for_real_fixture_steady(self, fixture, pidfile: Path) -> dict:
        """Wait for the writer and both fake roles, not merely the receipt."""
        for _ in range(200):
            records = []
            if pidfile.exists():
                for line in pidfile.read_text(encoding="utf-8").splitlines():
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
            roles = {record.get("role") for record in records}
            members = fixture._members(fixture.wrapper_identity)
            writer_pids = []
            for pid in members:
                try:
                    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                if (any(part.endswith(b"codex_seat_delivery.py") for part in argv)
                        or os.fsencode(fixture.pager_sink) in argv):
                    writer_pids.append(pid)
            socket_paths = [fixture.rundir / ".server.sock", fixture.rundir / "as.sock"]
            if (roles >= {"app-server", "tui"} and writer_pids
                    and all(path.exists() for path in socket_paths)
                    and all(_pid_alive(int(record["pid"])) for record in records)):
                return {"records": records, "writer_pids": writer_pids,
                        "socket_paths": socket_paths}
            if fixture.wrapper.poll() is not None:
                break
            time.sleep(0.05)
        return {}

    def test_absent_or_malformed_switch_is_exact_bare_tui_rollback(self):
        for malformed in (None, "{broken", json.dumps({"enabled": False})):
            path = self.home / ".config/pantheon/codex-appserver-route.json"
            if malformed is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(malformed)
            spec = self.adapter.build_interactive_launch(
                self.binding.controller.tmux, cwd=self.binding.launch_cwd,
            )
            self.assertEqual(spec.argv[0], "/usr/bin/codex")
            self.assertNotIn("appserver_supervise.py", " ".join(spec.argv))

    def test_enabled_switch_builds_one_controller_owned_runtime(self):
        switch = self._switch()
        spec = self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        self.assertIn("appserver_supervise.py", " ".join(spec.argv))
        self.assertIn("--controller-owned", spec.argv)
        self.assertIn("--manage-writer", spec.argv)
        self.assertNotIn("--server-unit", spec.argv)
        self.assertNotIn("pantheon-runtime-controller@watchman.service", spec.argv)
        self.assertIn(str(switch), spec.argv)
        self.assertEqual(spec.argv[spec.argv.index("--persona") + 1], "watchman")
        self.assertEqual(spec.argv[spec.argv.index("--cwd") + 1], str(self.binding.launch_cwd))
        self.assertEqual(spec.cwd, self.binding.launch_cwd)
        nonce = spec.argv[spec.argv.index("--launch-nonce") + 1]
        receipt = Path(spec.argv[spec.argv.index("--readiness-receipt") + 1])
        self.assertGreaterEqual(len(nonce), 32)
        self.assertFalse(receipt.exists())

    def test_t6621_watchman_argv_differs_only_by_seat_flag(self):
        """R9: --persona <binding.persona> --seat <seat>; for Watchman both are watchman."""
        from tools.harness_adapter.integration import CodexIntegration

        self._switch()
        adapter = CodexIntegration().build_adapter(self.binding, harness_home=self.home)
        new = adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        legacy = self.adapter.build_interactive_launch(  # no persona: pre-R9 shape
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        self.assertEqual(new.argv[new.argv.index("--persona") + 1], "watchman")
        self.assertEqual(new.argv[new.argv.index("--seat") + 1], "watchman")

        def strip(argv):
            out = list(argv)
            i = out.index("--launch-nonce")
            del out[i:i + 2]
            return out

        # No-persona adapter (pre-R9 construction) yields the identical argv.
        self.assertEqual(strip(new.argv), strip(legacy.argv))
        # Pre-R9 argv shape: `--persona watchman --account ...`; the ONLY addition is the
        # `--seat watchman` pair right after --persona.
        i = new.argv.index("--persona")
        self.assertEqual(new.argv[i:i + 5],
                         ("--persona", "watchman", "--seat", "watchman", "--account"))
        self.assertEqual(adapter._appserver_readiness[1], "watchman")

    def test_specialist_fallback_builds_controller_owned_runtime_from_its_own_clone(self):
        """T-5741: Specialist must not inherit Watchman account or instance-root assumptions."""
        home = self.root / "agent-specialist"
        home.mkdir()
        binding = load_binding(REPO / "instance.yaml", "specialist", harness_override="codex")
        binding = binding.__class__(
            **{**binding.__dict__, "account_home": home, "launch_cwd": REPO}
        )
        adapter = CodexHarnessAdapter(
            "specialist", codex_home=home, launch=binding.launch,
        )
        route = home / ".config/pantheon/codex-appserver-route.json"
        route.parent.mkdir(parents=True)
        state = home / ".local/state/pantheon/codex-appserver"
        state.mkdir(parents=True)
        (state / "thread.json").write_text(json.dumps({"thread_id": "specialist-thread"}))
        route.write_text(json.dumps({
            "enabled": True,
            "seat": "specialist",
            "state_dir": "~/.local/state/pantheon/codex-appserver",
            "socket": str(self.root / "run-specialist/codex-appserver/as.sock"),
        }))

        spec = adapter.build_interactive_launch(binding.controller.tmux, cwd=REPO)

        self.assertIn("--controller-owned", spec.argv)
        self.assertIn("--manage-writer", spec.argv)
        self.assertEqual(spec.argv[spec.argv.index("--persona") + 1], "specialist")
        self.assertEqual(spec.argv[spec.argv.index("--account") + 1], "agent-specialist")
        self.assertEqual(spec.argv[spec.argv.index("--cwd") + 1], str(REPO))
        self.assertNotIn("watchman", spec.argv)
        self.assertNotIn("--server-unit", spec.argv)
        self.assertEqual(spec.cwd, REPO)

        route.unlink()
        bare = adapter.build_interactive_launch(binding.controller.tmux, cwd=REPO)
        self.assertEqual(bare.argv[0], "/usr/bin/codex")
        self.assertFalse(adapter.appserver_input_readiness_enabled())

    def test_generated_launch_nonce_is_option_safe_for_every_raw_prefix(self):
        self._switch()
        for raw_nonce in ("-leading-option", "_leading-underscore", "alphanumeric"):
            with self.subTest(raw_nonce=raw_nonce), mock.patch(
                "tools.harness_adapter.codex.secrets.token_urlsafe", return_value=raw_nonce,
            ):
                spec = self.adapter.build_interactive_launch(
                    self.binding.controller.tmux, cwd=self.binding.launch_cwd,
                )
            nonce = spec.argv[spec.argv.index("--launch-nonce") + 1]
            self.assertEqual(nonce, f"n_{raw_nonce}")
            self.assertFalse(nonce.startswith("-"))

    def test_leading_dash_random_nonce_reaches_real_wrapper_writer_readiness(self):
        """The 18:56Z failure must reach propagated readiness, not just parse/build."""
        raw_nonce = "-mr3h4r3UYL6Oi606h7xmIxWHSSDdLn8ljT_vL8i8dE"
        fixture, spec, pidfile = self._launch_real_wrapper_fixture(raw_nonce)
        switch = fixture.switch
        proc = fixture.wrapper
        nonce = spec.argv[spec.argv.index("--launch-nonce") + 1]
        self.assertEqual(nonce, f"n_{raw_nonce}")
        if not self._wait_for_real_wrapper_readiness(proc):
            if proc.poll() is None:
                self.fail(
                    "wrapper stayed live but did not publish propagated readiness within "
                    f"{REAL_WRAPPER_READINESS_TIMEOUT_SECONDS}s"
                )
            output, _ = proc.communicate(timeout=10)
            child_log = self.home / ".local/state/pantheon/codex-appserver/app-server.log"
            child_output = child_log.read_text() if child_log.exists() else "<absent>"
            self.fail(
                f"wrapper exited before propagated readiness rc={proc.returncode}: {output}\n"
                f"app-server log: {child_output}"
            )

        switch.unlink()
        output, _ = proc.communicate(timeout=REAL_WRAPPER_READINESS_TIMEOUT_SECONDS)
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("started delivery writer", output)
        fake_pids = [json.loads(line)["pid"] for line in pidfile.read_text().splitlines()]
        peer_pids = [
            json.loads(line)["pid"]
            for line in (self.home / ".local/state/pantheon/codex-appserver/peer-audit.jsonl")
            .read_text().splitlines()
        ]
        self.assertTrue(fake_pids)
        self.assertTrue(peer_pids)
        self.assertTrue(all(not _pid_alive(pid) for pid in set(fake_pids + peer_pids)))

    def test_abrupt_wrapper_death_cleanup_reaps_fake_groups_and_private_sockets(self):
        """Suite interruption cannot orphan the fake app-server or its socket."""
        fixture, _spec, pidfile = self._launch_real_wrapper_fixture("interrupt-fixture")
        self.assertTrue(self._wait_for_real_wrapper_readiness(fixture.wrapper))
        steady = self._wait_for_real_fixture_steady(fixture, pidfile)
        self.assertTrue(steady, "both fake roles and the delivery writer must be live")
        identities = fixture._fake_identities()
        self.assertEqual({record["role"] for record in steady["records"]},
                         {"app-server", "tui"})
        self.assertGreaterEqual(len(identities), 2)
        socket_paths = steady["socket_paths"]

        os.kill(fixture.wrapper.pid, signal.SIGKILL)
        fixture.close()

        self.assertEqual(fixture.wrapper.returncode, -signal.SIGKILL)
        self.assertTrue(all(not _pid_alive(pid) for pid in steady["writer_pids"]))
        self.assertFalse(fixture._members(fixture.wrapper_identity))
        self.assertTrue(all(not _pid_alive(identity.pid) for identity in identities))
        self.assertTrue(all(not fixture._members(identity) for identity in identities))
        self.assertTrue(all(not path.exists() for path in socket_paths))

    def test_cleanup_unlink_failure_is_best_effort_and_retryable(self):
        fixture, _spec, pidfile = self._launch_real_wrapper_fixture("unlink-failure")
        self.assertTrue(self._wait_for_real_wrapper_readiness(fixture.wrapper))
        steady = self._wait_for_real_fixture_steady(fixture, pidfile)
        self.assertTrue(steady, "exception probe requires both fake roles and writer")
        identities = fixture._fake_identities()
        real_unlink = Path.unlink
        failed = []

        def fail_switch_once(path, *args, **kwargs):
            if path == fixture.switch and not failed:
                failed.append(True)
                raise OSError("injected switch unlink failure")
            return real_unlink(path, *args, **kwargs)

        try:
            with mock.patch.object(Path, "unlink", autospec=True,
                                   side_effect=fail_switch_once):
                with self.assertRaisesRegex(OSError, "injected switch unlink failure"):
                    fixture.close()
            self.assertFalse(fixture.closed, "a failed close must remain retryable")
            self.assertIsNotNone(fixture.wrapper.poll())
            self.assertFalse(fixture._members(fixture.wrapper_identity))
            self.assertTrue(all(not fixture._members(identity) for identity in identities))
            self.assertTrue(all(not path.exists() for path in steady["socket_paths"]))
        finally:
            # This also prevents the deliberately-red old implementation from
            # leaking its disposable fake processes when the assertion fires.
            fixture.closed = False
            fixture.close()
        self.assertTrue(fixture.closed)

    def test_managed_writer_close_joins_listener_with_active_peer(self):
        path = self.root / "active-writer.sock"
        server = ManagedWriterServer(
            path, thread_id="thread-current", cwd=str(self.binding.launch_cwd),
        )
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            peer.connect(str(path))
            for _ in range(100):
                with server.connection_lock:
                    if server.connections:
                        break
                time.sleep(0.01)
            else:
                self.fail("writer listener never accepted the active peer")
            server.close()
            self.assertFalse(server.thread.is_alive())
            self.assertFalse(path.exists())
            with server.connection_lock:
                self.assertFalse(server.connections)
        finally:
            peer.close()
            if server.thread.is_alive() or path.exists():
                server.close()

    def test_current_generation_exact_owner_only_receipt_is_required(self):
        self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        path, persona, thread_id, nonce = self.adapter._appserver_readiness
        valid = {"schema": "pantheon-codex-appserver-input-ready/v1", "persona": persona,
                 "thread_id": thread_id, "launch_nonce": nonce}
        cases = [
            {**valid, "launch_nonce": "stale"},
            {**valid, "thread_id": "wrong"},
            {**valid, "persona": "wrong"},
            {**valid, "extra": True},
            [valid],
        ]
        for doc in cases:
            path.write_text(json.dumps(doc))
            path.chmod(0o600)
            self.assertFalse(self.adapter.appserver_input_ready(), doc)
        path.write_text("{malformed")
        path.chmod(0o600)
        self.assertFalse(self.adapter.appserver_input_ready())
        path.write_text(json.dumps(valid))
        path.chmod(0o644)
        self.assertFalse(self.adapter.appserver_input_ready())
        path.chmod(0o600)
        self.assertTrue(self.adapter.appserver_input_ready())

    def test_new_launch_nonce_rejects_prior_generation_receipt(self):
        self._switch()
        first = self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        old_nonce = first.argv[first.argv.index("--launch-nonce") + 1]
        receipt = Path(first.argv[first.argv.index("--readiness-receipt") + 1])
        receipt.write_text(json.dumps({"schema": "pantheon-codex-appserver-input-ready/v1",
                                       "persona": "watchman", "thread_id": "thread-current",
                                       "launch_nonce": old_nonce}))
        receipt.chmod(0o600)
        second = self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        new_nonce = second.argv[second.argv.index("--launch-nonce") + 1]
        self.assertNotEqual(old_nonce, new_nonce)
        self.assertFalse(receipt.exists(), "prior-generation receipt must be cleared")

    def test_structural_readiness_never_captures_or_mutates_remote_tui(self):
        self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        path, persona, thread_id, nonce = self.adapter._appserver_readiness
        path.write_text(json.dumps({"schema": "pantheon-codex-appserver-input-ready/v1",
                                    "persona": persona, "thread_id": thread_id,
                                    "launch_nonce": nonce}))
        path.chmod(0o600)
        with mock.patch.object(runtime_controller, "_runtime_alive", return_value=True), \
                mock.patch.object(runtime_controller, "_capture_visible_runtime_pane") as capture:
            runtime_controller._verify_runtime_input_ready(
                self.binding,
                runtime_controller.RuntimeStart(runtime_controller.TMUX_RUNTIME_SCOPE_UNIT, False),
                state_root=self.root / "state", adapter=self.adapter,
            )
        capture.assert_not_called()

    def test_live_failure_reproduction_remote_tui_never_ready_writer_subprocess_passes(self):
        """The live 20s failure: TUI pixels stay unready while the writer proves ready."""
        self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        path, persona, thread_id, nonce = self.adapter._appserver_readiness
        sock = self.root / "writer.sock"
        server = ManagedWriterServer(
            sock, thread_id=thread_id, cwd=str(self.binding.launch_cwd), hold_loaded_list=True,
        )
        self.addCleanup(server.close)
        pager_sink = self.root / "recovery-pages.jsonl"
        with mock.patch.object(runtime_controller, "_capture_visible_runtime_pane", return_value=""):
            old_pane_result = runtime_controller._wait_for_runtime_input_ready(
                self.binding.controller.tmux, harness="codex", profile=self.binding.launch.profile,
                adapter=self.adapter, timeout=0,
            )
        self.assertFalse(old_pane_result.ready, "the reproduced old pane boundary must time out")
        proc = _OrphanSafeFixtureProcess(_isolated_writer_argv(
            pager_sink, "run",
            "--state-dir", str(path.parent), "--sock", str(sock), "--seat", persona,
            "--sandbox", "danger-full-access", "--approval-policy", "never",
            "--model", "gpt-fake", "--cwd", str(self.binding.launch_cwd),
            "--account-email", "watchman@example.test",
            "--readiness-receipt", str(path), "--launch-nonce", nonce,
        ), cwd=REPO, cleanup_paths=(self.root,), stdout=subprocess.DEVNULL)
        self.addCleanup(proc.close)
        self.assertTrue(
            server.loaded_list_request.wait(120), "writer never reached readiness handshake",
        )
        self.assertIsNone(proc.poll(), "writer must still be live at the reproduced boundary")
        self.assertFalse(self.adapter.appserver_input_ready())
        with mock.patch.object(runtime_controller, "RUNTIME_INPUT_READY_TIMEOUT_SECONDS", 0), \
                mock.patch.object(runtime_controller, "APP_SERVER_INPUT_READY_TIMEOUT_SECONDS", 0), \
                mock.patch.object(runtime_controller, "_runtime_alive", return_value=True), \
                mock.patch.object(runtime_controller, "_capture_visible_runtime_pane") as parked_capture:
            with self.assertRaisesRegex(
                runtime_controller.RuntimeOperationalFailure, "input readiness",
            ):
                runtime_controller._verify_runtime_input_ready(
                    self.binding,
                    runtime_controller.RuntimeStart(
                        runtime_controller.TMUX_RUNTIME_SCOPE_UNIT, False,
                    ),
                    state_root=self.root / "state", adapter=self.adapter,
                )
        parked_capture.assert_not_called()

        server.release_loaded_list_response.set()
        self._wait_for_writer_receipt(proc)
        with mock.patch.object(runtime_controller, "RUNTIME_INPUT_READY_TIMEOUT_SECONDS", 0), \
                mock.patch.object(runtime_controller, "APP_SERVER_INPUT_READY_TIMEOUT_SECONDS", 0), \
                mock.patch.object(runtime_controller, "_runtime_alive", return_value=True), \
                mock.patch.object(runtime_controller, "_capture_visible_runtime_pane") as capture:
            runtime_controller._verify_runtime_input_ready(
                self.binding,
                runtime_controller.RuntimeStart(runtime_controller.TMUX_RUNTIME_SCOPE_UNIT, False),
                state_root=self.root / "state", adapter=self.adapter,
            )
        self.assertFalse(pager_sink.exists(), "test writer attempted a Recovery page")
        proc.close()
        self.assertEqual(proc.wait(3), 0)
        self.assertFalse(self.root.exists())
        self.assertEqual(server.methods[:5], [
            "initialize", "initialized", "thread/resume", "account/read",
            "thread/loaded/list",
        ])
        capture.assert_not_called()

    @unittest.skipUnless(shutil.which("systemd-run") and os.environ.get("XDG_RUNTIME_DIR"),
                         "real user transient scope unavailable")
    def test_parent_sigkill_reaps_real_writer_scope_and_disposable_tree(self):
        """A skipped unittest teardown cannot retain the T-6194 fixture for days."""
        outer = Path(tempfile.mkdtemp(prefix="t6674-outer-"))
        self.addCleanup(shutil.rmtree, outer, True)
        root = outer / "fixture-state"
        status = outer / "status.json"
        pager_sink = outer / "recovery-pages.jsonl"
        unit = f"t6674-{os.getpid()}-{time.monotonic_ns()}"
        launcher = subprocess.Popen([
            "systemd-run", "--user", "--scope", "--quiet", "--collect",
            f"--unit={unit}", "--", sys.executable, "-m",
            "tools.test_codex_controller_appserver",
            "--fixture-parent-probe", str(root), str(status), str(pager_sink),
        ], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pids = []
        parent_pidfd = None

        try:
            deadline = time.monotonic() + 15
            while not status.exists() and time.monotonic() < deadline:
                if launcher.poll() is not None:
                    self.fail(f"fixture scope exited before ready (rc={launcher.returncode})")
                time.sleep(0.02)
            self.assertTrue(status.exists(), "real writer fixture did not become ready")
            record = json.loads(status.read_text())
            pids = [record[name] for name in ("parent_pid", "guard_pid", "child_pid")]
            self.assertTrue(all(_pid_alive(pid) for pid in pids))
            parent_identity = _process_identity(record["parent_pid"])
            self.assertIsNotNone(parent_identity)
            parent_pidfd = os.pidfd_open(record["parent_pid"], 0)

            self.assertEqual(_process_identity(record["parent_pid"]), parent_identity)
            signal.pidfd_send_signal(parent_pidfd, signal.SIGKILL)
            launcher.wait(timeout=12)
            deadline = time.monotonic() + 8
            while (root.exists() or any(_pid_alive(pid) for pid in pids)
                   ) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(root.exists(), "orphan guard left the disposable state tree")
            self.assertTrue(all(not _pid_alive(pid) for pid in pids), pids)
            self.assertFalse(pager_sink.exists(), "interrupted test writer attempted a Recovery page")
            self.assertFalse(_fixture_scope_present(unit))
        finally:
            if parent_pidfd is not None:
                try:
                    signal.pidfd_send_signal(parent_pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.close(parent_pidfd)
            self.assertTrue(
                _cleanup_fixture_scope(unit, launcher), f"failed to remove {unit}.scope",
            )
            self.assertFalse(pager_sink.exists(), "interrupted test writer attempted a Recovery page")

    @unittest.skipUnless(shutil.which("systemd-run") and os.environ.get("XDG_RUNTIME_DIR"),
                         "real user transient scope unavailable")
    def test_parent_group_sigint_reaps_real_writer_scope_and_disposable_tree(self):
        """Ctrl-C / a group kill of the test parent's process group leaks nothing."""
        outer = Path(tempfile.mkdtemp(prefix="t6674-outer-"))
        self.addCleanup(shutil.rmtree, outer, True)
        root = outer / "fixture-state"
        status = outer / "status.json"
        pager_sink = outer / "recovery-pages.jsonl"
        unit = f"t6674-{os.getpid()}-{time.monotonic_ns()}"
        launcher = subprocess.Popen([
            "systemd-run", "--user", "--scope", "--quiet", "--collect",
            f"--unit={unit}", "--", sys.executable, "-m",
            "tools.test_codex_controller_appserver",
            "--fixture-parent-probe", str(root), str(status), str(pager_sink),
        ], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)  # own process group: killpg cannot reach pytest
        pids = []
        try:
            deadline = time.monotonic() + 15
            while not status.exists() and time.monotonic() < deadline:
                if launcher.poll() is not None:
                    self.fail(f"fixture scope exited before ready (rc={launcher.returncode})")
                time.sleep(0.02)
            self.assertTrue(status.exists(), "real writer fixture did not become ready")
            record = json.loads(status.read_text())
            pids = [record[name] for name in ("parent_pid", "guard_pid", "child_pid")]
            self.assertTrue(all(_pid_alive(pid) for pid in pids))
            self.assertEqual(os.getpgid(record["guard_pid"]), os.getpgid(record["parent_pid"]))
            self.assertEqual(os.getpgid(record["parent_pid"]), launcher.pid)
            os.killpg(launcher.pid, signal.SIGINT)
            deadline = time.monotonic() + 12
            while (root.exists() or any(_pid_alive(pid) for pid in pids)
                   ) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(root.exists(), "guard left the disposable state tree")
            self.assertTrue(all(not _pid_alive(pid) for pid in pids), pids)
            self.assertFalse(pager_sink.exists(), "interrupted test writer attempted a Recovery page")
        finally:
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertTrue(
                _cleanup_fixture_scope(unit, launcher), f"failed to remove {unit}.scope",
            )

    def _sleep_fixture(self):
        root = Path(tempfile.mkdtemp(prefix="t6674-guard-"))
        self.addCleanup(shutil.rmtree, root, True)
        proc = _OrphanSafeFixtureProcess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=Path(tempfile.gettempdir()), cleanup_paths=(root,),
        )

        def reap():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.close()
        self.addCleanup(reap)
        return proc, root

    @staticmethod
    def _wait_until(predicate, bound=8.0):
        deadline = time.monotonic() + bound
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.02)
        return predicate()

    def test_guard_sigterm_still_reaps_child_and_tree(self):
        proc, root = self._sleep_fixture()
        self.assertTrue(_pid_alive(proc.pid))
        os.kill(proc.guard_pid, signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=8), 143)
        self.assertTrue(self._wait_until(lambda: not _pid_alive(proc.pid)))
        self.assertFalse(root.exists(), "SIGTERMed guard left the disposable tree")

    def test_guard_sigint_is_ignored_and_fixture_stays_owned(self):
        proc, root = self._sleep_fixture()
        os.kill(proc.guard_pid, signal.SIGINT)
        time.sleep(0.5)
        self.assertIsNone(proc.poll())
        self.assertTrue(_pid_alive(proc.pid))
        self.assertTrue(root.exists())
        proc.close()
        self.assertTrue(self._wait_until(lambda: not _pid_alive(proc.pid)))
        self.assertFalse(root.exists())

    def test_guard_sigkill_child_dies_via_pdeathsig(self):
        proc, root = self._sleep_fixture()
        self.assertTrue(_pid_alive(proc.pid))
        os.kill(proc.guard_pid, signal.SIGKILL)
        proc.wait(timeout=8)
        self.assertTrue(
            self._wait_until(lambda: not _pid_alive(proc.pid)),
            "child survived guard SIGKILL (PDEATHSIG not armed)",
        )
        # SIGKILL gives the guard no chance to remove the tree; the test does.
        self.assertTrue(root.exists())
        shutil.rmtree(root)

    def test_parent_sigkill_reaps_real_wrapper_appserver_and_tui(self):
        """T-6794: SIGKILL of the test parent leaves no wrapper/app-server/TUI tree."""
        outer = Path(tempfile.mkdtemp(prefix="t6794-outer-"))
        self.addCleanup(shutil.rmtree, outer, True)
        status = outer / "status.json"
        probe = subprocess.Popen([
            sys.executable, "-m", "tools.test_codex_controller_appserver",
            "--fixture-controller-probe", str(outer), str(status),
        ], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        tree = []
        try:
            deadline = time.monotonic() + REAL_WRAPPER_READINESS_TIMEOUT_SECONDS + 30
            while not status.exists() and time.monotonic() < deadline:
                if probe.poll() is not None:
                    self.fail(f"controller probe exited before ready (rc={probe.returncode})")
                time.sleep(0.05)
            self.assertTrue(status.exists(), "real controller fixture did not become ready")
            record = json.loads(status.read_text())
            tree = record["tree"]
            by_role = {fake["role"]: fake for fake in record["fakes"]}
            self.assertEqual(set(by_role), {"app-server", "tui"})
            tracked = {entry["pid"] for entry in tree}
            for member in (record["wrapper"], by_role["app-server"], by_role["tui"]):
                self.assertIn(member["pid"], tracked)
            self.assertTrue(record["writer_pids"])
            # It must be the real multi-session tree, not a single-child stand-in.
            self.assertEqual(len({record["wrapper"]["sid"], by_role["app-server"]["sid"],
                                  by_role["tui"]["sid"]}), 3)
            self.assertTrue(all(_alive_identity(e["pid"], e["starttime"]) for e in tree))

            os.kill(record["parent_pid"], signal.SIGKILL)
            probe.wait(timeout=5)
            self.assertTrue(self._wait_until(
                lambda: not any(_alive_identity(e["pid"], e["starttime"]) for e in tree),
                bound=10.0,
            ), [e["pid"] for e in tree if _alive_identity(e["pid"], e["starttime"])])
            self.assertFalse(Path(record["pager_sink"]).exists(),
                             "controller fixture attempted a Recovery page")
        finally:
            # Identity-checked: only processes this test recorded are ever signalled.
            for entry in tree:
                if _alive_identity(entry["pid"], entry["starttime"]):
                    try:
                        os.kill(entry["pid"], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if probe.poll() is None:
                probe.kill()
            probe.wait(timeout=5)

    def test_scope_cleanup_reaches_kill_all_after_stop_and_launcher_wait_fail(self):
        unit = "t6674-failure-probe"
        state = {"present": True, "killed": False, "stops": 0, "clock": 0.0}

        class Launcher:
            def poll(self):
                return None

            def wait(self, timeout):
                if not state["killed"]:
                    raise subprocess.TimeoutExpired("systemd-run", timeout)
                return -signal.SIGKILL

            def kill(self):
                state["killed"] = True

        def fake_run(argv, **_kwargs):
            action = argv[2]
            if action == "list-units":
                stdout = f"{unit}.scope loaded active running\n" if state["present"] else ""
                return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
            if action == "kill":
                state["killed"] = True
                return subprocess.CompletedProcess(argv, 0)
            if action == "stop":
                state["stops"] += 1
                if state["stops"] > 1:
                    state["present"] = False
                return subprocess.CompletedProcess(argv, 1 if state["stops"] == 1 else 0)
            raise AssertionError(argv)

        def fake_monotonic():
            state["clock"] += 1.0
            return state["clock"]

        self.assertTrue(_cleanup_fixture_scope(
            unit, Launcher(), run=fake_run, monotonic=fake_monotonic, sleep=lambda _s: None,
        ))
        self.assertTrue(state["killed"])
        self.assertEqual(state["stops"], 2)

    def test_scope_cleanup_nonzero_queries_remain_present_unknown(self):
        unit = "t6674-query-failure"
        state = {
            "launcher_killed": False, "scope_kills": 0, "stops": 0,
            "queries": 0, "clock": 0.0,
        }

        class Launcher:
            def poll(self):
                return None

            def wait(self, timeout):
                if not state["launcher_killed"]:
                    raise subprocess.TimeoutExpired("systemd-run", timeout)
                return -signal.SIGKILL

            def kill(self):
                state["launcher_killed"] = True

        def fake_run(argv, **_kwargs):
            action = argv[2]
            if action == "list-units":
                state["queries"] += 1
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="query failed")
            if action == "kill":
                state["scope_kills"] += 1
                return subprocess.CompletedProcess(argv, 0)
            if action == "stop":
                state["stops"] += 1
                return subprocess.CompletedProcess(argv, 0)
            raise AssertionError(argv)

        def fake_monotonic():
            state["clock"] += 1.0
            return state["clock"]

        self.assertFalse(_cleanup_fixture_scope(
            unit, Launcher(), run=fake_run, monotonic=fake_monotonic, sleep=lambda _s: None,
        ))
        self.assertTrue(state["launcher_killed"])
        self.assertEqual(state["scope_kills"], 1)
        self.assertEqual(state["stops"], 2)
        self.assertGreater(state["queries"], 0)
        self.assertLessEqual(state["queries"], 12, "cleanup query loop was not bounded")

    def test_wrapper_death_fails_promptly_through_existing_teardown(self):
        self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        with mock.patch.object(runtime_controller, "_runtime_alive", return_value=False), \
                mock.patch.object(runtime_controller,
                                  "_cleanup_failed_created_runtime") as cleanup:
            with self.assertRaisesRegex(runtime_controller.RuntimeOperationalFailure,
                                        "input readiness"):
                runtime_controller._verify_runtime_input_ready(
                    self.binding,
                    runtime_controller.RuntimeStart("test.scope", True),
                    state_root=self.root / "state", adapter=self.adapter,
                )
        cleanup.assert_called_once_with(
            self.binding, runtime_controller.RuntimeStart("test.scope", True), context=None,
        )

    def test_bare_codex_still_uses_pane_readiness(self):
        self.assertFalse(self.adapter.appserver_input_readiness_enabled())
        ready = runtime_controller.RuntimeInputReadiness(True, "pane-hash", "pane ready")
        with mock.patch.object(runtime_controller, "_wait_for_runtime_input_ready",
                               return_value=ready) as pane_wait:
            runtime_controller._verify_runtime_input_ready(
                self.binding,
                runtime_controller.RuntimeStart(runtime_controller.TMUX_RUNTIME_SCOPE_UNIT, False),
                state_root=self.root / "state", adapter=self.adapter,
            )
        pane_wait.assert_called_once()

    def test_same_adapter_appserver_then_route_off_restores_bare_pane_readiness(self):
        route = self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        self.assertTrue(self.adapter.appserver_input_readiness_enabled())
        route.unlink()
        bare = self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        self.assertEqual(bare.argv[0], "/usr/bin/codex")
        self.assertFalse(self.adapter.appserver_input_readiness_enabled())
        ready = runtime_controller.RuntimeInputReadiness(True, "pane", "pane ready")
        with mock.patch.object(self.adapter, "appserver_input_ready") as stale_poll, \
                mock.patch.object(runtime_controller, "_wait_for_runtime_input_ready",
                                  return_value=ready) as pane_wait:
            runtime_controller._verify_runtime_input_ready(
                self.binding,
                runtime_controller.RuntimeStart(runtime_controller.TMUX_RUNTIME_SCOPE_UNIT, False),
                state_root=self.root / "state", adapter=self.adapter,
            )
        stale_poll.assert_not_called()
        pane_wait.assert_called_once()

    def test_receipt_reader_rejects_symlink_and_reads_one_descriptor(self):
        self._switch()
        self.adapter.build_interactive_launch(
            self.binding.controller.tmux, cwd=self.binding.launch_cwd,
        )
        path, persona, thread_id, nonce = self.adapter._appserver_readiness
        payload = {"schema": "pantheon-codex-appserver-input-ready/v1", "persona": persona,
                   "thread_id": thread_id, "launch_nonce": nonce}
        target = path.with_name("attacker-target")
        target.write_text(json.dumps(payload))
        target.chmod(0o600)
        path.symlink_to(target)
        self.assertFalse(self.adapter.appserver_input_ready())
        path.unlink()
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        replacement = path.with_name("replacement")
        replacement.write_text("{malformed")
        replacement.chmod(0o600)
        real_read = os.read
        substituted = []

        def substitute_after_open(fd, size):
            substituted.append(True)
            path.unlink()
            replacement.replace(path)
            return real_read(fd, size)

        with mock.patch("tools.harness_adapter.codex.os.read", side_effect=substitute_after_open):
            self.assertTrue(self.adapter.appserver_input_ready())
        self.assertEqual(substituted, [True], "reader must consume the already-fstat'd descriptor")

    def test_enabled_switch_for_another_account_is_refused(self):
        self._switch(seat="consultant")
        with self.assertRaisesRegex(ValueError, "belongs to account"):
            self.adapter.build_interactive_launch(
                self.binding.controller.tmux, cwd=self.binding.launch_cwd,
            )

    def test_controller_provenance_covers_the_owned_runtime(self):
        expected = {
            "harness/codex/appserver_seats.json",
            "harness/codex/appserver_supervise.py",
            "tools/codex_delivery.py",
            "tools/codex_seat_delivery.py",
        }
        self.assertTrue(expected.issubset(runtime_controller.RUNTIME_SOURCE_HASH_PATHS))


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--fixture-guard":
        raise SystemExit(_fixture_guard_main(sys.argv[2], int(sys.argv[3]), int(sys.argv[4])))
    if len(sys.argv) == 5 and sys.argv[1] == "--fixture-parent-probe":
        raise SystemExit(_run_orphan_guard_probe(
            Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]),
        ))
    if len(sys.argv) == 4 and sys.argv[1] == "--fixture-controller-probe":
        raise SystemExit(_run_controller_tree_probe(Path(sys.argv[2]), Path(sys.argv[3])))
    if len(sys.argv) >= 4 and sys.argv[1] == "--fixture-isolated-supervisor":
        raise SystemExit(_run_isolated_supervisor(Path(sys.argv[2]), sys.argv[3:]))
    unittest.main()
