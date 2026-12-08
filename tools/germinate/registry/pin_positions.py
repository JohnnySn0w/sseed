"""Pin positions: the closed list of (file, key path) pairs the pin-merge verifier masks (T-6837 U1).

A position is ``(file, key path)``. The closed list, per version of the tree (Recovery W1):

* ``registry/systems.yaml``: ``systems[<row id>].contract.digest`` for every INTERNAL pinned row
  (kind component, contract.repo == INTERNAL_REPO, digest matching ``DIGEST_RE``);
* each such row's contract module: ``component.contract_digest``, ``component.handlers_digest``,
  ``component.planner_digest``,
  ``component.invariant_list_digest`` and the ``sha256:`` tail of
  ``component.legs.verify.invariant_list_ref`` / ``component.emitter.invariant_list_ref`` (repin
  rewrites the invariant lines too, so a concurrent invariants edit collides there as well).

``parse_version`` masks the pins and cross-checks the line-regex view against the YAML view. The
check is structural: the masked text is COMPOSED (strict loader) and the set of mask spans must equal
EXACTLY the set of spans of the plain scalar nodes at allowed key paths (each node holding the sentinel
once, as its whole value or as a ref's tail). A mask with no node (a block-scalar line, a comment), a node
with no mask, or any anchor, alias, merge key or explicit tag anywhere in the file is a ``Refusal`` (a
count equality alone was balanced by a null block scalar plus an alias or an escape-spelled sentinel,
T-6837 REBOUND #1). Pure functions; no git here.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import Any, Callable

import yaml

from tools.germinate.registry import pin_grammar as PG
from tools.germinate.registry import schema as S
from tools.germinate.registry.load import RegistryLoadError, _StrictLoader, loads

REGISTRY_FILE = "registry/systems.yaml"
CONTRACT_POSITIONS = (
    ("component", "contract_digest"),
    ("component", "handlers_digest"),
    ("component", "planner_digest"),
    ("component", "invariant_list_digest"),
    ("component", "legs", "verify", "invariant_list_ref"),
    ("component", "emitter", "invariant_list_ref"),
)
REF_KEYS = frozenset({("component", "legs", "verify", "invariant_list_ref"), ("component", "emitter", "invariant_list_ref")})

Position = tuple[str, tuple]  # (file, key path)


class Refusal(Exception):
    """The inputs are not provably a pure pin-only merge."""


def render_key(path: tuple) -> str:
    """``systems[kino].contract.digest`` / ``component.handlers_digest``."""

    out = ""
    for i, part in enumerate(path):
        if path[0] == "systems" and i == 1:
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out


def decode_pin_file(raw: bytes, where: str) -> str:
    """UTF-8 text of a pin-bearing file, or a refusal: repin's grammar is LF/space-only, so a BOM,
    a CR or a tab is refused rather than modelled."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refusal(f"{where}: not valid UTF-8") from None
    if text.startswith("﻿"):
        raise Refusal(f"{where}: starts with a BOM")
    if "\r" in text or "\t" in text:
        raise Refusal(f"{where}: contains a CR or a tab character")
    if PG.SENTINEL in text:
        raise Refusal(f"{where}: contains the pin-mask sentinel")
    return text


def _load(text: str, where: str) -> Any:
    try:
        return loads(text, where)
    except RegistryLoadError as exc:
        raise Refusal(str(exc)) from None


def _refuse_duplicate_ids(rows: Any, where: str) -> None:
    """Row ids are unique across ALL ``systems`` rows (any kind, pinned or not): positions are addressed by id."""

    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        cid = row.get("id") if isinstance(row, dict) else None
        if isinstance(cid, str):
            if cid in seen:
                raise Refusal(f"{where}: duplicate row id {cid!r} in systems")
            seen.add(cid)


