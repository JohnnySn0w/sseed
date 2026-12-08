#!/usr/bin/env python3
"""Generate a release mirror's payload tree from a pinned pantheon-config sha (T-4768).

T-4750 C5 / ORG-091 phase 5: the public harness mirrors are GENERATED from one
pantheon-config commit instead of being hand-maintained on a genericize branch.
Recovery's publish leg is unchanged: this tool produces a payload TREE; recovery wraps it
with commit-tree (orphan-squash) and pushes it with an ordinary non-force push.

Usage:
    build_harness_mirror.py build --mirror claude --source-sha <sha>
        [--write-tree [--object-repo <repo>]] [--out-dir <dir>] [--allow-stale]
    build_harness_mirror.py check --mirror claude --source-sha <sha> [--expect-tree <tree>]
    build_harness_mirror.py diff  --mirror claude --source-sha <sha> --against <ref|tree>
        [--against-repo <repo>]
    build_harness_mirror.py scan  --mirror claude --source-sha <sha> --tree <tree>
        [--tree-repo <repo>]
  Common: [--repo <pantheon-config checkout>] [--manifest-path <file>]
  EXTERNAL-SOURCE mirrors (T-6831, manifest has `external_source`) take two pinned inputs:
    --source-sha (alias --pc-sha)   pantheon-config sha: manifest, overlay, shadows and
                                    the leak-gate pattern sources (unchanged meaning)
    --content-repo <repo> --content-sha <sha>   the repo and sha the CONTENT comes from
  The content flags are required exactly when the manifest has `external_source`; any
  other combination is exit 2. Content is read from git objects at --content-sha only.
  An external mirror's manifest dir is read from the pantheon-config sha with
  --manifest-rel <path> (like MIRRORS); --manifest-path is REFUSED for it (exit 2).
  `scan --tree` of an external mirror REBUILDS at the two pins and requires the scanned
  tree to equal the built tree (exit 1 otherwise, with a diagnostic vet of the differing
  blobs). Any rejection prints a `LEAKGATE FAIL ... reason=` line, never PASS.

Inputs are read only from git objects (`git ls-tree` / `git cat-file` at the
source sha): sorted paths, git modes, no timestamps, no working-tree reads. So
the same sha always yields the same tree sha (ORG-091's "bundle digest").
`--manifest-path` is the one exception: it reads the mirror config (manifest,
overlay/, shadows/) from a directory on disk while CONTENT still comes from the
source sha. The frozen-input acceptance test uses it; the default is the
manifest committed at the source sha.

Writes: `build`, `check` and `diff` write nothing (the tree sha is computed in
Python). `build --write-tree` writes loose blob + tree objects into
--object-repo (default: --repo) and NEVER touches an index or a ref; recovery points
it at the mirror clone, where commit-tree needs the objects.

Manifest (harness/<h>/mirror/manifest.yaml), strict schema, default-deny:
  files[]   the WHOLE payload, each path one of
              generated  source blob -> literal rules -> protect/subs
              shadow     a whole-file mirror version pinned to the source blob it
                         was reconciled against; a different source blob = STALE
              overlay    mirror-only file at <mirror dir>/overlay/<path>
  exclude[] every other blob under source_root needs a matching exclude glob,
            else it is UNCLASSIFIED (fail), so nothing joins or drops silently.
            Globs are fnmatch (`*` crosses `/`) relative to source_root. Lint:
            a glob's FIRST path segment must be a literal (no `*`, `?`, `[`),
            so `*`, `**`, `*.md` are refused (they could swallow the whole
            root); and no files[] path may match an exclude glob.
  protect   literals masked before subs (e.g. Zorblax); the mask uses
            private-use-area sentinels, which no manifest string or source may hold
  subs      ordered token substitutions, boundary helpers from neutralize_seed
  regex_subs  (T-6832) ordered regex substitutions applied after subs, to every
            generated/included text blob. Each rule: pattern, replace, reason, fixture.
            The replacement is a LITERAL string (a backreference-looking one such as
            \\1 or \\g<x> is a config error); `fixture` is a real-shape example the
            pattern must match at load time (config error otherwise); a pattern that
            matches the empty string is refused, and so is any ZERO-WIDTH match (\\b,
            lookarounds, an alternation with an empty branch) at load time on the fixture
            or at build time on a source (a config error, never an insertion); a match
            whose span covers a protect sentinel is a config error, and so is any
            sentinel left in the output; only the matched spans change (the
            rest of the text is spliced through unchanged). A rule that matches nothing
            across the whole build is a WARN note, not a failure. Protected literals
            stay masked while these run.
  rules     per-file exact literals with expect_count (fail closed), or append
  acceptance  the last published tree as a self-verifying ls-tree fixture plus
            a justified allowlist (path, published_blob, added_lines).

  leak_allowlist  exact leak-gate exemptions {path, literal, count, reason}
            (see tools/mirror_leak_gate.py).

EXTERNAL SOURCE (T-6831, Recovery D15; all keys optional, a manifest without them builds
exactly as before). Used by a mirror of a repo other than pantheon-config:
  external_source  {expect_root_commit: <full hex>, expect_remote_url?: <url>}. The
            content repo's root commit(s) must include expect_root_commit (and its
            `origin` URL must equal expect_remote_url if given) BEFORE anything is
            built; a mismatch is a hard refusal (exit 2). Only an external manifest
            may use source_root "." (the repo root) and `include`.
  include   [{glob, reason}] a generated class beside files[]: a blob under source_root
            that matches an include glob (first path segment literal, like exclude) is
            copied with protect/subs applied. Default-deny stays: a blob matching
            neither include nor exclude nor files[] is UNCLASSIFIED (exit 2); a blob
            matching include AND exclude, or files[] AND include, is an error.
  Every blob of an external mirror (include, files[], overlay, shadow) is vetted:
            AUDIO by content (RIFF/WAVE, RF64, AIFF, WebM EBML, Ogg, FLAC, MP4/M4A ftyp,
            ADTS AAC, NumPy, ID3, a validated MPEG frame header, plus a raw int16/float32/
            u8 predictor HEURISTIC that can miss audio) with the extension as a second line
            (.wav .webm .pcm .mel.f32 .f32 .raw .ogg .flac .mp3 .m4a .aac .opus .mp4 .aiff
            .aif .npy .s16 .u8). Then BINARY: not valid UTF-8, or ANY NUL byte (BOM-less
            UTF-16 is valid UTF-8 and would evade every text check). Neither is skipped.
  audio_allow  [{path, blob, reason, synthetic: {recipe, spec_id}}] admits a DELIBERATELY
            PUBLISHED SYNTHETIC audio blob (binary or text), iff: (1) exact path + git
            blob sha; (2) `recipe` is a UTF-8 text file of the CONTENT repo at the content
            sha that is itself an included (or files[] generated, rule-free), non-excluded,
            shipped payload file (an overlay or shadow recipe does NOT count); (3) the
            recipe's digest list maps spec_id to sha256(bytes of this blob). A missing
            synthetic block, a missing spec_id or a mismatch is fatal. Two recipe formats:
              JSON (path ends .json): a top-level list, or an object with a "clips" list,
                of objects {"id" | "spec_id": <str>, "sha256": <64 lowercase hex>};
              any other file: fenced blocks, one "<spec_id> <sha256>" per line:
                ```synthetic-sha256
                <spec_id> <sha256>
                ```
            protect/subs/rules must not change an audio_allow-admitted blob or a recipe
            (the digests vouch for the original bytes): that is fatal. A ```synthetic-sha256
            fence nested inside another open fence is content, not a digest block; CRLF
            files are refused. audio_allow alone suffices, even for a binary. nonutf8_allow can NEVER admit
            audio. Each admission prints `ADMITTED-SYNTHETIC <path> recipe=<p> spec_id=<id>`
            and the verdict carries synthetic=<count> (external mirrors only).
  nonutf8_allow  [{path, blob, reason, not_audio, upstream?}] exact path + blob sha, and
            ONE positive identification of the bytes: EITHER `upstream: {url, sha256,
            license}` (all required; the bytes' sha256 must equal upstream.sha256, a
            mismatch is fatal; the admitted url + sha256 print in the build report and the
            LEAKGATE verdict as upstream=<url>#<sha256>; whether the upstream sha256 is
            authentic is a manifest-review question, not checked here) OR, with no
            upstream, a known non-audio type by magic or structure (identify_binary: PNG,
            JPEG, GIF, WebP, ICO). Fonts are never identified: upstream only. Anything else is
            an unidentified binary and FATAL even if allowlisted (no attestation-only
            path; a new type needs a ticket). Archives and compressed containers (zip,
            gzip/tgz/npz/wav.gz, PDF, bz2, xz, 7z, zstd, tar) are OPAQUE to the audio vet
            and the leak gate, so they are never positively identified: only `upstream`
            sha256 identity can admit them. not_audio is the required human-readable
            reason, printed as an ADMITTED line; it is not the gate.
            An entry that matches no blob (unused) or whose blob sha moved is an error
            (both lists). Allowlist paths are the git path for content and the payload
            path for overlay/shadow.
  leak_patterns  {file: <pantheon-config path>} per-mirror leak-gate source f, read at
            the pantheon-config sha and digested into union= (see mirror_leak_gate).
`diff` lists every payload path new since the --against tree ("+++ only in build").

LEAK GATE (T-4768 PR4): every build is scanned by tools/mirror_leak_gate.py
before anything is printed or written; there is no bypass flag. `build`,
`check` and `diff` exit 4 on a leak, and print the LEAKGATE verdict line (to
stderr for `build`, whose stdout is the tree sha). `scan --tree` runs the same
gate over an existing tree (recovery's publish leg: the exact tree being pushed),
with pattern sources and allowlist from --source-sha.

LEAK OUTPUT IS REDACTED (T-4821): the CLI prints each finding as its pattern
class plus path:line only, never the matched literal (an allowlist line shows
the path only), and a path that is itself a path-name hit is withheld in EVERY
printed line (mirror_leak_gate.redact_leak_lines, the same redaction the weekly
sweep's alert uses). A finding line the redactor does not recognise is withheld
whole (fail closed). The LEAKGATE verdict line is printed unchanged; it carries
no match text. `--show-matches` prints the raw findings for local debugging
only: it is never used in an SOP step, and its output is never pasted into a
mail, ticket or handoff. Library callers (build(), run_gate(), check()) still
get the raw res.leaks.

Exit codes: 0 ok, 1 tree mismatch or allowlist violation, 2 config / rule /
coverage error (incl. a missing shadow or overlay file, a malformed manifest, an
unreadable --manifest-path, a symlinked config path, a missing leak-gate pattern
source), 3 STALE shadow, 4 LEAK (the leak gate failed; it wins over 3 and 1 but
not over 2). Precedence differs by command: `check` is 2 > 4 > 3 > 1 (a stale tree reports 3
before it compares trees), `scan` is 2 > 4 > 1 > 3 (a tree that is both stale and
mismatched exits 1, and its FAIL verdict names both reasons). `build` exits 3 on stale
unless --allow-stale; `scan` has NO --allow-stale (it exits 3 only when stale is the
sole finding). `diff` is informational on stale: it prints STALE lines but
exits 0 on stale (2 on a config error, 4 on a leak); gate on `check`, not `diff`.
Every printed finding line is redacted (T-4821) and scrubbed of path-name hits found
by the leak gate (T-6832): the CLI prints no matched literal and no path that the gate
finds to be a hit. Config-error lines (exit 2) print before the gate runs, so they are
not scrubbed by it; they never echo a manifest pattern or a regex error's text.
"""

from __future__ import annotations

import argparse
import atexit
import difflib
import fnmatch
import hashlib
import json
import math
import multiprocessing
import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import neutralize_seed as ns  # noqa: E402  (boundary helpers only, not its tables)
import mirror_leak_gate as gate  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

