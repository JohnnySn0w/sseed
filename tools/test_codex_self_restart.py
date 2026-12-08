"""Regression coverage for the Codex tombstone restart PID witness (T-6149)."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "harness/codex/codex_self_restart.sh"


def _inner_pattern() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"^INNER_PGREP='([^']+)'$", source, re.MULTILINE)
    if match is None:
        raise AssertionError("codex_self_restart.sh must declare a literal INNER_PGREP")
    return match.group(1)


def _ere_matches(pattern: str, argv: str) -> bool:
    result = subprocess.run(
        ["grep", "-E", "-q", "--", pattern],
        input=argv,
        text=True,
        check=False,
    )
    return result.returncode == 0


class CodexSelfRestartPredicateTests(unittest.TestCase):
    """Fixtures captured from ``pgrep -a -u codex`` on 2026-11-05."""

    APP_SERVER = (
        "/usr/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/"
        "vendor/x86_64-unknown-linux-musl/bin/codex app-server --listen "
        "unix:///run/user/1003/codex-appserver/.server.sock"
    )
    REMOTE_TUI = (
        "/usr/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/"
        "vendor/x86_64-unknown-linux-musl/bin/codex --remote "
        "unix:///run/user/1003/codex-appserver/as.sock"
    )

    def test_native_app_server_and_controller_remote_processes_match(self) -> None:
        pattern = _inner_pattern()
        self.assertTrue(_ere_matches(pattern, self.APP_SERVER))
        self.assertTrue(_ere_matches(pattern, self.REMOTE_TUI))

    def test_wrappers_and_code_mode_host_do_not_match(self) -> None:
        pattern = _inner_pattern()
        for argv in (
            "node /usr/bin/codex app-server --listen unix:///run/user/1003/codex-appserver/.server.sock",
            "tmux new-session -d -s codex-session /usr/bin/codex --remote unix:///run/user/1003/codex-appserver/as.sock",
            self.APP_SERVER.replace("bin/codex app-server", "bin/codex-code-mode-host"),
            "/tmp/codex-linux-x64/fake/bin/codex unrelated-command",
        ):
            with self.subTest(argv=argv):
                self.assertFalse(_ere_matches(pattern, argv))

    def test_pgrep_is_scoped_to_the_running_account_uid(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('pgrep -u "$(id -u)" -f "$INNER_PGREP"', source)


class _ScriptHarness:
    """Run the REAL codex_self_restart.sh against PATH shims (no systemctl/tmux/pgrep/sleep is
    real). systemd-run executes its command synchronously, so the detached restart body runs for
    real against the shims: the asserted effect is the exact systemctl/tmux call sequence."""

    ROLE_MAP = textwrap.dedent("""\
        import os, sys
        sys.stdout.write(os.environ.get("FAKE_RT_OUT", ""))
        raise SystemExit(int(os.environ.get("FAKE_RT_RC", "0")))
        """)
    MAILBOX = textwrap.dedent("""\
        import os
        def send(inbox, payload, sender, subject="", severity=""):
            with open(os.environ["FAKE_MAIL_LOG"], "a") as fh:
                fh.write(f"{inbox}|{subject}|{severity}\\n")
            return "m1"
        """)

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.state = tmp / "state"
        self.state.mkdir()
        self.tools = tmp / "tools"
        self.tools.mkdir()
        (self.tools / "mailbox.py").write_text(self.MAILBOX)
        (self.tools / "agent_role_map.py").write_text(self.ROLE_MAP)
        # T-7449: stand-in for tools/seat_state.py (the real reader is covered by the cutover test
        # and tools/test_seat_state.py). Exit code = FAKE_LC_RC (3 = deep-sleep); argv is logged.
        self.lc_log = tmp / "launch_check.log"
        (self.tools / "seat_state.py").write_text(textwrap.dedent("""\
            import os, sys
            with open(os.environ["FAKE_LC_LOG"], "a") as fh:
                fh.write(" ".join(sys.argv[1:]) + "\\n")
            raise SystemExit(int(os.environ.get("FAKE_LC_RC", "0")))
            """))
        self.calls = tmp / "calls.log"
        self.mail = tmp / "mail.log"
        self.pids = tmp / "pids"
        self.alive = tmp / "session_alive"
        self.pids.write_text("100\n")
        self.alive.write_text("1")
        self._shim("sleep", "exit 0")
        self._shim("pgrep", f'cat "{self.pids}"')
        self._shim("systemctl", f"""
