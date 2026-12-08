"""T-6651 least-authority Telegram sendMessage specialization.

Schema source checked 2026-11-13: https://core.telegram.org/bots/api#sendmessage
No test in this module addresses Telegram or any host service.  Wire tests use a
fresh random-loopback TLSUpstream and the real local Unix-socket proxy seam.
"""

from __future__ import annotations

import io
import json
import socket
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tools import credential_proxy as cp
from tools import _credential_proxy_testkit as kit
from tools import usage_monitor


SCHEMA_SOURCE = "https://core.telegram.org/bots/api#sendmessage"
SCHEMA_CHECKED = "2026-11-13"
OPTIONAL_FIELDS = (
    "business_connection_id", "message_thread_id", "direct_messages_topic_id",
    "ephemeral_message_parameters", "parse_mode", "entities", "link_preview_options",
    "disable_notification", "protect_content", "allow_paid_broadcast", "message_effect_id",
    "suggested_post_parameters", "reply_parameters", "reply_markup",
)


class TelegramBase(kit.RigTestCase):
    def make_telegram_rig(self, behavior=None, **kw):
        up = kit.TLSUpstream(kit.get_pki(), kit.TELEGRAM_HOST, behavior=behavior)
        self.addCleanup(up.stop)
        creds = {kit.TELEGRAM_REF: kit.telegram_entry()}
        kw.setdefault("resolver", kit.DictResolver({kit.TELEGRAM_HOST: ["93.184.216.34"]}))
        rig = self.make_rig(
            upstream=up,
            creds=creds,
            values={kit.TELEGRAM_REF: kit.TELEGRAM_VALUE},
            **kw,
        )
        rig.telegram_dials = []

        def dial(host, port, address, timeout):
            rig.telegram_dials.append((host, port, address))
            return socket.create_connection(("127.0.0.1", up.port), timeout)

        rig.proxy._telegram_dial = dial
        return rig

    def authorized(self, behavior=None, **kw):
        rig = self.make_telegram_rig(behavior, **kw)
        grant = rig.grant_ok("alpha", kit.TELEGRAM_REF)
        return rig, grant

    @staticmethod
    def send(rig, text="hello"):
        return rig.ctl("alpha", "POST", "/v1/telegram/sendMessage", {"text": text})


class TelegramCredentialPolicyTests(unittest.TestCase):
    def test_exact_specialized_schema_loads_one_send_message_operation(self):
        with __import__("tempfile").TemporaryDirectory() as td:
            path = kit.write_creds_file(__import__("pathlib").Path(td) / "c.json",
                                        {kit.TELEGRAM_REF: kit.telegram_entry()})
            cs = cp.load_credentials(path)
            cred = cs.for_operation("sendMessage", "alpha")
            self.assertEqual((cred.ref, cred.operation, cred.chat_id),
                             (kit.TELEGRAM_REF, "sendMessage", kit.TELEGRAM_CHAT_ID))
            self.assertEqual((cred.header, cred.destinations), ("", ()))
            self.assertEqual((SCHEMA_CHECKED, SCHEMA_SOURCE),
                             ("2026-11-13", "https://core.telegram.org/bots/api#sendmessage"))

    def test_specialized_schema_rejects_inject_destinations_unknown_operation_bad_chat_and_duplicate_operation(self):
        cases = []
        for key, value in (
            ("inject", {"header": "Authorization", "format": "Bearer {value}"}),
            ("destinations", [{"host": "example.com", "methods": ["POST"], "path_prefixes": ["/"]}]),
        ):
            cases.append({**kit.telegram_entry(), key: value})
        cases += [kit.telegram_entry(telegram={"operation": "getMe", "chat_id": "1"}),
                  kit.telegram_entry(telegram={"operation": "sendMessage", "chat_id": ""}),
                  kit.telegram_entry(telegram={"operation": "sendMessage", "chat_id": 1})]
        with __import__("tempfile").TemporaryDirectory() as td:
            root = __import__("pathlib").Path(td)
            for i, entry in enumerate(cases):
                with self.subTest(i=i):
                    path = kit.write_creds_file(root / f"c{i}.json", {kit.TELEGRAM_REF: entry})
                    with self.assertRaises(cp.PolicyError):
                        cp.load_credentials(path)
            duplicate = {kit.TELEGRAM_REF: kit.telegram_entry(),
                         "cred:telegram/other": kit.telegram_entry()}
            path = kit.write_creds_file(root / "duplicate.json", duplicate)
            with self.assertRaises(cp.PolicyError):
                cp.load_credentials(path)


