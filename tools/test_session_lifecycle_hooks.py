#!/usr/bin/env python3
"""T-6398 tests: the SessionStart / SubagentStart lifecycle-injection hooks.

Claude Code caps each hook's injected output at 10,000 chars and keeps only a 2,000-char
preview of anything larger. The size tests render each hook against the REAL repo content
and fail when it outgrows its cap — a structural tripwire, intended.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "tools" / "hooks"
ESSENTIALS = HOOKS / "handoff-auto-read.sh"
PRINCIPLES = HOOKS / "orientation-principles.sh"
SUBAGENT = HOOKS / "subagent-start-context.py"
TEMPLATE = REPO_ROOT / "harness" / "claude" / "mirror" / "overlay" / "settings.json.template"
SESSION_CAP = 9000
SUBAGENT_CAP = 1500
NEW_HOOKS = ("orientation-principles.sh", "subagent-start-context.py")

sys.path.insert(0, str(REPO_ROOT))


def run(cmd, home, stdin="{}", **env_extra):
    env = dict(os.environ, HOME=str(home), USER="claude")
    env.update({k: str(v) for k, v in env_extra.items()})
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return p.stdout


class RealHome(unittest.TestCase):
    """A temp $HOME whose pantheon-config is the worktree itself (real content)."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        (self.home / "pantheon-config").symlink_to(REPO_ROOT)


class TestSizeTripwire(RealHome):
    def test_essentials_under_cap(self):
        (self.home / "HANDOFF.md").write_text("x\n" * 30000)  # fresh + oversize: worst-case warning
        out = run(["bash", str(ESSENTIALS)], self.home)
        self.assertLess(len(out), SESSION_CAP, f"handoff-auto-read.sh output is {len(out)} chars")

    def test_principles_under_cap(self):
        out = run(["bash", str(PRINCIPLES)], self.home)
        self.assertLess(len(out), SESSION_CAP,
                        f"principles.md outgrew one hook ({len(out)} chars): split it at a P-boundary into two hooks")

    def test_subagent_under_cap(self):
        out = run([sys.executable, str(SUBAGENT)], self.home)
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertLess(len(text), SUBAGENT_CAP)


class TestEssentials(RealHome):
    def test_order_and_sop_index_dropped(self):
        (self.home / "HANDOFF.md").write_text("x\n")
        out = run(["bash", str(ESSENTIALS)], self.home)
        marks = ["Fleet weekly quota", "HANDOFF.md and follow it", "BEGIN pantheon-config README",
                 "BEGIN rulebook/directives.md", "BEGIN recently-ratified policy"]
        pos = [out.find(m) for m in marks]
        if pos[0] < 0:  # pace helper may be silent on this host; order the rest
            pos = pos[1:]
        self.assertTrue(all(p >= 0 for p in pos), pos)
        self.assertEqual(pos, sorted(pos))
        self.assertNotIn("SOP index (filenames)", out)
        self.assertIn("sop/standard/README.md", out)
        self.assertNotIn("rulebook/principles.md (P1-P7", out)

    def test_digest_trim_is_line_bounded_with_marker(self):
        out = run(["bash", str(ESSENTIALS)], self.home)
        digest = out.split("BEGIN recently-ratified policy (head) ---\n")[1].split("--- END")[0]
        self.assertRegex(digest, r"\(\+\d+ more lines in notes/recent-policy-changes\.md\)\n$")
        kept = digest.rsplit("(+", 1)[0].splitlines()
        src = (REPO_ROOT / "notes" / "recent-policy-changes.md").read_text().splitlines()
        self.assertEqual(kept, src[:len(kept)])  # whole lines, from the head

    def test_trim_is_deterministic_and_cap_is_honoured_when_small(self):
        # Keep real orientation text while holding changing ticket and quota
        # inputs fixed between the two renders.
        config = self.home / "pantheon-config"
        config.unlink()
        config.mkdir()
        for name in ("README.md", "notes", "rulebook", "sop"):
            (config / name).symlink_to(REPO_ROOT / name)
        (config / "tools").mkdir()
        (config / "tools" / "ticket.py").write_text("print('T-6687')\n", encoding="utf-8")
        a = run(["bash", str(ESSENTIALS)], self.home, HOOK_OUTPUT_CAP=5000)
        b = run(["bash", str(ESSENTIALS)], self.home, HOOK_OUTPUT_CAP=5000)
        self.assertEqual(a, b)
        self.assertLess(len(a), 5000)


