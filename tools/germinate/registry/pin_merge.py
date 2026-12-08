"""Pin-merge verifier V and the author-side ``merge-main`` (T-6837 U1).

Arc intent: remove the germinate pin merge-conflict tax (concurrent component PRs conflict only in
generated digest lines) WITHOUT weakening "a reviewer approved these exact bytes".

Let A = the approved head, B = main, M = the merge child, O = their single merge base. V proves M is
a pure function of (A, B): it rebuilds the expected tree E from git objects alone (git's own
``merge-tree`` for every non-pin path, a masked three-way ``merge-file`` plus main's own ``repin`` for
the pin-bearing files), then requires M to equal E: every non-pin path byte-identical, every pin-bearing
file identical once its pin VALUES are masked, and every pin equal to what ``repin`` recomputes.
Anything outside that (a smuggled byte, a hand-resolved hunk, a moved main, a touched trust-base file, a
pin line carrying content, a pin position that differs between versions) is a refusal.

V reads git objects (``rev-parse``/``cat-file``/``ls-tree``/``merge-base``/``diff``/``merge-tree``/
``archive``) and writes only loose objects: ``merge-tree`` output and E's final tree, built through
a temp index (``_write_tree``). It moves no ref and writes no worktree. Exit codes: 0 verified, 1 refused, 2 error; stdout
is exactly one JSON line. ``merge_main`` is the author side: it builds M with the same builder, verifies
it, and only then fast-forwards the branch; on any refusal it moves nothing and never pushes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tools.germinate.registry import pin_grammar as PG  # noqa: F401 - the one grammar, re-exported for the tests
from tools.germinate.registry import pin_merge_git as G
from tools.germinate.registry import pin_positions as PP
from tools.germinate.registry import repin as R
from tools.germinate.registry.load import RegistryLoadError
from tools.germinate.registry.pin_positions import Refusal

SCHEMA = 1
DATA_DIRS = ("tools/germinate", "registry")  # what main's repin reads (gated_merge.PIN_DATA_PATHS)
VERIFIER_FILES = ("pin_merge.py", "pin_grammar.py", "pin_positions.py", "pin_merge_git.py")


def verifier_info() -> dict[str, Any]:
    here = Path(__file__).resolve().parent
    sums = {name: hashlib.sha256((here / name).read_bytes()).hexdigest() for name in VERIFIER_FILES}
    return {
        "schema": SCHEMA,
        "pin_merge_sha256": sums["pin_merge.py"],
        "grammar_sha256": sums["pin_grammar.py"],
        "positions_sha256": sums["pin_positions.py"],
        "git_sha256": sums["pin_merge_git.py"],
    }


def trust_base() -> frozenset[str]:
    """The ONE trust-base list, ``PIN_TRUST_BASE`` from the import-free ``pin_trust_base`` module (gated_merge
    re-exports the same tuple). Read from there, never from gated_merge: importing gated_merge would pull the
    host-side alert surface into the seat_child import closure (T-6837)."""

    from tools.germinate.registry.pin_trust_base import PIN_TRUST_BASE

    return frozenset(PIN_TRUST_BASE)


@dataclass
class Inputs:
    """A, B, their merge base O and the pin-bearing view of each (and of M, when verifying)."""

    clone: str
    commits: dict[str, str]  # label -> sha ("O", "A", "B" [, "M"])
    trees: dict[str, G.TreeMap] = field(default_factory=dict)
    versions: dict[str, PP.Version] = field(default_factory=dict)

    def reader(self, label: str):
        tree = self.trees[label]

        def read(path: str) -> bytes:
            ent = tree.get(path)
            if ent is None:
                raise Refusal(f"{label}:{path}: pin-bearing file is missing")
            if (ent[0], ent[1]) != ("100644", "blob"):
                raise Refusal(f"{label}:{path}: is {ent[1]} mode {ent[0]}, not a regular 100644 blob")
            return G.blob(self.clone, ent[2])

        return read


def load_inputs(clone: str, approved: str, main: str, head: str | None) -> Inputs:
    """Resolve and structurally check the commits, then parse every version's pin-bearing files."""

    a, b = G.commit_of(clone, approved), G.commit_of(clone, main)
    if head is not None:
        m = G.commit_of(clone, head)
        if G.parents(clone, m) != [a, b]:  # T4: exactly (A, B), never "B is an ancestor"
            raise Refusal("head must have exactly two parents, (approved, main) in that order")
    bases = G.merge_bases(clone, a, b)
    if len(bases) != 1:
        raise Refusal(f"approved and main need exactly one merge base, found {len(bases)}")
    commits = {"O": bases[0], "A": a, "B": b, **({"M": m} if head is not None else {})}
    run = Inputs(clone, commits)
    _check_trust_base(run)  # T2/W3: before anything is built
    try:
        run.trees = {label: G.ls_tree(clone, sha) for label, sha in commits.items()}
    except G.DuplicateEntry as exc:  # a forged tree: a refusal with the path named, not an error
        raise Refusal(str(exc)) from None
    _check_modes_and_names(run)  # W6
    run.versions = {label: PP.parse_version(label, run.reader(label)) for label in commits}  # W1
    PP.cross_check([run.versions[label] for label in commits])
    return run


