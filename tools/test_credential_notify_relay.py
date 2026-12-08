#!/usr/bin/env python3
"""Behavior contract for the T-6504 credential-proxy Telegram relay.

Fixtures are emitted by the real credential_proxy.Notifier/Auditor classes rather than
hand-built guesses at their on-disk schemas.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import credential_proxy as cp
from tools import credential_notify_relay as relay
from tools import _credential_proxy_testkit as kit


class Sender:
    def __init__(self, outcomes=()):
        self.messages: list[str] = []
        self._outcomes = iter(outcomes)

    def __call__(self, message: str) -> bool:
        self.messages.append(message)
        return next(self._outcomes, True)


class CredentialNotifyRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.spool = self.root / "notify"
        self.spool.mkdir()
        self.state = self.root / "relay-state.json"
        self.audit = self.root / "audit.jsonl"
        self.clock = kit.FakeClock()
        self.notifier = cp.Notifier(self.spool, self.clock)

    def emit(self, event: str, **fields) -> None:
        self.notifier.emit(event, **fields)

    def run_cycle(self, sender: Sender, *, now: float | None = None,
                  spool: Path | None = None, digest_hour: int | None = None) -> int:
        return relay.run_once(
            spool_dir=spool or self.spool,
            audit_path=self.audit,
            state_path=self.state,
            send=sender,
            now=self.clock.time() if now is None else now,
            **({} if digest_hour is None else {"digest_hour": digest_hour}),
        )

    def test_empty_spool_is_a_noop(self) -> None:
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [])

    def test_unflagged_cli_refuses_without_reaching_production_sender(self) -> None:
        with mock.patch.object(relay, "_send_production",
                               side_effect=AssertionError("must not send")):
            self.assertEqual(relay.main([]), 64)

    def test_production_sender_uses_brokered_credential_proxy_path(self) -> None:
        with mock.patch("tools.usage_monitor.send_telegram", return_value=True) as send:
            self.assertTrue(relay._send_production("bounded text"))
        send.assert_called_once_with("bounded text", "credential-proxy")

    def test_isolated_direct_entrypoint_imports_sender_and_retains_failed_source(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "9" * 32)
        result = subprocess.run(
            [sys.executable, "-I", str(Path(relay.__file__)), "--deliver",
             "--spool-dir", str(self.spool), "--audit-path", str(self.audit),
             "--state-path", str(self.state)],
            env={"PATH": "/usr/bin:/bin", "PANTHEON_CREDPROXY_SOCKET": str(self.root / "missing.sock")},
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage_monitor: credential-proxy send failed", result.stderr)
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_real_pending_record_is_urgent_and_auto_grants_wait_for_the_digest(self) -> None:
        rid = "r_" + "1" * 32
        self.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                  ttl_s=600, reason="routine one", grant_id="g_" + "a" * 24)
        self.emit("approval_pending", seat="beta", cred="cred:svc/ask", decision="ask",
                  ttl_s=900, reason="operator review", request_id=rid)
        self.emit("grant_issued", seat="gamma", cred="cred:svc/pub", decision="auto",
                  ttl_s=60, reason="routine two", grant_id="g_" + "b" * 24)
        sender = Sender()

        self.assertEqual(self.run_cycle(sender, digest_hour=23), 0)
        self.assertEqual(len(sender.messages), 1, "the approval goes at once; autos wait")
        self.assertTrue(sender.messages[0].startswith("CREDENTIAL APPROVAL NEEDED\n"))
        self.assertIn(f"request: {rid}", sender.messages[0])
        self.assertIn(f"pantheon-credproxy-approvals/{rid}", sender.messages[0])
        self.assertEqual(len(list(self.spool.glob("*-grant_issued.json"))), 2)

        self.assertEqual(self.run_cycle(sender, digest_hour=0), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertTrue(sender.messages[1].startswith("Credential proxy digest: 2 automatic grants"))
        self.assertIn("alpha cred:svc/api: 1", sender.messages[1])
        self.assertIn("gamma cred:svc/pub: 1", sender.messages[1])
        self.assertEqual(list(self.spool.glob("*.json")), [])

        self.assertEqual(self.run_cycle(sender, digest_hour=0), 0)
        self.assertEqual(len(sender.messages), 2, "a successful repeat fire must not duplicate Telegram")

    def test_large_auto_backlog_is_one_bounded_digest(self) -> None:
        for index in range(40):
            self.auto_doc(index, seat=f"seat-{index}", reason="\U0001f9ea" * 200)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, digest_hour=0), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertLessEqual(relay._telegram_units(sender.messages[0]), 3500)
        self.assertNotIn("\U0001f9ea", sender.messages[0], "the digest carries no reasons")
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_stale_event_is_visibly_delayed(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="old request", request_id="r_" + "2" * 32)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=self.clock.time() + 3600), 0)
        self.assertIn("DELAYED 60m", sender.messages[0])

    def test_approval_outcomes_are_delivered_with_request_identity(self) -> None:
        for event, digit in (("approval_granted", "6"), ("approval_denied", "7")):
            fields = {
                "seat": "alpha", "cred": "cred:svc/ask", "decision": "operator",
                "ttl_s": 600, "reason": "operator decision", "request_id": "r_" + digit * 32,
            }
            if event == "approval_granted":
                fields["grant_id"] = "g_" + digit * 24
            self.emit(event, **fields)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertIn("approval granted", sender.messages[0])
        self.assertIn("r_" + "6" * 32, sender.messages[0])
        self.assertIn("approval denied", sender.messages[1])
        self.assertIn("r_" + "7" * 32, sender.messages[1])

    def test_existing_value_reflected_spool_event_is_delivered_not_blocking(self) -> None:
        self.emit("value_reflected", seat="alpha", cred="cred:svc/api",
                  grant_id="g_" + "d" * 24, above_bar=True, side="response", plane="data",
                  voided_request_ids=[])
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("CREDENTIAL VALUE REFLECTION", sender.messages[0])
        self.assertIn("alpha", sender.messages[0])
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_partial_failure_removes_only_the_successful_message_inputs(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "3" * 32)
        self.emit("approval_denied", seat="beta", cred="cred:svc/api", decision="operator",
                  ttl_s=60, reason="no", request_id="r_" + "c" * 32)
        sender = Sender((True, False))

        self.assertEqual(self.run_cycle(sender), 0)
        left = [json.loads(path.read_text())["event"] for path in self.spool.glob("*.json")]
        self.assertEqual(left, ["approval_denied"])

    def test_two_ineffective_fires_escalate_once_then_suppress(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "4" * 32)
        sender = Sender((False, False, True))

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 1, "the transition to bounded-out is the one escalation")
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 2, "bounded-out state must not keep retrying")
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (2, True))
        self.assertTrue(list(self.spool.glob("*.json")), "failed delivery must retain its source")

    def test_overlapping_timer_fire_defers_without_sending(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "8" * 32)
        sender = Sender()
        with mock.patch.object(relay.fcntl, "flock", side_effect=BlockingIOError):
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [])
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_notify_spool_failure_audit_record_is_surfaced_once(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)     # first run: the tail starts at end of file
        auditor = cp.Auditor(self.audit, self.clock)
        auditor.write("notify_failed", reason="grant_issued", error="notify_spool_write_failed")
        auditor.close()
        sender = Sender()

        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("CREDENTIAL NOTIFY SPOOL FAILURE", sender.messages[0])
        self.assertIn("grant_issued", sender.messages[0])
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)

    def test_symlink_or_malformed_spool_entry_is_quarantined_not_sent_or_followed(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text("{}")
        (self.spool / "0001-approval_pending.json").symlink_to(outside)
        (self.spool / "0002-approval_pending.json").write_text("not-json")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("2 spool entries rejected", sender.messages[0])
        self.assertTrue(outside.exists(), "a symlink target must never be touched")
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()),
                         ["0001-approval_pending.json.rejected", "0002-approval_pending.json.rejected"])

    def test_notifier_files_are_group_relayable_without_exposing_state(self) -> None:
        self.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                  ttl_s=60, reason="routine", grant_id="g_" + "e" * 24)
        (path,) = self.spool.glob("*.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o660)

    def test_unit_timer_and_install_recipe_are_default_dark_and_bounded(self) -> None:
        tools = Path(__file__).resolve().parent
        service = (tools / "systemd/pantheon-credential-notify-relay.service").read_text()
        timer = (tools / "systemd/pantheon-credential-notify-relay.timer").read_text()
        dropin = (tools / "systemd/pantheon-credential-proxy.service.d/20-notify-relay.conf").read_text()
        recipe = (tools / "credential_notify_relay.install-recipe.md").read_text()
        self.assertIn("OnFailure=pantheon-unit-failure-alert@%n.service", service)
        self.assertIn("sg pantheon-credproxy-notify", service)
        self.assertIn("sg pantheon-credproxy-clients", service)
        self.assertIn("credential_notify_relay.py --deliver", service)
        self.assertIn("OnUnitActiveSec=2min", timer)
        self.assertNotIn("Persistent=", timer)   # no OnCalendar, so it would be a no-op
        self.assertNotIn("[Install]", service)    # only the timer is ever enabled
        self.assertNotIn("enable --now", service + timer)
        self.assertIn("ExecStartPre=\n", dropin)
        self.assertIn("StateDirectoryMode=0710", dropin)
        self.assertIn("SupplementaryGroups=pantheon-credproxy-notify", dropin)
        self.assertIn("getent group pantheon-credproxy-notify", recipe)
        self.assertIn("**Existing install migration.**", recipe)
        migration = recipe[recipe.index("**Existing install migration.**"):]
        self.assertIn("groupadd --system pantheon-credproxy-notify", migration)
        self.assertIn("usermod -aG pantheon-credproxy-notify claude", migration)
        self.assertIn("usermod -aG pantheon-credproxy-notify pantheon-credproxy", migration)
        install_spool = migration.index("install -d -m 2770 -o pantheon-credproxy -g pantheon-credproxy-notify")
        mode_check = migration.index("stat -c '%a %U:%G' /var/lib/pantheon-credential-proxy/notify")
        self.assertLess(install_spool, mode_check, "the mode check must come after install -d")
        self.assertLess(migration.index("ls -la /var/lib/pantheon-credential-proxy"), install_spool)
        probe = "pantheon-unit-failure-alert@t6504-onfailure-probe.service.service"
        self.assertIn(f"-p OnFailure={probe} /bin/false", recipe)
        self.assertNotIn("%n.service /bin/false", recipe)     # systemd-run does not expand specifiers
        self.assertNotIn("/bin/false || true", recipe)
        self.assertIn("forced failure did not fail", recipe)  # the probe must exit non-zero
        self.assertIn(f"journalctl --user -u '{probe}'", recipe)
        self.assertLess(recipe.index("systemd-run --user --unit=t6504-onfailure-probe"),
                        recipe.index("systemctl --user enable --now pantheon-credential-notify-relay.timer"))
        self.assertIn("reviews them, then deletes them", recipe)
        self.assertIn("pantheon-unit-failure-alert@.service", recipe)
        self.assertIn("systemctl --user cat pantheon-unit-failure-alert@.service", recipe)
        self.assertIn("ls -la /var/lib/pantheon-credential-proxy", recipe)
        self.assertNotIn("&& exit 1", recipe)     # preflight no longer demands the group be absent
        self.assertIn("install -d -m 2770", recipe)
        self.assertIn("disabled", recipe)
        self.assertIn("Rollback", recipe)

    # ---------------------------------------------------------------- fix round 1
    def audit_append(self, *rows: dict, raw: bytes = b"") -> None:
        with open(self.audit, "ab") as handle:
            for row in rows:
                handle.write(json.dumps(row).encode() + b"\n")
            handle.write(raw)

    def failure_row(self, reason: str = "grant_issued") -> dict:
        return {"event": "notify_failed", "reason": reason, "error": "notify_spool_write_failed"}

    def grant_doc(self, idx: int) -> None:
        """An immediate-class record (auto grants wait for the digest; these always go out)."""
        self.emit("approval_pending", seat=f"s{idx}", cred="cred:svc/ask", decision="ask", ttl_s=60,
                  reason=f"routine {idx}", request_id="r_" + f"{idx:032x}")

    def auto_doc(self, idx: int, seat: str | None = None, cred: str = "cred:svc/api",
                 reason: str | None = None) -> None:
        self.emit("grant_issued", seat=seat or f"s{idx}", cred=cred, decision="auto", ttl_s=60,
                  reason=reason or f"routine {idx}", grant_id="g_" + f"{idx:024x}")

    def test_unreadable_record_is_quarantined_reported_once_and_rest_delivered(self) -> None:
        self.grant_doc(1)
        (self.spool / "0000-bad.json").write_text('{"SECRET-MARKER": 1')
        (self.spool / "0001-bad.json").write_text(json.dumps({"schema": relay.SCHEMA_NOTIFY,
            "event": "grant_issued", "seat": "x", "cred": "cred:svc/api", "decision": "auto",
            "ttl_s": 10 ** 12, "reason": "SECRET-MARKER", "ts": "2026-01-01T00:00:00Z",
            "grant_id": "g_" + "a" * 24}))
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        joined = "\n".join(sender.messages)
        self.assertIn("2 spool entries rejected", joined)
        self.assertIn("0000-bad.json", joined)
        self.assertIn("CREDENTIAL APPROVAL NEEDED", joined)
        self.assertNotIn("SECRET-MARKER", joined, "rejections name file and reason, never content")
        self.assertEqual(list(self.spool.glob("*.json")), [])
        self.assertEqual(len(list(self.spool.glob("*.rejected"))), 2)
        n = len(sender.messages)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), n, "a rejection is reported once, not every fire")
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (0, False))

    def test_render_failure_of_one_record_rejects_only_that_record(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "5" * 32)
        self.emit("approval_denied", seat="beta", cred="cred:svc/api", decision="operator",
                  ttl_s=60, reason="no", request_id="r_" + "d" * 32)
        sender = Sender()
        with mock.patch.object(relay, "_pending_message", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_cycle(sender), 0)
        joined = "\n".join(sender.messages)
        self.assertIn("render failed: RuntimeError", joined)
        self.assertIn("Credential approval denied", joined)

    def test_rejected_entries_do_not_count_toward_the_ineffective_fire_bound(self) -> None:
        (self.spool / "0000-bad.json").write_text("nope")
        sender = Sender()
        for _ in range(4):
            self.assertEqual(self.run_cycle(sender), 0)
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"]), (0, False))

    def test_safe_is_valid_utf8_for_any_input(self) -> None:
        for raw in ("\ud800 lone", "\udfff", "a𐀀b", "x" * 5):
            out = relay._safe(raw)
            out.encode("utf-8")
            out.encode("utf-16-le")
        self.assertEqual(relay._safe("\ud800 lone"), "\\ud800 lone")

    def test_audit_failure_reason_with_lone_surrogate_is_surfaced(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append({"event": "notify_failed", "reason": "\ud800x"})
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertIn("\\ud800x", sender.messages[0])

    def test_outage_then_healthy_sender_and_new_grants_recovers_delivery(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False, False))
        self.assertEqual(self.run_cycle(sender, now=base), 0)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        self.assertEqual(self.run_cycle(sender, now=base + 240), 0)
        self.assertEqual(len(sender.messages), 2, "suppressed, no new entries, <60 min: no attempt")
        self.grant_doc(2)
        self.assertEqual(self.run_cycle(sender, now=base + 360), 0)
        self.assertEqual(len(sender.messages), 4, "two urgent approvals: one message each")
        self.assertIn("relay recovered after 4 min suppressed", sender.messages[-2])
        self.assertIn("seat: s1", sender.messages[-2])
        self.assertIn("seat: s2", sender.messages[-1])
        self.assertEqual(list(self.spool.glob("*.json")), [])
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["suppressed"], state["escalated"]),
                         (0, False, {}))

    def test_suppressed_relay_reprobes_after_sixty_minutes_without_new_entries(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False, False, True))
        self.run_cycle(sender, now=base)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        self.assertEqual(self.run_cycle(sender, now=base + 120 + 59 * 60), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertEqual(self.run_cycle(sender, now=base + 120 + 60 * 60), 0)
        self.assertEqual(len(sender.messages), 3)
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_failed_reprobe_stays_suppressed_and_does_not_escalate_again(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False,) * 6)
        self.run_cycle(sender, now=base)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        for hour in (1, 2, 3):
            before = len(sender.messages)
            self.assertEqual(self.run_cycle(sender, now=base + 120 + hour * 3601), 0)
            self.assertEqual(len(sender.messages), before + 1, "the re-probe must actually attempt a send")
        state = json.loads(self.state.read_text())
        self.assertTrue(state["suppressed"])
        self.assertTrue(list(self.spool.glob("*.json")))

    def test_corrupt_state_escalates_once_is_moved_aside_and_starts_at_audit_eof(self) -> None:
        self.audit_append(self.failure_row())
        self.state.write_text("{")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 1)
        self.assertEqual(len(list(self.root.glob("relay-state.json.corrupt-*"))), 1)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(sender.messages, [], "a reset must not replay audit history")
        state = json.loads(self.state.read_text())
        self.assertEqual(state["audit_offset"], self.audit.stat().st_size)

    def test_unreadable_audit_parent_escalates_once_and_still_delivers_the_spool(self) -> None:
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "audit.jsonl").write_text("")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        try:
            (locked / "audit.jsonl").stat()
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        self.grant_doc(1)
        sender = Sender()
        rcs = [relay.run_once(spool_dir=self.spool, audit_path=locked / "audit.jsonl",
                              state_path=self.state, send=sender, now=self.clock.time())
               for _ in range(3)]
        self.assertEqual(rcs, [1, 0, 0])
        self.assertEqual(len(sender.messages), 1)

    def test_lock_open_failure_escalates_once_with_state_and_always_without(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)           # state now exists
        real_open = relay.os.open

        def deny_lock(path, *a, **k):
            if str(path).endswith(".lock"):
                raise PermissionError("denied")
            return real_open(path, *a, **k)

        with mock.patch.object(relay.os, "open", side_effect=deny_lock):
            self.assertEqual([self.run_cycle(Sender()) for _ in range(3)], [1, 0, 0])
        self.state.unlink()
        with mock.patch.object(relay.os, "open", side_effect=deny_lock):
            self.assertEqual([self.run_cycle(Sender()) for _ in range(2)], [1, 1],
                             "no state to hold the marker: unrecoverable without an operator")

    def test_persistent_state_write_failure_exits_1_each_fire_and_never_resends_audit_alerts(self) -> None:
        stdir = self.root / "st"
        self.state = stdir / "state.json"
        self.assertEqual(self.run_cycle(Sender()), 0)
        stdir.chmod(0o500)
        self.addCleanup(stdir.chmod, 0o700)
        try:
            (stdir / "probe").write_text("x")
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        self.audit_append(self.failure_row())
        self.grant_doc(1)
        sender = Sender()
        rcs = [self.run_cycle(sender) for _ in range(4)]
        self.assertEqual(rcs, [1, 1, 1, 1], "the marker cannot persist, so every fire escalates")
        joined = "\n".join(sender.messages)
        self.assertNotIn("SPOOL FAILURE", joined, "an audit alert would repeat: the offset cannot advance")
        self.assertEqual(joined.count("CREDENTIAL APPROVAL NEEDED"), 1, "a spool entry is delivered once")
        stdir.chmod(0o700)
        after = Sender()
        self.assertEqual(self.run_cycle(after), 0)
        self.assertEqual(len(after.messages), 1)
        self.assertIn("SPOOL FAILURE", after.messages[0])
        self.assertEqual(self.run_cycle(after), 0)
        self.assertEqual(len(after.messages), 1)

    def test_one_new_entry_during_an_outage_costs_one_attempt_not_one_per_fire(self) -> None:
        base = self.clock.time()
        self.grant_doc(1)
        sender = Sender((False,) * 200)
        self.assertEqual(self.run_cycle(sender, now=base), 0)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        before = len(sender.messages)
        self.grant_doc(2)
        rcs = [self.run_cycle(sender, now=base + 120 * k) for k in range(2, 22)]
        self.assertEqual(rcs, [0] * 20, "no second escalation")
        self.assertEqual(len(sender.messages) - before, 1, "one attempt for the new entry, then quiet")
        last = base + 240
        self.assertEqual(self.run_cycle(sender, now=last + 3599), 0)
        self.assertEqual(len(sender.messages) - before, 1)
        self.assertEqual(self.run_cycle(sender, now=last + 3600), 0)
        self.assertEqual(len(sender.messages) - before, 2, "plus one per 60 minutes")

    def test_consume_failure_during_a_reprobe_stays_suppressed_and_bounds_duplicates(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "6" * 32)
        self.grant_doc(1)
        self.spool.chmod(0o555)
        self.addCleanup(self.spool.chmod, 0o755)
        try:
            (self.spool / "probe").write_text("x")
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        base = self.clock.time()
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=base), 1, "outside suppression: one escalation")
        self.assertEqual(len(sender.messages), 1)
        for k in (1, 2, 3):
            self.assertEqual(self.run_cycle(sender, now=base + 120 * k), 0)
        self.assertEqual(len(sender.messages), 1)
        for hour in (1, 2, 3):
            before = len(sender.messages)
            self.assertEqual(self.run_cycle(sender, now=base + hour * 3600 + 600), 0)
            self.assertEqual(len(sender.messages) - before, 1, "one duplicate per re-probe, nothing more")
            self.assertIn("still suppressed", sender.messages[-1])
            self.assertNotIn("relay recovered", sender.messages[-1], "must not claim recovery")
        self.assertTrue(json.loads(self.state.read_text())["suppressed"])

    def test_unrenamable_bad_entry_is_reported_once_and_valid_entries_still_deliver(self) -> None:
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason="review", request_id="r_" + "7" * 32)
        (self.spool / "0000-bad.json").write_text("nope")
        real_rename = relay.os.rename

        def deny(src, dst, *a, **k):
            if ".rejected" in str(dst):
                raise PermissionError(13, "denied")
            return real_rename(src, dst, *a, **k)

        sender = Sender()
        base = self.clock.time()
        with mock.patch.object(relay.os, "rename", side_effect=deny):
            rcs = [self.run_cycle(sender, now=base + 120 * k) for k in range(65)]
        joined = "\n".join(sender.messages)
        self.assertIn("CREDENTIAL APPROVAL NEEDED", joined, "the valid entry goes out on the same fire")
        self.assertEqual(joined.count("spool entries rejected"), 1, "reported once")
        self.assertEqual((rcs[0], sum(rcs)), (1, 1), "one condition, escalated once")
        self.assertEqual(json.loads(self.state.read_text())["stuck_rejected"], ["0000-bad.json"])

    def deny_modes(self) -> None:
        probe = self.root / "modeprobe"
        probe.mkdir()
        (probe / "f").write_text("x")
        probe.chmod(0)
        try:
            (probe / "f").stat()
            self.skipTest("running with privileges that bypass directory modes")
        except PermissionError:
            pass
        finally:
            probe.chmod(0o700)

    def test_two_alternating_conditions_escalate_once_each_not_on_every_flip(self) -> None:
        self.deny_modes()
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "audit.jsonl").write_text("")
        self.addCleanup(locked.chmod, 0o700)
        self.addCleanup(self.spool.chmod, 0o700)
        rcs = []
        for k in range(1, 11):
            odd = bool(k % 2)
            locked.chmod(0 if odd else 0o700)            # odd fires: audit unreadable
            self.spool.chmod(0o700 if odd else 0)        # even fires: spool unreadable (real modes)
            rcs.append(relay.run_once(spool_dir=self.spool, audit_path=locked / "audit.jsonl",
                                      state_path=self.state, send=Sender(), now=self.clock.time()))
        self.assertEqual(rcs[:2], [1, 1])
        self.assertEqual(sum(rcs), 2, rcs)

    def test_unreadable_spool_dir_escalates_once_then_delivers_after_repair_and_clears(self) -> None:
        self.deny_modes()
        self.grant_doc(1)
        self.spool.chmod(0)
        self.addCleanup(self.spool.chmod, 0o700)
        sender = Sender()
        self.assertEqual([self.run_cycle(sender) for _ in range(3)], [1, 0, 0])
        self.assertEqual(sender.messages, [])
        self.assertIn("spool_unreadable", json.loads(self.state.read_text())["escalated"])
        self.spool.chmod(0o700)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1, "the entry delivers once the mode is restored")
        for _ in range(4):
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(json.loads(self.state.read_text())["escalated"], {}, "the condition clears")

    def test_missing_spool_dir_and_non_directory_spool_each_escalate_once(self) -> None:
        sender = Sender()
        missing = self.root / "missing"
        self.assertEqual([self.run_cycle(sender, spool=missing) for _ in range(3)], [1, 0, 0])
        self.state.unlink()
        not_dir = self.root / "spool-is-a-file"
        not_dir.write_text("x")
        self.assertEqual([self.run_cycle(sender, spool=not_dir) for _ in range(3)], [1, 0, 0])
        self.assertEqual(sender.messages, [])

    def test_hostile_format_and_control_characters_never_reach_the_message(self) -> None:
        for char in ("\u202e", "\u2066", "\u2069", "\u200b", "\ufeff", "\x9b", "\x85", "\x1b", "\x7f"):
            self.assertEqual(relay._safe(f"a{char}b"), "ab", repr(char))
        evil = "ok\u202egnp.exe\u2066\u200b\x9b31m\x85NEW"
        self.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                  ttl_s=600, reason=evil, request_id="r_" + "8" * 32)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        for char in ("\u202e", "\u2066", "\u200b", "\x9b", "\x85"):
            self.assertNotIn(char, sender.messages[0])

    def test_quarantine_renames_only_the_inode_that_was_judged(self) -> None:
        target = self.spool / "0000-approval_pending.json"
        target.write_text("bad")
        swapped = []

        def swap(message: str) -> bool:
            if not swapped:
                swapped.append(True)
                (self.root / "swap").mkdir(exist_ok=True)
                cp.Notifier(self.root / "swap", self.clock).emit(
                    "approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                    ttl_s=600, reason="REAL", request_id="r_" + "2" * 32)
                (src,) = list((self.root / "swap").glob("*.json"))
                relay.os.replace(src, target)
            return True

        sender = Sender()
        sender_fn = lambda message: (swap(message), sender(message))[1]  # noqa: E731
        self.assertEqual(self.run_cycle(sender_fn), 0)
        self.assertTrue(target.exists(), "a swapped-in entry must not be renamed away")
        self.assertEqual(self.run_cycle(sender_fn), 0)
        self.assertTrue(any("REAL" in m for m in sender.messages), "the new entry is judged afresh")

    def test_first_run_does_not_scan_a_huge_audit_history_and_notes_the_offset(self) -> None:
        line = (json.dumps({"event": "use", "pad": "p" * 400}) + "\n").encode()
        with open(self.audit, "wb") as handle:
            handle.write((json.dumps(self.failure_row()) + "\n").encode())
            handle.write(line * (9 * 1024 * 1024 // len(line)))
        size = self.audit.stat().st_size
        self.grant_doc(1)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn(f"relay started; audit tail from offset {size}", sender.messages[0])
        self.assertNotIn("SPOOL FAILURE", sender.messages[0])
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], size)

    def test_deleting_state_does_not_replay_historical_notify_failed(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        sender = Sender()
        self.audit_append(self.failure_row())
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.state.unlink()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)

    def test_audit_scan_is_chunked_and_never_wedges_on_an_oversize_line(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        rows = [self.failure_row(f"k{i}") for i in range(6)]
        for row in rows:
            self.audit_append(row, {"event": "use", "pad": "p" * 700})
        self.audit_append(raw=b'{"pad": "' + b"z" * 6000 + b'"}\n')
        sender = Sender()
        with mock.patch.object(relay, "MAX_AUDIT_SCAN", 2048):
            for _ in range(30):
                self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], self.audit.stat().st_size)
        joined = "\n".join(sender.messages)
        for i in range(6):
            self.assertIn(f"k{i}", joined)
        self.assertIn("malformed line(s) skipped", joined)

    def test_torn_audit_line_is_skipped_with_one_note_and_offset_advances(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append(raw=b'{"event":"us{"event":"use"}\n')
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("1 malformed line(s) skipped", sender.messages[0])
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertEqual(json.loads(self.state.read_text())["audit_offset"], self.audit.stat().st_size)

    def test_failure_list_truncation_says_how_many_more(self) -> None:
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.audit_append(*[self.failure_row(f"k{i}") for i in range(25)])
        sender = Sender()
        self.assertEqual(self.run_cycle(sender), 0)
        self.assertIn("(+5 more)", sender.messages[0])


    # ---------------------------------------------------------------- T-7288: auto-grant digest
    DAY0 = kit.T0 - kit.T0 % 86400            # 00:00 UTC of the fake clock's day

    def prime(self) -> None:
        """A first fire on an empty spool, so the one-off 'relay started' note is not in later messages."""
        self.grant_doc(900)
        self.assertEqual(self.run_cycle(Sender()), 0)
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def put_raw(self, name: str, doc: dict) -> Path:
        path = self.spool / name
        path.write_text(json.dumps(doc))
        return path

    def raw_doc(self, event: str, **over) -> dict:
        doc = {"schema": relay.SCHEMA_NOTIFY, "event": event, "seat": "alpha", "cred": "cred:svc/api",
               "decision": "auto", "ttl_s": 60, "reason": "r", "ts": "2027-01-15T08:00:00Z",
               "grant_id": "g_" + "a" * 24}
        doc.update(over)
        return doc

    def test_digest_class_files_are_listed_not_read_on_a_non_digest_fire(self) -> None:
        bad = self.spool / "00000000000000000001-000001-grant_issued.json"
        bad.write_text("garbage")
        opened = []
        real = relay._read_entry
        with mock.patch.object(relay, "_read_entry", side_effect=lambda p: (opened.append(p.name), real(p))[1]):
            sender = Sender()
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual((sender.messages, opened), ([], []))
        self.assertTrue(bad.exists(), "an unread digest-class file is not quarantined")

    def test_filename_event_must_agree_with_content_event(self) -> None:
        self.auto_doc(1)
        digest_named_immediate = self.raw_doc(
            "approval_pending", decision="ask", request_id="r_" + "e" * 32)
        digest_named_immediate.pop("grant_id")
        self.put_raw("0001-grant_issued.json", digest_named_immediate)
        grant = self.raw_doc("grant_issued")
        self.put_raw("0002-approval_pending.json", grant)
        self.put_raw("0003-nosuffix.json", grant)
        immediate = self.raw_doc(
            "approval_pending", decision="ask", request_id="r_" + "f" * 32)
        immediate.pop("grant_id")
        self.put_raw("0004-unknown.json", immediate)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, digest_hour=0), 0)
        joined = "\n".join(sender.messages)
        self.assertIn("4 spool entries rejected", joined)
        self.assertIn("filename and event disagree", joined)
        self.assertIn("Credential proxy digest: 1 automatic grants", joined)
        self.assertEqual(sorted(p.name for p in self.spool.iterdir()),
                         ["0001-grant_issued.json.rejected", "0002-approval_pending.json.rejected",
                          "0003-nosuffix.json.rejected", "0004-unknown.json.rejected"])

    def test_non_auto_grant_is_not_read_before_digest_under_the_filename_partition(self) -> None:
        path = self.put_raw(
            "0001-grant_issued.json", self.raw_doc("grant_issued", decision="operator"))
        opened = []
        real = relay._read_entry
        sender = Sender()
        with mock.patch.object(
                relay, "_read_entry", side_effect=lambda p: (opened.append(p.name), real(p))[1]):
            self.assertEqual(self.run_cycle(sender, now=self.DAY0 + 14 * 3600 - 1), 0)
        self.assertEqual((sender.messages, opened), ([], []))
        self.assertTrue(path.exists())

    def test_digest_read_routes_a_defensive_non_auto_grant_to_an_individual_message(self) -> None:
        # The real producer emits only auto grant_issued records.  This is defensive handling once
        # the filename-only partition permits a read, not a pre-digest immediacy guarantee.
        self.auto_doc(1)
        self.put_raw("0001-grant_issued.json", self.raw_doc("grant_issued", decision="operator"))
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, digest_hour=0), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertIn("Credential grant issued", sender.messages[0])
        self.assertIn("decision: operator", sender.messages[0])
        self.assertNotIn("digest", sender.messages[0].lower())
        self.assertIn("Credential proxy digest: 1 automatic grants", sender.messages[1])
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_a_deep_auto_backlog_never_starves_an_urgent_entry(self) -> None:
        for index in range(300):
            self.auto_doc(index)
        self.emit("approval_pending", seat="zeta", cred="cred:svc/ask", decision="ask", ttl_s=60,
                  reason="urgent", request_id="r_" + "f" * 32)
        opened = []
        real = relay._read_entry
        sender = Sender()
        with mock.patch.object(relay, "_read_entry", side_effect=lambda p: (opened.append(p.name), real(p))[1]), \
                mock.patch.object(relay, "DIGEST_FLUSH_BOUND", 10 ** 6):
            self.assertEqual(self.run_cycle(sender), 0)
        self.assertEqual(len(sender.messages), 1, "no digest is due: only the urgent entry is sent")
        self.assertIn("CREDENTIAL APPROVAL NEEDED", sender.messages[0])
        self.assertTrue(all(name.endswith("approval_pending.json") for name in opened), opened)
        self.assertEqual(len(list(self.spool.glob("*-grant_issued.json"))), 300)
        self.emit("approval_pending", seat="eta", cred="cred:svc/ask", decision="ask", ttl_s=60,
                  reason="urgent two", request_id="r_" + "9" * 32)
        self.assertEqual(self.run_cycle(sender), 0)              # 300 >= the real bound: early flush
        self.assertEqual(len(sender.messages), 3)
        self.assertIn("seat: eta", sender.messages[1], "the urgent entry still goes first")
        self.assertIn("300 automatic grants", sender.messages[2])

    def test_daily_digest_once_per_utc_day_and_restart_safe(self) -> None:
        d = self.DAY0
        self.auto_doc(1)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600 - 1), 0)
        self.assertEqual(sender.messages, [], "before the hour")
        self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertEqual(json.loads(self.state.read_text())["last_digest"], d + 14 * 3600)
        self.auto_doc(2)
        for k in (120, 3600, 9 * 3600):             # each fire loads the state afresh: a restart
            self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600 + k), 0)
        self.assertEqual(len(sender.messages), 1, "one digest per UTC day")
        self.assertEqual(len(list(self.spool.glob("*.json"))), 1, "the later grant waits")
        self.assertEqual(self.run_cycle(sender, now=d + 86400 + 14 * 3600 + 5), 0)
        self.assertEqual(len(sender.messages), 2)
        self.assertEqual(self.run_cycle(sender, now=d + 2 * 86400 + 15 * 3600), 0)
        self.assertEqual(len(sender.messages), 2, "nothing pending: no empty digest")

    def test_digest_hour_override_and_cli_flag(self) -> None:
        d = self.DAY0
        self.auto_doc(1)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=d + 5 * 3600 - 1, digest_hour=5), 0)
        self.assertEqual(sender.messages, [])
        self.assertEqual(self.run_cycle(sender, now=d + 5 * 3600, digest_hour=5), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertEqual(relay.DIGEST_HOUR_UTC, 14)
        with self.assertRaises(SystemExit):
            relay.main(["--deliver", "--digest-hour", "24"])
        with mock.patch.object(relay, "run_once", return_value=0) as run:
            self.assertEqual(relay.main(["--deliver", "--digest-hour", "3"]), 0)
        self.assertEqual(run.call_args.kwargs["digest_hour"], 3)

    def test_early_flush_at_the_bound_and_labelled(self) -> None:
        self.assertEqual(relay.DIGEST_FLUSH_BOUND, 150)
        for index in range(149):
            self.auto_doc(index, seat=f"s{index % 5}")
        sender = Sender()
        now = self.DAY0 + 3 * 3600                  # well before the daily hour
        self.assertEqual(self.run_cycle(sender, now=now), 0)
        self.assertEqual(sender.messages, [], "149 pending is below the bound")
        self.auto_doc(149, seat="s4")
        self.assertEqual(self.run_cycle(sender, now=now + 120), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("150 automatic grants", sender.messages[0])
        self.assertIn("(early flush)", sender.messages[0])
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_early_flush_closes_that_utc_days_daily_window_but_not_later_flushes(self) -> None:
        d = self.DAY0
        for index in range(150):
            self.auto_doc(index, seat=f"s{index % 5}")
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600 - 60), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertIn("(early flush)", sender.messages[0])

        self.auto_doc(150)
        self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600), 0)
        self.assertEqual(len(sender.messages), 1, "the earlier flush closed today's daily window")
        self.assertEqual(len(list(self.spool.glob("*.json"))), 1)

        for index in range(151, 300):
            self.auto_doc(index, seat=f"s{index % 5}")
        self.assertEqual(self.run_cycle(sender, now=d + 14 * 3600 + 120), 0)
        self.assertEqual(len(sender.messages), 2, "the bound can still trigger later the same day")
        self.assertIn("(early flush)", sender.messages[1])

        self.auto_doc(300)
        self.assertEqual(self.run_cycle(sender, now=d + 86400 + 14 * 3600), 0)
        self.assertEqual(len(sender.messages), 3, "the next UTC day's daily window is independent")

    def test_pre_digest_state_without_last_digest_migrates_and_persists_the_window(self) -> None:
        old_state = relay._fresh_state(self.audit)
        old_state.pop("last_digest")
        self.state.write_text(json.dumps(old_state))
        self.auto_doc(1)
        sender = Sender()
        now = self.DAY0 + 14 * 3600
        self.assertEqual(self.run_cycle(sender, now=now), 0)
        self.assertEqual(len(sender.messages), 1)
        self.assertEqual(json.loads(self.state.read_text())["last_digest"], now)

    def test_digest_production_constants_are_pinned(self) -> None:
        self.assertEqual(relay.DIGEST_HOUR_UTC, 14)
        self.assertEqual(relay.DIGEST_FLUSH_BOUND, 150)
        self.assertEqual(relay.DIGEST_MAX_READ, 1000)

    def test_digest_groups_counts_times_order_and_terseness(self) -> None:
        self.prime()
        plan = [("alpha", "cred:svc/x"), ("bravo", "cred:svc/x"), ("alpha", "cred:svc/y"),
                ("alpha", "cred:svc/x"), ("bravo", "cred:svc/x"), ("alpha", "cred:svc/x"),
                ("bravo", "cred:svc/x")]
        for index, (seat, cred) in enumerate(plan):
            self.auto_doc(index, seat=seat, cred=cred, reason="SECRET-REASON")
            self.clock.advance(60)
        sender = Sender()
        self.assertEqual(self.run_cycle(sender, now=self.DAY0 + 14 * 3600), 0)
        (message,) = sender.messages
        lines = message.splitlines()
        self.assertEqual(lines[0], "Credential proxy digest: 7 automatic grants, "
                                   "01-15 08:00Z to 01-15 08:06Z")
        self.assertEqual(lines[1:], [
            "- alpha cred:svc/x: 3, 01-15 08:00Z to 01-15 08:05Z",
            "- bravo cred:svc/x: 3, 01-15 08:01Z to 01-15 08:06Z",
            "- alpha cred:svc/y: 1, 01-15 08:02Z to 01-15 08:02Z",
        ])
        for forbidden in ("SECRET-REASON", "g_", "TTL", "early"):
            self.assertNotIn(forbidden, message)

    def test_digest_fields_go_through_safe(self) -> None:
        doc = self.raw_doc("grant_issued", seat="al\u202epha\x1b", cred="cr\u200bed\x9b")
        entry = relay.Entry(self.spool / "x.json", 0, 0, doc)
        message = relay._digest_message([entry], False)
        for char in ("\u202e", "\x1b", "\u200b", "\x9b"):
            self.assertNotIn(char, message)
        self.assertIn("- alpha cred: 1,", message)

    def test_digest_that_does_not_fit_shows_top_groups_and_a_more_groups_tail(self) -> None:
        self.prime()
        for index in range(300):
            self.auto_doc(index, seat=f"seat-{index:04d}", cred="cred:service/credential")
        self.auto_doc(999, seat="seat-0000", cred="cred:service/credential")   # top group: 2 grants
        sender = Sender()
        real_safe = relay._safe

        def astral_safe(value, limit=200):
            return real_safe(value, limit) + "\U0001f9ea" * 20

        with mock.patch.object(relay, "_safe", side_effect=astral_safe):
            self.assertEqual(self.run_cycle(sender, now=self.DAY0 + 14 * 3600), 0)
        (message,) = sender.messages
        self.assertLessEqual(relay._telegram_units(message), 3500)
        self.assertIn("\U0001f9ea", message)
        self.assertLess(len(message), relay._telegram_units(message),
                        "astral data makes a code-point bound insufficient")
        lines = message.splitlines()
        self.assertIn("301 automatic grants", lines[0])
        self.assertTrue(lines[1].startswith("- seat-0000"))
        self.assertIn(": 2,", lines[1])
        match = re.fullmatch(r"\(\+(\d+) more groups, (\d+) grants\)", lines[-1])
        self.assertIsNotNone(match, lines[-1])
        shown = len(lines) - 2
        self.assertEqual(shown + int(match.group(1)), 300)
        self.assertEqual(int(match.group(2)), 301 - 2 - (shown - 1))
        self.assertEqual(list(self.spool.glob("*.json")), [], "all 301 are consumed, shown or not")

    def test_digest_reads_at_most_the_cap_and_the_rest_rides_the_next_fire(self) -> None:
        for index in range(7):
            self.auto_doc(index)
        sender = Sender()
        with mock.patch.object(relay, "DIGEST_MAX_READ", 5), mock.patch.object(relay, "DIGEST_FLUSH_BOUND", 2):
            self.assertEqual(self.run_cycle(sender, now=self.DAY0 + 14 * 3600), 0)
            self.assertIn("5 automatic grants", sender.messages[0])
            self.assertEqual(len(list(self.spool.glob("*.json"))), 2)
            self.assertEqual(self.run_cycle(sender, now=self.DAY0 + 14 * 3600 + 120), 0)
        self.assertIn("2 automatic grants", sender.messages[1])
        self.assertIn("(early flush)", sender.messages[1])
        self.assertEqual(list(self.spool.glob("*.json")), [])

    def test_failed_digest_send_consumes_nothing_counts_toward_the_bound_and_is_retried(self) -> None:
        self.prime()
        for index in range(3):
            self.auto_doc(index)
        d = self.DAY0 + 14 * 3600
        during = []
        sender = Sender((False, False, True))

        def watching(message: str) -> bool:
            during.append(len(list(self.spool.glob("*.json"))))
            return sender(message)

        self.assertEqual(self.run_cycle(watching, now=d), 0)
        state = json.loads(self.state.read_text())
        self.assertEqual((state["consecutive_failures"], state["last_digest"]), (1, None))
        self.assertEqual(len(list(self.spool.glob("*.json"))), 3, "nothing consumed on a failed send")
        self.assertEqual(self.run_cycle(watching, now=d + 120), 1, "second ineffective fire: one escalation")
        self.assertTrue(json.loads(self.state.read_text())["suppressed"])
        self.assertEqual(self.run_cycle(watching, now=d + 240), 0)
        self.assertEqual(len(sender.messages), 2, "suppressed: no attempt")
        self.assertEqual(self.run_cycle(watching, now=d + 120 + 3600), 0)
        self.assertEqual(len(sender.messages), 3, "retried on the re-probe")
        body = lambda m: [x for x in m.splitlines() if x and not x.startswith("relay:")]  # noqa: E731
        self.assertEqual(body(sender.messages[0]), body(sender.messages[2]))
        self.assertEqual(during, [3, 3, 3], "the spool is intact at every send")
        self.assertEqual(list(self.spool.glob("*.json")), [])
        state = json.loads(self.state.read_text())
        self.assertEqual((state["suppressed"], state["consecutive_failures"], state["last_digest"]),
                         (False, 0, d + 120 + 3600))

    def test_digest_consume_failure_does_not_close_the_window_before_retry(self) -> None:
        self.prime()
        for index in range(3):
            self.auto_doc(index)
        d = self.DAY0 + 14 * 3600
        sender = Sender()
        consumed = []
        real_consume = relay._consume

        def partially_consume(entry):
            if not consumed:
                real_consume(entry)
                consumed.append(entry.path.name)
                return
            raise relay.SourceError("busy")

        with mock.patch.object(relay, "_consume", side_effect=partially_consume):
            self.assertEqual(self.run_cycle(sender, now=d), 1)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["last_digest"], None)
        self.assertTrue(state["suppressed"])
        self.assertEqual(len(consumed), 1)
        self.assertEqual(len(list(self.spool.glob("*.json"))), 2,
                         "one unlink succeeds before the second consume fails")

        self.assertEqual(self.run_cycle(sender, now=d + 3600), 0)
        self.assertEqual(len(sender.messages), 2, "the unconsumed digest is retried on the re-probe")
        self.assertIn("2 automatic grants", sender.messages[1])
        self.assertEqual(list(self.spool.glob("*.json")), [])
        self.assertEqual(json.loads(self.state.read_text())["last_digest"], d + 3600)

    def test_digest_arrivals_during_suppression_do_not_trigger_a_reprobe(self) -> None:
        base = self.DAY0 + 60
        self.grant_doc(1)                                   # urgent, so the failure suppresses the relay
        sender = Sender((False,) * 50)
        self.run_cycle(sender, now=base)
        self.assertEqual(self.run_cycle(sender, now=base + 120), 1)
        before = len(sender.messages)
        for k in range(2, 22):
            self.auto_doc(k)                                # 33-50 of these arrive on a normal day
            self.assertEqual(self.run_cycle(sender, now=base + 120 * k), 0)
        self.assertEqual(len(sender.messages), before, "auto grants are not new immediate entries")
        self.grant_doc(2)
        self.assertEqual(self.run_cycle(sender, now=base + 120 * 23), 0)
        self.assertEqual(len(sender.messages), before + 1, "an urgent arrival still re-probes")

    def test_recipe_archives_only_validated_auto_grants_before_the_first_fire(self) -> None:
        recipe = (Path(__file__).resolve().parent / "credential_notify_relay.install-recipe.md").read_text()
        command = ("python3 - /var/lib/pantheon-credential-proxy/notify \\\n"
                   "  /var/lib/pantheon-credential-proxy/notify-archive-")
        self.assertIn(command, recipe)
        self.assertIn("notify-archive-", recipe)
        script_start = recipe.index("<<'PY'", recipe.index(command)) + len("<<'PY'\n")
        script_end = recipe.index("\nPY\n", script_start)
        archive_script = recipe[script_start:script_end]
        for contract in ('set(doc) != keys', 'doc["schema"] != "pantheon-credproxy-notify/v1"',
                         'doc["event"] != "grant_issued"', 'doc["decision"] != "auto"',
                         'type(doc["ttl_s"]) is not int', 'len(doc["reason"]) > 200',
                         'grant_re.fullmatch(doc["grant_id"])', 'datetime.fromisoformat'):
            self.assertIn(contract, archive_script)
        self.assertIn("expected = os.fstat(fd)", archive_script)
        self.assertIn("os.rename(source, destination)", archive_script)
        self.assertLess(archive_script.index("moved.append((source, destination"),
                        archive_script.index("archived = os.stat(destination"))
        self.assertIn("candidate changed during move", archive_script)
        self.assertIn("archive completeness check failed", archive_script)
        self.assertIn("os.rename(destination, source)", archive_script)
        self.assertNotIn("-name '*.json' -exec mv -t", recipe)
        self.assertNotIn("mv /var/lib/pantheon-credential-proxy/notify/*", recipe)
        self.assertNotRegex(recipe, r"mv [^\n]*\*\.json[^\n]*\n(?!.*-exec)")      # never a shell glob
        self.assertLess(recipe.index(command),
                        recipe.index("systemctl --user start pantheon-credential-notify-relay.service"))
        self.assertLess(recipe.index(command),
                        recipe.index("systemctl --user enable --now pantheon-credential-notify-relay.timer"))
        inventory = 'print("remaining immediate/post-archive JSON:", len(remaining))'
        self.assertGreater(recipe.index(inventory), recipe.index(command))
        self.assertIn("the only root mutation left", recipe)
        self.assertIn("daily digest", recipe)
        self.assertIn("If the post-archive inventory shows no immediate-class records and no new records arrive",
                      recipe)

        def execute(spool: Path, archive: Path) -> None:
            with mock.patch.object(sys, "argv", ["archive-recipe", str(spool), str(archive)]):
                exec(compile(archive_script, "<archive-recipe>", "exec"), {"__name__": "__main__"})

        valid_spool = self.root / "valid-spool"
        valid_spool.mkdir()
        valid_notifier = cp.Notifier(valid_spool, self.clock)
        valid_notifier.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                            ttl_s=60, reason="routine", grant_id="g_" + "1" * 24)
        valid_notifier.emit("approval_pending", seat="alpha", cred="cred:svc/ask", decision="ask",
                            ttl_s=60, reason="review", request_id="r_" + "2" * 32)
        valid_archive = self.root / "valid-archive"
        execute(valid_spool, valid_archive)
        self.assertEqual(len(list(valid_archive.glob("*-grant_issued.json"))), 1)
        self.assertEqual(len(list(valid_spool.glob("*-approval_pending.json"))), 1)
        self.assertEqual(stat.S_IMODE(valid_archive.stat().st_mode), 0o700)

        # A minimal three-field document used to pass the old partial validator. It must fail
        # before creating an archive, while an unrelated immediate record remains untouched.
        invalid_spool = self.root / "invalid-spool"
        invalid_spool.mkdir()
        invalid_name = "00000000000000000001-000001-grant_issued.json"
        (invalid_spool / invalid_name).write_text(json.dumps({
            "schema": "pantheon-credproxy-notify/v1", "event": "grant_issued", "decision": "auto",
        }))
        immediate_name = "00000000000000000002-000001-approval_pending.json"
        (invalid_spool / immediate_name).write_text("immediate")
        invalid_archive = self.root / "invalid-archive"
        with self.assertRaises(ValueError):
            execute(invalid_spool, invalid_archive)
        self.assertFalse(invalid_archive.exists())
        self.assertTrue((invalid_spool / invalid_name).exists())
        self.assertEqual((invalid_spool / immediate_name).read_text(), "immediate")

        # Swap the candidate after validation but at the rename boundary, and create a new
        # immediate arrival in the same instant. The inode mismatch restores the swapped file,
        # rolls the transaction back, and never sweeps the new arrival into the archive.
        race_spool = self.root / "race-spool"
        race_spool.mkdir()
        race_notifier = cp.Notifier(race_spool, self.clock)
        race_notifier.emit("grant_issued", seat="alpha", cred="cred:svc/api", decision="auto",
                           ttl_s=60, reason="routine", grant_id="g_" + "a" * 24)
        candidate = next(race_spool.glob("*-grant_issued.json"))
        swapped = self.root / "swapped.json"
        swapped.write_text(json.dumps({"schema": "pantheon-credproxy-notify/v1",
                                       "event": "grant_issued", "decision": "operator"}))
        new_arrival = race_spool / "00000000000000000003-000001-approval_pending.json"
        race_archive = self.root / "race-archive"
        real_rename = os.rename
        raced = False

        def racing_rename(source, destination):
            nonlocal raced
            if not raced and Path(source) == candidate:
                raced = True
                real_rename(swapped, candidate)
                new_arrival.write_text("new immediate arrival")
            return real_rename(source, destination)

        with mock.patch.object(os, "rename", side_effect=racing_rename):
            with self.assertRaises(ValueError):
                execute(race_spool, race_archive)
        self.assertTrue(raced)
        self.assertFalse(race_archive.exists())
        self.assertEqual(json.loads(candidate.read_text())["decision"], "operator")
        self.assertEqual(new_arrival.read_text(), "new immediate arrival")

        # A fallible post-rename check must see the current move in the transaction. Inject the
        # failure on the later of two moves and prove rollback restores both exact byte streams.
        fault_spool = self.root / "fault-spool"
        fault_spool.mkdir()
        fault_notifier = cp.Notifier(fault_spool, self.clock)
        for digit in ("3", "4"):
            fault_notifier.emit("grant_issued", seat="alpha", cred="cred:svc/api",
                                decision="auto", ttl_s=60, reason=f"routine {digit}",
                                grant_id="g_" + digit * 24)
        original = {path.name: path.read_bytes()
                    for path in sorted(fault_spool.glob("*-grant_issued.json"))}
        later_name = sorted(original)[1]
        fault_archive = self.root / "fault-archive"
        real_stat = os.stat
        failed = False

        def failing_destination_stat(path, *args, **kwargs):
            nonlocal failed
            if not failed and Path(path) == fault_archive / later_name:
                failed = True
                raise OSError("injected destination stat failure")
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(os, "stat", side_effect=failing_destination_stat):
            with self.assertRaises(OSError):
                execute(fault_spool, fault_archive)
        self.assertTrue(failed)
        self.assertFalse(fault_archive.exists())
        restored = {path.name: path.read_bytes()
                    for path in sorted(fault_spool.glob("*-grant_issued.json"))}
        self.assertEqual(restored, original)

    def test_recipe_has_a_guarded_literal_replay_and_current_host_resume_gate(self) -> None:
        recipe = (Path(__file__).resolve().parent / "credential_notify_relay.install-recipe.md").read_text()
        gate = recipe.index("## CURRENT HOST resume gate")
        self.assertLess(gate, recipe.index("## Preflight and backups (root)"))
        self.assertIn("Do not restart the proxy a second time", recipe)
        replay = recipe[recipe.index("To replay an archive"):recipe.index("## Install disabled")]
        literal = "/var/lib/pantheon-credential-proxy/notify-archive-YYYYMMDDTHHMMSSZ"
        self.assertGreaterEqual(replay.count(literal), 4)
        self.assertIn('pwd.getpwnam("pantheon-credproxy")', replay)
        self.assertIn('grp.getgrnam("pantheon-credproxy-notify")', replay)
        self.assertIn("replay refused before any change", replay)
        self.assertIn("os.O_WRONLY | os.O_CREAT | os.O_EXCL", replay)
        self.assertIn("staging.append(stage)", replay)
        self.assertIn("os.fchmod(stage_fd, 0o660)", replay)
        self.assertIn("os.fsync(stage_fd)", replay)
        self.assertIn("atomic no-clobber publication", replay)
        self.assertIn("replay halted; confirmed publications", replay)
        self.assertIn("changed/visible destinations", replay)
        self.assertIn("missing destinations", replay)
        self.assertIn("intentionally leaves the archive and every original record in place", replay)
        self.assertIn("os.link(stage, destination, follow_symlinks=False)", replay)
        self.assertNotIn("os.unlink(destination)", replay)
        self.assertNotIn("-exec mv -t /var/lib/pantheon-credential-proxy/notify {} +", replay)
        self.assertIn("rmdir -- " + literal, replay)

        command = "python3 - " + literal
        script_start = recipe.index("<<'PY'", recipe.index(command)) + len("<<'PY'\n")
        script_end = recipe.index("\nPY\n", script_start)
        replay_script = recipe[script_start:script_end]
        replay_commands = recipe[recipe.index(command):recipe.index("The replay intentionally")]
        self.assertNotIn("rmdir -- " + literal, replay_commands)
        self.assertNotIn("os.unlink(source)", replay_script)
        self.assertLess(replay_script.index("associations.append((name, stage, destination"),
                        replay_script.index("os.link(stage, destination"))
        self.assertLess(replay_script.index("for name, stage, destination, device, inode in associations"),
                        replay_script.index("for stage in staging:"))
        archive = self.root / "replay-archive"
        spool = self.root / "replay-spool"
        archive.mkdir()
        spool.mkdir()
        name = "00000000000000000004-000001-grant_issued.json"
        (archive / name).write_text("archived record")
        (spool / name).write_text("existing spool record")
        with mock.patch.object(sys, "argv", ["replay-recipe", str(archive), str(spool)]):
            with self.assertRaises(SystemExit):
                exec(compile(replay_script, "<replay-recipe>", "exec"), {"__name__": "__main__"})
        self.assertEqual((spool / name).read_text(), "existing spool record")
        self.assertEqual((archive / name).read_text(), "archived record")

        # A destination that appears after preflight is protected by atomic no-clobber publish.
        # The earlier complete publication and both originals remain; no spool path is unlinked.
        race_archive = self.root / "replay-race-archive"
        race_spool = self.root / "replay-race-spool"
        race_archive.mkdir()
        race_spool.mkdir()
        first = "00000000000000000005-000001-grant_issued.json"
        second = "00000000000000000006-000001-grant_issued.json"
        (race_archive / first).write_text("first archived")
        (race_archive / second).write_text("second archived")
        real_link = os.link
        real_unlink = os.unlink
        injected = False
        unlinked = []

        def racing_link(source, destination, **kwargs):
            nonlocal injected
            if not injected and Path(destination) == race_spool / second:
                injected = True
                Path(destination).write_text("racing spool record")
            return real_link(source, destination, **kwargs)

        def archive_only_unlink(path):
            unlinked.append(Path(path))
            return real_unlink(path)

        fake_user = type("User", (), {"pw_uid": os.getuid()})()
        fake_group = type("Group", (), {"gr_gid": os.getgid()})()
        with (mock.patch.object(sys, "argv", ["replay-recipe", str(race_archive), str(race_spool)]),
              mock.patch("pwd.getpwnam", return_value=fake_user),
              mock.patch("grp.getgrnam", return_value=fake_group),
              mock.patch.object(os, "fchown"),
              mock.patch.object(os, "link", side_effect=racing_link),
              mock.patch.object(os, "unlink", side_effect=archive_only_unlink)):
            with self.assertRaisesRegex(RuntimeError, "confirmed publications 1") as stopped:
                exec(compile(replay_script, "<replay-recipe>", "exec"), {"__name__": "__main__"})
        self.assertTrue(injected)
        self.assertIn(first, str(stopped.exception))
        self.assertIn("changed/visible destinations 1: " + second, str(stopped.exception))
        self.assertTrue(unlinked)
        self.assertTrue(all(path.parent == race_archive for path in unlinked), unlinked)
        self.assertEqual((race_archive / first).read_text(), "first archived")
        self.assertEqual((race_archive / second).read_text(), "second archived")
        self.assertEqual((race_spool / first).read_text(), "first archived")
        self.assertEqual((race_spool / second).read_text(), "racing spool record")

        retained_archive = self.root / "replay-retained-archive"
        retained_spool = self.root / "replay-retained-spool"
        retained_archive.mkdir()
        retained_spool.mkdir()
        retained_name = "00000000000000000008-000001-grant_issued.json"
        retained_payload = b"retained rollback evidence"
        (retained_archive / retained_name).write_bytes(retained_payload)
        with (mock.patch.object(sys, "argv", ["replay-recipe", str(retained_archive),
                                              str(retained_spool)]),
              mock.patch("pwd.getpwnam", return_value=fake_user),
              mock.patch("grp.getgrnam", return_value=fake_group),
              mock.patch.object(os, "fchown")):
            exec(compile(replay_script, "<replay-recipe>", "exec"), {"__name__": "__main__"})
        self.assertEqual((retained_archive / retained_name).read_bytes(), retained_payload)
        self.assertEqual((retained_spool / retained_name).read_bytes(), retained_payload)
        self.assertNotEqual((retained_archive / retained_name).stat().st_ino,
                            (retained_spool / retained_name).stat().st_ino)
        (retained_spool / retained_name).write_bytes(b"in-place spool mutation")
        self.assertEqual((retained_archive / retained_name).read_bytes(), retained_payload)
        self.assertEqual((retained_spool / retained_name).read_bytes(), b"in-place spool mutation")

        # The kernel may create the final link even when the call reports failure. Pre-link
        # association bookkeeping lets failure reconciliation report the visible publication.
        committed_archive = self.root / "replay-link-raise-archive"
        committed_spool = self.root / "replay-link-raise-spool"
        committed_archive.mkdir()
        committed_spool.mkdir()
        committed_name = "00000000000000000009-000001-grant_issued.json"
        committed_payload = b"link committed before error"
        (committed_archive / committed_name).write_bytes(committed_payload)
        real_link_then_raise = os.link

        def committed_link_raises(source, destination, **kwargs):
            real_link_then_raise(source, destination, **kwargs)
            raise OSError("injected post-link failure")

        with (mock.patch.object(sys, "argv", ["replay-recipe", str(committed_archive),
                                              str(committed_spool)]),
              mock.patch("pwd.getpwnam", return_value=fake_user),
              mock.patch("grp.getgrnam", return_value=fake_group),
              mock.patch.object(os, "fchown"),
              mock.patch.object(os, "link", side_effect=committed_link_raises)):
            with self.assertRaisesRegex(RuntimeError, "confirmed publications 1") as committed:
                exec(compile(replay_script, "<replay-recipe>", "exec"), {"__name__": "__main__"})
        self.assertIn(committed_name, str(committed.exception))
        self.assertIn("changed/visible destinations 0: (none)", str(committed.exception))
        self.assertIn("missing destinations 0: (none)", str(committed.exception))
        self.assertEqual((committed_archive / committed_name).read_bytes(), committed_payload)
        self.assertEqual((committed_spool / committed_name).read_bytes(), committed_payload)
        self.assertEqual(list(committed_archive.glob(".replay-stage-*")), [])

        # If the first staging fstat fails, cleanup is confined to the root-only archive and no
        # incomplete final spool path ever exists.
        fstat_archive = self.root / "replay-fstat-archive"
        fstat_spool = self.root / "replay-fstat-spool"
        fstat_archive.mkdir()
        fstat_spool.mkdir()
        fstat_name = "00000000000000000007-000001-grant_issued.json"
        fstat_payload = b"root archive original"
        (fstat_archive / fstat_name).write_bytes(fstat_payload)
        real_open = os.open
        real_fstat = os.fstat
        stage_fds = set()
        fstat_failed = False

        def tracking_stage_open(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is None:
                fd = real_open(path, flags, mode)
            else:
                fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if Path(path).parent == fstat_archive and Path(path).name.startswith(".replay-stage-"):
                stage_fds.add(fd)
            return fd

        def failing_stage_fstat(fd):
            nonlocal fstat_failed
            if fd in stage_fds and not fstat_failed:
                fstat_failed = True
                raise OSError("injected staging fstat failure")
            return real_fstat(fd)

        with (mock.patch.object(sys, "argv", ["replay-recipe", str(fstat_archive),
                                              str(fstat_spool)]),
              mock.patch("pwd.getpwnam", return_value=fake_user),
              mock.patch("grp.getgrnam", return_value=fake_group),
              mock.patch.object(os, "fchown"),
              mock.patch.object(os, "open", side_effect=tracking_stage_open),
              mock.patch.object(os, "fstat", side_effect=failing_stage_fstat)):
            with self.assertRaisesRegex(RuntimeError, "confirmed publications 0"):
                exec(compile(replay_script, "<replay-recipe>", "exec"), {"__name__": "__main__"})
        self.assertTrue(fstat_failed)
        self.assertEqual((fstat_archive / fstat_name).read_bytes(), fstat_payload)
        self.assertEqual(list(fstat_archive.glob(".replay-stage-*")), [])
        self.assertEqual(list(fstat_spool.iterdir()), [])

    def test_recipe_suppression_and_daily_window_wording_match_the_relay(self) -> None:
        recipe = (Path(__file__).resolve().parent / "credential_notify_relay.install-recipe.md").read_text()
        self.assertIn("new immediate-class spool entries", recipe)
        self.assertIn("Digest-class arrivals do\nnot trigger freshness", recipe)
        self.assertIn("fixed 14:00 UTC window", recipe)
        self.assertNotIn("08:00 UTC", recipe)
        self.assertIn("bounded content reads but unbounded directory enumeration/sort",
                      relay.run_once.__doc__)


class ProducerContractTests(kit.RigTestCase):
    """Drive the REAL proxy into a tmp spool, then the real relay with only the sender faked."""

    def relay_fire(self, rig, sender, state_name="rs/state.json"):
        return relay.run_once(spool_dir=rig.notify_dir, audit_path=rig.tmp / "none.jsonl",
                              state_path=rig.tmp / state_name, send=sender, now=rig.clock.time(),
                              digest_hour=0)

    def test_the_relays_tiers_are_the_proxys_tiers(self) -> None:
        # T-7897 N2: the relay validates approval_pending tier against its own copy; it must not drift.
        self.assertEqual(relay._TIERS, cp.TIERS)

    def test_lone_surrogate_reason_through_the_real_grant_handler_does_not_poison_the_digest(self) -> None:
        rig = self.make_rig()
        poisoned = rig.grant("alpha", kit.API, 60, reason="\ud800 lone")
        normal = rig.grant("beta", kit.PUB, 60, reason="routine")
        self.assertEqual((poisoned.status, normal.status), (201, 201), (poisoned.raw, normal.raw))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertEqual(len(sender.messages), 1, sender.messages)
        self.assertIn("2 automatic grants", sender.messages[0])
        self.assertNotIn("lone", sender.messages[0], "the digest carries no reasons")
        self.assertIn("alpha", sender.messages[0])
        self.assertIn("beta", sender.messages[0])
        sender.messages[0].encode("utf-8")
        self.assertEqual(list(rig.notify_dir.glob("*")), [])

    def test_lone_surrogate_ask_reason_is_delivered_escaped(self) -> None:
        rig = self.make_rig()
        self.assertEqual(rig.grant("alpha", kit.ASK, 600, reason="\udfff ask").status, 202)
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertIn("\\udfff ask", sender.messages[0])

    def test_every_producer_emit_site_is_accepted_by_the_relay(self) -> None:
        rig = self.make_rig()
        cp = rig.cp
        self.assertEqual(rig.grant("alpha", kit.API, 60).status, 201)                     # grant_issued
        rid_ok = rig.grant("beta", kit.ASK, 600).json()["request_id"]                      # approval_pending
        rid_no = rig.grant("alpha", kit.ASK, 600).json()["request_id"]
        rig.store.set_approval(rid_ok, "approve")
        rig.store.set_approval(rid_no, "deny")
        rig.poll("beta", rid_ok)                                                           # approval_granted
        rig.poll("alpha", rid_no)                                                          # approval_denied
        big = rig.grant("alpha", kit.ASK, cp.ASK_CAP_S)                                    # ttl above 24h
        self.assertEqual(big.status, 202)
        # a reflection hit quarantines (alpha, ASK); the next ask is flagged quarantined
        rig.proxy._on_reflection(seat="alpha", uid=5001, pid=1, under=kit.ASK, grant=None, side="request",
                                 plane="data", method="GET", host="h.test")
        self.assertEqual(rig.grant("alpha", kit.ASK, cp.ASK_CAP_S).status, 202)
        for plane in sorted(relay.PLANES):
            extra = {"template": "tmpl:svc/run"} if plane == "runs" else {}
            for side in ("request", "response"):
                rig.proxy._on_reflection(seat="gamma", uid=5003, pid=1, under=kit.PUB, grant=None, side=side,
                                         plane=plane, **extra)
        docs = rig.notify()
        self.assertEqual({d["event"] for d in docs}, set(relay._EVENT_KEYS))
        self.assertEqual({d["plane"] for d in docs if d["event"] == "value_reflected"}, set(relay.PLANES))
        self.assertTrue(any(d.get("quarantined") for d in docs))
        self.assertTrue(any(d.get("template") for d in docs))
        self.assertTrue(any(d.get("ttl_s") == cp.ASK_CAP_S for d in docs))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertEqual(list(rig.notify_dir.glob("*")), [], "every producer record must be delivered")
        joined = "\n".join(sender.messages)
        self.assertNotIn("rejected", joined)
        self.assertIn("quarantined: true", joined)
        self.assertIn("template: tmpl:svc/run", joined)
        self.assertEqual(self.relay_fire(rig, sender), 0)

    def test_relay_mirrors_the_producers_sources_of_truth(self) -> None:
        import ast
        tree = ast.parse(Path(cp.__file__).read_text())
        planes, events = set(), set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr == "_on_reflection":
                planes |= {kw.value.value for kw in node.keywords
                           if kw.arg == "plane" and isinstance(kw.value, ast.Constant)}
            if node.func.attr == "_notify" and node.args and isinstance(node.args[0], ast.Constant):
                events.add(node.args[0].value)
        self.assertEqual(planes, set(relay.PLANES), "a new producer plane must fail here, not in production")
        self.assertEqual(events, set(relay._EVENT_KEYS))
        self.assertEqual(relay.MAX_TTL_S, max(cp.ASK_CAP_S, cp.AUTO_CAP_S))
        self.assertEqual(relay._SEAT_RE.pattern, cp._SEAT_RE.pattern)
        self.assertEqual(relay._REQ_RE.pattern, cp._REQ_ID_RE.pattern)
        self.assertEqual(relay._GRANT_RE.pattern, cp._GRANT_ID_RE.pattern)



class ApprovalTierNotifyTests(kit.RigTestCase):
    """T-7740 (a): approval_pending may carry optional tier/kind so an approver can see a Reserved grant. The relay
    accepts them as optional and the proxy emits them only behind the default-off `notify_approval_tier` config
    key, so either deploy order is safe: an old relay never sees the keys until the flag is turned on, and a new
    relay accepts records without them."""

    RID = "r_" + "7" * 32

    def pending(self, **extra):
        doc = {"schema": cp.SCHEMA_NOTIFY, "event": "approval_pending", "ts": "2026-12-07T00:00:00Z",
               "seat": "alpha", "cred": "cred:svc/ask", "decision": "ask", "ttl_s": 600, "reason": "review",
               "request_id": self.RID}
        doc.update(extra)
        return doc

    def relay_fire(self, rig, sender):
        return relay.run_once(spool_dir=rig.notify_dir, audit_path=rig.tmp / "none.jsonl",
                              state_path=rig.tmp / "rs.json", send=sender, now=rig.clock.time(), digest_hour=0)

    def test_the_relay_accepts_tier_and_kind_as_optional_and_validates_them(self) -> None:
        self.assertNotIn("tier", relay._valid_doc(self.pending()))
        ok = relay._valid_doc(self.pending(tier="reserved", kind=cp.ACQUISITION_AUTH_KIND))
        self.assertEqual((ok["tier"], ok["kind"]), ("reserved", cp.ACQUISITION_AUTH_KIND))
        for bad in ({"tier": "root"}, {"tier": 1}, {"kind": "Bad Kind"}, {"kind": "x" * 40}, {"kind": None},
                    {"tier": None}):
            with self.subTest(bad=bad), self.assertRaises(relay.SourceError):
                relay._valid_doc(self.pending(**bad))
        for event in ("approval_granted", "approval_denied", "grant_issued"):
            with self.subTest(event=event), self.assertRaises(relay.SourceError):
                relay._valid_doc({**self.pending(tier="reserved"), "event": event, "decision": "operator",
                                  "grant_id": "g_" + "a" * 24})

    def test_every_producer_kind_matches_the_relays_kind_pattern(self) -> None:
        from tools import credential_templates as tmpl
        # T-7897 N1: sourced from the proxy's own list, so a new non-conforming kind is caught here.
        kinds = {*cp.CREDENTIAL_KINDS, *tmpl.KINDS}
        self.assertTrue({"http-header", cp.ACQUISITION_AUTH_KIND, "ssh-private-key", "telegram-send-message",
                         cp.GITHUB_KIND, cp.VERIFICATION_KIND, cp.MAILBOX_KIND} <= kinds)
        for kind in sorted(kinds):
            with self.subTest(kind=kind):
                self.assertIsNotNone(relay._KIND_RE.match(kind))

    def test_the_pending_message_names_the_tier_and_kind_when_present(self) -> None:
        rig = self.make_rig()
        rig.proxy.notify.emit("approval_pending", **{k: v for k, v in self.pending(
            tier="reserved", kind=cp.ACQUISITION_AUTH_KIND).items() if k not in ("schema", "event", "ts")})
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertIn(f"tier: reserved (kind: {cp.ACQUISITION_AUTH_KIND})", sender.messages[0])

    def test_the_proxy_emits_no_tier_by_default_and_the_relay_delivers_it(self) -> None:
        rig = self.make_rig()
        self.assertEqual(rig.grant("alpha", kit.ASK, 600).status, 202)
        (doc,) = [d for d in rig.notify() if d["event"] == "approval_pending"]
        self.assertFalse({"tier", "kind"} & set(doc))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertNotIn("tier:", sender.messages[0])

    def test_with_the_flag_the_proxy_emits_tier_and_kind_and_the_relay_renders_them(self) -> None:
        rig = self.make_rig()
        rig.proxy.notify_approval_tier = True
        self.assertEqual(rig.grant("alpha", kit.ASK, 600).status, 202)
        (doc,) = [d for d in rig.notify() if d["event"] == "approval_pending"]
        self.assertEqual((doc["tier"], doc["kind"]), ("reserved", "http-header"))
        sender = Sender()
        self.assertEqual(self.relay_fire(rig, sender), 0)
        self.assertEqual(list(rig.notify_dir.glob("*")), [])
        self.assertIn("tier: reserved (kind: http-header)", sender.messages[0])

    def test_the_flag_is_an_optional_boolean_config_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = {"credentials": str(kit.write_creds_file(root / "c.json", {kit.ASK: kit.entry()})),
                   "seats": str(kit.write_seats_file(root / "s.json")), "state_dir": str(root / "st"),
                   "audit": str(root / "a.jsonl"), "notify": str(root / "n"), "bao_addr": "http://127.0.0.1:8200",
                   "dev_insecure_http": True, "role_id_file": str(root / "role"), "secret_id_file": str(root / "sec")}
            for name in ("st", "n"):
                (root / name).mkdir(mode=0o700)
            (root / "role").write_text("r")
            (root / "sec").write_text("s")
            off = cp._build_from_config(dict(cfg))
            self.addCleanup(off.close)
            self.assertFalse(off.notify_approval_tier)
            on = cp._build_from_config({**cfg, "notify_approval_tier": True})
            self.addCleanup(on.close)
            self.assertTrue(on.notify_approval_tier)
            for bad in ("true", 1, None):
                with self.subTest(bad=bad), self.assertRaises(cp.PolicyError):
                    cp._build_from_config({**cfg, "notify_approval_tier": bad})


if __name__ == "__main__":
    unittest.main()
