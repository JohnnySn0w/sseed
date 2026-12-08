"""T-6886: a disposable acceptance stand-in must never take the controller-owned
codex app-server route, even when the account home carries an ENABLED route.

Run: python3 -m unittest tools.test_codex_adapter_stand_in_route
"""

from __future__ import annotations

import ast
import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import persona_bringup
from tools.harness_adapter.codex import CodexHarnessAdapter
from tools.harness_adapter.types import HarnessLaunchConfig, TmuxTarget

_REPO = Path(__file__).resolve().parents[1]
_ROUTE_REL = Path(".config/pantheon/codex-appserver-route.json")
_BOUND_BIN = "/usr/bin/codex"
_SEAT = "consultant"  # harness/codex/appserver_seats.json: account "codex", cwd /home/codex


def make_enabled_route_home(root: Path) -> Path:
    """A fixture account home named for the bound seat's account, ENABLED route."""
    home = root / "codex"
    route = home / _ROUTE_REL
    route.parent.mkdir(parents=True)
    route.write_text(json.dumps({
        "enabled": True, "seat": _SEAT,
        "state_dir": "~/.local/state/pantheon/codex-appserver",
        "socket": str(home / "run" / "as.sock"),
    }), encoding="utf-8")
    return home


@contextlib.contextmanager
def enabled_route_home_patch(root: Path):
    """Reproduce the codex-seat condition on any seat: build_adapter sees a home
    with an ENABLED route (the real account home is untouched)."""
    home = make_enabled_route_home(root)
    real = persona_bringup.build_adapter

    def wrapper(binding, *, harness_home, **kw):
        return real(binding, harness_home=home, **kw)

    with mock.patch.object(persona_bringup, "build_adapter", wrapper):
        yield home


_TARGET = TmuxTarget(session="s", window="w", pane="p")


def _adapter(home: Path, exe: str, **kw) -> CodexHarnessAdapter:
    launch = HarnessLaunchConfig(
        harness="codex", profile="t", executable=Path(exe), model="other-model",
        mode="interactive", meter="subscription", quota_source="none",
        native={}, sources=(),
    )
    return CodexHarnessAdapter("role", codex_home=home, launch=launch, **kw)


class StandInRouteOptOutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = make_enabled_route_home(Path(self._tmp.name))

    def test_default_with_stand_in_binary_raises_on_enabled_route(self) -> None:
        a = _adapter(self.home, "/tmp/stand-in-codex.sh")
        with self.assertRaisesRegex(ValueError, "codex_bin"):
            a.build_interactive_launch(_TARGET, cwd=Path("/home/codex"))

    def test_opt_out_ignores_enabled_route(self) -> None:
        a = _adapter(self.home, "/tmp/stand-in-codex.sh", controller_route=False)
        spec = a.build_interactive_launch(_TARGET, cwd=Path("/home/codex"))
        self.assertEqual(spec.argv[0], "/tmp/stand-in-codex.sh")

    def test_real_cli_default_still_consults_route(self) -> None:
        # Bound binary passes codex_bin and cwd, so the route is read and fails
        # on the NEXT key (model) -- proves the route is still consulted.
        a = _adapter(self.home, _BOUND_BIN)
        with self.assertRaisesRegex(ValueError, "model"):
            a.build_interactive_launch(_TARGET, cwd=Path("/home/codex"))

    def test_build_adapter_flag_threads_to_codex_adapter(self) -> None:
        binding = mock.Mock(selected_harness="codex", role="role", mailbox=None,
                            launch=None, persona="p")
        off = persona_bringup.build_adapter(binding, harness_home=self.home,
                                            disposable_stand_in=True)
        on = persona_bringup.build_adapter(binding, harness_home=self.home)
        self.assertFalse(off._controller_route)
        self.assertTrue(on._controller_route)

    def test_context_flag_defaults_off(self) -> None:
        from tools import runtime_controller as rc
        self.assertFalse(rc.TmuxRuntimeContext().disposable_stand_in)

    def test_real_tree_has_only_the_allowlisted_opt_out_occurrences(self) -> None:
        found = []
        for p in sorted((_REPO / "tools").rglob("*.py")):
            rel = p.relative_to(_REPO).as_posix()
            if rel.startswith("tools/bringup_acceptance/") or p.name.startswith("test_"):
                continue
            found.extend(scan_opt_out_sources(p.read_text(encoding="utf-8"), rel))
        self.assertEqual(sorted(found), sorted(_ALLOWED_OCCURRENCES))


class OptOutGuardBitesTests(unittest.TestCase):
    """The checker must flag each synthetic bypass (the guard is not decorative)."""

    def _flags(self, src: str, rel: str = "tools/some_prod.py") -> list:
        return scan_opt_out_sources(src, rel)

    def test_replace_on_context_is_flagged(self) -> None:
        src = "import dataclasses\ndef f(context):\n    return dataclasses.replace(context, disposable_stand_in=True)\n"
        self.assertTrue(self._flags(src, "tools/runtime_controller.py"))

    def test_direct_adapter_route_off_is_flagged(self) -> None:
        src = "def f(home):\n    return CodexHarnessAdapter('r', codex_home=home, controller_route=False)\n"
        self.assertTrue(self._flags(src, "tools/handmove/codex_state.py"))

    def test_context_with_computed_args_and_flag_is_flagged(self) -> None:
        src = "ctx = TmuxRuntimeContext(socket=f(x), disposable_stand_in=True)\n"
        self.assertTrue(self._flags(src))

    def test_kwargs_dict_with_the_key_is_flagged(self) -> None:
        src = "kw = {'disposable_stand_in': True}\nbuild_adapter(b, harness_home=h, **kw)\n"
        self.assertTrue(self._flags(src))

    def test_non_literal_value_is_flagged_and_literal_default_is_not(self) -> None:
        self.assertTrue(self._flags("build_adapter(b, disposable_stand_in=flag)\n"))
        self.assertEqual(self._flags("build_adapter(b, disposable_stand_in=False)\n"), [])
        self.assertEqual(self._flags("CodexHarnessAdapter('r', controller_route=True)\n"), [])


_ALLOWED_OCCURRENCES = [
    ("tools/persona_bringup.py", "disposable_stand_in", "binding, harness_home=harness_home, disposable_stand_in=True,"),
    ("tools/runtime_controller.py", "disposable_stand_in", "target, harness_home=target.account_home, disposable_stand_in=True,"),
    ("tools/harness_adapter/integration.py", "controller_route", "controller_route=not disposable_stand_in,"),
]


def scan_opt_out_sources(src: str, rel: str) -> list:
    """AST scan of one non-acceptance source file. Returns (rel, name, stripped
    line) for every use of the stand-in opt-out that is not the safe literal
    default: a ``disposable_stand_in`` keyword other than literal False, a
    ``controller_route`` keyword other than literal True, or ANY string constant
    equal to either name (dict keys for **kwargs, setattr/getattr)."""
    tree = ast.parse(src)
    lines = src.splitlines()
    safe = {"disposable_stand_in": False, "controller_route": True}
    hits = []
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.keyword) and node.arg in safe:
            name = node.arg
            if isinstance(node.value, ast.Constant) and node.value.value is safe[name] \
                    and isinstance(node.value.value, bool):
                continue
            lineno = node.value.lineno
        elif isinstance(node, ast.Constant) and node.value in safe and isinstance(node.value, str):
            name = node.value
            lineno = node.lineno
        if name:
            hits.append((rel, name, lines[lineno - 1].strip()))
    return hits

if __name__ == "__main__":
    unittest.main()