echo "systemctl $*" >> "{self.calls}"
case "$2" in
  is-active|is-enabled) [ "${{FAKE_CONTROLLER:-0}}" = 1 ] && exit 0 || exit 3 ;;
  start|restart) [ "${{FAKE_NO_PID_CHANGE:-0}}" = 1 ] || echo 200 > "{self.pids}" ;;
esac
exit 0""")
        self._shim("tmux", f"""
echo "tmux $*" >> "{self.calls}"
case "$1" in
  kill-session) [ "${{FAKE_SURVIVES:-0}}" = 1 ] || rm -f "{self.alive}" ;;
  has-session) [ -e "{self.alive}" ] && exit 0 || exit 1 ;;
esac
exit 0""")
        self._shim("systemd-run", 'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"')

    def _shim(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def run(self, *, rt_out="", rt_rc=2, controller=False, survives=False, no_pid_change=False,
            tombstone=True, pid_timeout="6", deep_sleep=False):
        if tombstone:
            (self.state / "self_restart.request").write_text(
                json.dumps({"reason": "test", "resume_hint": "h"}))
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CODEX_SELF_RESTART_STATE_DIR": str(self.state),
            "CODEX_SELF_RESTART_ROLE_MAP": str(self.tools / "agent_role_map.py"),
            "CODEX_MAILBOX_TOOLS": str(self.tools),
            "CODEX_SELF_RESTART_SETTLE_SECS": "0",
            "CODEX_SELF_RESTART_PID_TIMEOUT_SECS": pid_timeout,
            "FAKE_RT_OUT": rt_out, "FAKE_RT_RC": str(rt_rc),
            "FAKE_CONTROLLER": "1" if controller else "0",
            "FAKE_SURVIVES": "1" if survives else "0",
            "FAKE_NO_PID_CHANGE": "1" if no_pid_change else "0",
            "FAKE_MAIL_LOG": str(self.mail),
            "FAKE_LC_LOG": str(self.lc_log), "FAKE_LC_RC": "3" if deep_sleep else "0",
            "XDG_RUNTIME_DIR": str(self.tmp),
        }
        proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True,
                              timeout=60)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        mail = self.mail.read_text().splitlines() if self.mail.exists() else []
        return proc, calls, mail


CP_OUT = ("SUPERVISOR=control-plane\nSERVICE=pantheon-persona-consume@codex.service\n"
          "MODE=user\nPANE=codex-session:0\nSESSION_UNIT=pantheon-runtime-controller@codex.service\n")


class CodexSelfRestartBranchTests(unittest.TestCase):
    """T-6621 R1: control-plane branch, bespoke branch unchanged, and the clean refusal."""

    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.h = _ScriptHarness(Path(self._t.name))

    def _starts(self, calls):
        return [c for c in calls if c.startswith("systemctl --user start ")]

    def _restarts(self, calls):
        return [c for c in calls if c.startswith("systemctl --user restart ")]

    def test_bespoke_branch_is_unchanged_before_cutover(self):
        proc, calls, _ = self.h.run(rt_rc=2, controller=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("systemctl --user restart codex-daemon.service", calls)
        self.assertFalse([c for c in calls if c.startswith("tmux kill-session")])
        self.assertFalse(self._starts(calls))
        self.assertIn("restart CONFIRMED", proc.stdout)

    def test_control_plane_branch_kills_exact_session_then_starts_twice(self):
        proc, calls, _ = self.h.run(rt_out=CP_OUT, rt_rc=0)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        kill = [i for i, c in enumerate(calls) if c == "tmux kill-session -t =codex-session"]
        starts = [i for i, c in enumerate(calls)
                  if c == "systemctl --user start pantheon-persona-consume@codex.service"]
        self.assertEqual(len(kill), 1, calls)
        self.assertEqual(len(starts), 2, calls)
        self.assertLess(kill[0], starts[0])
        self.assertFalse(self._restarts(calls), calls)
        self.assertNotIn("codex-daemon.service", " ".join(calls))
        self.assertIn("restart CONFIRMED", proc.stdout)  # inner-PID-change witness kept
        self.assertEqual(list(self.h.state.glob("self_restart.request")), [])

    def test_control_plane_service_and_session_are_derived_not_hardcoded(self):
        out = CP_OUT.replace("codex-session:0", "other-session:0").replace(
            "consume@codex", "consume@other")
        _proc, calls, _ = self.h.run(rt_out=out, rt_rc=0)
        self.assertIn("tmux kill-session -t =other-session", calls)
        self.assertIn("systemctl --user start pantheon-persona-consume@other.service", calls)

    def test_control_plane_pid_unchanged_alerts_recovery(self):
        proc, _calls, mail = self.h.run(rt_out=CP_OUT, rt_rc=0, no_pid_change=True)
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertTrue(any("did NOT take" in m for m in mail), mail)

    def test_control_plane_surviving_session_never_starts_the_unit(self):
        proc, calls, _mail = self.h.run(rt_out=CP_OUT, rt_rc=0, survives=True)
        self.assertFalse(self._starts(calls), calls)
        self.assertNotEqual(proc.returncode, 0)

    def test_refuses_cleanly_when_controller_owns_seat_but_no_binding(self):
        proc, calls, mail = self.h.run(rt_rc=2, controller=True)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("REFUSED", proc.stdout)
        self.assertFalse(self._starts(calls), calls)
        self.assertFalse(self._restarts(calls), calls)
        self.assertFalse([c for c in calls if c.startswith("tmux kill")], calls)
        self.assertTrue(any("REFUSED" in m for m in mail), mail)
        self.assertEqual(list(self.h.state.glob("self_restart.request")), [])
        self.assertEqual(len(list(self.h.state.glob("self_restart.request.refused.*"))), 1)

    def test_refuses_on_an_unusable_control_plane_binding(self):
        proc, calls, _ = self.h.run(
            rt_out="SUPERVISOR=control-plane\nSERVICE=\nPANE=nocolon\n", rt_rc=0)
        self.assertEqual(proc.returncode, 3, proc.stdout)
        self.assertFalse(self._starts(calls))

    def test_t7449_deep_sleep_touches_nothing_in_either_mode(self):
        """ORG-106: a deep-slept consultant stays asleep under this launcher. launch-check runs before
        any tmux/systemctl call, so neither the control-plane kill+start nor the bespoke
        `restart codex-daemon` happens; the tombstone is archived so .path cannot re-fire."""
        for label, kw in (("control-plane", dict(rt_out=CP_OUT, rt_rc=0)),
                          ("bespoke", dict(rt_rc=2))):
            with self.subTest(mode=label):
                self.h.lc_log.unlink(missing_ok=True)
                proc, calls, mail = self.h.run(deep_sleep=True, **kw)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(calls, [], "no tmux/systemctl call may precede or follow the refusal")
                self.assertEqual(mail, [])
                self.assertIn("deep-sleep", proc.stdout)
                self.assertEqual(self.h.lc_log.read_text().split(), ["launch-check", "codex"])
                self.assertEqual(list(self.h.state.glob("self_restart.request")), [])
                self.assertTrue(list(self.h.state.glob("self_restart.request.sleep-refused.*")))
                for old in self.h.state.glob("self_restart.request.*"):
                    old.unlink()

    def test_t7449_awake_seat_still_restarts(self):
        proc, calls, _ = self.h.run(rt_out=CP_OUT, rt_rc=0)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("tmux kill-session -t =codex-session", calls)
        self.assertEqual(self.h.lc_log.read_text().split(), ["launch-check", "codex"])

    def test_no_tombstone_is_a_clean_noop(self):
        proc, calls, _ = self.h.run(rt_out=CP_OUT, rt_rc=0, tombstone=False)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(calls, [])

    def test_real_resolver_gives_the_control_plane_binding_after_commit_b(self):
        """T-6621 Commit B: the REAL restart-target now resolves codex to the control plane,
        which selects the control-plane branch (the 'after' half of R1/R14)."""
        proc = subprocess.run(
            ["python3", str(REPO_ROOT / "tools/agent_role_map.py"), "restart-target", "codex"],
            capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [
            "SUPERVISOR=control-plane",
            "SERVICE=pantheon-persona-consume@codex.service",
            "MODE=user",
            "PANE=codex-session:0",
            "SESSION_UNIT=pantheon-runtime-controller@codex.service",
        ])


if __name__ == "__main__":
    unittest.main()
