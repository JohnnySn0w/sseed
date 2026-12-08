#!/usr/bin/env python3
"""T-7841: acquisition idempotency identity excludes the caller pid (pid is attribution-only, T-6591).

Fixture-only: in-process proxy rig, MemoryStore, dummy values. The rig's peer-cred hook is replaced so the
same kernel uid arrives from a chosen pid, i.e. a replay from a different CLI process.
"""
import itertools
import threading
import time
import unittest

from tools import credential_proxy as cp
from tools.test_credential_proxy_acquisition import (AGENT, OTHER, V1, V2, AcquisitionCase, _cmd)
from tools.test_credential_proxy_fetch_acquisition import (
    PROVIDER2, RES, SECRET2, FetchCase, lifecycle_behavior, lifecycle_edit)

PID_A, PID_B = 41001, 41002


def set_pid(rig, pid):
    """Same uid/socket mapping as the rig's own peer hook, but the kernel-reported pid is `pid`."""
    def peer(conn):
        name = conn.getsockname()
        if isinstance(name, bytes):
            name = name.decode()
        return (pid() if callable(pid) else pid, rig.sock_uid[name], 0)
    rig.proxy._peer_cred = peer


class CrossPidIdentityTests(AcquisitionCase):
    def test_complete_replay_from_another_pid_replays_and_audit_names_both_pids(self):
        rig = self.make_acq_rig()
        body = _cmd()
        set_pid(rig, PID_A)
        first = self.ok(rig, "alpha", body)
        writes = rig.store.write_count
        set_pid(rig, PID_B)
        replay = self.ok(rig, "alpha", {**body, "value": V2}, status=200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["acquisition_receipt_id"], first["acquisition_receipt_id"])
        self.assertEqual(replay["pid"], PID_A)                  # the record keeps the original attribution
        self.assertEqual(rig.store.write_count, writes)
        row, = rig.audit("acquisition_replayed")
        self.assertEqual((row["pid"], row["original_pid"]), (PID_B, PID_A))
        self.assertEqual(len(rig.audit("acquisition_intent")), 1)       # distinguishable from a fresh one
        self.assertEqual(rig.audit("acquisition_intent")[0]["pid"], PID_A)

    def test_prepared_record_is_resumed_from_another_pid_without_double_write(self):
        rig = self.make_acq_rig()
        body = _cmd()
        original = rig.proxy.audit.write
        def fail_intent(event, **fields):
            if event == "acquisition_intent":
                raise cp.Refusal("audit_unavailable")
            return original(event, **fields)
        rig.proxy.audit.write = fail_intent
        set_pid(rig, PID_A)
        self.assertErr(rig.acquire("alpha", body), 503, "audit_unavailable")
        self.assertEqual(rig.store.write_count, 0)
        (rec,) = rig.proxy._acquisitions.values()
        self.assertEqual(rec.state, "prepared")
        rig.proxy.audit.write = original
        set_pid(rig, PID_B)
        got = self.ok(rig, "alpha", body, status=201)
        self.assertEqual(got["version"], 1)
        self.assertEqual(rig.store.write_count, 1)
        row, = rig.audit("acquisition_resumed")
        self.assertEqual((row["pid"], row["original_pid"], row["acquisition_state"]), (PID_B, PID_A, "prepared"))

    def test_store_written_record_is_resumed_from_another_pid_without_double_write(self):
        rig = self.make_acq_rig()
        body = _cmd()
        original = rig.proxy.audit.write
        def fail_complete(event, **fields):
            if event == "acquisition_complete":
                raise cp.Refusal("audit_unavailable")
            return original(event, **fields)
        rig.proxy.audit.write = fail_complete
        set_pid(rig, PID_A)
        self.assertErr(rig.acquire("alpha", body), 503, "acquisition_partial")
        writes = rig.store.write_count
        marker = rig.store.read_version(AGENT, "agent-managed", 1)["marker"]
        rig.proxy.audit.write = original
        set_pid(rig, PID_B)
        got = self.ok(rig, "alpha", {**body, "value": "ignored"}, status=200)
        self.assertEqual(got["acquisition_receipt_id"], marker["acquisition_receipt_id"])
        self.assertEqual(rig.store.write_count, writes)
        row, = rig.audit("acquisition_resumed")
        self.assertEqual((row["pid"], row["original_pid"], row["acquisition_state"]),
                         (PID_B, PID_A, "store_written"))
        self.assertEqual(len(rig.audit("acquisition_intent")), 1)

    def test_marker_recovery_from_another_pid_recovers_and_audit_names_both_pids(self):
        rig = self.make_acq_rig()
        body = _cmd()
        set_pid(rig, PID_A)
        first = self.ok(rig, "alpha", body)
        marker = rig.store.read_version(AGENT, "agent-managed", 1)["marker"]
        self.assertEqual(marker["pid"], PID_A)                  # the marker still stores attribution
        writes = rig.store.write_count
        with rig.proxy._lock:                                   # local state lost, store write survived
            rig.proxy._acquisitions.clear()
            rig.proxy._acquisition_by_receipt.clear()
        set_pid(rig, PID_B)
        got = self.ok(rig, "alpha", {**body, "value": "ignored"}, status=200)
        self.assertEqual(got["acquisition_receipt_id"], first["acquisition_receipt_id"])
        self.assertEqual(rig.store.write_count, writes)
        row, = rig.audit("acquisition_recovered")
        self.assertEqual((row["pid"], row["original_pid"]), (PID_B, PID_A))

    def test_identity_other_than_pid_still_conflicts_from_another_pid(self):
        rig = self.make_acq_rig()
        body = _cmd()
        set_pid(rig, PID_A)
        self.ok(rig, "alpha", body)
        rep = self.ok(rig, "alpha", {**body, "value": V2}, status=200)
        self.assertTrue(rep["replayed"])
        # same key, different pid, and each of these still refuses
        set_pid(rig, PID_B)
        for changed in ({**body, "cred": OTHER}, _cmd("replace", expected=1, key=body["idempotency_key"],
                                                      value=V2),):
            self.assertErr(rig.acquire("alpha", changed), 409, "idempotency_conflict")
        self.assertErr(rig.acquire("beta", body), 409, "idempotency_conflict")     # different seat and uid
        self.assertEqual(rig.store.write_count, 1)
        set_pid(rig, PID_A)
        rkey = "i_" + "4" * 32
        self.ok(rig, "alpha", _cmd("replace", expected=1, key=rkey, value=V2))
        set_pid(rig, PID_B)
        self.assertErr(rig.acquire("alpha", _cmd("replace", expected=2, key=rkey, value=V2)),
                       409, "idempotency_conflict")                                  # expected_version

    def test_revert_replacement_receipt_still_part_of_identity_across_pids(self):
        rig = self.make_acq_rig()
        set_pid(rig, PID_A)
        self.ok(rig, "alpha", _cmd())
        rep = self.ok(rig, "alpha", _cmd("replace", expected=1, key="i_" + "2" * 32, value=V2))
        rev = {"operation": "revert", "cred": AGENT, "expected_version": 2, "idempotency_key": "i_" + "3" * 32,
               "replacement_receipt_id": rep["acquisition_receipt_id"]}
        self.ok(rig, "alpha", rev)
        set_pid(rig, PID_B)
        self.ok(rig, "alpha", rev, status=200)
        self.assertErr(rig.acquire("alpha", {**rev, "replacement_receipt_id": "a_" + "0" * 48}),
                       409, "idempotency_conflict")

    def test_concurrent_same_key_from_different_pids_serialize_to_one_write(self):
        class SlowStore(cp.MemoryStore):
            def write_version(self, *args, **kwargs):
                time.sleep(0.4)                       # hold _acquisition_lock so the second request overlaps
                return super().write_version(*args, **kwargs)
        rig = self.make_acq_rig(store=SlowStore())
        pids = itertools.count(PID_A)
        pid_lock = threading.Lock()
        def next_pid():
            with pid_lock:
                return next(pids)
        set_pid(rig, next_pid)
        body = _cmd()
        barrier, out = threading.Barrier(3), []
        def go():
            barrier.wait()
            out.append(rig.acquire("alpha", body))
        ts = [threading.Thread(target=go) for _ in range(2)]
        for t in ts:
            t.start()
        barrier.wait()
        for t in ts:
            t.join()
        self.assertEqual(sorted(r.status for r in out), [200, 201])
        self.assertEqual(rig.store.write_count, 1)
        self.assertEqual(len({r.json()["acquisition_receipt_id"] for r in out}), 1)
        intent, = rig.audit("acquisition_intent")
        replay, = rig.audit("acquisition_replayed")
        self.assertNotEqual(replay["pid"], replay["original_pid"])
        self.assertEqual(replay["original_pid"], intent["pid"])


