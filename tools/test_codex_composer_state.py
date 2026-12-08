"""T-5806: codex composer-state detector + the two caller gates that require EMPTY.

Fixture-only: no live tmux pane is ever captured (subprocess.run is patched where a
caller would capture)."""
from __future__ import annotations

import inspect
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness_idle as hi  # noqa: E402
import mailbox_wake as mw  # noqa: E402
import codex_composer as cc  # noqa: E402
import submit_verify as sv  # noqa: E402
import inbox_consumer as ic  # noqa: E402

PANES = Path(__file__).resolve().parent / "fixtures" / "codex_panes"
ESC = "\x1b"
GLYPH = f"{ESC}[0;1m›{ESC}[0m"
DIM = lambda s: f"{ESC}[2m{s}{ESC}[0m"  # noqa: E731
FOOTER = (f"  {ESC}[38;2;246;226;183mgpt-5.6-sol high{ESC}[2m{ESC}[39m · "
          f"{ESC}[0m{ESC}[38;2;171;223;167m~/pantheon-config{ESC}[39m")
RULE = f"{ESC}[2m─ Worked for 4m 03s " + "─" * 60 + f"{ESC}[0m"
ALL_FIXTURES = sorted(p.name for p in PANES.iterdir() if p.suffix == ".txt")


def read(name: str) -> str:
    return (PANES / name).read_text(encoding="utf-8")


def pane(*composer_lines: str) -> str:
    return "\n".join(["  - did a thing", "", RULE, "", "", *composer_lines, "", FOOTER, ""])


def consultant(stem: str) -> Path | None:
    """Consultant's escaped captures land as tools/fixtures/codex_panes/<stem>*.txt."""
    hits = sorted(PANES.glob(f"{stem}*.txt"))
    return hits[0] if hits else None


class DetectorFixtureTest(unittest.TestCase):
    def test_watchman_idle_escaped_is_empty(self):
        # composer line is: bold glyph, one space, a single DIM span (the placeholder)
        self.assertEqual(cc.codex_composer_state(read("watchman_idle_escaped_2026-10-15.txt")),
                         cc.COMPOSER_EMPTY)

    def test_specialist_stuck_is_unknown_because_plain(self):
        # C1: specialist_stuck_tgdm is a PLAIN capture (no ESC bytes). With no wording
        # fallback (placeholder wording rotates across codex versions), a capture that
        # cannot show dim vs normal is UNKNOWN, never EMPTY. The DRAFT proof comes from
        # Consultant's escaped fixtures below.
        text = read("specialist_stuck_tgdm_2026-10-14.txt")
        self.assertNotIn(ESC, text)
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_plain_idle_capture_is_unknown_not_wording_matched(self):
        # same wording as the escaped placeholder, but plain: indistinguishable from a draft
        self.assertEqual(cc.codex_composer_state(read("watchman_idle_2026-10-15.txt")),
                         cc.COMPOSER_UNKNOWN)

    def test_every_plain_fixture_is_never_empty(self):
        for name in ALL_FIXTURES:
            text = read(name)
            if ESC in text:
                continue
            with self.subTest(name):
                self.assertNotEqual(cc.codex_composer_state(text), cc.COMPOSER_EMPTY)

    def test_non_str_and_blank_are_unknown(self):
        for bad in (None, "", "   \n"):
            self.assertEqual(cc.codex_composer_state(bad), cc.COMPOSER_UNKNOWN)


