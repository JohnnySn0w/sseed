"""Identifier grammars shared by the contract loader, the operation model and the grant keys (T-5949).

A leaf module: stdlib ``re`` only, no ``tools`` imports. ``grants.py`` must reach these two
patterns without importing the contract loader or the operation model (their import closure
pulls the whole installer), so the patterns live here and ``contract.py`` / ``operation.py``
re-export them under their old private names. ``test_grants.py`` pins identity and measures
the grants import closure.
"""

from __future__ import annotations

import re

#: A component id (the contract loader's grammar).
COMPONENT_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")
#: An operation id (the WAL's op_id alphabet).
OP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
