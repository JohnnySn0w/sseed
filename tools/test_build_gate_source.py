"""Every verdict carries a non-null `source` (review R1 #6)."""
from __future__ import annotations

import io
import json
import os
import unittest
from unittest import mock

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import SEAT, GateCase, parse_verdict


class SourceFieldTest(GateCase):
    def test_parse_refusal_source_follows_stdin(self):
        rc, out, _ = self.gate(f"run r --base {self.sha} -- test --config x")
        self.assertEqual((rc, parse_verdict(out)["source"]), (64, "remote"))  # stdin empty
        rc, out, _ = self.gate(f"run r --base {self.sha} -- test --config x", stdin=b"not-empty")
        self.assertEqual((rc, parse_verdict(out)["source"]), (64, "bundle"))  # stdin non-empty

    def test_refused_after_parse_keeps_the_source(self):
        rc, out, _ = self.run_gate("test", base="f" * 40)  # unknown sha, no bundle
        self.assertEqual(parse_verdict(out)["source"], "remote")
        rc, out, _ = self.run_gate("test", stdin=b"garbage")  # bad bundle
        self.assertEqual((rc, parse_verdict(out)["source"]), (64, "bundle"))

    def test_internal_error_verdict_has_a_source(self):
        job = self.job()
        info = bg.BundleInfo(self.sha, "b" * 40, "refs/heads/snap")
        for i, (inf, want) in enumerate(((None, "remote"), (info, "bundle"))):
            run_dir = self.private_dirs(os.path.join(self.runs_dir(), f"20261124T00000{i}Z-aaaaaaaa"))
            with mock.patch.object(bg, "execute_job", side_effect=RuntimeError("boom")):
                bg.supervise(self.cfg, SEAT, job, inf, run_dir, os.path.basename(run_dir), 0.0, "/nonexistent")
            v = json.load(open(os.path.join(run_dir, "verdict.json")))
            self.assertEqual((v["detail"], v["source"]), ("internal-error", want))

    def test_supervisor_died_verdict_has_a_source(self):
        for rid, jobjson, want in (("20261124T000000Z-deadbeef", None, "remote"),
                                   ("20261124T000001Z-deadbeef", {"source": "bundle"}, "bundle"),
                                   ("20261124T000002Z-deadbeef", {"source": "remote"}, "remote")):
            d = self.private_dirs(os.path.join(self.runs_dir(), rid))
            open(os.path.join(d, "run.lock"), "w").close()
            if jobjson:
                open(os.path.join(d, "job.json"), "w").write(json.dumps(jobjson))
            rc, out, _ = self.gate(f"logs {rid} --follow")
            v = parse_verdict(out)
            self.assertEqual((v["detail"], v["source"]), ("supervisor-died", want))

    def test_no_verdict_ever_has_a_null_source(self):
        v = bg.make_verdict("x", "refused", 64)
        self.assertEqual(v["source"], "remote")
        rc, out, _ = self.run_gate("release")
        self.assertEqual(parse_verdict(out)["source"], "remote")


if __name__ == "__main__":
    unittest.main()
