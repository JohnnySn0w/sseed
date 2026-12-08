"""T-6494 F4: quota_check opens a planned-quota barrier only when the LIVE pane is the outgoing runtime."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tools import mailbox, persona_bringup, runtime_controller as rc
from tools.test_runtime_controller import (
    REPO_ROOT, _Adapter, _binding, _quota_probe_result, _quota_snapshot,
)

NOW = datetime(2026, 8, 3, tzinfo=timezone.utc)


class BarrierLiveGuardTests(unittest.TestCase):
    def rig(self):
        tmp = tempfile.TemporaryDirectory(prefix="t6494-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.primary = _binding(self.root, harness="claude", profile="primary", fallbacks=("codex/fallback",))
        self.fallback = _binding(self.root, harness="codex", profile="fallback")
        mailbox.provision(self.primary.mailbox)
        self.persona = self.primary.persona
        containment = mock.patch.object(
            persona_bringup, "_codex_containment_ready", return_value=(True, "")
        )
        containment.start()
        self.addCleanup(containment.stop)

    def check(self):
        probe = _quota_probe_result(self.primary, self.state)
        snapshot = _quota_snapshot(
            self.primary, self.root,
            evidence={"authoritative_limit": "false", "provider": "claude", "path": probe.statusline_path,
                      "sha256": str(probe.statusline_sha256), "session_id": probe.session_id},
        )
        return persona_bringup.quota_check(
            self.primary, adapter=_Adapter(self.primary, snapshot), fallback_binding=self.fallback,
            primary_binding=self.primary, state_dir=self.state, cwd=self.root, now=NOW,
            claude_probe_runner=lambda **_: probe, manifest_path=REPO_ROOT / "instance.yaml",
        )

    def events(self):
        path = rc._evidence_log_path(self.persona, self.state)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def refused_events(self):
        return [e for e in self.events() if e.get("event") == persona_bringup.BARRIER_REFUSED_EVENT]

    def barrier_events(self):
        return [e for e in self.events() if e.get("event") == "planned_transition_barrier_started"]

    def assert_refused(self, reason: str):
        self.rig_result = self.check()
        self.assertEqual(self.rig_result.decision, "unknown")
        self.assertFalse(self.rig_result.acted)
        self.assertEqual(self.rig_result.reason, "outgoing-not-live")
        self.assertFalse(rc._transition_path(self.persona, self.state).exists(), "no barrier may be written")
        refused = self.refused_events()
        self.assertEqual(len(refused), 1)
        self.assertEqual(json.dumps(refused[0]).count(f'"reason": "{reason}"'), 1, refused[0])
        self.assertIn("live_match_basis", refused[0])
        skip = persona_bringup.load_policy_skip(self.state, self.persona)
        self.assertEqual(skip["reason"], persona_bringup.BARRIER_REFUSED_SKIP_REASON)
        self.assertEqual(skip["count"], 1)

    def test_live_codex_with_recorded_primary_opens_no_barrier(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", return_value=(self.fallback, 1, [])):
            self.assert_refused("live-is-incoming")

    def test_zero_match_refuses(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", side_effect=rc._ReconcileNoMatch("none")):
            self.assert_refused("zero-match")

    def test_matcher_runtime_error_refuses(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", side_effect=RuntimeError("tmux down")):
            self.assert_refused("matcher-error")

    def test_other_refusal_is_matcher_error(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", side_effect=rc._ReconcileRefused("ambiguous")):
            self.assert_refused("matcher-error")

    def test_no_pane_refuses(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", side_effect=rc._ReconcileNoPane("no pane")):
            self.assert_refused("no-pane")

    def test_matched_live_primary_still_opens_barrier_and_clears_streak(self):
        self.rig()
        persona_bringup.bump_policy_skip(self.state, self.persona, persona_bringup.BARRIER_REFUSED_SKIP_REASON)
        with mock.patch.object(
            rc,
            "_match_live_binding",
            return_value=(self.primary, 1, [str(self.primary.launch.executable)]),
        ):
            result = self.check()
        self.assertEqual(result.decision, "planned-transition-started")
        self.assertEqual(rc.transition_state(self.persona, state_root=self.state)["phase"], "preparing")
        self.assertEqual(persona_bringup.load_policy_skip(self.state, self.persona), {})
        self.assertEqual(self.refused_events(), [])
        self.assertEqual(
            self.barrier_events()[0]["live_match_basis"],
            "full-configured-set:strict-model-match",
        )

    def test_model_less_codex_primary_opens_only_from_full_configured_set(self):
        self.rig()
        self.primary = _binding(
            self.root,
            harness="codex",
            profile="primary",
            fallbacks=("claude/fallback",),
        )
        self.primary.launch = dataclasses.replace(self.primary.launch, model="gpt-5.6-sol")
        self.fallback = _binding(self.root, harness="claude", profile="fallback")
        self.fallback.launch = dataclasses.replace(
            self.fallback.launch, model="claude-opus-4-8"
        )
        proc = self.root / "proc"
        cmdline = proc / "31337" / "cmdline"
        cmdline.parent.mkdir(parents=True)
        cmdline.write_bytes(
            b"node\0/usr/bin/codex\0--remote\0unix:///run/user/1000/codex-appserver/as.sock\0"
        )
        with mock.patch.object(rc, "_session_exists", return_value=True), \
             mock.patch.object(rc, "pane_exists", return_value=True), \
             mock.patch.object(rc, "_pane_process_pid", return_value=31337), \
             mock.patch.object(rc, "_pid_alive", return_value=True):
            refusal, basis = persona_bringup._outgoing_live_verdict(
                self.primary, (self.primary, self.fallback), proc_root=proc
            )
        self.assertIsNone(refusal)
        self.assertEqual(basis, "full-configured-set:sole-harness:model-absent")

    def test_model_less_profile_and_incomplete_set_refuse(self):
        self.rig()
        self.primary = _binding(
            self.root,
            harness="codex",
            profile="primary",
            fallbacks=("claude/fallback",),
        )
        self.primary.launch = dataclasses.replace(self.primary.launch, model="gpt-5.6-sol")
        self.fallback = _binding(self.root, harness="claude", profile="fallback")
        self.fallback.launch = dataclasses.replace(
            self.fallback.launch, model="claude-opus-4-8"
        )
        refusal, basis = persona_bringup._outgoing_live_verdict(
            self.primary, (self.primary,)
        )
        self.assertEqual(refusal[0], "matcher-error")
        self.assertIn("candidate-set-mismatch", basis)

        proc = self.root / "proc"
        cmdline = proc / "31337" / "cmdline"
        cmdline.parent.mkdir(parents=True)
        cmdline.write_bytes(b"node\0/usr/bin/codex\0--profile\0production\0")
        with mock.patch.object(rc, "_session_exists", return_value=True), \
             mock.patch.object(rc, "pane_exists", return_value=True), \
             mock.patch.object(rc, "_pane_process_pid", return_value=31337), \
             mock.patch.object(rc, "_pid_alive", return_value=True):
            refusal, basis = persona_bringup._outgoing_live_verdict(
                self.primary, (self.primary, self.fallback), proc_root=proc
            )
        self.assertEqual(refusal[0], "zero-match")
        self.assertEqual(basis, "full-configured-set:model-optional-if-sole-harness")

    def test_streak_counts_across_fires_and_other_streak_not_cleared(self):
        self.rig()
        with mock.patch.object(rc, "_match_live_binding", return_value=(self.fallback, 1, [])):
            self.check()
            self.check()
        self.assertEqual(persona_bringup.load_policy_skip(self.state, self.persona)["count"], 2)
        persona_bringup.bump_policy_skip(self.state, self.persona, "runtime_transition")
        with mock.patch.object(rc, "_match_live_binding", return_value=(self.primary, 1, [])):
            self.check()
        # a different reason's streak is not ours to clear
        self.assertEqual(persona_bringup.load_policy_skip(self.state, self.persona)["reason"], "runtime_transition")

    def test_handoff_timeout_backoff_and_hold_block_the_barrier(self):  # F1 (1), quota-check side
        self.rig()
        rc.record_handoff_timeout_abandon(self.persona, state_root=self.state)
        with mock.patch.object(rc, "_match_live_binding", return_value=(self.primary, 1, [])):
            self.assertEqual(self.check().reason, "handoff-timeout-backoff")
        self.assertFalse(rc._transition_path(self.persona, self.state).exists())
        rc.record_handoff_timeout_abandon(self.persona, state_root=self.state)
        with mock.patch.object(rc, "_match_live_binding", return_value=(self.primary, 1, [])):
            self.assertEqual(self.check().reason, "handoff-timeout-held")
        self.assertFalse(rc._transition_path(self.persona, self.state).exists())


if __name__ == "__main__":
    unittest.main()