class TestPrinciplesHook(RealHome):
    def test_prints_principles_raw_and_in_full(self):
        out = run(["bash", str(PRINCIPLES)], self.home)
        self.assertEqual(out, (REPO_ROOT / "rulebook" / "principles.md").read_text())

    def test_fail_silent_when_file_absent(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, True)
        self.assertEqual(run(["bash", str(PRINCIPLES)], empty), "")


class TestSubagentHook(RealHome):
    def payload(self, home=None, **env):
        return json.loads(run([sys.executable, str(SUBAGENT)], home or self.home,
                              '{"agent_type":"implementer","agent_id":"a1"}', **env))

    def test_json_shape_and_content(self):
        d = self.payload()["hookSpecificOutput"]
        self.assertEqual(d["hookEventName"], "SubagentStart")
        self.assertIn("Dispatched by seat: orchestrator.", d["additionalContext"])
        self.assertEqual(d["additionalContext"].count("\n- ["), 5)

    def test_nonce_only_when_env_set_and_within_cap(self):
        plain = self.payload()["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Probe nonce", plain)
        d = self.payload(PANTHEON_ORIENTATION_PROBE_NONCE="n0nce123")["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(d.endswith("Probe nonce: n0nce123"))
        self.assertLess(len(d), SUBAGENT_CAP)

    def test_unmapped_account_falls_back_to_account_name(self):
        d = self.payload(USER="no-such-account-zz")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Dispatched by seat: no-such-account-zz.", d)

    def test_fail_silent_on_missing_config_and_bad_stdin(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, True)
        out = run([sys.executable, str(SUBAGENT)], empty, "not json{{")
        if out:  # seat line alone is acceptable; it must still be valid JSON under the cap
            self.assertLess(len(json.loads(out)["hookSpecificOutput"]["additionalContext"]), SUBAGENT_CAP)

    def test_never_exits_nonzero_even_if_internals_explode(self):
        code = ("import importlib.util as u,sys;"
                "sp=u.spec_from_file_location('h',%r);m=u.module_from_spec(sp);sp.loader.exec_module(m);"
                "m.build=lambda cfg: 1/0;sys.exit(m.main())" % str(SUBAGENT))
        r = subprocess.run([sys.executable, "-c", code], input="{}", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


class TestWiring(unittest.TestCase):
    def setUp(self):
        self.hooks = json.loads(TEMPLATE.read_text())["hooks"]

    def test_session_start_lists_both_hooks_in_order(self):
        cmds = [h["command"] for h in self.hooks["SessionStart"][0]["hooks"]]
        self.assertLess(next(i for i, c in enumerate(cmds) if c.endswith("handoff-auto-read.sh")),
                        next(i for i, c in enumerate(cmds) if c.endswith("orientation-principles.sh")))

    def test_subagent_start_matcher_and_command(self):
        e = self.hooks["SubagentStart"][0]
        self.assertEqual(e["matcher"], "implementer|reviewer|project-orchestrator|researcher")
        self.assertTrue(e["hooks"][0]["command"].endswith("tools/hooks/subagent-start-context.py"))

    def test_hook_files_are_executable(self):
        for h in (PRINCIPLES, SUBAGENT):
            self.assertTrue(os.access(h, os.X_OK), h)

    def test_every_seat_allowlists_the_new_hooks(self):
        from tools.context_fill_monitor import HOOK_ALLOWLIST
        for seat, names in HOOK_ALLOWLIST.items():
            for n in NEW_HOOKS:
                self.assertIn(n, names, f"{seat} missing {n}")


if __name__ == "__main__":
    unittest.main()
