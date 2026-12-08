"""T-6118 PR-0: the real-state tripwire's snapshot/diff logic (tools/_real_state_tripwire.py).

Tmp fixtures only: nothing here reads the seat's real state (the conftest hook that applies
the tripwire to the real roots is exercised by every pytest run, not re-tested here).
"""
from __future__ import annotations

import importlib
import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from tools import _real_state_tripwire as tw


def _session(day_dir: Path, stem: str, handoff: str) -> Path:
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / f"{stem}.session.json"
    path.write_text(json.dumps({"handoff_file": handoff}), encoding="utf-8")
    return path


def _sent_record(index: int) -> dict:
    return {
        "digest": f"{index:064x}",
        "id": f"message-{index}",
        "recipient": "orchestrator",
        "sender": "mason",
        "sender_session": None,
        "subject": f"subject {index}",
        "supersedes": None,
        "ts_ns": 1_795_000_000_000_000_000 + index,
    }


def _append_sent(path: Path, record: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


class SnapshotDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        roots = tw.real_roots(self.home)
        self.chron, self.pers = roots["chronicle"], roots["personas"]
        self.export = self.home / "chronicle-export"  # a tmp stand-in for the REAL /var/lib export root

    def _snap(self, persona: str | None = None) -> dict:
        return tw.take_snapshot(self.home, persona=persona or "", export_root=self.export)

    def test_roots_are_under_given_home(self) -> None:
        self.assertEqual(self.chron, self.home / ".local/state/pantheon/chronicle")
        self.assertEqual(self.pers, self.home / ".local/state/pantheon/personas")

    def test_absent_roots_snapshot_empty_and_diff_clean(self) -> None:
        before = self._snap()
        self.assertEqual(before, {"personas": {}, "chronicle": {}, "export": {}, "sent": {}})
        self.assertEqual(tw.diff(before, self._snap()), [])

    def test_sent_ledger_valid_live_creation_and_append_are_ignored(self) -> None:
        before = self._snap()
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        _append_sent(ledger, _sent_record(1))
        self.assertEqual(tw.diff(before, self._snap()), [])

        before = self._snap()
        _append_sent(ledger, _sent_record(2))
        self.assertEqual(tw.diff(before, self._snap()), [])

    def test_sent_ledger_rewrite_truncate_and_delete_remain_guarded(self) -> None:
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        _append_sent(ledger, _sent_record(1))
        _append_sent(ledger, _sent_record(2))
        before = self._snap()

        ledger.write_text(json.dumps(_sent_record(9), sort_keys=True) + "\n", encoding="utf-8")
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

        ledger.write_text("", encoding="utf-8")
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

        ledger.unlink()
        self.assertEqual(tw.diff(before, self._snap()), ["removed  sent/sent.jsonl"])

    def test_sent_ledger_malformed_or_schema_drift_append_remains_guarded(self) -> None:
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        _append_sent(ledger, _sent_record(1))
        before = self._snap()

        with ledger.open("a", encoding="utf-8") as handle:
            handle.write("not-json\n")
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

        ledger.write_text(json.dumps(_sent_record(1), sort_keys=True) + "\n", encoding="utf-8")
        before = self._snap()
        drift = {**_sent_record(2), "unexpected": True}
        _append_sent(ledger, drift)
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

    def test_sent_ledger_invalid_baseline_then_valid_prefix_rewrite_is_guarded(self) -> None:
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        _append_sent(ledger, _sent_record(1))
        _append_sent(ledger, _sent_record(2))
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write("not-json\n")
        before = self._snap()

        ledger.write_text(
            json.dumps(_sent_record(1), sort_keys=True) + "\n"
            + json.dumps(_sent_record(2), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _append_sent(ledger, _sent_record(3))
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

    def test_sent_ledger_empty_creation_incomplete_tail_and_symlink_remain_guarded(self) -> None:
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        ledger.parent.mkdir(parents=True)
        before = self._snap()

        ledger.touch()
        self.assertEqual(tw.diff(before, self._snap()), ["added    sent/sent.jsonl"])

        ledger.write_text(json.dumps(_sent_record(1), sort_keys=True), encoding="utf-8")
        self.assertEqual(tw.diff(before, self._snap()), ["added    sent/sent.jsonl"])

        ledger.unlink()
        target = self.home / "outside-sent-ledger"
        target.write_text(json.dumps(_sent_record(1), sort_keys=True) + "\n", encoding="utf-8")
        ledger.symlink_to(target)
        self.assertEqual(tw.diff(before, self._snap()), ["added    sent/sent.jsonl"])

    def test_sent_ledger_snapshot_survives_module_reload(self) -> None:
        ledger = self.home / ".local/state/pantheon/sent.jsonl"
        _append_sent(ledger, _sent_record(1))
        before = self._snap()
        reloaded = importlib.reload(tw)
        self.assertIs(reloaded, tw)
        # Unchanged ledger: baseline from before the reload equals a post-reload snapshot.
        self.assertEqual(tw.diff(before, self._snap()), [])
        # A valid append after the reload is still normalized.
        _append_sent(ledger, _sent_record(2))
        self.assertEqual(tw.diff(before, self._snap()), [])
        # A rewrite after the reload still fails closed.
        ledger.write_text(json.dumps(_sent_record(9), sort_keys=True) + "\n", encoding="utf-8")
        self.assertEqual(tw.diff(before, self._snap()), ["changed  sent/sent.jsonl"])

    def test_sent_record_schema_rejects_type_confusion(self) -> None:
        valid = _sent_record(1)
        self.assertTrue(tw._valid_sent_record((json.dumps(valid) + "\n").encode()))
        mutations = (
            {**valid, "ts_ns": True},
            {**valid, "digest": "A" * 64},
            {**valid, "id": ""},
            {**valid, "sender_session": 7},
            {**valid, "subject": ["not", "text"]},
            {key: value for key, value in valid.items() if key != "supersedes"},
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.assertFalse(tw._valid_sent_record((json.dumps(mutation) + "\n").encode()))

    def test_added_changed_removed_are_reported(self) -> None:
        f = self.pers / "x" / "runtime-controller" / "a.json"
        f.parent.mkdir(parents=True)
        f.write_text("1")
        gone = self.chron / "y" / "index.md"
        gone.parent.mkdir(parents=True)
        gone.write_text("old")
        before = self._snap()
        f.write_text("22")  # size change
        gone.unlink()
        (self.pers / "recovery").mkdir()
        lines = tw.diff(before, self._snap())
        self.assertIn("changed  personas/x/runtime-controller/a.json", lines)
        self.assertIn("removed  chronicle/y/index.md", lines)
        self.assertIn("added    personas/recovery", lines)

    def test_mtime_only_change_is_reported(self) -> None:
        f = self.pers / "x" / "a.json"
        f.parent.mkdir(parents=True)
        f.write_text("1")
        before = self._snap()
        st = os.stat(f)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        self.assertEqual(tw.diff(before, self._snap()), ["changed  personas/x/a.json"])

    def test_own_persona_personas_subtree_is_ignored_but_others_are_guarded(self) -> None:
        own = self.pers / "artisan" / "runtime-controller"
        own.mkdir(parents=True)
        (own / "runtime.json").write_text("{}")
        before = self._snap("artisan")
        (own / "runtime.json").write_text('{"live": true}')  # the live controller, legitimate
        (own / "new.json").write_text("{}")
        self.assertEqual(tw.diff(before, self._snap("artisan")), [])
        (self.pers / "recovery" / "runtime-controller").mkdir(parents=True)  # fixture leak
        self.assertEqual(
            tw.diff(before, self._snap("artisan")),
            ["added    personas/recovery", "added    personas/recovery/runtime-controller"],
        )

    def test_own_controller_policyskip_churn_is_ignored_but_other_root_files_are_guarded(self) -> None:
        """The live controller owns ``<own>.policyskip.json`` beside the persona dirs.

        It may create, rewrite, or remove that counter while pytest runs.  The session
        snapshot must ignore only that one volatile own-seat file; arbitrary root-level
        residue remains visible.
        """
        self.pers.mkdir(parents=True)
        own = self.pers / "artisan.policyskip.json"
        own.write_text('{"reason":"backoff","count":1,"since":"2026-11-05T00:00:00Z"}')
        before = self._snap("artisan")
        own.write_text('{"reason":"backoff","count":2,"since":"2026-11-05T00:00:00Z"}')
        self.assertEqual(tw.diff(before, self._snap("artisan")), [])
        own.unlink()
        self.assertEqual(tw.diff(before, self._snap("artisan")), [])

        # A child process does not inherit the in-process I/O monkeypatch.  The
        # snapshot layer must therefore still reject non-controller residue at the
        # otherwise volatile filename.
        own.write_text("test-owned residue")
        self.assertEqual(
            tw.diff(before, self._snap("artisan")),
            ["changed  personas/artisan.policyskip.json"],
        )
        own.unlink()

        (self.pers / "artisan.test-residue.json").write_text("fixture leak")
        self.assertEqual(
            tw.diff(before, self._snap("artisan")),
            ["added    personas/artisan.test-residue.json"],
        )

    def test_other_persona_policyskip_is_not_exempt(self) -> None:
        self.pers.mkdir(parents=True)
        before = self._snap("artisan")
        (self.pers / "recovery.policyskip.json").write_text("fixture leak")
        self.assertEqual(
            tw.diff(before, self._snap("artisan")),
            ["added    personas/recovery.policyskip.json"],
        )

    def test_own_policyskip_normalization_requires_exact_bounded_regular_schema(self) -> None:
        self.pers.mkdir(parents=True)
        own = self.pers / "artisan.policyskip.json"
        before = self._snap("artisan")  # absent and valid controller state share one marker
        invalid = (
            "not json",
            "[]",
            '{"reason":"backoff","count":true,"since":"2026-11-05T00:00:00Z"}',
            '{"reason":"backoff","count":0,"since":"2026-11-05T00:00:00Z"}',
            '{"reason":"backoff","count":1,"since":"not-a-time"}',
            '{"reason":"backoff","count":1,"since":"2026-11-05T00:00:00Z","x":1}',
            "x" * 4097,
        )
        for raw in invalid:
            with self.subTest(raw=raw[:60]):
                own.write_text(raw)
                self.assertEqual(
                    tw.diff(before, self._snap("artisan")),
                    ["changed  personas/artisan.policyskip.json"],
                )
                own.unlink()

        target = self.pers / "valid-target.json"
        target.write_text('{"reason":"backoff","count":1,"since":"2026-11-05T00:00:00Z"}')
        own.symlink_to(target)
        self.assertEqual(
            tw.diff(before, self._snap("artisan")),
            ["added    personas/valid-target.json", "changed  personas/artisan.policyskip.json"],
        )

    def test_policy_skip_reader_handles_short_reads_and_atomic_clear_race(self) -> None:
        self.pers.mkdir(parents=True)
        own = self.pers / "artisan.policyskip.json"
        own.write_text('{"reason":"backoff","count":1,"since":"2026-11-05T00:00:00Z"}')
        real_read = os.read
        with mock.patch.object(tw.os, "read", side_effect=lambda fd, n: real_read(fd, min(n, 2))):
            self.assertIs(tw._controller_policy_skip_state(own), True)
        with mock.patch.object(tw.os, "open", side_effect=FileNotFoundError):
            self.assertIsNone(tw._controller_policy_skip_state(own))

    def test_own_chronicle_subtree_ignored_except_tmp_handoff_sessions(self) -> None:
        day = self.chron / "recovery" / "2026-11-04"
        _session(day, "2026-11-04T000000Z-real", "/home/agent-recovery/HANDOFF.md")
        before = self._snap("recovery")
        # a live seat archiving its own real session: not a finding
        _session(day, "2026-11-04T010000Z-real2", "/home/agent-recovery/HANDOFF.md")
        (self.chron / "recovery" / "index.md").write_text("- x\n")
        self.assertEqual(tw.diff(before, self._snap("recovery")), [])
        # a fixture session (handoff under /tmp) in the own subtree IS a finding
        leaked = _session(day, "2026-11-04T020000Z-rt-leak", "/tmp/tmpabc123/HANDOFF.md")
        self.assertEqual(tw.diff(before, self._snap("recovery")),
                         [f"added    chronicle/recovery/2026-11-04/{leaked.name}"])

    def test_non_own_chronicle_dir_fully_guarded(self) -> None:
        before = self._snap("artisan")
        _session(self.chron / "recovery" / "2026-11-04", "s", "/home/x/HANDOFF.md")
        self.assertTrue(tw.diff(before, self._snap("artisan")))

    def test_unresolved_own_persona_excludes_nothing(self) -> None:
        (self.pers / "artisan").mkdir(parents=True)
        before = self._snap()
        (self.pers / "artisan" / "x").write_text("1")
        self.assertEqual(tw.diff(before, self._snap()),
                         ["added    personas/artisan/x"])

    def test_export_tree_changes_are_reported_except_own_seat_and_ingested(self) -> None:
        for name in ("artisan", ".ingested", "recovery"):
            (self.export / name / "2026-11-04").mkdir(parents=True)
        before = self._snap("artisan")
        (self.export / "artisan" / "2026-11-04" / "a.md").write_text("own seat: exempt")
        (self.export / ".ingested" / "2026-11-04" / "r.json").write_text("receipt: exempt")
        self.assertEqual(tw.diff(before, self._snap("artisan")), [])
        (self.export / "recovery" / "2026-11-04" / "leak.md").write_text("another seat: a leak")
        self.assertEqual(tw.diff(before, self._snap("artisan")), ["added    export/recovery/2026-11-04/leak.md"])

    def test_concurrent_foreign_export_is_ignored_but_same_uid_leak_is_guarded(self) -> None:
        """A real other-seat exporter may land a record during this test session.

        The production exporter runs in a concurrent thread here and hardlinks the same
        three record kinds observed in T-7298.  Patching only the detector's final uid
        comparison models that writer as another account; the unpatched assertion proves
        identical bytes owned by the test uid remain findings.
        """
        from tools import chronicle_export

        seat = self.export / "specialist"
        seat.mkdir(parents=True)
        stem = "2026-11-25T162001.596088Z-planned-runtime-swap"
        sources = []
        for suffix, content in (
            (".md", "handoff"),
            (".summary.md", "summary"),
            (".session.json", "{}"),
        ):
            source = self.home / f"{stem}{suffix}"
            source.write_text(content)
            sources.append(source)

        before = self._snap("artisan")
        outcomes = []
        writer = threading.Thread(
            target=lambda: outcomes.append(chronicle_export.export_files(
                sources, root=self.export, seat="specialist", date="2026-11-25",
            ))
        )
        writer.start()
        writer.join(timeout=5)
        self.assertFalse(writer.is_alive())
        self.assertEqual(outcomes[0].status, chronicle_export.STATUS_EXPORTED)
        after = self._snap("artisan")

        same_uid_findings = tw.diff(before, after)
        self.assertEqual(len(same_uid_findings), 4)  # date dir plus three files
        detector_uid = os.geteuid() + 1
        with mock.patch.object(tw.os, "geteuid", return_value=detector_uid):
            self.assertEqual(tw.diff(before, after), [])

    def test_foreign_export_exception_is_narrow_to_exact_record_grammar(self) -> None:
        foreign_uid = os.geteuid() + 1
        regular = (1, 1, stat.S_IFREG, foreign_uid)
        directory = (None, None, stat.S_IFDIR, foreign_uid)
        symlink = (1, 1, stat.S_IFLNK, foreign_uid)
        before = {"export": {}}
        after = {"export": {
            "specialist": directory,  # provisioning a new seat is not a session export
            "specialist/2026-11-25/not-a-record.md": regular,
            "specialist/2026-11-24/2026-11-25T162001Z-wrong-date.md": regular,
            "specialist/2026-11-25/2026-11-25T162001Z-link.md": symlink,
        }}

        self.assertEqual(tw.diff(before, after), [
            "added    export/specialist",
            "added    export/specialist/2026-11-24/2026-11-25T162001Z-wrong-date.md",
            "added    export/specialist/2026-11-25/2026-11-25T162001Z-link.md",
            "added    export/specialist/2026-11-25/not-a-record.md",
        ])

    def test_other_seat_pruner_shaped_file_removals_are_ignored(self) -> None:
        """A concurrent seat timer may unlink only its dated Chronicle record files."""
        day = self.export / "recovery" / "2026-11-04"
        day.mkdir(parents=True)
        stem = "2026-11-04T123456Z-session"
        names = (
            f"{stem}.md",
            f"{stem}.summary.md",
            f"{stem}.transcript.jsonl.gz",
            f"{stem}.transcript.jsonl.1.gz",
            f"{stem}.session.json",
        )
        for name in names:
            (day / name).write_text(name)
        before = self._snap("artisan")
        for name in names:
            (day / name).unlink()
        self.assertEqual(tw.diff(before, self._snap("artisan")), [])

    def test_export_prune_normalization_keeps_non_pruner_changes_visible(self) -> None:
        day = self.export / "recovery" / "2026-11-04"
        day.mkdir(parents=True)
        stem = "2026-11-04T123456Z-session"
        changed = day / f"{stem}.md"
        malformed = day / "not-a-record.md"
        wrong_date = day / "2026-11-03T123456Z-session.session.json"
        target = self.home / "symlink-target"
        link = day / f"{stem}.session.json"
        changed.write_text("one")
        malformed.write_text("remove me")
        wrong_date.write_text("valid record shape, wrong date directory")
        target.write_text("target")
        link.symlink_to(target)
        before = self._snap("artisan")

        changed.write_text("a different size")
        malformed.unlink()
        wrong_date.unlink()
        link.unlink()
        added = day / "2026-11-04T234500Z-new.session.json"
        added.write_text("added")

        self.assertEqual(tw.diff(before, self._snap("artisan")), [
            f"added    export/recovery/2026-11-04/{added.name}",
            f"changed  export/recovery/2026-11-04/{changed.name}",
            f"removed  export/recovery/2026-11-04/{wrong_date.name}",
            f"removed  export/recovery/2026-11-04/{link.name}",
            f"removed  export/recovery/2026-11-04/{malformed.name}",
        ])

    def test_t6155_own_seat_exemption_is_exact_not_prefix_or_sibling(self) -> None:
        for name in ("artisan", "artisan2", "artisan-old", "artisan.bak", "xatlas"):
            (self.export / name / "2026-11-04").mkdir(parents=True)
        before = self._snap("artisan")
        for name in ("artisan", "artisan2", "artisan-old", "artisan.bak", "xatlas"):
            (self.export / name / "2026-11-04" / "a.md").write_text("x")
        self.assertEqual(tw.diff(before, self._snap("artisan")), [
            "added    export/artisan-old/2026-11-04/a.md",
            "added    export/artisan.bak/2026-11-04/a.md",
            "added    export/artisan2/2026-11-04/a.md",
            "added    export/xatlas/2026-11-04/a.md",
        ])

    def test_t6155_own_seat_name_is_exempt_only_as_a_real_directory(self) -> None:
        """A symlink (or a plain file) planted at the own seat's name is not the seat's export dir:
        it is guarded, so swapping the dir for a link elsewhere is reported."""
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.export.mkdir()
        before = self._snap("artisan")
        os.symlink(elsewhere, self.export / "artisan")
        self.assertEqual(tw.diff(before, self._snap("artisan")), ["added    export/artisan"])
        (self.export / "artisan").unlink()
        (self.export / "artisan").write_text("a file, not the seat dir")
        self.assertEqual(tw.diff(before, self._snap("artisan")), ["added    export/artisan"])

    def test_t6155_symlinked_dirs_are_recorded_not_dropped(self) -> None:
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (self.export / "recovery").mkdir(parents=True)
        before = self._snap("artisan")
        os.symlink(elsewhere, self.export / "recovery" / "2026-11-04")
        self.assertEqual(tw.diff(before, self._snap("artisan")), ["added    export/recovery/2026-11-04"])

    def test_t6155_malformed_own_names_exempt_nothing(self) -> None:
        for bad in ("", ".", "..", "a/b", "a\x00b"):
            self.assertEqual(tw._exact_skip_names(self.export, [bad]), set(), bad)

    def test_export_snapshot_of_an_absent_or_unreadable_root_is_empty(self) -> None:
        self.assertEqual(self._snap()["export"], {})
        self.export.mkdir()
        self.export.chmod(0)
        try:
            self.assertEqual(self._snap()["export"], {})
        finally:
            self.export.chmod(0o700)

    def test_default_export_snapshot_reads_the_real_constant_not_the_env_root(self) -> None:
        from tools import chronicle_export as cx

        # T-6267: set the env root here; under plain unittest discovery conftest.py never runs.
        env_root = Path(self._tmp.name) / "chronicle-export-env-root"
        seen = []
        with mock.patch.dict(os.environ, {"PANTHEON_CHRONICLE_EXPORT_ROOT": str(env_root)}), \
             mock.patch.object(tw, "snapshot_root", side_effect=lambda root, **kw: seen.append(root) or {}):
            tw.take_snapshot(self.home, persona="x")
        self.assertIn(cx.DEFAULT_EXPORT_ROOT, seen)
        self.assertNotIn(env_root, seen)

    def test_symlinks_are_not_followed(self) -> None:
        target = Path(self._tmp.name) / "elsewhere"
        target.mkdir()
        self.pers.mkdir(parents=True)
        os.symlink(target, self.pers / "link")
        before = self._snap()
        (target / "f").write_text("1")  # behind the link: must not be seen
        self.assertEqual(tw.diff(before, self._snap()), [])

    def test_real_home_is_the_passwd_home_not_HOME(self) -> None:
        saved = os.environ.get("HOME")
        os.environ["HOME"] = "/nonexistent-home-for-test"
        try:
            self.assertNotEqual(tw.real_home(), Path("/nonexistent-home-for-test"))
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved


def _loaded_conftest():
    for name in ("tools.conftest", "conftest"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "pytest_sessionfinish"):
            return module
    return None


class SessionFinishHookTests(unittest.TestCase):
    """The conftest hook, with the snapshots stubbed (no real-state reads). Skipped under plain
    unittest, where conftest is not loaded."""

    def setUp(self) -> None:
        self.conftest = _loaded_conftest()
        if self.conftest is None:
            self.skipTest("tools/conftest.py not loaded (plain unittest)")

    def _run(self, baseline, after, *, worker=False, env="") -> int:
        session = types.SimpleNamespace(exitstatus=0, config=types.SimpleNamespace())
        if worker:
            session.config.workerinput = {}
        with mock.patch.object(self.conftest, "_REAL_STATE_BASELINE", baseline), \
                mock.patch.object(tw, "take_snapshot", return_value=after), \
                mock.patch.dict(os.environ, {"PANTHEON_REAL_STATE_TRIPWIRE": env} if env else {}), \
                mock.patch("sys.stderr"):
            self.conftest.pytest_sessionfinish(session, 0)
        return int(session.exitstatus)

    def test_unchanged_state_keeps_exit_status(self) -> None:
        snap = {"personas": {"a": (1, 1)}, "chronicle": {}}
        self.assertEqual(self._run(snap, dict(snap)), 0)

    def test_changed_state_fails_the_session(self) -> None:
        before = {"personas": {}, "chronicle": {}}
        after = {"personas": {"recovery": (None, None)}, "chronicle": {}}
        self.assertEqual(self._run(before, after), 1)

    def test_warn_mode_reports_without_failing(self) -> None:
        before = {"personas": {}, "chronicle": {}}
        after = {"personas": {"recovery": (None, None)}, "chronicle": {}}
        self.assertEqual(self._run(before, after, env="warn"), 0)

    def test_xdist_worker_does_not_check(self) -> None:
        before = {"personas": {}, "chronicle": {}}
        after = {"personas": {"recovery": (None, None)}, "chronicle": {}}
        self.assertEqual(self._run(before, after, worker=True), 0)

    def test_no_baseline_means_no_check(self) -> None:
        self.assertEqual(self._run(None, {"personas": {"x": (1, 1)}, "chronicle": {}}), 0)


if __name__ == "__main__":
    unittest.main()