# Mirror name -> committed manifest path.
MIRRORS = {
    "claude": "harness/claude/mirror/manifest.yaml",
    "codex": "harness/codex/mirror/manifest.yaml",
}

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_CONFIG = 2
EXIT_STALE = 3
EXIT_LEAK = 4

BOUNDARIES = {"L": ns.L, "LN": ns.LN, "LP": ns.LP, "LC": ns.LC}
FILE_MODES = ("100644", "100755")
CLASSES = ("generated", "shadow", "overlay")

TOP_KEYS = {"schema", "name", "published_repo", "source_root", "exclude", "protect",
            "subs", "files", "acceptance", "leak_allowlist", "external_source", "include",
            "nonutf8_allow", "audio_allow", "leak_patterns", "regex_subs"}
TOP_REQUIRED = {"schema", "name", "source_root", "files"}
EXCLUDE_KEYS = {"glob", "reason"}
EXTERNAL_KEYS = ({"expect_root_commit"}, {"expect_remote_url"})
UPSTREAM_KEYS = {"url", "sha256", "license"}
SYNTHETIC_KEYS = {"recipe", "spec_id"}
BLOB_ALLOW_KEYS = {"nonutf8_allow": ({"path", "blob", "reason", "not_audio"}, {"upstream"}),
                   "audio_allow": ({"path", "blob", "reason", "synthetic"}, set())}
AUDIO_EXTS = (".wav", ".webm", ".pcm", ".mel.f32", ".f32", ".raw", ".ogg", ".flac", ".mp3",
              ".m4a", ".aac", ".opus", ".mp4", ".aiff", ".aif", ".npy", ".s16", ".u8")
SUB_KEYS = {"token", "boundary", "replace"}
REGEX_SUB_KEYS = {"pattern", "replace", "reason", "fixture"}
# A replacement that looks like a backreference (\1, \g<name>) is refused outright: the
# replacement is a literal string and re never interprets it (T-6832).
_BACKREF = re.compile(r"\\(?:[0-9]|g<)")
FILE_KEYS = {
    "generated": ({"path", "class"}, {"source", "rules", "note"}),
    "shadow": ({"path", "class", "shadow", "source_blob"}, {"source", "note"}),
    "overlay": ({"path", "class"}, {"note"}),
}
RULE_REPLACE_KEYS = {"find", "replace", "expect_count"}
RULE_APPEND_KEYS = {"append"}
ACCEPT_KEYS = {"source_sha", "published_tree", "published_entries", "allowlist"}
ALLOW_KEYS = {"path", "reason", "published_blob", "added_lines"}

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HEX = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_ENTRY = re.compile(r"^(100644|100755) [0-9a-f]{40}([0-9a-f]{24})? [^ ].*$")

# Protect-mask sentinels: private-use-area code points only (no digits/letters a
# sub token could match). Manifest strings and sources may not contain any.
_PUA_LO, _PUA_HI = 0xE000, 0xF8FF
_MASK_EDGE = chr(_PUA_HI)


def _mask_key(i: int) -> str:
    if i >= _PUA_HI - _PUA_LO:
        raise ManifestError("too many protect literals")
    return _MASK_EDGE + chr(_PUA_LO + i) + _MASK_EDGE


def _has_pua(s: str) -> bool:
    return any(_PUA_LO <= ord(c) <= _PUA_HI for c in s)


class ManifestError(ValueError):
    """The manifest is malformed (exit 2)."""


# Everything that is not a tree verdict is a config/usage error: exit 2, never the
# exit 1 that means "tree mismatch" (PR5's drift sweep keys on the difference).
CONFIG_ERRORS = (ManifestError, RuntimeError, OSError, ValueError, TypeError)


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

def _git(repo, *args, input_bytes=None, env=None) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args], input=input_bytes,
                          capture_output=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


class GitSource:
    """Read-only view of one commit: `git ls-tree -r` once, blobs by oid."""

    def __init__(self, repo, sha: str):
        self.repo = str(repo)
        self.sha = _git(self.repo, "rev-parse", "--verify", "--quiet",
                        f"{sha}^{{commit}}").decode().strip()
        self.object_format = _git(self.repo, "rev-parse",
                                  "--show-object-format").decode().strip()
        self._entries: dict[str, tuple[str, str, str]] = {}
        out = _git(self.repo, "ls-tree", "-r", "-z", "--full-tree", self.sha)
        for rec in out.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            mode, typ, oid = meta.decode().split(" ")
            self._entries[path.decode("utf-8")] = (mode, typ, oid)

    def entry(self, path: str):
        """(mode, oid) for a regular-file blob, None if absent; raise on odd types."""
        got = self._entries.get(path)
        if got is None:
            return None
        mode, typ, oid = got
        if typ != "blob" or mode not in FILE_MODES:
            raise ManifestError(f"{path}: unsupported git entry {mode} {typ} "
                                "(only regular files are mirrored)")
        return mode, oid

    def read_blob(self, oid: str) -> bytes:
        return _git(self.repo, "cat-file", "blob", oid)

    def paths_under(self, prefix: str):
        if prefix in ("", "."):
            return sorted(self._entries)
        prefix = prefix.rstrip("/") + "/"
        return sorted(p for p in self._entries if p.startswith(prefix))

    def root_commits(self) -> list:
        return _git(self.repo, "rev-list", "--max-parents=0",
                    self.sha).decode().split()

    def remote_url(self):
        try:
            return _git(self.repo, "remote", "get-url", "origin").decode().strip()
        except RuntimeError:
            return None


class GitConfig:
    """Mirror config (manifest dir) read from the source commit."""

    def __init__(self, src: GitSource, mirror_dir: str):
        self.src = src
        self.mirror_dir = mirror_dir.rstrip("/")
        self.label = f"{src.sha[:12]}:{self.mirror_dir}"

    def get(self, rel: str):
        got = self.src.entry(f"{self.mirror_dir}/{rel}")
        if got is None:
            return None
        mode, oid = got
        return mode, self.src.read_blob(oid)