def internal_pinned_rows(doc: Any, where: str = REGISTRY_FILE) -> dict[str, tuple[str, str]]:
    """``{row id: (module, digest)}`` for every internal pinned component row (ids unique across all rows)."""

    rows = doc.get("systems") if isinstance(doc, dict) else None
    _refuse_duplicate_ids(rows, where)
    out: dict[str, tuple[str, str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        contract = row.get("contract")
        if not (row.get("kind") == S.KIND_COMPONENT and isinstance(contract, dict) and contract.get("repo") == S.INTERNAL_REPO):
            continue
        digest, module, cid = contract.get("digest"), contract.get("module"), row.get("id")
        if not (isinstance(digest, str) and S.DIGEST_RE.match(digest)):
            continue  # `unpinned` and the like are never pins
        if not (isinstance(cid, str) and isinstance(module, str) and module):
            raise Refusal(f"{where}: a pinned internal row has no usable id/module")
        if module.startswith("/") or module != posixpath.normpath(module) or module.startswith(".."):
            raise Refusal(f"{where}: row {cid!r} module {module!r} is not a plain relative path")
        out[cid] = (module, digest)
    return out


def sentinel_nodes(doc: Any) -> list[tuple[tuple, str]]:
    """Every string scalar (value or key) holding the sentinel, with its key path.

    A ``systems`` list element is labelled by its row id so positions compare across versions.
    """

    found: list[tuple[tuple, str]] = []

    def walk(node: Any, path: tuple) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if isinstance(key, str) and PG.SENTINEL in key:
                    found.append((path + (f"<key {key}>",), key))
                walk(val, path + (key,))
        elif isinstance(node, list):
            for i, val in enumerate(node):
                label: Any = i
                if path == ("systems",) and isinstance(val, dict) and isinstance(val.get("id"), str):
                    label = val["id"]
                walk(val, path + (label,))
        elif isinstance(node, str) and PG.SENTINEL in node:
            found.append((path, node))

    walk(doc, ())
    return found


def value_at(doc: Any, path: tuple) -> Any:
    """The scalar at a position path (``systems`` rows addressed by id), or None.

    Row ids are unique (``internal_pinned_rows`` refuses duplicates), so the first match is the only one.
    """

    node = doc
    for i, part in enumerate(path):
        if path[0] == "systems" and i == 1:
            hits = [r for r in node if isinstance(r, dict) and r.get("id") == part] if isinstance(node, list) else []
            if len(hits) > 1:
                raise Refusal(f"duplicate row id {part!r} in systems")  # unreachable past internal_pinned_rows; belt
            node = hits[0] if hits else None
        elif isinstance(node, dict):
            node = node.get(part)
        else:
            return None
    return node


def pin_of(path: tuple, value: Any) -> Any:
    """The pin part of a value: the ``sha256:`` tail of a ref, else the value itself."""

    return value.rpartition("@")[2] if path in REF_KEYS and isinstance(value, str) else value


def _refuse_markup(text: str, where: str) -> None:
    """No anchor, alias or explicit tag anywhere (event stream, so a block scalar's text cannot hide one)."""

    try:
        for ev in yaml.parse(text, Loader=_StrictLoader):
            if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) is not None or getattr(ev, "tag", None) is not None:
                raise Refusal(f"{where}: a YAML anchor, alias or explicit tag is not allowed in a pin-bearing file")
    except yaml.YAMLError as exc:
        raise Refusal(f"{where}: not valid YAML ({exc})") from None


def _label(path: tuple, index: int, node: yaml.Node) -> Any:
    """A list element's path label: a ``systems`` row by its id (so positions compare across versions)."""

    if path == ("systems",) and isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == "id" and isinstance(v, yaml.ScalarNode):
                return v.value
    return index


def _scalar_nodes(root: yaml.Node, where: str) -> list[tuple[tuple, yaml.ScalarNode]]:
    """Every scalar VALUE node with its key path; a sentinel in a key or a merge key is refused here."""

    out: list[tuple[tuple, yaml.ScalarNode]] = []

    def walk(node: yaml.Node, path: tuple) -> None:
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                if not isinstance(k, yaml.ScalarNode):
                    raise Refusal(f"{where}: a non-scalar mapping key at {render_key(path)}")
                if k.tag == "tag:yaml.org,2002:merge":
                    raise Refusal(f"{where}: a YAML merge key is not allowed in a pin-bearing file")
                if PG.SENTINEL in k.value:
                    raise Refusal(f"{where}: pin-like value at disallowed position {render_key(path + ('<key>',))}")
                walk(v, path + (k.value,))
        elif isinstance(node, yaml.SequenceNode):
            for i, v in enumerate(node.value):
                walk(v, path + (_label(path, i, v),))
        else:
            out.append((path, node))

    walk(root, ())
    return out


def _node_spans(masked_text: str, where: str, allowed: set[tuple], nodes: list[tuple[tuple, yaml.ScalarNode]]) -> set[tuple]:
    """Check each sentinel-bearing node; return its set of key paths (the mask spans are compared by the caller)."""

    seen: set[tuple] = set()
    spans: list[tuple[int, int]] = []
    for path, node in nodes:
        if path in allowed and path in seen:
            raise Refusal(f"{where}: two nodes at pin position {render_key(path)}")
        if PG.SENTINEL not in node.value:
            continue
        is_ref = path in REF_KEYS
        ok = node.value.endswith("@" + PG.SENTINEL) if is_ref else node.value == PG.SENTINEL
        if path not in allowed or not ok or node.value.count(PG.SENTINEL) != 1:
            raise Refusal(f"{where}: pin-like value at disallowed position {render_key(path)}")
        lo, hi = node.start_mark.index, node.end_mark.index
        # `node.style is not None` is redundant with the span test (T-6921: mutant "style check forced False" is
        # EQUIVALENT, so no test can kill it; kept as a cheap explicit guard and for the clearer reason text). A styled
        # scalar's span always holds its indicator characters (quote pair, or `|`/`>` header plus indentation) on top
        # of the body, and the decoded value is never longer than the body (an escape or `''` only shortens it, line
        # folding never lengthens it), so len(span) > len(value) and the second disjunct is already true. Checked by
        # brute force over ~139k quoted/block/folded scalars carrying the sentinel: none had span == value.
        if node.style is not None or masked_text[lo:hi] != node.value:
            raise Refusal(f"{where}: pin position {render_key(path)} is not a plain single-line scalar (quoted, block or folded)")
        seen.add(path)
        spans.append((hi - len(PG.SENTINEL), hi))
    mask_spans = []
    at = masked_text.find(PG.SENTINEL)
    while at != -1:
        mask_spans.append((at, at + len(PG.SENTINEL)))
        at = masked_text.find(PG.SENTINEL, at + len(PG.SENTINEL))
    if sorted(spans) != mask_spans:
        raise Refusal(
            f"{where}: {len(mask_spans)} masked pin value(s) in the text but {len(spans)} at pin-position nodes "
            "(a block scalar, a comment, an escape or a repeated pin)"
        )
    return seen


def check_positions(masked_text: str, where: str, allowed: set[tuple], expected: set[tuple] | None = None) -> set[tuple]:
    """Compose masked text; return the key paths holding the sentinel, or refuse (W1 (i), (ii)).

    The mask spans must equal the spans of the plain scalar nodes at allowed paths (see the module doc),
    no anchor/alias/merge key/explicit tag may occur, and the paths seen must equal ``expected``
    (default: every allowed path the parsed document has a value at).
    """

    doc = _load(masked_text, where)  # strict loader: duplicate keys, bad YAML
    _refuse_markup(masked_text, where)
    root = yaml.compose(masked_text, Loader=_StrictLoader)
    nodes = _scalar_nodes(root, where) if root is not None else []
    seen = _node_spans(masked_text, where, allowed, nodes)
    want = {p for p in allowed if value_at(doc, p) is not None} if expected is None else expected
    if seen != want:
        raise Refusal(f"{where}: pin position(s) not masked or not expected: {', '.join(sorted(render_key(p) for p in seen ^ want)[:4])}")
    return seen


@dataclass
class PinFile:
    path: str
    text: str
    masked: str
    positions: dict[tuple, Any] = field(default_factory=dict)  # key path -> pin value in this version


@dataclass
class Version:
    label: str
    rows: dict[str, tuple[str, str]]  # row id -> (module, digest)
    files: dict[str, PinFile]

    def position_set(self) -> set[Position]:
        return {(f, p) for f, pf in self.files.items() for p in pf.positions}

    def values(self) -> dict[Position, Any]:
        return {(f, p): v for f, pf in self.files.items() for p, v in pf.positions.items()}

    def module_map(self) -> dict[str, str]:
        return {cid: module for cid, (module, _d) in self.rows.items()}


def mask_text(path: str, text: str) -> str:
    """``text`` of a pin-bearing file with its pin values masked (the registry by its rows, a contract by line grammar)."""

    if path == REGISTRY_FILE:
        try:
            return PG.mask_registry(text, list(internal_pinned_rows(_load(text, path), path).values()))
        except ValueError as exc:
            raise Refusal(f"{path}: {exc}") from None
    return PG.mask_contract(text)


def pin_bearing_paths(registry_raw: bytes, where: str = REGISTRY_FILE) -> list[str]:
    """The registry file plus every internal pinned row's module (cheap discovery, no masking)."""

    rows = internal_pinned_rows(_load(decode_pin_file(registry_raw, where), where), where)
    return [REGISTRY_FILE, *sorted({m for m, _d in rows.values()})]


def parse_version(label: str, read: Callable[[str], bytes]) -> Version:
    """Mask and cross-check every pin-bearing file of one version; ``read(path)`` returns its bytes."""

    reg_where = f"{label}:{REGISTRY_FILE}"
    reg_text = decode_pin_file(read(REGISTRY_FILE), reg_where)
    reg_doc = _load(reg_text, reg_where)
    rows = internal_pinned_rows(reg_doc, reg_where)
    try:
        reg_masked = PG.mask_registry(reg_text, list(rows.values()))
    except ValueError as exc:
        raise Refusal(f"{reg_where}: {exc}") from None
    allowed = {("systems", cid, "contract", "digest") for cid in rows}
    seen = check_positions(reg_masked, reg_where, allowed, expected=allowed)
    if seen != allowed:
        raise Refusal(f"{reg_where}: a pinned row's digest was not found at its position")
    files = {REGISTRY_FILE: PinFile(REGISTRY_FILE, reg_text, reg_masked, {p: pin_of(p, value_at(reg_doc, p)) for p in seen})}
    for module in sorted({m for m, _d in rows.values()}):
        where = f"{label}:{module}"
        text = decode_pin_file(read(module), where)
        doc = _load(text, where)
        masked = PG.mask_contract(text)
        seen = check_positions(masked, where, set(CONTRACT_POSITIONS))
        files[module] = PinFile(module, text, masked, {p: pin_of(p, value_at(doc, p)) for p in seen})
    return Version(label, rows, files)


def cross_check(versions: list[Version]) -> None:
    """W1 (iii), (iv): identical pin-bearing files, pinned rows and position sets across versions."""

    first = versions[0]
    for other in versions[1:]:
        if set(other.files) != set(first.files):
            raise Refusal(f"pin-bearing files differ between {first.label} and {other.label}")
        if other.module_map() != first.module_map():
            raise Refusal(f"internal pinned rows (id -> module) differ between {first.label} and {other.label}")
        if other.position_set() != first.position_set():
            diff = sorted(render_key(p) + "@" + f for f, p in other.position_set() ^ first.position_set())
            raise Refusal(f"pin positions differ between {first.label} and {other.label}: {', '.join(diff[:4])}")
