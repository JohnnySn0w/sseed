"""T-7834: every host-substrate name/shape validator anchors with ``\\Z``, never ``$``.

``re.match`` with ``$`` matches before a trailing newline, so ``'consultant\\n'`` passed as a persona, account or group
name; these names reach root-created paths and units (Recovery D15 path)."""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from tools.germinate.components.tests import test_harness_manager_root as TR
from tools.germinate.host_substrate import families as F
from tools.germinate.host_substrate import manifest_merge as MM
from tools.germinate.host_substrate import ports as P

VALID = {
    "MM._NAME_RE": (MM._NAME_RE, "consultant"),
    "MM._MODE_RE": (MM._MODE_RE, "0750"),
    "F._ID_RE": (F._ID_RE, "unit-a.service"),
    "F._SHA_RE": (F._SHA_RE, "0" * 64),
    "F._ACL_RE named": (F._ACL_RE, "user:consultant:r-x"),
    "F._ACL_RE base": (F._ACL_RE, "other::r-x"),
    "F._SUDOERS_BASENAME_RE": (F._SUDOERS_BASENAME_RE, "pantheon-x"),
    "F._SUDO_CMD_RE": (F._SUDO_CMD_RE, "/usr/bin/systemctl restart x"),
    "P._UNIT_RE": (P._UNIT_RE, "a.service"),
    "P._MODE_RE": (P._MODE_RE, "750"),
    "P._INT_RE": (P._INT_RE, "42"),
    "P._SHA_RE": (P._SHA_RE, "0" * 64),
}


@pytest.mark.parametrize("name", sorted(VALID))
def test_validator_accepts_the_value_and_refuses_it_with_a_trailing_newline(name):
    regex, value = VALID[name]
    assert regex.match(value)  # non-vacuous: the clean value passes
    assert not regex.match(value + "\n")


# T-7904: AST scan. Flags re.<match|search|fullmatch|compile|sub|subn|split|findall|finditer> calls whose pattern
# (string/bytes literal incl. f/r/b prefixes and implicit concatenation, `+` of literals, or a module-level name bound
# to such a literal) ends in an unescaped `$` or has an unescaped `$|` / `$)`. A compiled pattern is flagged at its
# `re.compile` site, so a later `.match` on it is covered. Other `tools/` files still carry ~600 such patterns
# (T-7904 follow-up); this scan FAILS for the scope below, which grows as files are fixed.
_REPO = pathlib.Path(__file__).resolve().parents[4]
_RE_FUNCS = {"match", "search", "fullmatch", "compile", "sub", "subn", "split", "findall", "finditer"}
SCOPE = (
    "tools/germinate/host_substrate/",
    "tools/germinate/components/harness_manager_root.py",
    "tools/germinate/engine/backend.py",
    "tools/germinate/engine/contract.py",
    "tools/germinate/engine/ids.py",
    "tools/persona_installer.py",
    "tools/persona_installer_activation.py",
    "tools/persona_installer_claude_config.py",
)
# Reviewed exceptions: exact "file:pattern" -> reason.
_FULLMATCH = "root_launcher.py: pattern is only ever used via .fullmatch (re-read at the use sites), where `$` cannot admit a trailing newline"
ALLOW: dict[str, str] = {
    f"tools/germinate/host_substrate/root_launcher.py:{pat}": _FULLMATCH for pat in (
        "^[a-z][a-z0-9_-]{0,30}$",
        "^/usr/local/lib/pantheon/framework/[0-9a-f]{12,64}$",
        "^sha256:[0-9a-f]{64}$",
        "^[0-9a-f]{12}$",
        "^/[A-Za-z0-9._/-]{1,200}$",
    )
}


def _literal(node, env):
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        v = node.value
        return v.decode("latin-1") if isinstance(v, bytes) else v
    if isinstance(node, ast.JoinedStr):  # f-string: literal parts kept, interpolations become a NUL placeholder
        return "".join(p.value if isinstance(p, ast.Constant) else "\x00" for p in node.values)
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _literal(node.left, env), _literal(node.right, env)
        return a + b if a is not None and b is not None else None
    return None


def _has_unescaped_dollar_anchor(pat):
    for m in re.finditer(r"\$", pat):
        i = m.start()
        bs = 0
        while i - bs - 1 >= 0 and pat[i - bs - 1] == "\\":
            bs += 1
        if bs % 2:
            continue  # escaped `\$`
        if i == len(pat) - 1 or pat[i + 1] in "|)":
            return True
    return False


def dollar_anchor_hits(source):
    """[(lineno, pattern)] of re.* calls in ``source`` whose pattern uses an unescaped terminal `$`."""
    tree = ast.parse(source)
    env: dict[str, str] = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            v = _literal(n.value, env)
            if v is not None:
                env[n.targets[0].id] = v
    hits = []
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and n.args and isinstance(n.func, ast.Attribute) and n.func.attr in _RE_FUNCS
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "re"):
            pat = _literal(n.args[0], env)
            if pat is not None and _has_unescaped_dollar_anchor(pat):
                hits.append((n.lineno, pat))
    return hits


def _scoped_files():
    for entry in SCOPE:
        path = _REPO / entry
        assert path.exists(), f"scope entry {entry} does not exist"
        yield from sorted(path.rglob("*.py")) if path.is_dir() else [path]


@pytest.mark.parametrize("src, expect", [
    ('import re\nre.match(r"^a$", x)', 1),
    ('import re\nre.compile(rb"^a$")', 1),
    ('import re\nre.search(f"^{p}$", x)', 1),
    ('import re\nre.compile(r"^a"\n    r"b$")', 1),  # implicit concatenation spans lines
    ('import re\nre.match(r"^(?:a$|b)", x)', 1),
    ('import re\nP = r"^a$"\nre.match(P, x)', 1),  # module-level name used later
    ('import re\nre.match(r"^a\\Z", x)', 0),
    ('import re\nre.match(r"^a\\$", x)', 0),  # escaped dollar
])
def test_scanner_catches_the_spellings_and_spares_the_fixed_form(src, expect):
    assert len(dollar_anchor_hits(src)) == expect


def test_no_dollar_anchor_is_left_in_the_scoped_files():
    bad = []
    for f in _scoped_files():
        rel = f.relative_to(_REPO).as_posix()
        if "/tests/" in rel:
            continue
        for lineno, pat in dollar_anchor_hits(f.read_text(encoding="utf-8")):
            if f"{rel}:{pat}" not in ALLOW:
                bad.append(f"{rel}:{lineno}: {pat!r}")
    assert not bad, "terminal `$` anchor accepts a trailing newline; use \\Z:\n" + "\n".join(bad)


def test_identities_refuse_a_newline_suffixed_account():
    inst = TR._instance(seat=TR._ident())
    inst["roles"]["role-seat"]["account"] = "seat\n"
    with pytest.raises(MM.IdentityRefused):
        MM.identities(inst)


def test_a_newline_suffixed_persona_is_refused_where_it_names_a_root_created_dir():
    from tools.germinate.components.tests import test_host_substrate_seat_exe_sync_chronicle as X
    inst = X._instance()  # claude seat with persona_installer.chronicle_export: the persona names the seat dir
    [role] = inst["roles"]
    MM.identities(inst)  # non-vacuous: the clean fixture derives
    inst["roles"][role]["persona"] += "\n"
    with pytest.raises(MM.IdentityRefused):
        MM.identities(inst)


def test_identities_refuse_a_newline_suffixed_group():
    inst = TR._instance(seat=TR._ident(groups=["pantheon-shared\n"]))
    with pytest.raises(MM.IdentityRefused):
        MM.identities(inst)