class FsConfig:
    """Mirror config read from a directory on disk (--manifest-path)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.label = str(self.root)

    def get(self, rel: str):
        """(mode, bytes), None if absent. A symlink in ANY component of rel, or a
        path that resolves outside the root, is a config error (git mode has no
        on-disk symlink equivalent we would publish, and following one escapes
        the reviewed config)."""
        root = self.root.resolve()
        cur = self.root
        for part in Path(rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise ManifestError(f"{self.label}/{rel}: symlink in config path "
                                    f"({cur.relative_to(self.root)})")
        p = self.root / rel
        resolved = p.resolve()
        if resolved != root and root not in resolved.parents:
            raise ManifestError(f"{self.label}/{rel}: resolves outside {root}")
        if not p.is_file():
            return None
        mode = "100755" if os.stat(p).st_mode & 0o111 else "100644"
        return mode, p.read_bytes()


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def _check_keys(where: str, obj, required: set, optional: set = frozenset()):
    if not isinstance(obj, dict):
        raise ManifestError(f"{where}: expected a mapping")
    missing = required - obj.keys()
    unknown = obj.keys() - required - optional
    if missing:
        raise ManifestError(f"{where}: missing key(s) {sorted(missing)}")
    if unknown:
        raise ManifestError(f"{where}: unknown key(s) {sorted(unknown)}")


def _check_rel(where: str, path) -> None:
    if (not isinstance(path, str) or not path or path.startswith("/")
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise ManifestError(f"{where}: bad relative path {path!r}")


def _str(where: str, v, nonempty: bool = True) -> str:
    if not isinstance(v, str) or (nonempty and not v):
        raise ManifestError(f"{where}: expected a {'non-empty ' if nonempty else ''}string, "
                            f"got {v!r}")
    if _has_pua(v):
        raise ManifestError(f"{where}: private-use-area characters are reserved "
                            "(protect-mask sentinels)")
    return v


def _int(where: str, v, minimum: int) -> int:
    if type(v) is not int or v < minimum:  # noqa: E721  (bool is an int subclass: refuse it)
        raise ManifestError(f"{where}: expected an integer >= {minimum}, got {v!r}")
    return v


def _list(where: str, v, optional: bool = True) -> list:
    if v is None and optional:
        return []
    if not isinstance(v, list):
        raise ManifestError(f"{where}: expected a list, got {type(v).__name__}")
    return v


def _hex(where: str, v) -> str:
    if not isinstance(v, str) or not _HEX.match(v):
        raise ManifestError(f"{where}: full hex object id required, got {v!r}")
    return v


def _lint_glob(where: str, glob: str, kind: str = "exclude") -> None:
    first = glob.split("/", 1)[0]
    if not first or any(c in first for c in "*?["):
        raise ManifestError(f"{where}: {kind} glob {glob!r} must start with a literal path "
                            "segment (no wildcard in the first segment)")


def validate_manifest(m) -> dict:
    _check_keys("manifest", m, TOP_REQUIRED, TOP_KEYS - TOP_REQUIRED)
    if type(m["schema"]) is not int or m["schema"] != 1:  # noqa: E721
        raise ManifestError(f"manifest: unsupported schema {m['schema']!r}")
    _str("name", m["name"])
    if "published_repo" in m:
        _str("published_repo", m["published_repo"])
    external = "external_source" in m
    if external:
        ext = m["external_source"]
        _check_keys("external_source", ext, *EXTERNAL_KEYS)
        _hex("external_source.expect_root_commit", ext["expect_root_commit"])
        if "expect_remote_url" in ext:
            _str("external_source.expect_remote_url", ext["expect_remote_url"])
    if not (external and m["source_root"] == "."):
        _check_rel("source_root", m["source_root"])
    for key in ("include", "nonutf8_allow", "audio_allow"):
        if key in m and not external:
            raise ManifestError(f"{key}: only valid with external_source")
    for i, inc in enumerate(_list("include", m.get("include"))):
        _check_keys(f"include[{i}]", inc, EXCLUDE_KEYS)
        _lint_glob(f"include[{i}]", _str(f"include[{i}].glob", inc["glob"]), "include")
        _str(f"include[{i}].reason", inc["reason"])
    for key in ("nonutf8_allow", "audio_allow"):
        seen_p = set()
        for i, a in enumerate(_list(key, m.get(key))):
            _check_keys(f"{key}[{i}]", a, *BLOB_ALLOW_KEYS[key])
            _check_rel(f"{key}[{i}].path", a["path"])
            if key == "audio_allow":
                syn = a["synthetic"]
                _check_keys(f"{key}[{i}].synthetic", syn, SYNTHETIC_KEYS)
                _check_rel(f"{key}[{i}].synthetic.recipe", syn["recipe"])
                _str(f"{key}[{i}].synthetic.recipe", syn["recipe"])
                _str(f"{key}[{i}].synthetic.spec_id", syn["spec_id"])
            if key == "nonutf8_allow":
                _str(f"{key}[{i}].not_audio", a["not_audio"])
                if "upstream" in a:
                    up = a["upstream"]
                    _check_keys(f"{key}[{i}].upstream", up, UPSTREAM_KEYS)
                    for k in UPSTREAM_KEYS:
                        _str(f"{key}[{i}].upstream.{k}", up[k])
                    if re.search(r"\s", up["url"]):
                        raise ManifestError(f"{key}[{i}].upstream.url: no whitespace allowed")
                    if not _SHA256.match(up["sha256"]):
                        raise ManifestError(f"{key}[{i}].upstream.sha256: 64 lowercase hex "
                                            f"digits required, got {up['sha256']!r}")
            _hex(f"{key}[{i}].blob", a["blob"])
            _str(f"{key}[{i}].reason", a["reason"])
            if a["path"] in seen_p:
                raise ManifestError(f"{key}[{i}]: duplicate path {a['path']}")
            seen_p.add(a["path"])
    if "leak_patterns" in m:
        _check_keys("leak_patterns", m["leak_patterns"], {"file"})
        _check_rel("leak_patterns.file", m["leak_patterns"]["file"])
    globs = []
    for i, ex in enumerate(_list("exclude", m.get("exclude"))):
        _check_keys(f"exclude[{i}]", ex, EXCLUDE_KEYS)
        _lint_glob(f"exclude[{i}]", _str(f"exclude[{i}].glob", ex["glob"]))
        _str(f"exclude[{i}].reason", ex["reason"])
        globs.append(ex["glob"])
    for i, lit in enumerate(_list("protect", m.get("protect"))):
        _str(f"protect[{i}]", lit)
    for i, sub in enumerate(_list("subs", m.get("subs"))):
        _check_keys(f"subs[{i}]", sub, SUB_KEYS)
        _str(f"subs[{i}].token", sub["token"])
        _str(f"subs[{i}].replace", sub["replace"], nonempty=False)
        if sub["boundary"] not in BOUNDARIES:
            raise ManifestError(f"subs[{i}]: boundary must be one of {sorted(BOUNDARIES)}")
    for i, rs in enumerate(_list("regex_subs", m.get("regex_subs"))):
        where = f"regex_subs[{i}]"
        _check_keys(where, rs, REGEX_SUB_KEYS)
        _str(f"{where}.pattern", rs["pattern"])
        _str(f"{where}.replace", rs["replace"], nonempty=False)
        _str(f"{where}.reason", rs["reason"])
        _str(f"{where}.fixture", rs["fixture"])
        if _BACKREF.search(rs["replace"]):
            raise ManifestError(f"{where}.replace: a backreference-looking replacement "
                                "is refused; the replacement is a literal string")
        try:
            rx = re.compile(rs["pattern"])
        except re.error as exc:
            raise ManifestError(f"{where}.pattern: not a valid regex (position "
                                f"{exc.pos})") from None
        if rx.fullmatch(""):
            raise ManifestError(f"{where}.pattern: matches the empty string")
        if not rx.search(rs["fixture"]):
            raise ManifestError(f"{where}: the pattern does not match its own fixture")
        if any(mt.start() == mt.end() for mt in rx.finditer(rs["fixture"])):
            raise ManifestError(f"{where}.pattern: a zero-width match on its fixture")
    seen = set()
    for i, f in enumerate(_list("files", m["files"], optional=False)):
        if not isinstance(f, dict) or f.get("class") not in CLASSES:
            raise ManifestError(f"files[{i}]: class must be one of {CLASSES}")
        req, opt = FILE_KEYS[f["class"]]
        _check_keys(f"files[{i}] ({f.get('path')})", f, req, opt)
        _check_rel(f"files[{i}].path", f["path"])
        _str(f"files[{i}].path", f["path"])
        if f["path"] in seen:
            raise ManifestError(f"files[{i}]: duplicate path {f['path']}")
        seen.add(f["path"])
        hit = [g for g in globs if fnmatch.fnmatchcase(f["path"], g)]
        if hit:
            raise ManifestError(f"files[{i}]: path {f['path']} matches exclude glob {hit[0]!r}")
        if "note" in f:
            _str(f"files[{i}].note", f["note"])
        if "source" in f:
            _check_rel(f"files[{i}].source", f["source"])
        if f["class"] == "shadow":
            _check_rel(f"files[{i}].shadow", f["shadow"])
            _hex(f"files[{i}].source_blob", f["source_blob"])
        for j, r in enumerate(_list(f"files[{i}].rules", f.get("rules"))):
            where = f"files[{i}].rules[{j}] ({f['path']})"
            if isinstance(r, dict) and "append" in r:
                _check_keys(where, r, RULE_APPEND_KEYS)
                _str(f"{where}.append", r["append"])
            else:
                _check_keys(where, r, RULE_REPLACE_KEYS)
                _str(f"{where}.find", r["find"])
                _str(f"{where}.replace", r["replace"], nonempty=False)
                _int(f"{where}.expect_count", r["expect_count"], 1)
    try:
        allow = gate.validate_allowlist(m.get("leak_allowlist"))
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc
    for i, a in enumerate(allow):
        _check_rel(f"leak_allowlist[{i}].path", a["path"])
        _str(f"leak_allowlist[{i}].literal", a["literal"])
    acc = m.get("acceptance")
    if acc is not None:
        _check_keys("acceptance", acc, ACCEPT_KEYS)
        _hex("acceptance.source_sha", acc["source_sha"])
        _hex("acceptance.published_tree", acc["published_tree"])
        for i, ln in enumerate(_list("acceptance.published_entries",
                                     acc["published_entries"], optional=False)):
            if not isinstance(ln, str) or not _ENTRY.match(ln):
                raise ManifestError(f"acceptance.published_entries[{i}]: expected "
                                    f"'<100644|100755> <oid> <path>', got {ln!r}")
        for i, a in enumerate(_list("acceptance.allowlist", acc["allowlist"])):
            where = f"acceptance.allowlist[{i}]"
            _check_keys(where, a, ALLOW_KEYS)
            _check_rel(f"{where}.path", a["path"])
            _str(f"{where}.reason", a["reason"])
            _hex(f"{where}.published_blob", a["published_blob"])
            for k, ln in enumerate(_list(f"{where}.added_lines", a["added_lines"],
                                         optional=False)):
                _str(f"{where}.added_lines[{k}]", ln, nonempty=False)
    return m


def load_manifest_text(text: bytes, where: str) -> dict:
    try:
        m = yaml.safe_load(text.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ManifestError(f"{where}: unparseable: {exc}") from exc
    return validate_manifest(m)


def verify_identity(content: "GitSource", m: dict) -> None:
    """Hard refusal unless the content repo is the repo the manifest names (T-6831)."""
    ext = m["external_source"]
    roots = content.root_commits()
    if ext["expect_root_commit"] not in roots:
        raise ManifestError(
            f"content repo identity mismatch: expected root commit "
            f"{ext['expect_root_commit'][:12]}, {content.repo} has {[r[:12] for r in roots]}")
    want = ext.get("expect_remote_url")
    if want is not None and content.remote_url() != want:
        raise ManifestError(f"content repo identity mismatch: expected remote url "
                            f"{want!r}, origin is {content.remote_url()!r}")


def open_sources(repo, source_sha: str, mirror: str, manifest_path=None,
                 manifest_rel: str | None = None, content_repo=None, content_sha=None):
    """Return (pc GitSource, config reader, manifest, content GitSource | None).
    content is None unless the manifest has external_source; the content flags are
    required exactly then (anything else is a config error). Identity is verified here,
    before any build."""
    src = GitSource(repo, source_sha)
    if manifest_path is not None:
        manifest_path = Path(manifest_path)
        cfg = FsConfig(manifest_path.parent)
        text = manifest_path.read_bytes()
        where = str(manifest_path)
    else:
        rel = manifest_rel or MIRRORS.get(mirror)
        if rel is None:
            raise ManifestError(f"unknown mirror {mirror!r}; known: {sorted(MIRRORS)}")
        cfg = GitConfig(src, rel.rsplit("/", 1)[0])
        got = src.entry(rel)
        if got is None:
            raise ManifestError(f"no manifest {rel} at {src.sha[:12]}")
        text = src.read_blob(got[1])
        where = f"{src.sha[:12]}:{rel}"
    m = load_manifest_text(text, where)
    if m["name"] != mirror:
        raise ManifestError(f"{where}: manifest name {m['name']!r} != --mirror {mirror!r}")
    if manifest_path is not None and "external_source" in m:
        raise ManifestError(f"{where}: an external-source mirror's manifest, overlay and "
                            "shadows are read from the pantheon-config sha (--manifest-rel), "
                            "never from a working tree (--manifest-path)")
    content = None
    if "external_source" in m:
        if not (content_repo and content_sha):
            raise ManifestError(f"{where}: external_source needs --content-repo and "
                                "--content-sha")
        content = GitSource(content_repo, content_sha)
        verify_identity(content, m)
    elif content_repo or content_sha:
        raise ManifestError(f"{where}: --content-repo/--content-sha given but the "
                            "manifest has no external_source")
    return src, cfg, m, content


def open_mirror(repo, source_sha: str, mirror: str, manifest_path=None,
                manifest_rel: str | None = None):
    """Return (GitSource, config reader, manifest) of a pantheon-config mirror. An
    external-source mirror needs open_sources (it has a second pinned input)."""
    src, cfg, m, content = open_sources(repo, source_sha, mirror, manifest_path, manifest_rel)
    return src, cfg, m


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------

def apply_rules(text: str, rules, path: str, errors: list) -> str:
    for j, r in enumerate(rules or []):
        if "append" in r:
            text += r["append"]
            continue
        n = text.count(r["find"])
        if n != r["expect_count"]:
            errors.append(f"RULE {path} rules[{j}]: expect_count {r['expect_count']}, "
                          f"found {n}: {r['find'][:60]!r}")
            continue
        text = text.replace(r["find"], r["replace"])
    return text


def _spliced(text: str, rx, rep: str) -> tuple:
    """Replace every match of rx with the literal rep. Built by splicing the text between
    matches, so the output equals the input outside the matched spans BY CONSTRUCTION (no
    second pass is needed to prove it). A zero-width match would insert bytes where nothing
    matched, and a match covering a protect sentinel would delete or split a protected
    literal: both are config errors. Returns (output, number of matches)."""
    out, pos, n = [], 0, 0
    for mt in rx.finditer(text):
        if mt.start() == mt.end():
            raise ManifestError("a zero-width match (it would insert bytes "
                                "where nothing matched)")
        if _has_pua(mt.group()):
            raise ManifestError("a match spans a protected literal "
                                "(narrow the pattern)")
        out.append(text[pos:mt.start()])
        out.append(rep)
        pos, n = mt.end(), n + 1
    out.append(text[pos:])
    return "".join(out), n


# T-6856: wall-clock budget for ONE regex_subs rule over ONE file. A catastrophic or
# quadratic pattern must fail the build, not wedge it. SIGALRM cannot do this: _sre only
# checks signals in group backtracking, not in a single-repeat scan (`[a-z]+@` over a long
# run). So every rule application runs in a killable forked worker, reused across rules and
# files within one build, and killed when the budget is exceeded. Read at call time.
REGEX_BUDGET_S = 5.0
_KILL_GRACE_S = 1.0


def _die_with_parent(parent_pid: int) -> None:
    """Best-effort: SIGKILL this worker when the parent dies (Linux PR_SET_PDEATHSIG), then
    close the race where the parent died before the prctl landed. Elsewhere the pipe-EOF
    path (the parent end is closed in the child) still covers an idle worker."""
    try:
        import ctypes
        import signal
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGKILL), 0, 0, 0)  # PR_SET_PDEATHSIG = 1
    except Exception:  # noqa: BLE001  (unavailable: skip, best-effort)
        pass
    if os.getppid() != parent_pid:
        os._exit(0)


def _regex_child(conn, parent_conn=None, parent_pid=None) -> None:
    """Worker loop: (seq, pattern, replace, text) in; (seq, tag, ...) out, the seq echoed so
    the parent can reject a stale reply (no exception pickling)."""
    if parent_conn is not None:
        parent_conn.close()  # inherited by fork: closing it lets us see EOF when the parent dies
    if parent_pid is not None:
        _die_with_parent(parent_pid)
    while True:
        try:
            job = conn.recv()
        except EOFError:
            return
        if job is None:
            return
        seq, pattern, rep, text = job
        try:
            out, n = _spliced(text, re.compile(pattern), rep)
            conn.send((seq, "ok", out, n))
        except ManifestError as exc:
            conn.send((seq, "err", str(exc)))
        except Exception as exc:  # noqa: BLE001  (never leave the parent waiting)
            conn.send((seq, "err", f"internal {type(exc).__name__} in the regex worker"))


class _RegexWorker:
    def __init__(self):
        if multiprocessing.current_process().daemon:
            raise ManifestError("regex_subs need a killable worker process, which a daemonic "
                                "process cannot start; refusing to run unbounded")
        # NOTE: fork under a threaded parent (pytest-xdist) can emit a DeprecationWarning on
        # newer Pythons; the child only runs _spliced, so it is accepted here.
        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:
            raise ManifestError("regex_subs need the 'fork' multiprocessing context; "
                                "refusing to run unbounded") from None
        self._seq = 0
        self._poisoned = False
        self.conn, child = ctx.Pipe()
        self.proc = ctx.Process(target=_regex_child, args=(child, self.conn, os.getpid()),
                                daemon=True)
        self.proc.start()
        child.close()

    def alive(self) -> bool:
        return not self._poisoned and self.proc.is_alive()

    def run(self, pattern: str, rep: str, text: str, budget: float):
        """('ok', out, n) | ('err', msg) | None on timeout (caller must drop the worker).
        The budget covers pickling and transfer as well as the regex itself."""
        self._seq += 1
        seq = self._seq
        try:
            self._poisoned = True  # until a reply for THIS job is consumed
            self.conn.send((seq, pattern, rep, text))
            if not self.conn.poll(budget):
                return None
            reply = self.conn.recv()
        except (EOFError, OSError):
            raise ManifestError("the regex worker died unexpectedly") from None
        if (not isinstance(reply, tuple) or len(reply) < 2 or reply[0] != seq):
            raise ManifestError("the regex worker reply is out of sequence "
                                "(stale or mismatched); dropping the worker")
        self._poisoned = False
        return reply[1:]

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.join(_KILL_GRACE_S)
            if self.proc.is_alive():
                self.proc.kill()
                self.proc.join()
        finally:
            self.conn.close()
            self.proc.close()


_WORKER = None


def _shutdown_worker() -> None:
    global _WORKER
    w, _WORKER = _WORKER, None
    if w is not None:
        w.close()


atexit.register(_shutdown_worker)


def _apply_rule(i: int, rs: dict, text: str, path) -> tuple:
    """Apply regex_subs[i] to text in the worker; (output, matches)."""
    global _WORKER
    where_ = f" ({path})" if path else ""
    try:
        if _WORKER is None or not _WORKER.alive():
            _shutdown_worker()
            _WORKER = _RegexWorker()
        res = _WORKER.run(rs["pattern"], rs["replace"], text, REGEX_BUDGET_S)
    except ManifestError as exc:
        _shutdown_worker()
        raise ManifestError(f"regex_subs[{i}]{where_}: {exc}") from None
    except BaseException:
        # An interrupt between send and recv leaves a reply in flight: drop the worker so
        # the next job can never read this job's reply.
        _shutdown_worker()
        raise
    if res is None:
        _shutdown_worker()
        raise ManifestError(f"regex_subs[{i}]{where_}: exceeded the {REGEX_BUDGET_S}s "
                            "wall-clock budget (catastrophic or quadratic pattern? "
                            "narrow it)")
    if res[0] == "err":
        raise ManifestError(f"regex_subs[{i}]{where_}: {res[1]}")
    return res[1], res[2]


def apply_subs(text: str, protect, subs, regex_subs=None, hits=None,
               path=None) -> str:
    if _has_pua(text):
        raise ManifestError("private-use-area character in a text source "
                            "(reserved for the protect mask)")
    masks = []
    for i, lit in enumerate(protect or []):
        key = _mask_key(i)
        masks.append((key, lit))
        text = text.replace(lit, key)
    for sub in subs or []:
        pat = re.compile(BOUNDARIES[sub["boundary"]](re.escape(sub["token"])))
        rep = sub["replace"]
        text = pat.sub(lambda m, rep=rep: rep + (m.groupdict().get("ps") or ""), text)
    for i, rs in enumerate(regex_subs or []):
        text, n = _apply_rule(i, rs, text, path)
        if hits is not None:
            hits[i] = hits.get(i, 0) + n
    for key, lit in masks:
        text = text.replace(key, lit)
    if _has_pua(text):
        raise ManifestError(f"{path + ': ' if path else ''}a protect sentinel survived "
                            "in the output")
    return text


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    path: str
    mode: str
    data: bytes
    cls: str
    provenance: str


@dataclass
class BuildResult:
    entries: list = field(default_factory=list)
    errors: list = field(default_factory=list)   # exit 2
    stale: list = field(default_factory=list)    # exit 3
    leaks: list = field(default_factory=list)    # exit 4 (leak gate)
    verdict: str = ""                            # the LEAKGATE line
    object_format: str = "sha1"
    notes: list = field(default_factory=list)    # ADMITTED binary lines (external mirrors)
    upstream: list = field(default_factory=list)  # (url, sha256) of admitted upstream blobs
    synthetic: list = field(default_factory=list)  # (path, recipe, spec_id) admitted synthetic audio


def _source_path(m: dict, f: dict) -> str:
    if f.get("source"):
        return f["source"]
    root = m["source_root"].rstrip("/")
    return f["path"] if root == "." else f"{root}/{f['path']}"


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/")
    if root == ".":
        return True
    return path == root or path.startswith(root + "/")


def payload_paths(m: dict, mirror_rel: str | None = None) -> list:
    """The pantheon-config paths whose content can change this mirror's payload tree:
    source_root, every files[].source outside it (shadow / generated sources that
    live elsewhere, e.g. pinned-rules/), and the mirror config dir if it lives
    outside source_root. Sorted, de-duplicated, no path nested under another.
    The drift sweep's commit counts and the cadence report (T3) use this list as
    the git pathspec, so a payload input outside source_root is never undercounted.
    Leak-gate pattern sources are not listed: they change the verdict, not the tree."""
    root = m["source_root"].rstrip("/")
    out = {root}
    for f in m["files"]:
        s = f.get("source")
        if s and not _under(s, root):
            out.add(s)
    if mirror_rel:
        mdir = mirror_rel.rsplit("/", 1)[0] if mirror_rel.endswith(".yaml") else mirror_rel
        if not _under(mdir, root):
            out.add(mdir.rstrip("/"))
    return sorted(p for p in out if not any(q != p and _under(p, q) for q in out))


def _mp3_header(d: bytes) -> bool:
    """A real MPEG audio frame header: sync, and version/layer/bitrate/samplerate not
    reserved. A UTF-16 BOM (FF FE) is text, never a frame."""
    if len(d) < 4 or d[0] != 0xFF or (d[1] & 0xE0) != 0xE0 or d[:2] == b"\xff\xfe":
        return False
    return (((d[1] >> 3) & 3) != 1 and ((d[1] >> 1) & 3) != 0
            and (d[2] >> 4) != 0xF and ((d[2] >> 2) & 3) != 3)


def _adts(d: bytes) -> bool:
    return (len(d) >= 4 and d[0] == 0xFF and (d[1] & 0xF6) == 0xF0
            and ((d[2] >> 2) & 0xF) < 13)


_MAGIC = (
    (lambda d: d[:4] == b"RIFF" and d[8:12] == b"WAVE", "RIFF/WAVE"),
    (lambda d: d[:4] == b"RF64" and d[8:12] == b"WAVE", "RF64/WAVE"),
    (lambda d: d[:4] == b"FORM" and d[8:12] in (b"AIFF", b"AIFC"), "AIFF"),
    (lambda d: d[:4] == b"\x1a\x45\xdf\xa3", "WebM/Matroska EBML"),
    (lambda d: d[:4] == b"OggS", "Ogg"),
    (lambda d: d[:4] == b"fLaC", "FLAC"),
    (lambda d: d[4:8] == b"ftyp", "MP4/M4A ftyp"),
    (lambda d: d[:6] == b"\x93NUMPY", "NumPy .npy"),
    (lambda d: d[:3] == b"ID3", "MP3 ID3"),
    (_adts, "ADTS AAC"),
    (_mp3_header, "MP3 frame header"),
)

_PCM_WINDOW = 65536


def _predictor_ratio(xs) -> float | None:
    """Residual energy / energy of the best 2-tap linear predictor (0 = perfectly
    predictable, ~1 = unpredictable). None when there is no signal."""
    n = len(xs)
    if n < 64:
        return None
    r0 = sum(x * x for x in xs) / n
    if r0 <= 0:
        return None
    r1 = sum(xs[i] * xs[i - 1] for i in range(1, n)) / n
    r2 = sum(xs[i] * xs[i - 2] for i in range(2, n)) / n
    det = r0 * r0 - r1 * r1
    if det <= 1e-9 * r0 * r0:
        return 0.0
    a1 = (r1 * r0 - r1 * r2) / det
    a2 = (r0 * r2 - r1 * r1) / det
    return max(r0 - a1 * r1 - a2 * r2, 0.0) / r0


def _pcm_like(data: bytes) -> bool:
    """HEURISTIC, can miss audio (noise-like, very quiet, compressed, odd framing): a
    >=4 KiB blob that is not plain text, whose first 64 KiB reads as smooth samples
    under any of: int16 little- or big-endian, float32 either way (finite, mostly
    |x| <= 1), unsigned 8-bit; at byte offset 0 or 1. Smooth = a 2-tap linear predictor
    leaves under half the energy; random binary leaves about all of it. The magic and
    extension checks are the real lines; this is a net for headerless raw PCM."""
    if len(data) < 4096:
        return False
    try:
        data.decode("utf-8")
        if b"\0" not in data:
            return False
    except UnicodeDecodeError:
        pass
    win = data[:_PCM_WINDOW]
    for off in (0, 1):
        body = win[off:]
        for fmt in ("<h", ">h"):
            n = len(body) // 2
            xs = struct.unpack(f"{fmt[0]}{n}h", body[:2 * n])
            if sum(x * x for x in xs) / n >= 256:
                r = _predictor_ratio(xs)
                if r is not None and r < 0.5:
                    return True
        for fmt in ("<f", ">f"):
            n = len(body) // 4
            fs = struct.unpack(f"{fmt[0]}{n}f", body[:4 * n])
            if all(math.isfinite(x) for x in fs) \
                    and sum(1 for x in fs if abs(x) <= 1.0) >= 0.99 * n \
                    and sum(x * x for x in fs) / n > 1e-8:
                r = _predictor_ratio(fs)
                if r is not None and r < 0.5:
                    return True
    mean = sum(win) / len(win)
    u8 = [b - mean for b in win]          # unsigned 8-bit: remove the DC offset
    if sum(x * x for x in u8) / len(u8) >= 4:
        r = _predictor_ratio(u8)
        if r is not None and r < 0.5:
            return True
    return False


def detect_audio(path: str, data: bytes) -> str | None:
    """Why this blob is audio (content first, extension second), or None."""
    for test, name in _MAGIC:
        if test(data):
            return f"content {name}"
    low = path.lower()
    for ext in AUDIO_EXTS:
        if low.endswith(ext):
            return f"extension {ext}"
    if _pcm_like(data):
        return "content raw-PCM/float heuristic"
    return None


def _binary_label(data: bytes) -> str | None:
    """Why a blob is BINARY (None = plain UTF-8 text). A NUL byte makes it binary even
    when it decodes as UTF-8: BOM-less UTF-16 does, and would evade every text check."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "UTF-16 text (BOM)"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "not valid UTF-8"
    if b"\0" in data:
        return "contains a NUL byte (BOM-less UTF-16 or binary)"
    return None