class TelegramPerSeatCredentialTests(TelegramBase):
    """T-2870: one credential per seat for the same fixed operation; the proxy picks by peer seat."""
    REF_B = "cred:telegram/usage-monitor-beta"
    VALUE_B = "987654321:dummy-beta-telegram-value-for-tests-only"

    def two_seat_rig(self):
        up = kit.TLSUpstream(kit.get_pki(), kit.TELEGRAM_HOST)
        self.addCleanup(up.stop)
        creds = {kit.TELEGRAM_REF: kit.telegram_entry(),
                 self.REF_B: kit.telegram_entry(eligible_seats=["beta"])}
        rig = self.make_rig(upstream=up, creds=creds,
                            values={kit.TELEGRAM_REF: kit.TELEGRAM_VALUE, self.REF_B: self.VALUE_B},
                            resolver=kit.DictResolver({kit.TELEGRAM_HOST: ["93.184.216.34"]}))
        rig.proxy._telegram_dial = lambda h, p, a, t: socket.create_connection(("127.0.0.1", up.port), t)
        return rig

    def test_disjoint_seats_may_share_the_operation_and_resolve_by_seat(self):
        with __import__("tempfile").TemporaryDirectory() as td:
            path = kit.write_creds_file(__import__("pathlib").Path(td) / "c.json", {
                kit.TELEGRAM_REF: kit.telegram_entry(),
                self.REF_B: kit.telegram_entry(eligible_seats=["beta"])})
            cs = cp.load_credentials(path)
        self.assertEqual(cs.for_operation("sendMessage", "alpha").ref, kit.TELEGRAM_REF)
        self.assertEqual(cs.for_operation("sendMessage", "beta").ref, self.REF_B)
        self.assertIsNone(cs.for_operation("sendMessage", "gamma"))

    def test_overlapping_seats_on_one_operation_are_rejected_at_load(self):
        with __import__("tempfile").TemporaryDirectory() as td:
            path = kit.write_creds_file(__import__("pathlib").Path(td) / "c.json", {
                kit.TELEGRAM_REF: kit.telegram_entry(),
                self.REF_B: kit.telegram_entry(eligible_seats=["alpha", "beta"])})
            with self.assertRaises(cp.PolicyError):
                cp.load_credentials(path)

    def test_each_seat_sends_with_its_own_credential_only(self):
        rig = self.two_seat_rig()
        rig.grant_ok("alpha", kit.TELEGRAM_REF)
        rig.grant_ok("beta", self.REF_B)
        self.assertEqual(rig.ctl("alpha", "POST", "/v1/telegram/sendMessage", {"text": "a"}).status, 200)
        self.assertEqual(rig.ctl("beta", "POST", "/v1/telegram/sendMessage", {"text": "b"}).status, 200)
        targets = [r.target for r in rig.upstream.requests]
        self.assertEqual(targets, [f"/bot{kit.TELEGRAM_VALUE}/sendMessage", f"/bot{self.VALUE_B}/sendMessage"])

    def test_a_seat_cannot_obtain_a_grant_for_another_seats_credential(self):
        rig = self.two_seat_rig()
        self.assertErr(rig.grant("beta", kit.TELEGRAM_REF), 403, "not_eligible")
        self.assertErr(rig.ctl("gamma", "POST", "/v1/telegram/sendMessage", {"text": "g"}),
                       403, "not_eligible")
        self.assertEqual(rig.upstream.connections, 0)

    def test_audit_names_the_resolved_credential_and_no_token(self):
        rig = self.two_seat_rig()
        rig.grant_ok("beta", self.REF_B)
        rig.ctl("beta", "POST", "/v1/telegram/sendMessage", {"text": "b"})
        rows = [json.loads(l) for l in open(rig.audit_path) if '"event": "use"' in l or '"event":"use"' in l]
        self.assertEqual([r["cred"] for r in rows], [self.REF_B])
        self.assertNotIn(self.VALUE_B, open(rig.audit_path).read())