def _check_trust_base(run: Inputs) -> None:
    base, c = trust_base(), run.commits
    touched = sorted(set(G.name_status(run.clone, c["O"], c["A"])) & base) + sorted(set(G.name_status(run.clone, c["O"], c["B"])) & base)
    if touched:
        raise Refusal("the merge touches the pin trust base (main's checker cannot judge it): " + ", ".join(sorted(set(touched))[:6]))


def _check_modes_and_names(run: Inputs) -> None:
    paths: set[str] = set()
    for label in run.commits:
        paths |= set(PP.pin_bearing_paths(run.reader(label)(PP.REGISTRY_FILE)))
    for label in run.commits:
        for path in sorted(paths):
            ent = run.trees[label].get(path)
            if ent is None or (ent[0], ent[1]) != ("100644", "blob"):
                raise Refusal(f"{label}:{path}: missing, or not a regular 100644 blob")
    c = run.commits
    pairs = [("O", "A"), ("O", "B")] + ([("B", "M"), ("A", "M")] if "M" in c else [])
    for x, y in pairs:
        status = G.name_status(run.clone, c[x], c[y])
        bad = sorted(p for p in paths if status.get(p, "M") != "M")
        if bad:
            raise Refusal(f"pin-bearing path(s) added, deleted, renamed or retyped between {x} and {y}: {', '.join(bad[:4])}")


@dataclass
class Expected:
    tree: str  # merge-tree's tree (a conflicted pin-bearing file holds markers; never compared)
    pre: dict[str, str]  # pin-bearing file -> merged text before repin
    final: dict[str, str]  # pin-bearing file -> text after main's repin of every pinned component
    values: dict[PP.Position, Any]  # position -> final pin value
    ids: list[str]


def _positions_in(files: dict[str, str], positions: set[PP.Position]) -> dict[PP.Position, Any]:
    docs = {path: PP._load(text, path) for path, text in files.items()}
    return {(f, p): PP.pin_of(p, PP.value_at(docs[f], p)) for f, p in positions}


def _repin_all(root: str, ids: list[str], write: bool) -> list[R.RepinResult]:
    reg = Path(root) / PP.REGISTRY_FILE
    out = []
    try:
        for cid in ids:  # sequential: each repin reads the registry the previous one wrote
            res = R.repin(Path(root), reg, cid)
            if write:
                res.write()
            out.append(res)
    except (R.RepinError, OSError, RegistryLoadError) as exc:
        raise Refusal(f"repin: {exc}") from None
    return out


def _extract(run: Inputs, treeish: str, dest: str, pin_paths: set[str]) -> None:
    for path in pin_paths:
        if not any(path.startswith(d + "/") for d in DATA_DIRS):
            raise Refusal(f"pin-bearing file {path} is outside {', '.join(DATA_DIRS)}")
    G.extract(run.clone, treeish, dest, DATA_DIRS)


def build_expected(run: Inputs) -> Expected:
    """BUILD E (T3): git's own merge for non-pin paths, a masked merge for pin lines, main's repin for the pins."""

    ver = run.versions
    pin_paths = set(ver["O"].files)
    tree, conflicts = G.merge_tree(run.clone, run.commits["B"], run.commits["A"])  # main first, as gated_merge gate (c)
    for path, stages in conflicts.items():
        if path not in pin_paths:
            raise Refusal(f"{path}: conflicts and is not a pin-bearing file (a hand resolution is needed)")
        if set(stages) != {1, 2, 3} or any(mode != "100644" for mode, _oid in stages.values()):
            raise Refusal(f"{path}: conflict without all three 100644 stages")
    etree = G.ls_tree(run.clone, tree)
    pre: dict[str, str] = {}
    for path in sorted(pin_paths):
        if path in conflicts:
            rc, merged = G.merge_file(ver["O"].files[path].masked, ver["B"].files[path].masked, ver["A"].files[path].masked)
            if rc != 0:
                raise Refusal(f"{path}: the masked three-way merge conflicts (a real edit collides, not only pins)")
            pre[path] = merged
        else:
            ent = etree.get(path)
            if ent is None or (ent[0], ent[1]) != ("100644", "blob"):
                raise Refusal(f"{path}: not a regular 100644 blob in the merge result")
            pre[path] = PP.decode_pin_file(G.blob(run.clone, ent[2]), f"E:{path}")
    ids = sorted(ver["O"].rows)
    with G.scratch() as tmp:
        _extract(run, tree, tmp, pin_paths)
        for path, text in pre.items():
            (Path(tmp) / path).write_bytes(text.encode("utf-8"))
        _repin_all(tmp, ids, write=True)
        final = {path: (Path(tmp) / path).read_bytes().decode("utf-8") for path in pin_paths}
    return Expected(tree, pre, final, _positions_in(final, ver["A"].position_set()), ids)


