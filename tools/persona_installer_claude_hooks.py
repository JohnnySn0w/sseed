"""T-7651 (B4 slices 2 and 3 of T-7574): the declared Claude home files, installed without writing through a symlink.

One op per seat (``seat-claude-hook-install``, op ``harness.claude-hooks-install``) carries the whole resolved file
list as a JSON array in ``desired["files"]``:

    {"name", "cls", "form": "copy" | "symlink" ("" unless the class installs), "path": <where it writes ("" if none)>,
     "source": <canonical file or directory, absolute>}

WHAT THE OP WRITES (read this before approving a plan). The op is CLASSIFIED by its target ``<home>/.claude/hooks``
(residue bucket and partition key on that exact shape), but it WRITES every ``path`` below, not only that directory:

* ``deployed``  hooks:   ``<home>/.claude/hooks/<name>``            copy or symlink of the clone canonical (S2)
* ``agents``:            ``<home>/.claude/agents``                  one directory symlink to <clone>/harness/claude/agents (S3)
* ``skill``:             ``<home>/.claude/skills/<name>``           one directory symlink per skill (S3)
* ``brief``:             ``<home>/CLAUDE.md``                       symlink into <clone>/pinned-rules, or, on a seat with
                                                                    no managed clone, a copy of the installer repo's brief (S3)

``desired["writes"]`` lists every such path (a sorted JSON array) and ``parse_files`` refuses an op whose list differs
from the paths its entries would write, so the plan text an approver reads names all of them. ``clone`` hooks (run from the
seat's own clone) and ``shared`` hooks (a fixed host path) install nothing: precondition only. The op stays out of the
executor envelope (a seat-local residue kind) and is approver-visible.

Classification per path follows ``tools/deploy_hook.py plan_step`` (T-2195/T-2204): a SYMLINK is never written through
(matching when it resolves to the canonical, otherwise a conflict); an absent path is created. A regular file whose bytes
differ, a real directory, or a symlink elsewhere is a CONFLICT, and a new-seat installer never overwrites what it did not
write (``install.sh``'s backup-and-replace is deliberately NOT copied). A conflict on a hook file REFUSES the op; a
conflict (or a canonical missing from a clone that lags main) on an agents / skill / brief path is WITHHELD: skipped,
never silent (execute evidence, verify detail and plan provenance each name the path and the reason), and it does not
block the rest. Every clone-sourced path must resolve (realpath) under the seat's clone. Only paths this op created
are recorded; rollback removes only those, and only while they still equal what the receipt wrote.

All I/O goes through the backend's ``BootstrapPort`` (``LocalPort`` / ``SimPort``). This module imports neither
``persona_installer`` nor ``deploy_hook``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
from typing import Any, Collection, Iterable, Mapping

from tools.persona_installer_claude_config import (
    HOOK_FILE_CLASSES,
    HOOK_NAME_RE,
    HOOK_FORMS,
    HOOK_INSTALL_KIND,
    _PERSONA_RE,
)
from tools.persona_installer_contracts import (
    MutationRecord,
    OperationEvidence,
    OperationFailed,
    PreflightResult,
)

HOOK_FILE_MODE = 0o755
MAX_FILES = 64
MAX_RESTORE_BYTES = 1 << 20  # a stale own copy larger than this is a conflict: rollback must be able to restore it
LINK_CLASSES = ("agents", "skill", "brief")  # S3; a conflict here is WITHHELD, not a refusal
FILE_CLASSES = (*HOOK_FILE_CLASSES, *LINK_CLASSES)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_abs(path: Any) -> bool:
    return (
        isinstance(path, str) and path.startswith("/") and "\n" not in path
        and posixpath.normpath(path) == path
    )


SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HOOKS_SUFFIX = "/.claude/hooks"


def _home_of(target: Any) -> str:
    return target[: -len(_HOOKS_SUFFIX)] if _clean_abs(target) and target.endswith(_HOOKS_SUFFIX) else ""


def _path_bound(path: Any, target: Any, form: str = "copy") -> bool:
    """A receipt path is only ever one of the exact locations this op writes, derived from the mutation target
    (<home>/.claude/hooks), never from the receipt: <target>/<hook-name>, and for a symlink also
    <home>/.claude/agents and <home>/.claude/skills/<skill-name>; for a symlink or a copy <home>/CLAUDE.md.
    Stored data must not steer a write elsewhere."""
    home = _home_of(target)
    if not (home and _clean_abs(path)):
        return False
    if posixpath.dirname(path) == target and HOOK_NAME_RE.match(posixpath.basename(path)):
        return True
    if path == f"{home}/CLAUDE.md":
        return True
    if form == "symlink":
        if path == f"{home}/.claude/agents":
            return True
        return posixpath.dirname(path) == f"{home}/.claude/skills" and bool(
            SKILL_NAME_RE.match(posixpath.basename(path))) and ".." not in posixpath.basename(path)
    return False


def _target_is_hooks_dir(target: Any) -> bool:
    return bool(_home_of(target))


def _restore_bytes(entry: Mapping[str, str]) -> bytes:
    """Strictly decode a receipt's restore bytes; any malformed or oversized value is a refusal."""
    raw = entry["restore_b64"]
    if len(raw) > ((MAX_RESTORE_BYTES + 2) // 3) * 4 + 4:
        raise OperationFailed("receipt restore bytes exceed the bound")
    try:
        data = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError) as exc:  # binascii.Error is a ValueError
        raise OperationFailed("receipt restore bytes are not valid base64") from exc
    if len(data) > MAX_RESTORE_BYTES:
        raise OperationFailed("receipt restore bytes exceed the bound")
    return data


