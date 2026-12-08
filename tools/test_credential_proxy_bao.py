#!/usr/bin/env python3
"""Store integration for tools/credential_proxy.py against a THROWAWAY dev OpenBao (T-6402).

Proves the recipe's policies (tools/credential_proxy.policy.hcl and
tools/credential_proxy.approver-policy.hcl, loaded from the repo files) authorize what
they should and nothing else, then runs BaoStore end to end inside a CredentialProxy.

SAFETY: only `bao server -dev` on a random loopback port, in memory, HOME in a tempdir,
BAO_*/VAULT_* scrubbed. Never touches /etc/openbao, the openbao service, port 8200, or
any real token or credential. Skips when `bao` is not on PATH.
"""
import shutil
import secrets
import sys
import threading
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import credential_proxy as cp  # noqa: E402
from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools._credential_proxy_testkit import API, ASK, KEY, VALUE, RigTestCase  # noqa: E402

CREDS = "pantheon-creds"
APPR = "pantheon-credproxy-approvals"


def _grants(resp):
    j = resp.json()
    return j if isinstance(j, list) else j["grants"]


@unittest.skipUnless(shutil.which("bao"), "bao CLI not installed")
class BaoBase(RigTestCase):
    @classmethod
    def setUpClass(cls):
        cls.bao = kit.DevBao().start()
        cls.w = kit.configure_credproxy(cls.bao)
        for ref, val in ((API, VALUE), (ASK, VALUE + "-ask"), (KEY, VALUE + "-key")):
            svc_purpose = ref[len("cred:"):]
            st, _ = cls.bao.kv_put(CREDS, "reserved/" + svc_purpose, {"value": val})
            assert st == 200, st

    @classmethod
    def tearDownClass(cls):
        cls.bao.stop()

    def store(self, clock=None, **over):
        kw = dict(role_id=self.w["role_id"], secret_id=self.w["secret_id"], dev_insecure_http=True)
        kw.update(over)
        if clock is not None:
            kw["clock"] = clock
        return cp.BaoStore(self.bao.addr, **kw)

    def approve(self, request_id, decision="approve"):
        st, _ = self.bao.kv_put(APPR, request_id, {"decision": decision}, self.w["approver_token"])
        self.assertEqual(st, 200)


