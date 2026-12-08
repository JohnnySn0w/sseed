"""T-7654 (T-7592 4th finding): a declared fallback that never signed in is unselectable.

Pure gate tests plus the wiring in both runtime resolvers (_select_viable_runtime and
ensure_viable_runtime). Read-only: every credential is a file in a temp dir; no network.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import runtime_controller as rc  # noqa: E402
from tools import runtime_credential_gate as gate  # noqa: E402
from tools.test_runtime_controller import _binding  # noqa: E402
from tools import _seat_state_isolation  # noqa: E402


# T-6118: controller_main / lifecycle tests here must never write the real Chronicle or persona state.
def setUpModule() -> None:
    _seat_state_isolation.start()


def tearDownModule() -> None:
    _seat_state_isolation.stop()

CODEX = ("codex", "interactive-chatgpt")
CLAUDE = ("claude", "interactive-subscription")


def _put(home: Path, rel: str, doc: object, mode: int = 0o600) -> Path:
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    path.chmod(mode)
    return path


def _codex_signed(home: Path, mode: int = 0o600) -> Path:
    return _put(home, ".codex/auth.json", {"tokens": {"access_token": "SENTINEL-NOT-PRINTED"}}, mode)


def _claude_signed(home: Path, mode: int = 0o600) -> Path:
    return _put(home, ".claude/.credentials.json", {"claudeAiOauth": {"refreshToken": "SENTINEL-R"}}, mode)


class GateVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def v(self, pair, **kw):
        return gate.fallback_credential_verdict(*pair, self.home, **kw)

    def test_unsigned_codex_is_unselectable(self) -> None:
        got = self.v(CODEX)
        self.assertFalse(got.selectable)
        self.assertEqual(got.reason, "credential-missing")

    def test_signed_codex_is_selectable(self) -> None:
        _codex_signed(self.home)
        self.assertTrue(self.v(CODEX).selectable)

    def test_signed_claude_is_selectable_and_unsigned_is_not(self) -> None:
        self.assertFalse(self.v(CLAUDE).selectable)
        _claude_signed(self.home)
        self.assertTrue(self.v(CLAUDE).selectable)

    def test_claude_without_refresh_token_is_unselectable(self) -> None:
        _put(self.home, ".claude/.credentials.json", {"claudeAiOauth": {"refreshToken": ""}})
        self.assertEqual(self.v(CLAUDE).reason, "credential-no-refresh-token")

    def test_group_or_world_readable_credential_is_unselectable(self) -> None:
        for mode in (0o640, 0o604, 0o644):
            with self.subTest(mode=oct(mode)):
                _codex_signed(self.home, mode)
                got = self.v(CODEX)
                self.assertFalse(got.selectable)
                self.assertEqual(got.reason, "credential-mode-too-open")

    def test_foreign_owner_empty_malformed_and_symlink_are_unselectable(self) -> None:
        path = _codex_signed(self.home)
        self.assertEqual(self.v(CODEX, seat_uid=os.geteuid() + 1).reason, "credential-not-seat-owned")
        path.write_text("")
        self.assertEqual(self.v(CODEX).reason, "credential-empty")
        path.write_text("not json")
        self.assertFalse(self.v(CODEX).selectable)
        path.write_text("[]")
        self.assertEqual(self.v(CODEX).reason, "credential-malformed")
        path.unlink()
        real = self.home / "elsewhere.json"
        real.write_text("{}")
        path.symlink_to(real)
        self.assertEqual(self.v(CODEX).reason, "credential-not-regular-file")

    def test_probe_error_is_unselectable_fail_closed(self) -> None:
        def boom(_p):
            raise PermissionError("denied")

        got = self.v(CODEX, lstat=boom)
        self.assertFalse(got.selectable)
        self.assertEqual(got.reason, "probe-error-PermissionError")
        _codex_signed(self.home)
        got = self.v(CODEX, read=boom)
        self.assertFalse(got.selectable)

    def test_unprobed_profiles_are_not_gated(self) -> None:
        for pair in (("claude", "anthropic-code"), ("codex", "interactive"), ("codex", "app-server")):
            self.assertEqual(self.v(pair), gate.CredentialVerdict(True, "not-applicable"))

    def test_verdict_never_contains_credential_content(self) -> None:
        _codex_signed(self.home)
        got = self.v(CODEX)
        self.assertNotIn("SENTINEL", repr(got))
        self.assertTrue(gate.CredentialVerdict(False, "credential-missing").skip_reason.startswith(gate.GATE_NAME))


def _pair(root: Path, *, fallback_pair=CODEX):
    primary = _binding(root, harness="claude", profile="interactive-subscription", fallbacks=(f"{fallback_pair[0]}/{fallback_pair[1]}",))
    fallback = _binding(root, harness=fallback_pair[0], profile=fallback_pair[1], fallbacks=(f"{fallback_pair[0]}/{fallback_pair[1]}",))
    return primary, fallback


class SelectViableRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.state = self.root / "state"
        self.state.mkdir()
        self.now = rc._utc_now()

    def select(self, candidates):
        return rc._select_viable_runtime("recovery", candidates, {}, self.now, state_root=self.state)

    def test_unsigned_fallback_is_not_selected_and_reason_names_the_gate(self) -> None:
        primary, fallback = _pair(self.root)
        # primary held so only the fallback could be chosen
        chosen, skipped = rc._select_viable_runtime(
            "recovery", [primary, fallback], {rc._binding_runtime_ref(primary): {}}, self.now, state_root=self.state
        )
        self.assertIsNone(chosen)
        reasons = {row["runtime"]: row["reason"] for row in skipped}
        self.assertEqual(reasons["codex/interactive-chatgpt"], "fallback-credential-gate:credential-missing")

    def test_signed_fallback_is_selectable(self) -> None:
        primary, fallback = _pair(self.root)
        _codex_signed(self.root)
        chosen, _ = rc._select_viable_runtime(
            "recovery", [primary, fallback], {rc._binding_runtime_ref(primary): {}}, self.now, state_root=self.state
        )
        self.assertIs(chosen, fallback)

    def test_loose_mode_fallback_is_unselectable(self) -> None:
        primary, fallback = _pair(self.root)
        _codex_signed(self.root, 0o644)
        chosen, skipped = rc._select_viable_runtime(
            "recovery", [primary, fallback], {rc._binding_runtime_ref(primary): {}}, self.now, state_root=self.state
        )
        self.assertIsNone(chosen)
        self.assertIn("credential-mode-too-open", skipped[-1]["reason"])

    def test_probe_error_makes_fallback_unselectable(self) -> None:
        primary, fallback = _pair(self.root)
        _codex_signed(self.root)
        with mock.patch.object(gate, "binding_verdict", side_effect=RuntimeError("probe blew up")):
            chosen, skipped = rc._select_viable_runtime(
                "recovery", [primary, fallback], {rc._binding_runtime_ref(primary): {}}, self.now, state_root=self.state
            )
        self.assertIsNone(chosen)
        self.assertIn("probe-error", skipped[-1]["reason"])

    def test_primary_is_still_selected_when_its_credential_is_absent(self) -> None:
        """Deliberate: a fresh seat's primary must start (its first /login happens in the live pane)."""
        primary, fallback = _pair(self.root)
        self.assertFalse((self.root / ".claude/.credentials.json").exists())
        chosen, _ = self.select([primary, fallback])
        self.assertIs(chosen, primary)

    def test_fallback_subset_call_shape_is_still_gated(self) -> None:
        """Eligibility callers pass ONLY the fallbacks; the declared-fallback test must not depend on index."""
        _primary, fallback = _pair(self.root)
        chosen, skipped = self.select([fallback])
        self.assertIsNone(chosen)
        self.assertEqual(skipped[0]["reason"], "fallback-credential-gate:credential-missing")