class DetectorSyntheticTest(unittest.TestCase):
    def test_dim_placeholder_is_empty(self):
        self.assertEqual(cc.codex_composer_state(pane(f"{GLYPH} {DIM('Write tests for @filename')}")),
                         cc.COMPOSER_EMPTY)

    def test_bare_glyph_is_empty(self):
        self.assertEqual(cc.codex_composer_state(pane(GLYPH)), cc.COMPOSER_EMPTY)

    def test_normal_text_is_draft(self):
        self.assertEqual(cc.codex_composer_state(pane(f"{GLYPH} half typed")), cc.COMPOSER_DRAFT)

    def test_draft_equal_to_placeholder_wording_is_draft(self):
        self.assertEqual(cc.codex_composer_state(pane(f"{GLYPH} Run /review on my current changes")),
                         cc.COMPOSER_DRAFT)

    def test_dim_then_normal_is_draft(self):
        self.assertEqual(cc.codex_composer_state(pane(f"{GLYPH} {DIM('Run /review')} and more")),
                         cc.COMPOSER_DRAFT)

    def test_sgr_22_and_0_end_dim(self):
        for end in (f"{ESC}[22m", f"{ESC}[0m", f"{ESC}[m"):
            line = f"{GLYPH} {ESC}[2mghost{end}typed"
            with self.subTest(end=end):
                self.assertEqual(cc.codex_composer_state(pane(line)), cc.COMPOSER_DRAFT)

    def test_colour_param_two_is_not_dim(self):
        # 38;2;r;g;b carries a literal "2" that is a colour mode, not SGR faint
        line = f"{GLYPH} {ESC}[38;2;1;2;3mtyped{ESC}[0m"
        self.assertEqual(cc.codex_composer_state(pane(line)), cc.COMPOSER_DRAFT)

    def test_dim_inside_combined_params_is_dim(self):
        line = f"{GLYPH} {ESC}[1;2mghost{ESC}[0m"
        self.assertEqual(cc.codex_composer_state(pane(line)), cc.COMPOSER_EMPTY)

    def test_multiline_draft(self):
        self.assertEqual(cc.codex_composer_state(
            pane(f"{GLYPH} first line", "  second line", "  third line")), cc.COMPOSER_DRAFT)

    def test_draft_only_on_continuation_line(self):
        self.assertEqual(cc.codex_composer_state(
            pane(f"{GLYPH} {DIM('ghost')}", "  typed on line two")), cc.COMPOSER_DRAFT)

    def test_dim_continuation_is_still_empty(self):
        self.assertEqual(cc.codex_composer_state(
            pane(f"{GLYPH} {DIM('ghost')}", f"  {DIM('more ghost')}")), cc.COMPOSER_EMPTY)

    def test_no_glyph_is_unknown(self):
        self.assertEqual(cc.codex_composer_state(f"{RULE}\n{FOOTER}\n"), cc.COMPOSER_UNKNOWN)

    def test_oversized_region_is_unknown(self):
        lines = [f"{GLYPH} x"] + [f"  line {i}" for i in range(60)]
        self.assertEqual(cc.codex_composer_state(pane(*lines)), cc.COMPOSER_UNKNOWN)

    def test_last_glyph_line_is_the_composer(self):
        # an echoed user message above the live composer must not make it a draft
        text = "\n".join([f"{GLYPH} an earlier submitted message", "", "  reply", "",
                          f"{GLYPH} {DIM('ghost')}", "", FOOTER, ""])
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_EMPTY)

    def test_duplicate_render_below_footer_is_unknown(self):
        # the footer is no longer the last line: structure unexpected, fail closed
        text = "\n".join([f"{GLYPH} {DIM('ghost')}", "", FOOTER, "\u203a cut off copy of a notice", ""])
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_exception_is_unknown(self):
        with mock.patch.object(cc, "_text_runs", side_effect=RuntimeError("x")):
            self.assertEqual(cc.codex_composer_state(pane(GLYPH)), cc.COMPOSER_UNKNOWN)


