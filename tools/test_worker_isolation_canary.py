"""Canary tests for worker isolation lockdown (T-0357).

Verifies that claude-config agent personas (implementer.md + reviewer.md)
contain the required cwd pre-flight guard text. If these tests fail, the
persona files have lost the bail logic — regenerate or restore from T-0357.

Run from repo root:
    python3 -m unittest tools.test_worker_isolation_canary -v

Design note: tests read the persona files from this repo's in-repo harness
(harness/claude/agents/, ORG-091 / T-4750), so they always run. Until T-4763
they looked for a ~/claude-config clone and skipped when none was readable
(T-1294's CI skip).
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

import yaml

# Canonical main paths that the pre-flight guard must recognise.
# Mirrors the list in the persona files.
CANONICAL_MAIN_PATHS = [
    "/home/claude/pantheon-config",
    "/home/claude/echo-prismatic",
    "/home/claude/revenue-project",
    "/home/claude/pantheon-pwa",
    "/home/claude/pantheon-bridge",
]

# Required phrases in the persona files (exact substrings).
BAIL_PHRASE = "main-path discipline violation"
POSITIVE_SHAPE_PHRASE = "/tmp/"
FIRST_ACTION_PHRASE = "git rev-parse --show-toplevel"
PREFLIGHT_SECTION = "Pre-flight: cwd discipline"


AGENTS_DIR = Path(__file__).resolve().parent.parent / "harness" / "claude" / "agents"
DISPATCH_SOP = (
    Path(__file__).resolve().parent.parent
    / "sop"
    / "standard"
    / "staging-a-worker-dispatch.md"
)


class TestPersonaCwdGuard(unittest.TestCase):
    """Structural checks: persona files contain required cwd-guard text."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.implementer = (AGENTS_DIR / "implementer.md").read_text()
        cls.reviewer = (AGENTS_DIR / "reviewer.md").read_text()
        cls.dispatch_sop = DISPATCH_SOP.read_text()
        policy_start = cls.dispatch_sop.index(
            "- Pick the worker through a typed agent definition"
        )
        policy_end = cls.dispatch_sop.index("\n\n### 1.", policy_start)
        cls.reviewer_dispatch_policy = cls.dispatch_sop[policy_start:policy_end]

    # --- implementer.md checks ---

    def test_implementer_has_preflight_section(self) -> None:
        self.assertIn(
            PREFLIGHT_SECTION,
            self.implementer,
            "implementer.md missing 'Pre-flight: cwd discipline' section",
        )

    def test_implementer_has_first_action_command(self) -> None:
        self.assertIn(
            FIRST_ACTION_PHRASE,
            self.implementer,
            "implementer.md missing 'git rev-parse --show-toplevel' first-action command",
        )

    def test_implementer_has_bail_phrase(self) -> None:
        self.assertIn(
            BAIL_PHRASE,
            self.implementer,
            f"implementer.md missing bail phrase '{BAIL_PHRASE}'",
        )

    def test_implementer_has_positive_shape(self) -> None:
        self.assertIn(
            POSITIVE_SHAPE_PHRASE,
            self.implementer,
            "implementer.md missing positive cwd shape ('/tmp/')",
        )

    def test_implementer_lists_all_canonical_paths(self) -> None:
        missing = [p for p in CANONICAL_MAIN_PATHS if p not in self.implementer]
        self.assertEqual(
            missing,
            [],
            f"implementer.md missing canonical paths: {missing}",
        )

    # --- reviewer.md checks ---

    def test_reviewer_has_preflight_section(self) -> None:
        self.assertIn(
            PREFLIGHT_SECTION,
            self.reviewer,
            "reviewer.md missing 'Pre-flight: cwd discipline' section",
        )

    def test_reviewer_has_first_action_command(self) -> None:
        self.assertIn(
            FIRST_ACTION_PHRASE,
            self.reviewer,
            "reviewer.md missing 'git rev-parse --show-toplevel' first-action command",
        )


    def test_reviewer_checks_named_worktree_not_shell_cwd(self) -> None:
        """T-6881: the reviewer guard checks the brief-named worktree, not the shell cwd."""
        self.assertIn("git -C <worktree-named-in-brief> rev-parse --show-toplevel", self.reviewer)
        self.assertIn("It must succeed and print a path under `/tmp/`", self.reviewer)
        self.assertIn("is missing, is not a git worktree, or resolves to a canonical project main path", self.reviewer)
        self.assertIn("A ratification never overrides the bail list", self.reviewer)
    def test_reviewer_has_bail_phrase(self) -> None:
        self.assertIn(
            BAIL_PHRASE,
            self.reviewer,
            f"reviewer.md missing bail phrase '{BAIL_PHRASE}'",
        )

    def test_reviewer_has_positive_shape(self) -> None:
        self.assertIn(
            POSITIVE_SHAPE_PHRASE,
            self.reviewer,
            "reviewer.md missing positive cwd shape ('/tmp/')",
        )

    def test_reviewer_lists_all_canonical_paths(self) -> None:
        missing = [p for p in CANONICAL_MAIN_PATHS if p not in self.reviewer]
        self.assertEqual(
            missing,
            [],
            f"reviewer.md missing canonical paths: {missing}",
        )

    def test_reviewer_model_is_provider_neutral_inherit(self) -> None:
        frontmatter = yaml.safe_load(self.reviewer.split("---", 2)[1])
        self.assertEqual(
            frontmatter.get("model"),
            "inherit",
            "reviewer must inherit the spawning conversation's selected model, not pin a concrete model",
        )

    def test_dispatch_policy_requires_typed_capable_independent_reviewer(self) -> None:
        for phrase in (
            "typed reviewer",
            "available model",
            "capable for the review",
            "current provider/runtime",
            "independent of the implementation",
            "read-only role",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.reviewer_dispatch_policy)

    def test_dispatch_policy_records_actual_reviewer_model(self) -> None:
        self.assertIn("actual resolved model used", self.reviewer_dispatch_policy)
        self.assertIn("review artifact/report", self.reviewer_dispatch_policy)

    def test_dispatch_policy_strengthens_security_boundary_reviews_without_model_names(
        self,
    ) -> None:
        for phrase in (
            "security-boundary review",
            "stronger capability and independence bar",
            "current provider/runtime's stronger review capability requirement",
            "no implementation role or responsibility for the change",
            "escalate rather than downgrading the review",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.reviewer_dispatch_policy)

        policy_lower = self.reviewer_dispatch_policy.lower()
        for superseded_name in ("fable", "opus", "terra", "gpt"):
            with self.subTest(superseded_name=superseded_name):
                self.assertNotIn(superseded_name, policy_lower)

        for concrete_choice in ("reviewers run on", "reviewer agent calls"):
            with self.subTest(concrete_choice=concrete_choice):
                self.assertNotIn(concrete_choice, policy_lower)


class TestCanonicalPathList(unittest.TestCase):
    """Unit-level: the canonical path list itself is structurally correct."""

    def test_all_canonical_paths_under_home_claude(self) -> None:
        for path in CANONICAL_MAIN_PATHS:
            self.assertTrue(
                path.startswith("/home/claude/"),
                f"Canonical path not under /home/claude/: {path}",
            )

    def test_tmp_not_in_canonical_paths(self) -> None:
        for path in CANONICAL_MAIN_PATHS:
            self.assertNotIn(
                "/tmp/",
                path,
                f"/tmp/ path incorrectly listed as canonical main path: {path}",
            )

    def test_bail_phrase_contains_discipline_violation(self) -> None:
        """Smoke: bail phrase shape matches what persona docs must say."""
        self.assertIn("discipline violation", BAIL_PHRASE)
        self.assertIn("main-path", BAIL_PHRASE)


if __name__ == "__main__":
    unittest.main()
