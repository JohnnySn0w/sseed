"""Subprocess tests for credential_env_line_retire.sh / _restore.sh (T-2870 r4).

Fixtures live in tempfile.TemporaryDirectory(); the value is a FAKE string and
must never appear in any stdout or stderr.
"""
import getpass
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
RETIRE = TOOLS / "credential_env_line_retire.sh"
RESTORE = TOOLS / "credential_env_line_restore.sh"
RECIPE = TOOLS / "credential_proxy.install-recipe.md"
OWNER = getpass.getuser()
VAR = "OPENAI_SERVICE_KEY"
FAKE = b"sk-FAKE-T2870-0123456789abcdef"


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.envf = self.dir / "svc.xenv"
        self.rb = self.dir / "svc.xenv.rollback-T1"
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.outputs = []

    def write_env(self, data: bytes, mode=0o600):
        self.envf.write_bytes(data)
        os.chmod(self.envf, mode)

    def stub_command(self, name: str, body: str):
        p = self.bin / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)

    def stub_systemctl(self, body: str):
        self.stub_command("systemctl", body)

    def run_sh(self, script, args, use_stub=False, trace=False):
        env = dict(os.environ)
        if use_stub:
            env["PATH"] = f"{self.bin}:{env['PATH']}"
        argv = ["bash"]
        if trace:
            argv.append("-x")
        r = subprocess.run([*argv, str(script), *args], capture_output=True, env=env)
        self.outputs.append(r.stdout + r.stderr)
        return r

    def retire(self, var=VAR, unit=None, rollback=None, use_stub=False):
        args = ["--env-file", str(self.envf), "--var", var,
                "--rollback", str(rollback or self.rb), "--owner", OWNER]
        if unit:
            args += ["--unit", unit]
        return self.run_sh(RETIRE, args, use_stub)

    def restore(self):
        return self.run_sh(RESTORE, ["--env-file", str(self.envf), "--rollback", str(self.rb),
                                     "--var", VAR, "--owner", OWNER])

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def assert_no_leak(self):
        for o in self.outputs:
            self.assertNotIn(FAKE, o)
            self.assertNotIn(b"FAKE-T2870", o)

    def assert_refused_clean(self, r, before_names, before_bytes, code):
        self.assertEqual(r.returncode, code, r.stderr)
        self.assertEqual(self.envf.read_bytes(), before_bytes)
        self.assertEqual(self.names(), before_names)
        self.assert_no_leak()

    def stop_case(self, data, code, mode=0o600, **kw):
        self.write_env(data, mode)
        names, content = self.names(), self.envf.read_bytes()
        r = self.retire(**kw)
        self.assert_refused_clean(r, names, content, code)
        return r


