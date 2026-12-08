"""The shared admission gate tree, as a live backend sees it (T-6808; ORG-080 C1; Recovery D15 co-sign pending).

The coordinator (``planner_sandbox/admission/coordinator.py``) keeps the single claim for an
``(instance, component)`` as a claim file inside the leaf ``<gates_root>/<instance>/<component>/`` (the file
name is the coordinator's alone; test_release_cas pins that no other module names it) and its flock on that
leaf directory. C1 needs every backend and uid to use the SAME ``gates_root``; a per-home root gives each
backend its own claim domain. A shared backend therefore points ``gates_root`` here and never lays anything:

* The tree is laid root-owned at bootstrap: ``<root>/<instance>/`` anchor-owned 0755 and the leaf anchor-owned
  mode 1777 (the coordinator's ``_LEAF_MODE``: any uid may create a claim attempt, only the owner or root may
  unlink one).
* ``verify_leaf`` is the fail-closed pre-flight the engine runs INSTEAD of the lazy ``bootstrap_component``
  (a non-owner mkdir/chmod there would fail anyway, and must never be attempted): ``standing_fs.open_verified_dir``
  (one chain-check implementation) holds every ancestor and the instance directory to the anchor rules and the
  leaf to anchor-owned mode exactly 1777. Anything else is ``PrimitiveUnavailable``.

Residual (named, not hidden): the coordinator then uses plain paths, so the verified chain is not held as fds
through the claim. Every ancestor is anchor-owned and not group/other-writable, so only the anchor can swap one.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from tools.germinate.engine import standing as S
from tools.germinate.engine import standing_fs as SFS
from tools.germinate.engine.run_state import RunStateError, encode_segment
from tools.germinate.planner_sandbox.admission.exceptions import PrimitiveUnavailable

from .ports import GATES_ROOT

#: The leaf mode the coordinator creates (asserted equal to ``coordinator._LEAF_MODE`` by a test).
LEAF_MODE = 0o1777
PRIMITIVE = "coordination-lock"


@dataclass(frozen=True)
class SharedGates:
    """The production defaults ARE the trust root: the walk starts at ``/`` and every ancestor must be uid 0.
    Only tests override ``root``, ``walk_from`` and ``anchor_uid``."""

    root: Path = GATES_ROOT
    walk_from: Path = Path("/")
    anchor_uid: int = 0


def verify_leaf(gates: SharedGates, instance: str, component: str) -> None:
    for name in (instance, component):
        try:
            if encode_segment(name) != name:
                raise PrimitiveUnavailable(PRIMITIVE, f"{name!r} is not a plain gate path segment")
        except RunStateError as exc:
            raise PrimitiveUnavailable(PRIMITIVE, str(exc)) from exc
    cfg = S.StandingConfig(root=gates.root, resolve=lambda *_: None, walk_from=gates.walk_from, anchor_uid=gates.anchor_uid)
    try:
        os.close(SFS.open_verified_dir(cfg, instance, component, leaf_mode=LEAF_MODE))
    except (S.StandingError, OSError) as exc:
        raise PrimitiveUnavailable(
            PRIMITIVE,
            f"the shared gate leaf {gates.root / instance / component} is unreachable, untrusted or not pre-laid "
            f"(bootstrap owes it; the engine never creates it): {exc}",
        ) from exc
