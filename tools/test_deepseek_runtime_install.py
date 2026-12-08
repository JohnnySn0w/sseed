"""Adversarial contract for the inert T-6221 Hermes runtime installer."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from tools import deepseek_runtime_install as r


HERMES_COMMIT = "d923a5eb487a17c0a68801bba9ef0f56c81040a8"
HERMES_ARCHIVE = "616649f8ac7e3bb186999d000d77511e733b3930bd2b5921be4a85673320ef8b"
SOURCE_COMMIT = "a" * 40


def _manifest(bundle: Path) -> Path:
    repo = Path(__file__).resolve().parents[1]
    excluded = ["CLAUDE.md", "AGENTS.md", "HER" + "MES.md"]
    payloads = {
        "python": b"\x7fELF\x02\x01fixture-python",
        "hermes": r.HERMES_LAUNCHER,
        "runtime-file:app/hermes": b"from hermes_cli.main import main\nmain()\n",
        "runtime-file:lib/python3.14/site-packages/dependency.py": b"PINNED = True\n",
        "lock": b"dependency==1.0 --hash=sha256:" + b"c" * 64 + b"\n",
        "provenance": json.dumps({
            "hermes_version": "v0.22.2", "hermes_commit": HERMES_COMMIT,
            "hermes_archive_sha256": HERMES_ARCHIVE,
            "python_runtime": r.PYTHON_RUNTIME,
            "offline": True,
        }, sort_keys=True).encode() + b"\n",
        "source-marker": json.dumps({"commit": SOURCE_COMMIT, "sparse": True,
                                     "excluded": excluded}, sort_keys=True).encode() + b"\n",
        "source-file:tools/runtime.py": b"VALUE = 1\n",
        "source-file:tools/seat_secret_set.py": (repo / "tools/seat_secret_set.py").read_bytes(),
        "overlay": (repo / "harness/hermes/config.defaults.yaml").read_bytes(),
        "skills-index": b'{"skills":["pantheon/example/SKILL.md"]}\n',
        "skill-file:pantheon/example/SKILL.md": b"---\nname: example\ndescription: fixture\n---\n",
        "neutral-bootstrap": (repo / "harness/hermes/neutral-bootstrap.md").read_bytes(),
        "secret-helper": (
            "#!/bin/sh\nexec /opt/pantheon/hermes-agent/v0.22.2/bin/python3 "
            f"/opt/pantheon/deepseek-seat/source/{SOURCE_COMMIT}/tools/seat_secret_set.py \"$@\"\n"
        ).encode(),
    }
    skills_digest = r.skills_tree_digest([
        ("pantheon/example/SKILL.md",
         hashlib.sha256(payloads["skill-file:pantheon/example/SKILL.md"]).hexdigest(),
         "0444"),
    ])
    targets = {
        "python": "/opt/pantheon/hermes-agent/v0.22.2/bin/python3",
        "hermes": "/opt/pantheon/hermes-agent/v0.22.2/bin/hermes",
        "runtime-file:app/hermes": "/opt/pantheon/hermes-agent/v0.22.2/app/hermes",
        "runtime-file:lib/python3.14/site-packages/dependency.py": "/opt/pantheon/hermes-agent/v0.22.2/lib/python3.14/site-packages/dependency.py",
        "lock": "/opt/pantheon/hermes-agent/v0.22.2/requirements.lock",
        "provenance": "/opt/pantheon/hermes-agent/v0.22.2/PROVENANCE.json",
        "source-marker": f"/opt/pantheon/deepseek-seat/source/{SOURCE_COMMIT}/.pantheon-sparse-source.json",
        "source-file:tools/runtime.py": f"/opt/pantheon/deepseek-seat/source/{SOURCE_COMMIT}/tools/runtime.py",
        "source-file:tools/seat_secret_set.py": f"/opt/pantheon/deepseek-seat/source/{SOURCE_COMMIT}/tools/seat_secret_set.py",
        "overlay": "/etc/hermes/config.yaml",
        "skills-index": f"/opt/pantheon/hermes-skills/{skills_digest}/INDEX.json",
        "skill-file:pantheon/example/SKILL.md": f"/opt/pantheon/hermes-skills/{skills_digest}/pantheon/example/SKILL.md",
        "neutral-bootstrap": "/opt/pantheon/deepseek-seat/bootstrap/orientation.md",
        "secret-helper": "/usr/local/sbin/seat-secret-set",
    }
    executable = {"python", "hermes", "secret-helper"}
    entries = []
    for role, raw in payloads.items():
        source = f"payload/{len(entries):03d}"
        path = bundle / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o755)
        path.write_bytes(raw)
        path.chmod(0o444)
        entries.append({
            "role": role,
            "source": source,
            "target": targets[role],
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mode": "0555" if role in executable else "0444",
        })
    doc = {
        "schema": r.MANIFEST_SCHEMA,
        "hermes_version": "v0.22.2",
        "hermes_commit": HERMES_COMMIT,
        "hermes_archive_sha256": HERMES_ARCHIVE,
        "python_runtime": r.PYTHON_RUNTIME,
        "source_commit": SOURCE_COMMIT,
        "skills_digest": skills_digest,
        "files": entries,
    }
    path = bundle / "manifest.json"
    path.write_text(json.dumps(doc, sort_keys=True), encoding="ascii")
    path.chmod(0o444)
    return path


def _installer(tmp_path: Path) -> tuple[r.RuntimeInstaller, Path, Path]:
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir()
    bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    return r.RuntimeInstaller(root, bundle, manifest), root, manifest


def _tree(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(root)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
        for p in root.rglob("*") if p.is_file()
    }


def test_total_capacity_admits_measured_closure_and_refuses_one_byte_over_ceiling_before_write(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    measured_closure = 754_171_885
    expected_ceiling = 805_306_368
    assert r._MAX_TOTAL == expected_ceiling
    assert r._enforce_total_capacity(0, measured_closure) == measured_closure
    assert r._enforce_total_capacity(0, expected_ceiling) == expected_ceiling
    with pytest.raises(r.InstallError, match="total oversize"):
        r._enforce_total_capacity(expected_ceiling, 1)

    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    files = json.loads(manifest.read_text())["files"]
    fixture_total = sum((bundle / entry["source"]).stat().st_size for entry in files)
    monkeypatch.setattr(r, "_MAX_TOTAL", fixture_total - 1)
    with pytest.raises(r.InstallError, match="total oversize"):
        r.RuntimeInstaller(root, bundle, manifest)
    assert _tree(root) == {}


def test_per_file_cap_remains_192_mib_and_refuses_independently(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert r._MAX_FILE == 192 * 1024 * 1024
    monkeypatch.setattr(r, "_MAX_FILE", 3)
    monkeypatch.setattr(r, "_MAX_TOTAL", 1024 * 1024)
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    with pytest.raises(r.InstallError, match="python oversize"):
        r.RuntimeInstaller(root, bundle, manifest)
    assert _tree(root) == {}


def test_duplicate_and_digest_guards_remain_fail_closed(tmp_path: Path):
    duplicate_root = tmp_path / "duplicate-root"
    duplicate_bundle = tmp_path / "duplicate-bundle"
    duplicate_root.mkdir(); duplicate_bundle.mkdir()
    duplicate_root.chmod(0o755); duplicate_bundle.chmod(0o755)
    duplicate_manifest = _manifest(duplicate_bundle)
    duplicate_doc = json.loads(duplicate_manifest.read_text())
    duplicate_doc["files"][1]["source"] = duplicate_doc["files"][0]["source"]
    duplicate_manifest.chmod(0o644)
    duplicate_manifest.write_text(json.dumps(duplicate_doc, sort_keys=True), encoding="ascii")
    duplicate_manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="manifest duplicate"):
        r.RuntimeInstaller(duplicate_root, duplicate_bundle, duplicate_manifest)
    assert _tree(duplicate_root) == {}

    digest_root = tmp_path / "digest-root"
    digest_bundle = tmp_path / "digest-bundle"
    digest_root.mkdir(); digest_bundle.mkdir()
    digest_root.chmod(0o755); digest_bundle.chmod(0o755)
    digest_manifest = _manifest(digest_bundle)
    digest_doc = json.loads(digest_manifest.read_text())
    digest_doc["files"][0]["sha256"] = "0" * 64
    digest_manifest.chmod(0o644)
    digest_manifest.write_text(json.dumps(digest_doc, sort_keys=True), encoding="ascii")
    digest_manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="bundle digest mismatch"):
        r.RuntimeInstaller(digest_root, digest_bundle, digest_manifest)
    assert _tree(digest_root) == {}


def test_missing_empty_and_wrong_pin_refuse_before_write(tmp_path: Path):
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    for manifest in (bundle / "missing.json", bundle / "empty.json"):
        if manifest.name == "empty.json":
            manifest.write_bytes(b"")
        with pytest.raises(r.InstallError):
            r.RuntimeInstaller(root, bundle, manifest)
        assert list(root.iterdir()) == []
    bundle2 = tmp_path / "bundle2"; bundle2.mkdir()
    bundle2.chmod(0o755)
    manifest = _manifest(bundle2)
    doc = json.loads(manifest.read_text())
    doc["hermes_commit"] = "0" * 40
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc))
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="pin"):
        r.RuntimeInstaller(root, bundle2, manifest)
    assert list(root.iterdir()) == []


def test_install_is_digest_receipted_read_only_and_repeated_fire_is_noop(tmp_path: Path):
    installer, root, _ = _installer(tmp_path)
    old = os.umask(0o077)
    try:
        first = installer.install()
        before = _tree(root)
        second = installer.install()
    finally:
        os.umask(old)
    assert first.manifest_sha256 == second.manifest_sha256
    assert second.changed is False
    assert _tree(root) == before
    for name, (_raw, mode) in before.items():
        assert mode in ({0o400} if name == r.RECEIPT_PATH else {0o444, 0o555})
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o755
               for path in root.rglob("*") if path.is_dir())
    receipt = json.loads((root / r.RECEIPT_PATH).read_text())
    assert receipt["schema"] == r.RECEIPT_SCHEMA
    assert receipt["manifest_sha256"] == first.manifest_sha256
    assert receipt["source_commit"] == SOURCE_COMMIT
    assert receipt["python_runtime"] == r.PYTHON_RUNTIME
    assert receipt["files"]


def test_foreign_target_receipt_drift_and_source_symlink_refuse(tmp_path: Path):
    installer, root, manifest = _installer(tmp_path)
    foreign = root / "etc/hermes/config.yaml"
    foreign.parent.mkdir(parents=True)
    (root / "etc").chmod(0o755)
    foreign.parent.chmod(0o755)
    foreign.write_text("foreign")
    with pytest.raises(r.InstallError, match="foreign"):
        installer.install()
    assert foreign.read_text() == "foreign"

    foreign.unlink(); foreign.parent.rmdir(); (root / "etc").rmdir()
    installer.install()
    installed = root / "opt/pantheon/hermes-agent/v0.22.2/requirements.lock"
    os.chmod(installed, 0o644)
    with pytest.raises(r.InstallError, match="drift"):
        installer.install()

    other_root = tmp_path / "other-root"; other_root.mkdir(); other_root.chmod(0o755)
    bundle = manifest.parent
    source_name = next(entry["source"] for entry in json.loads(manifest.read_text())["files"]
                       if entry["role"] == "source-file:tools/runtime.py")
    source = bundle / source_name
    source.unlink(); source.symlink_to(bundle / "payload/lock")
    with pytest.raises(r.InstallError, match="source"):
        r.RuntimeInstaller(other_root, bundle, manifest)


def test_stale_receipt_and_role_suffix_retarget_refuse(tmp_path: Path):
    installer, root, manifest = _installer(tmp_path)
    installer.install()
    receipt = root / r.RECEIPT_PATH
    value = json.loads(receipt.read_text())
    value["manifest_sha256"] = "0" * 64
    receipt.chmod(0o600); receipt.write_text(json.dumps(value)); receipt.chmod(0o400)
    with pytest.raises(r.InstallError, match="manifest drift"):
        installer.install()

    root2 = tmp_path / "root2"; root2.mkdir(); root2.chmod(0o755)
    bundle2 = tmp_path / "bundle2"; bundle2.mkdir(); bundle2.chmod(0o755)
    manifest2 = _manifest(bundle2)
    doc = json.loads(manifest2.read_text())
    entry = next(item for item in doc["files"] if item["role"].startswith("runtime-file:"))
    entry["target"] = "/opt/pantheon/hermes-agent/v0.22.2/lib/retargeted.py"
    manifest2.chmod(0o644); manifest2.write_text(json.dumps(doc)); manifest2.chmod(0o444)
    with pytest.raises(r.InstallError, match="role target"):
        r.RuntimeInstaller(root2, bundle2, manifest2)


@pytest.mark.parametrize("field", ["source_commit", "skills_digest", "python_runtime"])
def test_receipt_provenance_drift_refuses_repeated_install(tmp_path: Path, field: str):
    installer, root, _ = _installer(tmp_path)
    installer.install()
    receipt = root / r.RECEIPT_PATH
    value = json.loads(receipt.read_text())
    value[field] = {} if field == "python_runtime" else "0" * len(value[field])
    receipt.chmod(0o600)
    receipt.write_text(json.dumps(value), encoding="ascii")
    receipt.chmod(0o400)
    with pytest.raises(r.InstallError, match="provenance drift"):
        installer.install()


def test_intermediate_symlink_and_nonregular_target_refuse(tmp_path: Path):
    installer, root, _ = _installer(tmp_path)
    outside = tmp_path / "outside"; outside.mkdir()
    (root / "opt").symlink_to(outside, target_is_directory=True)
    with pytest.raises(r.InstallError, match="parent"):
        installer.install()
    assert list(outside.iterdir()) == []

    (root / "opt").unlink()
    target = root / "etc/hermes/config.yaml"
    target.parent.mkdir(parents=True)
    os.mkfifo(target)
    with pytest.raises(r.InstallError):
        installer.install()


def test_partial_install_and_remove_failures_restore_byte_exact_tree(tmp_path: Path):
    installer, root, _ = _installer(tmp_path)
    before = _tree(root)
    with pytest.raises(r.InstallError, match="rolled back"):
        installer.install(fail_after_write=4)
    assert _tree(root) == before

    installer.install()
    installed = _tree(root)
    with pytest.raises(r.InstallError, match="remove transaction"):
        installer.remove(fail_after_remove=3)
    assert _tree(root) == installed
    assert installer.remove() is True
    assert installer.remove() is False
    assert list(root.iterdir()) == []


def test_manifest_forbids_project_context_trigger_and_unexpected_roles(tmp_path: Path):
    root = tmp_path / "root"; root.mkdir()
    bundle = tmp_path / "bundle"; bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    doc = json.loads(manifest.read_text())
    trigger = "HER" + "MES.md"
    doc["files"][5]["target"] = f"/opt/pantheon/deepseek-seat/source/{SOURCE_COMMIT}/{trigger}"
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc))
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="forbidden"):
        r.RuntimeInstaller(root, bundle, manifest)

    bundle2 = tmp_path / "bundle2"; bundle2.mkdir()
    bundle2.chmod(0o755)
    manifest = _manifest(bundle2)
    doc = json.loads(manifest.read_text())
    doc["files"][0]["role"] = "extra"
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc))
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="roles"):
        r.RuntimeInstaller(root, bundle2, manifest)


def test_live_root_and_flagless_cli_refuse(monkeypatch, capsys):
    assert r.main([]) == 64
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert r.main(["install", "--target-root", "/", "--bundle", "/missing",
                   "--manifest", "/missing", "--allow-live-root"]) == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("role", [
    "python",
    "runtime-file:lib/python3.14/site-packages/dependency.py",
    "source-file:tools/runtime.py",
    "skill-file:pantheon/example/SKILL.md",
])
def test_payload_byte_flip_refused_by_per_file_digest(tmp_path: Path, role: str):
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    source_name = next(entry["source"] for entry in json.loads(manifest.read_text())["files"]
                       if entry["role"] == role)
    payload = bundle / source_name
    raw = bytearray(payload.read_bytes())
    raw[-1] ^= 0x01
    payload.chmod(0o644)
    payload.write_bytes(bytes(raw))
    payload.chmod(0o444)
    with pytest.raises(r.InstallError, match="digest"):
        r.RuntimeInstaller(root, bundle, manifest)
    assert list(root.iterdir()) == []
    assert _tree(root) == {}


def test_tampered_manifest_archive_sha_refused_root_untouched(tmp_path: Path):
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    doc = json.loads(manifest.read_text())
    flipped = "0" if doc["hermes_archive_sha256"][0] != "0" else "1"
    doc["hermes_archive_sha256"] = flipped + doc["hermes_archive_sha256"][1:]
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc, sort_keys=True), encoding="ascii")
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="pin"):
        r.RuntimeInstaller(root, bundle, manifest)
    assert list(root.iterdir()) == []
    assert _tree(root) == {}


@pytest.mark.parametrize("field", [
    "distribution",
    "release",
    "release_commit",
    "version",
    "target",
    "flavor",
    "archive",
    "archive_url",
    "archive_sha256",
    "minimum_glibc",
])
def test_python_runtime_provenance_is_exact_and_receipted(tmp_path: Path, field: str):
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    doc = json.loads(manifest.read_text())
    doc["python_runtime"][field] = "wrong"
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc, sort_keys=True), encoding="ascii")
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="interpreter pin"):
        r.RuntimeInstaller(root, bundle, manifest)
    assert _tree(root) == {}


def test_legacy_python_312_manifest_and_absolute_launcher_refuse(tmp_path: Path):
    root = tmp_path / "root"
    bundle = tmp_path / "bundle"
    root.mkdir(); bundle.mkdir()
    root.chmod(0o755); bundle.chmod(0o755)
    manifest = _manifest(bundle)
    doc = json.loads(manifest.read_text())
    doc["python_runtime"]["version"] = "3.12.3"
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc, sort_keys=True), encoding="ascii")
    manifest.chmod(0o444)
    with pytest.raises(r.InstallError, match="interpreter pin"):
        r.RuntimeInstaller(root, bundle, manifest)

    bundle2 = tmp_path / "bundle2"
    bundle2.mkdir(); bundle2.chmod(0o755)
    manifest2 = _manifest(bundle2)
    doc2 = json.loads(manifest2.read_text())
    entry = next(item for item in doc2["files"] if item["role"] == "hermes")
    payload = bundle2 / entry["source"]
    payload.chmod(0o644)
    bad = b"#!/opt/pantheon/hermes-agent/v0.22.2/bin/python3\n"
    payload.write_bytes(bad)
    payload.chmod(0o444)
    entry["sha256"] = hashlib.sha256(bad).hexdigest()
    manifest2.chmod(0o644)
    manifest2.write_text(json.dumps(doc2, sort_keys=True), encoding="ascii")
    manifest2.chmod(0o444)
    with pytest.raises(r.InstallError, match="entrypoint"):
        r.RuntimeInstaller(root, bundle2, manifest2)