class TelegramProtocolTests(TelegramBase):
    def test_text_boundaries_one_and_4096_unicode_succeed(self):
        rig, _ = self.authorized()
        for text in ("x", "\U0001f642" * 4096):
            with self.subTest(length=len(text)):
                response = self.send(rig, text)
                self.assertEqual(response.status, 200, response.raw[:300])
        self.assertEqual([json.loads(r.body) for r in rig.upstream.requests],
                         [{"chat_id": kit.TELEGRAM_CHAT_ID, "text": "x"},
                          {"chat_id": kit.TELEGRAM_CHAT_ID, "text": "\U0001f642" * 4096}])

    def test_empty_4097_non_string_and_invalid_json_are_refused_before_store_or_upstream(self):
        rig, _ = self.authorized()
        bad = [{"text": ""}, {"text": "x" * 4097}, {"text": 1}, {"text": None}]
        with mock.patch.object(rig.store, "read", wraps=rig.store.read) as read:
            for body in bad:
                with self.subTest(body_type=type(body["text"]).__name__):
                    self.assertErr(rig.ctl("alpha", "POST", "/v1/telegram/sendMessage", body),
                                   400, "bad_request")
            self.assertErr(rig.ctl("alpha", "POST", "/v1/telegram/sendMessage", b"{"),
                           400, "bad_request")
            read.assert_not_called()
        self.assertEqual(rig.upstream.connections, 0)

    def test_all_vendor_optional_and_caller_control_fields_are_refused(self):
        rig, _ = self.authorized()
        with mock.patch.object(rig.store, "read", wraps=rig.store.read) as read:
            for key in ("method", "path", "query", "chat_id", "content_type", *OPTIONAL_FIELDS):
                with self.subTest(key=key):
                    response = rig.ctl("alpha", "POST", "/v1/telegram/sendMessage",
                                       {"text": "hello", key: False})
                    self.assertErr(response, 400, "bad_request")
            read.assert_not_called()
        self.assertEqual(rig.upstream.connections, 0)

    def test_wrong_local_method_case_path_query_content_type_and_duplicate_headers_are_refused(self):
        rig, _ = self.authorized()
        with mock.patch.object(rig.store, "read", wraps=rig.store.read) as read:
            for method, path in (("GET", "/v1/telegram/sendMessage"),
                                 ("POST", "/v1/telegram/sendmessage"),
                                 ("POST", "/v1/telegram/sendMessage?chat_id=1")):
                with self.subTest(method=method, path=path):
                    response = rig.ctl("alpha", method, path, {"text": "hello"})
                    self.assertNotEqual(response.status, 200)
            body = b'{"text":"hello"}'
            response = kit.uhttp(rig.data("alpha"), "POST", "/v1/telegram/sendMessage",
                                 [("Content-Type", "text/plain")], body, host=kit.CONTROL_HOST)
            self.assertErr(response, 400, "bad_request")
            duplicate_host = kit.build_request(
                "POST", "/v1/telegram/sendMessage",
                [("Host", kit.CONTROL_HOST), ("Host", "else.invalid"),
                 ("Content-Type", "application/json")], body, host=None)
            self.assertErr(kit.raw_request(rig.data("alpha"), duplicate_host), 400, "bad_request")
            duplicate_type = kit.build_request(
                "POST", "/v1/telegram/sendMessage",
                [("Host", kit.CONTROL_HOST), ("Content-Type", "application/json"),
                 ("Content-Type", "application/json")], body, host=None)
            self.assertErr(kit.raw_request(rig.data("alpha"), duplicate_type), 400, "bad_request")
            wrong_host = kit.uhttp(rig.data("alpha"), "POST", "/v1/telegram/sendMessage",
                                   [("Content-Type", "application/json")], body, host="else.invalid")
            self.assertErr(wrong_host, 400, "no_credential_header")
            read.assert_not_called()
        self.assertEqual(rig.upstream.connections, 0)

    def test_generic_data_forwarding_refuses_specialized_credential_before_store_or_upstream(self):
        rig, _ = self.authorized()
        with mock.patch.object(rig.store, "read", wraps=rig.store.read) as read:
            response = rig.use("alpha", "/api/x", cred=kit.TELEGRAM_REF)
            read.assert_not_called()
        self.assertErr(response, 403, "operation_only")
        self.assertEqual(rig.upstream.connections, 0)

    def test_admin_plane_has_no_telegram_operation(self):
        rig = self.make_telegram_rig()
        response = rig.admin("POST", "/v1/telegram/sendMessage", {"text": "hello"})
        self.assertErr(response, 404, "not_found")
        self.assertEqual(rig.upstream.connections, 0)


