#!/usr/bin/env python3
"""Tests for tools/hooks/handoff-auto-read.sh — the SessionStart orientation hook.

Focus is the T-2166 oversize guard: a handoff past the ~50KB single-Read limit must
announce its own incompleteness BEFORE the session reads it. The hook is fail-open by
contract (it must never block session start), so every test also asserts exit 0.
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "tools" / "hooks" / "handoff-auto-read.sh"
CONSERVATION = REPO_ROOT / "tools" / "handoff_conservation.py"

sys.path.insert(0, str(REPO_ROOT / "tools"))
import handoff_conservation as hc  # noqa: E402


class HookHarness(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.handoff = self.home / "HANDOFF.md"

    def write_handoff(self, nbytes, age_seconds=0):
        """Write a HANDOFF.md of exactly nbytes, aged `age_seconds` into the past."""
        line = "x" * 79 + "\n"
        whole_lines, remainder = divmod(nbytes, len(line))
        self.handoff.write_text(line * whole_lines + ("x" * remainder))
        if age_seconds:
            past = time.time() - age_seconds
            os.utime(self.handoff, (past, past))
        return self.handoff.stat().st_size

    def run_hook(self, **env_extra):
        env = dict(os.environ, HOME=str(self.home))
        env.update({k: str(v) for k, v in env_extra.items()})
        proc = subprocess.run(
            ["bash", str(HOOK)], input="{}", capture_output=True, text=True, env=env
        )
        self.assertEqual(proc.returncode, 0, msg=f"hook must never fail: {proc.stderr}")
        return proc.stdout


class TestReadInstruction(HookHarness):
    def test_absent_handoff_injects_no_read_instruction(self):
        out = self.run_hook()
        self.assertNotIn("HANDOFF.md", out)

    def test_fresh_handoff_injects_read_instruction(self):
        self.write_handoff(1000)
        out = self.run_hook()
        self.assertIn("HANDOFF.md and follow it", out)

    def test_stale_handoff_is_not_injected(self):
        self.write_handoff(1000, age_seconds=7200)
        out = self.run_hook()
        self.assertNotIn("HANDOFF.md and follow it", out)


class TestHeldTickets(HookHarness):
    def write_ticket_tool(self, body):
        tool = self.home / "pantheon-config" / "tools" / "ticket.py"
        tool.parent.mkdir(parents=True)
        tool.write_text(
            "import pwd, os, sys\n"
            "assert sys.argv[1:] == ['held', '--actor', pwd.getpwuid(os.getuid()).pw_name]\n"
            + body,
            encoding="utf-8",
        )

    def test_held_tickets_are_injected_without_a_fresh_handoff(self):
        rows = "T-6687 awaiting-merge pantheon-config:agent/T-6687\nT-6688 awaiting-merge echo-prismatic#610"
        self.write_ticket_tool(f"print({rows!r})\n")
        for age in (None, 0, 7200):
            with self.subTest(age=age):
                if age is not None:
                    self.write_handoff(1000, age_seconds=age)
                out = self.run_hook()
                self.assertIn(f"Awaiting-merge tickets held:\n{rows}", out)

    def test_lookup_failure_keeps_the_handoff_available(self):
        self.write_ticket_tool("sys.exit(3)\n")
        self.write_handoff(1000)
        out = self.run_hook()
        self.assertIn("Held-ticket lookup unavailable", out)
        self.assertIn("HANDOFF.md and follow it", out)

    def test_lookup_timeout_keeps_the_handoff_available(self):
        self.write_ticket_tool("import time\ntime.sleep(8)\nprint('T-6687')\n")
        self.write_handoff(1000)
        out = self.run_hook()
        self.assertIn("Held-ticket lookup unavailable", out)
        self.assertIn("HANDOFF.md and follow it", out)
        self.assertNotIn("T-6687", out)

    def test_over_budget_inventory_points_to_the_complete_lookup(self):
        self.write_ticket_tool("print('T-6687\\n' * 200)\n")
        out = self.run_hook(HOOK_OUTPUT_CAP=1000)
        self.assertIn("complete list", out)
        self.assertNotIn("T-6687", out)


class TestOversizeGuard(HookHarness):
    def test_small_handoff_gets_no_warning(self):
        self.write_handoff(1000)
        self.assertNotIn("WARNING", self.run_hook())

    def test_just_under_threshold_gets_no_warning(self):
        self.write_handoff(hc.SIZE_PRUNE_LINE - 1)
        self.assertNotIn("WARNING", self.run_hook())

    def test_oversize_handoff_warns(self):
        size = self.write_handoff(60000)
        out = self.run_hook()
        self.assertIn("WARNING", out)
        self.assertIn(str(size), out, "the warning must name the ACTUAL byte count")
        self.assertIn("offset=0", out, "the remedy must be stated, not implied")

    def test_warning_names_the_line_count(self):
        self.write_handoff(60000)
        lines = len(self.handoff.read_text().splitlines())
        self.assertIn(f"{lines} lines", self.run_hook())

    def test_warning_precedes_nothing_when_read_is_not_injected(self):
        """A stale oversize handoff is not read, so it must not warn either."""
        self.write_handoff(60000, age_seconds=7200)
        self.assertNotIn("WARNING", self.run_hook())

    def test_pass_count_scales_with_size(self):
        self.write_handoff(hc.SIZE_PRUNE_LINE + 1)
        self.assertIn("at least 2 passes", self.run_hook())
        self.write_handoff(hc.SIZE_PRUNE_LINE * 3 + 1)
        self.assertIn("at least 4 passes", self.run_hook())

    def test_threshold_is_overridable(self):
        self.write_handoff(1000)
        self.assertIn("WARNING", self.run_hook(HANDOFF_WARN_BYTES=500))

    def test_warning_does_not_call_bytes_the_cap(self):
        """T-2166: the cap's char-vs-byte semantics are unsettled; don't assert them."""
        self.write_handoff(60000)
        out = self.run_hook()
        self.assertNotIn(f"{hc.SIZE_PRUNE_LINE} byte cap", out)
        self.assertIn("~50KB", out)

    def test_warning_does_not_claim_one_read_fails_inside_the_margin(self):
        """T-2317: the guard fires below real truncation at ~50KB.

        Between the two, the old text ("past the ~50KB single-Read limit: ONE
        Read will NOT deliver it") was simply FALSE — one Read does deliver the
        whole file. A warning that overstates in the band it most often fires in
        trains the reader to discount it, which costs exactly when the file IS
        oversize. Sister to test_warning_does_not_call_bytes_the_cap: both keep
        this message from asserting more than was measured.
        """
        self.write_handoff(hc.SIZE_PRUNE_LINE + 2_000)
        out = self.run_hook()
        self.assertIn("WARNING", out, "the shared prune line is where warning starts")
        self.assertNotIn("ONE Read will NOT deliver it", out)
        # both numbers, and the relationship between them, must be stated
        self.assertIn(f"{hc.SIZE_PRUNE_LINE:,}", out)
        self.assertIn("~50KB", out)
        self.assertIn("still delivers", out)

    def test_warning_still_states_the_tail_loss_above_real_truncation(self):
        """The correction must not soften the case it exists for."""
        self.write_handoff(hc.SIZE_PRUNE_LINE * 3 + 1)
        out = self.run_hook()
        self.assertIn("TAIL", out)
        self.assertIn("at least 4 passes", out)

    def test_warning_points_at_the_prune_sop(self):
        self.write_handoff(60000)
        out = self.run_hook()
        self.assertIn("end-of-work-notes-consolidation.md", out)
        self.assertIn(f"prune toward {hc.SIZE_PRUNE_LINE:,}", out)


class TestSharedPruneLine(HookHarness):
    def test_python_and_hook_derive_same_default(self):
        cli = subprocess.run(
            [sys.executable, str(CONSERVATION), "prune-line"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        shared = hc.SIZE_PRUNE_LINE
        self.assertEqual(cli.stdout, f"{shared}\n")

        self.write_handoff(shared)
        self.assertNotIn("WARNING", self.run_hook())

        size = self.write_handoff(shared + 1)
        out = self.run_hook()
        self.assertIn("WARNING", out)
        self.assertIn(f"past the {shared:,} B safe line", out)
        self.assertIn(f"prune toward {shared:,}", out)
        self.assertIn(f"at least {-(-size // shared)} passes", out)

    def test_shell_override_wins_for_threshold_message_and_pass_math(self):
        override = 1_234
        shared = hc.SIZE_PRUNE_LINE

        self.write_handoff(override)
        self.assertNotIn("WARNING", self.run_hook(HANDOFF_WARN_BYTES=override))

        size = self.write_handoff(override * 2 + 1)
        out = self.run_hook(HANDOFF_WARN_BYTES=override)
        self.assertIn("WARNING", out)
        self.assertIn(f"past the {override:,} B safe line", out)
        self.assertIn(f"prune toward {override:,}", out)
        self.assertIn(f"at least {-(-size // override)} passes", out)
        self.assertNotIn(f"{shared:,} B safe line", out)
        self.assertNotIn(f"prune toward {shared:,}", out)


class TestFailOpen(HookHarness):
    def test_unreadable_handoff_still_exits_zero(self):
        self.write_handoff(60000)
        os.chmod(self.handoff, 0o000)
        self.addCleanup(os.chmod, self.handoff, 0o644)
        self.run_hook()  # the assertion is inside run_hook: returncode must be 0

    def test_org_readme_injected_when_present(self):
        (self.home / "pantheon-config").mkdir()
        (self.home / "pantheon-config" / "README.md").write_text("# org")
        self.assertIn("for org orientation", self.run_hook())

    def test_invalid_effective_threshold_skips_only_the_warning(self):
        self.write_handoff(hc.SIZE_PRUNE_LINE + 1)
        out = self.run_hook(HANDOFF_WARN_BYTES="not-an-integer")
        self.assertIn("HANDOFF.md and follow it", out)
        self.assertNotIn("WARNING", out)

    def test_missing_helper_data_skips_only_the_warning(self):
        self.write_handoff(hc.SIZE_PRUNE_LINE + 1)
        fake_bin = self.home / "bin"
        fake_bin.mkdir()
        python = fake_bin / "python3"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        out = self.run_hook(PATH=f"{fake_bin}:{os.environ['PATH']}")
        self.assertIn("HANDOFF.md and follow it", out)
        self.assertNotIn("WARNING", out)

    def test_hanging_prune_helper_is_cut_off_without_blocking_session_start(self):
        self.write_handoff(1_000)
        fake_bin = self.home / "bin"
        fake_bin.mkdir()
        python = fake_bin / "python3"
        python.write_text(
            "#!/bin/bash\n"
            "if [[ \"$1\" == */handoff_conservation.py && \"${2:-}\" == prune-line ]]; then\n"
            "  exec >/dev/null 2>&1\n"
            "  sleep 10\n"
            "  exit 0\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n"
        )
        python.chmod(0o755)
        env = dict(os.environ, HOME=str(self.home),
                   PATH=f"{fake_bin}:{os.environ['PATH']}")

        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(HOOK)],
            input="{}",
            capture_output=True,
            text=True,
            env=env,
            timeout=3,
        )
        elapsed = time.monotonic() - started

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed, 2.5)
        self.assertIn("HANDOFF.md and follow it", proc.stdout)


class TestSlimmedContent(HookHarness):
    """T-6398: principles.md and the SOP filename index left this hook (the 10K cap)."""

    def test_no_principles_and_no_sop_filename_index(self):
        cfg = self.home / "pantheon-config"
        (cfg / "rulebook").mkdir(parents=True)
        (cfg / "sop" / "standard").mkdir(parents=True)
        (cfg / "rulebook" / "principles.md").write_text("P1 PRINCIPLE-BODY\n")
        (cfg / "sop" / "standard" / "some-sop.md").write_text("x")
        out = self.run_hook()
        self.assertNotIn("PRINCIPLE-BODY", out)
        self.assertNotIn("some-sop.md", out)
        self.assertIn("sop/standard/README.md", out)  # the one-line pointer

    def test_digest_trimmed_with_marker_under_small_cap(self):
        notes = self.home / "pantheon-config" / "notes"
        notes.mkdir(parents=True)
        (notes / "recent-policy-changes.md").write_text("".join(f"- entry {i} " + "y" * 60 + "\n" for i in range(50)))
        out = self.run_hook(HOOK_OUTPUT_CAP=1000)
        self.assertIn("- entry 0 ", out)
        self.assertNotIn("- entry 49 ", out)
        self.assertRegex(out, r"\(\+\d+ more lines in notes/recent-policy-changes\.md\)")
        self.assertLess(len(out), 1000)


class TestPaceLine(HookHarness):
    """T-5714: the fleet pace line is prepended, bounded, and never blocks start."""

    LINE = "Fleet weekly quota: 49% used, 29% of window elapsed (pace 1.7x), plan 50% -> on pace"

    def stub(self, body):
        tools = self.home / "pantheon-config" / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "fleet_usage_gate.py").write_text(body)

    def with_readme(self):
        (self.home / "pantheon-config").mkdir(exist_ok=True)
        (self.home / "pantheon-config" / "README.md").write_text(
            "## Read order\nx\n## Repository convention\n")

    def test_line_is_first_before_readme_and_handoff(self):
        self.stub(f"import sys\nassert sys.argv[1] == 'orientation-line'\nprint({self.LINE!r})\n")
        self.with_readme()
        self.write_handoff(1000)
        out = self.run_hook()
        self.assertTrue(out.startswith(self.LINE + "\n"), out[:200])
        self.assertIn("BEGIN pantheon-config README", out)
        self.assertLess(out.index(self.LINE), out.index("BEGIN pantheon-config README"))
        self.assertIn("HANDOFF.md and follow it", out)

    def test_failing_helper_yields_no_line_and_no_error(self):
        self.stub("import sys\nsys.stderr.write('boom')\nsys.exit(1)\n")
        self.with_readme()
        out = self.run_hook()
        self.assertNotIn("Fleet weekly quota", out)
        self.assertNotIn("boom", out)
        self.assertIn("BEGIN pantheon-config README", out)

    def test_helper_that_hangs_is_cut_off_by_timeout(self):
        self.stub("import time\ntime.sleep(30)\n")
        self.with_readme()
        started = time.time()
        out = self.run_hook()
        self.assertLess(time.time() - started, 10)
        self.assertIn("BEGIN pantheon-config README", out)

    def test_absent_helper_yields_no_line(self):
        self.with_readme()
        self.assertNotIn("Fleet weekly quota", self.run_hook())

    def test_silent_helper_adds_nothing(self):
        self.stub("pass\n")
        self.with_readme()
        self.assertTrue(self.run_hook().startswith("--- BEGIN"))


class TestLiveHandoffSizes(unittest.TestCase):
    """T-2166 asked for a measurement, not just a guard: report (do not fail on) the
    live handoff sizes this account can read. Informational — a persona's handoff being
    oversize is that persona's prune, and failing another agent's suite for it would be
    both wrong-owner and flaky."""

    def test_this_accounts_handoff_is_within_the_guard(self):
        own = Path.home() / "HANDOFF.md"
        if not own.exists():
            self.skipTest("no HANDOFF.md for this account")
        size = own.stat().st_size
        self.assertLess(
            size, hc.SIZE_PRUNE_LINE,
            msg=f"{own} is {size} bytes — past the guard threshold; prune it per "
                "sop/standard/end-of-work-notes-consolidation.md item 3 (durable-first).",
        )


if __name__ == "__main__":
    unittest.main()
