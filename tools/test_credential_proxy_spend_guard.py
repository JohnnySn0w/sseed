#!/usr/bin/env python3
"""ORG-107 A-4 (T-6595): a usage-billed credential loads only with a spend_guard attestation.

Gate: tools/credential_proxy.py _validate_common. Rules (HO rulings 2026-11-15):
- `billing: usage` is the authoritative money signal; it requires blast_radius.money_credentials != none.
- The reverse (money != none, billing absent) keeps loading: A-4 is about usage billing only.
- Both tiers are gated. spend_guard on a non-billing entry is refused.
- grant_issued / use / run audit records carry spend_guard_kind + spend_guard_ref, only for billing credentials.
- A provider-limit / budget-alert attestation older than 90 days logs spend_guard_stale at startup, never refuses.
"""
import copy
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import credential_proxy as cp  # noqa: E402
from tools import _credential_proxy_testkit as kit  # noqa: E402
from tools._credential_proxy_testkit import API, RigTestCase  # noqa: E402
from tools._credential_templates_testkit import LS, SSH_CRED, TemplateTestCase  # noqa: E402

BOUNDED_MONEY = dict(kit.BLAST_NONE, money_credentials="bounded")
LIMIT = {"kind": "provider-limit", "provider": "anthropic", "evidence": "T-6697#limit-set",
         "verified_at": "2026-11-01T00:00:00Z"}
ALERT = {"kind": "budget-alert", "provider": "anthropic", "evidence": "ledger:2026-W46#alert",
         "verified_at": "2026-11-01T00:00:00.123Z"}
UNGUARDED = {"kind": "operator-unguarded", "ref": "TG 13999", "accepted_at": "2026-11-01T00:00:00Z"}
TOOLS = Path(__file__).resolve().parent


def billed(guard=LIMIT, **over):
    e = kit.entry(port=443, blast_radius=dict(BOUNDED_MONEY), billing="usage")
    if guard is not None:
        e["spend_guard"] = copy.deepcopy(guard)
    e.update(over)
    return e


class SpendGuardLoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cp-sg-")
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def _load(self, entry, *, clock=None):
        p = Path(self.tmp) / "credentials.json"
        p.write_text(json.dumps({"schema": cp.SCHEMA_CREDS, "credentials": {"cred:svc/api": entry}}))
        return cp.load_credentials(p, clock=clock).get("cred:svc/api")

    def _refused(self, entry, label):
        with self.assertRaises(cp.PolicyError, msg=label):
            self._load(entry)

    def test_valid_attestations_load_on_both_tiers_and_all_kinds(self):
        for guard in (LIMIT, ALERT, UNGUARDED):
            for tier in cp.TIERS:
                c = self._load(billed(guard, tier=tier))
                self.assertEqual((c.billing, c.spend_guard), ("usage", guard), (guard["kind"], tier))
        ssh = {k: v for k, v in billed().items() if k not in ("inject", "destinations")}
        ssh["kind"] = "ssh-private-key"
        self.assertEqual(self._load(ssh).billing, "usage")

    def test_billing_usage_without_guard_is_refused_for_every_kind(self):
        self._refused(billed(None), "http-header")
        ssh = {k: v for k, v in billed(None).items() if k not in ("inject", "destinations")}
        ssh["kind"] = "ssh-private-key"
        self._refused(ssh, "ssh-private-key")
        tg = kit.telegram_entry(blast_radius=dict(BOUNDED_MONEY), billing="usage")
        self._refused(tg, "telegram")
        tg["spend_guard"] = dict(UNGUARDED)
        self.assertEqual(self._load(tg).spend_guard, UNGUARDED)

    def test_malformed_attestations_are_refused(self):
        def drop(g, k):
            return {x: v for x, v in g.items() if x != k}
        cases = {"not an object": "provider-limit", "null": None, "list": [LIMIT], "empty": {},
                 "unknown kind": dict(LIMIT, kind="limit"), "kind not str": dict(LIMIT, kind=1),
                 "extra key": dict(LIMIT, note="x"), "unguarded extra key": dict(UNGUARDED, provider="p"),
                 "limit with ref key": dict(drop(LIMIT, "evidence"), ref="x"),
                 "unguarded with evidence": dict(drop(UNGUARDED, "ref"), evidence="x")}
        for k in ("kind", "provider", "evidence", "verified_at"):
            cases[f"limit missing {k}"] = drop(LIMIT, k)
        for k in ("kind", "ref", "accepted_at"):
            cases[f"unguarded missing {k}"] = drop(UNGUARDED, k)
        for k in ("provider", "evidence"):
            cases[f"empty {k}"] = dict(LIMIT, **{k: ""})
            cases[f"non-str {k}"] = dict(LIMIT, **{k: 5})
            cases[f"control char {k}"] = dict(LIMIT, **{k: "a\nb"})
            cases[f"over-long {k}"] = dict(LIMIT, **{k: "x" * 201})
        cases["empty ref"] = dict(UNGUARDED, ref="")
        cases["whitespace-only ref"] = dict(UNGUARDED, ref="  ")
        cases["over-long ref"] = dict(UNGUARDED, ref="x" * 201)
        for ts in ("", "yesterday", "2026-11-01", "2026-11-01T00:00:00", "2026-11-01T00:00:00+00:00",
                   "2026-13-01T00:00:00Z", "2026-11-01 00:00:00Z", 1762000000, None, "2999-01-01T00:00:00Z"):
            cases[f"verified_at {ts!r}"] = dict(LIMIT, verified_at=ts)
            cases[f"accepted_at {ts!r}"] = dict(UNGUARDED, accepted_at=ts)
        for label, guard in cases.items():
            self._refused(billed(guard), label)

    def test_future_skew_boundary_uses_the_injected_load_clock(self):
        clock = kit.FakeClock()
        at_limit = kit.iso(clock.time() + cp._GUARD_SKEW_S)
        over_limit = kit.iso(clock.time() + cp._GUARD_SKEW_S + 0.001)
        with mock.patch.object(cp.time, "time", side_effect=AssertionError("ambient clock used")):
            self.assertEqual(self._load(billed(dict(LIMIT, verified_at=at_limit)), clock=clock).billing, "usage")
            with self.assertRaises(cp.PolicyError):
                self._load(billed(dict(LIMIT, verified_at=over_limit)), clock=clock)

    def test_billing_value_must_be_known(self):
        for b in ("", "free", "Usage", None, True, ["usage"]):
            self._refused(billed(billing=b), f"billing {b!r}")
        self.assertEqual(self._load(kit.entry(port=443, billing="none")).billing, "none")

    def test_usage_billing_with_no_money_blast_radius_is_a_contradiction(self):
        self._refused(billed(blast_radius=dict(kit.BLAST_NONE)), "usage + money none")
        self.assertEqual(self._load(billed(blast_radius=dict(kit.BLAST_NONE, money_credentials="unbounded"))).billing,
                         "usage")

    def test_reverse_direction_keeps_loading(self):
        """money_credentials != none with no billing declaration is NOT gated: A-4 is about usage billing only."""
        c = self._load(kit.entry(port=443, blast_radius=dict(BOUNDED_MONEY)))
        self.assertEqual((c.billing, c.spend_guard), ("none", None))
        c = self._load(kit.entry(port=443, blast_radius=dict(BOUNDED_MONEY), billing="none"))
        self.assertEqual(c.billing, "none")

    def test_guard_on_a_non_billing_entry_is_refused(self):
        self._refused(kit.entry(port=443, spend_guard=dict(LIMIT)), "guard, billing absent")
        self._refused(kit.entry(port=443, billing="none", spend_guard=dict(LIMIT)), "guard, billing none")

    def test_non_money_entries_are_unaffected(self):
        c = self._load(kit.entry(port=443))
        self.assertEqual((c.billing, c.spend_guard), ("none", None))
        for name in ("credential_proxy.credentials.t2870.json", "credential_proxy.credentials.example.json"):
            cs = cp.load_credentials(TOOLS / name)
            for ref in cs.refs():
                if (name, ref) == ("credential_proxy.credentials.t2870.json", "cred:anthropic/echo"):
                    continue   # the one usage-billed entry (T-6697); its guard is pinned in test_credential_proxy_t2870_anthropic
                if (name, ref) == ("credential_proxy.credentials.example.json", "cred:openrouter/workload"):
                    continue   # T-6592's dark first real recipe; pinned in test_credential_proxy_openrouter_recipe
                self.assertEqual((cs.get(ref).billing, cs.get(ref).spend_guard), ("none", None), (name, ref))


def _make_billed(guard):
    def tweak(d):
        d[API] = billed(guard, tier="agent-managed", **{"destinations": d[API]["destinations"]})
    return tweak


