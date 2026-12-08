#!/usr/bin/env python3
"""T-6630: the TUI-wedge detector and sampler must measure the freeze from the ACTIVE
runtime's session log, never from a frozen predecessor's.

Fakes only: harness_idle's FakeReader keyed by synthetic paths, a patched seat reader,
patched pane probes. Nothing here reads a seat home or /tmp."""
from __future__ import annotations

import io
import json
import sys
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import tools.activity_monitor as am  # noqa: E402
import tools.tui_wedge_sampler as tws  # noqa: E402
from tools.test_harness_idle import (  # noqa: E402
    HOME, PDIR, PERSONAS, SESS, FakeReader, runtime_json)

NOW = int(time.time())


class _FrozenClock(unittest.TestCase):
    """T-6267: the fixtures are aged relative to NOW, taken at IMPORT. A full unittest discovery
    runs this module ~30 min after import, so an unfrozen clock aged every log past the 1800s
    threshold and the not-a-wedge tests fired. Freeze time.time at NOW for each test."""

    def setUp(self):
        super().setUp()
        clock = patch("time.time", return_value=float(NOW))
        clock.start()
        self.addCleanup(clock.stop)
STARTED = datetime.fromtimestamp(NOW - 7200, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_D = datetime.fromtimestamp(NOW, tz=timezone.utc)
ROLLOUT = f"{SESS}/{_D:%Y}/{_D:%m}/{_D:%d}/rollout-{_D:%Y-%m-%dT%H-%M-%S}-0aaa0000-0000-7000-8000-000000000001.jsonl"
META = json.dumps({"type": "session_meta", "payload": {"id": "s1", "thread_source": "user"}}) + "\n"
CLAUDE_LOG = f"{PDIR}/66c41242-708a-4b2d-8f1e-4654544c95bb.jsonl"
CFG = {"tmux_target_pane": "x:0", "sudo_user": "seat", "jsonl_dir": PDIR, "agent": "seat"}


def seat(harness, *, claude_age, codex_age, started=STARTED):
    """Reader for a seat running `harness`; logs aged `*_age` seconds (None = absent)."""
    files = {f"{PERSONAS}/seat/runtime-controller/runtime.json": (0, runtime_json(harness, started))}
    if claude_age is not None:
        files[CLAUDE_LOG] = (NOW - claude_age, '{"type":"user"}\n')
    if codex_age is not None:
        files[ROLLOUT] = (NOW - codex_age, META)
    return FakeReader(files)


RT = f"{PERSONAS}/seat/runtime-controller/runtime.json"


class FlakyRuntimeJson:
    """Reviewer's reader: runtime.json reads fine ONCE, then fails (transient sudo failure)."""

    def __init__(self, inner):
        self.inner, self.reads = inner, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def read_text_head(self, account, path, n):
        if path.endswith("runtime.json"):
            self.reads += 1
            if self.reads > 1:
                return None
        return self.inner.read_text_head(account, path, n)


class DeadReader:
    """sudo broken wholesale: every read/list fails (None), nothing is provably absent."""

    def __getattr__(self, name):
        return lambda *a, **k: None


def corrupt_runtime(base):
    base.files[RT] = (0, "{not json")
    return base


def absent_runtime(claude_age):
    """claude seat, no runtime.json; the persona dir exists (claude cache) and lists fine."""
    return FakeReader({f"{PERSONAS}/seat/active-runtime.json": (0, json.dumps({"runtime": "claude/x"})),
                       CLAUDE_LOG: (NOW - claude_age, '{"type":"user"}\n')})


def missing_persona_runtime(claude_age):
    """Legacy claude seat: personas root exists, but this seat has no persona directory."""
    return FakeReader({
        f"{PERSONAS}/other/runtime-controller/runtime.json":
            (0, runtime_json("codex", STARTED)),
        CLAUDE_LOG: (NOW - claude_age, '{"type":"user"}\n'),
    })


class _Probes:
    """Every non-freeze gate says 'no known cause, pane animating'."""

    def __enter__(self):
        self.ps = [patch.object(am, "_session_cap_modal", return_value=None),
                   patch.object(am, "_session_cap_state", return_value=None),
                   patch.object(am, "_session_cyber_blocked", return_value=False),
                   patch.object(am, "_background_agent_running", return_value=False),
                   patch.object(am, "pane_is_animating", return_value=True)]
        for p in self.ps:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self.ps:
            p.stop()


def wedge(reader, legacy_mtime=None):
    legacy = patch.object(am, "liveness_jsonl_mtime", return_value=legacy_mtime)
    with _Probes(), patch.object(am, "_seat_reader", return_value=reader), legacy as lm:
        out = io.StringIO()
        with redirect_stdout(out):
            res = am.check_tui_wedge(dict(CFG), 1800, 0)
    return res, lm, out.getvalue()


class CheckTuiWedgeAfterSwap(_FrozenClock):
    def test_codex_live_with_stale_claude_jsonl_is_not_a_wedge(self):
        # THE T-6630 regression: frozen predecessor Claude JSONL, fresh Codex rollout.
        (fired, reason), lm, _ = wedge(seat("codex", claude_age=99000, codex_age=20),
                                       legacy_mtime=NOW - 99000)
        self.assertFalse(fired, reason)
        lm.assert_not_called()  # the Claude log is never consulted for a codex seat

    def test_codex_live_with_frozen_codex_rollout_still_fires(self):
        (fired, reason), _, _ = wedge(seat("codex", claude_age=None, codex_age=3600))
        self.assertTrue(fired, reason)

    def test_claude_live_with_stale_codex_rollout_is_not_a_wedge(self):
        # reverse swap: the stale rollout is older than the claude runtime start
        (fired, reason), lm, _ = wedge(
            seat("claude", claude_age=20, codex_age=99000), legacy_mtime=NOW - 20)
        self.assertFalse(fired, reason)

    def test_claude_only_behaviour_unchanged_frozen_claude_fires(self):
        (fired, _), lm, _ = wedge(seat("claude", claude_age=3600, codex_age=None),
                                  legacy_mtime=NOW - 3600)
        self.assertTrue(fired)
        lm.assert_called_once()

    def test_unresolvable_active_log_is_unknown_not_frozen_and_is_logged(self):
        (fired, reason), lm, out = wedge(seat("codex", claude_age=99000, codex_age=None),
                                         legacy_mtime=NOW - 99000)
        self.assertFalse(fired)
        self.assertIn("unknown", reason.lower())
        self.assertNotIn("frozen", reason.split("unknown")[0])
        self.assertIn("agent=seat", out)  # the reason went through _log
        lm.assert_not_called()

    def test_codex_rollout_older_than_runtime_start_is_unknown(self):
        (fired, reason), _, _ = wedge(seat("codex", claude_age=None, codex_age=99000))
        self.assertFalse(fired)
        self.assertIn("unknown", reason.lower())

    def test_unknown_harness_is_unknown(self):
        (fired, reason), _, _ = wedge(seat("hermes", claude_age=99000, codex_age=None))
        self.assertFalse(fired)

    # ---- REBOUND: resolve ONCE; unreadable != absent ----
    def test_flaky_second_runtime_read_cannot_fall_back_to_the_predecessor_log(self):
        flaky = FlakyRuntimeJson(seat("codex", claude_age=99000, codex_age=20))
        (fired, reason), lm, _ = wedge(flaky, legacy_mtime=NOW - 99000)
        self.assertFalse(fired, reason)
        self.assertEqual(flaky.reads, 1)  # exactly one runtime.json lookup per check
        lm.assert_not_called()

    def test_runtime_json_unreadable_is_unknown_no_fire(self):
        for reader in (DeadReader(), corrupt_runtime(seat("codex", claude_age=99000, codex_age=20))):
            (fired, reason), lm, out = wedge(reader, legacy_mtime=NOW - 99000)
            self.assertFalse(fired, reason)
            self.assertIn("UNKNOWN", reason)
            self.assertIn("unreadable", out)
            lm.assert_not_called()

    def test_runtime_json_absent_on_claude_seat_keeps_legacy_and_fires(self):
        (fired, reason), lm, _ = wedge(absent_runtime(3600), legacy_mtime=NOW - 3600)
        self.assertTrue(fired, reason)
        lm.assert_called_once()

    def test_missing_persona_dir_keeps_legacy_wedge_detection(self):
        (fired, reason), lm, _ = wedge(missing_persona_runtime(3600),
                                       legacy_mtime=NOW - 3600)
        self.assertTrue(fired, reason)
        lm.assert_called_once()


class SamplerAfterSwap(_FrozenClock):
    def _sample(self, reader):
        cfg = {"tmux_target_pane": "p", "sudo_user": "seat", "jsonl_dir": PDIR}
        with patch.object(tws.getpass, "getuser", return_value="someone"), \
             patch.object(tws, "capture_pane", return_value="x"), \
             patch.object(tws.activity_monitor, "_seat_reader", return_value=reader), \
             patch.object(tws, "jsonl_turn_signal", return_value=NOW - 99000):
            return tws.sample_agent("seat", cfg)

    def test_codex_live_samples_the_rollout_not_the_stale_claude_jsonl(self):
        rec = self._sample(seat("codex", claude_age=99000, codex_age=20))
        self.assertEqual(rec["mtime"], NOW - 20)

    def test_unresolvable_samples_None_never_the_predecessor_mtime(self):
        rec = self._sample(seat("codex", claude_age=99000, codex_age=None))
        self.assertIsNone(rec["mtime"])

    def test_claude_live_keeps_the_legacy_signal(self):
        rec = self._sample(seat("claude", claude_age=99000, codex_age=None))
        self.assertEqual(rec["mtime"], NOW - 99000)

    def test_flaky_second_runtime_read_still_samples_the_codex_rollout(self):
        flaky = FlakyRuntimeJson(seat("codex", claude_age=99000, codex_age=20))
        rec = self._sample(flaky)
        self.assertEqual(rec["mtime"], NOW - 20)
        self.assertEqual(flaky.reads, 1)

    def test_runtime_json_unreadable_samples_None_not_the_claude_signal(self):
        for reader in (DeadReader(), corrupt_runtime(seat("codex", claude_age=99000, codex_age=20))):
            self.assertIsNone(self._sample(reader)["mtime"])

    def test_runtime_json_absent_on_claude_seat_keeps_the_legacy_signal(self):
        self.assertEqual(self._sample(absent_runtime(99000))["mtime"], NOW - 99000)

    def test_missing_persona_dir_keeps_the_legacy_signal(self):
        self.assertEqual(self._sample(missing_persona_runtime(99000))["mtime"], NOW - 99000)


if __name__ == "__main__":
    unittest.main()
