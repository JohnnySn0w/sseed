"""T-6645 cross-process component Health1 provider boundary on a private bus."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

import yaml

import tools._host_control_testbus as testbus
from tools.germinate.components import health1_dbus as D
from tools.germinate.components import health1_provider as H

REPO = Path(__file__).resolve().parent.parent
ENGINE_INVARIANT_IDS = tuple(
    item["id"] for item in yaml.safe_load(
        (REPO / "tools" / "germinate" / "components" / "germination-engine.invariants.yaml").read_text(encoding="utf-8")
    )["invariants"]
)
DBUS_DAEMON = shutil.which("dbus-daemon")
BUS_NAMES = {
    "host-substrate": "org.pantheon.HealthFixture.HostSubstrate",
    "mailbox": "org.pantheon.HealthFixture.Mailbox",
    "pantheon-config": "org.pantheon.PantheonConfig1",
    "watch": "org.pantheon.HealthFixture.Watch",
    "germination-engine": "org.pantheon.GerminationEngine1",
}
OBJECT_PATHS = {
    "host-substrate": "/org/pantheon/HealthFixture/HostSubstrate",
    "mailbox": "/org/pantheon/HealthFixture/Mailbox",
    "pantheon-config": "/org/pantheon/PantheonConfig1/Health",
    "watch": "/org/pantheon/HealthFixture/Watch",
    "germination-engine": "/org/pantheon/GerminationEngine1/Health",
}
BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC
 "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path={socket}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*"/>
    <allow own="*"/>
    <allow receive_sender="*"/>
  </policy>
</busconfig>
"""

requires_private_bus = unittest.skipUnless(
    D.DBUS_AVAILABLE and DBUS_DAEMON,
    "private-bus integration needs dbus-python and dbus-daemon",
)


def _git(repo: Path, *args: str, env=None) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _watch_repo(root: Path) -> Path:
    source = REPO / "tools" / "germinate" / "components" / "tests" / "fixtures" / "watch"
    repo = root / "watch-repo"
    (repo / "tools" / "systemd").mkdir(parents=True)
    for path in (source / "systemd").iterdir():
        shutil.copy(path, repo / "tools" / "systemd" / path.name)
    (repo / "knowledge" / "watch").mkdir(parents=True)
    shutil.copy(source / "topics.md", repo / "knowledge" / "watch" / "topics.md")
    shutil.copytree(source / "reports", repo / "knowledge" / "watch" / "reports")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    env = dict(os.environ, GIT_AUTHOR_NAME="agent-specialist", GIT_AUTHOR_EMAIL="research@localhost",
               GIT_COMMITTER_NAME="agent-specialist", GIT_COMMITTER_EMAIL="research@localhost")
    _git(repo, "commit", "-qm", "research fixture", env=env)
    return repo


