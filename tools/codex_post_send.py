"""tools/codex_post_send.py - the shared post-send guard for codex composers (T-7503).

the shell submit helper asks it ONE question after a codex send+Enter that the needle check
(submit_verify.submit_pending) read as 'submitted': does the composer still hold OUR text?
submit_verify cannot see an overflowing composer (the pasted text wrapped past the viewport,
so the glyph row and the footer are scrolled off and there is no composer to read), and its
byte-pinned vendored copy is not edited here, so this state-based check runs on an
escaped capture (``tmux capture-pane -p -e``) beside it.

Verdicts on stdout (always exit 0 on a clean evaluation):
  ok            nothing says our text is stuck (empty composer, someone else's draft,
                an unreadable or escape-free capture: no vote, the earlier verdict stands)
  resend-enter  our text, and only ours, still sits in the composer: one Enter is safe
  stuck:<why>   our text is stuck but an Enter is NOT safe (busy, modal, foreign text
                after our tail); the caller must report unconfirmed

Stdlib plus the repo's own predicates, import-side-effect-free.
"""
from __future__ import annotations

import argparse
import re
import sys
import textwrap

import codex_composer as cc

_TAIL_CHARS = 48
_HEAD_CHARS = 48
_PANE_COLS = 78  # an 80-column pane minus the composer's two-column gutter
_OVERFLOW_MIN_ROWS = 8  # our text must wrap to at least this many rows to overflow a composer
_ARROWS = "\u2191\u2193"  # the composer viewport's scroll markers, drawn at a row end
#: the codex first-run trust prompt ("Do you trust the contents of this directory?" with
#: "Press enter to continue"): an Enter there trusts the directory. Not in submit_verify's
#: footer list, so it is matched here, line-anchored.
_TRUST_RE = re.compile(r"^\s*(?:Press enter to continue|Do you trust the contents of this directory\?.*)\s*$", re.M)


def _compact(text: str) -> str:
    return "".join(text.split())


def _modal_or_busy(plain: str) -> str | None:
    """'modal' or 'busy' when ANYWHERE in the capture shows one (fail toward holding), else None."""
    try:
        import submit_verify as sv  # noqa: PLC0415
        from codex_modal import is_codex_model_migration_modal, is_codex_update_modal  # noqa: PLC0415
        from codex_modal_monitor import classify_codex_pane  # noqa: PLC0415
        if (sv._READY_DIALOG_PATTERN.search(plain) or sv._PLAN_DIALOG_PATTERN.search(plain)
                or _TRUST_RE.search(plain)
                or classify_codex_pane(plain) is not None
                or is_codex_update_modal(plain) or is_codex_model_migration_modal(plain)):
            return "modal"
        if sv.busy_reason(plain) is not None or "esc to interrupt" in plain.lower():
            return "busy"
    except Exception:  # noqa: BLE001 - unclassifiable is never safe to Enter into
        return "busy"
    return None


def _overflow_holds_our_text(plain: str, compact: str, text: str) -> bool:
    """The no-footer, no-glyph shape: the composer text wrapped past the viewport. Positive
    identification only: every visible non-blank row (a trailing scroll arrow dropped) is part
    of ONE contiguous suffix of our text, the whole pane is that suffix, and our text is long
    enough to have overflowed. Anything else (history, a dialog, other text) is not it."""
    rows = [ln.rstrip() for ln in plain.splitlines() if ln.strip()]
    if len(rows) < _OVERFLOW_MIN_ROWS or cc._footer_block_start(rows) is not None:
        return False
    if any(r.lstrip().startswith(cc.CODEX_COMPOSER_GLYPH) for r in rows):
        return False
    if len(textwrap.wrap(" ".join(text.split()), _PANE_COLS)) < _OVERFLOW_MIN_ROWS:
        return False
    rows = [r[:-1].rstrip() if r[-1:] in _ARROWS else r for r in rows]
    shown = _compact("".join(rows))
    return len(shown) >= _TAIL_CHARS and compact.endswith(shown)


def post_send_verdict(escaped_pane: str | None, text: str) -> str:
    """See the module docstring. ``escaped_pane`` is a ``capture-pane -p -e`` capture."""
    try:
        compact = _compact(text)
        if not compact or not escaped_pane or "\x1b" not in escaped_pane:
            return "ok"
        tail = compact[-_TAIL_CHARS:]
        plain = cc._ANY_ESC_RE.sub("", escaped_pane)
        state = cc.codex_composer_state(escaped_pane)
        clean_end = True
        if state == cc.COMPOSER_DRAFT:
            held = _compact(cc.codex_composer_text(escaped_pane) or "")
            if tail not in held or not held.startswith(compact[:_HEAD_CHARS]):
                return "ok"  # not our text (a human's draft): no vote, never Enter
            clean_end = held.endswith(tail)
        elif state != cc.COMPOSER_UNKNOWN or not _overflow_holds_our_text(plain, compact, text):
            return "ok"
        if (why := _modal_or_busy(plain)) is not None:
            return f"stuck:{why}"
        return "resend-enter" if clean_end else "stuck:text_after_tail"
    except Exception:  # noqa: BLE001 - an unreadable pane casts no vote
        return "ok"


def main(argv: list[str] | None = None, *, stdin=None, stdout=None) -> int:
    p = argparse.ArgumentParser(description="T-7503 post-send codex composer guard")
    p.add_argument("--text", required=True, help="the text that was sent")
    args = p.parse_args(argv)
    pane = (stdin or sys.stdin).read()
    (stdout or sys.stdout).write(post_send_verdict(pane, args.text) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