def _expected_path(cls: str, name: str, home: str) -> str:
    return {
        "deployed": f"{home}/.claude/hooks/{name}",
        "agents": f"{home}/.claude/agents",
        "skill": f"{home}/.claude/skills/{name}",
        "brief": f"{home}/CLAUDE.md",
    }.get(cls, "")


def writes_of(files: list[dict[str, str]]) -> list[str]:
    return sorted(item["path"] for item in files if item["path"])


def _load_list(operation: Any, key: str, default: str) -> list[Any]:
    try:
        value = json.loads(operation.desired.get(key, default))
    except ValueError as exc:
        raise OperationFailed(f"{operation.operation_id}: desired.{key} is not JSON") from exc
    if not isinstance(value, list):
        raise OperationFailed(f"{operation.operation_id}: desired.{key} must be a list")
    return value


def parse_files(operation: Any) -> list[dict[str, str]]:
    """The validated file list. Every path is absolute and normalized and has exactly the shape its class writes;
    a clone-sourced entry's source sits under the seat clone; ``desired.writes`` equals the paths the entries write."""
    home = operation.desired.get("home", "")
    clone = operation.desired.get("clone", "")
    if not (_clean_abs(home) and _clean_abs(clone) and (clone + "/").startswith(home + "/")):
        raise OperationFailed(f"{operation.operation_id}: desired home/clone are malformed")
    if operation.target != f"{home}/.claude/hooks":
        raise OperationFailed(f"{operation.operation_id}: target must be {home}/.claude/hooks")
    receipts = operation.desired.get("receipts", "")
    if receipts and not (_clean_abs(receipts) and (receipts + "/").startswith(home + "/")):
        raise OperationFailed(f"{operation.operation_id}: desired.receipts must be a directory under the seat home")
    files = _load_list(operation, "files", "[]")
    if not files or len(files) > MAX_FILES:
        raise OperationFailed(f"{operation.operation_id}: desired.files must be a non-empty list")
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in files:
        if not isinstance(raw, dict) or set(raw) != {"name", "cls", "form", "path", "source"} or not all(
            isinstance(v, str) for v in raw.values()
        ):
            raise OperationFailed(f"{operation.operation_id}: a desired file entry is malformed")
        name, cls, form, path, source = (raw[k] for k in ("name", "cls", "form", "path", "source"))
        if (cls, name) in seen or not name or "/" in name or cls not in FILE_CLASSES or not _clean_abs(source):
            raise OperationFailed(f"{operation.operation_id}: desired file {name!r} is invalid")
        seen.add((cls, name))
        # T-7802: the same name bounds rollback's _path_bound applies, so a name rollback would reject is refused here.
        if (cls == "skill" and not (SKILL_NAME_RE.match(name) and ".." not in name)) or (
                cls == "deployed" and not HOOK_NAME_RE.match(name)):
            raise OperationFailed(f"{operation.operation_id}: {cls} file name {name!r} is not an allowed name")
        if cls in ("deployed", *LINK_CLASSES):
            if path != _expected_path(cls, name, home):
                raise OperationFailed(f"{operation.operation_id}: {cls} file {name!r} path is invalid")
            if form not in HOOK_FORMS or (cls in ("agents", "skill") and form != "symlink"):
                raise OperationFailed(f"{operation.operation_id}: {cls} file {name!r} form is invalid")
        elif form or path:
            raise OperationFailed(f"{operation.operation_id}: {cls} file {name!r} must not carry a form or path")
        if cls == "brief" and name != "CLAUDE.md":
            raise OperationFailed(f"{operation.operation_id}: the brief entry must be named CLAUDE.md")
        copy_brief = cls == "brief" and form == "copy"
        if copy_brief:
            if not source.endswith(".md") or "/pinned-rules/" not in source:
                raise OperationFailed(f"{operation.operation_id}: a copied brief must come from a pinned-rules file")
            # T-7802: pin the source to the installer repo's own brief for THIS persona, carried by the planner.
            repo_root, persona = operation.desired.get("repo_root", ""), operation.desired.get("persona", "")
            if not (_clean_abs(repo_root) and _PERSONA_RE.match(persona)
                    and source == posixpath.normpath(f"{repo_root}/pinned-rules/{persona}.md")):
                raise OperationFailed(
                    f"{operation.operation_id}: a copied brief must equal <installer repo root>/pinned-rules/<persona>.md")
        elif cls != "shared" and not source.startswith(clone + "/"):
            raise OperationFailed(f"{operation.operation_id}: {cls} file {name!r} source is outside the clone")
        out.append(dict(raw))
    declared = _load_list(operation, "writes", "[]")
    if declared != writes_of(out):
        raise OperationFailed(f"{operation.operation_id}: desired.writes does not list every path the files write")
    return out


