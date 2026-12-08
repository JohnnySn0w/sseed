#!/usr/bin/env python3
"""Read-only ``org.pantheon.Health1`` exporter for pantheon-config.

This module owns no service installation or D-Bus policy.  T-6096 stages the
effect-incapable provider and exact endpoint; T-6646 owns composition/lifecycle
of the future root resources, and Recovery owns the supervised live promotion.
"""

from __future__ import annotations

import argparse
import pwd
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from tools.checkout_spec import CheckoutSpec, load_checkout_spec
from tools.germinate.components import health1_dbus
from tools.germinate.components.health1_observers import (
    PantheonConfigObservationAdapter,
    SubprocessTimedCommandRunner,
    TimedCommandRunner,
)
from tools.germinate.components.health1_provider import ComponentHealthProvider, ObservationDeadline
from tools.germinate.engine import components
from tools.remote_resolve import default_pin_path, load_production_manifest, resolve_remote


COMPONENT_ID = "pantheon-config"
BUS_NAME = "org.pantheon.PantheonConfig1"
OBJECT_PATH = "/org/pantheon/PantheonConfig1/Health"
INTERFACE = health1_dbus.HEALTH_INTERFACE


def _canonical_verify(repo_root: Path):
    registrations = [
        registration
        for registration in components.discover(repo_root, repo_root / "registry/systems.yaml")
        if registration.component == COMPONENT_ID
    ]
    if len(registrations) != 1 or registrations[0].verify is None:
        raise ValueError("pantheon-config canonical verifier is unavailable or ambiguous")
    return registrations[0].verify


RemoteResolver = Callable[[str, ObservationDeadline], str]


def _production_remote_resolver(repo_root: Path, pin_path: Path) -> RemoteResolver:
    manifest = load_production_manifest(repo_root=repo_root, pin_path=pin_path)

    def resolver(logical_repo: str, deadline: ObservationDeadline) -> str:
        def bounded_git(argv, cwd, _timeout):
            return subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=deadline.remaining(),
            )

        return resolve_remote(
            logical_repo,
            manifest=manifest,
            git_runner=bounded_git,
        ).url

    return resolver


def build_provider(
    repo_root: Path,
    pin_path: Path | None = None,
    *,
    spec: CheckoutSpec | None = None,
    remote_resolver: RemoteResolver | None = None,
    runner: TimedCommandRunner | None = None,
    verify=None,
) -> ComponentHealthProvider:
    """Build the production provider without observing until ``Get``/``GetAll``.

    Optional seams are only for same-process/private-bus tests.  Production
    construction authenticates ``repos.yaml`` with the seat's out-of-repo pin.
    """

    root = Path(repo_root).resolve(strict=True)
    checkout_spec = spec or load_checkout_spec(root / "checkouts")
    resolver = remote_resolver or _production_remote_resolver(
        root, Path(pin_path) if pin_path is not None else default_pin_path()
    )
    adapter = PantheonConfigObservationAdapter(
        checkout_spec,
        runner or SubprocessTimedCommandRunner(),
        resolver,
    )
    return ComponentHealthProvider(
        COMPONENT_ID,
        root / "tools/germinate/components/pantheon-config.yaml",
        adapter,
        verify or _canonical_verify(root),
    )


def monitor_uid(account: str, *, lookup=pwd.getpwnam) -> int:
    if not isinstance(account, str) or not account:
        raise ValueError("monitor account must be a non-empty name")
    try:
        uid = int(lookup(account).pw_uid)
    except (KeyError, OSError, TypeError, ValueError):
        raise ValueError(f"monitor account {account!r} not found") from None
    if uid <= 0:
        raise ValueError("monitor account must resolve to a non-root uid")
    return uid


def serve(provider: ComponentHealthProvider, *, monitor_uids: frozenset[int]) -> None:
    if not health1_dbus.DBUS_AVAILABLE:
        raise RuntimeError("dbus-python is required for the pantheon-config Health1 exporter")
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    connection = dbus.SystemBus()
    bus_name = dbus.service.BusName(BUS_NAME, bus=connection, do_not_queue=True)
    health_object = health1_dbus.ComponentHealth1Object(
        connection,
        object_path=OBJECT_PATH,
        provider=provider,
        monitor_uids=monitor_uids,
    )
    keepalive = (bus_name, health_object)
    if not all(keepalive):  # pragma: no cover - defensive; constructors either return or raise
        raise RuntimeError("failed to retain Health1 bus resources")
    GLib.MainLoop().run()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pantheon-config read-only Health1 exporter")
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--pin-path", type=Path, default=None)
    parser.add_argument("--monitor-account", required=True)
    args = parser.parse_args(argv)

    provider = build_provider(args.repo_root, pin_path=args.pin_path)
    uid = monitor_uid(args.monitor_account)
    serve(provider, monitor_uids=frozenset({uid}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