class TelegramAuthorizationTests(TelegramBase):
    def test_kernel_mapped_eligible_peer_with_live_grant_can_send(self):
        rig, _ = self.authorized()
        self.assertEqual(self.send(rig).status, 200)
        self.assertEqual(len(rig.upstream.requests), 1)

    def test_unmapped_ineligible_and_ungranted_callers_stop_before_store_and_upstream(self):
        rig = self.make_telegram_rig()
        with mock.patch.object(rig.store, "read", wraps=rig.store.read) as read:
            self.assertErr(self.send(rig), 403, "no_grant")
            self.assertErr(rig.ctl("beta", "POST", "/v1/telegram/sendMessage", {"text": "hello"}),
                           403, "not_eligible")
            response = kit.uhttp(rig.data(99999), "POST", "/v1/telegram/sendMessage",
                                 [("Content-Type", "application/json")], b'{"text":"hello"}',
                                 host=kit.CONTROL_HOST)
            self.assertErr(response, 403, "unknown_caller")
            read.assert_not_called()
        self.assertEqual(rig.upstream.connections, 0)

    def test_expired_and_revoked_grants_stop_before_send(self):
        rig, grant = self.authorized()
        rig.clock.advance(20000)
        self.assertErr(self.send(rig), 403, "lease_expired")
        rig2, grant2 = self.authorized()
        self.assertEqual(rig2.ctl("alpha", "DELETE", f"/v1/grants/{grant2['grant_id']}").status, 204)
        self.assertErr(self.send(rig2), 403, "lease_revoked")
        self.assertEqual(rig.upstream.connections + rig2.upstream.connections, 0)

    def test_midflight_expiry_and_revoke_abort_and_withhold_success(self):
        for action in ("expire", "revoke"):
            with self.subTest(action=action):
                release = threading.Event()
                rig, grant = self.authorized(kit.block_on(release))
                result = []
                thread = threading.Thread(target=lambda: result.append(self.send(rig)), daemon=True)
                thread.start()
                self.assertTrue(rig.upstream.wait_arrivals(1))
                if action == "expire":
                    rig.clock.advance(20000)
                else:
                    response = rig.ctl("alpha", "DELETE", f"/v1/grants/{grant['grant_id']}")
                    self.assertEqual(response.status, 204)
                release.set()
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(result), 1)
                self.assertNotEqual(result[0].status, 200)
                self.assertIn(result[0].json().get("error"), ("lease_expired", "lease_revoked"))