def parse_withheld(operation: Any) -> list[dict[str, str]]:
    """Plan-time withheld entries ({name, path, reason}); they never enter ``files``."""
    items = _load_list(operation, "withheld", "[]")
    if not all(isinstance(i, dict) and set(i) == {"name", "path", "reason"} and all(isinstance(v, str) for v in i.values())
               for i in items):
        raise OperationFailed(f"{operation.operation_id}: desired.withheld is malformed")
    return items


def _contained(port: Any, path: str, root: str) -> bool:
    real = getattr(port, "realpath", None)
    if real is None:
        return path.startswith(root + "/")
    return real(path).startswith(real(root) + "/")


def _canonical(port: Any, item: Mapping[str, str], repo_root: str) -> bytes | None:
    source = item["source"]
    if item["cls"] == "brief" and item["form"] == "copy":
        realpath = getattr(port, "realpath", None)
        kind = getattr(port, "lstat_kind", None)
        if not repo_root or realpath is None or kind is None:
            raise OperationFailed(f"{item['name']}: cannot verify the copied brief source")
        # The planner and parse_files bind the basename to this persona. Anchor
        # pinned-rules to the resolved repo, then check the full source path.
        expected = posixpath.join(realpath(repo_root), "pinned-rules", posixpath.basename(source))
        if realpath(source) != expected:
            raise OperationFailed(f"{item['name']}: canonical {source} resolves outside its pinned-rules path")
        try:
            if kind(source) != "file":
                return None
        except OSError:
            return None
        source = expected
    try:
        return port.read(source)
    except OperationFailed:
        return None


def prior_own_shas(receipts: Iterable[Mapping[str, Any]], target: str) -> dict[str, set[str]]:
    """path -> the sha256 values a PRIOR receipt recorded as a copy THIS op created at that path. A file whose
    sha is in this set is an unedited copy of ours (a stale one once the canonical moved on); any other sha is not."""
    out: dict[str, set[str]] = {}
    for receipt in receipts:
        mutations = receipt.get("mutations") if isinstance(receipt, Mapping) else None
        for mutation in mutations or []:
            if not isinstance(mutation, Mapping) or mutation.get("kind") != HOOK_INSTALL_KIND \
                    or mutation.get("target") != target:
                continue
            before = mutation.get("before") or {}
            for key in ("created", "adopted"):  # an adopted copy is trusted exactly like a created one
                try:
                    entries = json.loads(before.get(key, "[]"))
                except (ValueError, AttributeError):
                    continue
                for entry in entries if isinstance(entries, list) else []:
                    if (isinstance(entry, dict) and entry.get("form", "copy") == "copy"
                            and isinstance(entry.get("sha256"), str) and isinstance(entry.get("path"), str)
                            and _path_bound(entry["path"], target, "copy")):
                        out.setdefault(entry["path"], set()).add(entry["sha256"])
    return out