class PolicyWiringTests(BaoBase):
    """The shipped HCL, as loaded into a real OpenBao."""

    def test_proxy_role_reads_credentials(self):
        st, d = self.bao.kv_get(CREDS, "reserved/svc/api", self.w["proxy_token"])
        self.assertEqual((st, d["data"]["data"]["value"]), (200, VALUE))

    def test_proxy_role_reads_approvals(self):
        self.approve("r_policy_read", "approve")
        st, d = self.bao.kv_get(APPR, "r_policy_read", self.w["proxy_token"])
        self.assertEqual((st, d["data"]["data"]["decision"]), (200, "approve"))

    def test_proxy_role_cannot_write_approvals(self):
        for method_path in (("POST", f"{APPR}/data/r_forged"), ("PUT", f"{APPR}/data/r_forged")):
            st, _ = self.bao.api(method_path[0], method_path[1], self.w["proxy_token"],
                                 {"data": {"decision": "approve"}})
            self.assertEqual(st, 403, method_path)
        st, _ = self.bao.kv_get(APPR, "r_forged")
        self.assertEqual(st, 404)

    def test_proxy_role_cannot_write_or_delete_credentials(self):
        self.assertEqual(self.bao.kv_put(CREDS, "reserved/svc/api", {"value": "evil"}, self.w["proxy_token"])[0], 403)
        self.assertEqual(self.bao.api("DELETE", f"{CREDS}/data/reserved/svc/api", self.w["proxy_token"])[0], 403)
        self.assertEqual(self.bao.kv_get(CREDS, "reserved/svc/api")[1]["data"]["data"]["value"], VALUE)

    def test_proxy_role_cannot_read_outside_its_policy(self):
        self.bao.kv_put("pantheon-other", "x", {"value": "nope"})
        for path in ("pantheon-other/data/x", "secret/data/anything", f"{CREDS}/metadata/svc/api",
                     f"{APPR}/metadata/r_policy_read", "sys/mounts", "sys/policies/acl/pantheon-credential-proxy",
                     "auth/approle/role/pantheon-credential-proxy/secret-id"):
            st, _ = self.bao.api("GET", path, self.w["proxy_token"])
            self.assertEqual(st, 403, path)

    def test_proxy_role_cannot_list(self):
        for path in (f"{CREDS}/metadata/?list=true", f"{CREDS}/metadata/svc/?list=true",
                     f"{APPR}/metadata/?list=true", "pantheon-other/metadata/?list=true"):
            st, _ = self.bao.api("GET", path, self.w["proxy_token"])
            self.assertEqual(st, 403, path)

    def test_approver_policy_can_write_and_read_approvals_only(self):
        t = self.w["approver_token"]
        self.assertEqual(self.bao.kv_put(APPR, "r_approver", {"decision": "approve"}, t)[0], 200)
        self.assertEqual(self.bao.kv_put(APPR, "r_approver", {"decision": "deny"}, t)[0], 200)  # update
        self.assertEqual(self.bao.kv_get(APPR, "r_approver", t)[0], 200)
        # no credential access, no other mount, no list, no delete
        self.assertEqual(self.bao.kv_get(CREDS, "reserved/svc/api", t)[0], 403)
        self.assertEqual(self.bao.kv_put(CREDS, "reserved/svc/api", {"value": "x"}, t)[0], 403)
        self.assertEqual(self.bao.kv_put("pantheon-other", "y", {"value": "x"}, t)[0], 403)
        self.assertEqual(self.bao.api("GET", f"{APPR}/metadata/?list=true", t)[0], 403)
        self.assertEqual(self.bao.api("DELETE", f"{APPR}/data/r_approver", t)[0], 403)

    def test_hcl_files_name_only_the_documented_paths(self):
        pol = (kit.TOOLS_DIR / "credential_proxy.policy.hcl").read_text()
        appr = (kit.TOOLS_DIR / "credential_proxy.approver-policy.hcl").read_text()
        for text in (pol, appr):
            self.assertNotIn("sudo", text)
            self.assertNotIn('"list"', text)
            self.assertNotIn('"delete"', text)
            self.assertNotIn('"*"', text)
        self.assertIn('path "pantheon-creds/data/agent-managed/*"', pol)
        self.assertIn('capabilities = ["create", "read", "update"]', pol)


class BaoStoreTests(BaoBase):
    def test_read_value(self):
        self.assertEqual(self.store().read(API, "reserved"), VALUE)
        self.assertEqual(self.store().read(KEY, "reserved"), VALUE + "-key")

    def test_read_missing_is_store_error(self):
        with self.assertRaises(cp.StoreError):
            self.store().read("cred:svc/does-not-exist", "reserved")

    def test_wrong_secret_id_is_store_error(self):
        with self.assertRaises(cp.StoreError):
            self.store(secret_id="00000000-0000-0000-0000-000000000000").read(API, "reserved")

    def test_unreachable_store_is_store_error(self):
        s = cp.BaoStore(f"http://127.0.0.1:{kit.free_port()}", role_id="r", secret_id="s", dev_insecure_http=True)
        with self.assertRaises(cp.StoreError):
            s.read(API, "reserved")
        with self.assertRaises(cp.StoreError):
            s.approval("r_x")

    def test_approval_states(self):
        s = self.store()
        self.assertIsNone(s.approval("r_never_written"))
        self.approve("r_store_a", "approve")
        self.approve("r_store_d", "deny")
        self.approve("r_store_m", "maybe")
        self.assertEqual(s.approval("r_store_a"), "approve")
        self.assertEqual(s.approval("r_store_d"), "deny")
        self.assertIsNone(s.approval("r_store_m"))

    def test_values_cache_at_most_30s_so_rotation_takes_effect(self):
        clock = kit.FakeClock()
        s = self.store(clock=clock)
        self.bao.kv_put(CREDS, "reserved/svc/rot", {"value": "v1"})
        self.assertEqual(s.read("cred:svc/rot", "reserved"), "v1")
        self.bao.kv_put(CREDS, "reserved/svc/rot", {"value": "v2"})
        clock.advance(31)
        self.assertEqual(s.read("cred:svc/rot", "reserved"), "v2")

    def test_relogs_in_when_token_is_near_expiry(self):
        clock = kit.FakeClock()
        s = self.store(clock=clock)
        self.assertEqual(s.read(API, "reserved"), VALUE)
        clock.advance(3600 - 60)  # within 5 min of the 1h token ttl
        self.assertEqual(s.read(API, "reserved"), VALUE)  # must have re-logged in (or still valid), never an error

    def test_store_dead_means_no_value_past_30s(self):
        bao2 = kit.DevBao().start()
        self.addCleanup(bao2.stop)
        w2 = kit.configure_credproxy(bao2)
        bao2.kv_put(CREDS, "reserved/svc/api", {"value": VALUE})
        clock = kit.FakeClock()
        s = cp.BaoStore(bao2.addr, role_id=w2["role_id"], secret_id=w2["secret_id"], dev_insecure_http=True,
                        clock=clock)
        self.assertEqual(s.read(API, "reserved"), VALUE)
        bao2.proc.kill()
        bao2.proc.wait(10)
        clock.advance(31)
        with self.assertRaises(cp.StoreError):
            s.read(API, "reserved")


