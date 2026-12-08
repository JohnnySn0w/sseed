"""T-5421: the capped, repo-scoped pantheon-config VPS runner bundle."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "vps_ci_runner_bundle.py"
SERVICE = ROOT / "tools" / "systemd" / "system" / "pantheon-config-vps-runner.service"
SLICE = ROOT / "tools" / "systemd" / "system" / "pantheon-config-vps-runner.slice"
CANARY = ROOT / ".github" / "workflows" / "vps-runner-canary.yml"
INSTANCE = ROOT / "instance.yaml"
RUNBOOK = ROOT / "sop" / "standard" / "vps-ci-runner-cutover.md"

EXACT_SURFACE = {
    "/opt/actions-runner-pantheon-config-vps",
    "/usr/local/lib/pantheon-ci/vps_ci_runner_bundle.py",
    "/etc/systemd/system/pantheon-config-vps-runner.service",
    "/etc/systemd/system/pantheon-config-vps-runner.slice",
    "/var/lib/pantheon-ci-runner/install-receipt.json",
}
RUNSVC = "/opt/actions-runner-pantheon-config-vps/runsvc.sh"
PRESTART = (
    "/usr/bin/python3 -I /usr/local/lib/pantheon-ci/vps_ci_runner_bundle.py "
    "pre-start --from-systemd"
)
GC_STEP = "Keep the workspace repo packed"
GC_RUN = "git -c gc.auto=6700 -c gc.autoPackLimit=50 -c gc.autoDetach=false gc --auto --quiet"


def _load_tool():
    assert TOOL.is_file(), f"missing implementation: {TOOL}"
    name = "vps_ci_runner_bundle_under_test"
    spec = importlib.util.spec_from_file_location(name, TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _unit(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _one(section: dict[str, list[str]], key: str) -> str:
    assert section.get(key) is not None, f"missing {key}"
    assert len(section[key]) == 1, f"expected one {key}, got {section[key]}"
    return section[key][0]


def _assert_service_contract(text: str) -> None:
    sections = _unit(text)
    unit = sections["Unit"]
    service = sections["Service"]
    assert _one(service, "User") == "ci-runner"
    assert _one(service, "Group") == "ci-runner"
    assert _one(service, "WorkingDirectory") == "/opt/actions-runner-pantheon-config-vps"
    assert _one(service, "ExecStartPre") == PRESTART
    assert _one(service, "ExecStart") == RUNSVC
    assert _one(service, "Slice") == "pantheon-config-vps-runner.slice"
    assert _one(unit, "StartLimitIntervalSec") == "3600"
    assert _one(unit, "StartLimitBurst") == "30"
    assert _one(service, "Restart") == "on-failure"
    assert _one(service, "RestartSec") == "5"
    assert _one(service, "RestartSteps") == "5"
    assert _one(service, "RestartMaxDelaySec") == "120"
    lowered = text.casefold()
    for forbidden in ("/run.sh", "/svc.sh", "systemctl --user", "loginctl enable-linger"):
        assert forbidden not in lowered


def _assert_resource_contract(service_text: str, slice_text: str) -> None:
    service = _unit(service_text)["Service"]
    resource_slice = _unit(slice_text)["Slice"]
    expected_service = {"Nice": "10", "IOSchedulingClass": "idle"}
    expected_slice = {
        "CPUQuota": "150%",
        "MemoryMax": "2G",
        "CPUWeight": "10",
        "IOWeight": "10",
    }
    for key, value in expected_service.items():
        assert _one(service, key) == value
    for key, value in expected_slice.items():
        assert _one(resource_slice, key) == value


def _tree_snapshot(root: Path) -> tuple[tuple[str, str, bytes], ...]:
    out = []
    if not root.exists() and not root.is_symlink():
        return ()
    for path in sorted(root.rglob("*"), key=lambda p: str(p)):
        rel = str(path.relative_to(root))
        if path.is_symlink():
            out.append((rel, "link", os.readlink(path).encode()))
        elif path.is_file():
            out.append((rel, "file", path.read_bytes()))
        else:
            out.append((rel, "dir", b""))
    return tuple(out)


def _archive(path: Path, *, unsafe_name: str | None = None) -> str:
    source = path.parent / f"{path.name}-source"
    source.mkdir()
    for name, body in {
        "config.sh": "#!/bin/sh\nexit 0\n",
        "runsvc.sh": "#!/bin/sh\nexit 0\n",
        "bin/Runner.Listener": "fixture\n",
    }.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        target.chmod(0o755 if name.endswith(".sh") else 0o644)
    with tarfile.open(path, "w:gz") as tf:
        for item in sorted(source.rglob("*")):
            tf.add(item, arcname=str(item.relative_to(source)), recursive=False)
        if unsafe_name is not None:
            info = tarfile.TarInfo(unsafe_name)
            payload = b"escape"
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_token(path: Path, value: str = "SENSITIVE_SENTINEL_VALUE") -> None:
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)


def _execute_deps(module, archive: Path, calls: list[dict], *, fail_config: bool = False):
    def download(_url: str, destination: Path) -> None:
        shutil.copyfile(archive, destination)

    def run(argv, *, env=None, cwd=None):
        record = {"argv": tuple(str(v) for v in argv), "env": dict(env or {}), "cwd": str(cwd or "")}
        calls.append(record)
        if "config.sh" in " ".join(record["argv"]):
            output = "configuration failed SENSITIVE_SENTINEL_VALUE" if fail_config else "configured"
            return module.CommandResult(1 if fail_config else 0, output)
        return module.CommandResult(0, "")

    return module.ExecuteDependencies(
        account=lambda _name: module.AccountRecord(uid=os.getuid(), gid=os.getgid()),
        download=download,
        run=run,
        chown_tree=lambda _path, _uid, _gid: None,
        free_bytes=lambda _path: 20 * 1024**3,
    )


def _cleanup_deps(module, state, *, processes=(), free=20 * 1024**3, lock_ok=True, pid=None, invocation="inv-1"):
    @contextlib.contextmanager
    def lock(_path):
        if not lock_ok:
            raise module.BundleError("cleanup lock is held")
        yield

    return module.CleanupDependencies(
        service_state=lambda: state,
        processes=lambda: tuple(processes),
        free_bytes=lambda _path: free,
        lock=lock,
        current_pid=lambda: os.getpid() if pid is None else pid,
        invocation_id=lambda: invocation,
    )


def _assert_canary(doc: dict) -> None:
    assert set(doc["on"]) == {"workflow_dispatch"}
    jobs = doc["jobs"]
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    labels = [str(v).casefold() for v in job["runs-on"]]
    assert "self-hosted" in labels
    assert "linux" in labels
    assert "x64" in labels
    assert "vps" in labels
    assert not {"hvnode", "light", "heavy"} & set(labels)
    assert 0 < int(job["timeout-minutes"]) <= 60
    steps = job["steps"]
    checkout = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout) == 1
    assert steps[checkout[0] + 1] == {"name": GC_STEP, "run": GC_RUN}
    body = "\n".join(str(step.get("run", "")) for step in steps)
    assert "pantheon-config-vps" in body
    assert "pantheon-config-vps-runner.slice" in body
    assert "/proc/self/cgroup" in body
    assert "vps_ci_runner_bundle.py verify-runtime" in body
    assert "vps_ci_runner_bundle.py measure" in body
    assert "python3 -m pytest -q" in body
    assert "vps-runner-measurement.json" in body
    lowered = body.casefold()
    for forbidden in ("cargo", "rustc", "pytest -n", "echo-prismatic", "actions_runner_input_token"):
        assert forbidden not in lowered


def test_service_invokes_runsvc_as_ci_runner_in_bounded_slice() -> None:
    assert SERVICE.is_file(), f"missing system service: {SERVICE}"
    text = SERVICE.read_text(encoding="utf-8")
    _assert_service_contract(text)

    mutations = (
        ("User=ci-runner", "User=root"),
        ("Group=ci-runner", "Group=root"),
        (f"ExecStart={RUNSVC}", "ExecStart=/opt/actions-runner-pantheon-config-vps/run.sh"),
        ("Slice=pantheon-config-vps-runner.slice", "Slice=system.slice"),
        (f"ExecStart={RUNSVC}", f"ExecStart={RUNSVC}\nExecStart={RUNSVC}"),
    )
    for old, new in mutations:
        with pytest.raises((AssertionError, KeyError)):
            _assert_service_contract(text.replace(old, new, 1))


def test_service_has_cpu_memory_and_idle_io_caps() -> None:
    assert SERVICE.is_file(), f"missing system service: {SERVICE}"
    assert SLICE.is_file(), f"missing system slice: {SLICE}"
    service_text = SERVICE.read_text(encoding="utf-8")
    slice_text = SLICE.read_text(encoding="utf-8")
    _assert_resource_contract(service_text, slice_text)

    for old, new, which in (
        ("Nice=10", "Nice=0", "service"),
        ("IOSchedulingClass=idle", "IOSchedulingClass=best-effort", "service"),
        ("CPUQuota=150%", "CPUQuota=250%", "slice"),
        ("MemoryMax=2G", "MemoryMax=4G", "slice"),
        ("CPUWeight=10", "CPUWeight=100", "slice"),
        ("IOWeight=10", "IOWeight=100", "slice"),
    ):
        mutated_service = service_text.replace(old, new, 1) if which == "service" else service_text
        mutated_slice = slice_text.replace(old, new, 1) if which == "slice" else slice_text
        with pytest.raises(AssertionError):
            _assert_resource_contract(mutated_service, mutated_slice)


def test_dark_listener_is_canary_only_until_separate_promotion() -> None:
    module = _load_tool()
    assert module.REPOSITORY_URL == "https://github.com/example-org/pantheon-config"
    assert module.RUNNER_NAME == "pantheon-config-vps"
    assert module.WORK_DIR == "_work"
    assert tuple(module.CUSTOM_LABELS) == ("vps",)
    command = module.registration_command(Path("/runner"), module.CUSTOM_LABELS)
    assert command.count("/runner/config.sh") == 1
    assert command[command.index("--url") + 1] == module.REPOSITORY_URL
    assert command[command.index("--name") + 1] == module.RUNNER_NAME
    assert command[command.index("--work") + 1] == module.WORK_DIR
    assert command[command.index("--labels") + 1] == "vps"
    assert "--replace" not in command
    assert "--ephemeral" not in command
    assert all("echo" not in value.casefold() for value in command)
    with pytest.raises(module.BundleError):
        module.registration_command(Path("/runner"), ("hvnode", "light", "vps"))

    canary_labels = {"self-hosted", "linux", "x64", *module.CUSTOM_LABELS}
    for ordinary in (
        {"self-hosted", "linux", "x64", "hvnode"},
        {"self-hosted", "linux", "x64", "light"},
    ):
        assert not ordinary <= canary_labels

    service = SERVICE.read_text(encoding="utf-8").casefold()
    assert "promot" not in service
    assert "hvnode" not in service
    assert "light" not in service


def test_cli_plan_is_non_mutating_and_names_exact_install_surface(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_tool()
    before = _tree_snapshot(tmp_path)
    real_subprocess_run = subprocess.run

    def forbidden(*_args, **_kwargs):
        raise AssertionError("plan crossed a mutation/network/subprocess boundary")

    monkeypatch.setattr(module.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(module.subprocess, "run", forbidden)
    monkeypatch.chdir(tmp_path)
    rc = module.main(
        ["plan", "--runner-version", "2.0.0", "--runner-sha256", "0" * 64]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["install_surface"]) == EXACT_SURFACE
    assert payload["runner_version"] == "2.0.0"
    assert payload["runner_sha256"] == "0" * 64
    assert "latest" not in json.dumps(payload).casefold()
    assert _tree_snapshot(tmp_path) == before

    proc = real_subprocess_run(
        [sys.executable, str(TOOL), "plan", "--runner-version", "2.0.0", "--runner-sha256", "0" * 64],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert set(json.loads(proc.stdout)["install_surface"]) == EXACT_SURFACE
    assert _tree_snapshot(tmp_path) == before


def test_execute_refuses_without_token_file_version_and_sha256(tmp_path: Path, monkeypatch, capsys) -> None:
    module = _load_tool()

    for args in (
        ["execute"],
        ["execute", "--runner-version", "2.0.0"],
        ["execute", "--runner-sha256", "0" * 64],
    ):
        with pytest.raises(SystemExit) as exc:
            module.main(args)
        assert exc.value.code == 2

    guarded = tmp_path / "guarded-token"
    _write_token(guarded)
    assert module.main([
        "execute", "--runner-version", "2.0.0", "--runner-sha256", "0" * 64,
        "--token-file", str(guarded), "--live-root", str(tmp_path),
    ]) != 0
    assert guarded.exists(), "literal live-root refusal happens before token consumption"
    assert "live-root" in capsys.readouterr().err

    root_guarded = tmp_path / "root-guarded-token"
    _write_token(root_guarded)
    monkeypatch.setattr(module.os, "geteuid", lambda: 12345)
    assert module.main([
        "execute", "--runner-version", "2.0.0", "--runner-sha256", "0" * 64,
        "--token-file", str(root_guarded), "--live-root", "/",
    ]) != 0
    assert root_guarded.exists(), "root refusal happens before token consumption"
    assert "requires root" in capsys.readouterr().err

    archive = tmp_path / "runner.tar.gz"
    digest = _archive(archive)
    calls: list[dict] = []
    deps = _execute_deps(module, archive, calls)
    layout = module.Layout.for_root(tmp_path / "root-ok")
    token = tmp_path / "token-ok"
    sentinel = "SENSITIVE_SENTINEL_VALUE"
    _write_token(token, sentinel)
    receipt = module.execute_bundle("2.0.0", digest, token, layout, deps)
    assert not token.exists()
    assert layout.runner_root.is_dir()
    assert layout.helper.is_file()
    assert layout.service.is_file()
    assert layout.slice.is_file()
    assert layout.receipt.is_file()
    registration = [call for call in calls if "config.sh" in " ".join(call["argv"])]
    assert len(registration) == 1
    assert sentinel not in " ".join(registration[0]["argv"])
    assert registration[0]["env"]["ACTIONS_RUNNER_INPUT_TOKEN"] == sentinel
    assert set(registration[0]["env"]) == {
        "ACTIONS_RUNNER_INPUT_TOKEN", "HOME", "USER", "LOGNAME", "PATH", "LANG",
    }
    systemctl_argv = [call["argv"] for call in calls if call["argv"] and call["argv"][0] == "/bin/systemctl"]
    assert sum(argv[1:] == ("daemon-reload",) for argv in systemctl_argv) == 1
    assert all("enable" not in argv and "start" not in argv for argv in systemctl_argv)
    durable = layout.receipt.read_text(encoding="utf-8")
    assert sentinel not in durable
    assert sentinel not in json.dumps(receipt)

    wrong_mode = tmp_path / "wrong-mode"
    _write_token(wrong_mode)
    wrong_mode.chmod(0o640)
    with pytest.raises(module.BundleError):
        module.validate_token_file(wrong_mode)
    assert wrong_mode.exists()

    target = tmp_path / "target"
    _write_token(target)
    link = tmp_path / "token-link"
    link.symlink_to(target)
    with pytest.raises(module.BundleError):
        module.validate_token_file(link)
    assert link.is_symlink() and target.exists()

    empty = tmp_path / "empty"
    _write_token(empty, "")
    with pytest.raises(module.BundleError):
        module.validate_token_file(empty)
    assert empty.exists()

    for index, refused in enumerate((wrong_mode, link, empty)):
        with pytest.raises(module.BundleError):
            module.execute_bundle(
                "2.0.0", digest, refused,
                module.Layout.for_root(tmp_path / f"refused-token-{index}"), deps,
            )
        assert refused.exists() or refused.is_symlink()

    for version, sha in (("latest", digest), ("2.0", digest), ("2.0.0", "not-a-sha")):
        untouched = tmp_path / f"untouched-{version.replace('/', '_')}"
        _write_token(untouched)
        with pytest.raises(module.BundleError):
            module.execute_bundle(version, sha, untouched, module.Layout.for_root(tmp_path / f"bad-{len(version)}"), deps)
        assert untouched.exists()

    bad_checksum_token = tmp_path / "checksum-token"
    _write_token(bad_checksum_token)
    with pytest.raises(module.BundleError):
        module.execute_bundle(
            "2.0.0", "f" * 64, bad_checksum_token,
            module.Layout.for_root(tmp_path / "bad-checksum"), deps,
        )
    assert not bad_checksum_token.exists(), "validated token was consumed before later archive failure"

    unsafe = tmp_path / "unsafe.tar.gz"
    unsafe_digest = _archive(unsafe, unsafe_name="../escape")
    unsafe_token = tmp_path / "unsafe-token"
    _write_token(unsafe_token)
    with pytest.raises(module.BundleError):
        module.execute_bundle(
            "2.0.0", unsafe_digest, unsafe_token,
            module.Layout.for_root(tmp_path / "bad-archive"), _execute_deps(module, unsafe, []),
        )
    assert not unsafe_token.exists()
    assert not (tmp_path / "escape").exists()

    failure_token = tmp_path / "failure-token"
    _write_token(failure_token)
    with pytest.raises(module.BundleError) as exc:
        module.execute_bundle(
            "2.0.0", digest, failure_token,
            module.Layout.for_root(tmp_path / "config-failure"),
            _execute_deps(module, archive, [], fail_config=True),
        )
    assert not failure_token.exists()
    assert sentinel not in str(exc.value)

    swap_token = tmp_path / "swap-token"
    _write_token(swap_token)
    swapped_original = tmp_path / "consumed-original"
    swap_calls: list[dict] = []
    swap_deps = _execute_deps(module, archive, swap_calls)
    original_run = swap_deps.run

    def swapping_run(argv, *, env=None, cwd=None):
        if "config.sh" in " ".join(str(v) for v in argv):
            swap_token.rename(swapped_original)
            _write_token(swap_token, "REPLACEMENT_MUST_SURVIVE")
        return original_run(argv, env=env, cwd=cwd)

    swap_deps = module.ExecuteDependencies(
        account=swap_deps.account,
        download=swap_deps.download,
        run=swapping_run,
        chown_tree=swap_deps.chown_tree,
        free_bytes=swap_deps.free_bytes,
    )
    module.execute_bundle(
        "2.0.0", digest, swap_token,
        module.Layout.for_root(tmp_path / "swapped"), swap_deps,
    )
    assert swap_token.read_text(encoding="utf-8").strip() == "REPLACEMENT_MUST_SURVIVE"
    assert swapped_original.exists()


def test_execute_rolls_back_the_entire_install_surface_on_registration_failure(tmp_path: Path) -> None:
    module = _load_tool()
    archive = tmp_path / "runner.tar.gz"
    digest = _archive(archive)
    calls: list[dict] = []
    deps = _execute_deps(module, archive, calls, fail_config=True)
    layout = module.Layout.for_root(tmp_path / "rollback-root")
    token = tmp_path / "rollback-token"
    _write_token(token)

    with pytest.raises(module.BundleError):
        module.execute_bundle("2.0.0", digest, token, layout, deps)

    assert not token.exists()
    for path in (layout.runner_root, layout.helper, layout.service, layout.slice, layout.receipt):
        assert not path.exists() and not path.is_symlink(), path
    reloads = [
        call for call in calls
        if call["argv"] == ("/bin/systemctl", "daemon-reload")
    ]
    assert len(reloads) == 2, "publish and rollback each refresh systemd's unit view"


def test_runtime_verifier_checks_effective_values_not_just_unit_source(monkeypatch, capsys) -> None:
    module = _load_tool()
    service = "\n".join((
        "ActiveState=active",
        "User=ci-runner",
        "Group=ci-runner",
        "Slice=pantheon-config-vps-runner.slice",
        "Nice=10",
        "IOSchedulingClass=idle",
    ))
    resource_slice = "\n".join((
        "CPUQuotaPerSecUSec=1.500000s",
        "MemoryMax=2147483648",
        "CPUWeight=10",
        "IOWeight=10",
    ))

    def run(argv, *, env=None, cwd=None):
        assert argv[:2] == ("/bin/systemctl", "show")
        output = resource_slice if argv[2].endswith(".slice") else service
        return module.CommandResult(0, output)

    observed = module.verify_runtime(run)
    assert observed["service"]["ActiveState"] == "active"
    assert observed["slice"]["MemoryMax"] == str(2 * 1024**3)
    monkeypatch.setattr(module, "_run", run)
    assert module.main(["verify-runtime"]) == 0
    assert json.loads(capsys.readouterr().out) == observed

    def weakened(argv, *, env=None, cwd=None):
        result = run(argv, env=env, cwd=cwd)
        return module.CommandResult(result.returncode, result.output.replace("MemoryMax=2147483648", "MemoryMax=4294967296"))

    with pytest.raises(module.BundleError, match="effective resource boundary"):
        module.verify_runtime(weakened)


def test_measure_records_real_host_impact_and_propagates_command_status(tmp_path: Path) -> None:
    module = _load_tool()
    success_path = tmp_path / "success.json"
    success = module.measure_command(
        (sys.executable, "-c", "import time; time.sleep(0.03)"),
        success_path,
        sample_interval=0.01,
    )
    assert success["schema_version"] == 1
    assert success["returncode"] == 0
    assert success["elapsed_seconds"] >= 0
    assert success["sample_count"] >= 2
    assert success["impact"]["minimum_mem_available_bytes"] > 0
    assert success["impact"]["maximum_load1"] >= 0
    assert json.loads(success_path.read_text(encoding="utf-8")) == success

    failure_path = tmp_path / "failure.json"
    failure = module.measure_command(
        (sys.executable, "-c", "raise SystemExit(7)"),
        failure_path,
        sample_interval=0.01,
    )
    assert failure["returncode"] == 7
    assert json.loads(failure_path.read_text(encoding="utf-8"))["returncode"] == 7

    cli_path = tmp_path / "cli.json"
    assert module.main([
        "measure", "--output", str(cli_path), "--",
        sys.executable, "-c", "raise SystemExit(9)",
    ]) == 9
    assert json.loads(cli_path.read_text(encoding="utf-8"))["returncode"] == 9


def test_measure_terminates_the_child_if_host_sampling_fails(tmp_path: Path, monkeypatch) -> None:
    module = _load_tool()

    class Child:
        returncode = None
        terminated = False
        waited = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            assert timeout == 5
            self.waited = True
            self.returncode = -15
            return self.returncode

    child = Child()
    sample_calls = 0

    def sample():
        nonlocal sample_calls
        sample_calls += 1
        if sample_calls == 1:
            return {
                "load1": 0.0,
                "mem_available_bytes": 1,
                "swap_free_bytes": 1,
                "pressure": {"cpu": {}, "memory": {}, "io": {}},
            }
        raise module.BundleError("sample failed")

    monkeypatch.setattr(module.subprocess, "Popen", lambda _command: child)
    monkeypatch.setattr(module, "_host_sample", sample)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    with pytest.raises(module.BundleError, match="sample failed"):
        module.measure_command(("fixture",), tmp_path / "receipt.json", sample_interval=0.01)
    assert child.terminated and child.waited
    assert not (tmp_path / "receipt.json").exists()


def test_cleanup_refuses_while_runner_service_is_active(tmp_path: Path) -> None:
    module = _load_tool()
    layout = module.Layout.for_root(tmp_path / "root")
    workspace = layout.runner_root / "_work" / "pantheon-config"
    actions = layout.runner_root / "_work" / "_actions"
    tool_cache = layout.runner_root / "_work" / "_tool"
    temp = layout.runner_root / "_work" / "_temp"
    diag = layout.runner_root / "_diag"
    for directory in (workspace, actions, tool_cache, temp, diag):
        directory.mkdir(parents=True, exist_ok=True)
    (workspace / "pantheon-config").mkdir()
    (workspace / "pantheon-config" / "stale").write_text("remove", encoding="utf-8")
    (workspace / "pytest-basetemp").mkdir()
    (temp / "stale").write_text("remove", encoding="utf-8")
    (actions / "keep").write_text("actions", encoding="utf-8")
    (tool_cache / "keep").write_text("tool", encoding="utf-8")
    old_diag = diag / "Runner_old.log"
    old_diag.write_text("old", encoding="utf-8")
    os.utime(old_diag, (time.time() - 8 * 86400, time.time() - 8 * 86400))
    (diag / "Runner_fresh.log").write_text("fresh", encoding="utf-8")

    active = module.ServiceState("active", "running", 111, 0)
    before = _tree_snapshot(layout.runner_root)
    with pytest.raises(module.BundleError):
        module.cleanup_runner(layout, False, _cleanup_deps(module, active))
    assert _tree_snapshot(layout.runner_root) == before

    activating = module.ServiceState("activating", "start-pre", 0, os.getpid())
    with pytest.raises(module.BundleError):
        module.cleanup_runner(layout, False, _cleanup_deps(module, activating))
    assert _tree_snapshot(layout.runner_root) == before

    for deps in (
        _cleanup_deps(module, module.ServiceState("activating", "start", 0, os.getpid())),
        _cleanup_deps(module, module.ServiceState("activating", "start-pre", 1, os.getpid())),
        _cleanup_deps(module, module.ServiceState("activating", "start-pre", 0, os.getpid() + 1)),
        _cleanup_deps(module, activating, invocation=""),
        _cleanup_deps(module, activating, processes=(module.ProcessRecord(22, "Runner.Listener", RUNSVC),)),
        _cleanup_deps(module, activating, processes=(module.ProcessRecord(23, "Runner.Worker", RUNSVC),)),
        _cleanup_deps(module, activating, processes=(module.ProcessRecord(24, f"/bin/bash {RUNSVC}", "/bin/bash"),)),
        _cleanup_deps(
            module, activating,
            processes=(module.ProcessRecord(25, "python3 unrelated.py", str(layout.runner_root / "bin" / "helper")),),
        ),
        _cleanup_deps(module, activating, lock_ok=False),
    ):
        with pytest.raises(module.BundleError):
            module.cleanup_runner(layout, True, deps)
        assert _tree_snapshot(layout.runner_root) == before

    module.cleanup_runner(layout, True, _cleanup_deps(module, activating))
    assert list(workspace.iterdir()) == []
    assert list(temp.iterdir()) == []
    assert (actions / "keep").read_text(encoding="utf-8") == "actions"
    assert (tool_cache / "keep").read_text(encoding="utf-8") == "tool"
    assert not old_diag.exists()
    assert (diag / "Runner_fresh.log").exists()
    module.cleanup_runner(layout, True, _cleanup_deps(module, activating))

    (workspace / "again").write_text("remove", encoding="utf-8")
    with pytest.raises(module.BundleError):
        module.cleanup_runner(
            layout, True,
            _cleanup_deps(module, activating, free=15 * 1024**3 - 1),
        )
    assert not (workspace / "again").exists(), "headroom is checked after safe cleanup"

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep", encoding="utf-8")
    workspace.rmdir()
    workspace.symlink_to(outside, target_is_directory=True)
    symlink_before = _tree_snapshot(layout.runner_root)
    with pytest.raises(module.BundleError):
        module.cleanup_runner(layout, True, _cleanup_deps(module, activating))
    assert _tree_snapshot(layout.runner_root) == symlink_before
    assert (outside / "precious").read_text(encoding="utf-8") == "keep"


def test_canary_targets_only_the_pre_promotion_vps_lane() -> None:
    assert CANARY.is_file(), f"missing canary workflow: {CANARY}"
    text = CANARY.read_text(encoding="utf-8")
    doc = yaml.load(text, Loader=yaml.BaseLoader)
    _assert_canary(doc)

    missing_vps = yaml.safe_load(yaml.safe_dump(doc))
    job = next(iter(missing_vps["jobs"].values()))
    job["runs-on"].remove("vps")
    with pytest.raises(AssertionError):
        _assert_canary(missing_vps)

    both_lanes = yaml.safe_load(yaml.safe_dump(doc))
    job = next(iter(both_lanes["jobs"].values()))
    job["runs-on"].append("light")
    with pytest.raises(AssertionError):
        _assert_canary(both_lanes)


def test_runbook_promotes_only_after_canary_and_has_label_rollback() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    measured = text.index("vps-runner-measurement.json")
    promote = text.index("gh api -X", measured)
    promote_end = text.index("```", promote)
    promotion_command = text[promote:promote_end]
    assert "-X PUT" in promotion_command
    assert "actions/runners/${runner_id}/labels" in promotion_command
    assert "Accept: application/vnd.github+json" in promotion_command
    assert "X-GitHub-Api-Version: 2022-11-28" in promotion_command
    assert "labels[]=vps" in promotion_command
    assert "labels[]=hvnode" in promotion_command
    assert "labels[]=light" in promotion_command
    assert "-X POST" not in promotion_command

    rollback = text.index("Rollback promotion", promote_end)
    assert "-X DELETE" in text[rollback:]
    assert "/labels/hvnode" in text[rollback:]
    assert "/labels/light" in text[rollback:]


def test_instance_manifest_does_not_claim_preexisting_runner() -> None:
    doc = yaml.safe_load(INSTANCE.read_text(encoding="utf-8"))
    runner = doc["host_services"]["ci-runner"]
    assert runner["account"] == "ci-runner"
    assert runner["state"] == "reserved-pending-registration"
    rendered = json.dumps(runner, sort_keys=True).casefold()
    for stale in ("actions-runner 2.", "installed", "running", "execute on this box"):
        assert stale not in rendered

    stale = dict(runner)
    stale["what"] = "self-hosted actions-runner 2.335.1 installed and running"
    with pytest.raises(AssertionError):
        lowered = json.dumps(stale).casefold()
        assert "actions-runner 2." not in lowered
        assert "installed" not in lowered
        assert "running" not in lowered