# Each format check returns "ok" (well-formed, no metadata), "meta" (well-formed but it
# carries metadata/text/opaque payload neither gate reads) or None (not this type, or a
# malformed walk). Walks are strict: they must end exactly at the end of the blob.

# The ONLY PNG chunks allowed (no APNG chunks). Anything else is refused: the metadata
# kinds below as "meta" (their own message), every other type as a malformed/unknown walk.
_PNG_CHUNKS = frozenset({b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM",
                         b"sRGB", b"pHYs", b"bKGD", b"sBIT"})
_PNG_META = frozenset({b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"iCCP", b"sPLT", b"tIME"})
# Fixed payload lengths of the allowed chunks whose size the spec pins (T-6832): a chunk
# of the right type with a longer payload is a place to hide bytes.
_PNG_FIXED = {b"IHDR": 13, b"gAMA": 4, b"cHRM": 32, b"sRGB": 1, b"pHYs": 9, b"IEND": 0}
# Upper bounds for the variable-length allowed chunks (T-6832 r1); PLTE is also a multiple of 3.
_PNG_MAX = {b"bKGD": 6, b"sBIT": 4, b"tRNS": 256, b"PLTE": 768}


def _png(d: bytes) -> str | None:
    if d[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    i, meta, first, idat = 8, False, True, False
    while i + 12 <= len(d):
        ln = int.from_bytes(d[i:i + 4], "big")
        typ = d[i + 4:i + 8]
        if i + 12 + ln > len(d):
            return None
        if first and typ != b"IHDR":
            return None
        if typ == b"IHDR" and not first:
            return None               # exactly one IHDR, and it is first
        if typ in _PNG_FIXED and ln != _PNG_FIXED[typ]:
            return None
        if typ in _PNG_MAX and ln > _PNG_MAX[typ]:
            return None
        if typ == b"PLTE" and ln % 3:
            return None
        idat = idat or typ == b"IDAT"
        first = False
        if typ in _PNG_META:
            meta = True
        elif typ not in _PNG_CHUNKS:
            return None               # unknown/private chunk: an unread payload
        i += 12 + ln
        if typ == b"IEND":
            if i != len(d) or not idat:
                return None
            return "meta" if meta else "ok"
    return None


def _jpeg(d: bytes) -> str | None:
    if d[:3] != b"\xff\xd8\xff":
        return None
    n, i, meta = len(d), 2, False
    while True:
        if i + 2 > n or d[i] != 0xFF:
            return None
        while i < n and d[i] == 0xFF:
            i += 1                      # fill bytes
        if i >= n:
            return None
        mk = d[i]
        i += 1
        if mk == 0xD9:
            return None if i != n else ("meta" if meta else "ok")
        if mk == 0x00:
            return None
        if mk == 0x01 or 0xD0 <= mk <= 0xD8:
            continue
        if i + 2 > n:
            return None
        ln = int.from_bytes(d[i:i + 2], "big")
        if ln < 2 or i + ln > n:
            return None
        if mk == 0xE0 and d[i + 2:i + ln][:5] not in (b"JFIF\x00", b"JFXX\x00"):
            return None                 # APP0 must be JFIF or JFXX (T-6832)
        if mk == 0xEE and (d[i + 2:i + ln][:5] != b"Adobe" or ln != 14):
            return None                 # APP14 must be Adobe, 12 payload bytes (T-6832)
        if mk == 0xE0 and d[i + 2:i + ln][:5] == b"JFIF\x00":
            # JFIF 1.02: 14 payload bytes (JFIF\0, version 2, units 1, densities 4,
            # Xthumb, Ythumb at payload offsets 12, 13) + 3*Xthumb*Ythumb (T-6856)
            if ln < 16 or ln != 16 + 3 * d[i + 2 + 12] * d[i + 2 + 13]:
                return None
            if d[i + 2 + 12] * d[i + 2 + 13]:
                meta = True             # an embedded thumbnail is an unvetted image
        if mk == 0xE0 and d[i + 2:i + ln][:5] == b"JFXX\x00":
            meta = True                 # JFXX carries an embedded thumbnail: metadata
        if mk == 0xFE or (0xE1 <= mk <= 0xEF and mk != 0xEE):
            meta = True                 # COM and every APPn but APP0 (JFIF), APP14 (Adobe)
        i += ln
        if mk == 0xDA:                  # entropy-coded data up to the next real marker
            while True:
                j = d.find(b"\xff", i)
                if j < 0 or j + 1 >= n:
                    return None
                if d[j + 1] == 0x00 or 0xD0 <= d[j + 1] <= 0xD7:
                    i = j + 2
                    continue
                i = j
                break


def _gif_blocks(d: bytes, i: int):
    """The index just past the data sub-block chain starting at d[i] (it ends at the
    0-length terminator), or None when the chain runs off the end."""
    while True:
        if i >= len(d):
            return None
        ln = d[i]
        i += 1
        if ln == 0:
            return i
        i += ln


def _gif(d: bytes) -> str | None:
    if d[:6] not in (b"GIF87a", b"GIF89a") or len(d) < 14:
        return None
    flags = d[10]
    i = 13 + (3 * (1 << ((flags & 7) + 1)) if flags & 0x80 else 0)
    meta = False
    while i < len(d):
        b = d[i]
        if b == 0x3B:
            return None if i + 1 != len(d) else ("meta" if meta else "ok")
        if b == 0x21:                                   # extension
            if i + 2 > len(d):
                return None
            label = d[i + 1]
            i += 2
            if label == 0xFF:                           # application extension
                if i >= len(d) or d[i] != 11 or i + 12 > len(d):
                    return None
                if d[i + 1:i + 12] != b"NETSCAPE2.0":
                    meta = True
            elif label in (0xFE, 0x01):                 # comment, plain text
                meta = True
            elif label != 0xF9:                         # only graphic control is benign
                return None
            i = _gif_blocks(d, i)
            if i is None:
                return None
        elif b == 0x2C:                                 # image descriptor
            if i + 10 > len(d):
                return None
            lf = d[i + 9]
            i += 10 + (3 * (1 << ((lf & 7) + 1)) if lf & 0x80 else 0)
            i += 1                                      # LZW minimum code size
            i = _gif_blocks(d, i)
            if i is None:
                return None
        else:
            return None
    return None


_WEBP_CHUNKS = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF"})
_WEBP_META = frozenset({b"EXIF", b"XMP ", b"ICCP"})


def _webp(d: bytes) -> str | None:
    if d[:4] != b"RIFF" or d[8:12] != b"WEBP" or int.from_bytes(d[4:8], "little") != len(d) - 8:
        return None
    i, meta = 12, False
    while i + 8 <= len(d):
        typ = d[i:i + 4]
        ln = int.from_bytes(d[i + 4:i + 8], "little")
        if typ in _WEBP_META:
            meta = True
        elif typ not in _WEBP_CHUNKS:
            return None
        i += 8 + ln + (ln & 1)
        if i > len(d):
            return None
    return None if i != len(d) else ("meta" if meta else "ok")


def _ico(d: bytes) -> str | None:
    """ICO: the directory must account for every byte. An embedded PNG is REFUSED
    (simpler than walking it; strip or convert it, or admit by upstream identity)."""
    if len(d) < 22 or d[:4] != b"\x00\x00\x01\x00":
        return None
    n = int.from_bytes(d[4:6], "little")
    if not 1 <= n <= 255 or len(d) < 6 + 16 * n:
        return None
    end = 6 + 16 * n
    for k in range(n):
        base = 6 + 16 * k
        size = int.from_bytes(d[base + 8:base + 12], "little")
        off = int.from_bytes(d[base + 12:base + 16], "little")
        if d[base + 3] != 0 or off < 6 + 16 * n or off + size > len(d):
            return None
        if d[off:off + 8] == b"\x89PNG\r\n\x1a\n":
            return None
        end = max(end, off + size)
    return "ok" if end == len(d) else None


# The ONLY binary types nonutf8_allow can admit without upstream identity. What each check
# actually verifies (it is a structural gate, NOT a full parse; image/font payload bytes
# are not decoded):
#   PNG   chunk list walked to IEND from IHDR, ending exactly at the end of the file;
#         only the _PNG_CHUNKS set; tEXt/zTXt/iTXt/eXIf/iCCP/sPLT/tIME refused as metadata;
#         one IHDR (first), at least one IDAT, bKGD<=6, sBIT<=4, tRNS<=256, PLTE<=768
#         and a multiple of 3, and fixed lengths: IHDR 13, gAMA 4, cHRM 32, sRGB 1, pHYs 9,
#         IEND 0 (a chunk that is the right type with a payload to smuggle is refused)
#   JPEG  marker walk to EOI incl. entropy data, no trailing bytes; COM and every APPn
#         except APP0 (JFIF) and APP14 (Adobe) refused as metadata; APP0 must start
#         JFIF\0 or JFXX\0 (JFXX is refused as metadata), a JFIF APP0 must be exactly
#         16 + 3*Xthumb*Ythumb long (a non-zero thumbnail is refused as metadata), and
#         APP14 must be Adobe with exactly 12 payload bytes, else the walk is refused
#   GIF   block walk to the trailer; comment/plain-text/non-NETSCAPE application
#         extensions refused as metadata
#   WebP  RIFF size + chunk list; EXIF/XMP/ICCP refused as metadata; unknown chunks refused
#   ICO   directory accounts for every byte; embedded PNG refused
# Fonts (WOFF, WOFF2, TTF, OTF) are NOT on this list (T-6832, Recovery D15): the compressed
# tables are opaque, the sfnt tables are not walked, and fonts are third-party, so they
# enter only by `upstream` sha256 identity.
# Archives/compressed containers are never on this list (see _OPAQUE).
_NON_AUDIO = (
    ("PNG", _png), ("JPEG", _jpeg), ("GIF", _gif), ("WebP", _webp), ("ICO", _ico),
)


def _classify(data: bytes) -> tuple:
    for name, fn in _NON_AUDIO:
        r = fn(data)
        if r:
            return name, r
    return None, None


# Archives and compressed containers are OPAQUE to the audio vet and the leak gate (a WAV
# or a pattern hit inside deflate is invisible), so they are never positively identified
# as safe: they enter only by `upstream` sha256 identity. PDF streams are deflate too.
_OPAQUE = (
    b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"%PDF-", b"BZh",
    b"\xfd7zXZ\x00", b"7z\xbc\xaf\x27\x1c", b"\x28\xb5\x2f\xfd",
)


def opaque_container(data: bytes) -> bool:
    return data.startswith(_OPAQUE) or data[257:262] == b"ustar"


def identify_binary(data: bytes) -> str | None:
    """The known non-audio type this blob positively is (well-formed, no metadata), or
    None (unidentified, malformed, or carrying metadata)."""
    name, r = _classify(data)
    return name if r == "ok" else None


def metadata_binary(data: bytes) -> str | None:
    """The known type of a well-formed blob that CARRIES metadata, else None."""
    name, r = _classify(data)
    return name if r == "meta" else None


class _BlobAllow:
    """Exact (path, blob sha) allowlist with used/moved accounting."""

    def __init__(self, entries, key: str):
        self.key = key
        self.by_path = {a["path"]: a for a in entries or []}
        self.used: set = set()
        self.synth = None          # audio_allow only: the _Synth recipe checker
        self.admitted: set = set()  # paths admitted by an audio_allow entry

    def admits(self, path: str, oid: str, errors: list) -> bool:
        a = self.by_path.get(path)
        if a is None:
            return False
        self.used.add(path)
        if a["blob"] != oid:
            errors.append(f"{self.key} {path}: blob sha moved (entry {a['blob']}, now {oid})")
            return False
        return True

    def unused(self, errors: list) -> None:
        for path in sorted(self.by_path.keys() - self.used):
            errors.append(f"{self.key} {path}: unused entry (no such vetted blob); remove it")


_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,})([^`]*)$")
_FENCE_CLOSE = re.compile(r"^[ \t]{0,3}(`{3,})[ \t]*$")


def _digest_blocks(text: str) -> list:
    """Bodies of the TOP-LEVEL ```synthetic-sha256 fences. Lines are split on "\\n" only,
    so a CRLF file does not match (refused, as before). A fence inside another, longer
    or equal, open fence is content, not a block; an unterminated block is dropped."""
    blocks, state = [], None          # state: (fence length, is digest block, lines)
    for ln in text.split("\n"):
        if state is None:
            m = _FENCE_LINE.match(ln)
            if m:
                state = (len(m[1]), m[2].strip(" \t") == "synthetic-sha256", [])
        else:
            c = _FENCE_CLOSE.match(ln)
            if c and len(c[1]) >= state[0]:
                if state[1]:
                    blocks.append("\n".join(state[2]))
                state = None
            else:
                state[2].append(ln)
    return blocks


def parse_recipe(path: str, text: str) -> dict:
    """spec_id -> sha256 from a recipe (raises ValueError). Two formats only:
    JSON (path ends .json): a top-level list, or an object with a "clips" list, of
    objects {id | spec_id, sha256}; any other file: one or more fenced blocks
        ```synthetic-sha256
        <spec_id> <sha256>
        ```
    (one "<spec_id> <64 lowercase hex>" per line). A repeated id with two different
    digests is an error."""
    table: dict = {}

    def put(spec_id, digest):
        if not isinstance(spec_id, str) or not spec_id or not isinstance(digest, str) \
                or not _SHA256.match(digest):
            raise ValueError(f"{path}: bad spec_id/sha256 pair {spec_id!r}")
        if table.setdefault(spec_id, digest) != digest:
            raise ValueError(f"{path}: spec_id {spec_id!r} has two different digests")

    if path.lower().endswith(".json"):
        doc = json.loads(text)
        items = doc if isinstance(doc, list) else doc.get("clips") if isinstance(doc, dict) \
            else None
        if not isinstance(items, list):
            raise ValueError(f"{path}: expected a top-level list or a \"clips\" list")
        for o in items:
            if not isinstance(o, dict):
                raise ValueError(f"{path}: list entry is not an object")
            put(o.get("id", o.get("spec_id")), o.get("sha256"))
    else:
        blocks = _digest_blocks(text)
        if not blocks:
            raise ValueError(f"{path}: no ```synthetic-sha256 block")
        for blk in blocks:
            for ln in blk.splitlines():
                if ln.strip():
                    parts = ln.split()
                    if len(parts) != 2:
                        raise ValueError(f"{path}: bad synthetic-sha256 line {ln!r}")
                    put(parts[0], parts[1])
    if not table:
        raise ValueError(f"{path}: the digest list is empty")
    return table


class _Synth:
    """Synthetic-audio admission (Recovery D15 round 2). An audio_allow entry names a
    `recipe`: a UTF-8 text file of the CONTENT repo at the content sha that is itself an
    included (or files[] generated, rule-free), non-excluded, SHIPPED payload file. An
    overlay or shadow never counts. Its digest list must map the entry's spec_id to the
    sha256 of the blob's bytes; a missing id or a mismatch is fatal."""

    def __init__(self, content: "GitSource", m: dict):
        self.content = content
        self.root = m["source_root"].rstrip("/")
        self.gen = {_source_path(m, f) for f in m["files"]
                    if f["class"] == "generated" and not f.get("rules")}
        self.inc = [e["glob"] for e in m.get("include") or []]
        self.exc = [e["glob"] for e in m.get("exclude") or []]
        self.tables: dict = {}

    def _table(self, rp: str):
        """(table, error message) for the recipe at content path rp."""
        if rp in self.tables:
            return self.tables[rp]
        got = None
        try:
            got = self.content.entry(rp)
        except ManifestError as exc:
            self.tables[rp] = (None, str(exc))
            return self.tables[rp]
        if got is None:
            res = (None, f"recipe {rp} is not in the content repo at the content sha "
                         "(an overlay or shadow recipe does not count)")
        else:
            rel = rp if self.root == "." else rp[len(self.root) + 1:]
            under = self.root == "." or rp.startswith(self.root + "/")
            shipped = under and (rp in self.gen or (
                any(fnmatch.fnmatchcase(rel, g) for g in self.inc)
                and not any(fnmatch.fnmatchcase(rel, g) for g in self.exc)))
            data = self.content.read_blob(got[1])
            if not shipped:
                res = (None, f"recipe {rp} is not an included, shipped payload file "
                             "(excluded, unclassified or not under source_root)")
            elif _binary_label(data):
                res = (None, f"recipe {rp} is not UTF-8 text")
            else:
                try:
                    res = (parse_recipe(rp, data.decode("utf-8")), None)
                except ValueError as exc:   # includes json.JSONDecodeError
                    res = (None, f"recipe {rp}: {exc}")
        self.tables[rp] = res
        return res

    def check(self, path: str, data: bytes, entry: dict, res: "BuildResult") -> bool:
        rp, spec = entry["synthetic"]["recipe"], entry["synthetic"]["spec_id"]
        table, err = self._table(rp)
        if table is None:
            res.errors.append(f"AUDIO {path}: synthetic recipe refused: {err}")
            return False
        want = table.get(spec)
        if want is None:
            res.errors.append(f"AUDIO {path}: spec_id {spec!r} is not in recipe {rp}")
            return False
        got = hashlib.sha256(data).hexdigest()
        if got != want:
            res.errors.append(f"AUDIO {path}: sha256 mismatch against recipe {rp} spec_id "
                              f"{spec!r} (recipe {want}, bytes {got})")
            return False
        res.notes.append(f"ADMITTED-SYNTHETIC {path} recipe={rp} spec_id={spec}")
        res.synthetic.append((path, rp, spec))
        return True


def _allows(m: dict, content) -> tuple:
    """(audio, nonutf) allowlists of an external mirror; audio carries the recipe checker."""
    audio = _BlobAllow(m.get("audio_allow"), "AUDIO")
    if content is not None:
        audio.synth = _Synth(content, m)
    return audio, _BlobAllow(m.get("nonutf8_allow"), "NON-UTF-8")


def _vet(path: str, oid: str, data: bytes, audio: _BlobAllow, nonutf: _BlobAllow,
         res: "BuildResult") -> str | None:
    """Vet one blob of an external mirror (content, overlay or shadow): audio first,
    then binary (non-UTF-8 or any NUL). Returns "text", "binary" (admitted, ships
    byte-exact) or None (rejected, error appended to res.errors). A binary is admitted
    only by a nonutf8_allow entry (exact path + blob sha) AND either its sha256 equals
    the entry's `upstream.sha256` (UPSTREAM IDENTITY) or its content positively
    identifies as a listed non-audio type (never an archive or compressed container: those
    are opaque to the gate). Otherwise it is fatal whatever the
    allowlists say: there is no attestation-only path. Audio is admitted only by an
    audio_allow entry whose synthetic recipe vouches for the exact bytes (see _Synth)."""
    errors = res.errors
    why = detect_audio(path, data)
    if why:
        if not audio.admits(path, oid, errors):
            if path not in audio.by_path:
                errors.append(f"AUDIO {path}: {why}; allowlist by path + blob sha + a "
                              "synthetic recipe, or exclude it")
            return None
        # audio_allow alone admits (binary or text); nonutf8_allow can never admit audio.
        if audio.synth is None or not audio.synth.check(path, data, audio.by_path[path], res):
            return None
        audio.admitted.add(path)
        return "binary" if _binary_label(data) else "text"
    label = _binary_label(data)
    if label is None:
        return "text"
    entry = nonutf.by_path.get(path)
    up = entry.get("upstream") if entry else None
    if up:
        if not nonutf.admits(path, oid, errors):
            return None
        got = hashlib.sha256(data).hexdigest()
        if got != up["sha256"]:
            errors.append(f"NON-UTF-8 {path}: upstream sha256 mismatch (entry "
                          f"{up['sha256']}, bytes {got}) for {up['url']}")
            return None
        res.notes.append(f"ADMITTED {path}: upstream binary; url: {up['url']}; sha256: "
                         f"{got}; license: {up['license']}; not_audio: {entry['not_audio']}")
        res.upstream.append((up["url"], got))
        return "binary"
    kind = identify_binary(data)
    if kind is None:
        nonutf.used.add(path)
        if metadata_binary(data):
            errors.append(f"NON-UTF-8 {path}: {label}; image metadata present (EXIF/text "
                          "chunk): strip it in the content repo or admit by upstream identity")
        elif opaque_container(data):
            errors.append(f"NON-UTF-8 {path}: {label}; archive/compressed container: content "
                          "is opaque to the gate; exclude it, or admit by upstream identity")
        else:
            errors.append(f"NON-UTF-8 {path}: {label}; unidentified binary: exclude it or "
                          "add a positively-identified type with a ticket; may be audio; if "
                          "so it also needs audio_allow")
        return None
    if nonutf.admits(path, oid, errors):
        res.notes.append(f"ADMITTED {path}: {kind} binary; not_audio: {entry['not_audio']}")
        return "binary"
    if path not in nonutf.by_path:
        errors.append(f"NON-UTF-8 {path}: {label}; identified {kind}, not allowlisted: add "
                      "a nonutf8_allow entry (path + blob sha + not_audio) or exclude it; "
                      "may be audio; if so it also needs audio_allow")
    return None


def build(src: GitSource, cfg, m: dict, gate_src: GitSource | None = None,
          content: GitSource | None = None) -> BuildResult:
    """See _build. Always reaps the regex worker (T-6856), also on an exception."""
    try:
        return _build(src, cfg, m, gate_src, content)
    finally:
        _shutdown_worker()


def _build(src: GitSource, cfg, m: dict, gate_src: GitSource | None = None,
           content: GitSource | None = None) -> BuildResult:
    """Build the payload, then run the leak gate over ALL of it (never optional).
    gate_src: where pattern sources b-e are read; default the source commit. Only
    the frozen-input acceptance tests pass another (their source sha predates the
    gate)."""
    res = BuildResult(object_format=src.object_format)
    csrc = content or src          # where CONTENT is read (T-6831); config is always src
    ext = content is not None
    audio, nonutf = _allows(m, content)
    recipes = {a["synthetic"]["recipe"] for a in m.get("audio_allow") or []}
    claimed = set()
    hits: dict = {}                # regex_subs index -> total matches over the build
    for f in m["files"]:
        path, cls = f["path"], f["class"]
        if cls == "overlay":
            got = cfg.get(f"overlay/{path}")
            if got is None:
                res.errors.append(f"MISSING overlay {cfg.label}/overlay/{path}")
                continue
            if ext and _vet(path, blob_oid(got[1], res.object_format), got[1], audio, nonutf,
                            res) is None:
                continue
            res.entries.append(Entry(path, got[0], got[1], cls, f"overlay/{path}"))
            continue
        spath = _source_path(m, f)
        claimed.add(spath)
        if cls == "shadow":
            got = cfg.get(f["shadow"])
            if got is None:
                res.errors.append(f"MISSING shadow {cfg.label}/{f['shadow']} (for {path})")
                continue
            sentry = csrc.entry(spath)
            if sentry is None:
                res.stale.append(f"STALE {path}: source {spath} is gone "
                                 f"(pinned {f['source_blob']})")
            elif sentry[1] != f["source_blob"]:
                res.stale.append(f"STALE {path}: source {spath} is {sentry[1]}, "
                                 f"shadow pinned to {f['source_blob']}")
            if ext and _vet(path, blob_oid(got[1], res.object_format), got[1], audio, nonutf,
                            res) is None:
                continue
            res.entries.append(Entry(path, got[0], got[1], cls, f["shadow"]))
            continue
        sentry = csrc.entry(spath)
        if sentry is None:
            res.errors.append(f"MISSING source {spath} (for {path})")
            continue
        raw = csrc.read_blob(sentry[1])
        if ext:
            kind = _vet(spath, sentry[1], raw, audio, nonutf, res)
            if kind is None:
                continue
            if kind == "binary":
                if f.get("rules"):
                    res.errors.append(f"RULES {path}: a binary blob cannot take rules")
                else:
                    res.entries.append(Entry(path, sentry[0], raw, cls, spath))
                continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            res.errors.append(f"NOT UTF-8 {spath}")
            continue
        n_err = len(res.errors)
        text = apply_rules(text, f.get("rules"), path, res.errors)
        if len(res.errors) != n_err:
            continue
        text = apply_subs(text, m.get("protect"), m.get("subs"), m.get("regex_subs"), hits,
                          path=spath)
        if ext and not _unchanged(spath, raw, text.encode("utf-8"), audio, recipes, res):
            continue
        res.entries.append(Entry(path, sentry[0], text.encode("utf-8"), cls, spath))
    # Default-deny coverage: every blob under source_root is claimed or excluded.
    root = m["source_root"].rstrip("/")
    globs = [e["glob"] for e in m.get("exclude") or []]
    incs = [e["glob"] for e in m.get("include") or []]

    def relpath(p):
        return p if root == "." else p[len(root) + 1:]

    for p in csrc.paths_under(root):
        rel = relpath(p)
        inc = [g for g in incs if fnmatch.fnmatchcase(rel, g)]
        if p in claimed:
            if inc:
                res.errors.append(f"OVERLAP {p}: a files[] path also matches include {inc[0]!r}")
            continue
        exc = any(fnmatch.fnmatchcase(rel, g) for g in globs)
        if inc and exc:
            res.errors.append(f"OVERLAP {p}: matches include {inc[0]!r} and an exclude glob")
        elif inc:
            _include_blob(csrc, m, p, rel, audio, nonutf, res, recipes, hits)
        elif not exc:
            where = "files[], include[] or exclude[]" if ext else "files[] or exclude[]"
            res.errors.append(f"UNCLASSIFIED {p}: add it to {where}")
    if ext:
        audio.unused(res.errors)
        nonutf.unused(res.errors)
    res.entries.sort(key=lambda e: e.path)
    if not res.errors:
        for i in range(len(m.get("regex_subs") or [])):
            if not hits.get(i):
                res.notes.append(f"WARN regex_subs[{i}]: matched nothing in this build")
        run_gate(res, src, cfg, m, gate_src or src, content=content)
    return res


def _unchanged(p: str, raw: bytes, out: bytes, audio, recipes, res) -> bool:
    """Synthetic admission vouches for the ORIGINAL bytes: protect/subs/rules must not
    change an audio_allow-admitted blob or a file used as a synthetic recipe."""
    if out == raw:
        return True
    ok = True
    if p in audio.admitted:
        res.errors.append(f"AUDIO {p}: protect/subs/rules would change this audio_allow-"
                          "admitted blob; the recipe vouches for the original bytes")
        ok = False
    if p in recipes:
        res.errors.append(f"RECIPE {p}: protect/subs/rules would change this synthetic "
                          "recipe; its digest list must ship byte-exact")
        ok = False
    return ok


def _include_blob(csrc, m: dict, p: str, rel: str, audio, nonutf, res, recipes=(),
                  hits=None) -> None:
    """One blob matched by an include glob: vet it, then copy it (T-6831)."""
    got = csrc.entry(p)
    mode, oid = got
    data = csrc.read_blob(oid)
    kind = _vet(p, oid, data, audio, nonutf, res)
    if kind is None:
        return
    if kind == "binary":   # identified, allowlisted: ships byte-exact, no subs
        res.entries.append(Entry(rel, mode, data, "include", p))
        return
    text = apply_subs(data.decode("utf-8"), m.get("protect"), m.get("subs"),
                      m.get("regex_subs"), hits, path=p)
    if not _unchanged(p, data, text.encode("utf-8"), audio, recipes, res):
        return
    res.entries.append(Entry(rel, mode, text.encode("utf-8"), "include", p))


def _tool_id() -> str:
    here = Path(__file__).resolve().parent
    return ",".join(blob_oid((here / n).read_bytes())[:12]
                    for n in ("build_harness_mirror.py", "mirror_leak_gate.py"))


def load_gate_patterns(gate_src: GitSource, cfg, extra_rel: str | None = None
                       ) -> "gate.PatternSet":
    def read_source(rel):
        got = gate_src.entry(rel)
        return None if got is None else gate_src.read_blob(got[1])

    def read_config(rel):
        got = cfg.get(rel)
        return None if got is None else got[1]

    return gate.load_patterns(read_source, read_config, extra_rel)


# Every kind of finding line the build and the scan print besides leak lines (T-6832).
# A line that starts with none of these is withheld whole (fail closed), so a new message
# kind cannot print a path-name hit by being unknown to the scrubber.
FINDING_PREFIXES = ("STALE ", "AUDIO ", "NON-UTF-8 ", "NOT UTF-8 ", "MISSING ", "OVERLAP ",
                    "RECIPE ", "RULE", "UNCLASSIFIED ", "ADMITTED", "WARN ", "LEAKGATE ",
                    "tree mismatch")
UNRECOGNISED_FINDING = "<finding withheld: unrecognised report line>"


def scrub_finding_lines(lines, withheld) -> list:
    """Non-leak finding lines (STALE, tree mismatch, vet diagnostics, ADMITTED notes) with
    every withheld path (a path that is itself a pattern hit) replaced; a line of an
    unknown kind is withheld whole."""
    return [gate.scrub_paths(ln, withheld) if ln.startswith(FINDING_PREFIXES)
            else UNRECOGNISED_FINDING for ln in lines]


def redact_output(res: BuildResult) -> None:
    """T-4821: rewrite res for printing. Leak findings become class + path:line
    (unrecognised lines withheld whole), and every path-name-hit path is scrubbed
    from the error, STALE and ADMITTED lines too (T-6832). res.verdict is never
    touched. CLI only: library callers (the sweep) redact the raw findings themselves."""
    if not res.leaks:
        return
    res.leaks, withheld = gate.redact_leak_lines(res.leaks)
    res.errors = scrub_finding_lines(res.errors, withheld)
    res.stale = scrub_finding_lines(res.stale, withheld)
    res.notes = scrub_finding_lines(res.notes, withheld)


def run_gate(res: BuildResult, src: GitSource, cfg, m: dict, gate_src: GitSource,
             files=None, content: GitSource | None = None) -> None:
    """Scan the output (or `files`, for `scan --tree`); fill res.leaks/verdict.
    A missing or unusable pattern source is a config error (exit 2)."""
    try:
        ps = load_gate_patterns(gate_src, cfg, (m.get("leak_patterns") or {}).get("file"))
    except gate.GateSourceError as exc:
        res.errors.append(f"LEAKGATE {exc}")
        return
    if files is None:
        files = [(e.path, e.data) for e in res.entries]
        tree = tree_sha(listing_of(res.entries, res.object_format), res.object_format)
    else:
        files, tree = files
    g = gate.scan(files, ps, m.get("leak_allowlist") or [])
    res.leaks = g.leaks
    pin = ((content.sha, m["external_source"]["expect_root_commit"])
           if content is not None else None)
    res.verdict = gate.verdict(g, ps, m["name"], src.sha, tree, _tool_id(), pin,
                               sorted(set(res.upstream)),
                               len(set(res.synthetic)) if content is not None else None)


# ---------------------------------------------------------------------------
# Git object hashing (pure Python) and object writing
# ---------------------------------------------------------------------------

def _hash_object(kind: str, body: bytes, fmt: str = "sha1") -> str:
    h = hashlib.new("sha1" if fmt == "sha1" else "sha256")
    h.update(f"{kind} {len(body)}\0".encode() + body)
    return h.hexdigest()


def blob_oid(data: bytes, fmt: str = "sha1") -> str:
    return _hash_object("blob", data, fmt)


def _nest(listing):
    """[(mode, oid, path)] -> nested {name: (mode, oid) | dict}."""
    root: dict = {}
    for mode, oid, path in listing:
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ManifestError(f"path collision at {path}")
        if parts[-1] in node:
            raise ManifestError(f"duplicate path {path}")
        node[parts[-1]] = (mode, oid)
    return root


def _tree_records(node: dict, fmt: str, emit):
    """Serialize a nested node in git order; emit(body) returns the tree oid."""
    items = []
    for name, val in node.items():
        if isinstance(val, dict):
            items.append((name.encode() + b"/", "40000", name,
                          _tree_records(val, fmt, emit)))
        else:
            items.append((name.encode(), val[0], name, val[1]))
    items.sort(key=lambda t: t[0])
    body = b"".join(f"{mode} {name}".encode() + b"\0" + bytes.fromhex(oid)
                    for _, mode, name, oid in items)
    return emit(body, items)


def tree_sha(listing, fmt: str = "sha1") -> str:
    return _tree_records(_nest(listing), fmt,
                         lambda body, _items: _hash_object("tree", body, fmt))


def listing_of(entries, fmt: str = "sha1"):
    return [(e.mode, blob_oid(e.data, fmt), e.path) for e in entries]


def write_tree(entries, object_repo, fmt: str = "sha1") -> str:
    """Write blobs + trees as loose objects into object_repo (no index, no refs)."""
    listing = []
    for e in entries:
        oid = _git(object_repo, "hash-object", "-w", "--no-filters", "--stdin",
                   input_bytes=e.data).decode().strip()
        listing.append((e.mode, oid, e.path))

    def emit(_body, items):
        lines = "".join(f"{mode} {'tree' if mode == '40000' else 'blob'} {oid}\t{name}\n"
                        for _, mode, name, oid in items)
        return _git(object_repo, "mktree", input_bytes=lines.encode()).decode().strip()

    written = _tree_records(_nest(listing), fmt, emit)
    computed = tree_sha(listing, fmt)
    if written != computed:
        raise RuntimeError(f"mktree {written} != computed tree {computed}")
    return written


# ---------------------------------------------------------------------------
# Check / diff
# ---------------------------------------------------------------------------

def parse_entries(lines):
    out = []
    for ln in lines:
        mode, oid, path = ln.split(" ", 2)
        out.append((mode, oid, path))
    return out


def _ls_tree(repo, treeish):
    out = _git(repo, "ls-tree", "-r", "-z", "--full-tree", treeish)
    listing = []
    for rec in out.split(b"\0"):
        if rec:
            meta, path = rec.split(b"\t", 1)
            mode, _typ, oid = meta.decode().split(" ")
            listing.append((mode, oid, path.decode("utf-8")))
    return listing


def _without_lines(data: bytes, lines) -> bytes:
    text = data.decode("utf-8")
    for ln in lines:
        needle = ln + "\n"
        idx = text.find(needle)
        if idx < 0 or (idx > 0 and text[idx - 1] != "\n"):
            return b""
        text = text[:idx] + text[idx + len(needle):]
    return text.encode("utf-8")


def fail_verdict(verdict: str, reason: str) -> str:
    """A rejected input must never carry a PASS verdict (T-6831): the LEAKGATE line
    reports the leak scan only, so when anything else rejects, mark it FAIL + reason."""
    if verdict.startswith("LEAKGATE PASS"):
        return "LEAKGATE FAIL" + verdict[len("LEAKGATE PASS"):] + f" reason={reason}"
    return verdict


def check(res: BuildResult, m: dict, expect_tree: str | None = None,
          against_repo=None) -> tuple[int, list]:
    """Compare a build with the expected tree. Returns (exit code, report lines).
    External mirrors never get a PASS verdict line with a non-zero code."""
    code, report = _check(res, m, expect_tree, against_repo)
    if code != EXIT_OK and "external_source" in m:
        why = {EXIT_MISMATCH: "tree-mismatch", EXIT_STALE: "stale"}.get(code, "rejected")
        report = [fail_verdict(ln, why) for ln in report]
    return code, report


def _check(res: BuildResult, m: dict, expect_tree: str | None = None,
           against_repo=None) -> tuple[int, list]:
    report = list(res.errors) + list(res.stale) + list(res.notes)
    if res.errors:
        return EXIT_CONFIG, report
    report += list(res.leaks) + [res.verdict]
    if res.leaks:
        return EXIT_LEAK, report
    if res.stale:
        return EXIT_STALE, report
    fmt = res.object_format
    acc = m.get("acceptance") or {}
    if expect_tree is None:
        expect_tree = acc.get("published_tree")
        if expect_tree is None:
            return EXIT_CONFIG, report + ["no --expect-tree and no acceptance.published_tree"]
    allow = {}
    got_listing = listing_of(res.entries, fmt)
    got_tree = tree_sha(got_listing, fmt)
    if expect_tree == acc.get("published_tree"):
        expected = parse_entries(acc["published_entries"])
        fixture = tree_sha(expected, fmt)
        if fixture != expect_tree:
            return EXIT_CONFIG, report + [
                f"FIXTURE acceptance.published_entries hash to {fixture}, not {expect_tree}"]
        allow = {a["path"]: a for a in acc.get("allowlist") or []}
    elif got_tree == expect_tree:
        return EXIT_OK, report + [f"OK tree {got_tree}"]
    else:
        expected = _ls_tree(against_repo, expect_tree)
    if got_tree == expect_tree and not allow:
        return EXIT_OK, report + [f"OK tree {got_tree}"]
    exp_map = {p: (mode, oid) for mode, oid, p in expected}
    got_map = {p: (mode, oid) for mode, oid, p in got_listing}
    data = {e.path: e.data for e in res.entries}
    code = EXIT_OK
    for path in sorted(exp_map.keys() | got_map.keys()):
        if exp_map.get(path) == got_map.get(path):
            continue
        a = allow.get(path)
        if a and path in exp_map and path in got_map \
                and exp_map[path][0] == got_map[path][0] \
                and exp_map[path][1] == a["published_blob"] \
                and blob_oid(_without_lines(data[path], a["added_lines"]), fmt) \
                == a["published_blob"]:
            report.append(f"ALLOWLISTED {path}: {a['reason']}")
            continue
        code = EXIT_MISMATCH
        if path not in exp_map:
            report.append(f"MISMATCH {path}: not in expected tree")
        elif path not in got_map:
            report.append(f"MISMATCH {path}: missing from build")
        else:
            report.append(f"MISMATCH {path}: expected {exp_map[path][0]} {exp_map[path][1][:12]}"
                          f", built {got_map[path][0]} {got_map[path][1][:12]}"
                          + (" (allowlist entry does not hold)" if a else ""))
    for path in sorted(allow.keys() - (exp_map.keys() & got_map.keys())):
        code = EXIT_MISMATCH
        report.append(f"ALLOWLIST {path}: entry names no path in both trees")
    for path, a in sorted(allow.items()):
        if path in exp_map and exp_map.get(path) == got_map.get(path):
            code = EXIT_MISMATCH
            report.append(f"ALLOWLIST {path}: unused (build matches); remove the entry")
    report.append(f"{'OK' if code == EXIT_OK else 'FAIL'} built {got_tree} "
                  f"vs expected {expect_tree}")
    return code, report


def new_since(res: BuildResult, against_repo, against: str) -> list:
    """Every payload path in the build that the published tree `against` lacks."""
    have = {p for _mode, _oid, p in _ls_tree(against_repo, against)}
    return sorted(e.path for e in res.entries if e.path not in have)


def diff(res: BuildResult, against_repo, against: str) -> list:
    fmt = res.object_format
    expected = {p: (mode, oid) for mode, oid, p in _ls_tree(against_repo, against)}
    got = {e.path: e for e in res.entries}
    out = []
    for path in sorted(expected.keys() | got.keys()):
        e = got.get(path)
        x = expected.get(path)
        if e and x and x == (e.mode, blob_oid(e.data, fmt)):
            continue
        if x is None:
            out.append(f"+++ only in build: {path} ({e.mode})")
            continue
        if e is None:
            out.append(f"--- only in {against}: {path} ({x[0]})")
            continue
        if x[0] != e.mode:
            out.append(f"mode {path}: {x[0]} -> {e.mode}")
        if x[1] != blob_oid(e.data, fmt):
            old = _git(against_repo, "cat-file", "blob", x[1]).decode("utf-8", "replace")
            new = e.data.decode("utf-8", "replace")
            out.extend(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                            f"{against}:{path}", f"build:{path}",
                                            lineterm=""))
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _materialize(entries, out_dir: Path) -> None:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"--out-dir {out_dir} is not empty")
    for e in entries:
        p = out_dir / e.path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(e.data)
        os.chmod(p, 0o755 if e.mode == "100755" else 0o644)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("build", "check", "diff", "scan"):
        p = sub.add_parser(name)
        p.add_argument("--mirror", required=True)
        p.add_argument("--source-sha", default=None,
                       help="pantheon-config sha (manifest, overlay, shadows, gate sources)")
        p.add_argument("--pc-sha", default=None, help="alias of --source-sha")
        p.add_argument("--content-repo", default=None,
                       help="external-source mirrors only: the repo the content comes from")
        p.add_argument("--content-sha", default=None,
                       help="external-source mirrors only: the content sha (git objects only)")
        p.add_argument("--repo", default=str(REPO_ROOT))
        p.add_argument("--manifest-path", default=None,
                       help="read the mirror config from disk (content still from --source-sha); "
                            "refused for external-source mirrors")
        p.add_argument("--manifest-rel", default=None,
                       help="manifest path in the pantheon-config sha (its dir holds overlay, "
                            "shadows, leak-scan.sh); read from git objects, like MIRRORS")
        p.add_argument("--show-matches", action="store_true",
                       help="print raw LEAK findings with the matched literal and path-hit "
                            "paths (local debugging ONLY; never used in an SOP step, never "
                            "pasted anywhere). Default: redacted to class + path:line.")
        if name == "build":
            p.add_argument("--write-tree", action="store_true")
            p.add_argument("--object-repo", default=None)
            p.add_argument("--out-dir", default=None)
            p.add_argument("--allow-stale", action="store_true")
        if name == "check":
            p.add_argument("--expect-tree", default=None)
            p.add_argument("--against-repo", default=None)
        if name == "diff":
            p.add_argument("--against", required=True)
            p.add_argument("--against-repo", default=None)
        if name == "scan":
            p.add_argument("--tree", required=True)
            p.add_argument("--tree-repo", default=None)
    args = ap.parse_args(argv)
    if args.source_sha and args.pc_sha and args.source_sha != args.pc_sha:
        print("ERROR --source-sha and --pc-sha differ; give one", file=sys.stderr)
        return EXIT_CONFIG
    args.source_sha = args.source_sha or args.pc_sha
    if not args.source_sha:
        print("ERROR --source-sha (or --pc-sha) is required", file=sys.stderr)
        return EXIT_CONFIG
    if args.manifest_rel and args.manifest_path:
        print("ERROR --manifest-rel and --manifest-path are mutually exclusive",
              file=sys.stderr)
        return EXIT_CONFIG

    if args.cmd == "scan":
        return _scan_cli(args)
    try:
        src, cfg, m, content = open_sources(args.repo, args.source_sha, args.mirror,
                                            args.manifest_path, args.manifest_rel,
                                            args.content_repo, args.content_sha)
        res = build(src, cfg, m, content=content)
    except CONFIG_ERRORS as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not args.show_matches:
        redact_output(res)   # T-4821: before anything is printed

    if args.cmd == "check":
        try:
            code, report = check(res, m, args.expect_tree, args.against_repo or args.repo)
        except CONFIG_ERRORS as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return EXIT_CONFIG
        print("\n".join(report))
        return code

    for line in res.errors + res.stale + res.notes + res.leaks:
        print(line, file=sys.stderr)
    if res.errors:
        return EXIT_CONFIG
    if content is not None and args.cmd == "build" and res.stale and not args.allow_stale:
        res.verdict = fail_verdict(res.verdict, "stale")
    print(res.verdict, file=sys.stderr)
    if res.leaks:
        return EXIT_LEAK
    if args.cmd == "diff":
        try:
            print("\n".join(diff(res, args.against_repo or args.repo, args.against)))
            if content is not None:
                new = new_since(res, args.against_repo or args.repo, args.against)
                print(f"NEW since {args.against}: {len(new)} path(s)")
        except CONFIG_ERRORS as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return EXIT_CONFIG
        return EXIT_OK
    if res.stale and not args.allow_stale:
        return EXIT_STALE
    try:
        if args.out_dir:
            _materialize(res.entries, Path(args.out_dir))
        if args.write_tree:
            print(write_tree(res.entries, args.object_repo or args.repo, res.object_format))
        else:
            print(tree_sha(listing_of(res.entries, res.object_format), res.object_format))
    except CONFIG_ERRORS as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return EXIT_CONFIG
    return EXIT_OK