class BaoStoreTierTests(BaoBase):
    """ORG-107 A-1: the declared tier is the only tier. No fall-through, no legacy path."""

    def put(self, path, value):
        st, _ = self.bao.kv_put(CREDS, path, {"value": value})
        self.assertEqual(st, 200)

    def test_reserved_tier_reads_reserved(self):
        self.put("reserved/pfx/r", "R1")
        self.assertEqual(self.store().read("cred:pfx/r", "reserved"), "R1")

    def test_agent_managed_tier_reads_agent_managed(self):
        self.put("agent-managed/pfx/a", "A1")
        self.assertEqual(self.store().read("cred:pfx/a", "agent-managed"), "A1")

    def test_declared_tier_is_the_only_tier(self):
        self.put("agent-managed/pfx/both", "AGENT")
        self.put("reserved/pfx/both", "RESERVED")
        s = self.store()
        self.assertEqual(s.read("cred:pfx/both", "reserved"), "RESERVED")
        self.assertEqual(s.read("cred:pfx/both", "agent-managed"), "AGENT")

    def test_reserved_ref_with_only_an_agent_managed_entry_is_refused(self):
        self.put("agent-managed/pfx/planted", "PLANTED")
        with self.assertRaises(cp.StoreError) as cm:
            self.store().read("cred:pfx/planted", "reserved")
        self.assertEqual(str(cm.exception), "no such credential")
        self.assertNotIn("PLANTED", str(cm.exception))

    def test_agent_managed_ref_with_only_a_reserved_entry_is_refused(self):
        self.put("reserved/pfx/rsv", "RESERVED")
        with self.assertRaises(cp.StoreError):
            self.store().read("cred:pfx/rsv", "agent-managed")

    def test_blank_entry_is_no_such_credential_and_nothing_else_is_read(self):
        self.put("agent-managed/pfx/blank", "A")
        self.put("reserved/pfx/blank", "")
        with self.assertRaises(cp.StoreError) as cm:
            self.store().read("cred:pfx/blank", "reserved")
        self.assertEqual(str(cm.exception), "no such credential")

    def test_neither_is_no_such_credential(self):
        with self.assertRaises(cp.StoreError) as cm:
            self.store().read("cred:pfx/nothing", "reserved")
        self.assertEqual(str(cm.exception), "no such credential")

    def test_legacy_unprefixed_path_is_never_read(self):
        self.put("pfx/legacy", "LEGACY-VALUE")
        for tier in cp.TIERS:
            with self.assertRaises(cp.StoreError) as cm:
                self.store().read("cred:pfx/legacy", tier)
            self.assertEqual(str(cm.exception), "no such credential")

    def test_soft_deleted_reserved_entry_is_not_replaced_by_an_agent_value(self):
        self.put("reserved/pfx/gone", "R")
        self.put("agent-managed/pfx/gone", "PLANTED")
        self.bao.api("DELETE", f"{CREDS}/data/reserved/pfx/gone", "root")
        with self.assertRaises(cp.StoreError):
            self.store().read("cred:pfx/gone", "reserved")

    def test_unknown_tier_is_a_bad_reference(self):
        for tier in ("", "Reserved", "legacy", None, "reserved/"):
            with self.assertRaises(cp.StoreError) as cm:
                self.store().read(API, tier)
            self.assertEqual(str(cm.exception), "bad reference")

    def test_service_named_reserved_is_just_a_service(self):
        self.put("reserved/reserved/x", "RR")
        self.put("x", "UNPREFIXED")
        self.assertEqual(self.store().read("cred:reserved/x", "reserved"), "RR")

    def test_cache_is_keyed_by_tier(self):
        clock = kit.FakeClock()
        s = self.store(clock=clock)
        self.put("reserved/pfx/c", "R")
        self.put("agent-managed/pfx/c", "A")
        self.assertEqual(s.read("cred:pfx/c", "reserved"), "R")
        self.assertEqual(s.read("cred:pfx/c", "agent-managed"), "A")
        self.put("reserved/pfx/c", "R2")
        self.assertEqual(s.read("cred:pfx/c", "reserved"), "R")     # inside the 30 s cache
        clock.advance(31)
        self.assertEqual(s.read("cred:pfx/c", "reserved"), "R2")