def classify_item(
    port: Any, item: Mapping[str, str], clone: str = "", prior: Mapping[str, Collection[str]] | None = None,
    *, repo_root: str = "",
) -> tuple[str, str]:
    """('matching' | 'absent' | 'stale' | 'conflicting' | 'missing-source', detail) for one file entry. 'stale' is a
    copy (a deployed hook or a copied brief) whose bytes equal one a prior receipt recorded as created by us (an
    unedited own copy the canonical has moved past): the only differing file we update."""
    name, cls, source, path, form = item["name"], item["cls"], item["source"], item["path"], item["form"]
    if cls == "shared":
        ok = port.exists(source)
        return ("matching", f"{name}: shared hook present") if ok else ("missing-source", f"{name}: {source} is missing")
    copy_brief = cls == "brief" and form == "copy"
    is_dir = cls in ("agents", "skill")
    if is_dir:
        if not port.exists(source):
            return "missing-source", f"{name}: canonical {source} is missing"
        canonical = None
    else:
        try:
            canonical = _canonical(port, item, repo_root)
        except OperationFailed as exc:
            return "conflicting", str(exc)
        if canonical is None:
            return "missing-source", f"{name}: canonical {source} is missing or not a regular file"
    if clone and not copy_brief and not _contained(port, source, clone):
        return "conflicting", f"{name}: canonical {source} resolves outside the seat clone {clone}"
    if cls == "clone":
        return "matching", f"{name}: runs from the clone"
    link = port.readlink(path)
    if link is not None:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), link))
        if resolved == source:
            return "matching", f"{name}: symlink to the canonical"
        return "conflicting", f"{name}: {path} is a symlink to {resolved}, not the canonical; never written through"
    if is_dir:
        if port.exists(path):
            return "conflicting", f"{name}: a real file or directory sits at {path}; install.sh would back it up, we leave it"
        return "absent", f"{name}: will be linked"
    try:
        data = port.read(path)
    except OperationFailed:
        return "conflicting", f"{name}: {path} is not a regular file; refusing to touch it"
    if data is None:
        return "absent", f"{name}: will be installed"
    if data == canonical:
        return "matching", f"{name}: copy equals the canonical"
    if form == "copy" and _sha(data) in (prior or {}).get(path, ()) and len(data) <= MAX_RESTORE_BYTES:
        return "stale", f"{name}: our own earlier copy (sha matches a prior receipt) is behind the canonical; will update"
    return "conflicting", f"{name}: {path} differs from the canonical; refusing to overwrite"


Row = tuple[dict[str, str], str, str]


def _classify_all(
    port: Any, files: list[dict[str, str]], operation: Any, prior: Mapping[str, Collection[str]] | None = None,
) -> list[Row]:
    clone = operation.desired["clone"]
    repo_root = operation.desired.get("repo_root", "")
    rows: list[Row] = []
    for item in files:
        try:
            state, detail = classify_item(port, item, clone, prior, repo_root=repo_root)
        except PermissionError as exc:
            if item["cls"] not in HOOK_FILE_CLASSES:
                raise
            path = exc.filename or item["path"] or item["source"]
            state, detail = "conflicting", f"{item['name']}: permission denied reading hook {path}"
        if item["cls"] in LINK_CLASSES and state in ("conflicting", "missing-source"):
            state = "withheld"  # S3: skipped, never silent, never blocking
        rows.append((item, state, detail))
    return rows


def _parent_dirs(item: Mapping[str, str], home: str) -> list[str]:
    """The directories a write to this entry goes through; each must be a real directory (or absent)."""
    return {
        "deployed": [home, f"{home}/.claude", f"{home}/.claude/hooks"],
        "agents": [home, f"{home}/.claude"],
        "skill": [home, f"{home}/.claude", f"{home}/.claude/skills"],
        "brief": [home],
    }.get(item["cls"], [])


def _unsafe_parents(port: Any, rows: list[Row], home: str) -> str:
    """'' when every directory an ACTUAL write would go through is a real directory (or absent); else the
    refusal text. A matching or withheld entry writes nothing, so it never trips this."""
    kind = getattr(port, "lstat_kind", None)
    if kind is None:
        return ""
    checked: dict[str, str] = {}
    for item, state, _detail in rows:
        if state not in ("absent", "stale"):
            continue
        for directory in _parent_dirs(item, home):
            if directory not in checked:
                checked[directory] = kind(directory)
            if checked[directory] not in ("absent", "dir"):
                return (f"{item['name']}: {directory} is a {checked[directory]}, not a directory; "
                        "a write under it would go through it, refusing")
    return ""


