"""T-5496: refuse a ticket close that would turn `registry validate` red.

registry/systems.yaml cells (legs / legacy_coverage / adoption_gaps) cite the OPEN
ticket that closes a gap; the validator errors once that ticket is in done/. This
module applies the validator's own predicate (`gap_cells_citing`) at close time,
and, given a successor ticket, re-cites those cells with a minimal textual edit
(no YAML round-trip) and re-renders registry/system-coverage.md.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from tools.germinate.registry import render
from tools.germinate.registry.load import RegistryLoadError, loads
from tools.germinate.registry.validate import REGISTRY_REL, gap_cells_citing


class RecitationError(Exception):
    """The successor re-cite/re-render could not be planned safely."""


class PinnedTestsError(Exception):
    """T-6804: test sources pin the old ticket id literally; re-citing would turn them red."""

    def __init__(self, hits: list[str], warnings: list[str]) -> None:
        super().__init__(f"{len(hits)} pinned literal(s)")
        self.hits, self.warnings = hits, warnings


@dataclass
class RegistryEdit:
    cells: list[str]
    registry_path: Path
    new_registry_text: str | None = None
    rendered_path: Path | None = None
    new_rendered_text: str | None = None
    prose_flags: list[str] = field(default_factory=list)  # T-6804 (d): prose still naming the old id
    warnings: list[str] = field(default_factory=list)  # T-6804 (b): unparseable test files
    pinned_other: list[str] = field(default_factory=list)  # exact-id test hits that are not cell pins
    overridden: list[str] = field(default_factory=list)  # blocking hits passed by --allow-pinned-tests


def _is_ticket_marker(node: ast.AST) -> bool:
    """A Subscript keyed "ticket", an Attribute `.ticket`, or `.get("ticket")`."""
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == "ticket"
    if isinstance(node, ast.Attribute):
        return node.attr == "ticket"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return bool(node.args) and isinstance(node.args[0], ast.Constant) and node.args[0].value == "ticket"
    return False


def _mentions_ticket_cell(node: ast.AST) -> bool:
    return any(_is_ticket_marker(n) for n in ast.walk(node))


_ASSERT_CALLS = frozenset({
    "assertEqual", "assertNotEqual", "assertIn", "assertNotIn", "assertCountEqual", "assertSetEqual",
    "assertListEqual", "assertTupleEqual", "assertDictEqual", "assertIs", "assertIsNot",
})


def _comparison_operands(node: ast.AST) -> list[ast.AST] | None:
    """Operands of a Compare, or the first two positional args of a unittest assert* call."""
    if isinstance(node, ast.Compare):
        return [node.left, *node.comparators]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ASSERT_CALLS:
        return list(node.args[:2])
    return None


def _is_registry_cell_pin(const: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True when `const` (a Constant, or a Name standing for one) is compared against a registry ticket cell.

    The nearest enclosing ast.Compare (or unittest assert* call, first two positional args as
    operands) is found without leaving the statement. When the node is an element of a
    tuple/list, a tuple/list on the other side is matched POSITIONALLY (same index); any other
    shape falls back to containment anywhere in the other operand(s). A dict literal pairing the
    key "ticket" with the constant also counts.
    """
    parent = parents.get(const)
    if isinstance(parent, ast.Dict):
        i = parent.values.index(const) if const in parent.values else -1
        if i >= 0 and isinstance(parent.keys[i], ast.Constant) and parent.keys[i].value == "ticket":
            return True
    child: ast.AST = const
    node = parents.get(child)
    while node is not None and not isinstance(node, ast.stmt) and _comparison_operands(node) is None:
        child, node = node, parents.get(node)
    operands = _comparison_operands(node) if node is not None else None
    if operands is None:
        return False
    # the operand holding the constant, and (when it is a direct tuple/list element) its index
    mine = next((o for o in operands if any(n is const for n in ast.walk(o))), None)
    if mine is None:
        return False
    idx = None
    if isinstance(mine, (ast.Tuple, ast.List)):
        idx = next((i for i, e in enumerate(mine.elts) if e is const), None)
    for other in operands:
        if other is mine:
            continue
        if idx is not None and isinstance(other, (ast.Tuple, ast.List)):
            if idx < len(other.elts) and _mentions_ticket_cell(other.elts[idx]):
                return True
        elif _mentions_ticket_cell(other):
            return True
    return False


def _named_constants(tree: ast.AST, tid: str) -> dict[str, list[int]]:
    """{Name: assignment lines} for simple Names assigned `tid` and never assigned anything else."""
    good: dict[str, list[int]] = {}
    bad: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            targets, value = n.targets, n.value
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            targets, value = [n.target], n.value
        else:
            continue
        is_pin = isinstance(value, ast.Constant) and value.value == tid
        for t in targets:
            if isinstance(t, ast.Name):
                if is_pin:
                    good.setdefault(t.id, []).append(n.lineno)
                else:
                    bad.add(t.id)
    return {k: v for k, v in good.items() if k not in bad}