class _StubStore(cp.BaoStore):
    """BaoStore with the authenticated GET replaced, to script per-path statuses."""

    def __init__(self, script):
        super().__init__("http://127.0.0.1:1", role_id="r", secret_id="s", dev_insecure_http=True)
        self.script, self.paths = script, []

    def _get(self, path):
        self.paths.append(path)
        return self.script[path.split("/data/", 1)[1].split("/", 1)[0]]


class BaoStoreSinglePathTests(unittest.TestCase):
    def ok(self, v):
        return 200, {"data": {"data": {"value": v}}}

    def test_a_404_reads_exactly_one_path_and_never_the_other_tier(self):
        s = _StubStore({"reserved": (404, None), "agent-managed": self.ok("AGENT-VALUE")})
        with self.assertRaises(cp.StoreError) as cm:
            s.read("cred:svc/x", "reserved")
        self.assertEqual(str(cm.exception), "no such credential")
        self.assertEqual(s.paths, ["/v1/pantheon-creds/data/reserved/svc/x"])

    def test_agent_managed_ref_reads_only_agent_managed(self):
        s = _StubStore({"reserved": self.ok("R"), "agent-managed": self.ok("A")})
        self.assertEqual(s.read("cred:svc/x", "agent-managed"), "A")
        self.assertEqual(s.paths, ["/v1/pantheon-creds/data/agent-managed/svc/x"])

    def test_unusable_entries_are_no_such_credential_after_one_read(self):
        for doc in ({"value": ""}, {"Value": "R"}, {"value": 123}, {}, {"value": None}):
            s = _StubStore({"reserved": (200, {"data": {"data": doc}}), "agent-managed": self.ok("AGENT-VALUE")})
            with self.assertRaises(cp.StoreError) as cm:
                s.read("cred:svc/x", "reserved")
            self.assertEqual(str(cm.exception), "no such credential", doc)
            self.assertEqual(len(s.paths), 1, doc)

    def test_refusals_are_errors_with_no_body_and_one_read(self):
        for status in (403, 500, 503):
            s = _StubStore({"reserved": (status, {"errors": ["SECRET-BODY"]}),
                            "agent-managed": self.ok("AGENT-VALUE")})
            with self.assertRaises(cp.StoreError) as cm:
                s.read("cred:svc/x", "reserved")
            self.assertEqual(str(cm.exception), "store refused the read")
            self.assertNotIn("SECRET-BODY", str(cm.exception))
            self.assertEqual(len(s.paths), 1, status)

    def test_a_versioned_read_404_is_exactly_the_shared_absent_text(self):
        # T-7897: superseded-key retirement skips a record only on this exact text and refuses on any other
        # StoreError, so a wording drift here would silently turn a refusal into a skip or the reverse.
        s = _StubStore({"agent-managed": (404, None)})
        with self.assertRaises(cp.StoreError) as cm:
            s.read_version("cred:svc/x", "agent-managed", 2)
        self.assertEqual(str(cm.exception), cp.STORE_NO_SUCH_VERSION)
        for status in (403, 500, 503):
            s = _StubStore({"agent-managed": (status, {"errors": ["SECRET-BODY"]})})
            with self.assertRaises(cp.StoreError) as cm:
                s.read_version("cred:svc/x", "agent-managed", 2)
            self.assertNotEqual(str(cm.exception), cp.STORE_NO_SUCH_VERSION, status)

    def test_a_service_named_reserved_reads_reserved_reserved(self):
        s = _StubStore({"reserved": (404, None), "agent-managed": (404, None)})
        for tier in cp.TIERS:
            with self.assertRaises(cp.StoreError):
                s.read("cred:reserved/x", tier)
        self.assertEqual(s.paths, ["/v1/pantheon-creds/data/reserved/reserved/x",
                                   "/v1/pantheon-creds/data/agent-managed/reserved/x"])


