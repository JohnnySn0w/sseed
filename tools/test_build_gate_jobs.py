"""build_gate end to end, unmocked: real git, real detached supervisors and children, stand-in cargo.

Only the ssh/sudo transport is replaced (a direct subprocess invocation of the agent file's main()).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import SEAT, GateCase, git, parse_verdict


class RunEndToEndTest(GateCase):
    def test_remote_base_run_reports_a_full_verdict_and_prints_run_id_first(self):
        rc, out, err = self.run_gate("test -p echo -- --exact foo --nocapture",
                                     extra_env={"LEAK_ME": "1", "SSH_AUTH_SOCK": "/x"})
        self.assertEqual(rc, 0, out + err)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("RUN_ID "))
        v = parse_verdict(out)
        self.assertEqual(lines[0].split()[1], v["run_id"])
        self.assertEqual((v["reason"], v["exit"], v["source"], v["lane"], v["repo"]),
                         ("completed", 0, "remote", "gate-default", "r"))
        self.assertEqual((v["head"], v["base"]), (self.sha, self.sha))
        self.assertEqual(v["tree"], git("rev-parse", f"{self.sha}^{{tree}}", cwd=self.origin))
        self.assertEqual((v["env_keys"], v["toolchain"]), ([], "cargo 0.0-standin (test)"))
        for k in ("queued_s", "run_s"):
            self.assertIsInstance(v[k], (int, float))
        rec = self.records("lanes/gate-default")[-1]
        self.assertEqual(rec["argv"], ["test", "-p", "echo", "--", "--exact", "foo", "--nocapture"])
        self.assertTrue(rec["cwd"].endswith("lanes/gate-default/r/src"))
        self.assertEqual(rec["nnp"], "1", "job children run with no_new_privs")

    def test_run_completes_with_a_mirror_git_considers_foreign(self):
        rc, out, err = self.run_gate("test", extra_env={"BG_TEST_GIT_ENV": json.dumps({"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"})})
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(parse_verdict(out)["reason"], "completed")

    def test_job_env_is_built_from_scratch(self):
        rc, out, _ = self.run_gate("test", "--env ECHO_STANDIN=sleep0 --env RUST_LOG=debug",
                                   extra_env={"LEAK_ME": "1", "SSH_AUTH_SOCK": "/x", "CARGO_HOME": "/evil",
                                              "RUSTFLAGS": "-Cevil"})
        self.assertEqual(rc, 0, out)
        env = self.records("lanes/gate-default")[-1]["env"]
        lane = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default")
        self.assertEqual(sorted(env), sorted(["HOME", "PATH", "CARGO_HOME", "RUSTUP_HOME", "CARGO_TARGET_DIR",
                                              "CARGO_BUILD_JOBS", "LANG", "ECHO_STANDIN", "RUST_LOG"]))
        self.assertEqual(env["CARGO_TARGET_DIR"], os.path.join(lane, "r", "target"))
        self.assertEqual(env["CARGO_HOME"], os.path.join(self.cfg["build_root"], SEAT, "cargo-home-gate"))
        self.assertEqual((env["CARGO_BUILD_JOBS"], env["LANG"], env["PATH"]), ("4", "C.UTF-8", "/usr/bin:/bin"))
        self.assertEqual(parse_verdict(out)["env_keys"], ["ECHO_STANDIN", "RUST_LOG"])

    def test_exit_code_propagates_as_completed(self):
        rc, out, _ = self.run_gate("test", "--env ECHO_STANDIN=exit3")
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], v["exit"]), (3, "completed", 3))

    def test_bundle_snapshot_is_checked_out_exactly_and_source_is_bundle(self):
        tip = self.commit(self.origin, "snap.txt", "snap\n", "snap")
        data = self.bundle(self.origin, self.sha, tip)
        rc, out, _ = self.run_gate("build -p echo", stdin=data)
        v = parse_verdict(out)
        self.assertEqual((rc, v["source"], v["head"], v["base"]), (0, "bundle", tip, self.sha))
        self.assertEqual(v["tree"], git("rev-parse", f"{tip}^{{tree}}", cwd=self.origin))
        self.assertIn("snap.txt", self.records("lanes/gate-default")[-1]["files"])
        self.assertNotIn("bundle", os.listdir(os.path.join(self.runs_dir(), v["run_id"])))  # dropped after checkout

    def test_bad_snapshots_give_refused_verdicts(self):
        tip = self.commit(self.origin, "snap.txt", "snap\n", "snap")
        data = self.bundle(self.origin, self.sha, tip)
        for stdin in (b"garbage", data.replace(self.sha.encode(), b"c" * 40, 1)):
            rc, out, _ = self.run_gate("build -p echo", stdin=stdin)
            v = parse_verdict(out)
            self.assertEqual((rc, v["reason"], v["exit"]), (64, "refused", 64))
        self.assertEqual(os.listdir(self.runs_dir()), [], "refused runs leave no run dir behind")

    def test_unknown_base_is_refused_clearly(self):
        rc, out, _ = self.run_gate("test", base="f" * 40)
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"]), (64, "refused"))
        self.assertIn("unknown-sha", v["detail"])

    def test_parse_refusal_prints_run_id_first_and_uses_nothing(self):
        rc, out, _ = self.gate(f"run r --base {self.sha} -- test --config x")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("RUN_ID "))
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], v["exit"], v["run_id"]), (64, "refused", 64, lines[0].split()[1]))
        self.assertFalse(os.path.exists(os.path.join(self.cfg["build_root"], SEAT)), "a refusal creates nothing")

    def test_other_verbs_refusals_and_unknown_seat(self):
        for cmd in ("bogus", "run", "status extra", "logs", "cancel", "fetch a", "RUN r"):
            rc, out, err = self.gate(cmd)
            self.assertEqual(rc, 64, cmd)
            self.assertIn("refused:", out + err)
        rc, out, err = self.gate("status", seat="b-nobody")
        self.assertEqual((rc, "unknown seat" in err), (64, True))

    def test_main_rejects_cli_arguments(self):
        self.assertEqual(bg.main(["status"], {}, config_path=self.cfg_path, owner_uid=os.getuid(), seat=SEAT), 64)
        self.assertEqual(bg.main([], {"SSH_ORIGINAL_COMMAND": "status\nrun"}, config_path=self.cfg_path,
                                 owner_uid=os.getuid(), seat=SEAT), 64)


class TimeoutAndCancelTest(GateCase):
    def test_timeout_kills_the_process_group_and_reports_timeout(self):
        self.configure(timeout_unit_s=12.0)  # --timeout 1 = 12 s: the stand-in must have started (and forked) first
        t0 = time.time()
        rc, out, _ = self.run_gate("test", "--env ECHO_STANDIN=spawn --timeout 1")
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], v["exit"]), (124, "timeout", 124))
        self.assertLess(time.time() - t0, 120)
        pidfile = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default", "r", "gc.pid")
        pid = int(open(pidfile).read())
        self.wait_for(lambda: not os.path.exists(f"/proc/{pid}") or open(f"/proc/{pid}/stat").read().split()[2] == "Z",
                      "grandchild to die with its group")

    def test_cancel_running_job_frees_the_lane(self):
        p, rid = self.start_running("test", "--env ECHO_STANDIN=sleep600")
        rc, out, _ = self.gate(f"cancel {rid}")
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], v["exit"]), (0, "cancelled", 130))
        self.assertEqual(p.wait(timeout=90), 130)
        lane = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default")
        self.assertTrue(bg.lock_is_free(os.path.join(lane, ".lock")))
        rc, out, _ = self.run_gate("test")
        self.assertEqual(rc, 0, out)

    def test_cancel_finished_run_just_shows_its_verdict(self):
        rc, out, _ = self.run_gate("test")
        rid = parse_verdict(out)["run_id"]
        rc, out2, _ = self.gate(f"cancel {rid}")
        self.assertEqual((rc, parse_verdict(out2)["reason"]), (0, "completed"))

    def test_cancel_queued_job_gets_cancelled_and_leaves_the_queue(self):
        self.configure(pool_size=1)
        a, aid = self.start_running("test", "--env ECHO_STANDIN=sleep600")
        b = self.start(f"run r --base {self.sha} --lane gate-b -- test")
        bid = self.first_line(b).split()[1]
        self.wait_for(lambda: self.log_has(bid, "queued: position 1"), "B queued")
        rc, out, _ = self.gate("status")
        st = json.loads(out)
        self.assertEqual([r["run_id"] for r in st["running"]], [aid])
        self.assertEqual([q["run_id"] for q in st["queue"]], [bid])
        rc, out, _ = self.gate(f"cancel {bid}")
        v = parse_verdict(out)
        self.assertEqual((v["reason"], v["exit"]), ("cancelled", 130))
        self.assertEqual(json.loads(self.gate("status")[1])["queue"], [])
        self.gate(f"cancel {aid}")

    def test_logs_follow_reattaches_after_the_client_dies(self):
        p, rid = self.start_running("test", "--env ECHO_STANDIN=sleep3")
        p.kill()
        p.wait()
        rc, out, _ = self.gate(f"logs {rid} --follow")
        v = parse_verdict(out)
        self.assertEqual((rc, v["run_id"], v["reason"]), (0, rid, "completed"))
        rc, out2, _ = self.gate(f"logs {rid}")
        self.assertEqual(rc, 0)
        self.assertEqual(parse_verdict(out2)["run_id"], rid)

    def test_follow_synthesises_refused_when_the_supervisor_died(self):
        rid = "20261124T000000Z-deadbeef"
        d = self.private_dirs(os.path.join(self.runs_dir(), rid))
        open(os.path.join(d, "run.lock"), "w").close()  # nobody holds it, no verdict
        rc, out, _ = self.gate(f"logs {rid} --follow")
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], v["exit"], v["detail"]), (64, "refused", 64, "supervisor-died"))


class PoolAndQueueTest(GateCase):
    def test_pool_limit_and_fifo_order(self):
        self.configure(pool_size=2, max_lanes=6)  # queued jobs hold their lanes, so allow 5 concurrent ones
        procs = []
        for lane in ("gate-a", "gate-b"):
            procs.append(self.start_running("test", f"--lane {lane} --env ECHO_STANDIN=sleep600"))
        order = []
        for lane in ("gate-c", "gate-d", "gate-e"):
            p = self.start(f"run r --base {self.sha} --lane {lane} -- test")
            rid = self.first_line(p).split()[1]
            order.append((p, rid))
            self.wait_for(lambda rid=rid: self.log_has(rid, "queued: position"), f"{lane} queued")
        st = json.loads(self.gate("status")[1])
        self.assertEqual(len(st["running"]), 2)
        self.assertEqual([q["run_id"] for q in st["queue"]], [r for _, r in order])
        self.assertEqual([q["pos"] for q in st["queue"]], [1, 2, 3])
        self.assertTrue(all(q["own"] for q in st["queue"]))
        self.assertTrue(self.log_has(order[2][1], "position 3 of 3"))
        self.gate(f"cancel {procs[0][1]}")
        for p, rid in order:  # each takes the slot in submission order and finishes
            self.assertEqual(p.wait(timeout=90), 0)
        self.gate(f"cancel {procs[1][1]}")

    def test_stale_queue_entry_of_a_dead_supervisor_is_skipped(self):
        qdir = os.path.join(self.cfg["state_dir"], "queue")
        stale = os.path.join(qdir, "000000000001-20261124T000000Z-aaaaaaaa")
        with open(stale, "w") as fh:
            fh.write('{"run_id": "20261124T000000Z-aaaaaaaa"}')
        rc, out, _ = self.run_gate("test")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(stale))

    def test_duplicate_running_job_warns_with_the_running_id(self):
        p, rid = self.start_running("test", "--env ECHO_STANDIN=sleep600")
        q = self.start(f"run r --base {self.sha} --lane gate-b --env ECHO_STANDIN=sleep600 -- test")
        out2 = self.first_line(q), self.first_line(q)
        self.assertEqual(out2[1], f"WARNING: an identical job (same repo, head, command) is already running: {rid}")
        self.gate(f"cancel {rid}")
        self.gate(f"cancel {out2[0].split()[1]}")

    def test_same_lane_jobs_serialise(self):
        a, aid = self.start_running("test", "--env ECHO_STANDIN=sleep600")
        b = self.start(f"run r --base {self.sha} -- test")
        bid = self.first_line(b).split()[1]
        self.wait_for(lambda: self.log_has(bid, "is busy with another job"), "B waiting for the lane")
        self.assertFalse(self.log_has(bid, "run: "))
        self.gate(f"cancel {aid}")
        self.assertEqual(b.wait(timeout=90), 0)

    def test_status_shape(self):
        rc, out, _ = self.run_gate("test")
        st = json.loads(self.gate("status")[1])
        self.assertEqual((st["seat"], st["pool_size"], st["running"], st["queue"]), (SEAT, 4, [], []))
        self.assertEqual([x["lane"] for x in st["lanes"]], ["gate-default"])
        self.assertGreater(st["lanes"][0]["size_bytes"], 0)
        self.assertFalse(st["lanes"][0]["busy"])


class LaneTest(GateCase):
    def lanes(self):
        root = os.path.join(self.cfg["build_root"], SEAT, "lanes")
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    def test_lru_eviction_keeps_the_most_recent_lanes(self):
        self.configure(max_lanes=2)
        for lane in ("gate-a", "gate-b", "gate-c"):
            self.assertEqual(self.run_gate("test", f"--lane {lane}")[0], 0)
            time.sleep(0.05)
        self.assertEqual(self.lanes(), ["gate-b", "gate-c"])

    def test_busy_lane_is_never_evicted_and_all_busy_refuses(self):
        self.configure(max_lanes=2)
        a, aid = self.start_running("test", "--lane gate-a --env ECHO_STANDIN=sleep600")
        self.assertEqual(self.run_gate("test", "--lane gate-b")[0], 0)
        self.assertEqual(self.run_gate("test", "--lane gate-c")[0], 0)
        self.assertEqual(self.lanes(), ["gate-a", "gate-c"])
        b, bid = self.start_running("test", "--lane gate-c --env ECHO_STANDIN=sleep600")
        rc, out, _ = self.run_gate("test", "--lane gate-d")
        v = parse_verdict(out)
        self.assertFalse(os.path.exists(os.path.join(self.runs_dir(), aid, "verdict.json")),
                         f"job A ended before the gate-d attempt (its wall-clock deadline expired); gate-d verdict: {v}")
        self.assertEqual((v.get("reason"), "busy" in v.get("detail", "")), ("refused", True), f"gate-d verdict: {v}")
        self.gate(f"cancel {aid}")
        self.gate(f"cancel {bid}")

    def test_release_lanes_are_exempt_from_gate_eviction(self):
        self.configure(max_lanes=1)
        self.assertEqual(self.run_gate("release")[0], 0)
        for lane in ("gate-a", "gate-b"):
            self.assertEqual(self.run_gate("test", f"--lane {lane}")[0], 0)
            time.sleep(0.05)
        self.assertEqual(self.lanes(), ["gate-b"])
        self.assertTrue(os.path.isdir(os.path.join(self.cfg["build_root"], SEAT, "release", "r", "target", "release")))

    def test_oversized_lane_target_is_wiped(self):
        self.configure(lane_cap_bytes=5000)
        rc, out, _ = self.run_gate("test", "--env ECHO_STANDIN=big20000")
        self.assertEqual(rc, 0)
        lane = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default", "r")
        self.assertFalse(os.path.exists(os.path.join(lane, "target")))
        self.assertTrue(os.path.isdir(os.path.join(lane, "src")))

    def test_seat_cap_evicts_older_lanes_but_not_the_current(self):
        self.configure(seat_cap_bytes=30000, lane_cap_bytes=10**9)
        for lane in ("gate-a", "gate-b"):
            self.assertEqual(self.run_gate("test", f"--lane {lane} --env ECHO_STANDIN=big25000")[0], 0)
            time.sleep(0.05)
        self.assertEqual(self.lanes(), ["gate-b"])


class RetentionAndIdsTest(GateCase):
    def test_gc_removes_old_finished_runs_only(self):
        rc, out, _ = self.run_gate("test")
        young = parse_verdict(out)["run_id"]
        old = "20260101T000000Z-aaaaaaaa"
        d = os.path.join(self.runs_dir(), old)
        os.mkdir(d, 0o700)
        open(os.path.join(d, "verdict.json"), "w").write("{}")
        eight_days = time.time() - 8 * 86400
        os.utime(d, (eight_days, eight_days))
        self.gate("status")
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.isdir(os.path.join(self.runs_dir(), young)))

    def test_run_id_forms_for_logs_cancel_fetch(self):
        rc, out, _ = self.run_gate("test")
        rid = parse_verdict(out)["run_id"]
        other = self.private_dirs(os.path.join(self.runs_dir("b-other"), rid))
        open(os.path.join(other, "run.log"), "w").write("SECRET-OF-OTHER-SEAT")
        bad_ids = ["../x", "..", ".", "/etc", "20261124T000000Z-AAAAAAAA", rid + "/", rid + "x", "x" * 400, "", "-x",
                   f"../b-other/{rid}", rid.replace("Z-", "Z-0"), "20261124T000000Z-nothere0"]
        for bad in bad_ids:
            for verb in ("logs", "cancel", "fetch"):
                tail = " echo" if verb == "fetch" else ""
                rc, out, err = self.gate(f"{verb} '{bad}'{tail}")
                self.assertEqual(rc, 64, (verb, bad))
                self.assertNotIn("SECRET", out + err)
        rc, out, err = self.gate(f"logs {rid}", seat="b-other")  # b-other has a dir with that id: its own
        self.assertIn("SECRET-OF-OTHER-SEAT", out)
        rc, out, err = self.gate(f"logs {rid}", seat=SEAT)
        self.assertNotIn("SECRET", out)

    def test_symlinked_run_dir_is_not_followed(self):
        self.private_dirs(self.runs_dir())
        outside = self.path("outside")
        os.makedirs(outside)
        open(os.path.join(outside, "run.log"), "w").write("OUTSIDE")
        rid = "20261124T000001Z-cafebabe"
        os.symlink(outside, os.path.join(self.runs_dir(), rid))
        rc, out, err = self.gate(f"logs {rid}")
        self.assertEqual(rc, 64)
        self.assertNotIn("OUTSIDE", out)


class ArtifactTest(GateCase):
    def test_release_artifact_is_fetchable_with_sha_in_the_verdict(self):
        rc, out, _ = self.run_gate("release")
        v = parse_verdict(out)
        self.assertEqual((rc, v["lane"], v["source"]), (0, "release", "remote"))
        self.assertEqual(v["artifacts"], {"echo": hashlib.sha256(b"ECHO-BINARY").hexdigest()})
        rc, data, _ = self.fetch_bytes(v["run_id"], "echo")
        self.assertEqual((rc, data), (0, b"ECHO-BINARY"))
        rec = self.records("release")[-1]
        self.assertEqual(rec["argv"], ["build", "--release", "-p", "echo", "--bin", "echo"])
        self.assertEqual(rec["env"]["CARGO_HOME"], os.path.join(self.cfg["build_root"], SEAT, "cargo-home-release"))

    def fetch_bytes(self, rid, name, seat=SEAT):
        p = self.start(f"fetch {rid} {name}", seat)
        out, err = p.communicate(timeout=90)
        return p.returncode, out, err

    def test_gate_and_release_never_share_a_cargo_home(self):
        self.run_gate("test")
        self.run_gate("release")
        g = self.records("lanes/gate-default")[-1]["env"]["CARGO_HOME"]
        r = self.records("release")[-1]["env"]["CARGO_HOME"]
        self.assertNotEqual(g, r)

    def test_build_example_artifacts_native_and_xwin(self):
        rc, out, _ = self.run_gate("build --example demo --release")
        v = parse_verdict(out)
        self.assertEqual(v["artifacts"], {"demo": hashlib.sha256(b"EXAMPLE").hexdigest()})
        self.assertEqual(self.fetch_bytes(v["run_id"], "demo")[1], b"EXAMPLE")
        rc, out, _ = self.run_gate("xwin build --example demo --release")
        v = parse_verdict(out)
        self.assertEqual(v["artifacts"], {"demo.exe": hashlib.sha256(b"EXE").hexdigest()})
        self.assertEqual(self.fetch_bytes(v["run_id"], "demo.exe")[1], b"EXE")
        self.assertEqual(self.records("lanes/gate-default")[-1]["argv"][:5],
                         ["xwin", "build", "--target", "x86_64-pc-windows-msvc", "--example"])

    def test_missing_artifact_fails_the_job(self):
        rc, out, _ = self.run_gate("build --example nothere", "--env ECHO_STANDIN=noart")
        v = parse_verdict(out)
        self.assertEqual((v["reason"], v["exit"], v["artifacts"]), ("completed", 1, {}))

    def test_fetch_refuses_unlisted_and_malformed_names(self):
        rc, out, _ = self.run_gate("release")
        rid = parse_verdict(out)["run_id"]
        adir = os.path.join(self.runs_dir(), rid, "artifacts")
        open(os.path.join(adir, "unlisted"), "w").write("nope")
        os.symlink("/etc/hostname", os.path.join(adir, "linked"))
        for name in ("unlisted", "linked", "../verdict.json", "a/b", ".hidden", "..", "echo/../echo", "ECHO", "x" * 200,
                     "echo%00", "'echo '"):
            rc, data, err = self.fetch_bytes(rid, f"'{name}'" if "'" not in name else name)
            self.assertEqual(rc, 64, name)
            self.assertNotIn(b"nope", data)
        rc, data, _ = self.fetch_bytes(rid, "echo", seat="b-other")
        self.assertEqual(rc, 64)

    def test_demo_installer_builds_the_argv_and_env_itself(self):
        rc, out, _ = self.run_gate("demo-installer 12")
        v = parse_verdict(out)
        self.assertEqual((rc, v["lane"], v["reason"]), (0, "demo-installer", "completed"))
        rec = self.records("demo-installer")[-1]
        self.assertEqual(rec["argv"], ["tauri", "build", "--runner", "cargo-xwin", "--target", "x86_64-pc-windows-msvc",
                                       "--bundles", "nsis", "--config", json.dumps({"version": "0.0.12"})])
        self.assertTrue(rec["cwd"].endswith("demo-installer/r/src/crates/echo-demo-app"))
        env = rec["env"]
        self.assertEqual((env["ECHO_BUILD_NUMBER"], env["ECHO_BUILD_COMMIT"], env["ECHO_UPDATE_BASE_URL"]),
                         ("12", self.sha, "https://updates.example.test/"))
        self.assertEqual(env["CARGO_HOME"], os.path.join(self.cfg["build_root"], SEAT, "cargo-home-release"))
        name = "echo-demo-app_0.0.12_x64-setup.exe"
        self.assertEqual(v["artifacts"], {name: hashlib.sha256(b"NSIS12").hexdigest()})
        self.assertEqual(self.fetch_bytes(v["run_id"], name)[1], b"NSIS12")
        rc, out, _ = self.run_gate("demo-installer 13")
        self.assertEqual(list(parse_verdict(out)["artifacts"]), ["echo-demo-app_0.0.13_x64-setup.exe"])

    def test_demo_installer_requires_a_configured_base_url(self):
        self.configure(demo_update_base_url="")
        rc, out, _ = self.run_gate("demo-installer 5")
        self.assertEqual((rc, "base URL" in parse_verdict(out)["detail"]), (64, True))
        self.configure(demo_update_base_url="http://plain.example.test/")
        self.assertEqual(self.run_gate("demo-installer 5")[0], 64)


class PresetSourceTest(GateCase):
    def make_bundle(self):
        tip = self.commit(self.origin, "snap.txt", "snap\n", "snap")
        return tip, self.bundle(self.origin, self.sha, tip)

    def test_bundle_to_release_or_demo_installer_is_refused(self):
        tip, data = self.make_bundle()
        for body in ("release", "demo-installer 5"):
            rc, out, _ = self.run_gate(body, stdin=data)
            v = parse_verdict(out)
            self.assertEqual((rc, v["reason"]), (64, "refused"), body)
            self.assertIn("snapshot refused", v["detail"])
            self.assertEqual(v["source"], "bundle")
            rc, out, _ = self.run_gate(body, stdin=b"x")
            self.assertEqual(rc, 64)
        self.assertEqual(os.listdir(self.runs_dir()), [])

    def test_presmoke_from_bundle_and_from_remote_and_gate_job_both_ways(self):
        tip, data = self.make_bundle()
        cases = [("presmoke", data, "bundle", tip), ("presmoke", b"", "remote", self.sha),
                 ("test", data, "bundle", tip), ("test", b"", "remote", self.sha)]
        for body, stdin, source, head in cases:
            rc, out, _ = self.run_gate(body, stdin=stdin)
            v = parse_verdict(out)
            self.assertEqual((rc, v["source"], v["head"], v["reason"]), (0, source, head, "completed"), body)
        rec = self.records("lanes/gate-default")
        smoke = [r for r in rec if r["argv"][0] == "smoke"][-1]
        pinned = smoke["argv"][1]
        self.assertTrue(pinned.endswith(self.sha) and os.path.isdir(pinned))
        self.assertTrue(smoke["argv"][2].endswith("lanes/gate-default/r/src"))

    def test_presmoke_bundle_rules_match_gate_jobs(self):
        tip, data = self.make_bundle()
        git("checkout", "-q", "-b", "side", self.sha, cwd=self.origin)
        side = self.commit(self.origin, "s.txt", "s\n", "side")
        git("checkout", "-q", "main", cwd=self.origin)
        side_bundle = self.bundle(self.origin, self.sha, side, ref="refs/heads/side")
        forged = side_bundle.replace(self.sha.encode(), tip.encode(), 1)  # prerequisite == --base below, tip unrelated
        extra_ref = data.replace(b"refs/heads/snap", b"refs/heads/snap\n" + tip.encode() + b" refs/heads/more", 1)
        cases = [("wrong base", data, "f" * 40), ("tip not a descendant", forged, tip), ("extra ref", extra_ref, self.sha)]
        for label, stdin, base in cases:
            rc, out, _ = self.run_gate("presmoke", stdin=stdin, base=base)
            v = parse_verdict(out)
            self.assertEqual((rc, v["reason"]), (64, "refused"), label)
        # tip == base cannot even be bundled; a header claiming it is refused too
        hdr_tip_eq_base = b"# v2 git bundle\n-" + self.sha.encode() + b"\n" + self.sha.encode() + b" refs/heads/snap\n\nPACK"
        rc, out, _ = self.run_gate("presmoke", stdin=hdr_tip_eq_base)
        self.assertEqual(rc, 64)
        self.assertIn("tip equals base", parse_verdict(out)["detail"])

    def test_presmoke_is_a_gate_job_with_lane_and_general_env(self):
        rc, out, _ = self.run_gate("presmoke", "--lane gate-smoke --env ECHO_FOO=1")
        v = parse_verdict(out)
        self.assertEqual((rc, v["lane"], v["env_keys"]), (0, "gate-smoke", ["ECHO_FOO"]))
        self.assertEqual(self.run_gate("presmoke", "--env ECHO_SILERO_URL=x")[0], 64)

    def test_presmoke_without_configured_steps_is_refused(self):
        self.configure(presmoke_steps=[])
        rc, out, _ = self.run_gate("presmoke")
        self.assertEqual((rc, "not configured" in parse_verdict(out)["detail"]), (64, True))

    def test_presmoke_step_failure_stops_and_reports_its_exit(self):
        self.configure(presmoke_steps=[[self.standin, "one"], [self.standin, "two"]])
        rc, out, _ = self.run_gate("presmoke", "--env ECHO_STANDIN=exit7")
        v = parse_verdict(out)
        self.assertEqual((rc, v["exit"], v["reason"]), (7, 7, "completed"))
        self.assertEqual([r["argv"][0] for r in self.records("lanes/gate-default")], ["one"])


class ScriptRunTest(GateCase):
    def test_listed_bash_script_and_pytest_run(self):
        rc, out, _ = self.run_gate("script tools/setup-models.sh")
        self.assertEqual(rc, 0, out)
        self.assertIn("SETUP-RAN", out)
        rc, out, _ = self.run_gate("script pytest tools/tests -q")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 passed", out)

    def test_symlinked_script_in_the_checkout_is_refused(self):
        d = os.path.join(self.origin, "tools", "broker-acl-proof")
        os.makedirs(d)
        os.symlink("/etc/hostname", os.path.join(d, "run_proof.py"))
        git("add", "-A", cwd=self.origin)
        git("commit", "-q", "-m", "evil link", cwd=self.origin)
        evil = git("rev-parse", "HEAD", cwd=self.origin)
        rc, out, _ = self.run_gate("script tools/broker-acl-proof/run_proof.py", base=evil)
        v = parse_verdict(out)
        self.assertEqual((rc, v["reason"], "symlink" in v["detail"]), (64, "refused", True))


class LinksRunTest(GateCase):
    def test_vendor_link_is_created_from_config(self):
        vendor = self.path("srv", "vendor")
        os.makedirs(vendor)
        repos = {"r": {**self.cfg["repos"]["r"], "links": {"vendor": vendor}}}
        self.configure(repos=repos, link_roots=[vendor])
        rc, out, _ = self.run_gate("test")
        self.assertEqual(rc, 0, out)
        src = os.path.join(self.cfg["build_root"], SEAT, "lanes", "gate-default", "r", "src")
        self.assertEqual(os.readlink(os.path.join(src, "vendor")), vendor)
        self.assertIn("vendor", self.records("lanes/gate-default")[-1]["files"])
        rc, out, _ = self.run_gate("test")  # second run: the link is cleaned and recreated, never "exists in tree"
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