_IDENT = rb"([^\n\r\x00<>]*) <([^\n\r\x00<>]*)> \d+ [+-]\d{4}$"  # A1: no NUL, no CR in the name or the email
_AUTHOR_RE = re.compile(rb"^author " + _IDENT)
_HEADER_RES = (re.compile(rb"^tree ([0-9a-f]{40})$"), re.compile(rb"^parent ([0-9a-f]{40})$"), re.compile(rb"^parent ([0-9a-f]{40})$"),
               _AUTHOR_RE, re.compile(rb"^committer " + _IDENT))


def _author_of(clone: str, commit: str) -> tuple[bytes, bytes] | None:
    """(name, email) of ``commit``'s author line, or None when it is absent or malformed."""

    for line in G.commit_object(clone, commit).partition(b"\n\n")[0].split(b"\n"):
        if line.startswith(b"author "):
            m = _AUTHOR_RE.match(line)
            return (m.group(1), m.group(2)) if m else None
    return None


def _check_commit_bytes(run: Inputs) -> list[str]:
    """M's own object: headers exactly tree, parent A, parent B, author, committer (no encoding / mergetag /
    gpgsig / unknown header, no continuation line) and the canonical message byte-for-byte. The author's name and
    email must equal the approved head A's (A2; the author date is free). The committer line's identity and both
    timestamps are the author seat's own and time-varying: only the committer's well-formedness is required."""

    raw = G.commit_object(run.clone, run.commits["M"])
    head, sep, msg = raw.partition(b"\n\n")
    reasons: list[str] = []
    lines = head.split(b"\n")
    if not sep or len(lines) != len(_HEADER_RES) or not all(rx.match(ln) for rx, ln in zip(_HEADER_RES, lines)):
        reasons.append("M's commit headers are not exactly tree, parent, parent, author, committer (an extra or malformed header)")
    if sep and len(lines) == len(_HEADER_RES) and _AUTHOR_RE.match(lines[3]):  # A2: M's author is the approved head's (dates and committer are free)
        want = _author_of(run.clone, run.commits["A"])
        if want is None or _AUTHOR_RE.match(lines[3]).groups()[:2] != want:
            reasons.append("M's author name/email != the approved head's author")
    if msg != canonical_message(run).encode("utf-8"):
        reasons.append("M's commit message is not the canonical merge-main message")
    return reasons


def check_head(run: Inputs, exp: Expected) -> list[str]:
    """VERIFY M (T3, W1, W2): every failure found, not just the first. The gate is the final tree OID."""

    reasons: list[str] = _check_commit_bytes(run)
    want, got_tree = _write_tree(run, exp), G.tree_oid(run.clone, run.commits["M"])
    if got_tree != want:  # THE gate: M's tree is exactly E's final tree (no duplicate/empty/extra entry can pass)
        reasons.append(f"M's tree {got_tree} != the expected tree {want}")
    m, ver, pin_paths = run.trees["M"], run.versions["M"], set(run.versions["O"].files)
    e = G.ls_tree(run.clone, exp.tree)
    extra, missing = sorted(set(m) - set(e)), sorted(set(e) - set(m))
    if extra or missing:  # (a) path sets
        reasons.append(f"tree paths differ from the expected merge: extra {extra[:4]}, missing {missing[:4]}")
    differ = sorted(p for p in set(m) & set(e) if p not in pin_paths and m[p] != e[p])
    if differ:
        reasons.append(f"non-pin path(s) differ from the expected merge: {', '.join(differ[:6])}")
    for path in sorted(pin_paths):  # (b) byte-exact once masked
        if ver.files[path].masked != PP.mask_text(path, exp.pre[path]):
            reasons.append(f"{path}: differs from the expected merge outside its pin values")
    with G.scratch() as tmp:  # (c) W2: main's repin over M's own tree
        _extract(run, run.commits["M"], tmp, pin_paths)
        for res in _repin_all(tmp, exp.ids, write=False):
            if res.drift:
                reasons.append(f"repin over M finds drift in {res.component}: {res.drift[0]}")
            rel = os.path.relpath(os.path.realpath(res.contract_path), os.path.realpath(tmp))
            if rel not in ver.files or res.contract_text != ver.files[rel].text:
                reasons.append(f"repin over M rewrites {res.component}'s contract file")
            if res.registry_text != ver.files[PP.REGISTRY_FILE].text:
                reasons.append(f"repin over M rewrites the registry for {res.component}")
    for pos, got in sorted(ver.values().items(), key=lambda kv: (kv[0][0], PP.render_key(kv[0][1]))):
        if got != exp.values.get(pos):
            reasons.append(f"{pos[0]} {PP.render_key(pos[1])}: pin {got} != recomputed {exp.values.get(pos)}")
    return reasons