def scan_pinned_tests(repo_root: Path, tid: str) -> tuple[list[str], list[str], list[str]]:
    """(blocking hits, other hits, warnings) for test sources with a string constant EXACTLY `tid`.

    A hit is BLOCKING when it compares a registry ticket cell to the literal (T-6804, the
    incident shape), through a Compare or a unittest assert* call; also when the id is bound to
    a simple Name by Assign/AnnAssign (every assignment to that Name in the file being that
    constant) and the Name is compared that way: both the assignment line and the use line are
    reported. Every other exact-constant hit is a plain warning. Indirection through a local
    variable reassigned from another expression, pytest parametrize, and data-driven fixtures
    stays warn-only. Hits are `file:line`, deduped. Comments are not AST nodes and a docstring
    is never the bare id. A cheap substring prefilter keeps the parse to files that mention
    the id at all.
    """
    blocking: set[str] = set()
    other: set[str] = set()
    warnings: list[str] = []
    tools = repo_root / "tools"
    if not tools.is_dir():
        return [], [], warnings
    for path in sorted(tools.rglob("*.py")):
        rel = path.relative_to(repo_root)
        if not (path.name.startswith("test_") or "tests" in rel.parts[:-1]):
            continue
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            warnings.append(f"{rel}: unreadable ({exc.__class__.__name__}); not scanned")
            continue
        if tid not in src:
            continue
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError) as exc:
            warnings.append(f"{rel}: does not parse ({exc.__class__.__name__}); not scanned")
            continue
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        named = _named_constants(tree, tid)
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value == tid:
                (blocking if _is_registry_cell_pin(n, parents) else other).add(f"{rel}:{n.lineno}")
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in named:
                if _is_registry_cell_pin(n, parents):
                    blocking.add(f"{rel}:{n.lineno}")
                    blocking.update(f"{rel}:{ln}" for ln in named[n.id])
    return sorted(blocking), sorted(other - blocking), warnings


def pinned_tests_message(verb: str, tid: str, hits: list[str], warnings: list[str]) -> str:
    listing = "\n".join(f"  - {h}" for h in hits)
    warn = "".join(f"\n  warning: {w}" for w in warnings)
    return (
        f"{verb} refused: test sources compare a registry ticket cell to {tid}:\n{listing}\n"
        f"these tests compare a registry ticket cell to {tid} literally; convert them to the "
        f"open-ticket property (T-6804), or pass --allow-pinned-tests \"<reason>\" if they are "
        f"not registry-cell pins{warn}"
    )


def prose_mentions(registry_text: str, tid: str) -> list[str]:
    """`row.block.key.field: excerpt` for every string field (other than `ticket`) naming `tid`.

    Word-boundary: T-6098 matches, T-60981 does not. Flagged, never rewritten (T-6804).
    """
    pat = re.compile(rf"(?<![\w-]){re.escape(tid)}(?!\w)")
    doc = yaml.safe_load(registry_text)
    out: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                label = v.get("id") if isinstance(v, dict) and isinstance(v.get("id"), str) else str(i)
                walk(v, f"{path}.{label}" if path else label)
        elif isinstance(node, str) and not path.endswith(".ticket"):
            m = pat.search(node)
            if m:
                a, b = max(0, m.start() - 30), min(len(node), m.end() + 30)
                out.append(f"{path}: ...{' '.join(node[a:b].split())}...")

    walk((doc or {}).get("systems") if isinstance(doc, dict) else None, "")
    return out


def _scalar_spans(text: str, cells: list[str], ticket: str) -> list[tuple[int, int]]:
    """(start, end) character spans of the `ticket:` scalar for each `rid.block.key` cell."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)

    def get(node, key):
        if not isinstance(node, yaml.MappingNode):
            return None
        for k, v in node.value:
            if getattr(k, "value", None) == key:
                return v
        return None

    spans = []
    systems = get(root, "systems")
    for where in cells:
        rid, block, key = where.split(".", 2)
        for row in systems.value if isinstance(systems, yaml.SequenceNode) else []:
            idn = get(row, "id")
            if idn is None or idn.value != rid:
                continue
            node = get(get(get(row, block), key), "ticket")
            if node is not None and node.value == ticket:
                spans.append((node.start_mark.index, node.end_mark.index))
    if len(spans) != len(cells):
        raise ValueError(f"could not locate every cell citing {ticket} in the registry text")
    return spans


def _recite(text: str, spans: list[tuple[int, int]], successor: str) -> str:
    for start, end in sorted(spans, reverse=True):
        quote = text[start] if text[start] in "'\"" else ""
        text = text[:start] + quote + successor + quote + text[end:]
    return text


def plan_registry_edit(
    repo_root: Path, tid: str, successor: str | None, allow_pinned_tests: bool = False
) -> RegistryEdit | None:
    """None when `tid` owns no gap. Otherwise the cells; with `successor`, also the new file texts.

    An absent or unparseable registry is not this gate's business (the validator reports it): None.
    """
    reg = repo_root / REGISTRY_REL
    try:
        text = reg.read_text(encoding="utf-8")
        doc = loads(text, str(reg))
    except (OSError, RegistryLoadError):
        return None
    if not isinstance(doc, dict):
        return None
    cells = gap_cells_citing(doc, tid)
    if not cells:
        return None
    edit = RegistryEdit(cells=cells, registry_path=reg)
    if successor is not None:
        blocking, other, warnings = scan_pinned_tests(repo_root, tid)
        if blocking and not allow_pinned_tests:
            raise PinnedTestsError(blocking, warnings)
        edit.warnings, edit.pinned_other = warnings, other
        edit.overridden = blocking
        try:
            edit.new_registry_text = _recite(text, _scalar_spans(text, cells, tid), successor)
            edit.rendered_path = repo_root / render.RENDERED_REL
            edit.new_rendered_text = render.render_matrix(loads(edit.new_registry_text, str(reg)))
            edit.prose_flags = prose_mentions(edit.new_registry_text, tid)
        except Exception as exc:  # noqa: BLE001 - every planning failure is one refusal
            raise RecitationError(str(exc)) from exc
    return edit


def refusal_message(verb: str, tid: str, cells: list[str]) -> str:
    listing = "\n".join(f"  - {c}" for c in cells)
    return (
        f"{verb} refused: registry/systems.yaml still cites {tid} as the owner of an open gap "
        f"in:\n{listing}\nClosing it would turn `registry validate` red. Re-cite those cells to "
        f"an open ticket first, or pass --successor T-NNNN to do it in this commit."
    )
