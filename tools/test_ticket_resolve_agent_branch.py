"""T-6692: resolve must not orphan code on a ticket's remote agent branch."""
from __future__ import annotations

import contextlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import ticket


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


class ResolveAgentBranchContentGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.remote = self.root / "origin.git"
        self.repo = self.root / "repo"
        _git(self.root, "init", "--bare", "-q", str(self.remote))
        _git(self.root, "clone", "-q", str(self.remote), str(self.repo))
        _git(self.repo, "switch", "-q", "-c", "main")
        _git(self.repo, "config", "user.name", "ticket test")
        _git(self.repo, "config", "user.email", "ticket@example.test")
        _git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / "tools").mkdir()
        (self.repo / "tickets" / "active").mkdir(parents=True)
        (self.repo / "ledger").mkdir()
        (self.repo / "tools" / "base.py").write_text("BASE = True\n")
        (self.repo / "tickets" / "active" / "T-9.md").write_text("base ticket\n")
        (self.repo / "ledger" / "base.jsonl").write_text("{}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "base")
        _git(self.repo, "push", "-q", "-u", "origin", "main")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _branch(self, name: str, *, code: str | None = None) -> None:
        _git(self.repo, "switch", "-q", "main")
        _git(self.repo, "switch", "-q", "-C", name, "main")
        if code is not None:
            (self.repo / "tools" / "feature.py").write_text(code)
        ticket_path = self.repo / "tickets" / "active" / "T-9.md"
        ticket_path.write_text(ticket_path.read_text() + f"{name}\n")
        (self.repo / "ledger" / "branch.jsonl").write_text(f"{name}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", name)
        _git(self.repo, "push", "-q", "-f", "origin", f"HEAD:{name}")
        _git(self.repo, "switch", "-q", "main")

    def test_unmerged_code_refuses_and_points_to_await_merge(self) -> None:
        self._branch("agent/T-9", code="VALUE = 1\n")
        before = _git(self.repo, "status", "--porcelain=v1")
        with self.assertRaisesRegex(ticket.TicketRefusal, "await-merge T-9") as caught:
            ticket._refuse_resolve_if_unmerged_agent_branch(
                "T-9", self.repo, refresh=True
            )
        self.assertIn(
            "--ref pantheon-config:agent/T-9",
            str(caught.exception),
        )
        self.assertEqual(_git(self.repo, "status", "--porcelain=v1"), before)

    def test_squash_equivalent_code_on_main_reverse_applies(self) -> None:
        self._branch("agent/T-9-fix", code="VALUE = 2\n")
        (self.repo / "tools" / "feature.py").write_text("VALUE = 2\n")
        _git(self.repo, "add", "tools/feature.py")
        _git(self.repo, "commit", "-q", "-m", "squash equivalent")
        _git(self.repo, "push", "-q", "origin", "main")
        self.assertEqual(
            ticket._unmerged_ticket_agent_branches("T-9", self.repo, refresh=True),
            [],
        )

    def test_ticket_and_ledger_only_branch_is_not_code(self) -> None:
        self._branch("agent/T-9-records")
        self.assertEqual(
            ticket._unmerged_ticket_agent_branches("T-9", self.repo, refresh=True),
            [],
        )

    def test_longer_ticket_id_is_not_a_match(self) -> None:
        self._branch("agent/T-90", code="VALUE = 90\n")
        self.assertEqual(
            ticket._unmerged_ticket_agent_branches("T-9", self.repo, refresh=True),
            [],
        )


class ResolveAgentBranchGuardWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for state in ticket.STATES:
            (self.root / state).mkdir(parents=True)
        self.active = self.root / "active" / "T-9.md"
        self.active.write_text("---\nid: T-9\nstate: active\n---\n# ticket\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _find(self, _tid: str) -> Path:
        return self.active

    def test_transition_checks_after_pull_before_any_ticket_write(self) -> None:
        events: list[str] = []
        with (
            mock.patch.object(ticket, "TICKETS_ROOT", self.root),
            mock.patch.object(ticket, "_find_ticket", side_effect=self._find),
            mock.patch.object(
                ticket,
                "git_mutation_lock",
                return_value=contextlib.nullcontext(),
            ),
            mock.patch.object(
                ticket,
                "_pull_if_needed",
                side_effect=lambda _n: events.append("pull"),
            ),
            mock.patch.object(
                ticket,
                "_refuse_resolve_if_unmerged_agent_branch",
                side_effect=lambda *_a, **_k: (
                    events.append("guard"),
                    (_ for _ in ()).throw(ticket.TicketRefusal("unmerged")),
                )[-1],
            ),
        ):
            with self.assertRaisesRegex(ticket.TicketRefusal, "unmerged"):
                ticket._do_transition(
                    "T-9", "active", "done", "resolve", None, no_push=True
                )
        self.assertEqual(events, ["pull", "guard"])
        self.assertTrue(self.active.exists())
        self.assertFalse((self.root / "done" / "T-9.md").exists())

    def test_explicit_override_skips_the_guard(self) -> None:
        parser = ticket._build_parser()
        parsed = parser.parse_args(
            ["resolve", "T-9", "--allow-unmerged-agent-branch", "abandoned prototype"]
        )
        self.assertEqual(parsed.allow_unmerged_agent_branch, "abandoned prototype")
        with (
            mock.patch.object(ticket, "_do_transition", return_value=0) as transition,
            mock.patch.multiple(
                ticket,
                _register_gate=mock.DEFAULT,
                _warn_decision_line_shape=mock.DEFAULT,
                _warn_unmet_deps=mock.DEFAULT,
                _refuse_resolve_if_overrun=mock.DEFAULT,
                _refuse_resolve_if_sop_stub=mock.DEFAULT,
                _parse_receipt_entries=mock.DEFAULT,
                _resolve_field_updates_for_awaiting_merge=mock.DEFAULT,
                _warn_recurrence_prediction=mock.DEFAULT,
                _warn_leftover_worktree=mock.DEFAULT,
            ) as patched,
        ):
            patched["_register_gate"].return_value = None
            patched["_refuse_resolve_if_sop_stub"].return_value = []
            patched["_parse_receipt_entries"].return_value = []
            patched["_resolve_field_updates_for_awaiting_merge"].return_value = None
            ticket.cmd_resolve(parsed)
        kwargs = transition.call_args.kwargs
        self.assertTrue(kwargs["allow_unmerged_agent_branch"])
        self.assertIn("abandoned prototype", kwargs["detail"])

    def test_override_requires_a_nonempty_reason(self) -> None:
        args = ticket._build_parser().parse_args(
            ["resolve", "T-9", "--allow-unmerged-agent-branch", ""]
        )
        with self.assertRaisesRegex(ticket.TicketRefusal, "non-empty reason"):
            ticket.cmd_resolve(args)


if __name__ == "__main__":
    unittest.main()