def verify(clone: str | Path, approved: str, head: str, main: str) -> dict[str, Any]:
    """The verdict dict. Refusals are reasons (ok false); git/usage errors raise (the CLI maps them to rc 2)."""

    verdict: dict[str, Any] = {"ok": False, "reasons": [], "approved": approved, "head": head, "main": main,
                               "merge_base": None, "parents": [], "pins": [], "verifier": verifier_info()}
    clone = str(clone)
    try:
        verdict["parents"] = G.parents(clone, G.commit_of(clone, head))
        run = load_inputs(clone, approved, main, head)
        verdict["merge_base"] = run.commits["O"]
        verdict["pins"] = _pins(run)
        verdict["reasons"] += check_head(run, build_expected(run))
    except Refusal as exc:
        verdict["reasons"].append(str(exc))
    verdict["ok"] = not verdict["reasons"]
    return verdict


def _pins(run: Inputs) -> list[dict[str, Any]]:
    a, b, m = (run.versions[k].values() for k in "ABM")
    return [
        {"file": f, "key": PP.render_key(p), "approved": a.get((f, p)), "main": b.get((f, p)), "merged": m.get((f, p))}
        for f, p in sorted(a, key=lambda pos: (pos[0], PP.render_key(pos[1])))
    ]


def _emit(verdict: dict[str, Any]) -> None:
    print(json.dumps(verdict, sort_keys=True))


