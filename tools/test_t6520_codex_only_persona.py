"""T-6520: a codex-only Codex Telegram bridge persona (Consultant, account codex).

``topology: codex-only`` marks a persona with no Claude receiver. Absent means the
claude-paired shape every existing persona has. These tests pin (a) the schema,
(b) the binding, (c) that no claude-only machinery (installer plan, bridge handoff,
stage, harness-manager pause) can touch a codex-only seat's poller unit, unit files or
config.toml, and (d) the fleet-level invariants against the REAL instance.yaml.
"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml

from tools import codex_telegram_bridge as bridge
from tools import persona_bringup, persona_installer_verify_seat, runtime_controller as rc
from tools.persona_installer import REPO_ROOT, Manifest, ManifestError, PersonaInstaller

INSTANCE = REPO_ROOT / "instance.yaml"
FAKE_TOKEN = "123456789:AAfixtureTokenForTestsOnly_0123456789"  # fixture, not a credential

FORBIDDEN = (
    "claude_receiver_topology",
    "predecessor_claude_receiver_topology",
    "claude_receiver_unit",
    "claude_anything_new",
    "tmux_session",
    "tmux_pane",
    "tmux_other",
    "watchdog_units",
)


def _doc() -> dict:
    return copy.deepcopy(yaml.safe_load(INSTANCE.read_text(encoding="utf-8")))


def _bridge_block(doc: dict) -> dict:
    return doc["persona_installer"]["codex_telegram_bridge"]


def _codex_entry(doc: dict) -> dict:
    return _bridge_block(doc)["personas"]["codex"]


def _manifest_from(doc: dict, tmp_path: Path, name: str = "instance.yaml") -> Manifest:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return Manifest.load(path, strict_flip_keys=False)


@pytest.fixture(scope="module")
def real() -> Manifest:
    return Manifest.load(INSTANCE, strict_flip_keys=False)


# --- (a) schema ------------------------------------------------------------------------


def test_real_instance_binds_codex_as_codex_only():
    entry = _codex_entry(_doc())
    assert entry["topology"] == "codex-only"
    assert entry["account"] == "codex"
    assert entry["credential_env"] == ".config/codex-telegram/.env"
    assert entry["codex_receiver_unit"] == "codex-telegram-poller.service"
    assert not any(k.startswith(("claude_", "tmux_", "predecessor_")) or k == "watchdog_units" for k in entry)


def test_codex_only_entry_parses_without_claude_fields():
    _source, personas = bridge.parse_bridge_block(_bridge_block(_doc()))
    assert "codex" in personas


@pytest.mark.parametrize("field", FORBIDDEN)
def test_codex_only_entry_with_any_claude_tmux_field_is_a_load_error(field, tmp_path):
    doc = _doc()
    _codex_entry(doc)[field] = [] if field == "watchdog_units" else "x"
    with pytest.raises(bridge.BridgeError):
        bridge.parse_bridge_block(_bridge_block(doc))
    with pytest.raises(ManifestError):
        Manifest.from_bytes(tmp_path / "instance.yaml", yaml.safe_dump(doc, sort_keys=False).encode("utf-8"))


@pytest.mark.parametrize("value", ("claude-paired", "codex_only", "", None, 3))
def test_unknown_topology_value_is_rejected(value):
    doc = _doc()
    _codex_entry(doc)["topology"] = value
    with pytest.raises(bridge.BridgeError):
        bridge.parse_bridge_block(_bridge_block(doc))


@pytest.mark.parametrize("field", ("account", "codex_receiver_unit", "credential_env", "state_dir", "release_root"))
def test_codex_only_entry_requires_its_own_fields(field, real):
    doc = _doc()
    del _codex_entry(doc)[field]
    manifest = SimpleNamespace(installer=doc["persona_installer"], binding=real.binding, roles=real.roles,
                               harness_runtime=real.harness_runtime)
    with pytest.raises(bridge.BridgeError):
        bridge.binding_from_manifest(manifest, "codex")


@pytest.mark.parametrize("persona", ("orchestrator", "specialist", "recovery", "archivist"))
@pytest.mark.parametrize("field", ("claude_receiver_topology", "tmux_session", "tmux_pane", "claude_receiver_unit"))
def test_claude_paired_personas_still_require_claude_fields(persona, field, real):
    doc = _doc()
    del _bridge_block(doc)["personas"][persona][field]
    manifest = SimpleNamespace(installer=doc["persona_installer"], binding=real.binding, roles=real.roles,
                               harness_runtime=real.harness_runtime)
    with pytest.raises(bridge.BridgeError):
        bridge.binding_from_manifest(manifest, persona)


# --- (b) binding -----------------------------------------------------------------------


def test_codex_only_binding_resolves_the_codex_credential_path(real):
    binding = bridge.binding_from_manifest(real, "codex")
    assert binding.codex_only is True
    assert binding.account == "codex"
    assert binding.credential_env == Path("/home/codex/.config/codex-telegram/.env")
    assert binding.state_dir == Path("/home/codex/.config/codex-telegram")
    assert binding.release_root == Path("/home/codex/.local/lib/codex-telegram")
    assert binding.mcp_name == "telegram"
    with pytest.raises(bridge.BridgeError):
        binding.effective_pane  # noqa: B018 - there is no tmux pane


def test_claude_paired_bindings_are_not_codex_only(real):
    for persona in ("orchestrator", "specialist", "recovery", "archivist"):
        assert bridge.binding_from_manifest(real, persona).codex_only is False


def test_current_account_codex_maps_to_the_codex_persona():
    with mock.patch.object(bridge.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="codex")):
        binding = bridge.binding_for_current_account(INSTANCE)
    assert (binding.persona, binding.account, binding.codex_only) == ("codex", "codex", True)


def test_unapproved_account_still_refused():
    with mock.patch.object(bridge.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="nobody-here")):
        with pytest.raises(bridge.BridgeError, match="not an approved Codex Telegram persona"):
            bridge.binding_for_current_account(INSTANCE)


def test_exec_server_reads_the_codex_env_and_execs_the_staged_release(real, tmp_path):
    binding = bridge.binding_from_manifest(real, "codex", root=tmp_path)
    binding.credential_env.parent.mkdir(parents=True)
    binding.credential_env.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\n", encoding="utf-8")
    binding.credential_env.chmod(0o600)
    release = binding.release_root / "releases" / "rev"
    release.mkdir(parents=True)
    (release / "run_server.py").write_text("print('x')\n", encoding="utf-8")
    binding.current_release.symlink_to(release)
    with mock.patch.object(bridge.os, "execvpe") as execvpe:
        bridge.exec_mode(binding, "server")
    argv, env = execvpe.call_args.args[1], execvpe.call_args.args[2]
    assert argv[1] == str(binding.current_release / "run_server.py")
    assert env["TELEGRAM_BOT_TOKEN"] == FAKE_TOKEN


# --- (c) nothing claude-only can reach systemctl / unit files / config.toml ---------------


def _stage_archive(tmp_path: Path) -> Path:
    path = tmp_path / "archive.tar"
    with tarfile.open(path, "w") as archive:
        for name in bridge.CODEX_TELEGRAM_SOURCE_PATHS:
            data = b"x"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def test_bridge_stage_codex_only_extracts_the_release_and_nothing_else(real, tmp_path):
    binding = bridge.binding_from_manifest(real, "codex", root=tmp_path)
    archive = _stage_archive(tmp_path)
    staged_unit = bridge.codex_only_staged_unit_path(binding)
    staged_unit.parent.mkdir(parents=True)
    staged_bytes = bridge.render_unit(binding).encode("utf-8")
    staged_unit.write_bytes(staged_bytes)
    staged_unit.chmod(0o644)
    receipt_obj = bridge.SourceHashReceipt("s", binding.source.revision, binding.source.sha256, "m")
    with mock.patch.object(bridge, "verify_archive", return_value=receipt_obj), \
         mock.patch.object(bridge.subprocess, "run", side_effect=AssertionError("no subprocess for codex-only")):
        receipt = bridge.bridge_stage(archive, binding)
    assert receipt["ok"] is True
    assert receipt["schema"] == "pantheon-codex-telegram-codex-only-stage/v1"
    assert receipt["operations"] == ["verified-staged-unit", "verified-archive-release", "receipt"]
    assert receipt["staged_unit_path"] == str(staged_unit)
    assert staged_unit.read_bytes() == staged_bytes
    assert binding.current_release.is_symlink()
    assert (binding.current_release / "run_server.py").is_file()
    home = binding.account_home
    assert not (home / ".config" / "systemd").exists()
    assert not (home / ".codex").exists()
    assert not (binding.state_dir / "allowlist.json").exists()
    assert not binding.credential_env.exists()


@pytest.mark.parametrize(
    "argv",
    (
        ("handoff", "--persona", "codex", "--direction", "claude-to-codex", "--phase", "pre", "--reason", "t"),
        ("receiver-state", "--persona", "codex", "--kind", "claude", "--expected", "absent"),
        ("topology-snapshot-state", "--persona", "codex"),
    ),
)
def test_claude_only_cli_commands_refuse_a_codex_only_persona(argv, capsys):
    with mock.patch.object(bridge.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="codex")), \
         mock.patch.object(bridge.subprocess, "run", side_effect=AssertionError("systemctl reached")), \
         mock.patch.object(bridge.os, "geteuid", return_value=os.geteuid()):
        try:
            rc_code = bridge.main([*argv, "--json"])
        except bridge.BridgeError as exc:
            rc_code, text = 1, str(exc)
        else:
            text = capsys.readouterr().out
    assert rc_code != 0
    assert "codex-only" in text


def test_the_controller_never_sees_a_codex_only_seat_as_a_receiver_handoff():
    binding = persona_bringup.load_binding(INSTANCE, "codex")
    assert binding.communications is None
    assert rc.receiver_handoff_required(binding) is False
    # direction "none" is the controller's only path for a no-receiver seat: a no-op receipt
    receipt = rc._run_integration_handoff(binding, "none", "pre", backend=None, reason="t")
    assert receipt.ok is True and tuple(receipt.operations) == ()


def test_bringup_communications_binding_is_none_for_codex_only_and_unchanged_otherwise():
    doc = _doc()
    assert persona_bringup._communications_binding(doc, persona="codex", account="codex") is None
    orchestrator = persona_bringup._communications_binding(doc, persona="orchestrator", account="claude")
    assert orchestrator["kind"] == "telegram" and orchestrator["claude_receiver_unit"] == "agent-telegram.service"


def test_verify_seat_comms_bridge_is_none_for_codex_only(real):
    assert persona_installer_verify_seat._bridge_for(real, "codex", Path("/")) is None
    assert persona_installer_verify_seat._bridge_for(real, "orchestrator", Path("/")) is not None


def test_flip_policy_comms_readiness_does_not_inspect_a_codex_only_seat():
    from tools import flip_policy_report

    assert flip_policy_report._comms_readiness(INSTANCE, "codex").startswith("n/a")


# --- (d) fleet-level, REAL instance.yaml (Recovery C2) -----------------------------------------


def _personas(manifest: Manifest) -> list[str]:
    return sorted({r["persona"] for r in manifest.roles.values() if isinstance(r, dict) and r.get("persona")})


def _fleet_plans(doc: dict, path: Path, root: Path) -> dict[str, str]:
    """Plan every persona from ``doc`` written at ``path``. Both sides of the comparison use
    the SAME manifest path: plans embed it (provenance), so a different path is not a diff
    in what the installer would do."""
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    manifest = Manifest.load(path, strict_flip_keys=False)
    installer = PersonaInstaller(REPO_ROOT)
    return {p: json.dumps(installer.plan(manifest, p, root=root).to_dict(), sort_keys=True) for p in _personas(manifest)}


def test_codex_install_plan_has_stage_only_bridge_actions(real, tmp_path):
    plan = PersonaInstaller(REPO_ROOT).plan(real, "codex", root=tmp_path / "r")
    bridge_ops = [op for op in plan.operations if op.operation_id.startswith("codex-telegram.")]
    assert [op.operation_id for op in bridge_ops] == [
        "codex-telegram.state-dir",
        "codex-telegram.release-root",
        "codex-telegram.unit-stage",
        "codex-telegram.source-archive",
    ]
    text = json.dumps(plan.to_dict(), sort_keys=True)
    assert "codex_telegram_bridge.py exec --mode poller" in text
    for needle in ("disabled-first", "mcp-registration", "codex-telegram.daemon-reload"):
        assert needle not in text, needle
    assert not {"user-unit-install", "daemon-reload"}.intersection(op.kind for op in bridge_ops)


def test_adding_the_codex_persona_changes_only_its_stage_plan_in_the_fleet(tmp_path):
    with_codex = _doc()
    without = _doc()
    del _bridge_block(without)["personas"]["codex"]
    path, root = tmp_path / "instance.yaml", tmp_path / "plan-root"
    plans_with = _fleet_plans(with_codex, path, root)
    plans_without = _fleet_plans(without, path, root)
    assert set(plans_with) == set(plans_without) and "codex" in plans_with
    assert len(plans_with) >= 8
    for persona in plans_with:
        if persona == "codex":
            assert plans_with[persona] != plans_without[persona]
            assert "codex-telegram.unit-stage" in plans_with[persona]
            assert "codex-telegram.unit-stage" not in plans_without[persona]
        else:
            assert plans_with[persona] == plans_without[persona], persona
    for persona in ("orchestrator", "specialist", "recovery", "archivist"):
        assert "codex-telegram.unit-install" in plans_with[persona], persona  # control: paired seats still plan the bridge


def test_the_bridge_set_is_the_claude_paired_plus_codex_only(real):
    _src, personas = bridge.parse_bridge_block(real.installer["codex_telegram_bridge"])
    assert set(personas) == {"orchestrator", "specialist", "recovery", "archivist", "herald", "codex"}  # T-7577: + herald
    assert {p for p, raw in personas.items() if raw.get("topology") == "codex-only"} == {"codex"}


def test_every_bridge_binding_resolves_from_the_real_manifest(real):
    for persona in ("orchestrator", "specialist", "recovery", "archivist", "herald", "codex"):
        assert bridge.binding_from_manifest(real, persona).persona == persona


def test_receiver_set_includes_codex_only():
    from tools import seat_sleep

    assert seat_sleep.is_telegram_receiver("codex") is True


# --- seat-parity axis chat-surface-first-live-turn-verified (T-6520, Orchestrator ruling 2) --------

AXES = REPO_ROOT / "sop" / "standard" / "seat-parity" / "axes.yaml"


def _chat_surface_check(persona: str, account: str) -> str:
    axes = yaml.safe_load(AXES.read_text(encoding="utf-8"))["axes"]
    axis = next(a for a in axes if a["axis_id"] == "chat-surface-first-live-turn-verified")
    command = axis["check_ref"].replace("<persona>", persona).replace("<account>", account)
    done = subprocess.run(["bash", "-c", command], cwd=REPO_ROOT, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_chat_surface_axis_is_vacuous_for_a_codex_only_persona_with_no_claude_transcripts():
    assert _chat_surface_check("codex", "no-such-account-t6520") == "true"


def test_chat_surface_axis_still_demands_a_transcript_for_a_claude_paired_bridge_persona():
    assert _chat_surface_check("orchestrator", "no-such-account-t6520") == "false"


def test_chat_surface_axis_still_vacuous_for_a_mailbox_only_persona():
    assert _chat_surface_check("artisan", "no-such-account-t6520") == "true"
