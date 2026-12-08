#!/usr/bin/env python3
"""memory_pin_citation_lint — shared docs must not cite private memory pins (T-7137).

WHY. Memory pins (`~/.claude/projects/*/memory/<prefix>_<slug>.md`) are per-seat
and private: another seat cannot open them. A shared doc under bugs/, lessons/ or
sop/ that cites one hands every other reader a dead pointer. A "don't do that"
note decays (P1), so this lint makes it structural.

A pin id is `feedback_|reference_|project_|user_` followed by at least two
underscore-joined words, or one word plus `.md`. That keeps `project_id`,
`user_mismatch` and `feedback_loop` (code identifiers) out.

RATCHET. The tree already held ~143 hits when this landed, so the lint compares
against a checked-in baseline (tools/memory_pin_citation_baseline.txt) of
`path<TAB>token` lines. No line numbers, so unrelated edits do not churn it; a
trailing `.md` on the token is ignored. It fails on:
  - a hit NOT in the baseline (new citation), and
  - a baseline entry that no longer occurs (stale; delete the line).
So the baseline can only shrink. Order, blank lines and `#` comments in it are
ignored.

Out of scope on purpose: pinned-rules/ and rulebook/seat-context/ (a per-seat
file may cite that seat's own pins).

Usage:
    python3 tools/memory_pin_citation_lint.py
    python3 tools/memory_pin_citation_lint.py --write-baseline   # INITIAL GENERATION ONLY

--write-baseline overwrites the baseline with the current hits. It is NOT for
routine use: running it to silence a failure launders a new citation into the
ratchet. Fix the doc, or hand-delete the stale line.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "memory_pin_citation_baseline.txt"
ROOTS = ("bugs", "lessons", "sop")
EXTS = (".md", ".yaml", ".yml")

PIN_RE = re.compile(
    r"\b(?:feedback|reference|project|user)_[a-z0-9]+"
    r"(?:(?:_[a-z0-9]+)+(?:\.md)?|\.md)\b"
)

HEADER = (
    "# memory_pin_citation_lint baseline (T-7137): existing private-pin citations in shared docs.\n"
    "# Format: path<TAB>token (no .md, no line numbers). This file may only SHRINK:\n"
    "# delete a line when its citation is removed. Do not regenerate to silence a failure.\n"
)


def scan_text(text: str) -> list[tuple[int, str]]:
    """[(line, token)] for each pin id in text."""
    return [
        (n, m.group(0))
        for n, line in enumerate(text.splitlines(), 1)
        for m in PIN_RE.finditer(line)
    ]


def _files(root: Path) -> list[str]:
    """Tracked files under the roots (git), else a directory walk (non-git fixtures)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", *ROOTS],
            capture_output=True, check=True,
        ).stdout.decode("utf-8", "surrogateescape")
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True, check=True, text=True,
        ).stdout.strip()
        if Path(top).resolve() == root.resolve():
            return sorted(p for p in out.split("\0") if p)
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return sorted(
        p.relative_to(root).as_posix()
        for r in ROOTS if (root / r).is_dir()
        for p in (root / r).rglob("*") if p.is_file()
    )


def scan_tree(root: Path) -> list[tuple[str, int, str]]:
    """[(relpath, line, token)] over in-scope files."""
    hits = []
    for rel in _files(root):
        if not rel.endswith(EXTS) or not (root / rel).is_file():
            continue
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        hits += [(rel, n, tok) for n, tok in scan_text(text)]
    return hits


def _norm(token: str) -> str:
    return token[:-3] if token.endswith(".md") else token


def load_baseline(path: Path) -> set[tuple[str, str]]:
    if not path.is_file():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        rel, _, tok = line.partition("\t")
        out.add((rel.strip(), _norm(tok.strip())))
    return out


def check(hits: list[tuple[str, int, str]], baseline: set[tuple[str, str]]) -> list[str]:
    problems = [
        f"{rel}:{n}: {tok} (private memory-pin citation not in baseline; "
        "describe the rule inline or cite a shared doc, not a per-seat pin)"
        for rel, n, tok in hits if (rel, _norm(tok)) not in baseline
    ]
    present = {(rel, _norm(tok)) for rel, _n, tok in hits}
    problems += [
        f"baseline: {rel} {tok} (stale; citation gone, remove this line from the baseline)"
        for rel, tok in sorted(baseline - present)
    ]
    return problems


def write_baseline(hits: list[tuple[str, int, str]], path: Path) -> None:
    keys = sorted({(rel, _norm(tok)) for rel, _n, tok in hits})
    path.write_text(HEADER + "".join(f"{r}\t{t}\n" for r, t in keys), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=REPO)
    ap.add_argument("--baseline", type=Path, default=BASELINE)
    ap.add_argument("--write-baseline", action="store_true",
                    help="initial generation only; NOT for routine use")
    args = ap.parse_args(argv)
    hits = scan_tree(args.root)
    if args.write_baseline:
        write_baseline(hits, args.baseline)
        return 0
    problems = check(hits, load_baseline(args.baseline))
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
