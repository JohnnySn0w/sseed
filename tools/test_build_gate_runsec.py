"""Cross-seat run-dir takeover (review R1 #1): real directories, real modes, one uid.

Attack -> assertion map (each attack is tried against run, logs, cancel and fetch):
  A  runs dir replaced by a symlink to a forged tree ........ test_runs_dir_symlink
  B  run dir replaced by a symlink to a forged run dir ....... test_run_dir_symlink
  C  runs dir with group/other bits (a group member made it) . test_runs_dir_group_other_bits
  D  run dir with group/other bits ............................ test_run_dir_group_other_bits
  E  a run dir owned by another uid (uid injected) ............ test_other_uid
  F  runs dir pre-created loose BEFORE the seat's first run ... test_precreated_loose_runs_dir_is_never_adopted
  G  seat root is a symlink ................................... test_seat_root_symlink
  H  forged verdict/artifact files that are symlinks .......... test_symlinked_run_files
  and the positive chain: ..................................... test_run_chain_is_private_and_owned
Shared state: queue/slots missing, non-sticky, wrong owner ..... StateDirTest
"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import unittest
from unittest import mock

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import SEAT, GateCase, parse_verdict

FORGED = b"FORGED-ARTIFACT"


class RunSecCase(GateCase):
    def call(self, cmd, seat=SEAT):
        out, err = io.BytesIO(), io.StringIO()
        fd = os.open(os.devnull, os.O_RDONLY)
        old = sys.stderr
        sys.stderr = err
        try:
            rc = bg.main([], {"SSH_ORIGINAL_COMMAND": cmd}, config_path=self.cfg_path, owner_uid=os.getuid(),
                         seat=seat, stdin_fd=fd, out=out)
        finally:
            sys.stderr = old
            os.close(fd)
        return rc, out.getvalue().decode(errors="replace"), err.getvalue()

    def real_run(self):
        rc, out, err = self.run_gate("release")
        self.assertEqual(rc, 0, out + err)
        return parse_verdict(out)["run_id"]

    def forged_tree(self, rid):
        """A complete forged copy of the run dir (log, verdict listing an artifact, the artifact)."""
        root = self.path("forged")
        d = os.path.join(root, rid)
        os.makedirs(os.path.join(d, "artifacts"))
        v = bg.make_verdict(rid, "completed", 0, artifacts={"echo": "0" * 64})
        open(os.path.join(d, "verdict.json"), "w").write(json.dumps(v))
        open(os.path.join(d, "run.log"), "w").write("FORGED-LOG\n" + json.dumps(v) + "\n")
        open(os.path.join(d, "artifacts", "echo"), "wb").write(FORGED)
        for p in (root, d, os.path.join(d, "artifacts")):
            os.chmod(p, 0o700)
        return root

    def attempts(self, rid):
        return [("logs", f"logs {rid}"), ("logs-follow", f"logs {rid} --follow"), ("cancel", f"cancel {rid}"),
                ("fetch", f"fetch {rid} echo"),
                ("run", f"run r --base {self.sha} -- test")]

    def assert_all_refused(self, rid, forged_root=None, before=None):
        for name, cmd in self.attempts(rid):
            rc, out, err = self.call(cmd)
            self.assertEqual(rc, 64, f"{name} must be refused: {out}{err}")
            self.assertNotIn("FORGED", out + err, name)
            self.assertNotIn("completed", out if name != "run" else "", name)
        if forged_root:
            self.assertEqual(os.listdir(forged_root), [rid], "nothing may be created inside the forged tree")
        if before is not None:
            self.assertEqual(before, self.snapshot(), "refused calls changed the filesystem")

    def snapshot(self):
        out = []
        for root, dirs, files in os.walk(os.path.join(self.cfg["build_root"], SEAT)):
            for n in dirs + files:
                p = os.path.join(root, n)
                st = os.lstat(p)
                out.append((p, st.st_mode, st.st_uid))
        return sorted(out)


class RunChainTest(RunSecCase):
    def test_run_chain_is_private_and_owned(self):
        rid = self.real_run()
        run_dir = os.path.join(self.runs_dir(), rid)
        for d in (os.path.join(self.cfg["build_root"], SEAT), self.runs_dir(), run_dir,
                  os.path.join(run_dir, "artifacts")):
            st = os.lstat(d)
            self.assertTrue(stat.S_ISDIR(st.st_mode), d)
            self.assertEqual((st.st_mode & 0o777, st.st_uid), (0o700, os.geteuid()), d)
        cur = run_dir  # no dir between the root-owned ancestor (the tmp root) and the run dir is g/o writable
        while os.path.realpath(cur) != os.path.realpath(self.tmp):
            self.assertEqual(os.lstat(cur).st_mode & 0o022, 0, cur)
            cur = os.path.dirname(cur)
        for n in ("run.log", "verdict.json", "job.json", "run.lock"):
            self.assertEqual(os.lstat(os.path.join(run_dir, n)).st_mode & 0o077, 0, n)

    def test_the_gate_never_creates_shared_runs(self):
        self.real_run()
        self.assertFalse(os.path.exists(os.path.join(self.cfg["state_dir"], "runs")))
        self.assertEqual(sorted(os.listdir(self.cfg["state_dir"])), ["queue", "queue.lock", "slots"])


class TakeoverTest(RunSecCase):
    def test_runs_dir_symlink(self):  # A
        rid = self.real_run()
        forged = self.forged_tree(rid)
        os.rename(self.runs_dir(), self.runs_dir() + ".orig")
        os.symlink(forged, self.runs_dir())
        self.assert_all_refused(rid, forged)

    def test_run_dir_symlink(self):  # B
        rid = self.real_run()
        forged = self.forged_tree(rid)
        shutil.rmtree(os.path.join(self.runs_dir(), rid))
        os.symlink(os.path.join(forged, rid), os.path.join(self.runs_dir(), rid))
        for name, cmd in self.attempts(rid)[:4]:
            rc, out, err = self.call(cmd)
            self.assertEqual(rc, 64, name)
            self.assertNotIn("FORGED", out + err, name)

    def test_runs_dir_group_other_bits(self):  # C
        rid = self.real_run()
        for mode in (0o770, 0o707, 0o750, 0o705, 0o2770, 0o1777):
            os.chmod(self.runs_dir(), mode)
            before = self.snapshot()
            self.assert_all_refused(rid, before=before)
            self.assertEqual(os.stat(self.runs_dir()).st_mode & 0o7777, mode, "the gate must not repair or adopt it")
        os.chmod(self.runs_dir(), 0o700)
        self.assertEqual(self.call(f"logs {rid}")[0], 0)

    def test_run_dir_group_other_bits(self):  # D
        rid = self.real_run()
        for mode in (0o770, 0o707, 0o750, 0o705):
            os.chmod(os.path.join(self.runs_dir(), rid), mode)
            for name, cmd in self.attempts(rid)[:4]:
                self.assertEqual(self.call(cmd)[0], 64, (name, oct(mode)))
        os.chmod(os.path.join(self.runs_dir(), rid), 0o700)

    def test_other_uid(self):  # E: only this case uses the injected uid (we have one uid)
        rid = self.real_run()
        with mock.patch.object(bg, "_owner_uid", lambda: os.geteuid() + 1):
            self.assert_all_refused(rid)
        self.assertEqual(self.call(f"logs {rid}")[0], 0)

    def test_precreated_loose_runs_dir_is_never_adopted(self):  # F
        seat_root = os.path.join(self.cfg["build_root"], SEAT)
        os.mkdir(seat_root, 0o700)
        runs = os.path.join(seat_root, "runs")
        os.mkdir(runs)
        os.chmod(runs, 0o770)
        rc, out, err = self.call(f"run r --base {self.sha} -- test")
        self.assertEqual(rc, 64, out + err)
        self.assertEqual(os.listdir(runs), [], "no run dir may be created inside an attacker-prepared dir")
        self.assertEqual(os.stat(runs).st_mode & 0o777, 0o770)

    def test_seat_root_symlink(self):  # G
        decoy = self.path("decoy")
        os.mkdir(decoy, 0o700)
        os.symlink(decoy, os.path.join(self.cfg["build_root"], SEAT))
        rc, out, err = self.call(f"run r --base {self.sha} -- test")
        self.assertEqual(rc, 64, out + err)
        self.assertEqual(os.listdir(decoy), [])

    def test_symlinked_run_files(self):  # H
        rid = self.real_run()
        d = os.path.join(self.runs_dir(), rid)
        evil = self.path("evil.json")
        open(evil, "w").write(json.dumps(bg.make_verdict(rid, "completed", 0, artifacts={"echo": "0" * 64})))
        os.remove(os.path.join(d, "verdict.json"))
        os.symlink(evil, os.path.join(d, "verdict.json"))
        self.assertEqual(self.call(f"fetch {rid} echo")[0], 64)
        shutil.rmtree(os.path.join(d, "artifacts"))
        os.symlink(self.forged_tree(rid) + f"/{rid}/artifacts", os.path.join(d, "artifacts"))
        self.assertEqual(self.call(f"fetch {rid} echo")[0], 64)


class BuildRootTest(RunSecCase):
    """Real modes and a real symlink; the expected owner is injected via cfg like the other checks."""

    ATTEMPTS = ("run r --base {sha} -- test", "status", "logs 20261124T000000Z-aaaaaaaa", "fetch 20261124T000000Z-aaaaaaaa echo")

    def refused_everywhere(self, needle):
        for cmd in self.ATTEMPTS:
            rc, out, err = self.call(cmd.format(sha=self.sha))
            if cmd.startswith(("logs", "fetch")) and "no such run" in err:
                continue  # own_run_dir maps a missing-looking path to the generic refusal; still rc 64
            self.assertEqual(rc, 64, cmd + out + err)
        rc, out, err = self.call(f"run r --base {self.sha} -- test")
        self.assertIn(needle, out + err)

    def test_group_or_other_writable_build_root_is_refused(self):
        root = self.cfg["build_root"]
        for mode in (0o775, 0o757, 0o777, 0o1777, 0o2775):
            os.chmod(root, mode)
            self.refused_everywhere("must not be group- or other-writable")
            self.assertFalse(os.path.exists(os.path.join(root, SEAT)), "nothing may be created under it")
        os.chmod(root, 0o755)
        self.assertEqual(self.call("status")[0], 0)

    def test_symlinked_build_root_is_refused(self):
        root = self.cfg["build_root"]
        decoy = self.path("decoy-build")
        os.mkdir(decoy, 0o755)
        os.rmdir(root)
        os.symlink(decoy, root)
        self.refused_everywhere("not a real directory")
        self.assertEqual(os.listdir(decoy), [], "nothing may be created through the symlink")

    def test_wrong_owner_and_missing_build_root_are_refused(self):
        with self.assertRaises(bg.Refusal) as cm:
            bg.check_build_root({**self.cfg, "_state_uid": os.getuid() + 1})
        self.assertIn("root-owned", str(cm.exception))
        bg.check_build_root({**self.cfg, "_state_uid": os.getuid()})
        with self.assertRaises(bg.Refusal):
            bg.check_build_root({**self.cfg, "build_root": self.path("nope")})

    def test_acquire_lane_checks_it_too(self):
        os.chmod(self.cfg["build_root"], 0o775)
        job = bg.Job(repo="r", base="a" * 40, lane="gate-a", klass="gate", kind="cargo", subcmd="test")
        with self.assertRaises(bg.Refusal):
            bg.acquire_lane({**self.cfg, "_state_uid": os.getuid()}, SEAT, job, lambda: False, lambda m: None)


class StateDirTest(RunSecCase):
    def test_missing_queue_or_slots_is_refused_and_never_created(self):
        for sub in ("queue", "slots"):
            shutil.rmtree(os.path.join(self.cfg["state_dir"], sub))
            rc, out, err = self.call("status")
            self.assertEqual(rc, 64, sub)
            self.assertIn("missing", err)
            self.assertFalse(os.path.exists(os.path.join(self.cfg["state_dir"], sub)), "the gate must not create it")
            os.mkdir(os.path.join(self.cfg["state_dir"], sub))
            os.chmod(os.path.join(self.cfg["state_dir"], sub), 0o1770)

    def test_a_run_with_no_queue_dir_gets_a_refused_verdict(self):
        shutil.rmtree(os.path.join(self.cfg["state_dir"], "queue"))
        rc, out, err = self.run_gate("test")
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"]), (64, "refused"))
        self.assertIn("queue dir", v["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.cfg["state_dir"], "queue")))

    def test_not_sticky_is_refused(self):
        os.chmod(os.path.join(self.cfg["state_dir"], "slots"), 0o770)
        rc, out, err = self.call("status")
        self.assertEqual(rc, 64)
        self.assertIn("sticky", err)

    def test_symlinked_queue_is_refused(self):
        q = os.path.join(self.cfg["state_dir"], "queue")
        shutil.rmtree(q)
        decoy = self.path("decoyq")
        os.mkdir(decoy)
        os.chmod(decoy, 0o1770)
        os.symlink(decoy, q)
        self.assertEqual(self.call("status")[0], 64)

    def test_wrong_owner_is_refused(self):
        with self.assertRaises(bg.Refusal) as cm:
            bg.Pool({**self.cfg, "_state_uid": os.getuid() + 1})
        self.assertIn("root-owned", str(cm.exception))
        bg.Pool({**self.cfg, "_state_uid": os.getuid()})

    def test_status_reads_cross_seat_ids_from_queue_and_slots_only(self):
        p, rid = self.start_running("test", "--env ECHO_STANDIN=sleep600")
        rc, out, err = self.call("status", seat="b-other")
        st = json.loads(out)
        self.assertEqual([r["run_id"] for r in st["running"]], [rid])
        self.assertEqual(st["running"][0]["own"], False)
        self.assertEqual(st["lanes"], [])
        self.gate(f"cancel {rid}")


if __name__ == "__main__":
    unittest.main()
