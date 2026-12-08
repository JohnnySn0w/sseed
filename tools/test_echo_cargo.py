"""Tests for tools/echo-cargo.sh (T-4822). Run: python3 -m unittest tools.test_echo_cargo"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "echo-cargo.sh"
FAKE_CARGO = """#!/usr/bin/env bash
echo "TARGET=${CARGO_TARGET_DIR:-}"
echo "UMASK=$(umask)"
echo "INCREMENTAL=${CARGO_INCREMENTAL-unset}"
echo "ARGS=$*"
"""


class EchoCargoWrapperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        cargo = self.bin / "cargo"
        cargo.write_text(FAKE_CARGO)
        cargo.chmod(0o755)
        self.shared = root / "echo-target"
        self.shared.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, **env_over):
        env = {k: v for k, v in os.environ.items() if k != "CARGO_TARGET_DIR"}
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env["PANTHEON_ECHO_TARGET_DIR"] = str(self.shared)
        env.update(env_over)
        return subprocess.run(["bash", str(WRAPPER), *args], capture_output=True, text=True,
                              env=env, check=False)

    def test_defaults_to_shared_target_umask_002_and_passes_args(self):
        r = self._run("test", "-p", "echo-core")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET={self.shared}", r.stdout)
        self.assertIn("UMASK=0002", r.stdout)
        self.assertIn("ARGS=test -p echo-core", r.stdout)

    def test_incremental_off_on_the_shared_target_T7464(self):
        r = self._run("build")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("INCREMENTAL=0", r.stdout)

    def test_inherited_incremental_wins_T7464(self):
        r = self._run("build", CARGO_INCREMENTAL="1")
        self.assertIn("INCREMENTAL=1", r.stdout)

    def test_private_target_keeps_cargo_default_incremental_T7464(self):
        own = Path(self.tmp.name) / "private-target"
        own.mkdir()
        env_over = {"CARGO_TARGET_DIR": str(own)}
        r = self._run("build", **env_over)
        self.assertIn("INCREMENTAL=unset", r.stdout)

    def test_adopt_runs_before_cargo_on_the_shared_target(self):
        r = self._run("build")
        self.assertIn("[echo_target_adopt]", r.stderr)

    def test_inherited_target_wins_and_skips_adopt(self):
        own = Path(self.tmp.name) / "private-target"
        own.mkdir()
        r = self._run("build", CARGO_TARGET_DIR=str(own))
        self.assertIn(f"TARGET={own}", r.stdout)
        self.assertNotIn("[echo_target_adopt]", r.stderr)

    def test_adopt_failure_never_blocks_the_build(self):
        r = self._run("build", ECHO_ADOPT_PACKAGES="--not-a-valid-arg-shape--")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ARGS=build", r.stdout)

    def test_missing_cargo_exits_127(self):
        env_path = "/usr/bin:/bin"
        r = subprocess.run(["bash", str(WRAPPER), "build"], capture_output=True, text=True,
                           env={"PATH": env_path, "HOME": self.tmp.name,
                                "PANTHEON_ECHO_TARGET_DIR": str(self.shared)}, check=False)
        self.assertEqual(r.returncode, 127)


    def test_worktree_switch_runs_on_the_shared_target_T5152(self):
        ws = Path(self.tmp.name) / "ws"
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "lib.rs").write_text("//\n")
        meta = ('{"workspace_root": "%s", "workspace_members": ["c"], "packages": '
                '[{"id": "c", "targets": [{"kind": ["lib"], "src_path": "%s/src/lib.rs"}]}]}') % (ws, ws)
        cargo = self.bin / "cargo"
        cargo.write_text('#!/usr/bin/env bash\nif [[ "$1" == metadata ]]; then echo \'%s\'; exit 0; fi\n%s'
                         % (meta, FAKE_CARGO.split("\n", 1)[1]))
        env = {k: v for k, v in os.environ.items() if k != "CARGO_TARGET_DIR"}
        env.update(PATH=f"{self.bin}:{env['PATH']}", PANTHEON_ECHO_TARGET_DIR=str(self.shared))
        r = subprocess.run(["bash", str(WRAPPER), "build"], capture_output=True, text=True,
                           env=env, cwd=ws, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ARGS=build", r.stdout)
        self.assertIn("[echo_worktree_switch] workspace changed", r.stderr)
        self.assertEqual((self.shared / ".echo-last-workspace").read_text().strip(), str(ws))


    def _slow_cargo(self, log: Path) -> None:
        cargo = self.bin / "cargo"
        cargo.write_text('#!/usr/bin/env bash\n[[ "$1" == metadata ]] && exit 1\n'
                         f'echo "start $2 $(date +%s.%N)" >> {log}\nsleep 1\n'
                         f'echo "end $2 $(date +%s.%N)" >> {log}\n')

    def _concurrent(self, **env_over) -> list[tuple[str, str, float]]:
        log = Path(self.tmp.name) / "runs.log"
        self._slow_cargo(log)
        env = {k: v for k, v in os.environ.items() if k not in ("CARGO_TARGET_DIR", "ECHO_CARGO_LOCK_HELD")}
        env.update(PATH=f"{self.bin}:{env['PATH']}", PANTHEON_ECHO_TARGET_DIR=str(self.shared), **env_over)
        procs = [subprocess.Popen(["bash", str(WRAPPER), "build", tag], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for tag in ("A", "B")]
        for p in procs:
            p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0)
        return [(w, t, float(ts)) for w, t, ts in (ln.split() for ln in log.read_text().splitlines())]

    def test_wrapped_builds_on_the_shared_target_never_overlap_T5296(self):
        ev = sorted(self._concurrent(), key=lambda e: e[2])
        self.assertEqual([e[0] for e in ev], ["start", "end", "start", "end"], ev)
        self.assertEqual(ev[0][1], ev[1][1])     # one build ran start-to-end before the other began
        self.assertTrue((self.shared / ".echo-wrapper-lock").exists())

    def test_nested_wrapper_skips_the_lock_T5296(self):
        ev = sorted(self._concurrent(ECHO_CARGO_LOCK_HELD="1"), key=lambda e: e[2])
        self.assertEqual([e[0] for e in ev], ["start", "start", "end", "end"], ev)

    def test_post_build_prune_runs_and_preserves_cargo_failure_T6637(self):
        cargo = self.bin / "cargo"
        cargo.write_text('#!/usr/bin/env bash\nexit 7\n')
        log = Path(self.tmp.name) / "prune.log"
        prune = Path(self.tmp.name) / "fake-prune.py"
        prune.write_text("import pathlib,sys\npathlib.Path(%r).write_text(' '.join(sys.argv[1:]))\n" % str(log))
        r = self._run("build", PANTHEON_ECHO_PRUNE_TOOL=str(prune))
        self.assertEqual(r.returncode, 7)
        args = log.read_text()
        self.assertIn("--superseded-hours 6", args)
        self.assertIn("--lock-timeout 0.2", args)
        self.assertNotIn("--max-gb", args)
        self.assertNotIn("--min-free-gb", args)
        self.assertNotIn("--ineffective-state", args)

    def test_successful_release_artifact_survives_host_floor_pressure_T7500(self):
        cargo = self.bin / "cargo"
        cargo.write_text(
            '#!/usr/bin/env bash\n'
            '[[ "$1" == metadata ]] && exit 1\n'
            'mkdir -p "$CARGO_TARGET_DIR/release/.fingerprint"\n'
            'touch "$CARGO_TARGET_DIR/release/.cargo-lock"\n'
            'printf "new binary" > "$CARGO_TARGET_DIR/release/echo"\n'
        )
        root = Path(self.tmp.name)
        prune = root / "prune.py"
        prune.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(WRAPPER.parent.parent)!r})\n"
            "from tools import echo_target_prune\n"
            "echo_target_prune._available_bytes = lambda _: 0\n"
            "echo_target_prune.cargo_process_running = lambda: None\n"
            "sys.exit(echo_target_prune.main())\n"
        )
        state = root / "prune-state.json"
        state.write_text('{"consecutive": 1, "last_status": "ineffective"}\n')
        prior_state = state.read_text()
        result = self._run(
            "build", "--release", "-p", "echo", "--bin", "echo",
            PANTHEON_ECHO_PRUNE_TOOL=str(prune), PANTHEON_ECHO_PRUNE_STATE=str(state),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("TOTAL freed", result.stderr)
        self.assertTrue((self.shared / "release/echo").is_file(), result.stderr)
        self.assertEqual((self.shared / "release/echo").read_text(), "new binary")
        self.assertEqual(state.read_text(), prior_state)

    def test_successful_cargo_stays_success_when_post_build_pruner_fails_T6637(self):
        cargo = self.bin / "cargo"
        cargo.write_text('#!/usr/bin/env bash\nexit 0\n')
        missing = Path(self.tmp.name) / "missing-pruner.py"
        r = self._run("build", PANTHEON_ECHO_PRUNE_TOOL=str(missing))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("can't open file", r.stderr)


if __name__ == "__main__":
    unittest.main()