def _withheld_text(operation: Any, rows: list[Row]) -> str:
    parts = [f"{i['name']} at {i['path']} ({i['reason']})" for i in parse_withheld(operation)]
    parts += [f"{item['name']} at {item['path']} ({detail})" for item, state, detail in rows if state == "withheld"]
    return "; ".join(parts)


def preflight(operation: Any, port: Any, prior: Mapping[str, Collection[str]] | None = None) -> PreflightResult:
    try:
        files = parse_files(operation)
        rows = _classify_all(port, files, operation, prior)
        withheld = _withheld_text(operation, rows)
    except OperationFailed as exc:
        return PreflightResult(False, "conflicting", str(exc))
    for state in ("conflicting", "missing-source"):
        bad = [detail for _i, s, detail in rows if s == state]
        if bad:
            return PreflightResult(False, state, "; ".join(bad)[:400])
    unsafe = _unsafe_parents(port, rows, operation.desired["home"])
    if unsafe:
        return PreflightResult(False, "conflicting", unsafe)
    note = f"; links_withheld: {withheld}" if withheld else ""
    writes = sum(1 for _i, s, _d in rows if s in ("absent", "stale"))
    stale = sum(1 for _i, s, _d in rows if s == "stale")
    if writes:
        return PreflightResult(True, "absent", f"{writes} files will be written ({stale} stale own copies updated){note}"[:600])
    return PreflightResult(True, "matching", f"every declared file is already in place{note}"[:600])


def _create(
    port: Any, item: Mapping[str, str], canonical: bytes | None, *, stale: bool = False
) -> dict[str, str]:
    path, source = item["path"], item["source"]
    if item["form"] == "symlink":
        port.symlink(path, source)
        return {"path": path, "form": "symlink", "target": source}
    assert canonical is not None
    entry = {"path": path, "form": "copy", "sha256": _sha(canonical)}
    if stale:  # keep the old bytes so rollback can put them back
        entry["restore_b64"] = base64.b64encode(port.read(path) or b"").decode("ascii")
    port.write(path, canonical, HOOK_FILE_MODE if item["cls"] == "deployed" else 0o644)
    if port.read(path) != canonical:
        raise OperationFailed(f"{item['name']}: installed bytes differ from the canonical")
    return entry


def _undo(port: Any, created: list[dict[str, str]]) -> None:
    for entry in reversed(created):
        try:
            _remove_if_ours(port, entry)
        except OperationFailed:
            pass


def _remove_if_ours(port: Any, entry: Mapping[str, str]) -> None:
    state = _entry_state(port, entry)
    if state == "owned":
        if "restore_b64" in entry:  # an updated stale own copy: put the previous bytes back
            mode = 0o644 if entry["path"].endswith("/CLAUDE.md") else HOOK_FILE_MODE
            port.write(entry["path"], _restore_bytes(entry), mode)
        else:
            port.delete(entry["path"])
    elif state == "drifted":
        raise OperationFailed(f"{entry['path']} changed after install; not removing it")


def _entry_state(port: Any, entry: Mapping[str, str]) -> str:
    """'owned' (still what the receipt wrote) | 'gone' | 'drifted'."""
    path = entry["path"]
    link = port.readlink(path)
    if entry["form"] == "symlink":
        if link is None:
            if not port.exists(path):
                return "gone"
            return "drifted"
        return "owned" if link == entry["target"] else "drifted"
    if link is not None:
        return "drifted"
    try:
        data = port.read(path)
    except OperationFailed:
        return "drifted"
    if data is None:
        return "gone"
    return "owned" if _sha(data) == entry["sha256"] else "drifted"