class TelegramWireIntegrationTests(TelegramBase):
    def test_real_proxy_constructs_fixed_tls_post_host_path_and_exact_json(self):
        rig, _ = self.authorized()
        self.assertEqual(self.send(rig, "hello \u2603").status, 200)
        (request,) = rig.upstream.requests
        self.assertEqual(rig.telegram_dials, [(kit.TELEGRAM_HOST, 443, "93.184.216.34")])
        self.assertEqual((request.method, request.target, request.sni),
                         ("POST", f"/bot{kit.TELEGRAM_VALUE}/sendMessage", kit.TELEGRAM_HOST))
        self.assertEqual(request.header("Host"), kit.TELEGRAM_HOST)
        self.assertEqual(request.header("Content-Type"), "application/json")
        self.assertEqual(request.body.decode(),
                         json.dumps({"chat_id": kit.TELEGRAM_CHAT_ID, "text": "hello \u2603"},
                                    separators=(",", ":"), ensure_ascii=False))

    def test_redirect_is_not_followed_and_location_is_not_returned(self):
        def redirect_json(handler, _request, _upstream):
            kit.send(handler, 302, [("Location", "https://example.invalid/"),
                                    ("Content-Type", "application/json")], b'{"ok":true}')

        rig, _ = self.authorized(redirect_json)
        response = self.send(rig)
        self.assertErr(response, 502, "upstream_error")
        self.assertNotIn(b"example.invalid", response.raw)
        self.assertEqual(rig.upstream.connections, 1)

    def test_success_returns_only_fixed_value_blind_shape_and_bounded_audit(self):
        body = json.dumps({"ok": True, "result": {"text": "vendor echo", "chat": {"id": 1}}}).encode()
        rig, _ = self.authorized(kit.static(200, [("Content-Type", "application/json")], body))
        response = self.send(rig, "caller text")
        self.assertEqual(response.json(), {"ok": True})
        self.assertNotIn(b"vendor echo", response.raw)
        uses = rig.audit("use")
        self.assertEqual(len(uses), 1)
        self.assertEqual((uses[0]["method"], uses[0]["host"], uses[0]["path"]),
                         ("POST", kit.TELEGRAM_HOST, "/sendMessage"))
        self.assertNotIn("caller text", json.dumps(uses[0]))

    def test_vendor_error_exception_malformed_oversize_and_url_are_value_blind(self):
        cases = [
            kit.static(400, [("Content-Type", "application/json")],
                       json.dumps({"ok": False, "description": kit.TELEGRAM_VALUE}).encode()),
            kit.static(200, [("Content-Type", "application/json")], b"not-json"),
            kit.static(200, [("Content-Type", "application/json")], b"[]"),
            kit.static(200, [("Content-Type", "application/json")], b'{"ok":false}'),
            kit.huge(cp.MAX_RESPONSE + 1),
        ]
        for behavior in cases:
            with self.subTest(behavior=behavior):
                rig, _ = self.authorized(behavior)
                response = self.send(rig)
                self.assertIn(response.status, (403, 502), response.raw[:300])
                self.assertIn(response.json().get("error"), ("upstream_error", "value_reflected"))
                self.assertNotIn(kit.TELEGRAM_VALUE.encode(), response.raw)
        exception_canary = "dummy-dial-exception-must-not-escape"
        rig, _ = self.authorized()
        rig.proxy._telegram_dial = mock.Mock(side_effect=OSError(exception_canary))
        response = self.send(rig)
        self.assertErr(response, 502, "upstream_error")
        self.assertNotIn(exception_canary, response.raw.decode() + rig.capture.text())

        bad_tls = kit.TLSUpstream(kit.get_pki(), kit.TELEGRAM_HOST, cert_for="wrong.example.com")
        self.addCleanup(bad_tls.stop)
        rig2 = self.make_rig(
            upstream=bad_tls,
            creds={kit.TELEGRAM_REF: kit.telegram_entry()},
            values={kit.TELEGRAM_REF: kit.TELEGRAM_VALUE},
            resolver=kit.DictResolver({kit.TELEGRAM_HOST: ["93.184.216.34"]}),
        )
        rig2.proxy._telegram_dial = lambda _host, _port, _address, timeout: socket.create_connection(
            ("127.0.0.1", bad_tls.port), timeout)
        rig2.grant_ok("alpha", kit.TELEGRAM_REF)
        self.assertErr(self.send(rig2), 502, "upstream_tls_error")