class ExtendedColourSgrTest(unittest.TestCase):
    """T-5806 rebound: the value params of 38/48/58 (5;n and 2;r;g;b) and their colon
    forms are colour data, never SGR attributes. A "2" in there is not faint, and a 0 or
    22 in there is not a reset. Text styled only with colour is normal intensity: DRAFT."""

    def state(self, sgr, text="hello"):
        return cc.codex_composer_state(pane(f"{GLYPH} {ESC}[{sgr}m{text}{ESC}[0m"))

    def test_256_colour_value_never_sets_or_clears_dim(self):
        for intro in ("38", "48", "58"):
            for n in (0, 1, 2, 4, 22, 255):
                with self.subTest(intro=intro, n=n):
                    self.assertEqual(self.state(f"{intro};5;{n}"), cc.COMPOSER_DRAFT)

    def test_truecolour_each_component_never_sets_or_clears_dim(self):
        for intro in ("38", "48", "58"):
            for pos in range(3):
                for v in (0, 1, 2, 22):
                    rgb = [10, 20, 30]
                    rgb[pos] = v
                    with self.subTest(intro=intro, rgb=rgb):
                        self.assertEqual(self.state(f"{intro};2;{rgb[0]};{rgb[1]};{rgb[2]}"),
                                         cc.COMPOSER_DRAFT)

    def test_colon_forms_are_one_token(self):
        for sgr in ("38:5:2", "48:5:2", "38:5:22", "38:2::1:2:3", "38:2::2:2:2",
                    "38:2:1:2:3", "38:2:2:2:2", "58:2::0:0:2", "48:2:0:0:2"):
            with self.subTest(sgr=sgr):
                self.assertEqual(self.state(sgr), cc.COMPOSER_DRAFT)

    def test_colour_does_not_clear_a_real_dim(self):
        # genuinely dim (2 before the colour) stays dim whatever the colour values are
        for sgr in ("2;38;5;2", "2;38;5;0", "0;2;38;5;2", "2;38;5;4", "2;38;2;1;2;22",
                    "2;48;5;22", "38;5;2;2", "38;2;1;2;3;2", "2;38:5:2", "2;38:2::1:2:3"):
            with self.subTest(sgr=sgr):
                self.assertEqual(self.state(sgr), cc.COMPOSER_EMPTY)

    def test_colour_after_a_clear_is_still_a_draft(self):
        for sgr in ("2;22;38;5;2", "2;0;38;5;2", "2;38;5;2;22"):
            with self.subTest(sgr=sgr):
                self.assertEqual(self.state(sgr), cc.COMPOSER_DRAFT)

    def test_dim_placeholder_then_22_then_text_is_draft(self):
        line = f"{GLYPH} {ESC}[2mghost{ESC}[22mtyped{ESC}[0m"
        self.assertEqual(cc.codex_composer_state(pane(line)), cc.COMPOSER_DRAFT)

    def test_malformed_or_truncated_extended_colour_is_unknown(self):
        for sgr in ("38", "38;5", "38;5;", "38;2", "38;2;1", "38;2;1;2", "38;2;1;2;",
                    "48;5", "58;2;1;2", "2;38;5", "38;7;1", "38;9", "38;5;999",
                    "38;2;1;2;300", "38;5;?", "?2", "2;<", "38:5", "38:5:", "38:2:1:2", "38:2:1:2:3:4:5",
                    "38:7:1", "38:9", "38;5:2", "38;2:1:2:3", "38:5:2:3"):
            with self.subTest(sgr=sgr):
                self.assertEqual(self.state(sgr), cc.COMPOSER_UNKNOWN)

    def test_malformed_colour_on_a_continuation_line_is_unknown(self):
        self.assertEqual(cc.codex_composer_state(
            pane(f"{GLYPH} {DIM('ghost')}", f"  {ESC}[38;5mtyped{ESC}[0m")), cc.COMPOSER_UNKNOWN)

    def test_random_colour_codes_with_plain_text_never_read_empty(self):
        import random
        rng = random.Random(5806)
        for _ in range(3000):
            parts = []
            for _k in range(rng.randint(1, 3)):
                kind = rng.choice(("fg256", "bg256", "ul256", "fgrgb", "bgrgb", "fgc", "bgc", "basic"))
                n = lambda: rng.choice((0, 1, 2, 22, rng.randint(0, 255)))  # noqa: E731
                parts.append({
                    "fg256": lambda: f"38;5;{n()}", "bg256": lambda: f"48;5;{n()}",
                    "ul256": lambda: f"58;5;{n()}",
                    "fgrgb": lambda: f"38;2;{n()};{n()};{n()}",
                    "bgrgb": lambda: f"48;2;{n()};{n()};{n()}",
                    "fgc": lambda: f"38:2::{n()}:{n()}:{n()}" if rng.random() < .5 else f"38:5:{n()}",
                    "bgc": lambda: f"48:2:{n()}:{n()}:{n()}",
                    "basic": lambda: str(rng.choice((1, 3, 4, 30, 31, 32, 36, 90, 97, 40, 42, 47))),
                }[kind]())
            sgr = ";".join(parts)
            with self.subTest(sgr=sgr):
                self.assertNotEqual(self.state(sgr), cc.COMPOSER_EMPTY)


