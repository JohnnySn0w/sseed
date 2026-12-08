"""T-7705 / ORG-089 — appetite sub-scores + appetite_source.

Run from repo root:
    python3 -m unittest tools.test_appetite_subscores -v
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tools import ticket, ticket_purpose as tp
from tools import ticket_grooming as tg
from tools.test_appetite_circuit_breaker import _VerbFixture

REPO = Path(__file__).resolve().parent.parent


class TestMeanRounding(unittest.TestCase):
    def test_table(self) -> None:
        cases = {
            (1, 1, 1): 1, (1, 1, 2): 1, (1, 2, 2): 2, (10, 10, 9): 10,
            (10, 9, 9): 9, (5, 5, 6): 5, (5, 6, 6): 6, (1, 10, 10): 7,
            (1, 1, 10): 4, (3, 4, 4): 4, (2, 3, 3): 3, (10, 10, 10): 10,
        }
        for triple, want in cases.items():
            self.assertEqual(tp.appetite_mean(*triple), want, triple)

    def test_matches_nearest_rounding_exhaustively(self) -> None:
        for a in range(1, 11):
            for b in range(1, 11):
                for c in range(1, 11):
                    # no tie case exists: sum/3 never ends in .5
                    self.assertEqual(tp.appetite_mean(a, b, c), round((a + b + c) / 3))


class TestResolveScores(unittest.TestCase):
    def test_derives_when_appetite_absent(self) -> None:
        app, subs = tp.resolve_appetite_scores(None, "8", "6", "7")
        self.assertEqual(app, 7)
        self.assertEqual(subs, {"appetite_value": 8, "appetite_alignment": 6,
                                "appetite_reversibility": 7})

    def test_matching_appetite_accepted(self) -> None:
        self.assertEqual(tp.resolve_appetite_scores("7", 8, 6, 7)[0], 7)

    def test_mismatch_refused_naming_expected(self) -> None:
        with self.assertRaisesRegex(tp.AppetiteError, "expected 7"):
            tp.resolve_appetite_scores("5", 8, 6, 7)

    def test_partial_refused(self) -> None:
        with self.assertRaisesRegex(tp.AppetiteError, "all three"):
            tp.resolve_appetite_scores(None, 8, None, 7)

    def test_out_of_range_refused(self) -> None:
        with self.assertRaises(tp.AppetiteError):
            tp.resolve_appetite_scores(None, 11, 5, 5)

    def test_none_passes_through_unchanged(self) -> None:
        self.assertEqual(tp.resolve_appetite_scores("6", None, None, None), (6, {}))
        self.assertEqual(tp.resolve_appetite_scores(None, None, None, None), (None, {}))


class TestValidator(unittest.TestCase):
    def test_old_ticket_fields_accepted(self) -> None:
        tp.validate_appetite_fields({"appetite": "5"})
        tp.validate_appetite_fields({})

    def test_consistent_new_fields_accepted(self) -> None:
        tp.validate_appetite_fields({
            "appetite": "7", "appetite_value": "8", "appetite_alignment": "6",
            "appetite_reversibility": "7", "appetite_source": "scored"})

    def test_bad_source_refused(self) -> None:
        with self.assertRaises(tp.AppetiteError):
            tp.validate_appetite_fields({"appetite_source": "guess"})

    def test_partial_and_mismatch_refused(self) -> None:
        with self.assertRaises(tp.AppetiteError):
            tp.validate_appetite_fields({"appetite_value": "5"})
        with self.assertRaises(tp.AppetiteError):
            tp.validate_appetite_fields({
                "appetite": "3", "appetite_value": "8", "appetite_alignment": "6",
                "appetite_reversibility": "7"})

    def test_default_with_subscores_refused(self) -> None:
        with self.assertRaises(tp.AppetiteError):
            tp.validate_appetite_fields({
                "appetite_value": "8", "appetite_alignment": "6",
                "appetite_reversibility": "7", "appetite_source": "default"})

    def test_existing_corpus_still_validates(self) -> None:
        n = 0
        for p in (REPO / "tickets").glob("*/T-*.md"):
            try:
                fields, _ = ticket.parse_front_matter(p.read_text(encoding="utf-8"))
            except ticket.TicketError:
                continue  # no front matter (index/readme files)
            if "appetite" not in fields:
                continue
            if any(k in fields for k in tp.APPETITE_SUBSCORE_FIELDS) or "appetite_source" in fields:
                continue  # new-style tickets are covered above
            n += 1
            try:
                tp.validate_appetite_fields({k: fields.get(k) for k in
                                             ("appetite", "bet_ref")})
            except tp.AppetiteError as exc:  # pragma: no cover
                self.fail(f"{p.name}: {exc}")
        self.assertGreater(n, 0)


class TestFileVerb(_VerbFixture):
    def _file_ns(self, **kw) -> argparse.Namespace:
        base = dict(
            title="a bet", requester="orchestrator", target="role:engineering_orchestrator",
            labels=None, depends_on=None, implements=None, verifies=None,
            supersedes=None, informs=None, parent_ticket=None, orphan=None,
            project_id=None, nearest_intent_ref=None, serves="ship the surfaces",
            stale_after=None, not_before=None, not_before_anchor=None,
            ratifiable_file=None, intent=None, retest_status=None,
            spawn_impl=False, terminal=False, impl_title=None, impl_ask=None,
            impl_target=None, ask="test ask", context=None, appetite=None, bet_ref=None,
            no_push=True, automated_filer=None,
        )
        base.update(kw)
        return argparse.Namespace(**base)

    def _fields(self) -> dict:
        files = sorted((self.tickets / "inbox").glob("T-*.md"))
        return ticket.parse_front_matter(files[-1].read_text(encoding="utf-8"))[0]

    def test_derives_appetite_from_subscores(self) -> None:
        ticket.cmd_file(self._file_ns(appetite_value="8", appetite_alignment="6",
                                      appetite_reversibility="7"))
        f = self._fields()
        self.assertEqual(f["appetite"], "7")
        self.assertEqual(f["appetite_value"], "8")
        self.assertEqual(f["appetite_alignment"], "6")
        self.assertEqual(f["appetite_reversibility"], "7")

    def test_matching_appetite_accepted(self) -> None:
        self.assertEqual(ticket.cmd_file(self._file_ns(
            appetite="7", appetite_value="8", appetite_alignment="6",
            appetite_reversibility="7", appetite_source="scored")), 0)
        self.assertEqual(self._fields()["appetite_source"], "scored")

    def test_mismatch_refused(self) -> None:
        with self.assertRaisesRegex(ticket.TicketRefusal, "expected 7"):
            ticket.cmd_file(self._file_ns(
                appetite="5", appetite_value="8", appetite_alignment="6",
                appetite_reversibility="7"))
        self.assertEqual(list((self.tickets / "inbox").glob("T-*.md")), [])

    def test_partial_refused(self) -> None:
        with self.assertRaises(ticket.TicketRefusal):
            ticket.cmd_file(self._file_ns(appetite="5", appetite_value="8"))

    def test_bare_appetite_writes_no_new_keys(self) -> None:
        ticket.cmd_file(self._file_ns(appetite="6"))
        f = self._fields()
        self.assertEqual(f["appetite"], "6")
        for k in (*tp.APPETITE_SUBSCORE_FIELDS, "appetite_source"):
            self.assertNotIn(k, f)

    def test_default_source_with_subscores_refused(self) -> None:
        with self.assertRaises(ticket.TicketRefusal):
            ticket.cmd_file(self._file_ns(
                appetite_value="8", appetite_alignment="6", appetite_reversibility="7",
                appetite_source="default"))

    def test_hygiene_default_stamp_marks_default(self) -> None:
        ticket.cmd_file(self._file_ns(labels="hygiene"))
        f = self._fields()
        self.assertEqual(f["appetite"], str(tp.APPETITE_MEDIUM_DEFAULT))
        self.assertEqual(f["appetite_source"], "default")

    def test_maintenance_ref_default_stamp_marks_default(self) -> None:
        ticket.cmd_file(self._file_ns(serves=None, nearest_intent_ref="maintenance:board",
                                      automated_filer="fixture"))
        self.assertEqual(self._fields()["appetite_source"], "default")

    def test_explicit_default_source_on_constant(self) -> None:
        ticket.cmd_file(self._file_ns(serves=None, nearest_intent_ref="maintenance:board",
                                      automated_filer="fixture", appetite="2",
                                      appetite_source="default"))
        f = self._fields()
        self.assertEqual((f["appetite"], f["appetite_source"]), ("2", "default"))


class TestInPlaceVerbs(_VerbFixture):
    def _read(self, state: str, tid: str) -> dict:
        return ticket.parse_front_matter(
            (self.tickets / state / f"{tid}.md").read_text(encoding="utf-8"))[0]

    def _seed(self, state: str, tid: str, **kw) -> None:
        self._write(state, tid=tid, appetite=5, **kw)
        p = self.tickets / state / f"{tid}.md"
        text = p.read_text(encoding="utf-8").replace(
            "appetite: 5\n",
            "appetite: 5\nappetite_value: 5\nappetite_alignment: 5\n"
            "appetite_reversibility: 5\nappetite_source: scored\n", 1)
        p.write_text(text, encoding="utf-8")

    def test_adjust_with_subscores_sets_all(self) -> None:
        self._seed("active", "T-0300")
        ticket.cmd_adjust_appetite(self._ns(
            ticket="T-0300", appetite=None, rationale="rescored",
            appetite_value="9", appetite_alignment="9", appetite_reversibility="6"))
        f = self._read("active", "T-0300")
        self.assertEqual((f["appetite"], f["appetite_value"], f["appetite_source"]),
                         ("8", "9", "scored"))

    def test_adjust_appetite_only_clears_stale_subscores(self) -> None:
        self._seed("active", "T-0301")
        ticket.cmd_adjust_appetite(self._ns(ticket="T-0301", appetite="3",
                                            rationale="was wrong"))
        f = self._read("active", "T-0301")
        self.assertEqual(f["appetite"], "3")
        self.assertEqual(f["appetite_source"], "scored")
        for k in tp.APPETITE_SUBSCORE_FIELDS:
            self.assertNotIn(k, f)

    def test_adjust_requires_something(self) -> None:
        self._seed("active", "T-0302")
        with self.assertRaises(ticket.TicketRefusal):
            ticket.cmd_adjust_appetite(self._ns(ticket="T-0302", appetite=None,
                                                rationale="x"))

    def test_adjust_mismatch_refused(self) -> None:
        self._seed("active", "T-0303")
        with self.assertRaisesRegex(ticket.TicketRefusal, "expected 8"):
            ticket.cmd_adjust_appetite(self._ns(
                ticket="T-0303", appetite="2", rationale="x",
                appetite_value="9", appetite_alignment="9", appetite_reversibility="6"))

    def test_re_earn_with_subscores(self) -> None:
        self._seed("active", "T-0310", substate="appetite-overrun")
        ticket.cmd_re_earn(self._ns(
            ticket="T-0310", appetite=None, rationale="still worth it",
            appetite_value="4", appetite_alignment="4", appetite_reversibility="4"))
        f = self._read("active", "T-0310")
        self.assertEqual((f["appetite"], f["appetite_value"]), ("4", "4"))
        self.assertNotIn("substate", f)

    def test_reopen_with_subscores_and_without(self) -> None:
        self._write("done", tid="T-0320", substate="dropped",
                    dropped_reason="abandoned", appetite=3)
        ticket.cmd_reopen(self._ns(
            ticket="T-0320", re_earn_appetite=None, rationale="new evidence",
            appetite_value="8", appetite_alignment="8", appetite_reversibility="8"))
        f = self._read("inbox", "T-0320")
        self.assertEqual((f["appetite"], f["appetite_source"]), ("8", "scored"))
        self._write("done", tid="T-0321", substate="dropped",
                    dropped_reason="abandoned", appetite=3)
        ticket.cmd_reopen(self._ns(ticket="T-0321", re_earn_appetite="6",
                                   rationale="new evidence"))
        f = self._read("inbox", "T-0321")
        self.assertEqual((f["appetite"], f["appetite_source"]), ("6", "scored"))
        self.assertNotIn("appetite_value", f)

    def test_outcome_event_carries_new_keys(self) -> None:
        self._seed("active", "T-0330")
        ticket.cmd_resolve(self._ns(ticket="T-0330", with_summary="done", receipt=None))
        shards = list((self.root / "ledger" / "appetite").glob("*.jsonl"))
        ev = json.loads(shards[0].read_text().strip().splitlines()[-1])
        self.assertEqual(ev["appetite_value"], 5)
        self.assertEqual(ev["appetite_source"], "scored")
        self.assertEqual(ev["spend_unit"], "work")

    def test_outcome_event_old_ticket_reads_unknown(self) -> None:
        self._write("active", tid="T-0331", appetite=5)
        ticket.cmd_resolve(self._ns(ticket="T-0331", with_summary="done", receipt=None))
        shards = list((self.root / "ledger" / "appetite").glob("*.jsonl"))
        ev = json.loads(shards[0].read_text().strip().splitlines()[-1])
        for k in (*tp.APPETITE_SUBSCORE_FIELDS, "appetite_source"):
            self.assertIn(k, ev)
            self.assertIsNone(ev[k])
        self.assertEqual(ev["appetite"], 5)


class TestOutcomeLogWriter(unittest.TestCase):
    def test_event_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "a"
            now = datetime(2026, 12, 5, tzinfo=timezone.utc)
            tg._appetite_outcome_log(
                tid="T-1", appetite=7, outcome="shipped", now=now, ledger_root=root,
                subscores={"appetite_value": 8}, appetite_source="scored")
            ev = json.loads((root / tg._iso_week_shard_name(now)).read_text().strip())
            self.assertEqual(ev["appetite_value"], 8)
            self.assertIsNone(ev["appetite_alignment"])
            self.assertEqual(ev["appetite_source"], "scored")
            self.assertEqual(ev["spend_unit"], "work")
            self.assertEqual(ev["appetite"], 7)


class TestCallSitesAndRegistry(unittest.TestCase):
    def _src(self, name: str) -> str:
        return (REPO / "tools" / name).read_text(encoding="utf-8")

    def test_automation_sites_mark_default(self) -> None:
        for name in ("watch_runner.py", "parity_audit_runner.py", "episode_store.py"):
            src = self._src(name)
            self.assertRegex(src, r'"--appetite-source",\s*"default"', name)

    def test_runtime_controller_keeps_default_marker(self) -> None:
        # It specializes episode_store's argv in place (constant appetite 3);
        # the inherited --appetite-source default must survive.
        from unittest.mock import MagicMock
        from tools import runtime_controller as rc
        base = ["file", "--title", "t", "--ask", "a", "--serves", "s",
                "--nearest-intent-ref", "maintenance:x", "--appetite", "5",
                "--appetite-source", "default", "--labels", "repair"]
        out = rc._authentication_loss_ticket_argv(base, "orchestrator", MagicMock(), None)
        self.assertEqual(out[out.index("--appetite") + 1], "3")
        self.assertEqual(out[out.index("--appetite-source") + 1], "default")

    def test_fields_in_ticket_field_lists(self) -> None:
        for k in (*tp.APPETITE_SUBSCORE_FIELDS, "appetite_source"):
            self.assertIn(k, ticket.FRONT_MATTER_FIELD_ORDER)
            self.assertIn(k, ticket.OPTIONAL_FRONT_MATTER)

    def test_fields_in_adr_registry(self) -> None:
        adr = next((REPO / "architecture" / "adr").glob("ORG-021-*.md")).read_text()
        for k in (*tp.APPETITE_SUBSCORE_FIELDS, "appetite_source"):
            self.assertTrue(re.search(r"\{field: %s," % k, adr), k)


if __name__ == "__main__":
    unittest.main()