class ProxyOverBaoTests(BaoBase):
    def rig(self, **kw):
        clock = kit.FakeClock()
        return self.make_rig(store=self.store(clock=clock), clock=clock, **kw)

    def test_auto_grant_and_use_injects_the_value_from_bao(self):
        rig = self.rig()
        rig.grant_ok("alpha", API, 600)
        r = rig.use("alpha")
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(rig.upstream.requests[0].header("authorization"), "Bearer " + VALUE)
        self.assertEqual(kit.find_hits(rig.secret_blobs(), kit.value_patterns()), [])

    def test_reflection_gets_value_reflected_with_a_bao_value(self):
        """Renamed (was ..._is_redacted): a reflection is refused, not redacted in place (T-6521)."""
        rig = self.rig()
        rig.upstream.behave(kit.echo())
        rig.grant_ok("alpha", API, 600)
        r = rig.use("alpha")
        self.assertEqual((r.status, r.json()), (403, {"error": "value_reflected"}), r.raw[:300])
        self.assertNotIn(b"[REDACTED", r.raw)
        self.assertEqual(kit.find_hits({"r": r.raw}, kit.value_patterns()), [])
        self.assertErr(rig.use("alpha"), 403, "lease_revoked")
        notes = [n for n in rig.notify() if n["event"] == "value_reflected"]
        self.assertEqual([(n["seat"], n["cred"], n["above_bar"]) for n in notes], [("alpha", API, True)])
        self.assertEqual(kit.find_hits(rig.secret_blobs(), kit.value_patterns()), [])

    def test_operator_approval_in_bao_issues_one_grant(self):
        rig = self.rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "pending")
        self.assertErr(rig.use("alpha", cred=ASK), 403, "no_grant")
        self.approve(rid, "approve")
        j = rig.poll("alpha", rid).json()
        self.assertEqual(j["state"], "approved")
        self.assertEqual(rig.poll("alpha", rid).json()["grant_id"], j["grant_id"])
        self.assertEqual(len(_grants(rig.ctl("alpha", "GET", "/v1/grants"))), 1)
        r = rig.use("alpha", cred=ASK)
        self.assertEqual(r.status, 200)
        self.assertEqual(rig.upstream.requests[-1].header("authorization"), "Bearer " + VALUE + "-ask")

    def test_denial_in_bao_means_no_grant(self):
        rig = self.rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        self.approve(rid, "deny")
        j = rig.poll("alpha", rid).json()
        self.assertTrue(j.get("state") == "denied" or j.get("error") == "approval_denied", j)
        self.assertEqual(_grants(rig.ctl("alpha", "GET", "/v1/grants")), [])

    def test_proxy_role_token_cannot_be_used_to_forge_an_approval(self):
        rig = self.rig()
        rid = rig.grant("alpha", ASK, 600).json()["request_id"]
        st, _ = self.bao.kv_put(APPR, rid, {"decision": "approve"}, self.w["proxy_token"])
        self.assertEqual(st, 403)
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "pending")

    def test_rotation_visible_through_the_proxy_within_30s(self):
        rig = self.rig()
        self.bao.kv_put(CREDS, "reserved/svc/api", {"value": VALUE})
        rig.grant_ok("alpha", API, 3600)
        rig.use("alpha")
        self.bao.kv_put(CREDS, "reserved/svc/api", {"value": VALUE + "-rotated"})
        rig.clock.advance(31)
        rig.use("alpha")
        self.assertEqual(rig.upstream.requests[-1].header("authorization"), "Bearer " + VALUE + "-rotated")
        self.bao.kv_put(CREDS, "reserved/svc/api", {"value": VALUE})  # restore for other tests

    def test_unreachable_store_is_503_store_unavailable(self):
        dead = cp.BaoStore(f"http://127.0.0.1:{kit.free_port()}", role_id="r", secret_id="s",
                           dev_insecure_http=True)
        rig = self.make_rig(store=dead)
        rig.grant_ok("alpha", API, 600)
        self.assertErr(rig.use("alpha"), 503, "store_unavailable")
        self.assertEqual(rig.upstream.requests, [])

    def test_bad_secret_id_is_503_not_a_leak(self):
        rig = self.make_rig(store=self.store(secret_id="not-a-real-secret-id"))
        rig.grant_ok("alpha", API, 600)
        r = rig.use("alpha")
        self.assertErr(r, 503, "store_unavailable")
        self.assertNotIn(b"not-a-real-secret-id", r.raw)
        self.assertNotIn("not-a-real-secret-id", rig.audit_path.read_text())

    def test_credential_configured_but_never_stored_is_503(self):
        def tweak(c):
            c["cred:svc/unstored"] = kit.entry(port=c[API]["destinations"][0]["port"])
        rig = self.make_rig(store=self.store(), tweak=tweak)
        rig.grant_ok("alpha", "cred:svc/unstored", 600)
        self.assertErr(rig.use("alpha", cred="cred:svc/unstored"), 503, "store_unavailable")
        self.assertEqual(rig.upstream.requests, [])


