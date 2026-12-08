"""T-6804: registry-cell tests assert the OPEN-TICKET PROPERTY, never a literal ticket id.

`ticket.py resolve T-X --successor T-Y` re-cites registry cells from T-X to T-Y, so a test
pinning "T-X" goes red on main. The property is the validator's own rule: the cited ticket
exists and is not (only) in tickets/done/.
"""

from __future__ import annotations

from pathlib import Path

from tools.germinate.registry.schema import TICKET_RE
from tools.germinate.registry.validate import TICKETS_REL


def assert_open_ticket(repo_root: Path, cited: object) -> str:
    """Assert `cited` is a schema ticket id whose ticket file exists and is not done; return it."""
    assert isinstance(cited, str) and TICKET_RE.match(cited), f"not a ticket id: {cited!r}"
    hits = sorted((repo_root / TICKETS_REL).glob(f"*/{cited}.md"))
    assert hits, f"{cited} has no ticket file under {TICKETS_REL}/"
    assert not all(h.parent.name == "done" for h in hits), f"{cited} is done, so it cannot own an open gap"
    return cited