class ExtendedColourExhaustiveSweepTest(unittest.TestCase):
    """T-5806 Recovery re-review addendum: exhaustive sweeps, 58 handled like 38/48,
    malformed colour is UNKNOWN, a genuine dim next to a colour stays dim."""

    def state(self, sgr, text="draft"):
        return cc.codex_composer_state(pane(f"{GLYPH} {ESC}[{sgr}m{text}{ESC}[0m"))

    def test_every_256_colour_index_in_every_form_is_never_empty(self):
        for n in range(256):
            for sgr in (f"38;5;{n}", f"48;5;{n}", f"58;5;{n}", f"38:5:{n}", f"58:5:{n}",
                        f"48:5:{n}"):
                self.assertEqual(self.state(sgr), cc.COMPOSER_DRAFT, sgr)

    def test_truecolour_components_in_semicolon_and_colon_forms_never_empty(self):
        for intro in ("38", "48", "58"):
            for pos in range(3):
                for v in (0, 1, 2, 22, 255):
                    c = ["7", "8", "9"]
                    c[pos] = str(v)
                    forms = (f"{intro};2;" + ";".join(c),
                             f"{intro}:2::" + ":".join(c),    # colourspace slot (empty)
                             f"{intro}:2:0:" + ":".join(c),   # colourspace slot (0)
                             f"{intro}:2:" + ":".join(c))     # no colourspace slot
                    for sgr in forms:
                        self.assertEqual(self.state(sgr), cc.COMPOSER_DRAFT, sgr)

    def test_underline_colour_58_matches_38_and_48(self):
        for tail in ("5;2", "5;22", "2;2;2;2", "2;1;2;22"):
            states = {self.state(f"{i};{tail}") for i in ("38", "48", "58")}
            self.assertEqual(states, {cc.COMPOSER_DRAFT}, tail)

    def test_named_malformed_sequences_are_unknown(self):
        for sgr in ("38;5", "38;2;1;2", "38:2", "38"):
            self.assertEqual(self.state(sgr), cc.COMPOSER_UNKNOWN, sgr)

    def test_genuine_dim_beside_a_colour_is_empty(self):
        self.assertEqual(self.state("2;38;5;4", text="ghost"), cc.COMPOSER_EMPTY)
        self.assertEqual(self.state("38;5;4;2", text="ghost"), cc.COMPOSER_EMPTY)