class RetireTests(Base):
    def test_normal(self):
        orig = b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\nB=2\n"
        self.write_env(orig)
        r = self.retire()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.envf.read_bytes(), b"A=1\nB=2\n")
        self.assertEqual(self.rb.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(stat.S_IMODE(self.rb.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.envf.stat().st_mode), 0o600)
        self.assertEqual(self.names(), ["bin", "svc.xenv", "svc.xenv.rollback-T1"])
        self.assert_no_leak()

    def test_export_form(self):
        self.write_env(b"A=1\nexport  OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\n")

    def test_no_trailing_newline(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\nB=2")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\nB=2\n")
        self.assertEqual(self.rb.read_bytes().count(b"\n"), 1)

    def test_key_last_line(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\n")

    def test_key_last_line_unterminated(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE)
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\n")
        self.assertEqual(self.rb.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_key_only_line(self):
        self.write_env(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"")
        self.assertEqual(self.rb.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_nul_and_latin1_bytes_no_data_loss(self):
        self.write_env(b"A=1\nBIN=\x00\x01x\nL=caf\xe9\nOPENAI_SERVICE_KEY=" + FAKE
                       + b"\nZ=after\n")
        r = self.retire()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.envf.read_bytes(), b"A=1\nBIN=\x00\x01x\nL=caf\xe9\nZ=after\n")
        self.assertEqual(self.rb.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_indented_duplicate_stops(self):
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n  OPENAI_SERVICE_KEY=" + FAKE + b"\n", 23)

    def test_commented_copy_stops(self):
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n#OPENAI_SERVICE_KEY=old\n", 23)

    def test_suffix_of_other_var_stops(self):
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\nX_OPENAI_SERVICE_KEY=y\n", 23)

    def test_no_assignment_stops(self):
        self.stop_case(b"A=1\n", 22)

    def test_bash_multiline_assignment_stops(self):
        for data in (
            b'OPENAI_SERVICE_KEY="' + FAKE + b'\ncontinued"\n',
            b"OPENAI_SERVICE_KEY=" + FAKE + b"\\\ncontinued\n",
        ):
            with self.subTest(data=data):
                self.stop_case(data, 22)

    def test_hardlink_stops(self):
        self.write_env(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        os.link(self.envf, self.dir / "link.xenv")
        names, content = self.names(), self.envf.read_bytes()
        r = self.retire()
        self.assert_refused_clean(r, names, content, 20)

    def test_symlink_stops(self):
        real = self.dir / "real.xenv"
        real.write_bytes(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        os.chmod(real, 0o600)
        self.envf.symlink_to(real)
        names = self.names()
        r = self.retire()
        self.assertEqual(r.returncode, 20, r.stderr)
        self.assertEqual(self.names(), names)
        self.assertEqual(real.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assert_no_leak()

    def test_wrong_mode_stops(self):
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n", 20, mode=0o644)

    def test_existing_rollback_stops_and_keeps_it(self):
        self.write_env(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.rb.write_bytes(b"precious\n")
        names, content = self.names(), self.envf.read_bytes()
        r = self.retire()
        self.assert_refused_clean(r, names, content, 26)
        self.assertEqual(self.rb.read_bytes(), b"precious\n")

    def test_regex_injection_name_stops(self):
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n", 10, var="OPENAI.*")

    def test_unit_var_in_show_environment_stops(self):
        self.stub_systemctl('[ "$2" = show-environment ] && { echo PATH=/x; echo '
                            + VAR + '=fromunit; exit 0; }; echo active')
        r = self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n", 25,
                           unit="echo", use_stub=True)
        self.assertNotIn(b"fromunit", r.stdout + r.stderr)

    def test_unit_show_environment_failure_stops(self):
        self.stub_systemctl("exit 1")
        # stub lives in bin/, which is part of the fixture dir listing
        self.stop_case(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n", 24,
                       unit="echo", use_stub=True)

    def test_unit_clean_reports_state(self):
        self.stub_systemctl('[ "$2" = show-environment ] && { echo PATH=/x; exit 0; }; echo active')
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")
        r = self.retire(unit="echo", use_stub=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"unit_state=active", r.stdout)
        self.assert_no_leak()

    def test_xtrace_is_disabled_before_user_manager_environment_is_captured(self):
        manager_value = b"manager-secret-must-not-appear"
        self.stub_systemctl('[ "$2" = show-environment ] && { echo PATH=/x; echo OTHER=' +
                            manager_value.decode() + '; exit 0; }; echo active')
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")
        args = ["--env-file", str(self.envf), "--var", VAR,
                "--rollback", str(self.rb), "--owner", OWNER, "--unit", "echo"]
        r = self.run_sh(RETIRE, args, use_stub=True, trace=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(manager_value, r.stdout + r.stderr)
        self.assert_no_leak()

    def test_valueless_flags_exit_usage_10(self):
        for flag in ("--env-file", "--var", "--rollback", "--owner", "--unit"):
            with self.subTest(flag=flag):
                r = self.run_sh(RETIRE, [flag])
                self.assertEqual(r.returncode, 10, r.stderr)

    def test_mktemp_failure_exits_pre_move_30_without_mutation(self):
        self.stub_command("mktemp", "exit 1")
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")
        names, content = self.names(), self.envf.read_bytes()
        r = self.retire(use_stub=True)
        self.assert_refused_clean(r, names, content, 30)


class RestoreTests(Base):
    def test_restore_byte_identical_when_key_last(self):
        orig = b"A=1\nB=2\nOPENAI_SERVICE_KEY=" + FAKE + b"\n"
        self.write_env(orig)
        self.assertEqual(self.retire().returncode, 0)
        r = self.restore()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.envf.read_bytes(), orig)
        self.assertEqual(self.names(), ["bin", "svc.xenv", "svc.xenv.rollback-T1"])
        self.assert_no_leak()

    def test_restore_mid_file_key_lands_on_own_line(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\nB=2\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.restore().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\nB=2\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_restore_into_unterminated_file(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\nB=2")
        self.assertEqual(self.retire().returncode, 0)
        self.envf.write_bytes(b"A=1\nB=2")  # simulate unterminated active file
        os.chmod(self.envf, 0o600)
        self.assertEqual(self.restore().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"A=1\nB=2\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_restore_into_empty_file(self):
        self.write_env(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.restore().returncode, 0)
        self.assertEqual(self.envf.read_bytes(), b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")

    def test_second_restore_refused(self):
        self.write_env(b"A=1\nOPENAI_SERVICE_KEY=" + FAKE + b"\n")
        self.assertEqual(self.retire().returncode, 0)
        self.assertEqual(self.restore().returncode, 0)
        after = self.envf.read_bytes()
        names = self.names()
        r = self.restore()
        self.assertEqual(r.returncode, 23, r.stderr)
        self.assertEqual(self.envf.read_bytes(), after)
        self.assertEqual(self.names(), names)
        self.assert_no_leak()

    def test_malformed_rollback_refused(self):
        self.write_env(b"A=1\n")
        self.rb.write_bytes(b"X=1\nY=2\n")
        os.chmod(self.rb, 0o600)
        names = self.names()
        r = self.restore()
        self.assertEqual(r.returncode, 24, r.stderr)
        self.assertEqual(self.envf.read_bytes(), b"A=1\n")
        self.assertEqual(self.names(), names)

    def test_trailing_backslash_refused_before_append(self):
        for suffix in (b"A=1\\", b"A=1\\\n"):
            with self.subTest(suffix=suffix):
                self.write_env(suffix)
                self.rb.write_bytes(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
                os.chmod(self.rb, 0o600)
                names, content = self.names(), self.envf.read_bytes()
                r = self.restore()
                self.assert_refused_clean(r, names, content, 20)
                self.rb.unlink()

    def test_wrong_env_mode_refused_as_file_check_20(self):
        self.write_env(b"A=1\n", mode=0o644)
        self.rb.write_bytes(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        os.chmod(self.rb, 0o600)
        names, content = self.names(), self.envf.read_bytes()
        r = self.restore()
        self.assert_refused_clean(r, names, content, 20)

    def test_valueless_flags_exit_usage_10(self):
        for flag in ("--env-file", "--var", "--rollback", "--owner"):
            with self.subTest(flag=flag):
                r = self.run_sh(RESTORE, [flag])
                self.assertEqual(r.returncode, 10, r.stderr)

    def test_mktemp_failure_exits_pre_move_30_without_mutation(self):
        self.stub_command("mktemp", "exit 1")
        self.write_env(b"A=1\n")
        self.rb.write_bytes(b"OPENAI_SERVICE_KEY=" + FAKE + b"\n")
        os.chmod(self.rb, 0o600)
        names, content = self.names(), self.envf.read_bytes()
        args = ["--env-file", str(self.envf), "--rollback", str(self.rb),
                "--var", VAR, "--owner", OWNER]
        r = self.run_sh(RESTORE, args, use_stub=True)
        self.assert_refused_clean(r, names, content, 30)


class StaticContractTests(unittest.TestCase):
    def test_both_scripts_disable_xtrace_immediately(self):
        for script in (RETIRE, RESTORE):
            with self.subTest(script=script.name):
                lines = script.read_text().splitlines()
                strict = lines.index("set -euo pipefail")
                self.assertEqual(lines[strict + 1], "set +x")

    def test_r4_uses_real_bash_sourced_env_and_external_j17_style_rollback(self):
        text = RECIPE.read_text()
        r4 = text[text.index("## r4:"):text.index("## r5:")]
        self.assertIn("/home/claude/echo-prismatic/.env", r4)
        self.assertIn("bash-sourced", r4)
        self.assertIn("/home/claude/echo-data/OPENAI_SERVICE_KEY.env.rollback-$TS", r4)
        self.assertIn("outside the git work tree", r4)
        self.assertNotIn("exactly as the `EnvironmentFile=` line", r4)
        self.assertNotIn("openai-service-key.xenv.rollback", r4)


if __name__ == "__main__":
    unittest.main()
