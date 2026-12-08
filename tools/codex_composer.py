"""tools/codex_composer.py - is a codex composer empty, holding a draft, or unreadable? (T-5806)

Stdlib-only and import-side-effect-free. Lives apart from submit_verify.py on purpose:
that file is byte-pinned to the vendored Codex Telegram bridge copy under
harness/codex/codex_telegram/, which is a sha256-pinned release source (no edits).

Input is a `tmux capture-pane -p -e` capture: codex draws its placeholder in SGR dim, so
only an escaped capture can tell a placeholder from typed text.

KNOWN LIMIT (accepted, Recovery D15): a screen with no footer whose draft is an empty first
row plus a single footer-shaped line (`word \u00b7 ~/path`) reads EMPTY, hiding that one
line. codex 0.147 always draws the footer under the composer. A codex release that drops
the footer reopens this; the starvation alarm will not catch it, because the result is
EMPTY, not UNKNOWN.
"""
from __future__ import annotations

import re

#: codex's composer glyph (U+203A); a stdlib copy of submit_verify.CODEX_COMPOSER_GLYPH.
CODEX_COMPOSER_GLYPH = "\u203a"
#: the composer region ends at a rule (codex draws no bottom border) or a box corner;
#: a copy of submit_verify._COMPOSER_BORDER.
_COMPOSER_BORDER = re.compile(r"(\u2500){20,}|\u2570")

#: T-5806: codex composer states. EMPTY only on positive evidence (dim placeholder or
#: blank); DRAFT when normal-intensity text sits in the composer; UNKNOWN otherwise.
COMPOSER_EMPTY = "empty"
COMPOSER_DRAFT = "draft"
COMPOSER_UNKNOWN = "unknown"
#: any CSI ... m (parameter bytes 0x30-0x3F); a non-numeric one is rejected by _apply_sgr
_SGR_RE = re.compile(r"\x1b\[([0-?]*)m")
_ANY_ESC_RE = re.compile(r"\x1b\[[0-9;:?<>=]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]")
_COMPOSER_MAX_LINES = 40


class _MalformedSgr(ValueError):
    """An SGR sequence this parser cannot read with certainty; the state is UNKNOWN."""


def _byte(token: str) -> int:
    if not token.isdigit() or int(token) > 255:
        raise _MalformedSgr(token)
    return int(token)


def _apply_sgr(raw: str, dim: bool) -> bool:
    """The dim state after one ``ESC[<raw>m``. Only SGR 2 sets it and 0 / 22 / empty clear
    it. The value params of an extended colour are colour data, never attributes:
    38/48/58 take ``5;n`` (3 params) or ``2;r;g;b`` (5 params); the colon form
    (``38:5:n``, ``38:2:[colourspace]:r:g:b``) is ONE token whose pieces are never read as
    separate params. A truncated or malformed extended colour raises _MalformedSgr, so
    nothing is guessed."""
    if not raw:
        return False
    tokens = raw.split(";")
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if ":" in tok:
            sub = tok.split(":")
            if sub[0] in ("38", "48", "58"):
                mode = sub[1] if len(sub) > 1 else ""
                if mode == "5" and len(sub) == 3:
                    _byte(sub[2])
                elif mode == "2" and len(sub) in (5, 6):  # [colourspace may be empty]
                    for c in sub[-3:]:
                        _byte(c)
                else:
                    raise _MalformedSgr(tok)
            elif not all(c.isdigit() or c == "" for c in sub):  # e.g. 4:3 (curly underline)
                raise _MalformedSgr(tok)
            k += 1
            continue
        if tok and not tok.isdigit():
            raise _MalformedSgr(tok)
        code = int(tok) if tok else 0
        if code in (38, 48, 58):
            mode = tokens[k + 1] if k + 1 < len(tokens) else ""
            width = {"5": 1, "2": 3}.get(mode)
            if width is None or k + 1 + width >= len(tokens):
                raise _MalformedSgr(tok)
            for v in tokens[k + 2:k + 2 + width]:
                _byte(v)
            k += 2 + width
            continue
        if code == 2:
            dim = True
        elif code in (0, 22):
            dim = False
        k += 1
    return dim


def _text_runs(line: str) -> list[tuple[str, bool]]:
    """(char, dim) for each visible char of one ``capture-pane -e`` line. Dim state starts
    off at the line start (see _apply_sgr for the SGR rules). Raises _MalformedSgr on an
    SGR sequence it cannot read with certainty."""
    out: list[tuple[str, bool]] = []
    dim = False
    i = 0
    while i < len(line):
        if line[i] == "\x1b":
            m = _SGR_RE.match(line, i)
            if m:
                dim = _apply_sgr(m.group(1), dim)
                i = m.end()
                continue
            m = _ANY_ESC_RE.match(line, i)
            i = m.end() if m else i + 1
            continue
        out.append((line[i], dim))
        i += 1
    return out


#: codex's status footer, "model[ effort] \u00b7 <path>[ \u00b7 ...]": the LAST non-blank line of a
#: codex screen. The path-shaped part (~ or /) keeps a typed line from passing as the footer.
_FOOTER_RE = re.compile(r"^\s*[\w.\-]+(?:\s+\w+)?\s+\u00b7\s+[~/]")
#: T-7393: codex 0.172 draws one key-hint row BELOW the status footer while the composer
#: is empty ("\u2190 for agents \u00b7 ? for shortcuts", live capture 2026-12-01; it goes
#: away once a draft is typed). Only that exact row may follow the footer.
_HINT_ROW_RE = re.compile(r"^\s*(?:(?:\u2190 for agents \u00b7 )?\? for shortcuts(?:\s+\u26a0 \d+ warnings? \u00b7 f2 to view)?|\u26a0 \d+ warnings? \u00b7 f2 to view)\s*$")
# T-7467: a codex 0.172 status footer may carry a thread title that wraps onto up to _FOOTER_MAX_CONT
# indented continuation rows. Structural anchor: path-shaped first row, indented continuation rows,
# and the mode tag (searched on the space-joined block rows, so it may itself wrap) ends the LAST row "\u00b7 Main [default]". The pattern text is identical in
# health_export, submit_verify, codex_composer and appserver_supervise (test_codex172_dialogs pins the regex + constant; it pins the helper body only across the three tools/ copies).
_FOOTER_MODE_TAG_RE = re.compile(r"(?:^|\s)(?:\u00b7\s+)?[\w.\-]+\s+\[[^\]\s]+\]\s*$")
_FOOTER_MAX_CONT = 3


