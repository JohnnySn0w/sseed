"""Scratch-bus driver for the component Health1 provider integration test."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from tools import mailbox_onboard
from tools import pantheon_config_health_dbus
from tools._organ_lifecycle import CommandResult
from tools.checkout_spec import CheckoutEntry, CheckoutMode, CheckoutSpec
from tools.germinate.components import health1_dbus as health_dbus
from tools.germinate.components import germination_engine_health_exporter as engine_exporter
from tools.germinate.components import health1_observers as observers
from tools.germinate.components.health1_provider import ComponentHealthProvider
from tools.germinate.engine import components
from tools.germinate.engine.backend import ObservationContext
from tools.germinate.host_substrate import families


class FixtureTimedRunner:
    """Read-only deterministic command substrate for the disposable boundary."""

    def run(self, argv, *, timeout: float) -> CommandResult:
        if timeout <= 0:
            raise RuntimeError("fixture received an expired command deadline")
        call = tuple(argv)
        if call[:2] == ("/usr/bin/getent", "passwd") or call[:2] == ("/usr/bin/getent", "shadow"):
            return CommandResult(2, "", "")
        if call[:2] == ("/usr/bin/getent", "group"):
            return CommandResult(2, "", "")
        if call and call[0] in {"/usr/bin/stat", "/usr/bin/getfacl"}:
            return CommandResult(1, "", "No such file or directory")
        if call and call[0] == "/usr/bin/sha256sum":
            return CommandResult(1, "", "No such file or directory")
        if call[:2] == ("/usr/bin/systemctl", "show"):
            return CommandResult(0, "\n", "")
        if call[:3] == ("systemctl", "--user", "is-enabled"):
            return CommandResult(1, "disabled\n", "")
        if call and call[0] == "getfacl":
            return CommandResult(1, "", "No such file or directory")
        return CommandResult(1, "", "fixture has no observation for command")


class PantheonConfigFixtureRunner:
    def __init__(self, checkout: Path, remote: str, target: str) -> None:
        self.checkout, self.remote, self.target = checkout, remote, target

    def run(self, argv, *, timeout: float) -> CommandResult:
        if timeout <= 0:
            raise RuntimeError("fixture received an expired command deadline")
        call = tuple(argv)
        prefix = call[:3] if call[:2] == ("git", "-C") else ("git", "-C", str(self.checkout))
        bound_checkout = Path(os.path.realpath(prefix[2]))
        replies = {
            prefix + ("rev-parse", "--show-toplevel"): CommandResult(0, f"{bound_checkout}\n", ""),
            prefix + ("remote", "get-url", "origin"): CommandResult(0, self.remote + "\n", ""),
            ("git", "ls-remote", "--", self.remote):
                CommandResult(0, f"{self.target}\trefs/heads/main\n", ""),
            prefix + ("rev-parse", "HEAD"): CommandResult(0, self.target + "\n", ""),
            prefix + ("symbolic-ref", "--short", "-q", "HEAD"): CommandResult(0, "main\n", ""),
            prefix + ("status", "--porcelain"): CommandResult(0, "", ""),
            prefix + ("cat-file", "-e", f"{self.target}^{{commit}}"): CommandResult(0, "", ""),
            prefix + ("rev-list", "--count", f"{self.target}..HEAD"): CommandResult(0, "0\n", ""),
            prefix + ("rev-list", "--count", f"HEAD..{self.target}"): CommandResult(0, "0\n", ""),
            prefix + ("config", "--get", "core.hooksPath"): CommandResult(0, ".githooks\n", ""),
        }
        return replies.get(call, CommandResult(1, "", "fixture has no observation for command"))


class FixtureIdentity:
    def user_exists(self, account: str) -> bool:
        return account == "fixture-owner"

    def group_exists(self, group: str) -> bool:
        return group == "fixture-group"

    def user_in_group(self, account: str, group: str) -> tuple[bool, str]:
        ok = account == "fixture-account" and group == "fixture-group"
        return ok, "fixture membership present" if ok else "fixture membership absent"

    def group_members(self, group: str) -> tuple[str, ...]:
        return ("fixture-owner", "fixture-account") if group == "fixture-group" else ()


def _registrations(repo: Path):
    values = components.discover(repo, repo / "registry/systems.yaml")
    return {value.component: value for value in values}


def _host_provider(repo: Path, registration) -> ComponentHealthProvider:
    doc = json.loads(json.dumps(__import__("yaml").safe_load(
        (repo / "tools/germinate/components/host-substrate.manifest.yaml").read_text(encoding="utf-8")
    )))
    manifest = families.load_manifest(doc, repo_root=repo)
    adapter = observers.HostSubstrateObservationAdapter(manifest, FixtureTimedRunner())
    return ComponentHealthProvider(
        "host-substrate",
        repo / "tools/germinate/components/host-substrate.yaml",
        adapter,
        registration.verify,
    )


def _mailbox_provider(config: dict, repo: Path, registration) -> ComponentHealthProvider:
    hub = Path(config["mailbox_hub"])
    ctx = mailbox_onboard.MailboxContext(
        manifest=SimpleNamespace(),
        repo_root=repo,
        mailbox_hub=hub,
        mailbox_group="fixture-group",
        hub_owner="fixture-owner",
        wake_timer_personas=frozenset(),
        wake_timer_secondary_personas=frozenset(),
        service_template=repo / "tools/systemd/pantheon-mailbox-wake@.service",
        timer_template=repo / "tools/systemd/pantheon-mailbox-wake@.timer",
        revision="fixture",
    )
    binding = SimpleNamespace(persona="fixture", account="fixture-account")
    adapter = observers.MailboxObservationAdapter(
        ctx,
        (binding,),
        FixtureTimedRunner(),
        FixtureIdentity(),
        observers.JsonMailboxObservationStateReader(Path(config["mailbox_state"])),
        euid=os.geteuid,
    )
    return ComponentHealthProvider(
        "mailbox", repo / "tools/germinate/components/mailbox.yaml", adapter, registration.verify
    )


def _watch_provider(config: dict, repo: Path, registration) -> ComponentHealthProvider:
    reader = registration.evidence_readers[0]

    def context(_expires_at: float) -> ObservationContext:
        return ObservationContext(
            repo_root=Path(config["watch_repo"]),
            run_state_root=Path(config["watch_run_state"]),
            instance="fixture",
            observed_at="2026-11-13T00:00:00Z",
        )

    adapter = observers.WatchObservationAdapter(reader, context)
    return ComponentHealthProvider(
        "watch", repo / "tools/germinate/components/watch.yaml", adapter, registration.verify
    )


def _pantheon_config_provider(config: dict, repo: Path, registration) -> ComponentHealthProvider:
    checkout = Path(config["pantheon_checkout"])
    remote = "ssh://git@example.invalid/studio/pantheon-config.git"
    target = "a" * 40
    spec = CheckoutSpec({
        "pantheon-config-fixture": CheckoutEntry(
            checkout_id="pantheon-config-fixture",
            logical_repo="pantheon-config",
            remote_ref="manifest",
            target_account="fixture-owner",
            target_path=str(checkout),
            mode=CheckoutMode(tracking="main"),
            update_policy="ff-only",
        )
    })
    return pantheon_config_health_dbus.build_provider(
        repo,
        spec=spec,
        remote_resolver=lambda _logical, _deadline: remote,
        runner=PantheonConfigFixtureRunner(checkout, remote, target),
        verify=registration.verify,
    )


def main() -> None:
    import dbus
    import dbus.bus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    address = str(config["bus_address"])
    if not address.startswith("unix:path=/tmp/"):
        raise SystemExit("refusing non-scratch D-Bus address")
    repo = Path(config["repo_root"])
    registrations = _registrations(repo)
    providers = {
        "host-substrate": _host_provider(repo, registrations["host-substrate"]),
        "mailbox": _mailbox_provider(config, repo, registrations["mailbox"]),
        "pantheon-config": _pantheon_config_provider(config, repo, registrations["pantheon-config"]),
        "watch": _watch_provider(config, repo, registrations["watch"]),
    }
    engine_backend = None
    if "engine_observation" in config:
        class FixtureEngineBackend:
            def observe(self, component, scope, kinds):
                return config["engine_observation"]
        engine_backend = FixtureEngineBackend()

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    connection = dbus.bus.BusConnection(address)
    names = []
    objects = []
    for component, provider in providers.items():
        names.append(dbus.service.BusName(config["bus_names"][component], bus=connection))
        objects.append(health_dbus.ComponentHealth1Object(
            connection,
            object_path=config["object_paths"][component],
            provider=provider,
            monitor_uids=frozenset({int(config["monitor_uid"])}),
        ))
    if engine_backend is not None:
        def verify(_list_doc, _observed, _scope):
            return config["engine_verify"]
        names.append(dbus.service.BusName(config["bus_names"]["germination-engine"], bus=connection))
        objects.append(engine_exporter.object_for_simulated(
            connection, engine_backend, verify,
            monitor_uids=frozenset({int(config["monitor_uid"])}),
        ))
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