def _scan_cli(args) -> int:
    notes: list = []
    try:
        src, cfg, m, content = open_sources(args.repo, args.source_sha, args.mirror,
                                            args.manifest_path, args.manifest_rel,
                                            args.content_repo, args.content_sha)
        repo = args.tree_repo or args.repo
        tree = _git(repo, "rev-parse", "--verify", f"{args.tree}^{{tree}}").decode().strip()
        files = [(path, _git(repo, "cat-file", "blob", oid))
                 for _mode, oid, path in _ls_tree(repo, tree)]
        res = BuildResult(object_format=src.object_format)
        findings = []
        if content is not None:
            findings = _external_tree_findings(src, cfg, m, content, tree, files, notes,
                                               res)
            if findings and findings[0].startswith("CONFIG "):
                for ln in findings:
                    print(ln[len("CONFIG "):])
                return EXIT_CONFIG
        run_gate(res, src, cfg, m, src, files=(files, tree), content=content)
    except CONFIG_ERRORS as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not args.show_matches:
        withheld = gate.path_hit_paths(res.leaks)
        redact_output(res)   # T-4821: before anything is printed
        shown = scrub_finding_lines(findings, withheld)          # T-6832
        notes = scrub_finding_lines(notes, withheld)
    else:
        shown = findings
    for line in res.errors + shown + notes + res.leaks:
        print(line)
    if res.errors:
        return EXIT_CONFIG
    if findings:
        classes = sorted({("tree-mismatch" if ln.startswith("tree mismatch") else
                           "stale" if ln.startswith("STALE ") else
                           ln.split(" ", 1)[0]) for ln in findings})
        res.verdict = fail_verdict(res.verdict, ",".join(classes))
    print(res.verdict)
    if res.leaks:
        return EXIT_LEAK
    if any(not ln.startswith("STALE ") for ln in findings):
        return EXIT_MISMATCH
    return EXIT_STALE if findings else EXIT_OK