class TelegramNonExposureTests(TelegramBase):
    def test_reflected_credential_revokes_grant_and_returns_fixed_refusal(self):
        reflected = json.dumps({"ok": True, "result": kit.TELEGRAM_VALUE}).encode()
        behaviors = (
            kit.static(200, [("Content-Type", "application/json")], reflected),
            kit.static(200, [("Content-Type", "application/json"),
                             ("X-Reflected-Dummy", kit.TELEGRAM_VALUE)], b'{"ok":true}'),
        )
        for behavior in behaviors:
            with self.subTest(behavior=behavior):
                rig, _ = self.authorized(behavior)
                self.assertErr(self.send(rig), 403, "value_reflected")
                self.assertErr(self.send(rig), 403, "lease_revoked")

    def test_credential_canary_absent_from_every_outward_surface(self):
        rig, _ = self.authorized()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            response = self.send(rig, "safe dummy text")
        blobs = [response.raw, out.getvalue().encode(), err.getvalue().encode(),
                 rig.capture.text().encode(), json.dumps(rig.audit()).encode(),
                 "\0".join(sys.argv).encode()]
        blobs.extend(v if isinstance(v, bytes) else str(v).encode()
                     for v in rig.secret_blobs().values())
        canary = kit.TELEGRAM_VALUE.encode()
        self.assertTrue(all(canary not in blob for blob in blobs))


class TelegramAuditTests(TelegramBase):
    def test_audit_failure_withholds_send_admission_or_success_and_records_are_bounded(self):
        rig, _ = self.authorized()
        with mock.patch.object(rig.proxy.audit, "gate", side_effect=cp.Refusal("audit_unavailable")):
            self.assertErr(self.send(rig), 503, "audit_unavailable")
        self.assertEqual(rig.upstream.connections, 0)

        rig2, _ = self.authorized()
        original = rig2.proxy.audit.write

        def fail_use(event, **fields):
            if event == "use":
                raise cp.Refusal("audit_unavailable")
            return original(event, **fields)

        with mock.patch.object(rig2.proxy.audit, "write", side_effect=fail_use):
            response = self.send(rig2, "must stay out of audit")
        self.assertErr(response, 503, "audit_unavailable")
        self.assertEqual(len(rig2.upstream.requests), 1)
        serialized = json.dumps(rig2.audit())
        self.assertNotIn("must stay out of audit", serialized)
        self.assertNotIn(kit.TELEGRAM_VALUE, serialized)