def run_verify_cli(git_dir: str, approved: str, head: str, main: str) -> int:
    """Exactly one JSON line; 0 verified, 1 refused, 2 error (fail-closed on anything unexpected)."""

    try:
        verdict = verify(git_dir, approved, head, main)
        rc = 0 if verdict["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - fail closed: every error is a refusal of the merge
        verdict = {"ok": False, "reasons": [f"error: {type(exc).__name__}: {exc}"], "approved": approved, "head": head,
                   "main": main, "merge_base": None, "parents": [], "pins": [], "verifier": verifier_info()}
        rc = 2
    _emit(verdict)
    return rc


def _write_tree(run: Inputs, exp: Expected) -> str:
    """E's final tree: merge-tree's tree with every pin-bearing file replaced (temp index; no ref, no worktree)."""

    with G.scratch() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"))
        G.run(run.clone, "read-tree", exp.tree, env=env)
        for path, text in sorted(exp.final.items()):
            oid = G.run(run.clone, "hash-object", "-w", "--stdin", input=text.encode("utf-8"), env=env).stdout.decode().strip()
            G.run(run.clone, "update-index", "--cacheinfo", f"100644,{oid},{path}", env=env)
        return G.run(run.clone, "write-tree", env=env).stdout.decode().strip()


def canonical_message(run: Inputs) -> str:
    """The one merge-main message: built by create_merge_commit and required byte-exact by V."""

    a, b = run.commits["A"], run.commits["B"]
    masked = [f"  {f} {PP.render_key(p)}" for f, p in sorted(run.versions["A"].position_set(), key=lambda x: (x[0], PP.render_key(x[1])))]
    return f"T-6837: merge main into the branch (pin-only)\n\napproved: {a}\nmain: {b}\nmasked pins:\n" + "\n".join(masked) + "\n"


def _stored_ident(name: bytes, email: bytes) -> tuple[bytes, bytes] | None:
    """What ``git commit-tree`` would store as the author for these bytes, or None when git refuses them.

    git strips leading/trailing "crud" from the name and email (ident.c ``strip_crud``: space and control
    characters, quotes, and some of ``,:;<>\\`` that vary by git version) and refuses an empty name. The set
    varies by version, so ask the installed git itself in a scratch repo (no ref, nothing written in the clone)."""

    drop = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_AUTHOR_DATE")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(GIT_AUTHOR_NAME=os.fsdecode(name), GIT_AUTHOR_EMAIL=os.fsdecode(email), GIT_COMMITTER_NAME="probe",
               GIT_COMMITTER_EMAIL="probe@probe", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    with G.scratch() as tmp:
        G.run(tmp, "init", "-q", env=env)
        tree = G.run(tmp, "hash-object", "-t", "tree", "-w", "--stdin", env=env, input=b"").stdout.decode().strip()
        try:
            commit = G.run(tmp, "-c", "commit.gpgSign=false", "commit-tree", "--no-gpg-sign", tree, "-m", "probe", env=env).stdout.decode().strip()
        except G.GitError:
            return None
        return _author_of(tmp, commit)


def create_merge_commit(clone: str | Path, a: str, b: str) -> str:
    """The merge child M of (A, B): a commit object only; no ref moves. Raises ``Refusal`` when not pin-only."""

    clone = str(clone)
    run = load_inputs(clone, a, b, None)
    exp = build_expected(run)
    # M's bytes must not depend on the author seat's git config: no signing, and the UTF-8 encoding (git writes no
    # `encoding` header for UTF-8), so V never refuses the child this function just built.
    # A2: M carries A's author name/email (V requires it); the author date stays the current time, the committer is the seat's.
    ident = _author_of(clone, a)
    if ident is None:
        raise Refusal("the approved head's author line is malformed; no merge child can carry it")
    stored = _stored_ident(*ident)  # early refusal: git must store A's exact name and email, or V refuses the child
    if stored != ident:
        field = "name" if stored is None or stored[0] != ident[0] else "email"
        raise Refusal(f"the approved head's author {field} is not one git can store unchanged (it strips leading/trailing "
                      "space, quotes and ,:;<> and refuses an empty name); no merge child can carry it")
    env = {k: v for k, v in os.environ.items() if k != "GIT_AUTHOR_DATE"}
    env.update(GIT_AUTHOR_NAME=os.fsdecode(ident[0]), GIT_AUTHOR_EMAIL=os.fsdecode(ident[1]))
    out = G.run(clone, "-c", "commit.gpgSign=false", "-c", "i18n.commitEncoding=UTF-8", "commit-tree", "--no-gpg-sign",
                _write_tree(run, exp), "-p", a, "-p", b, "-m", canonical_message(run), env=env)
    return out.stdout.decode().strip()


def _is_pin_child(wt: str, approved: str, head: str, main: str) -> bool:
    """True when ``head`` is a pin-only merge child V verifies. An ordinary merge head (V refuses, or cannot run) is not one."""

    try:
        return bool(verify(wt, approved, head, main)["ok"])
    except Exception:  # noqa: BLE001 - unverifiable means "not a pin child": proceed as before
        return False


def run_merge_main(main_ref: str, worktree: str) -> int:
    """Author side. Verify first, then fast-forward; a refusal creates no ref move and no file change."""

    try:
        wt = str(Path(worktree).resolve())
        if not G.run(wt, "symbolic-ref", "-q", "HEAD", ok=(0, 1)).stdout.decode().startswith("refs/heads/"):
            raise Refusal("the worktree is on a detached HEAD; check out the agent branch")
        if G.run(wt, "status", "--porcelain", "--untracked-files=all").stdout:
            raise Refusal("the worktree is not clean; commit or remove changes first")
        a = G.run(wt, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip()
        b = G.run(wt, "rev-parse", "--verify", f"{main_ref}^{{commit}}").stdout.decode().strip()
        if G.run(wt, "merge-base", "--is-ancestor", b, a, ok=(0, 1)).returncode == 0:
            raise Refusal(f"the branch already contains {main_ref}")
        pa = G.parents(wt, a)
        if len(pa) == 2 and _is_pin_child(wt, pa[0], a, pa[1]):
            raise Refusal(f"HEAD is already a pin-only merge child of {pa[0]}; reset the branch to the approved sha {pa[0]}, then re-run merge-main")
        m = create_merge_commit(wt, a, b)
        verdict = verify(wt, a, m, b)
        if verdict["ok"]:
            G.run(wt, "merge", "--ff-only", m)
        _emit(verdict)
        return 0 if verdict["ok"] else 1
    except Refusal as exc:
        _emit({"ok": False, "reasons": [str(exc)]})
        return 1
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "reasons": [f"error: {type(exc).__name__}: {exc}"]})
        return 2