def _external_tree_findings(src, cfg, m, content, tree, files, notes, out_res) -> list:
    """`scan --tree` of an external mirror (T-6831): REBUILD at the two pins (the build
    is itself fully vetted) and require the scanned tree to equal the built tree. On a
    match nothing more is needed. On a mismatch the finding is the mismatch, plus a
    DIAGNOSTIC vet of just the blobs that differ from the build, with payload paths
    mapped back to the git paths the allowlists are keyed by. Returns finding lines; a
    rebuild error comes back as CONFIG-prefixed lines."""
    fmt = src.object_format
    built = build(src, cfg, m, content=content)
    if built.errors:
        return ["CONFIG " + e for e in built.errors]
    out_res.upstream.extend(built.upstream)
    out_res.synthetic.extend(built.synthetic)
    notes.extend(built.notes)
    want = tree_sha(listing_of(built.entries, fmt), fmt)
    stale = list(built.stale)             # a stale rebuild is a finding too (STALE ...)
    if want == tree:
        return stale
    out = stale + [f"tree mismatch: scanned {tree}, the build at the two pins is {want}"]
    audio, nonutf = _allows(m, content)
    vr = BuildResult(object_format=fmt)
    root = m["source_root"].rstrip("/")
    prov = {e.path: e for e in built.entries}
    for path, data in files:
        e = prov.get(path)
        if e is not None and e.data == data:
            continue                      # same bytes as the vetted build
        if e is not None and e.cls in ("generated", "include"):
            spath = e.provenance
        else:
            spath = path if root == "." or e is not None else f"{root}/{path}"
        _vet(spath, blob_oid(data, fmt), data, audio, nonutf, vr)
    return out + vr.errors


if __name__ == "__main__":
    sys.exit(main())