class EnsureViableRuntimeTests(unittest.TestCase):
    def test_consume_plane_skips_unsigned_fallback_with_gate_cause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, fallback = _pair(root)
            started: list[str] = []

            def factory(binding):
                started.append(rc._binding_runtime_ref(binding))
                raise AssertionError("adapter must not be built for a gated fallback")

            with self.assertRaises(rc.RuntimeViabilityExhausted) as caught:
                rc.ensure_viable_runtime(
                    [fallback], adapter_factory=factory, state_root=root / "state",
                )
            self.assertEqual(started, [])
            recorded = rc.initial_viability_state("recovery", state_root=root / "state")
            self.assertIn("fallback-credential-gate:credential-missing", json.dumps(recorded, default=str))

    def test_consume_plane_still_attempts_the_primary_when_a_fallback_is_unsigned(self) -> None:
        """T-7654 reviewer item 2: the primary exemption holds on the ensure_viable_runtime side."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, fallback = _pair(root)
            built: list[str] = []

            def factory(binding):
                built.append(rc._binding_runtime_ref(binding))
                raise RuntimeError("stop after the adapter is requested")

            try:
                rc.ensure_viable_runtime([primary, fallback], adapter_factory=factory, state_root=root / "state")
            except Exception:  # noqa: BLE001 -- only the attempt order matters here
                pass
            self.assertEqual(built[:1], [rc._binding_runtime_ref(primary)])
            self.assertNotIn(rc._binding_runtime_ref(fallback), built)


class ControllerMainOperatorWaitTests(unittest.TestCase):
    """T-7654 reviewer BLOCKER: held primary + unsigned fallback must sleep, not exit 1."""

    def _run(self, case: str):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st = root / "state"
            st.mkdir()
            primary, fallback = _pair(root)
            holds: dict = {}
            if case == "held":
                holds = {rc._binding_runtime_ref(primary): {"by": "operator"}}
            else:
                rc.record_last_attempt("recovery", primary, outcome="failed", failure_class=case, state_root=st)
            sleeps: list[float] = []
            err = io.StringIO()

            def no_start(binding):
                raise AssertionError("started " + rc._binding_runtime_ref(binding))

            with contextlib.redirect_stderr(err), mock.patch.object(rc, "load_holds", return_value=holds):
                rc_code = rc.controller_main(
                    "recovery", candidates=[primary, fallback], state_root=st, sleep=sleeps.append,
                    start_runtime_fn=no_start, max_reselect_cycles=1,
                )
                health = rc.dbus_health_properties("recovery", candidates=[primary, fallback], state_root=st)
            return rc_code, sleeps, err.getvalue(), health

    def test_all_three_primary_states_sleep_in_process_and_name_the_gate(self) -> None:
        for case in ("runtime_blocked", "authentication_loss", "held"):
            with self.subTest(case=case):
                code, sleeps, err, _health = self._run(case)
                self.assertEqual(sleeps, [rc.ALL_HELD_RECHECK_SECONDS])
                self.assertIn("fallback-credential-gate", err)
                self.assertIn("WARN all candidates", err)
                self.assertNotEqual(_health["ViabilityStatus"], "exhausted")


if __name__ == "__main__":
    unittest.main()