class SpendGuardAuditTests(RigTestCase):
    def _use(self, rig):
        gid = rig.grant_ok("alpha", API, 600)["grant_id"]
        rig.upstream.behave(kit.static(200, [("Content-Type", "text/plain")], b"ok"))
        self.assertEqual(rig.use("alpha").status, 200)
        return gid

    def test_grant_and_use_records_carry_kind_and_ref(self):
        for guard, kind, ref in ((LIMIT, "provider-limit", LIMIT["evidence"]),
                                 (ALERT, "budget-alert", ALERT["evidence"]),
                                 (UNGUARDED, "operator-unguarded", UNGUARDED["ref"])):
            rig = self.make_rig(tweak=_make_billed(guard))
            self._use(rig)
            for ev in ("grant_issued", "use"):
                (rec,) = rig.audit(ev)
                self.assertEqual((rec["spend_guard_kind"], rec["spend_guard_ref"]), (kind, ref), (ev, kind))
            text = rig.audit_path.read_text()
            self.assertNotIn(kit.VALUE, text)

    def test_failed_generic_use_after_send_carries_guard_fields(self):
        rig = self.make_rig(tweak=_make_billed(LIMIT))
        rig.grant_ok("alpha", API, 600)
        rig.upstream.behave(kit.huge(cp.MAX_RESPONSE + 1))
        self.assertEqual(rig.use("alpha").status, 502)
        (rec,) = rig.audit("use")
        self.assertEqual((rec["error"], rec["spend_guard_kind"], rec["spend_guard_ref"]),
                         ("upstream_error", "provider-limit", LIMIT["evidence"]))

    def _telegram_rig(self, behavior):
        up = kit.TLSUpstream(kit.get_pki(), kit.TELEGRAM_HOST, behavior=behavior)
        self.addCleanup(up.stop)
        blast = dict(BOUNDED_MONEY, outward_identity="bounded")
        entry = kit.telegram_entry(blast_radius=blast, billing="usage", spend_guard=dict(LIMIT))
        rig = self.make_rig(upstream=up, creds={kit.TELEGRAM_REF: entry},
                            values={kit.TELEGRAM_REF: kit.TELEGRAM_VALUE},
                            resolver=kit.DictResolver({kit.TELEGRAM_HOST: ["93.184.216.34"]}))
        rig.proxy._telegram_dial = lambda _h, _p, _a, timeout: socket.create_connection(
            ("127.0.0.1", up.port), timeout)
        rig.grant_ok("alpha", kit.TELEGRAM_REF)
        return rig

    def test_telegram_success_and_failed_use_after_send_carry_guard_fields(self):
        success = self._telegram_rig(kit.static(
            200, [("Content-Type", "application/json")], b'{"ok":true,"result":{}}'))
        self.assertEqual(success.ctl("alpha", "POST", "/v1/telegram/sendMessage", {"text": "ok"}).status, 200)
        failed = self._telegram_rig(kit.huge(cp.MAX_RESPONSE + 1))
        self.assertEqual(failed.ctl("alpha", "POST", "/v1/telegram/sendMessage", {"text": "fail"}).status, 502)
        for rig, error in ((success, None), (failed, "upstream_error")):
            (rec,) = rig.audit("use")
            self.assertEqual((rec.get("error"), rec["spend_guard_kind"], rec["spend_guard_ref"]),
                             (error, "provider-limit", LIMIT["evidence"]))

    def test_non_billing_records_have_no_spend_guard_keys(self):
        rig = self.make_rig()
        self._use(rig)
        for ev in ("grant_issued", "use", "grant_requested"):
            for rec in rig.audit(ev):
                self.assertFalse([k for k in rec if k.startswith("spend_guard")], (ev, rec))

    def test_operator_approved_grant_and_approval_records_carry_kind_and_ref(self):
        def tweak(d):
            d[API] = billed(LIMIT, tier="agent-managed", always_ask=True, destinations=d[API]["destinations"])
        rig = self.make_rig(tweak=tweak)
        r = rig.grant("alpha", API, 600)
        self.assertEqual(r.status, 202, r.raw[:300])
        rid = r.json()["request_id"]
        rig.store.set_approval(rid, "approve")
        rig.clock.advance(30)
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "approved")
        for ev in ("grant_issued", "approval_granted"):
            recs = rig.audit(ev)
            self.assertTrue(recs, ev)
            self.assertEqual((recs[0]["spend_guard_kind"], recs[0]["spend_guard_ref"]),
                             ("provider-limit", LIMIT["evidence"]), ev)

    def test_stale_provider_attestation_warns_at_startup_and_never_refuses(self):
        old = dict(LIMIT, verified_at="2026-01-01T00:00:00Z")      # fake clock sits in 2027-01: > 90 days
        rig = self.make_rig(tweak=_make_billed(old))
        (rec,) = rig.audit("spend_guard_stale")
        self.assertEqual(rec["cred"], API)
        self.assertEqual(rec["spend_guard_kind"], "provider-limit")
        self.assertEqual(rig.grant("alpha", API, 600).status, 201)    # still serves

    def test_fresh_and_unguarded_attestations_do_not_warn(self):
        for guard in (LIMIT, UNGUARDED, dict(UNGUARDED, accepted_at="2025-01-01T00:00:00Z")):
            rig = self.make_rig(tweak=_make_billed(guard))
            self.assertEqual(rig.audit("spend_guard_stale"), [], guard["kind"])


class SpendGuardRunAuditTests(TemplateTestCase):
    def test_run_started_and_finished_carry_guard_fields(self):
        def tweak(entry):
            entry.update(blast_radius=dict(BOUNDED_MONEY), billing="usage", spend_guard=dict(LIMIT))

        rig = self.make_trig(branches={"main": 1}, tweak_ssh_cred=tweak)
        rig.grant_template_ok("alpha", LS, 600)
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)
        for event in ("run_started", "run_finished"):
            (rec,) = rig.audit(event)
            self.assertEqual((rec["cred"], rec["spend_guard_kind"], rec["spend_guard_ref"]),
                             (SSH_CRED, "provider-limit", LIMIT["evidence"]), event)


if __name__ == "__main__":
    unittest.main()