class RegionBoundaryTest(unittest.TestCase):
    """T-5806 rebound #2: the composer is bounded by the FOOTER (the last non-blank line),
    not by the first blank row; every non-blank char from the final column-0 glyph line to
    the footer must be dim. Unexpected structure is UNKNOWN."""

    def p(self, *rows, footer=FOOTER):
        return "\n".join(["  - did a thing", "", RULE, "", *rows, "", footer, "", ""])

    def test_leading_blank_row_draft_is_a_draft(self):
        for blanks in (1, 2, 3):
            with self.subTest(blanks=blanks):
                text = self.p(GLYPH, *([""] * blanks), "  SECRET HUMAN DRAFT")
                self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_DRAFT)

    def test_leading_blank_row_after_a_dim_placeholder_is_a_draft(self):
        text = self.p(f"{GLYPH} {DIM('ghost')}", "", "  SECRET HUMAN DRAFT")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_DRAFT)

    def test_blank_rows_inside_a_draft_do_not_end_the_scan(self):
        text = self.p(f"{GLYPH} first", "", "  after a blank row", "", "  and another")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_DRAFT)
        text = self.p(f"{GLYPH} {DIM('ghost')}", "", "", "  hidden")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_DRAFT)

    def test_indented_glyph_continuation_does_not_hide_the_draft_above(self):
        for tail in (f"  {GLYPH}", f"  {GLYPH} ", f"  {GLYPH} {DIM('ghost')}", "  \u203a",
                     "  \u203a " + DIM("ghost")):
            with self.subTest(tail=tail):
                text = self.p(f"{GLYPH} SECRET draft", tail)
                self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_DRAFT)

    def test_all_dim_rows_with_blank_rows_between_are_empty(self):
        text = self.p(f"{GLYPH} {DIM('ghost')}", "", f"  {DIM('more ghost')}")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_EMPTY)

    def test_footer_missing_is_unknown(self):
        text = "\n".join(["  - did a thing", "", RULE, "", f"{GLYPH} {DIM('ghost')}", "", ""])
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_footer_not_last_non_blank_line_is_unknown(self):
        text = self.p(f"{GLYPH} {DIM('ghost')}") + "\n  something drawn below the footer\n"
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_column_zero_transcript_line_inside_the_region_is_unknown(self):
        text = self.p(f"{GLYPH} {DIM('ghost')}", "\u2022 a transcript line inside")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_non_path_footer_shape_is_unknown(self):
        # a last line that is not "model effort \u00b7 <path>" is not taken for the footer
        text = self.p(f"{GLYPH} {DIM('ghost')}", footer="  just some text")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_scrollback_with_old_prompts_evaluates_only_the_last_composer(self):
        old = [f"{GLYPH} an older submitted prompt", "", "\u2022 reply", "  more reply", ""]
        empty = "\n".join([*old, f"{GLYPH} {DIM('ghost')}", "", FOOTER, ""])
        draft = "\n".join([*old, f"{GLYPH} typed", "", FOOTER, ""])
        self.assertEqual(cc.codex_composer_state(empty), cc.COMPOSER_EMPTY)
        self.assertEqual(cc.codex_composer_state(draft), cc.COMPOSER_DRAFT)

    def test_no_column_zero_glyph_before_the_footer_is_unknown(self):
        text = self.p(f"  {GLYPH} {DIM('ghost')}")
        self.assertEqual(cc.codex_composer_state(text), cc.COMPOSER_UNKNOWN)

    def test_every_escaped_fixture_has_the_footer_as_its_last_non_blank_line(self):
        checked = 0
        for name in ALL_FIXTURES:
            text = read(name)
            if ESC not in text or "onboarding_trust" in name:
                continue
            nonblank = [ln for ln in cc._ANY_ESC_RE.sub("", text).splitlines() if ln.strip()]
            if len(nonblank) >= 2 and cc._HINT_ROW_RE.match(nonblank[-1]):
                nonblank = nonblank[:-1]  # T-7393: codex 0.172 idle hint row under the footer
            with self.subTest(name):
                # T-7467: a wrapped titled footer ends in a continuation row; judge the block.
                self.assertIsNotNone(cc._footer_block_start(nonblank), nonblank[-1])
            checked += 1
        self.assertGreaterEqual(checked, 5)

    def test_trust_prompt_has_no_footer_and_is_unknown(self):
        path = consultant("codex_onboarding_trust_escaped")
        if path is None:
            self.skipTest("fixture not present")
        self.assertEqual(cc.codex_composer_state(path.read_text(encoding="utf-8")),
                         cc.COMPOSER_UNKNOWN)