class UsageMonitorBrokerIntegrationTests(TelegramBase):
    REF_ALPHA = "cred:telegram/usage-monitor-alpha"

    def usage_monitor_rig(self, *, eligible=True):
        up = kit.TLSUpstream(kit.get_pki(), kit.TELEGRAM_HOST)
        self.addCleanup(up.stop)
        entry = kit.telegram_entry(eligible_seats=["alpha"] if eligible else ["beta"])
        rig = self.make_rig(
            upstream=up,
            creds={self.REF_ALPHA: entry},
            values={self.REF_ALPHA: kit.TELEGRAM_VALUE},
            resolver=kit.DictResolver({kit.TELEGRAM_HOST: ["93.184.216.34"]}),
        )
        rig.proxy._telegram_dial = lambda _host, _port, _address, timeout: socket.create_connection(
            ("127.0.0.1", up.port), timeout)
        return rig

    def test_real_usage_monitor_broker_client_reaches_proxy_and_fixed_fake_tls_wire(self):
        rig, _ = self.authorized()
        with mock.patch.dict("os.environ", {"PANTHEON_CREDPROXY_SOCKET": rig.data("alpha")}), \
                mock.patch.object(usage_monitor, "read_telegram_token",
                                  side_effect=AssertionError("legacy token file read")):
            self.assertTrue(usage_monitor.send_telegram("real local seam", "credential-proxy"))
        (request,) = rig.upstream.requests
        self.assertEqual(json.loads(request.body),
                         {"chat_id": kit.TELEGRAM_CHAT_ID, "text": "real local seam"})
        self.assertEqual((request.method, request.sni), ("POST", kit.TELEGRAM_HOST))

    def test_no_preissued_grant_whoami_grant_resend_reaches_one_upstream(self):
        rig = self.usage_monitor_rig()
        self.assertEqual(rig.audit("grant_issued"), [])
        calls = []
        real_client = cp._client_json

        def record(socket_path, method, path, body=None):
            result = real_client(socket_path, method, path, body)
            calls.append((method, path, body, result[0], (result[1] or {}).get("error")))
            return result

        with mock.patch.dict("os.environ", {"PANTHEON_CREDPROXY_SOCKET": rig.data("alpha")}), \
                mock.patch.object(usage_monitor, "read_telegram_token",
                                  side_effect=AssertionError("legacy token file read")), \
                mock.patch.object(usage_monitor.credential_proxy, "_client_json",
                                  side_effect=record):
            self.assertTrue(usage_monitor.send_telegram("real regrant seam", "credential-proxy"))

        self.assertEqual(calls, [
            ("POST", "/v1/telegram/sendMessage", {"text": "real regrant seam"}, 403, "no_grant"),
            ("GET", "/v1/whoami", None, 200, None),
            ("POST", "/v1/grants", {
                "cred": self.REF_ALPHA, "reason": "T-2870 usage_monitor alert"}, 201, None),
            ("POST", "/v1/telegram/sendMessage", {"text": "real regrant seam"}, 200, None),
        ])
        self.assertEqual(len(rig.upstream.requests), 1)
        request = rig.upstream.requests[0]
        self.assertEqual((request.method, request.target),
                         ("POST", f"/bot{kit.TELEGRAM_VALUE}/sendMessage"))
        self.assertEqual(json.loads(request.body),
                         {"chat_id": kit.TELEGRAM_CHAT_ID, "text": "real regrant seam"})
        self.assertEqual([(row["error"], row["cred"]) for row in rig.audit("use_denied")],
                         [("no_grant", self.REF_ALPHA)])
        self.assertEqual([row["cred"] for row in rig.audit("grant_issued")], [self.REF_ALPHA])
        self.assertEqual([row["cred"] for row in rig.audit("use")], [self.REF_ALPHA])
        self.assertNotIn(kit.TELEGRAM_VALUE, rig.audit_path.read_text())

    def test_ineligible_seat_does_not_regrant_or_resend(self):
        rig = self.usage_monitor_rig(eligible=False)
        calls = []
        real_client = cp._client_json

        def record(socket_path, method, path, body=None):
            result = real_client(socket_path, method, path, body)
            calls.append((method, path, result[0], (result[1] or {}).get("error")))
            return result

        with mock.patch.dict("os.environ", {"PANTHEON_CREDPROXY_SOCKET": rig.data("alpha")}), \
                mock.patch.object(usage_monitor.credential_proxy, "_client_json",
                                  side_effect=record), \
                redirect_stderr(io.StringIO()):
            self.assertFalse(usage_monitor.send_telegram("ineligible", "credential-proxy"))

        self.assertEqual(calls,
                         [("POST", "/v1/telegram/sendMessage", 403, "not_eligible")])
        self.assertEqual(rig.upstream.connections, 0)
        self.assertEqual(rig.audit("grant_issued"), [])
        self.assertEqual([row["error"] for row in rig.audit("use_denied")], ["not_eligible"])


if __name__ == "__main__":
    unittest.main()