class AcquisitionBaoIntegrationTests(BaoBase):
    def setUp(self):
        self.ref = "cred:svc/acq-" + secrets.token_hex(6)
        self.creds = kit.default_creds(443)
        self.creds[self.ref] = kit.entry(tier="agent-managed")

    def rig(self):
        return self.make_rig(creds=self.creds, values={}, store=self.store())

    def body(self, operation="create", expected=0, key=None, value="dev-dummy-one", **extra):
        out = {"operation": operation, "cred": self.ref, "expected_version": expected,
               "idempotency_key": key or "i_" + secrets.token_hex(16)}
        if operation != "revert":
            out["value"] = value
        out.update(extra)
        return out

    def ok(self, rig, body, status=201):
        resp = rig.acquire("alpha", body)
        self.assertEqual(resp.status, status, resp.raw[:300])
        return resp.json()

    def test_create_cas_zero_returns_exact_version_and_persists_markers(self):
        rig = self.rig()
        got = self.ok(rig, self.body())
        stored = rig.store.read_version(self.ref, "agent-managed", 1)
        self.assertEqual((got["version"], stored["version"], stored["marker"]["version"]), (1, 1, 1))
        self.assertEqual(stored["marker"]["acquisition_receipt_id"], got["acquisition_receipt_id"])

    def test_replace_cas_preserves_prior_version_and_race_has_one_winner(self):
        rig = self.rig()
        self.ok(rig, self.body())
        self.assertEqual(rig.store.read(self.ref, "agent-managed"), "dev-dummy-one")
        barrier, out = threading.Barrier(3), []
        def go(value):
            barrier.wait()
            out.append(rig.acquire("alpha", self.body("replace", 1, value=value)))
        threads = [threading.Thread(target=go, args=(v,)) for v in ("dev-dummy-two", "dev-dummy-three")]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(r.status for r in out), [201, 409])
        self.assertEqual(rig.store.read_version(self.ref, "agent-managed", 1)["value"], "dev-dummy-one")
        current = rig.store.read_version(self.ref, "agent-managed", 2)["value"]
        self.assertEqual(rig.store.read(self.ref, "agent-managed"), current)

    def test_revert_reads_prior_version_and_creates_new_bound_version(self):
        rig = self.rig()
        self.ok(rig, self.body())
        rep = self.ok(rig, self.body("replace", 1, value="dev-dummy-two"))
        rev = self.ok(rig, self.body("revert", 2,
                                     replacement_receipt_id=rep["acquisition_receipt_id"]))
        self.assertEqual((rev["version"], rev["source_version"]), (3, 1))
        self.assertEqual(rig.store.read_version(self.ref, "agent-managed", 3)["value"], "dev-dummy-one")

    def test_restart_replay_recovers_exact_receipt_and_version_markers(self):
        rig = self.rig()
        body = self.body(key="i_" + "f" * 32)
        first = self.ok(rig, body)
        rig.restart()
        replay = self.ok(rig, {**body, "value": "ignored-dev-dummy"}, status=200)
        marker = rig.store.read_version(self.ref, "agent-managed", 1)["marker"]
        self.assertEqual((replay["acquisition_receipt_id"], marker["acquisition_receipt_id"]),
                         (first["acquisition_receipt_id"], first["acquisition_receipt_id"]))


