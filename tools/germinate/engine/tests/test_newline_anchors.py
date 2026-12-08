"""T-7904: germinate engine id/scope/digest validators refuse a value with a trailing newline (``$`` -> ``\\Z``)."""

from __future__ import annotations

import pytest

from tools.germinate.engine import backend, contract, ids

VALIDATORS = {
    "ids.COMPONENT_ID_RE": (ids.COMPONENT_ID_RE, "harness-manager"),
    "ids.OP_ID_RE": (ids.OP_ID_RE, "op_1-a"),
    "backend._SEAT_SCOPE_RE": (backend._SEAT_SCOPE_RE, "seat-consultant"),
    "contract._DIGEST_RE": (contract._DIGEST_RE, "sha256:" + "0" * 64),
}


@pytest.mark.parametrize("name", sorted(VALIDATORS))
def test_validator_accepts_the_value_and_refuses_it_with_a_trailing_newline(name):
    regex, value = VALIDATORS[name]
    assert regex.match(value)  # non-vacuous: the clean value passes
    assert not regex.match(value + "\n")