@requires_private_bus
class ComponentHealthPrivateBusTests(unittest.TestCase):
    def test_private_bus_getall_runs_real_provider_chain_for_all_five_components(self) -> None:
        import dbus
        import dbus.bus

        parity_payload = {
            "ContractRevision": "pantheon-health/v1",
            "Status": "ready",
            "Subcomponents": {"fixture": "ready"},
            "Reasons": {"fixture": "ok"},
            "Revisions": {"fixture": "fixture-ref"},
            "InvariantListRef": "fixture-ref",
        }

        class RecordingCore:
            def __init__(self):
                self.calls = []

            def GetAll(self, interface_name, sender=None):
                self.calls.append((interface_name, sender))
                return parity_payload

        core = RecordingCore()
        wrapper = object.__new__(D.ComponentHealth1Object)
        wrapper._core = core
        marshalled = wrapper.GetAll(D.HEALTH_INTERFACE, sender="fixture")
        self.assertEqual(core.calls, [(D.HEALTH_INTERFACE, "fixture")])
        self.assertEqual(
            {str(key): value for key, value in marshalled.items()},
            parity_payload,
        )

        handle = testbus.spawn_daemon("t6645-", BUS_CONFIG)
        self.addCleanup(testbus.stop_daemon, handle)
        work = Path(handle.bus_dir) / "work"
        work.mkdir()
        mailbox_hub = work / "mailbox"
        for sub in ("cur", "new", "tmp"):
            (mailbox_hub / "fixture" / sub).mkdir(parents=True, exist_ok=True)
        state = work / "mailbox-state.json"
        state.write_text(json.dumps({"schema": 1, "installed": [], "managed_wake": [], "attestation": None}), encoding="utf-8")
        watch_repo = _watch_repo(work)
        pantheon_checkout = work / "pantheon-config"
        hooks = pantheon_checkout / ".githooks"
        hooks.mkdir(parents=True)
        for name in ("pre-commit", "commit-msg", "pre-push"):
            hook = hooks / name
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            hook.chmod(0o755)
        shutil.copy(REPO / "instance.yaml", pantheon_checkout / "instance.yaml")
        run_state = work / "run-state"
        run_state.mkdir()
        config = work / "driver.json"
        config.write_text(json.dumps({
            "bus_address": handle.bus_address,
            "monitor_uid": os.getuid(),
            "repo_root": str(REPO),
            "mailbox_hub": str(mailbox_hub),
            "mailbox_state": str(state),
            "watch_repo": str(watch_repo),
            "watch_run_state": str(run_state),
            "pantheon_checkout": str(pantheon_checkout),
            "bus_names": BUS_NAMES,
            "object_paths": OBJECT_PATHS,
            "engine_observation": {"germination-engine": {"simulated": True}},
            "engine_verify": {"results": [
                {"id": iid, "status": "pass", "detail": "simulated"}
                for iid in ENGINE_INVARIANT_IDS
            ], "state": "ready"},
        }), encoding="utf-8")
        log_path = work / "driver.log"
        log = log_path.open("w", encoding="utf-8")
        self.addCleanup(log.close)
        driver = subprocess.Popen(
            [sys.executable, "-m", "tools.test_germinate_component_health_dbus_driver", str(config)],
            cwd=REPO, stdout=log, stderr=log, preexec_fn=testbus.pdeathsig_preexec_fn(),
        )
        handle.register_driver(driver.pid)

        def stop_driver():
            if driver.poll() is None:
                driver.terminate()
                try:
                    driver.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    driver.kill()
                    driver.wait(timeout=10)

        self.addCleanup(stop_driver)
        connection = dbus.bus.BusConnection(handle.bus_address)
        deadline = time.monotonic() + 30
        while not all(connection.name_has_owner(name) for name in BUS_NAMES.values()):
            if driver.poll() is not None or time.monotonic() > deadline:
                log.flush()
                self.fail(log_path.read_text(encoding="utf-8")[-4000:])
            time.sleep(0.05)
        for component in BUS_NAMES:
            with self.subTest(component=component):
                payload = connection.call_blocking(
                    BUS_NAMES[component], OBJECT_PATHS[component], D.PROPERTIES_INTERFACE,
                    "GetAll", "s", (D.HEALTH_INTERFACE,), timeout=20,
                )
                self.assertEqual(tuple(payload), H.HEALTH1_PROPERTIES)
                body = yaml.safe_load((REPO / "tools" / "germinate" / "components" / f"{component}.yaml").read_text())
                self.assertEqual(str(payload["InvariantListRef"]), body["component"]["legs"]["verify"]["invariant_list_ref"])
                self.assertIn(str(payload["Status"]), {"ready", "degraded", "unhealthy"})
                if component == "germination-engine":
                    # A complete verify tuple (every id in the CURRENT list) is accepted by the provider;
                    # an incomplete one is published closed-unhealthy, which the loose set above would hide.
                    self.assertEqual(str(payload["Status"]), "ready")
                if component == "watch":
                    expected = {f"W{number}-{suffix}" for number, suffix in (
                        (1, "templates-present"),
                        (2, "landed-run-fresh"),
                        (3, "landed-by-pipeline-account"),
                        (4, "topics-parse"),
                        (5, "latest-day-no-fail"),
                        (6, "reports-byte-sequence-clean"),
                    )}
                    self.assertEqual({str(key) for key in payload["Subcomponents"]}, expected)
                    self.assertNotIn("evaluation", payload["Subcomponents"])
                if component == "pantheon-config":
                    self.assertEqual(str(payload["Status"]), "degraded")
                    self.assertEqual(
                        str(payload["Subcomponents"]["PC-6-attestations-current"]),
                        "degraded",
                    )
                    self.assertNotIn("evaluation", payload["Subcomponents"])
                status = connection.call_blocking(
                    BUS_NAMES[component], OBJECT_PATHS[component], D.PROPERTIES_INTERFACE,
                    "Get", "ss", (D.HEALTH_INTERFACE, "Status"), timeout=20,
                )
                self.assertIn(str(status), {"ready", "degraded", "unhealthy"})


if __name__ == "__main__":
    unittest.main()
