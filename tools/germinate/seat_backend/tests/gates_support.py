"""T-6808: a tmp stand-in for the root-laid shared gate tree, for tests that run the real Engine over a live backend."""

from __future__ import annotations

import os
from pathlib import Path

from tools.germinate.planner_sandbox.admission import coordinator
from tools.germinate.seat_backend.shared_gates import SharedGates


def use_tmp_shared_gates(eng, tmp_path: Path, *, anchor_uid: int | None = None) -> SharedGates:
    """Point ``eng.backend`` at a tmp shared tree (this uid plays the anchor) with every registry component's leaf
    pre-laid, as the root bootstrap would. The leaves are laid by the test, never by the engine."""

    base = tmp_path / "gates-var-lib"
    base.mkdir(exist_ok=True)
    os.chmod(base, 0o755)
    gates = SharedGates(root=base / "gates", walk_from=base, anchor_uid=os.getuid() if anchor_uid is None else anchor_uid)
    gates.root.mkdir(exist_ok=True)
    os.chmod(gates.root, 0o755)
    for component in eng._component_rows(eng._registry()[0]):
        coordinator.bootstrap_component(gates.root, eng.instance, component)
    eng.backend.shared_gates = gates
    return gates
