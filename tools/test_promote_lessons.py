#!/usr/bin/env python3
"""Tests for tools/promote_lessons.py (T-0649 increment 2, report-only detector).

Run: python3 -m unittest tools.test_promote_lessons
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tools import promote_lessons as pl


def _write(d: Path, name: str, text: str) -> Path:
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


# --- Representative corpus fixtures (modeled on the real entries) ------------

POS_BACKTICKS = """# Never put backticks in a bash double-quoted string

Backticks inside a bash double-quoted string trigger COMMAND SUBSTITUTION — bash
EXECUTES them. Never put backticks in shell args. This bit me twice and nearly
tripped the bridge-kill landmine (T-0123, T-0456).
"""

POS_SELFTAG = """# Ticket files must carry a state field

Every ticket frontmatter must have a `state:` field. This should be a
ticket_lint rule / pre-commit check so a hand-filed ticket can never omit it.
"""

POS_IRREVERSIBLE = """# Never force-push the shared main branch

A force-push to origin/main can destroy history irreversibly. Never force-push;
require a plain push. The byte-sequence guard is the model.
"""

NEG_SOFT_JUDGMENT = """# Verify root cause before asserting it

Check the journal and timestamps before naming a cause; don't ship a plausible
guess. Beware recency bias toward what you just built. A held diagnosis beats a
retracted one. This is about judgment, not a mechanical rule.
"""

NEG_AUTONOMY = """# Autonomy bar higher overnight

Hold the bar higher overnight; decide on the merits. This is contextual
judgment about how to weigh autonomy — stays soft.
"""

NEG_NO_INVARIANT = """# A conceptual lesson with no mechanical rule

This entry recurred twice and describes an irreversible outage, but it contains
no quotable byte/path/field rule — it's a philosophy about distributed systems.
"""

# T-4660 fixtures, modeled on the 2026-10-05 review's false positives.
NEG_MENTION_ONLY = """# A guard script crashes on a renamed config key

The pre-commit hook runs ticket_lint on every commit.
The loader must not read `config.yaml:old_key`; it was renamed in T-0999.
"""

REQUEST_BASE = """# Ticket files must carry a state field

Every ticket frontmatter must have a `state:` field.
"""

NEG_LANDED_GUARD = """# Tests appended after the __main__ guard never run

Appending a test class with cat >> can land it after `if __name__ == "__main__":`,
and it never runs. This recurred twice.
Never put a test class after `if __name__ == "__main__":`. The fix
landed as `tools/main_guard_lint.py`, wired into .githooks/pre-commit.
"""

BUG_EXTERNAL_QUIRK = """# CSS intrinsic content min by default

## Symptom
Grid/flex children overflow.