class FetchBaoIntegrationTests(BaoBase):
    """T-6593: a fetched acquisition against the throwaway dev OpenBao. The provider is a local TLSUpstream."""
    HOST = "api.fakeprov.example"
    VALUE = "fk_devDummyFetchedValue123456"

    def setUp(self):
        from tools import credential_acquisition_recipes as recipes
        self.ref = "cred:svc/fetch-" + secrets.token_hex(6)
        self.up = kit.TLSUpstream(kit.get_pki(), self.HOST, behavior=kit.static(
            201, [("Content-Type", "application/json")], b'{"data":{"key":"' + self.VALUE.encode() + b'"}}'))
        self.addCleanup(self.up.stop)
        creds = kit.default_creds(443)
        creds[self.ref] = kit.entry(host=self.HOST, tier="agent-managed")
        self.rig = self.make_rig(upstream=self.up, creds=creds, values={}, store=self.store(),
                                 resolver=kit.DictResolver({self.HOST: ["93.184.216.34"]}))
        doc = {"schema": recipes.SCHEMA_RECIPES, "recipes": {"acq:svc/fetch": {
            "target": self.ref, "eligible_seats": ["alpha"], "auth": None,
            "request": {"method": "POST", "host": self.HOST, "port": self.up.port, "path": "/v1/keys",
                        "body": {"label": "{{label}}"}},
            "params": {"label": {"pattern": "[a-z0-9-]+", "max_len": 40}},
            "response": {"status": [201], "extract": "/data/key"}, "max_per_24h": 5}}}
        path = self.rig.tmp / "recipes.json"
        path.write_text(__import__("json").dumps(doc))
        build = self.rig._build

        def wire():
            build()
            self.rig.proxy.recipes = recipes.load_recipes(path, self.rig.proxy.creds)
            self.rig.proxy._acquisition_dial = lambda h, p, a, t: __import__("socket").create_connection(
                ("127.0.0.1", self.up.port), t)
        self.rig._build = wire
        wire()

    def fetch(self, key):
        return self.rig.ctl("alpha", "POST", "/v1/acquisitions/fetch", {
            "recipe": "acq:svc/fetch", "operation": "create", "expected_version": 0, "idempotency_key": key,
            "params": {"label": "dev-label"}})

    def test_fetched_create_writes_v1_with_a_not_exposed_marker(self):
        resp = self.fetch("i_" + "a" * 32)
        self.assertEqual(resp.status, 201, resp.raw[:300])
        got = resp.json()
        stored = self.rig.store.read_version(self.ref, "agent-managed", 1)
        self.assertEqual((stored["value"], got["version"], got["source"]), (self.VALUE, 1, "fetched"))
        self.assertEqual((stored["marker"]["exposed_at_acquisition"], stored["marker"]["source"],
                          stored["marker"]["acquisition_receipt_id"]), (False, "fetched", got["acquisition_receipt_id"]))

    def test_restart_then_replay_recovers_without_fetching_again(self):
        key = "i_" + "b" * 32
        first = self.fetch(key).json()
        self.rig.restart()
        again = self.fetch(key)
        self.assertEqual((again.status, again.json()["acquisition_receipt_id"]), (200, first["acquisition_receipt_id"]))
        self.assertEqual(len(self.up.requests), 1)


if __name__ == "__main__":
    unittest.main()
