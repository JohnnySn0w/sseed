"""T-5791 r1 REBOUND coverage: Claude authentication-loss classification,
mid-session corroboration, controller recording, consume skip, post-start
raise, and the clear-cooldown rollback. No real tmux; every pane is a string."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import harness_state as hs  # noqa: E402
from tools import runtime_controller as rc  # noqa: E402
from tools.harness_adapter.claude import (  # noqa: E402
    AUTH_LOSS_ACTIVE_REGION_LINES,
    classify_claude_authentication_loss,
)
from tools.test_runtime_controller import _stateless_binding  # noqa: E402

BANNER = "● Please run /login · API Error: 401 Invalid authentication credentials"
PROMPT_CHROME = "─" * 40 + "\n❯ \n" + "─" * 40 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


def _pane(*banners: str) -> str:
    body = "".join(f"> wake {i}\n{b}\n" for i, b in enumerate(banners))
    return "earlier transcript line\n" + body + PROMPT_CHROME


class ClassifierTests(unittest.TestCase):
    def test_real_banner_classifies_as_http_401_with_count(self) -> None:
        self.assertEqual(classify_claude_authentication_loss(_pane(BANNER)), ("http-401", 1))
        self.assertEqual(classify_claude_authentication_loss(_pane(BANNER, BANNER)), ("http-401", 2))

    def test_login_required_banner_variants(self) -> None:
        for line in ("Please run /login", "Not logged in - Please run /login", "OAuth token revoked · Please run /login"):
            with self.subTest(line=line):
                self.assertEqual(classify_claude_authentication_loss(_pane(f"  ⎿  {line}"))[0], "login-required")

    def test_account_disabled_banner(self) -> None:
        got = classify_claude_authentication_loss(_pane("  ⎿  API Error: 400 This organization has been disabled."))
        self.assertEqual(got[0], "account-disabled")

    def test_reviewer_false_positives_do_not_match(self) -> None:
        for text in (
            "discussing: the docs say 'Please run /login' when expired",
            "Error 401 invalid authentication in test output",
            "the account was disabled by admin\n organization settings",
            "● The SOP says to run /login when the pane shows a 401",
            "  `API Error: 401 Invalid authentication credentials` is the banner to look for",
        ):
            with self.subTest(text=text):
                self.assertIsNone(classify_claude_authentication_loss(text + "\n" + PROMPT_CHROME))

    def test_cat_output_without_claude_glyph_never_matches(self) -> None:
        """T-5803: a file printed twice by a tool (bare, '>' or '│' prefixed)
        must not classify, so it can never reach count=2."""
        for prefix in ("", "> ", "│ ", "  │ ", ">> "):
            for banner in ("Please run /login", "API Error: 401 Invalid authentication credentials"):
                with self.subTest(prefix=prefix, banner=banner):
                    cat = f"● Bash(cat notes.txt)\n{prefix}{banner}\n{prefix}{banner}\n"
                    self.assertIsNone(classify_claude_authentication_loss(cat + PROMPT_CHROME))

    def test_banner_in_scrollback_outside_active_region_is_ignored(self) -> None:
        scrolled = _pane(BANNER).replace(PROMPT_CHROME, "") + "".join(
            f"● later work line {i}\n" for i in range(AUTH_LOSS_ACTIVE_REGION_LINES)
        ) + PROMPT_CHROME
        self.assertIsNone(classify_claude_authentication_loss(scrolled))


# T-7455: fresh-boot no-credential pane (live Mason capture, 2026-12-01).
TIMEOUT_BANNER = "● Login reached its time limit · Please run /login"
STATUS_LINE = "           Not logged in · Run /login · ✔ Update installed · Restart to update"
FRAME = "─" * 60
COMPOSER = f"{FRAME}\n❯ \n{FRAME}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
HEADER = (
    " ▐▛███▜▌   Claude Code v2.1.200\n"
    "▝▜█████▛▘  Opus 5 · Claude Max\n"
    "  ▘▘ ▝▝    /home/agent_sub1\n\n"
)
NORMAL_FOOTER = f"{FRAME}\n❯ \n{FRAME}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


SPINNER = "✻ Brewed for 0s · done 20:21"
LIVE_FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "claude_panes"
                / "claude_no_credential_mason_live_2026-12-02.txt")


def _mason_pane(transcript: str = "", status: str = STATUS_LINE, above: str = SPINNER) -> str:
    body = HEADER + "> wake: you have mail\n" + transcript
    if status:
        body += (above + "\n" if above else "") + status + "\n"
    return body + COMPOSER


class FreshBootNoCredentialTests(unittest.TestCase):
    def test_live_mason_capture_classifies(self) -> None:
        # T-7455: raw `tmux capture-pane -p` of Mason (empty credential), 2026-12-02;
        # origin/main returns None for it.
        pane = LIVE_FIXTURE.read_text(encoding="utf-8")
        self.assertEqual(classify_claude_authentication_loss(pane), ("login-required", 2))

    def test_live_fixture_status_line_alone_classifies(self) -> None:
        pane = LIVE_FIXTURE.read_text(encoding="utf-8").replace(
            "\u25cf Login reached its time limit \u00b7 Please run /login", "")
        self.assertEqual(classify_claude_authentication_loss(pane), ("not-logged-in-statusline", 1))

    def test_live_mason_pane_classifies(self) -> None:
        got = classify_claude_authentication_loss(_mason_pane(TIMEOUT_BANNER + "\n\n"))
        self.assertEqual(got, ("login-required", 2))  # banner + status line

    def test_login_timeout_banner_alone(self) -> None:
        got = classify_claude_authentication_loss(_mason_pane(TIMEOUT_BANNER + "\n", status=""))
        self.assertEqual(got, ("login-required", 1))

    def test_status_line_alone_in_live_layout(self) -> None:
        self.assertEqual(classify_claude_authentication_loss(_mason_pane()), ("not-logged-in-statusline", 1))

    def test_static_status_line_count_does_not_grow(self) -> None:
        a = classify_claude_authentication_loss(_mason_pane())
        b = classify_claude_authentication_loss(_mason_pane())
        self.assertEqual(a[1], b[1])

    def test_enumerated_banner_does_not_widen_to_free_prefix(self) -> None:
        for line in (
            "\u25cf Note \u00b7 Please run /login",
            "\u25cf I checked the mason pane and it is not logged in \u00b7 Please run /login",
            "\u25cf 1. Login reached its time limit \u00b7 Please run /login",
            "  \u23bf  " + TIMEOUT_BANNER,
            "  \u23bf  +" + TIMEOUT_BANNER,
            "  \u23bf  TIMEOUT_BANNER = " + TIMEOUT_BANNER,
            "  \u23bf  \u25cf Not logged in \u00b7 Please run /login",
            "\u25cf Please see: Login reached its time limit \u00b7 Please run /login",
        ):
            with self.subTest(line=line):
                self.assertIsNone(classify_claude_authentication_loss(HEADER + line + "\n" + NORMAL_FOOTER))

    def test_prose_quotes_never_match(self) -> None:
        for text in ("\u25cf The pane said Not logged in \u00b7 Run /login so I checked the credential",):
            with self.subTest(text=text):
                self.assertIsNone(classify_claude_authentication_loss(HEADER + text + "\n" + NORMAL_FOOTER))
        self.assertIsNone(classify_claude_authentication_loss(HEADER + "  Not logged in \u00b7 Run /login\n"))

    def test_banner_forms_with_non_glyph_prefix_never_match(self) -> None:
        for line in (TIMEOUT_BANNER[2:], "> " + TIMEOUT_BANNER, "\u2502 " + TIMEOUT_BANNER, "> " + STATUS_LINE.strip(),
                     "\u2502 " + STATUS_LINE.strip(), STATUS_LINE.strip()):
            with self.subTest(line=line):
                pane = HEADER + f"\u25cf Bash(cat notes.txt)\n{line}\n{line}\n" + NORMAL_FOOTER
                self.assertIsNone(classify_claude_authentication_loss(pane))

    def test_status_text_mid_scrollback_with_normal_footer_below(self) -> None:
        pane = (
            HEADER + "\u25cf Bash(cat log)\n" + STATUS_LINE + "\n" + "".join(f"\u25cf work {i}\n" for i in range(3))
            + NORMAL_FOOTER
        )
        self.assertIsNone(classify_claude_authentication_loss(pane))
        scrolled = (HEADER + SPINNER + "\n" + STATUS_LINE + "\n" + COMPOSER
                    + "".join(f"\u25cf more {i}\n" for i in range(AUTH_LOSS_ACTIVE_REGION_LINES)) + NORMAL_FOOTER)
        self.assertIsNone(classify_claude_authentication_loss(scrolled))

    def test_status_line_quotes_directly_above_composer_never_match(self) -> None:
        q = "Not logged in \u00b7 Run /login"
        cases = {
            "four-space code block ending a message": f"\u25cf Run this:\n\n    {q}\n",
            "verbatim 11-space quote": f"\u25cf Quoting the pane:\n           {q}\n",
            "nested-bullet continuation": f"\u25cf Notes:\n  - status shows\n    {q}\n",
            "two-line tool output": f"\u25cf Bash(echo)\n  \u23bf  header line\n     {q}\n",
            "box prefix": f"\u2502 {q}\n",
            "gt prefix": f"> {q}\n",
            "blank above, no spinner": f"\u25cf Done.\n\n           {q}\n",
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                self.assertIsNone(classify_claude_authentication_loss(HEADER + body + NORMAL_FOOTER))

    def test_status_line_needs_real_footer_and_frame(self) -> None:
        base = HEADER + SPINNER + "\n" + STATUS_LINE + "\n"
        self.assertIsNone(classify_claude_authentication_loss(base))  # no frame at all
        self.assertIsNone(classify_claude_authentication_loss(  # no footer row
            base + f"{FRAME}\n\u276f \n{FRAME}\n"))
        self.assertIsNone(classify_claude_authentication_loss(  # something after the footer
            base + COMPOSER + "\u25cf later\n"))
        self.assertIsNone(classify_claude_authentication_loss(  # frame is a cat'd capture, real footer absent
            base + f"     {FRAME}\n     \u276f \n     {FRAME}\n     \u23f5\u23f5 x\n"))

    def test_captured_pane_quoted_in_tool_output_does_not_match(self) -> None:
        # banner row dropped: a glyph-led banner line is by design a banner wherever it sits;
        # this pins that the quoted status line + frame alone (tool-output indent) never match.
        lines = [ln for ln in LIVE_FIXTURE.read_text(encoding="utf-8").splitlines() if "Login reached" not in ln]
        quoted = "\n".join("     " + ln for ln in lines)
        pane = HEADER + "\u25cf Bash(cat fixture)\n  \u23bf  " + quoted.lstrip() + "\n" + NORMAL_FOOTER
        self.assertIsNone(classify_claude_authentication_loss(pane))


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def now(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


class BlockUntilTmuxDeathAuthLossTests(unittest.TestCase):
    def _run(self, panes: Callable[[int], str], *, polls: int = 6) -> tuple[Any, list[Any]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude = _stateless_binding(root, harness="claude", profile="anthropic-code", mid_session_cap_swap=True)
            codex = _stateless_binding(root, harness="codex", profile="interactive-chatgpt")
            clock = _Clock(datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc))
            state = {"alive": True, "polls": 0, "captures": 0}
            terminated: list[Any] = []

            def alive() -> bool:
                state["polls"] += 1
                return state["alive"] and state["polls"] <= polls

            def capture() -> str:
                state["captures"] += 1
                return panes(state["captures"])

            def terminate(binding, **_kw) -> None:
                terminated.append(binding)
                state["alive"] = False

            result = rc.block_until_tmux_death(
                claude, alive_check=alive, sleep=clock.sleep, poll_interval_seconds=5.0,
                capture_pane_fn=capture, cap_check_interval_seconds=0.0, now=clock.now,
                state_root=root, candidates=[claude, codex], holds={}, terminate_runtime_fn=terminate,
            )
            return result, terminated

    def test_static_banner_pane_never_escalates(self) -> None:
        result, terminated = self._run(lambda _n: _pane(BANNER))
        self.assertIsNone(result)
        self.assertEqual(terminated, [])

    def test_quoted_discussion_never_escalates(self) -> None:
        talk = "● the docs say 'Please run /login' when expired\n● Error 401 invalid authentication in test output\n"
        result, terminated = self._run(lambda n: talk * n + PROMPT_CHROME)
        self.assertIsNone(result)
        self.assertEqual(terminated, [])

    def test_fresh_second_failure_swaps_with_outcome(self) -> None:
        result, terminated = self._run(lambda n: _pane(*([BANNER] * min(n, 2))))
        self.assertIsInstance(result, rc.AuthenticationLossSwapOutcome)
        self.assertEqual(result.pattern_id, "http-401")
        self.assertEqual(len(terminated), 1)


class ControllerRecordingTests(unittest.TestCase):
    def test_controller_main_records_untimed_marker_and_notifies_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude = _stateless_binding(root, harness="claude", profile="anthropic-code")

            def start(binding):
                return rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, False), rc.RuntimeHandle(
                    binding.launch, binding.controller.tmux, None, rc._utc_now()
                )

            with mock.patch.object(rc, "_notify_runtime_swap") as notify:
                code = rc.controller_main(
                    claude.persona, candidates=[claude], state_root=root, sleep=lambda _s: None,
                    start_runtime_fn=start,
                    block_until_death_fn=lambda _b: rc.AuthenticationLossSwapOutcome(pattern_id="http-401"),
                )
            self.assertEqual(code, 0)
            attempt = rc.load_last_attempt(claude.persona, "claude--anthropic-code", state_root=root)
            self.assertEqual((attempt["outcome"], attempt["failure_class"]), ("failed", "authentication_loss"))
            self.assertIsNone(attempt["cooldown_until"])
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[1:3], ("claude/anthropic-code", "authentication-loss-swap"))
            self.assertEqual(
                rc._controller_cooldown_skip(claude, state_root=root, now=rc._utc_now() + timedelta(days=400)),
                ("controller-authentication-loss", None),
            )

    def test_post_start_authentication_loss_raises_classified_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binding = _stateless_binding(Path(tmp), harness="claude", profile="anthropic-code")
            assessment = rc.PostStartAssessment(
                schema="pantheon-harness-post-start-assessment/v1", harness="claude",
                profile="anthropic-code", status="authentication-loss",
                cause="claude-authentication-loss", pattern_id="http-401",
                baseline_sha256="0" * 64, capture_count=2, changed_capture_indices=(1, 2),
            )
            with self.assertRaises(rc.RuntimeOperationalFailure) as caught:
                rc._raise_for_post_start_assessment(
                    binding, rc.RuntimeStart(rc.TMUX_RUNTIME_SCOPE_UNIT, True), assessment,
                )
            self.assertEqual(caught.exception.failure_class, "authentication-loss")
            self.assertEqual(rc._classify_death(caught.exception), "authentication_loss")


class RollbackTests(unittest.TestCase):
    def test_clear_cooldown_restores_claude_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hs_root = Path(tmp)
            personas = hs_root / "personas"
            claude = _stateless_binding(personas, harness="claude", profile="anthropic-code")
            codex = _stateless_binding(personas, harness="codex", profile="interactive-chatgpt")
            now = rc._utc_now()
            rc.record_last_attempt(
                "orchestrator", claude, outcome="failed", failure_class="authentication_loss",
                state_root=personas, now=now,
            )
            blocked, _ = rc._select_viable_runtime("orchestrator", [claude, codex], {}, now, state_root=personas)
            self.assertIs(blocked, codex)

            doc, had = hs.clear_cooldown(
                "orchestrator", "claude/anthropic-code", operator="recovery", now_ts=rc._iso(now), root=hs_root,
            )
            self.assertTrue(had)
            self.assertIsNone(doc["failure_class"])
            hs.write_last_attempt("orchestrator", "claude/anthropic-code", doc, root=hs_root)

            restored, skipped = rc._select_viable_runtime("orchestrator", [claude, codex], {}, now, state_root=personas)
            self.assertIs(restored, claude)
            self.assertEqual(skipped, [])


if __name__ == "__main__":
    unittest.main()