## Fix
Set min-width: 0. External CSS behavior; not an org invariant.
"""


class DetectTest(unittest.TestCase):
    def _detect(self, name, text, corpus="memory"):
        with TemporaryDirectory() as td:
            p = _write(Path(td), name, text)
            return pl.detect(p, text, corpus)

    def test_recurrence_plus_mechanical_qualifies(self):
        c = self._detect("feedback_backticks.md", POS_BACKTICKS)
        self.assertIsNotNone(c)
        self.assertEqual(c.check_kind, "pre-commit")
        self.assertTrue(c.signals["recurrence"])
        self.assertTrue(c.signals["mechanical"])

    def test_self_tag_high_confidence_and_ticket_lint_kind(self):
        c = self._detect("feedback_state_field.md", POS_SELFTAG)
        self.assertIsNotNone(c)
        self.assertEqual(c.confidence, "high")
        self.assertEqual(c.check_kind, "ticket_lint-rule")
        self.assertTrue(c.signals["self_tag"])

    def test_irreversible_alone_qualifies_at_medium(self):
        c = self._detect("feedback_force_push.md", POS_IRREVERSIBLE)
        self.assertIsNotNone(c)
        # "The byte-sequence guard is the model" MENTIONS a guard; it does not ask
        # to become one (T-4660), so only (recurrence+irreversible) could make it high.
        self.assertEqual(c.confidence, "medium")
        self.assertFalse(c.signals["self_tag"])
        self.assertTrue(c.signals["irreversible"])

    # -- T-4660: the first recovery review found 0 of 19 filed candidates promotable --
    def test_passing_mention_of_precommit_or_hook_is_not_a_self_tag(self):
        c = self._detect("bug_mention.md", NEG_MENTION_ONLY, "bugs")
        self.assertIsNone(c, "describing an existing pre-commit hook is not asking for one")

    def test_request_forms_are_self_tags(self):
        for phrase in ("This should be a pre-commit check.",
                       "Promote this to a ticket_lint guard.",
                       "It is a candidate for a lint rule.",
                       "This needs to become a hook check."):
            with self.subTest(phrase=phrase):
                c = self._detect("feedback_ask.md", REQUEST_BASE + phrase + "\n")
                self.assertIsNotNone(c)
                self.assertTrue(c.signals["self_tag"])
                self.assertEqual(c.confidence, "high")

    def test_entry_naming_its_landed_guard_is_not_proposed(self):
        self.assertIsNone(self._detect("bug_landed.md", NEG_LANDED_GUARD, "bugs"),
                          "the entry already points at the guard that enforces it")

    def test_guard_path_without_a_landed_verb_still_qualifies(self):
        text = POS_SELFTAG + "\nSee `tools/ticket_lint.py` for the existing rule shapes.\n"
        self.assertIsNotNone(self._detect("feedback_state_field.md", text))

    def test_landed_verb_without_a_guard_path_still_qualifies(self):
        text = POS_SELFTAG + "\nA partial fix landed in the docs only.\n"
        self.assertIsNotNone(self._detect("feedback_state_field.md", text))

    def test_soft_judgment_vetoed(self):
        self.assertIsNone(self._detect("feedback_verify_root.md", NEG_SOFT_JUDGMENT))

    def test_autonomy_vetoed(self):
        self.assertIsNone(self._detect("feedback_autonomy.md", NEG_AUTONOMY))

    def test_no_mechanical_invariant_not_emitted(self):
        self.assertIsNone(self._detect("lesson_concept.md", NEG_NO_INVARIANT, "lessons"))

    def test_external_quirk_bug_not_promoted(self):
        self.assertIsNone(self._detect("css.md", BUG_EXTERNAL_QUIRK, "bugs"))


class ScanAndReportTest(unittest.TestCase):
    def _corpus(self, td: Path):
        les, bug, mem = td / "lessons", td / "bugs", td / "memory"
        for d in (les, bug, mem):
            d.mkdir()
        # README must be skipped.
        _write(les, "README.md", "# Lessons\n")
        _write(mem, "feedback_backticks.md", POS_BACKTICKS)
        _write(mem, "feedback_state_field.md", POS_SELFTAG)
        _write(mem, "feedback_verify_root.md", NEG_SOFT_JUDGMENT)
        # non-feedback memory file must be ignored.
        _write(mem, "project_random.md", POS_BACKTICKS)
        _write(bug, "css.md", BUG_EXTERNAL_QUIRK)
        return les, bug, mem

    def test_scan_picks_only_positives(self):
        with TemporaryDirectory() as t:
            les, bug, mem = self._corpus(Path(t))
            cands = pl.scan_all(les, bug, mem)
            sources = {Path(c.source).name for c in cands}
            self.assertEqual(sources, {"feedback_backticks.md", "feedback_state_field.md"})

    def test_sorted_high_confidence_first(self):
        with TemporaryDirectory() as t:
            les, bug, mem = self._corpus(Path(t))
            cands = pl.scan_all(les, bug, mem)
            self.assertEqual(cands[0].confidence, "high")

    def test_min_confidence_filter_via_main_json(self):
        import contextlib, io
        with TemporaryDirectory() as t:
            les, bug, mem = self._corpus(Path(t))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = pl.main([
                    "--lessons-dir", str(les), "--bugs-dir", str(bug),
                    "--memory-dir", str(mem), "--min-confidence", "high", "--json",
                ])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(all(c["confidence"] == "high" for c in data))
            self.assertTrue(len(data) >= 1)

    def test_report_renders_empty(self):
        self.assertIn("0 promotable", pl.render_report([]))

    def test_fleet_export_indexes_are_scanned_without_private_home_access(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            lessons, bugs = root / "lessons", root / "bugs"
            lessons.mkdir()
            bugs.mkdir()
            exports = []
            for persona in ("artisan", "mason"):
                private = root / f"private-{persona}"
                private.mkdir()
                _write(private, f"feedback_{persona}.md", POS_BACKTICKS)
                export = pl.SeatExport(
                    persona=persona,
                    account=f"account-{persona}",
                    path=root / "shared" / f"{persona}.json",
                    expected_uid=os.getuid(),
                )
                pl.export_memory_candidates(private, export)
                exports.append(export)
            # The consumer receives only exports. Removing the private stores proves
            # it cannot fall back to, or traverse, a sibling home during its scan.
            for private in root.glob("private-*"):
                for pin in private.iterdir():
                    pin.unlink()
                private.rmdir()

            cands = pl.scan_all(lessons, bugs, None, fleet_exports=exports)

            self.assertEqual({c.source.split("/", 1)[0] for c in cands}, {"artisan", "mason"})
            self.assertEqual(len(cands), 2)

    def test_export_is_metadata_only_no_pin_body_text_and_no_secret(self):
        fake_token = "ghp_" + "A1b2C3d4" * 4
        fake_url = "https://user:" + "hunter2pw" + "@example.invalid/x"
        distinctive = "Zanzibar quokka marmalade protocol"
        pin = (
            "---\nname: Credentials in shell args\n"
            f"description: front {distinctive} desc\n---\n"
            "# Never paste credentials into shell args\n\n"
            f"Never put `{fake_token}` or {fake_url} in shell args; {distinctive}\n"
            "EXECUTES backticks. This bit me twice (T-0123, T-0456), the bridge-kill landmine.\n"
        )
        with TemporaryDirectory() as t:
            root = Path(t)
            private = root / "private"
            private.mkdir()
            _write(private, "feedback_secret.md", pin)
            export = pl.SeatExport(persona="artisan", account="account-artisan",
                                   path=root / "shared" / "artisan.json",
                                   expected_uid=os.getuid())
            out = pl.export_memory_candidates(private, export)
            raw = out.read_text(encoding="utf-8")
            record = json.loads(raw)["candidates"][0]
            self.assertEqual(set(record), set(pl.EXPORT_CANDIDATE_FIELDS))
            self.assertNotIn("invariant", record)
            self.assertNotIn("draft", record)
            for needle in (fake_token, "hunter2pw", distinctive, "bridge-kill",
                           "Never put", "private", "Never paste credentials",
                           "Credentials in shell args"):
                self.assertNotIn(needle, raw)
            self.assertNotIn("title", record)
            self.assertNotIn(distinctive, record["rationale"])
            self.assertNotIn("bridge-kill", record["rationale"])
            self.assertNotIn("Credentials in shell args", raw)
            self.assertEqual(record["source"], "artisan/feedback_secret.md")
            self.assertEqual(record["signals"]["distinct_tickets"], ["T-0123", "T-0456"])

            cands = pl.load_fleet_exports([export])
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].invariant, "")
            self.assertEqual(cands[0].fingerprint, record["fingerprint"])

    def _export_for(self, root: Path, name: str = "feedback_x.md", persona: str = "artisan"):
        private = root / "private"
        private.mkdir(exist_ok=True)
        _write(private, name, POS_BACKTICKS)
        export = pl.SeatExport(persona, f"account-{persona}", root / "s" / f"{persona}.json",
                               os.getuid())
        pl.export_memory_candidates(private, export)
        return export

    def _mutate(self, export, fn):
        payload = json.loads(export.path.read_text(encoding="utf-8"))
        fn(payload["candidates"][0])
        export.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_loader_refuses_bad_values_per_class(self):
        cases = {
            "multi-line source": lambda c: c.update(source="artisan/feedback_x.md\nmason/y.md"),
            "path separator": lambda c: c.update(source="artisan/../mason/feedback_x.md"),
            "other persona source": lambda c: c.update(source="mason/feedback_x.md"),
            "out-of-namespace fingerprint": lambda c: c.update(fingerprint="mason__feedback_x.md:0123456789ab"),
            "short hash": lambda c: c.update(fingerprint="artisan__feedback_x.md:0123"),
            "bad check_kind": lambda c: c.update(check_kind="rm -rf"),
            "bad confidence": lambda c: c.update(confidence="low"),
            "signals not dict": lambda c: c.update(signals=[]),
            "signal flag type": lambda c: c["signals"].update(recurrence="yes"),
            "unknown signal": lambda c: c["signals"].update(body="x"),
            "ticket id shape": lambda c: c["signals"].update(distinct_tickets=["T-1\nT-2"]),
            "tickets not list": lambda c: c["signals"].update(distinct_tickets="T-1"),
            "rationale multi-line": lambda c: c.update(rationale="a\nb"),
            "rationale control char": lambda c: c.update(rationale="a\x07b"),
            "rationale too long": lambda c: c.update(rationale="x" * 301),
            "rationale wrong type": lambda c: c.update(rationale=["x"]),
            "title field": lambda c: c.update(title="leak"),
        }
        for label, fn in cases.items():
            with self.subTest(label), TemporaryDirectory() as t:
                export = self._export_for(Path(t))
                self._mutate(export, fn)
                with self.assertRaises(ValueError):
                    pl.load_fleet_exports([export])
                cands, problems = pl.load_fleet_exports_tolerant([export])
                self.assertEqual((cands, len(problems)), ([], 1))

    def test_loader_refuses_uid_mismatch_symlink_and_non_regular(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            export = self._export_for(root)
            wrong = pl.SeatExport(export.persona, export.account, export.path, os.getuid() + 1)
            with self.assertRaisesRegex(ValueError, "owner mismatch"):
                pl.load_fleet_exports([wrong])
            link = root / "s" / "link.json"
            link.symlink_to(export.path)
            sym = pl.SeatExport(export.persona, export.account, link, os.getuid())
            with self.assertRaises(ValueError):
                pl.load_fleet_exports([sym])
            fifo_dir = root / "s" / "dir.json"
            fifo_dir.mkdir()
            with self.assertRaises(ValueError):
                pl.load_fleet_exports([pl.SeatExport(export.persona, export.account, fifo_dir, os.getuid())])

    def test_loader_checks_fstat_of_the_opened_fd_not_the_path(self):
        """fd-swap shape: the path is replaced by a wrong-owner file AFTER open; the
        loader must judge the FD it opened, so a post-open swap cannot matter."""
        with TemporaryDirectory() as t:
            root = Path(t)
            export = self._export_for(root)
            real_fstat = os.fstat

            def liar(fd):
                st = real_fstat(fd)
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                       st.st_uid + 1, st.st_gid, st.st_size,
                                       int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
            with mock.patch.object(pl.os, "fstat", liar):
                with self.assertRaisesRegex(ValueError, "owner mismatch"):
                    pl.load_fleet_exports([export])

    def test_exporter_creates_sticky_setgid_dir_and_leaves_existing_parent(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            export = pl.SeatExport("artisan", "account-artisan", root / "new" / "artisan.json", os.getuid())
            private = root / "private"
            private.mkdir()
            _write(private, "feedback_x.md", POS_BACKTICKS)
            pl.export_memory_candidates(private, export)
            self.assertTrue((root / "new").stat().st_mode & 0o1000)
            existing = root / "old"
            existing.mkdir()
            os.chmod(existing, 0o755)
            pl.export_memory_candidates(private, pl.SeatExport(
                "artisan", "account-artisan", existing / "artisan.json", os.getuid()))
            self.assertEqual(existing.stat().st_mode & 0o7777, 0o755)

    def test_pin_filter_covers_feedback_and_reference_variants_only(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            private = root / "private"
            private.mkdir()
            for name in ("feedback-x.md", "feedback_y.md", "reference_z.md", "reference-w.md",
                         "project_personal.md", "method-store.md", "feedback_notmd.txt"):
                _write(private, name, POS_BACKTICKS)
            export = pl.SeatExport("artisan", "account-artisan", root / "s" / "artisan.json", os.getuid())
            out = pl.export_memory_candidates(private, export)
            sources = {c["source"] for c in json.loads(out.read_text(encoding="utf-8"))["candidates"]}
            self.assertEqual(sources, {"artisan/feedback-x.md", "artisan/feedback_y.md",
                                       "artisan/reference_z.md", "artisan/reference-w.md"})

    def test_tolerant_scan_keeps_lessons_and_valid_seats_when_one_is_missing(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            lessons, bugs = root / "lessons", root / "bugs"
            lessons.mkdir()
            bugs.mkdir()
            _write(lessons, "l1.md", POS_SELFTAG)
            good = self._export_for(root)
            missing = pl.SeatExport("mason", "account-mason", root / "s" / "mason.json", os.getuid())
            problems: list[str] = []
            cands = pl.scan_all(lessons, bugs, None, fleet_exports=[missing, good],
                                fleet_problems=problems)
            self.assertEqual({c.corpus for c in cands}, {"lessons", "memory"})
            self.assertEqual(len(problems), 1)
            self.assertIn("mason", problems[0])

    def test_export_carrying_a_body_field_is_refused(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            private = root / "private"
            private.mkdir()
            _write(private, "feedback_x.md", POS_BACKTICKS)
            export = pl.SeatExport("artisan", "account-artisan", root / "s" / "artisan.json", os.getuid())
            out = pl.export_memory_candidates(private, export)
            payload = json.loads(out.read_text(encoding="utf-8"))
            payload["candidates"][0]["invariant"] = "leaked body"
            out.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                pl.load_fleet_exports([export])

    def test_seat_exported_candidate_renders_pointer_not_crash(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            private = root / "private"
            private.mkdir()
            _write(private, "feedback_x.md", POS_BACKTICKS)
            export = pl.SeatExport("artisan", "account-artisan", root / "s" / "artisan.json", os.getuid())
            pl.export_memory_candidates(private, export)
            (cand,) = pl.load_fleet_exports([export])
            md = pl.render_candidate_md(cand)
            report = pl.render_report([cand])
            for text in (md, report):
                self.assertIn("see artisan:feedback_x.md", text)
                self.assertIn("sop/standard/pin-to-structure.md step 1", text)


class LoaderHardeningTest(unittest.TestCase):
    def _seat(self, root: Path, text: str | bytes | None = None, persona: str = "artisan"):
        export = pl.SeatExport(persona, "acct", root / "s" / f"{persona}.json", os.getuid())
        export.path.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            (export.path.write_bytes if isinstance(text, bytes) else export.path.write_text)(text)
        return export

    def test_fifo_at_the_export_path_is_refused_promptly(self):
        import signal
        with TemporaryDirectory() as t:
            export = self._seat(Path(t))
            os.mkfifo(export.path)

            def hang(*_):
                raise AssertionError("loader blocked on a FIFO")
            old = signal.signal(signal.SIGALRM, hang)
            signal.alarm(5)
            try:
                with self.assertRaisesRegex(ValueError, "not a regular file"):
                    pl.load_fleet_exports([export])
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)

    def test_oversize_export_is_refused(self):
        with TemporaryDirectory() as t:
            export = self._seat(Path(t), b" " * (pl._EXPORT_MAX_BYTES + 1))
            with self.assertRaisesRegex(ValueError, "exceeds"):
                pl.load_fleet_exports([export])

    def test_deeply_nested_json_is_a_seat_error_not_a_recursion_crash(self):
        with TemporaryDirectory() as t:
            export = self._seat(Path(t), "[" * 100000 + "]" * 100000)
            cands, problems = pl.load_fleet_exports_tolerant([export])
            self.assertEqual((cands, len(problems)), ([], 1))

    def test_unknown_top_level_key_is_refused(self):
        with TemporaryDirectory() as t:
            export = self._seat(Path(t), json.dumps({
                "schema": pl.PIN_EXPORT_SCHEMA, "persona": "artisan", "account": "acct",
                "candidates": [], "notes": "pin body would go here"}))
            with self.assertRaisesRegex(ValueError, "top-level"):
                pl.load_fleet_exports([export])

    def test_fingerprint_is_independent_of_relative_vs_absolute_corpus_dir(self):
        inv = "never do X with `state:`"
        self.assertEqual(pl._fingerprint("bugs/x.md", inv),
                         pl._fingerprint("/abs/repo/bugs/x.md", inv))
        self.assertEqual(pl._fingerprint("x.md", inv), "x.md:" + pl._fingerprint("/a/x.md", inv).split(":")[1])
        self.assertTrue(pl._fingerprint("artisan/feedback_x.md", inv, namespaced=True)
                        .startswith("artisan__feedback_x.md:"))


class MemoryDirResolutionTest(unittest.TestCase):
    """Real seats keep pins under EITHER the home slug or the pantheon-config slug."""

    def _home(self, root: Path, slug_dir: str, with_pins=True) -> Path:
        home = root / "home" / "seat"
        mem = home / ".claude" / "projects" / slug_dir / "memory"
        mem.mkdir(parents=True)
        if with_pins:
            _write(mem, "feedback_x.md", POS_BACKTICKS)
        return home

    def _slug(self, home: Path, sub: str = "") -> str:
        return pl._claude_slug(home / sub if sub else home)

    def _extra(self, home: Path, sub: str, name: str, text: str = POS_BACKTICKS) -> Path:
        mem = home / ".claude" / "projects" / self._slug(home, sub) / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        return _write(mem, name, text)

    def test_home_slug_pins_are_found_not_silently_empty(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            home = root / "home" / "seat"
            self._home(root, self._slug(home))
            found = pl.memory_dirs_for_account("seat", home=home)
            self.assertEqual(len(found), 1)
            self.assertTrue(str(found[0]).endswith(self._slug(home) + "/memory"))
            export = pl.SeatExport("artisan", "seat", root / "s" / "artisan.json", os.getuid())
            out = pl.export_memory_candidates(found, export)
            self.assertEqual(len(json.loads(out.read_text())["candidates"]), 1)

    def test_pantheon_config_slug_pins_are_found(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            home = root / "home" / "seat"
            self._home(root, self._slug(home, "pantheon-config"))
            found = pl.memory_dirs_for_account("seat", home=home)
            self.assertIn("pantheon-config", str(found[0]))

    def test_mason_shaped_stale_home_dir_with_only_out_of_scope_md_is_ignored(self):
        with TemporaryDirectory() as t:
            home = Path(t) / "home" / "seat"
            self._extra(home, "", "project_stale.md")
            self._extra(home, "", "MEMORY.md")
            self._extra(home, "pantheon-config", "feedback_x.md")
            found = pl.memory_dirs_for_account("seat", home=home)
            self.assertEqual(len(found), 1)
            self.assertIn("pantheon-config", str(found[0]))

    def test_both_dirs_in_scope_export_the_union_in_deterministic_order(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            home = root / "home" / "seat"
            self._extra(home, "", "feedback_a.md")
            self._extra(home, "pantheon-config", "reference_b.md")
            found = pl.memory_dirs_for_account("seat", home=home)
            self.assertEqual([self._slug(home) in str(d) and "pantheon-config" not in str(d)
                              for d in found], [True, False])
            export = pl.SeatExport("artisan", "seat", root / "s" / "artisan.json", os.getuid())
            out = pl.export_memory_candidates(found, export)
            sources = [c["source"] for c in json.loads(out.read_text())["candidates"]]
            self.assertEqual(sorted(sources), ["artisan/feedback_a.md", "artisan/reference_b.md"])

    def test_basename_collision_across_both_dirs_is_an_error(self):
        with TemporaryDirectory() as t:
            home = Path(t) / "home" / "seat"
            self._extra(home, "", "feedback_same.md")
            self._extra(home, "pantheon-config", "feedback_same.md")
            with self.assertRaisesRegex(pl.MemoryDirError, "feedback_same.md"):
                pl.memory_dirs_for_account("seat", home=home)

    def test_no_memory_dir_or_empty_dirs_is_an_error(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            home = root / "home" / "seat"
            home.mkdir(parents=True)
            with self.assertRaises(pl.MemoryDirError):
                pl.memory_dirs_for_account("seat", home=home)
            self._home(root, self._slug(home), with_pins=False)
            self._home(root, self._slug(home, "pantheon-config"), with_pins=False)
            with self.assertRaises(pl.MemoryDirError):
                pl.memory_dirs_for_account("seat", home=home)

    def test_symlinked_slug_dirs_dedupe_to_one(self):
        with TemporaryDirectory() as t:
            home = Path(t) / "home" / "seat"
            self._extra(home, "", "feedback_same.md")
            real = home / ".claude" / "projects" / self._slug(home) / "memory"
            link_parent = home / ".claude" / "projects" / self._slug(home, "pantheon-config")
            link_parent.mkdir(parents=True)
            (link_parent / "memory").symlink_to(real, target_is_directory=True)
            found = pl.memory_dirs_for_account("seat", home=home)
            self.assertEqual(found, [real])

    def test_empty_dirs_list_is_an_error_not_an_empty_export(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            export = pl.SeatExport("artisan", "seat", root / "s" / "artisan.json", os.getuid())
            with self.assertRaises(pl.MemoryDirError):
                pl.export_memory_candidates([], export)
            self.assertFalse(export.path.exists())

    def test_exporter_level_basename_collision_is_an_error(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            a, b = root / "a", root / "b"
            a.mkdir()
            b.mkdir()
            _write(a, "feedback_same.md", POS_BACKTICKS)
            _write(b, "feedback_same.md", POS_BACKTICKS)
            export = pl.SeatExport("artisan", "seat", root / "s" / "artisan.json", os.getuid())
            with self.assertRaisesRegex(pl.MemoryDirError, "feedback_same.md"):
                pl.export_memory_candidates([a, b], export)

    def test_exporter_refuses_a_missing_memory_dir(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            export = pl.SeatExport("artisan", "seat", root / "s" / "artisan.json", os.getuid())
            with self.assertRaises(pl.MemoryDirError):
                pl.export_memory_candidates(root / "nope", export)

    def test_each_mapped_persona_exports_empty_list_with_its_reason(self):
        from tools import agent_role_map
        known = set(agent_role_map.account_persona_map().values())
        self.assertLessEqual(set(pl.NO_CLAUDE_MEMORY_SEATS), known)
        for persona, reason in pl.NO_CLAUDE_MEMORY_SEATS.items():
            with self.subTest(persona), TemporaryDirectory() as t:
                root = Path(t)
                export = pl.SeatExport(persona, "acct", root / "s" / f"{persona}.json", os.getuid())
                out = pl.export_memory_candidates(None, export, no_memory_reason=reason)
                payload = json.loads(out.read_text())
                self.assertEqual(payload["candidates"], [])
                self.assertEqual(payload["no_memory_reason"], reason)
                self.assertEqual(pl.load_fleet_exports([export]), [])

    def test_unmapped_persona_without_a_dir_errors_and_forged_reason_is_refused(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            export = pl.SeatExport("artisan", "acct", root / "s" / "artisan.json", os.getuid())
            with self.assertRaises(pl.MemoryDirError):
                pl.export_memory_candidates(None, export, no_memory_reason="whatever")
            with self.assertRaises(pl.MemoryDirError):
                pl.export_memory_candidates(root / "nope", export)
            # forge an export by hand: an unmapped seat claiming a reason
            export.path.parent.mkdir(parents=True)
            export.path.write_text(json.dumps({
                "schema": pl.PIN_EXPORT_SCHEMA, "persona": "artisan", "account": "acct",
                "candidates": [], "no_memory_reason": "codex harness: no Claude project memory",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                pl.load_fleet_exports([export])
            # a mapped seat with a different reason, or with candidates, is refused too
            mapped = pl.SeatExport("watchman", "acct", root / "s" / "h.json", os.getuid())
            for reason in ("other reason", pl.NO_CLAUDE_MEMORY_SEATS["watchman"]):
                payload = {"schema": pl.PIN_EXPORT_SCHEMA, "persona": "watchman", "account": "acct",
                           "candidates": [], "no_memory_reason": reason}
                mapped.path.write_text(json.dumps(payload), encoding="utf-8")
                if reason == "other reason":
                    with self.assertRaises(ValueError):
                        pl.load_fleet_exports([mapped])
                else:
                    self.assertEqual(pl.load_fleet_exports([mapped]), [])

    def test_export_local_seat_against_both_slug_layouts(self):
        import pwd
        account = pwd.getpwuid(os.getuid()).pw_name
        for sub in ("", "pantheon-config"):
            with self.subTest(layout=sub or "home"), TemporaryDirectory() as t:
                root = Path(t)
                home = root / "home" / "seat"
                self._home(root, self._slug(home, sub))
                with mock.patch("tools.agent_role_map.account_persona", return_value="artisan"), \
                        mock.patch("tools.agent_role_map.account_persona_map",
                                   return_value={account: "artisan"}), \
                        mock.patch("tools.agent_role_map.resolve_instance_role",
                                   return_value="specialist"), \
                        mock.patch.object(pl.pwd, "getpwnam",
                                          return_value=mock.Mock(pw_dir=str(home), pw_uid=os.getuid())):
                    out = pl.export_local_seat("artisan", root / "exports")
                self.assertEqual(
                    [c["source"] for c in json.loads(out.read_text())["candidates"]],
                    ["artisan/feedback_x.md"])


class LegacyLedgerAliasTest(unittest.TestCase):
    """promotion-candidates/ledger.json keys Recovery's pins by bare basename."""

    def test_legacy_declined_and_landed_keys_are_not_refiled(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            memory = root / "mem"
            memory.mkdir()
            _write(memory, "feedback_a.md", POS_BACKTICKS)
            _write(memory, "feedback_b.md", POS_SELFTAG)
            export = pl.SeatExport("recovery", "agent-recovery", root / "s" / "recovery.json", os.getuid())
            pl.export_memory_candidates(memory, export)
            cands = pl.load_fleet_exports([export])
            self.assertEqual(len(cands), 2)
            legacy = {}
            for c, status in zip(cands, ("declined", "landed")):
                bare = c.fingerprint[len("recovery__"):]
                self.assertTrue(bare.startswith("feedback_"))
                legacy[bare] = {"check_kind": c.check_kind, "decided_at": "2026-10-01T00:00:00Z",
                                "filed_at": "2026-09-30T00:00:00Z",
                                "source": f"/home/agent-recovery/.claude/projects/-home-agent-recovery/memory/{bare.split(':')[0]}",
                                "status": status, "title": "t"}
            ledger = root / "ledger.json"
            ledger.write_text(json.dumps(legacy), encoding="utf-8")
            before = json.loads(ledger.read_text())
            surface = root / "cands"
            self.assertEqual(pl.file_candidates(cands, surface, ledger), [])
            self.assertEqual(json.loads(ledger.read_text()), before)
            self.assertFalse(surface.exists())
            statuses = {k: v["status"] for k, v in json.loads(ledger.read_text()).items()}
            self.assertEqual(sorted(statuses.values()), ["declined", "landed"])
            # a later review verb on the NEW id updates the legacy entry, adds no twin
            pl.set_status(ledger, cands[0].fingerprint, "declined")
            self.assertEqual(len(json.loads(ledger.read_text())), 2)

    def test_alias_is_recovery_only(self):
        ledger = {"feedback_a.md:0123456789ab": {"status": "declined"}}
        self.assertIsNone(pl.ledger_key(ledger, "artisan__feedback_a.md:0123456789ab"))
        self.assertEqual(pl.ledger_key(ledger, "recovery__feedback_a.md:0123456789ab"),
                         "feedback_a.md:0123456789ab")


class ExportLocalSeatTest(unittest.TestCase):
    REPO = Path(__file__).resolve().parent.parent

    def test_export_local_seat_end_to_end_against_temp_memory(self):
        import pwd
        account = pwd.getpwuid(os.getuid()).pw_name
        with TemporaryDirectory() as t:
            root = Path(t)
            memory = root / "memory"
            memory.mkdir()
            _write(memory, "feedback_x.md", POS_BACKTICKS)
            with mock.patch("tools.agent_role_map.account_persona", return_value="artisan"), \
                    mock.patch("tools.agent_role_map.account_persona_map",
                               return_value={account: "artisan"}), \
                    mock.patch.object(pl, "memory_dirs_for_account", return_value=[memory]):
                out = pl.export_local_seat("artisan", root / "exports")
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["persona"], "artisan")
            self.assertEqual([c["source"] for c in payload["candidates"]], ["artisan/feedback_x.md"])
            self.assertEqual(out.parent.stat().st_mode & 0o3000, 0o3000)

    def test_unit_execstart_shape_imports_and_refuses_wrong_persona(self):
        """The exact ExecStart shape (-m from the repo cwd, env -i, minimal PATH) must
        import the tools package and reach the persona check, not die on import."""
        unit = (self.REPO / "tools/systemd/pantheon-promote-lessons-export@.service").read_text()
        exec_line = next(l for l in unit.splitlines() if l.startswith("ExecStart="))
        argv = exec_line.split("=", 1)[1].replace("%i", "no-such-persona").split()
        self.assertEqual(argv[1:3], ["-m", "tools.promote_lessons"])
        argv[0] = sys.executable
        proc = subprocess.run(
            ["env", "-i", "PATH=/usr/bin:/bin", *argv],
            cwd=self.REPO, capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("ModuleNotFoundError", proc.stderr)
        self.assertRegex(proc.stderr, r"PermissionError|ValueError")


class LifecycleEnforcementTest(unittest.TestCase):
    def _repo_with_evidence(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        (repo / "tools").mkdir()
        (repo / "bugs").mkdir()
        (repo / "tools" / "repeat_guard.py").write_text("# guard\n", encoding="utf-8")
        (repo / "bugs" / "repeat-pin.md").write_text("# bug\n", encoding="utf-8")
        subprocess.run(["git", "add", "tools/repeat_guard.py", "bugs/repeat-pin.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed evidence"], cwd=repo, check=True)
        return repo

    def _repeat_candidate(self) -> pl.Candidate:
        return pl.Candidate(
            source="orchestrator/feedback_repeat.md",
            corpus="memory",
            title="Repeat",
            invariant="Never use `state:` twice.",
            check_kind="pre-commit",
            draft="guard",
            rationale="recurrence",
            confidence="high",
            signals={"recurrence": True},
        )

    def test_repeat_candidate_cannot_land_without_guard_and_bug_evidence(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            repo = self._repo_with_evidence(root)
            surface, ledger = root / "surface", root / "ledger.json"
            candidate = self._repeat_candidate()
            pl.file_candidates([candidate], surface, ledger)

            for guard, bug in (("tools/repeat_guard.py", None),
                               (None, "bugs/repeat-pin.md")):
                with self.subTest(guard=guard, bug=bug), self.assertRaises(ValueError):
                    pl.review_candidate(
                        surface, ledger, candidate.fingerprint, "land",
                        guard_evidence=guard, bug_evidence=bug, repo_root=repo,
                    )
                self.assertEqual(pl.load_ledger(ledger)[candidate.fingerprint]["status"], "filed")

            pl.review_candidate(
                surface, ledger, candidate.fingerprint, "land",
                guard_evidence="tools/repeat_guard.py",
                bug_evidence="bugs/repeat-pin.md",
                repo_root=repo,
            )
            entry = pl.load_ledger(ledger)[candidate.fingerprint]
            self.assertEqual(entry["status"], "landed")
            self.assertEqual(entry["guard_evidence"], "tools/repeat_guard.py")
            self.assertEqual(entry["bug_evidence"], "bugs/repeat-pin.md")

    def test_structurally_covered_pin_retirement_is_owner_local_and_not_reproposed(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            repo = self._repo_with_evidence(root)
            memory = root / "memory"
            memory.mkdir()
            pin = _write(memory, "feedback_repeat.md", POS_BACKTICKS)
            outside = _write(root, "feedback_outside.md", POS_BACKTICKS)

            with self.assertRaises(ValueError):
                pl.retire_pin(
                    outside, memory, mode="pointer",
                    guard_evidence="tools/repeat_guard.py",
                    bug_evidence="bugs/repeat-pin.md", repo_root=repo,
                )

            with self.assertRaises(ValueError):  # pointer mode needs ticket + sha
                pl.retire_pin(
                    pin, memory, mode="pointer",
                    guard_evidence="tools/repeat_guard.py",
                    bug_evidence="bugs/repeat-pin.md", repo_root=repo,
                )
            pl.retire_pin(
                pin, memory, mode="pointer",
                guard_evidence="tools/repeat_guard.py",
                bug_evidence="bugs/repeat-pin.md", repo_root=repo,
                ticket="T-6429", merge_sha="abc1234",
            )
            text = pin.read_text(encoding="utf-8")
            self.assertIn("Covered by tools/repeat_guard.py (T-6429, abc1234); bugs/repeat-pin.md.", text)
            self.assertIn("promotion_retired: true", text)
            self.assertIn("tools/repeat_guard.py", text)
            self.assertIn("bugs/repeat-pin.md", text)
            self.assertEqual(pl.scan_all(root / "missing-lessons", root / "missing-bugs", memory), [])

    def test_retire_pin_cli_requires_explicit_memory_dir(self):
        with self.assertRaises(SystemExit):
            pl.main(["--retire-pin", "x/feedback_a.md", "--retirement-mode", "delete",
                     "--guard-evidence", "tools/a.py", "--bug-evidence", "bugs/a.md"])


class LedgerTest(unittest.TestCase):
    def _cand(self, source="feedback_x.md", invariant="never do X with `state:`"):
        return pl.Candidate(
            source=source, corpus="memory", title="t", invariant=invariant,
            check_kind="pre-commit", draft="d", rationale="r", confidence="high",
        )

    def test_fingerprint_stable_and_invariant_sensitive(self):
        a = self._cand()
        b = self._cand()  # same source + invariant
        c = self._cand(invariant="a different invariant")
        self.assertEqual(a.fingerprint, b.fingerprint)
        self.assertNotEqual(a.fingerprint, c.fingerprint)
        self.assertTrue(a.fingerprint.startswith("feedback_x.md:"))

    def test_load_missing_or_corrupt_ledger_is_empty(self):
        with TemporaryDirectory() as t:
            self.assertEqual(pl.load_ledger(Path(t) / "nope.json"), {})
            bad = Path(t) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            self.assertEqual(pl.load_ledger(bad), {})

    def test_record_then_filter_is_idempotent(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "ledger.json"
            cands = [self._cand(source="a.md"), self._cand(source="b.md")]
            pl.record_ledger(led, cands, "filed")
            # a re-sweep finds the same candidates → all filtered out.
            remaining = pl.filter_unledgered(cands, pl.load_ledger(led))
            self.assertEqual(remaining, [])
            # a genuinely new candidate survives.
            fresh = self._cand(source="c.md")
            self.assertEqual(
                pl.filter_unledgered(cands + [fresh], pl.load_ledger(led)),
                [fresh],
            )

    def test_record_does_not_downgrade_existing_status(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "ledger.json"
            c = self._cand(source="a.md")
            pl.record_ledger(led, [c], "declined")
            pl.record_ledger(led, [c], "filed")  # must NOT overwrite declined
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "declined")

    def test_record_rejects_bad_status(self):
        with TemporaryDirectory() as t:
            with self.assertRaises(ValueError):
                pl.record_ledger(Path(t) / "l.json", [self._cand()], "bogus")

    # --- T-2827 defect 1: decision timestamps ------------------------------

    def test_filed_at_stamped_on_new_filed_entry(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            c = self._cand(source="a.md")
            fixed = datetime(2026, 8, 11, 12, 0, 0, tzinfo=timezone.utc)
            pl.record_ledger(led, [c], "filed", now=fixed)
            entry = pl.load_ledger(led)[c.fingerprint]
            self.assertEqual(entry["filed_at"], "2026-08-11T12:00:00Z")

    def test_filed_at_not_stamped_for_non_filed_status(self):
        """filed_at means 'first recorded as filed' — a record_ledger call
        under a different status (e.g. a direct 'declined' record, exercised
        by test_record_does_not_downgrade_existing_status-style callers) must
        not stamp it, or the field would lie about what happened (P4)."""
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            c = self._cand(source="a.md")
            fixed = datetime(2026, 8, 11, 12, 0, 0, tzinfo=timezone.utc)
            pl.record_ledger(led, [c], "declined", now=fixed)
            entry = pl.load_ledger(led)[c.fingerprint]
            self.assertNotIn("filed_at", entry)

    def test_decided_at_stamped_on_land_and_decline(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            fixed = datetime(2026, 8, 11, 13, 0, 0, tzinfo=timezone.utc)

            c1 = self._cand(source="a.md")
            pl.record_ledger(led, [c1], "filed")
            pl.set_status(led, c1.fingerprint, "landed", now=fixed)
            entry1 = pl.load_ledger(led)[c1.fingerprint]
            self.assertEqual(entry1["decided_at"], "2026-08-11T13:00:00Z")
            self.assertEqual(entry1["status"], "landed")

            c2 = self._cand(source="b.md")
            pl.record_ledger(led, [c2], "filed")
            pl.set_status(led, c2.fingerprint, "declined", now=fixed)
            entry2 = pl.load_ledger(led)[c2.fingerprint]
            self.assertEqual(entry2["decided_at"], "2026-08-11T13:00:00Z")
            self.assertEqual(entry2["status"], "declined")

    def test_decided_at_not_bumped_by_redundant_identical_call(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            c = self._cand(source="a.md")
            pl.record_ledger(led, [c], "filed")
            first = datetime(2026, 8, 11, 13, 0, 0, tzinfo=timezone.utc)
            later = datetime(2026, 8, 12, 9, 0, 0, tzinfo=timezone.utc)
            pl.set_status(led, c.fingerprint, "declined", now=first)
            pl.set_status(led, c.fingerprint, "declined", now=later)  # no-op re-call
            entry = pl.load_ledger(led)[c.fingerprint]
            self.assertEqual(entry["decided_at"], "2026-08-11T13:00:00Z")

    def test_decided_at_not_fabricated_for_legacy_terminal_entry_on_noop_recall(self):
        """A pre-existing (T-2827-predating) terminal entry has NO decided_at —
        10 of 18 live ledger entries are exactly this shape. A redundant
        identical set_status re-call (the module's own documented idempotent
        no-op — e.g. a recovery double-run) must NOT invent a decision timestamp
        for a decision that happened at an unknown earlier time (P4:
        backward-compat means tolerate absence, never fabricate)."""
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            led.write_text(json.dumps({
                "legacy.md:deadbeef0000": {
                    "status": "declined", "source": "x", "title": "t",
                    "check_kind": "pre-commit",
                    # no filed_at, no decided_at — legacy shape.
                },
            }), encoding="utf-8")
            later = datetime(2026, 8, 12, 9, 0, 0, tzinfo=timezone.utc)
            pl.set_status(led, "legacy.md:deadbeef0000", "declined", now=later)
            entry = pl.load_ledger(led)["legacy.md:deadbeef0000"]
            self.assertNotIn("decided_at", entry)
            self.assertEqual(entry["status"], "declined")

    def test_decided_at_re_stamps_on_genuine_status_change(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            c = self._cand(source="a.md")
            pl.record_ledger(led, [c], "filed")
            first = datetime(2026, 8, 11, 13, 0, 0, tzinfo=timezone.utc)
            later = datetime(2026, 8, 12, 9, 0, 0, tzinfo=timezone.utc)
            pl.set_status(led, c.fingerprint, "landed", now=first)
            pl.set_status(led, c.fingerprint, "declined", now=later)  # a real correction
            entry = pl.load_ledger(led)[c.fingerprint]
            self.assertEqual(entry["decided_at"], "2026-08-12T09:00:00Z")
            self.assertEqual(entry["status"], "declined")

    def test_pre_existing_timestampless_entries_still_load(self):
        """Entries written before T-2827 lack filed_at/decided_at — the ledger
        must tolerate absence, never fabricate the missing timestamps (P4)."""
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            led.write_text(json.dumps({
                "old.md:abcd1234": {
                    "status": "filed", "source": "x", "title": "t",
                    "check_kind": "pre-commit",
                },
            }), encoding="utf-8")
            ledger = pl.load_ledger(led)
            entry = ledger["old.md:abcd1234"]
            self.assertNotIn("filed_at", entry)
            self.assertNotIn("decided_at", entry)
            self.assertEqual(entry["status"], "filed")


class FileCandidatesTest(unittest.TestCase):
    """inc 3b: filing candidates to the review surface (no tickets, no git)."""

    def _cand(self, source="feedback_x.md", invariant="never do X with `state:`"):
        return pl.Candidate(
            source=source, corpus="memory", title="Title here", invariant=invariant,
            check_kind="pre-commit", draft="def check():\n    return True",
            rationale="bit twice", confidence="high",
        )

    def test_writes_md_and_records_filed(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            cands = [self._cand(source="a.md"), self._cand(source="b.md")]
            written = pl.file_candidates(cands, surface, led)
            self.assertEqual(len(written), 2)
            for p in written:
                self.assertTrue(p.exists())
                self.assertTrue(p.name.endswith(".md"))
            ledger = pl.load_ledger(led)
            for c in cands:
                self.assertEqual(ledger[c.fingerprint]["status"], "filed")

    def test_md_content_has_frontmatter_and_draft(self):
        c = self._cand()
        md = pl.render_candidate_md(c)
        self.assertIn(f"fingerprint: {c.fingerprint}", md)
        self.assertIn("status: pending-review", md)
        self.assertIn(c.invariant, md)
        self.assertIn("def check():", md)  # the draft, fenced
        self.assertIn("ACCEPT", md)
        self.assertIn("DECLINE", md)

    def test_idempotent_second_call_writes_nothing(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            cands = [self._cand(source="a.md")]
            self.assertEqual(len(pl.file_candidates(cands, surface, led)), 1)
            # a re-sweep finds the same candidate already ledgered → no-op.
            self.assertEqual(pl.file_candidates(cands, surface, led), [])

    def test_declined_candidate_is_not_refiled(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c = self._cand(source="a.md")
            pl.record_ledger(led, [c], "declined")  # recovery rejected it earlier
            written = pl.file_candidates([c], surface, led)
            self.assertEqual(written, [])  # never re-proposed
            self.assertFalse((surface / pl._candidate_filename(c)).exists())
            # and the decline is preserved, not overwritten to 'filed'.
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "declined")

    def test_filename_is_fs_safe(self):
        c = self._cand(source="feedback_x.md")
        name = pl._candidate_filename(c)
        self.assertNotIn(":", name)
        self.assertTrue(name.startswith("feedback_x__"))

    def test_two_seats_same_pin_get_distinct_review_files(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            cands = []
            for persona, inv in (("artisan", "never do X with `state:`"),
                                 ("orchestrator", "never do X with `state:`")):
                src = f"{persona}/feedback_seeded.md"
                c = self._cand(source=src, invariant=inv)
                cands.append(pl.replace(c, fingerprint=pl._fingerprint(
                    src, inv, namespaced=True)))
            written = pl.file_candidates(cands, surface, led)
            self.assertEqual(len(written), 2)
            self.assertEqual(len({p.name for p in written}), 2)
            for p, persona in zip(written, ("artisan", "orchestrator")):
                self.assertIn(f"{persona}/feedback_seeded.md", p.read_text(encoding="utf-8"))
                self.assertTrue(p.name.startswith(f"{persona}__feedback_seeded__"))

    def test_torn_or_empty_file_at_target_is_healed(self):
        for torn in ("", "---\nfingerpr"):
            with self.subTest(torn=torn), TemporaryDirectory() as t:
                surface, led = Path(t) / "cands", Path(t) / "ledger.json"
                c = self._cand(source="a.md")
                surface.mkdir()
                target = surface / pl._candidate_filename(c)
                target.write_text(torn, encoding="utf-8")
                written = pl.file_candidates([c], surface, led)
                self.assertEqual(written, [target])
                self.assertEqual(target.read_text(encoding="utf-8"), pl.render_candidate_md(c))
                self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "filed")

    def test_crash_before_ledger_then_changed_rationale_rewrites_file(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c = self._cand(source="a.md")
            surface.mkdir()
            target = surface / pl._candidate_filename(c)
            target.write_text(pl.render_candidate_md(c), encoding="utf-8")
            c2 = pl.replace(c, rationale="a brand new rationale")
            self.assertEqual(c2.fingerprint, c.fingerprint)
            pl.file_candidates([c2], surface, led)
            self.assertIn("a brand new rationale", target.read_text(encoding="utf-8"))
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "filed")

    def test_same_fingerprint_candidates_collapse_to_one_file_and_entry(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c1 = self._cand(source="lessons/x.md")
            c2 = self._cand(source="bugs/x.md")
            self.assertEqual(c1.fingerprint, c2.fingerprint)
            written = pl.file_candidates([c1, c2], surface, led)
            self.assertEqual(len(written), 1)
            self.assertEqual(len([p for p in surface.iterdir()]), 1)
            self.assertEqual(len(pl.load_ledger(led)), 1)

    def test_different_fingerprints_on_one_path_refuse_before_any_write(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c1 = self._cand(source="a.md")
            c3 = self._cand(source="z.md")
            c2 = pl.replace(c1, fingerprint=c1.fingerprint + "zz")  # distinct fp, same name
            with mock.patch.object(pl, "_candidate_filename",
                                   side_effect=lambda c: "same.md" if c is not c3 else "z.md"):
                with self.assertRaises(ValueError):
                    pl.file_candidates([c3, c1, c2], surface, led)
            self.assertFalse(surface.exists() and any(surface.iterdir()))

    def test_failed_write_leaves_no_target_or_temp_and_rerun_succeeds(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c = self._cand(source="a.md")
            with mock.patch.object(pl.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    pl.file_candidates([c], surface, led)
            self.assertEqual(list(surface.iterdir()), [])
            self.assertFalse(led.exists() and pl.load_ledger(led))
            written = pl.file_candidates([c], surface, led)
            self.assertEqual(len(written), 1)
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "filed")

    def test_filed_review_file_keeps_umask_default_mode(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "ledger.json"
            c = self._cand(source="a.md")
            old = os.umask(0o002)
            try:
                written = pl.file_candidates([c], surface, led)
            finally:
                os.umask(old)
            self.assertEqual(written[0].stat().st_mode & 0o777, 0o664)

    def test_local_candidate_filename_format_is_unchanged(self):
        c = self._cand(source="/some/bugs/x.md", invariant="never do X with `state:`")
        digest = pl._fingerprint("x.md", "never do X with `state:`").split(":")[-1]
        self.assertEqual(c.fingerprint, f"x.md:{digest}")
        self.assertEqual(pl._candidate_filename(c), f"x__{digest}.md")

    def test_main_file_requires_ledger(self):
        with TemporaryDirectory() as t:
            with self.assertRaises(SystemExit):
                pl.main(["--file", "--lessons-dir", t, "--bugs-dir", t,
                         "--memory-dir", t, "--candidates-dir", t])


class ReviewTest(unittest.TestCase):
    """inc 3b/4: recovery review verbs over a filed surface (set_status / review)."""

    def _cand(self, source="feedback_x.md", invariant="never do X with `state:`"):
        return pl.Candidate(
            source=source, corpus="memory", title="T", invariant=invariant,
            check_kind="pre-commit", draft="d", rationale="bit twice",
            confidence="high",
        )

    def test_set_status_transitions_filed_to_terminal(self):
        with TemporaryDirectory() as t:
            led = Path(t) / "l.json"
            c = self._cand()
            pl.record_ledger(led, [c], "filed")
            pl.set_status(led, c.fingerprint, "declined")
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "declined")

    def test_set_status_rejects_non_terminal(self):
        with TemporaryDirectory() as t:
            with self.assertRaises(ValueError):
                pl.set_status(Path(t) / "l.json", "fp", "filed")

    def test_review_decline_removes_file_and_records(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            fpath = pl.find_candidate_file(surface, c.fingerprint)
            self.assertIsNotNone(fpath)
            removed = pl.review_candidate(surface, led, c.fingerprint, "decline")
            self.assertTrue(removed)
            self.assertFalse(fpath.exists())
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "declined")
            # a re-sweep must NOT re-file a declined candidate.
            self.assertEqual(pl.file_candidates([c], surface, led), [])

    def test_review_land_marks_landed(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            pl.review_candidate(surface, led, c.fingerprint, "land")
            self.assertEqual(pl.load_ledger(led)[c.fingerprint]["status"], "landed")

    def test_list_pending_reads_frontmatter(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            cands = [self._cand(source="a.md"), self._cand(source="b.md")]
            pl.file_candidates(cands, surface, led)
            pending = pl.list_pending(surface)
            self.assertEqual(len(pending), 2)
            self.assertTrue(all(fm.get("status") == "pending-review" for fm in pending))
            self.assertTrue(all("fingerprint" in fm for fm in pending))

    def test_list_pending_excludes_readme(self):
        with TemporaryDirectory() as t:
            surface = Path(t) / "cands"
            surface.mkdir()
            (surface / "README.md").write_text("# surface\n", encoding="utf-8")
            self.assertEqual(pl.list_pending(surface), [])

    def test_main_decline_requires_ledger(self):
        with self.assertRaises(SystemExit):
            pl.main(["--decline", "feedback_x.md:abc", "--candidates-dir", "/tmp/x"])

    # --- T-2827 defect 2: preserve decided candidates, never delete --------

    def test_review_land_moves_to_decided_not_deletes(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            fpath = pl.find_candidate_file(surface, c.fingerprint)
            self.assertIsNotNone(fpath)
            fixed = datetime(2026, 8, 11, 14, 0, 0, tzinfo=timezone.utc)
            removed = pl.review_candidate(surface, led, c.fingerprint, "land", now=fixed)
            self.assertTrue(removed)
            self.assertFalse(fpath.exists())  # gone from the top-level surface
            decided_path = surface / "decided" / fpath.name
            self.assertTrue(decided_path.exists())  # NOT deleted — moved
            text = decided_path.read_text(encoding="utf-8")
            self.assertIn("status: landed", text)
            self.assertIn("decided_at: 2026-08-11T14:00:00Z", text)
            # ledger's decided_at matches the archived file's stamp exactly.
            self.assertEqual(
                pl.load_ledger(led)[c.fingerprint]["decided_at"],
                "2026-08-11T14:00:00Z",
            )

    def test_review_decline_moves_to_decided_and_preserves_body(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            pl.review_candidate(surface, led, c.fingerprint, "decline")
            decided_files = list((surface / "decided").glob("*.md"))
            self.assertEqual(len(decided_files), 1)
            text = decided_files[0].read_text(encoding="utf-8")
            self.assertIn("status: declined", text)
            self.assertIn(c.invariant, text)  # candidate body preserved
            self.assertIn("bit twice", text)  # rationale preserved

    def test_list_pending_excludes_decided_subdir(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            pl.review_candidate(surface, led, c.fingerprint, "decline")
            self.assertEqual(pl.list_pending(surface), [])
            # a re-sweep still must not re-file the declined candidate.
            self.assertEqual(pl.file_candidates([c], surface, led), [])

    def test_archive_overwrites_idempotently_if_decided_name_pre_exists(self):
        with TemporaryDirectory() as t:
            surface, led = Path(t) / "cands", Path(t) / "l.json"
            c = self._cand()
            pl.file_candidates([c], surface, led)
            fpath = pl.find_candidate_file(surface, c.fingerprint)
            decided_dir = surface / "decided"
            decided_dir.mkdir(parents=True)
            (decided_dir / fpath.name).write_text("stale pre-existing content",
                                                   encoding="utf-8")
            removed = pl.review_candidate(surface, led, c.fingerprint, "land")
            self.assertTrue(removed)
            text = (decided_dir / fpath.name).read_text(encoding="utf-8")
            self.assertIn("status: landed", text)
            self.assertNotIn("stale pre-existing content", text)


if __name__ == "__main__":
    unittest.main()
