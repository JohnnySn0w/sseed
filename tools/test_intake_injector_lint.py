"""ORG-106 intake-injector registry and structural lint (T-6448).

The launch chokepoint lint inventories every path that can relaunch a seat.  This
is the matching intake half: every non-test file that names the shared
``send_keys_submit`` transport or the lower-level tmux ``send-keys`` verb must
carry a reviewed disposition and evidence.

Dispositions:
  intake-gated    ordinary work intake; reads the shared EffectiveSeatState
                  and refuses when ``intake_blocked`` is true
  repair          bounded recovery/repair path, which ORG-106 permits to keep
                  operating where the effective state allows repair
  operator-direct explicit operator or low-level transport surface; its caller
                  owns the state decision
  not-a-seat      prose, fixture, audit session, or another non-seat surface
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path


TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
PATTERN = re.compile(r"\bsend_keys_submit(?:\.sh)?\b|\bsend-keys\b")
KINDS = {"intake-gated", "repair", "operator-direct", "not-a-seat"}
REQUIRED_INTAKE_GATED = {
    "tools/activity_monitor.py",
    "tools/inbox_consumer.py",
    "tools/keep_going.py",
    "tools/mailbox_wake.py",
    "tools/persona_bringup.py",
}
SCAN_EXCLUDE_DIRS = {
    ".git", ".claude", "archive", "assets", "checkouts", "knowledge",
    "ledger", "node_modules", "notes", "screenshots", "tickets",
    "vendor-patches", "__pycache__",
}
SCAN_SUFFIXES = {"", ".conf", ".example", ".py", ".service", ".sh", ".timer"}

# repo-relative path -> (disposition, evidence)
REGISTRY: dict[str, tuple[str, str]] = {
    "harness/claude/mirror/overlay/provisioning/systemd/pantheon-agent@.service.example": (
        "not-a-seat", "public provisioning example; send-keys occurs only in explanatory prose"),
    "harness/codex/codex_telegram/poller.py": (
        "operator-direct",
        "codex-fallback Telegram receiver for HC seats (codex_receiver_unit); injects "
        "the operator's direct messages, which ORG-106 Decision 2 keeps flowing under "
        "PAUSED-INTAKE; under DEEP-SLEEP the runtime_controller drain stops the receiver "
        "and launches are refused (mechanism note :158)"),
    "harness/codex/codex_telegram/submit_verify.py": (
        "operator-direct",
        "low-level tmux transport primitive; callers own the seat-state decision"),
    "harness/codex/mirror/shadows/codex_telegram/poller.py": (
        "not-a-seat", "uninstalled public-mirror shadow of the standalone Codex poller"),
    "harness/codex/mirror/shadows/templates/codex-kick.service": (
        "not-a-seat", "uninstalled public-mirror service template; token occurs in a comment"),
    "harness/codex/mirror/shadows/templates/codex-telegram-poller.service": (
        "not-a-seat", "uninstalled public-mirror service template; token occurs in a comment"),
    "harness/codex/templates/codex-kick.service": (
        "not-a-seat", "standalone non-HC Codex service template; token occurs in a comment"),
    "harness/codex/templates/codex-telegram-poller.service": (
        "not-a-seat", "standalone non-HC Codex service template; token occurs in a comment"),
    "tools/acp-bridge-supervise.sh": (
        "not-a-seat", "ACP supervisor keeps a manual diagnostic surface; it does not inject work"),
    "tools/acp_bridge.py": (
        "not-a-seat",
        "native JSON-RPC bridge; send-keys appears only as the transport it replaces"),
    "tools/activity_monitor.py": (
        "intake-gated",
        "queue poke reads EffectiveSeatState and suppresses work while intake is blocked"),
    "tools/bringup_acceptance/forced_cap_return.py": (
        "not-a-seat", "acceptance specification and fixture, not a fleet injector"),
    "tools/bringup_acceptance/harness_codex_ready.py": (
        "not-a-seat", "acceptance fixture drives only its private fake runtime"),
    "tools/bringup_acceptance/harness_fallback_swap.py": (
        "not-a-seat", "acceptance specification and fixture, not a fleet injector"),
    "tools/bringup_acceptance/harness_runtime.py": (
        "not-a-seat", "acceptance specification and fixture, not a fleet injector"),
    "tools/bringup_acceptance/inventory.py": (
        "not-a-seat", "declarative acceptance inventory; token describes the production shape"),
    "tools/bringup_acceptance/keep_going_kicker.py": (
        "not-a-seat", "acceptance fixture measures the injector but does not target a live seat"),
    "tools/cap_modal_reaper.py": (
        "repair", "bounded modal cancellation sends Escape only as a recovery action"),
    "tools/claude_quota_probe.py": (
        "not-a-seat", "ephemeral quota-probe TUI, explicitly not the seat runtime"),
    "tools/codex_modal_monitor.py": (
        "repair", "bounded modal monitor sends control keys to recover a stuck Codex surface"),
    "tools/codex_recovery.py": (
        "repair", "Recovery recovery dispatcher limits send-keys to its typed repair vocabulary"),
    "tools/conftest.py": (
        "not-a-seat", "test isolation guard names send-keys as the live effect it prevents"),
    "tools/context_fill_monitor.py": (
        "repair", "handoff/restart remediation; ORG-106 repair veto is checked before dispatch"),
    "tools/delivery_reachability.py": (
        "not-a-seat", "read-only delivery declaration checker; injector tokens are explanatory"),
    "tools/germinate/components/harness-manager.py": (
        "not-a-seat", "component contract records pane injection as outside the engine path"),
    "tools/germinate/op_registry.py": (
        "not-a-seat", "operation-kind vocabulary only; it executes no pane command"),
    "tools/handoff_and_restart.sh": (
        "repair", "restart handoff path, gated by the shared remediation/launch state before use"),
    "tools/handoff_first.py": (
        "repair", "recovery handoff delegates prompt delivery to runtime_controller"),
    "tools/harness_adapter/codex.py": (
        "not-a-seat", "adapter documentation names the legacy Codex intake shape"),
    "tools/harness_adapter/hermes.py": (
        "not-a-seat", "adapter documentation names the submission transport"),
    "tools/inbox_consumer.py": (
        "intake-gated", "ordinary ticket/mail intake calls check_seat_intake before delivery"),
    "tools/keep_going.py": (
        "intake-gated", "queue nudge reads EffectiveSeatState and skips blocked intake"),
    "tools/kick_verify.py": (
        "repair", "bounded post-restart kick verifier used only by recovery/relaunch paths"),
    "tools/lease_audit.py": (
        "not-a-seat", "static process/command classifier; it runs no send-keys command"),
    "tools/live_harness.py": (
        "not-a-seat", "pure harness/profile resolver; token documents its output consumer"),
    "tools/mailbox_wake.py": (
        "intake-gated", "mail wake reads EffectiveSeatState before any ordinary pane injection"),
    "tools/pantheon-seat-relaunch.sh": (
        "repair", "operator/recovery relaunch with the ORG-106 launch and remediation gates"),
    "tools/persona_bringup.py": (
        "intake-gated",
        "consume path evaluates shared seat state before handing work to runtime_controller"),
    "tools/recovery_watcher.py": (
        "repair", "recovery wake delegates to mailbox_wake, which owns the intake gate"),
    "tools/restart_drain.py": (
        "repair", "restart drain dispatches only the registered handoff/restart repair path"),
    "tools/runtime_controller.py": (
        "operator-direct",
        "lowest runtime transport primitive; typed callers own intake versus repair policy"),
    "tools/seat_human_gates.py": (
        "operator-direct",
        "T-7654 operator human-gate handoff: drives only a SCRATCH tmux session it starts itself "
        "(claude /login, codex device auth) and refuses when any Telegram plugin or live claude is "
        "present; never a live seat pane"),
    "tools/s3star_audit_runner.py": (
        "not-a-seat", "isolated audit-session transport, never an HC seat pane"),
    "tools/self_restart.sh": (
        "repair", "self-restart wrapper delegates to the registered handoff/restart path"),
    "tools/send_keys_submit.sh": (
        "operator-direct",
        "shared low-level submit primitive; callers own the seat-state decision"),
    "tools/soak_filer.py": (
        "not-a-seat", "test-soak environment cleanup; token is explanatory only"),
    "tools/submit_verify.py": (
        "operator-direct", "shared low-level submit verifier; callers own the seat-state decision"),
    "tools/sudoers.d/claude-codex-audit": (
        "not-a-seat", "sudoers comment describes the isolated S3 audit wrapper"),
    "tools/sudoers.d/pantheon-s3star-tmux": (
        "not-a-seat", "fixed-command wrapper targets an isolated audit session, not a seat"),
    "tools/systemd/specialist-bot-supervise.sh": (
        "not-a-seat", "disabled bespoke supervisor; token only describes diagnostic access"),
    "tools/systemd/pantheon-tui-wedge-sampler.service": (
        "not-a-seat", "service comment explicitly states that it has no injection callable"),
    "tools/systemd/recovery-bot-supervise.sh": (
        "not-a-seat", "disabled bespoke supervisor; token only describes diagnostic access"),
    "tools/tmux_target.py": (
        "not-a-seat", "pure target-string builder; send-keys is an enum key"),
    "tools/verify_startup.sh": (
        "repair", "bounded startup dewedge sends Escape/boot choices only during verification"),
    "tools/recovery_boot_kick.sh": (
        "repair", "bounded Recovery boot kick invokes the shared submit primitive after startup"),
    "tools/wedge_bypass.sh": (
        "not-a-seat", "operator recipe documentation; no injector is executed here"),
}


def _scan(root: Path = REPO) -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SCAN_EXCLUDE_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if name.startswith("test_") or path.suffix not in SCAN_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if PATTERN.search(text):
                found.add(path.relative_to(root).as_posix())
    return found


class IntakeInjectorLint(unittest.TestCase):
    def test_every_injector_token_file_is_registered(self) -> None:
        self.assertEqual(
            sorted(_scan() - set(REGISTRY)),
            [],
            "an intake-injector token appears in an unregistered file; classify it "
            "as intake-gated, repair, operator-direct, or not-a-seat with evidence",
        )

    def test_registry_entries_are_live_and_well_formed(self) -> None:
        scanned = _scan()
        for rel, (kind, evidence) in REGISTRY.items():
            self.assertIn(kind, KINDS, rel)
            self.assertTrue(evidence.strip(), f"{rel}: evidence required")
            self.assertTrue((REPO / rel).is_file(), f"{rel}: stale registry entry")
            self.assertIn(rel, scanned, f"{rel}: no injector token remains; remove the row")

    def test_intake_paths_retain_shared_seat_state_gate(self) -> None:
        classified = {rel for rel, (kind, _evidence) in REGISTRY.items()
                      if kind == "intake-gated"}
        self.assertEqual(classified, REQUIRED_INTAKE_GATED)
        for rel, (kind, _evidence) in REGISTRY.items():
            if kind != "intake-gated":
                continue
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertRegex(text, r"\bseat_state\b", rel)
            self.assertRegex(text, r"\.effective(?:_for)?\(", rel)
            self.assertIn(".intake_blocked", text, rel)

    def test_scanner_catches_a_new_injector(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as td:
            root = Path(td)
            (root / "new_injector.py").write_text(
                'subprocess.run(["tmux", "send-keys", "-t", pane, "Enter"])\n',
                encoding="utf-8",
            )
            self.assertEqual(_scan(root), {"new_injector.py"})


if __name__ == "__main__":
    unittest.main()
