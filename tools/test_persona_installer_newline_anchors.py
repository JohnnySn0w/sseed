"""T-7904: persona_installer* identifier/mode validators refuse a value with a trailing newline.

``re.match(r"...$", v)`` accepts ``v + "\\n"`` (``$`` matches before a final newline); these names/modes reach
root-run paths, units and chmod calls. Same defect class as T-7834 (host-substrate)."""

from __future__ import annotations

import pytest

from tools import persona_installer as PI
from tools import persona_installer_activation as ACT
from tools import persona_installer_claude_config as CC

VALIDATORS = {
    "PI._CHRONICLE_EXPORT_NAME": (PI._CHRONICLE_EXPORT_NAME, "fleet_usage"),
    "PI._OCTAL_MODE": (PI._OCTAL_MODE, "0750"),
    "ACT._PERSONA_NAME": (ACT._PERSONA_NAME, "consultant"),
    "ACT._TMUX_SESSION_NAME": (ACT._TMUX_SESSION_NAME, "agent-telegram-bot"),
    "CC._ENTRY_RE": (CC._ENTRY_RE, "Bash(ls:*)"),
    "CC._ENV_KEY_RE": (CC._ENV_KEY_RE, "FOO_BAR"),
    "CC._PERSONA_RE": (CC._PERSONA_RE, "consultant"),
    "CC._HOOK_NAME_RE": (CC._HOOK_NAME_RE, "guard.py"),
    "CC._CMD_CHARS_RE": (CC._CMD_CHARS_RE, "python3 {home}/x.py"),
    "CC._CMD_ARG_RE": (CC._CMD_ARG_RE, "--flag=1"),
    "CC._CMD_PATH_RE": (CC._CMD_PATH_RE, "{home}/hooks/x.py"),
}


@pytest.mark.parametrize("name", sorted(VALIDATORS))
def test_validator_accepts_the_value_and_refuses_it_with_a_trailing_newline(name):
    regex, value = VALIDATORS[name]
    assert regex.match(value)  # non-vacuous: the clean value passes
    assert not regex.match(value + "\n")


def test_quarantine_receipt_refuses_a_newline_suffixed_stamp():
    before = {"persona_state_root": "/var/lib/x", "persona": "consultant", "stamp": "20260101-1", "moved": "[]"}
    ACT._quarantine_pairs(before)  # non-vacuous: the clean receipt parses
    with pytest.raises(ACT.OperationFailed):
        ACT._quarantine_pairs({**before, "stamp": "20260101-1\n"})