# --------------------------------------------------------------- Consultant fixtures (C1)
class ConsultantFixtureTest(unittest.TestCase):
    """Un-skipped by the file landing in tools/fixtures/codex_panes/ (glob <stem>*.txt)."""

    def _need(self, stem):
        path = consultant(stem)
        if path is None:
            self.skipTest(f"fixture {stem}*.txt not yet captured (Consultant)")
        return path.read_text(encoding="utf-8")

    def _check(self, stem, state, deliverable):
        text = self._need(stem)
        self.assertEqual(cc.codex_composer_state(text), state)
        self.assertIs(hi.pane_inject_safe(text, "codex"), deliverable)
        with mock.patch.object(mw.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=text)):
            self.assertIs(mw.unknown_pane_deliverable("codex-session", "codex"), deliverable)

    def test_codex_empty_escaped(self):
        self._check("codex_empty_escaped", cc.COMPOSER_EMPTY, True)

    def test_codex_draft_escaped(self):
        self._check("codex_draft_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_draft_multiline_escaped(self):
        self._check("codex_draft_multiline_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_onboarding_trust_escaped(self):
        # the trust prompt before dismissal: its "\u203a 1. Yes, continue" option line is
        # not an empty composer, and an injected Enter would accept trust
        self._check("codex_onboarding_trust_escaped", cc.COMPOSER_UNKNOWN, False)

    def test_codex_onboarding_trust_plain_is_not_deliverable(self):
        path = consultant("codex_onboarding_trust_plain")
        if path is None:
            self.skipTest("fixture not present")
        text = path.read_text(encoding="utf-8")
        self.assertFalse(hi.pane_inject_safe(text, "codex"))

    def test_real_plain_twins_are_unknown(self):
        for stem in ("codex_empty_plain", "codex_draft_plain", "codex_draft_multiline_plain"):
            path = consultant(stem)
            if path is None:
                continue
            with self.subTest(stem):
                self.assertEqual(cc.codex_composer_state(path.read_text(encoding="utf-8")),
                                 cc.COMPOSER_UNKNOWN)

    def test_real_empty_glyph_sgr_is_1m_and_watchman_is_0_1m(self):
        # the detector must accept both glyph styles (0.147.0 live vs the watchman capture)
        a = read("codex_empty_escaped_2026-11-11.txt") if consultant("codex_empty_escaped") else None
        if a is None:
            self.skipTest("fixture not present")
        self.assertIn(f"{ESC}[1m\u203a{ESC}[0m", a)
        self.assertIn(f"{ESC}[0;1m\u203a{ESC}[0m", read("watchman_idle_escaped_2026-10-15.txt"))
        self.assertEqual(cc.codex_composer_state(a), cc.COMPOSER_EMPTY)

    def test_codex_draft_leading_blank_escaped(self):
        self._check("codex_draft_leading_blank_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_draft_internal_blank_escaped(self):
        self._check("codex_draft_internal_blank_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_draft_paste_glyph_second_escaped(self):
        # a paste whose SECOND line starts with the glyph: a draft, whatever the column
        self._check("codex_draft_paste_glyph_second_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_draft_paste_glyph_first_escaped(self):
        self._check("codex_draft_paste_glyph_first_escaped", cc.COMPOSER_DRAFT, False)

    def test_codex_empty_alt_placeholder_escaped(self):
        # the placeholder wording rotates; same words as the draft below, but DIM
        self._check("codex_empty_alt_placeholder_escaped", cc.COMPOSER_EMPTY, True)

    def test_equal_wording_plain_captures_are_identical_and_unknown(self):
        # PROOF the plain path cannot be trusted: an empty composer and a typed draft
        # with the same words capture to byte-identical plain files.
        a, b = consultant("codex_draft_equals_placeholder_plain"), consultant("codex_empty_alt_placeholder_plain")
        if a is None or b is None:
            self.skipTest("fixtures not present")
        self.assertEqual(a.read_bytes(), b.read_bytes())
        self.assertEqual(cc.codex_composer_state(a.read_text(encoding="utf-8")), cc.COMPOSER_UNKNOWN)
        self.assertFalse(hi.pane_inject_safe(a.read_text(encoding="utf-8"), "codex"))

    def test_codex_draft_equals_placeholder_escaped(self):
        self._check("codex_draft_equals_placeholder_escaped", cc.COMPOSER_DRAFT, False)


# --------------------------------------------------------------- caller gates
class PaneInjectVerdictTest(unittest.TestCase):
    def test_escaped_empty_is_safe(self):
        self.assertEqual(hi.pane_inject_verdict(read("watchman_idle_escaped_2026-10-15.txt"), "codex"),
                         (True, "ok"))

    def test_plain_idle_is_composer_unknown(self):
        self.assertEqual(hi.pane_inject_verdict(read("watchman_idle_2026-10-15.txt"), "codex"),
                         (False, "composer_unknown"))

    def test_specialist_stuck_not_safe(self):
        text = read("specialist_stuck_tgdm_2026-10-14.txt")
        self.assertFalse(hi.pane_inject_safe(text, "codex"))
        self.assertEqual(hi.pane_inject_verdict(text, "codex")[1], "composer_unknown")

    def test_escaped_draft_reason(self):
        self.assertEqual(hi.pane_inject_verdict(pane(f"{GLYPH} half typed"), "codex"),
                         (False, "composer_draft"))

    def test_busy_pane_keeps_its_own_reason(self):
        ok, reason = hi.pane_inject_verdict(read("codex_busy_baseline_2026-10-13.txt"), "codex")
        self.assertFalse(ok)
        self.assertEqual(reason, "not_injectable")

    def test_detector_exception_fails_closed(self):
        with mock.patch.object(hi._sibling("codex_composer"), "codex_composer_state",
                               side_effect=RuntimeError("x")):
            self.assertFalse(hi.pane_inject_safe(read("watchman_idle_escaped_2026-10-15.txt"), "codex"))

    def test_claude_gate_has_no_composer_reason(self):
        self.assertEqual(hi.pane_inject_verdict(None, "claude-code"), (False, "not_injectable"))


class UnknownPaneVerdictTest(unittest.TestCase):
    EMPTY = pane(f"{GLYPH} {DIM('Use /skills to list available skills')}")

    def _verdict(self, text, rc=0, harness="codex"):
        out = mock.Mock(returncode=rc, stdout=text)
        with mock.patch.object(mw.subprocess, "run", return_value=out) as run:
            return mw.unknown_pane_verdict("codex-session", harness), run

    def test_escaped_empty_deliverable_with_exactly_one_capture(self):
        (ok, reason), run = self._verdict(self.EMPTY)
        self.assertEqual((ok, reason), (True, "ok"))
        self.assertEqual(run.call_count, 1)

    def test_draft_defers(self):
        self.assertEqual(self._verdict(pane(f"{GLYPH} half typed"))[0], (False, "composer_draft"))

    def test_plain_capture_defers_unknown(self):
        self.assertEqual(self._verdict(read("watchman_idle_2026-10-15.txt"))[0],
                         (False, "composer_unknown"))

    def test_specialist_stuck_not_deliverable(self):
        text = read("specialist_stuck_tgdm_2026-10-14.txt")
        out = mock.Mock(returncode=0, stdout=text)
        with mock.patch.object(mw.subprocess, "run", return_value=out):
            self.assertFalse(mw.unknown_pane_deliverable("codex-session", "codex"))

    def test_capture_failure_and_non_codex(self):
        self.assertEqual(self._verdict("", rc=1)[0][0], False)
        self.assertEqual(self._verdict(self.EMPTY, harness="claude-code")[0][0], False)

    def test_bool_wrapper_matches_verdict(self):
        out = mock.Mock(returncode=0, stdout=self.EMPTY)
        with mock.patch.object(mw.subprocess, "run", return_value=out):
            self.assertIs(mw.unknown_pane_deliverable("codex-session", "codex"), True)


class LegacyClausesStillSayNoTest(unittest.TestCase):
    """With the detector forced to EMPTY, the pre-T-5806 clauses (modal, dialog, busy)
    must still refuse on their own: the new gate may not mask them."""
    MODAL = ("\n  Update available! 0.136.0 -> 0.146.1\n\n\u203a 1. Update now\n  2. Skip\n"
             "  3. Skip until next version\n\n  Press enter to continue\n")

    def test_update_modal_refused_by_legacy_clause_in_both_callers(self):
        text = UnknownPaneVerdictTest.EMPTY + self.MODAL
        with mock.patch.object(hi._sibling("codex_composer"), "codex_composer_state",
                               return_value=cc.COMPOSER_EMPTY):
            self.assertFalse(hi.pane_inject_safe(text, "codex"))
        out = mock.Mock(returncode=0, stdout=text)
        with mock.patch.object(cc, "codex_composer_state", return_value=cc.COMPOSER_EMPTY), \
                mock.patch.object(mw.subprocess, "run", return_value=out):
            self.assertFalse(mw.unknown_pane_deliverable("codex-session", "codex"))

    def test_busy_footer_refused_by_legacy_clause(self):
        lines = read("watchman_idle_escaped_2026-10-15.txt").rstrip("\n").splitlines()
        busy = "\n".join(lines[:-3] + ["\u25e6 Working (12s \u2022 esc to interrupt)"] + lines[-3:])
        self.assertEqual(cc.codex_composer_state(busy), cc.COMPOSER_EMPTY)  # only busy says no
        self.assertFalse(hi.pane_inject_safe(busy, "codex"))


class ParityTest(unittest.TestCase):
    """The ONE -e capture is stripped before the legacy checks. Over every codex pane
    fixture, the stripped capture must give ready_for_submission and both modal checks
    the same verdicts as today's plain capture."""

    def test_stripped_equals_plain_for_every_fixture(self):
        from codex_modal import is_codex_model_migration_modal, is_codex_update_modal
        # an escaped twin of each plain fixture: SGR wrapped around words, so the
        # equivalence is real work for _ESCAPE_RE rather than a no-op
        for name in ALL_FIXTURES:
            plain = read(name)
            twins = {name: plain}
            if ESC not in plain:
                twins[name + " [sgr-wrapped]"] = "\n".join(
                    f"{ESC}[38;5;6m{ln}{ESC}[39m" if ln.strip() else ln for ln in plain.split("\n"))
            for label, raw in twins.items():
                stripped = ic._ESCAPE_RE.sub("", raw)
                with self.subTest(label):
                    # escaped fixtures: compare against their own stripped text (the plain
                    # twin of an escaped capture IS its stripped form)
                    base = stripped if ESC in plain else plain
                    for fn in (sv.ready_for_submission, is_codex_update_modal,
                               is_codex_model_migration_modal):
                        self.assertEqual(fn(stripped), fn(base), fn.__name__)

    def test_parity_helper_in_mailbox_wake_strips_with_inbox_consumer_regex(self):
        self.assertIn("_ESCAPE_RE", inspect.getsource(mw.unknown_pane_verdict))


# --------------------------------------------------------------- capture flags
class CaptureFlagTest(unittest.TestCase):
    def _flags(self, call):
        argv = call.args[0]
        return " ".join(argv) if isinstance(argv, (list, tuple)) else str(argv)

    def test_keep_going_capture_passes_e(self):
        import keep_going as kg
        with mock.patch.object(kg.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="x")) as run:
            kg.capture_pane("s:0", __import__("getpass").getuser())
        self.assertIn("-p -e", self._flags(run.call_args))

    def test_activity_monitor_capture_escapes_true_passes_e(self):
        import activity_monitor as am
        with mock.patch.object(am.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="x")) as run:
            am.capture_pane("s:0", "nobody", escapes=True)
        self.assertIn("-p -e", self._flags(run.call_args))

    def test_activity_monitor_inject_safe_asks_for_escapes(self):
        import activity_monitor as am
        with mock.patch.object(am, "capture_pane", return_value=None) as cap:
            am._inject_safe({"tmux_target_pane": "s:0", "sudo_user": "u"}, "a", "codex")
        self.assertIs(cap.call_args.kwargs.get("escapes"), True)

    def test_mailbox_wake_codex_capture_passes_e(self):
        out = mock.Mock(returncode=0, stdout=UnknownPaneVerdictTest.EMPTY)
        with mock.patch.object(mw.subprocess, "run", return_value=out) as run:
            mw.unknown_pane_verdict("codex-session", "codex")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["tmux", "capture-pane", "-p"])
        self.assertIn("-e", argv)

    def test_mailbox_wake_plain_capture_stays_plain(self):
        out = mock.Mock(returncode=0, stdout="x")
        with mock.patch.object(mw.subprocess, "run", return_value=out) as run:
            mw._capture_plain("codex-session")
        self.assertNotIn("-e", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