def _footer_block_start(rows: list[str]) -> int | None:
    """Index of the first row of the codex status footer that ENDS the plain rows, else None.

    One row: _FOOTER_RE. Wrapped title: a path-shaped first row plus 1..3 indented continuation
    rows (never composer- or footer-shaped) whose last row ends in the mode tag. The longest
    block wins, so the composer must sit above its first row."""
    n = len(rows)
    for k in range(min(_FOOTER_MAX_CONT, n - 1), 0, -1):
        first, cont = rows[n - 1 - k], rows[n - k:]
        if (_FOOTER_RE.match(first)
                and all(c[:1].isspace() and not c.lstrip().startswith("\u203a")
                        and not _FOOTER_RE.match(c) for c in cont)
                and _FOOTER_MODE_TAG_RE.search(" ".join(r.strip() for r in rows[n - 1 - k:]))):
            return n - 1 - k
    return n - 1 if n and _FOOTER_RE.match(rows[-1]) else None


def _composer_bounds(escaped_pane: str | None) -> tuple[list[str], list[str], int, int] | None:
    """(lines, plain, start, footer) of the codex composer region, else None.

    ``start`` is the column-0 glyph row, ``footer`` the first row of the footer block;
    the composer is ``lines[start:footer]``. None for every UNKNOWN shape documented on
    codex_composer_state (T-7503: shared by codex_composer_text)."""
    if not escaped_pane or "\x1b" not in escaped_pane:
        return None
    lines = escaped_pane.splitlines()
    plain = [_ANY_ESC_RE.sub("", ln) for ln in lines]
    nonblank = [i for i, ln in enumerate(plain) if ln.strip()]
    if (len(nonblank) >= 2 and _HINT_ROW_RE.match(plain[nonblank[-1]])
            and _footer_block_start([plain[i] for i in nonblank[:-1]]) is not None):
        nonblank = nonblank[:-1]  # T-7393: the 0.172 hint row under the footer
    first = _footer_block_start([plain[i] for i in nonblank])
    if first is None:
        return None
    footer = nonblank[first]  # T-7467: first row of a (possibly wrapped) footer block
    start = next((i for i in range(footer - 1, -1, -1)
                  if plain[i].startswith(CODEX_COMPOSER_GLYPH)), None)
    if start is None or footer - start > _COMPOSER_MAX_LINES:
        return None
    if any(plain[j].strip() and not plain[j][0].isspace()
           for j in range(start + 1, footer)):
        return None  # a transcript-shaped line inside the region
    return lines, plain, start, footer


def codex_composer_text(escaped_pane: str | None) -> str | None:
    """T-7503: the plain text held in the composer (glyph dropped, rows joined by newline),
    or None when the region is unreadable (the same cases as COMPOSER_UNKNOWN)."""
    try:
        b = _composer_bounds(escaped_pane)
        if b is None:
            return None
        _lines, plain, start, footer = b
        head = plain[start].split(CODEX_COMPOSER_GLYPH, 1)[1]
        return "\n".join([head] + plain[start + 1:footer])
    except Exception:  # noqa: BLE001
        return None


def codex_composer_state(escaped_pane: str | None) -> str:
    """T-5806: is the codex composer empty, holding a draft, or unreadable?

    Input must be a ``capture-pane -e`` capture. The composer is bounded by the FOOTER:
    the footer is the last non-blank line (or, codex 0.172, the line above a trailing
    ``_HINT_ROW_RE`` row; T-7393); the composer starts at the last column-0
    ``\u203a`` line above it and runs down to the footer. Blank rows inside never end the
    scan (a pasted draft may start with, or hold, an empty row), and an indented ``\u203a`` is
    just content. EMPTY needs EVERY non-space char in that region to be SGR-dim (codex
    draws its placeholder dim; a bare glyph is empty); any normal-intensity char is a
    DRAFT (a half-typed human draft or a stuck injection). UNKNOWN for anything else:
    a capture with no escapes (it cannot tell placeholder from text, and the wording
    rotates across codex versions, so there is no wording fallback), no footer, a footer
    that is not the last non-blank line, no column-0 glyph line, a column-0 line that is
    not a glyph line inside the region, an oversized region, malformed SGR, or any error."""
    try:
        bounds = _composer_bounds(escaped_pane)
        if bounds is None:
            return COMPOSER_UNKNOWN
        lines, _plain, start, footer = bounds
        seen_glyph = False
        content: list[tuple[str, bool]] = []
        for ch, dim in _text_runs(lines[start]):
            if not seen_glyph:
                seen_glyph = ch == CODEX_COMPOSER_GLYPH
                continue
            content.append((ch, dim))
        for j in range(start + 1, footer):
            content.extend(_text_runs(lines[j]))
        if any(not dim for ch, dim in content if not ch.isspace()):
            return COMPOSER_DRAFT
        return COMPOSER_EMPTY
    except Exception:  # noqa: BLE001 - nothing we cannot read is EMPTY
        return COMPOSER_UNKNOWN