class CrossPidFetchLifecycleTests(FetchCase):
    def test_provider_lifecycle_resume_and_replay_from_another_pid_name_both_pids(self):
        """_fetch_locked -> _resume_provider_lifecycle: a pending_old record resumed by a new process."""
        rig = self.make_fetch_rig(lifecycle_behavior(), edit=lifecycle_edit)
        self.grant_auth(rig, RES)
        set_pid(rig, PID_A)
        self.ok(rig)
        rig.upstream.behave(lifecycle_behavior(SECRET2, PROVIDER2, revoke_status=500))
        key = "i_" + "2" * 32
        self.assertErr(self.fetch(rig, operation="replace", expected_version=1, idempotency_key=key),
                       503, "acquisition_partial")
        self.assertEqual(rig.proxy._acquisitions[key].provider_revoke_state, "pending_old")
        rig.upstream.behave(lifecycle_behavior(SECRET2, PROVIDER2))
        rig.restart()
        set_pid(rig, PID_B)
        got = self.ok(rig, status=200, operation="replace", expected_version=1, idempotency_key=key)
        self.assertTrue(got["replayed"])
        self.assertEqual([x.method for x in rig.upstream.requests], ["POST", "POST", "DELETE", "DELETE"])
        resumed = [e for e in rig.audit("acquisition_resumed") if e["idempotency_key"] == key]
        self.assertEqual([(e["pid"], e["original_pid"]) for e in resumed], [(PID_B, PID_A)])
        self.assertTrue(self.ok(rig, status=200, operation="replace", expected_version=1,
                                idempotency_key=key)["replayed"])
        replayed = [e for e in rig.audit("acquisition_replayed") if e["idempotency_key"] == key]
        self.assertEqual([(e["pid"], e["original_pid"]) for e in replayed], [(PID_B, PID_A)])
        self.assertEqual(len(rig.upstream.requests), 4)                  # the replay never fetches again


if __name__ == "__main__":
    unittest.main()