def execute(
    operation: Any, port: Any, prior: Mapping[str, Collection[str]] | None = None
) -> tuple[MutationRecord, dict[str, str]]:
    check = preflight(operation, port, prior)
    if not check.ok:
        raise OperationFailed(f"{operation.operation_id}: {check.detail}")
    files = parse_files(operation)
    repo_root = operation.desired.get("repo_root", "")
    rows = _classify_all(port, files, operation, prior)
    withheld = _withheld_text(operation, rows)
    created: list[dict[str, str]] = []
    adopted: list[dict[str, str]] = []
    try:
        for item, state, _detail in rows:
            if state == "matching" and item["cls"] in ("deployed", "brief") and item["form"] == "copy" \
                    and port.readlink(item["path"]) is None:
                data = port.read(item["path"])
                if data is not None:  # a pre-existing equal copy: record it so a later canonical change updates it
                    adopted.append({"path": item["path"], "form": "copy", "sha256": _sha(data)})
            if state in ("absent", "stale"):
                canonical = _canonical(port, item, repo_root) if item["form"] == "copy" else None
                if item["form"] == "copy" and canonical is None:
                    raise OperationFailed(f"{item['name']}: canonical source is no longer readable")
                created.append(_create(port, item, canonical, stale=state == "stale"))
        for item, state, detail in _classify_all(port, files, operation):
            if state not in ("matching", "withheld"):
                raise OperationFailed(f"{item['name']}: not in place after install ({state}: {detail})")
    except BaseException:
        _undo(port, created)
        raise
    changed = bool(created)
    before = {
        "owned": "true" if changed else "false",
        "created": json.dumps(created, separators=(",", ":"), sort_keys=True),
        "adopted": json.dumps(adopted, separators=(",", ":"), sort_keys=True),
    }
    record = MutationRecord(
        operation.operation_id, operation.kind, operation.target, operation.owner, changed, before,
        _sha(operation.desired.get("files", "").encode("utf-8")),
    )
    updated = sum(1 for e in created if "restore_b64" in e)
    evidence = {"files_installed": str(len(created) - updated), "files_updated": str(updated),
                "files_declared": str(len(files))}
    if withheld:
        evidence["links_withheld"] = withheld[:900]
    return record, evidence


def verify(operation: Any, port: Any, prior: Mapping[str, Collection[str]] | None = None) -> OperationEvidence:
    try:
        rows = _classify_all(port, parse_files(operation), operation, prior)
        withheld = _withheld_text(operation, rows)
    except OperationFailed as exc:
        return OperationEvidence(operation.operation_id, operation.layer, operation.kind, False, str(exc), {})
    bad = [detail for _i, s, detail in rows if s not in ("matching", "withheld")]
    detail = "; ".join(bad)[:400] if bad else "every declared file is in place"
    if withheld:
        detail = f"{detail}; links_withheld: {withheld}"[:900]
    return OperationEvidence(operation.operation_id, operation.layer, operation.kind, not bad, detail, {})


def _created(before: Mapping[str, str], target: str) -> list[dict[str, str]]:
    if not _target_is_hooks_dir(target):
        raise OperationFailed("receipt target is not a <home>/.claude/hooks directory")
    try:
        created = json.loads(before.get("created", "[]"))
    except ValueError as exc:
        raise OperationFailed(f"receipt record is malformed: {exc}") from exc
    keys = {"path", "form"}
    if not isinstance(created, list) or not all(
        isinstance(e, dict) and keys <= set(e) and all(isinstance(v, str) for v in e.values())
        and ((e["form"] == "symlink" and "target" in e) or (e["form"] == "copy" and "sha256" in e))
        and (e.get("restore_b64") is None or e["form"] == "copy")
        for e in created
    ):
        raise OperationFailed("receipt record is malformed")
    for entry in created:
        if not _path_bound(entry["path"], target, entry["form"]):
            raise OperationFailed(f"receipt path {entry['path']!r} is not a declared file location under {_home_of(target)}")
        if entry["form"] == "symlink" and not (
                _clean_abs(entry["target"]) and entry["target"].startswith(_home_of(target) + "/")):
            raise OperationFailed(f"receipt symlink target {entry['target']!r} is outside the seat home")
        if "restore_b64" in entry:
            _restore_bytes(entry)
    return created


def can_rollback(mutation: MutationRecord, port: Any) -> PreflightResult:
    if mutation.before.get("owned") != "true":
        return PreflightResult(True, "not-applied", "no file was installed by this receipt; left alone")
    try:
        states = [_entry_state(port, e) for e in _created(mutation.before, mutation.target)]
    except OperationFailed as exc:
        return PreflightResult(False, "drifted", str(exc))
    if "drifted" in states:
        return PreflightResult(False, "drifted", "a receipt-installed file changed after apply; not removing it")
    if "owned" not in states:
        return PreflightResult(True, "not-applied", "receipt-installed files are already gone")
    return PreflightResult(True, "owned", f"{states.count('owned')} receipt-installed files present")


def rollback(mutation: MutationRecord, port: Any) -> None:
    check = can_rollback(mutation, port)
    if not check.ok:
        raise OperationFailed(check.detail)
    if check.classification != "owned":
        return
    for entry in _created(mutation.before, mutation.target):
        _remove_if_ours(port, entry)


__all__ = [
    "HOOK_INSTALL_KIND", "LINK_CLASSES", "classify_item", "execute", "can_rollback", "parse_files",
    "parse_withheld", "preflight", "rollback", "verify", "writes_of",
]
