"""T-6969: an isolated PANTHEON_STATE_DIR can never put seat-state files under HOME.

The T-6268 incident: a CI side unit shared HOME with CI and collided on a seat's
seat-state.lock. Every lock taker resolves its root via
harness_state.state_root_from_env; these tests drive the real entry points with
HOME=<tmpA> and PANTHEON_STATE_DIR=<tmpB> and assert the lock lands under tmpB and
that nothing at all lands under tmpA.
"""
from __future__ import annotations

import contextlib
import io
import os
import pwd
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools import harness  # noqa: E402
from tools import harness_state as hs  # noqa: E402

PERSONA = "specialist"


def _tree(base: Path) -> list[str]:
    return sorted(str(p.relative_to(base)) for p in base.rglob("*")) if base.exists() else []


class _IsolationCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home = base / "home"
        self.state = base / "state"
        self.ledger = base / "ledger"
        for d in (self.home, self.state, self.ledger):
            d.mkdir()

    @property
    def lock(self) -> Path:
        return self.state / "personas" / PERSONA / "overrides" / "seat-state.lock"

    def assert_isolated(self):
        self.assertTrue(self.lock.exists(), f"lock missing; state tree: {_tree(self.state)}")
        self.assertEqual(_tree(self.home), [], "seat state leaked under HOME")

    def _env(self, **extra) -> dict:
        env = {"HOME": str(self.home), "PANTHEON_STATE_DIR": str(self.state),
               "PATH": os.environ.get("PATH", "")}
        if os.environ.get("PYTHONUSERBASE"):
            env["PYTHONUSERBASE"] = os.environ["PYTHONUSERBASE"]
        env.update(extra)
        return env


class TestSeatStateLockIsolation(_IsolationCase):
    def test_janitor_tick_subprocess_locks_under_state_dir(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "tools" / "seat_state_janitor.py"), "tick", PERSONA],
            env=self._env(), capture_output=True, text=True, timeout=30, cwd=str(REPO))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_isolated()

    def test_harness_pause_then_wake_in_process_locks_under_state_dir(self):
        # In-process, not a subprocess: harness.py's mutating verbs refuse any account
        # but the seat's own, and land their ledger entry through git on origin/main.
        # main(root=None) still takes the production path (state_root_from_env); only the
        # account guard and the ledger dir are injected.
        me = pwd.getpwuid(os.geteuid()).pw_name

        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with (mock.patch.dict(os.environ, self._env(), clear=True),
                  mock.patch("tools.harness._kill_tmux_session", return_value=False),
                  contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                code = harness.main(
                    ["--operator", "operator", PERSONA, *argv], root=None, ledger_dir=self.ledger,
                    euid_fn=os.geteuid, account_fn=lambda _p: me)
            return code, err.getvalue()

        code, err = run("pause", "--for", "1h", "--reason", "T-6969 isolation test")
        self.assertEqual(code, 0, err)
        self.assertTrue(self.lock.exists())
        code, err = run("wake", "--reason", "T-6969 isolation test")
        self.assertEqual(code, 0, err)
        self.assert_isolated()

    def test_seat_state_lock_with_root_from_env(self):
        with mock.patch.dict(os.environ, self._env(), clear=True):
            root = hs.state_root_from_env()
            self.assertEqual(root, self.state)
            with hs.seat_state_lock(PERSONA, root=root, blocking=False):
                pass
        self.assert_isolated()

    def test_negative_control_without_state_dir_lock_lands_under_home(self):
        env = self._env()
        del env["PANTHEON_STATE_DIR"]
        code = ("from tools import harness_state as hs\n"
                f"with hs.seat_state_lock({PERSONA!r}, root=hs.state_root_from_env(), blocking=False): pass\n")
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                              text=True, timeout=30, cwd=str(REPO))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        leaked = (self.home / ".local" / "state" / "pantheon" / "personas" / PERSONA
                  / "overrides" / "seat-state.lock")
        self.assertTrue(leaked.exists())
        self.assertEqual(_tree(self.state), [])


if __name__ == "__main__":
    unittest.main()
