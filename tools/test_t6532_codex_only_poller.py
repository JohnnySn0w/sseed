"""T-6532 installer and receiver regressions for Consultant's codex-only poller."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest
import yaml

from tools import codex_telegram_bridge as bridge
from tools import persona_installer as installer_module
from tools import persona_installer_apply as installer_apply
from tools import seat_sleep
from tools.persona_installer import (
    ACTIVATION_OPERATION_KINDS,
    EXECUTION_CONTEXT_ALL_IN_ONE,
    LocalHostBackend,
    Manifest,
    PersonaInstaller,
    REPO_ROOT,
    SimulatedHostBackend,
)


INSTANCE = REPO_ROOT / "instance.yaml"


def test_codex_only_plan_stages_exact_release_and_bridge_unit_without_activation(tmp_path):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    root = tmp_path / "projection"
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "codex", root=root)
    operations = [
        operation
        for operation in plan.operations
        if operation.operation_id.startswith("codex-telegram.")
    ]

    assert [operation.operation_id for operation in operations] == [
        "codex-telegram.state-dir",
        "codex-telegram.release-root",
        "codex-telegram.unit-stage",
        "codex-telegram.source-archive",
    ]
    assert all(operation.kind not in ACTIVATION_OPERATION_KINDS for operation in operations)
    assert not {
        "codex-telegram.unit-install",
        "codex-telegram.mcp-registration",
        "codex-telegram.disabled-first",
        "codex-telegram.daemon-reload",
    }.intersection(operation.operation_id for operation in operations)

    binding = bridge.binding_from_manifest(manifest, "codex", root=root)
    unit = next(operation for operation in operations if operation.operation_id == "codex-telegram.unit-stage")
    source = next(operation for operation in operations if operation.operation_id == "codex-telegram.source-archive")
    expected_stage = (
        binding.state_dir
        / "staged"
        / binding.source.revision
        / binding.codex_receiver_unit
    )
    expected_live = binding.account_home / ".config" / "systemd" / "user" / binding.codex_receiver_unit

    assert unit.kind == "atomic-write"
    assert Path(unit.target) == expected_stage
    assert unit.desired["mode"] == "0644"
    assert unit.desired["live_target"] == str(expected_live)
    assert unit.desired["sha256"] == hashlib.sha256(
        unit.desired["content"].encode("utf-8")
    ).hexdigest()
    assert (
        "ExecStart=/usr/bin/python3 %h/pantheon-config/tools/"
        "codex_telegram_bridge.py exec --mode poller"
    ) in unit.desired["content"]
    assert "/home/codex/codex-telegram/run_poller.py" not in unit.desired["content"]
    assert source.desired["revision"] == bridge.CODEX_TELEGRAM_SOURCE_REVISION
    assert source.desired["codex_only"] == "true"
    assert source.desired["staged_unit_path"] == str(expected_stage)
    assert source.desired["staged_unit_sha256"] == unit.desired["sha256"]
    assert source.desired["live_unit_target"] == str(expected_live)
    assert [operation.operation_id for operation in operations].index(
        "codex-telegram.unit-stage"
    ) < [operation.operation_id for operation in operations].index(
        "codex-telegram.source-archive"
    )


def test_codex_only_is_in_manifest_receiver_set():
    assert seat_sleep.is_telegram_receiver("codex", manifest_path=INSTANCE) is True


def _document() -> dict:
    return copy.deepcopy(yaml.safe_load(INSTANCE.read_text(encoding="utf-8")))


def _plan_bytes(document: dict, path: Path, root: Path) -> dict[str, bytes]:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    manifest = Manifest.load(path, strict_flip_keys=False)
    installer = PersonaInstaller(REPO_ROOT)
    personas = sorted(
        {
            raw["persona"]
            for raw in manifest.roles.values()
            if isinstance(raw, dict) and isinstance(raw.get("persona"), str)
        }
    )
    return {
        persona: json.dumps(
            installer.plan(manifest, persona, root=root).to_dict(),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        for persona in personas
    }


def test_claude_paired_installer_plans_are_byte_identical(tmp_path):
    with_codex = _document()
    without_codex = copy.deepcopy(with_codex)
    del without_codex["persona_installer"]["codex_telegram_bridge"]["personas"]["codex"]
    manifest_path = tmp_path / "instance.yaml"
    root = tmp_path / "projection"
    before = _plan_bytes(without_codex, manifest_path, root)
    after = _plan_bytes(with_codex, manifest_path, root)
    for persona in ("orchestrator", "specialist", "recovery", "archivist"):
        assert after[persona] == before[persona], persona
        payload = after[persona].decode("utf-8")
        assert "codex-telegram.unit-install" in payload
        assert "codex-telegram.disabled-first" in payload


def test_nontelegram_persona_plans_are_unchanged(tmp_path):
    with_codex = _document()
    without_codex = copy.deepcopy(with_codex)
    bridge_personas = set(
        with_codex["persona_installer"]["codex_telegram_bridge"]["personas"]
    )
    del without_codex["persona_installer"]["codex_telegram_bridge"]["personas"]["codex"]
    manifest_path = tmp_path / "instance.yaml"
    root = tmp_path / "projection"
    before = _plan_bytes(without_codex, manifest_path, root)
    after = _plan_bytes(with_codex, manifest_path, root)
    checked = set(after) - bridge_personas
    assert checked
    for persona in checked:
        assert after[persona] == before[persona], persona
        assert b"codex-telegram." not in after[persona]


def test_codex_only_unit_uses_bridge_exec_poller_and_declared_target(tmp_path):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    root = tmp_path / "projection"
    binding = bridge.binding_from_manifest(manifest, "codex", root=root)
    unit = bridge.render_unit(binding)
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "codex", root=root)
    staged = next(
        operation for operation in plan.operations
        if operation.operation_id == "codex-telegram.unit-stage"
    )
    declared = binding.account_home / ".config/systemd/user" / binding.codex_receiver_unit
    assert unit == staged.desired["content"]
    assert staged.desired["live_target"] == str(declared)
    assert unit.count("ExecStart=") == 1
    assert unit.count("Environment=PYTHONDONTWRITEBYTECODE=1") == 1
    assert (
        "ExecStart=/usr/bin/python3 %h/pantheon-config/tools/"
        "codex_telegram_bridge.py exec --mode poller"
    ) in unit
    assert "CODEX_TG_PANE" not in unit
    assert "EnvironmentFile" not in unit
    assert "/home/codex/codex-telegram" not in unit


def test_candidate_exec_wrapper_resolves_exact_manifest_pinned_release(tmp_path):
    from tools import codex_telegram_poller_handover as handover

    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    binding = bridge.binding_from_manifest(manifest, "codex", root=tmp_path / "projection")
    release = binding.release_root / "releases" / binding.source.revision
    release.mkdir(parents=True)
    for relative in binding.source.paths:
        result = subprocess.run(
            (
                "git", "-C", str(REPO_ROOT), "show",
                f"{binding.source.revision}:{binding.source.object_path(relative)}",
            ),
            check=True, capture_output=True,
        )
        target = release / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(result.stdout)
    binding.current_release.parent.mkdir(parents=True, exist_ok=True)
    binding.current_release.symlink_to(release)

    receipt = handover.verify_pinned_current(binding)
    assert receipt == {
        "source_revision": binding.source.revision,
        "release_path": str(release),
        "current_symlink": str(binding.current_release),
        "file_sha256": dict(binding.source.sha256),
        "entrypoint": str(binding.current_release / "run_poller.py"),
        "entrypoint_sha256": binding.source.sha256["run_poller.py"],
    }

    (release / "run_poller.py").write_bytes(b"# mutable impostor\n")
    with pytest.raises(handover.HandoverError, match="pinned release"):
        handover.verify_pinned_current(binding)


def test_real_codex_only_stage_receipt_is_secure_and_handover_loadable(tmp_path):
    from tools import codex_telegram_poller_handover as handover

    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    binding = bridge.binding_from_manifest(manifest, "codex", root=tmp_path / "projection")
    binding.state_dir.mkdir(parents=True, mode=0o700)
    binding.state_dir.chmod(0o700)
    staged_unit = handover.staged_unit_path(binding)
    staged_unit.parent.mkdir(parents=True, mode=0o700)
    staged_unit.write_text(bridge.render_unit(binding), encoding="utf-8")
    staged_unit.chmod(0o644)
    archive = tmp_path / "codex-telegram-source.tar"
    bridge.create_verified_source_archive(REPO_ROOT, archive, binding.source)

    receipt = bridge.bridge_stage(archive, binding)
    receipt_path = Path(receipt["receipt_path"])
    assert receipt_path.is_file()
    assert receipt_path.stat().st_mode & 0o777 == 0o600
    assert receipt_path.parent.stat().st_mode & 0o777 == 0o700
    loaded, raw = handover._load_receipt(
        receipt_path, root=binding.state_dir, uid=os.getuid(),
    )
    assert loaded == receipt
    assert json.loads(raw) == receipt


def test_paired_and_nontelegram_receiver_classification_is_unchanged():
    for persona in ("orchestrator", "specialist", "recovery", "archivist"):
        assert seat_sleep.is_telegram_receiver(persona, manifest_path=INSTANCE) is True
    for persona in ("artisan", "mason", "watchman"):
        assert seat_sleep.is_telegram_receiver(persona, manifest_path=INSTANCE) is False


def test_manifest_fault_still_counts_as_receiver(tmp_path):
    missing = tmp_path / "missing.yaml"
    assert seat_sleep.is_telegram_receiver("artisan", manifest_path=missing) is True

    malformed_yaml = tmp_path / "malformed.yaml"
    malformed_yaml.write_text("persona_installer: [\n", encoding="utf-8")
    assert seat_sleep.is_telegram_receiver("artisan", manifest_path=malformed_yaml) is True

    malformed_bridge = _document()
    malformed_bridge["persona_installer"]["codex_telegram_bridge"]["personas"] = []
    malformed_bridge_path = tmp_path / "malformed-bridge.yaml"
    malformed_bridge_path.write_text(
        yaml.safe_dump(malformed_bridge, sort_keys=False), encoding="utf-8"
    )
    assert seat_sleep.is_telegram_receiver("codex", manifest_path=malformed_bridge_path) is True


def test_codex_only_unit_fire_receiver_fields_match_pre_bridge_main(tmp_path):
    """The codex-only plan must not inherit the paired receiver handoff in unit-fire."""
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "codex", root=tmp_path / "projection")
    fire = next(
        operation for operation in plan.operations
        if operation.operation_id == "connective.unit-fire"
    )
    desired = fire.desired
    assert desired["communications_kind"] == "none"
    assert desired["receiver_receipt_required"] == "false"
    assert desired["receiver_operations_by_runtime"] == "{}"
    assert desired["claude_receiver_topology"] == ""
    assert desired["predecessor_claude_receiver_topology"] == ""
    assert desired["codex_receiver_unit"] == ""
    assert all(value is not None for value in desired.values())


def test_codex_only_public_dry_run_digest_execute_rehearses_without_activation(tmp_path):
    root = tmp_path / "projection"
    backend = SimulatedHostBackend()
    rehearsals = []

    def fresh_rehearsal_backend():
        rehearsal = SimulatedHostBackend()
        rehearsals.append(rehearsal)
        return rehearsal

    kwargs = {
        "repo_root": REPO_ROOT,
        "root": root,
        "backend": backend,
        "euid": os.geteuid(),
        "uid_of": lambda _account: os.geteuid(),
    }
    with mock.patch.object(
        installer_apply,
        "_default_backend",
        side_effect=AssertionError("default live backend reached"),
    ), mock.patch.object(
        LocalHostBackend,
        "execute",
        side_effect=AssertionError("local host execution reached"),
    ):
        dry_code, dry_report = installer_apply.dry_run(INSTANCE, "codex", **kwargs)
        assert dry_code == 0, dry_report
        assert dry_report["ok"] is True
        assert backend.entries == {}
        assert backend.events == []

        with mock.patch.object(
            installer_module,
            "_clean_home_dry_run_backend",
            side_effect=fresh_rehearsal_backend,
        ):
            execute_code, summary = installer_apply.execute(
                INSTANCE,
                "codex",
                plan_digest=dry_report["plan_digest"],
                **kwargs,
            )

    assert execute_code == 0, summary["errors"]
    assert summary["status"] == "applied"
    assert summary["plan_digest"] == dry_report["plan_digest"]
    assert Path(summary["plan_sidecar"]).is_relative_to(root)
    assert len(rehearsals) == 1
    rehearsal = rehearsals[0]
    assert "codex-telegram.source-archive" in rehearsal.events

    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "codex", root=root)
    assert plan.digest == dry_report["plan_digest"]
    source = next(
        operation for operation in plan.operations
        if operation.operation_id == "codex-telegram.source-archive"
    )
    staged_unit = next(
        operation for operation in plan.operations
        if operation.operation_id == "codex-telegram.unit-stage"
    )
    assert backend.entries[staged_unit.target]["fingerprint"] == staged_unit.desired["sha256"]
    assert backend.entries[source.target]["state"] == "symlink"
    assert rehearsal.entries[staged_unit.target]["fingerprint"] == staged_unit.desired["sha256"]
    assert rehearsal.entries[source.target]["state"] == "symlink"

    receipt = backend.receipts[summary["receipt_id"]]
    assert receipt["phase"] == "complete"
    assert receipt["plan_digest"] == dry_report["plan_digest"]
    source_evidence = next(
        item["evidence"] for item in receipt["evidence"]
        if item["operation_id"] == "codex-telegram.source-archive"
    )
    assert source_evidence == {
        "revision": source.desired["revision"],
        "archive_verified": "true",
        "release_staged": "true",
        "claude_receiver_topology": "",
        "predecessor_claude_receiver_topology": "",
        "tmux_pane": "",
        "effective_pane": "",
    }
    bridge_operations = [
        operation for operation in plan.operations
        if operation.operation_id.startswith("codex-telegram.")
    ]
    assert all(operation.kind not in ACTIVATION_OPERATION_KINDS for operation in bridge_operations)
    assert not {
        "codex-telegram.disabled-first",
        "codex-telegram.daemon-reload",
        "codex-telegram.receiver-stop",
        "codex-telegram.receiver-start",
    }.intersection(backend.events)


def test_source_check_observation_is_exact_for_paired_and_closed_for_codex_only(tmp_path):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    installer = PersonaInstaller(REPO_ROOT)

    def source_operation(persona, root):
        plan = installer.plan(manifest, persona, root=root)
        return next(
            operation for operation in plan.operations
            if operation.operation_id == "codex-telegram.source-archive"
        )

    paired = source_operation("recovery", tmp_path / "paired")
    codex_only = source_operation("codex", tmp_path / "codex-only")
    _, paired_evidence = SimulatedHostBackend().execute(
        paired, EXECUTION_CONTEXT_ALL_IN_ONE
    )
    _, codex_only_evidence = SimulatedHostBackend().execute(
        codex_only, EXECUTION_CONTEXT_ALL_IN_ONE
    )
    assert paired_evidence.evidence == {
        "revision": paired.desired["revision"],
        "archive_verified": "true",
        "release_staged": "true",
        "claude_receiver_topology": "runtime-owned",
        "predecessor_claude_receiver_topology": "runtime-owned",
        "tmux_pane": "0.0",
        "effective_pane": "agent-telegram-bot-fallback:0.0",
    }
    assert codex_only_evidence.evidence == {
        "revision": codex_only.desired["revision"],
        "archive_verified": "true",
        "release_staged": "true",
        "claude_receiver_topology": "",
        "predecessor_claude_receiver_topology": "",
        "tmux_pane": "",
        "effective_pane": "",
    }


@pytest.mark.parametrize(
    "required_key",
    (
        "claude_receiver_topology",
        "predecessor_claude_receiver_topology",
        "tmux_pane",
        "effective_pane",
    ),
)
def test_paired_source_check_observation_keys_remain_direct_required(tmp_path, required_key):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "recovery", root=tmp_path)
    source = next(
        operation for operation in plan.operations
        if operation.operation_id == "codex-telegram.source-archive"
    )
    missing = dataclasses.replace(
        source,
        desired={key: value for key, value in source.desired.items() if key != required_key},
    )
    with pytest.raises(KeyError, match=required_key):
        SimulatedHostBackend().execute(missing, EXECUTION_CONTEXT_ALL_IN_ONE)


def test_codex_only_source_check_missing_unrelated_required_key_fails_closed(tmp_path):
    manifest = Manifest.load(INSTANCE, strict_flip_keys=False)
    plan = PersonaInstaller(REPO_ROOT).plan(manifest, "codex", root=tmp_path)
    source = next(
        operation for operation in plan.operations
        if operation.operation_id == "codex-telegram.source-archive"
    )
    missing = dataclasses.replace(
        source,
        desired={key: value for key, value in source.desired.items() if key != "revision"},
    )
    with pytest.raises(KeyError, match="revision"):
        SimulatedHostBackend().execute(missing, EXECUTION_CONTEXT_ALL_IN_ONE)
