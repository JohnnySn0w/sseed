"""Tests for the external-source mirror mechanism of tools/build_harness_mirror.py
(T-6831, child of T-6827; Recovery D15 constraints).

A mirror may take its CONTENT from another repo at an explicit sha (read from git
objects only) while the manifest, overlay and leak-gate sources stay in
pantheon-config at a second explicit sha. Everything here runs on throwaway git
repos; the one exception is the golden regression pin on the real claude and codex
mirrors at the pre-T-6831 pantheon-config sha.
"""
import contextlib
import gzip
import hashlib
import io
import json
import math
import os
import random
import re
import struct
import sys
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_harness_mirror as bhm  # noqa: E402
import mirror_leak_gate as gate  # noqa: E402
from test_build_harness_mirror import REPO, Scratch, gate_source_files, git  # noqa: E402

REL = "mirrors/ext/manifest.yaml"
PATTERNS_REL = "mirrors/ext/leak-patterns.txt"


def wav_bytes() -> bytes:
    return b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + bytes(range(0x81, 0x99))


def webm_bytes() -> bytes:
    return bytes([0x1A, 0x45, 0xDF, 0xA3]) + bytes(range(0x80, 0xA0))


def sine_pcm(n: int = 4096) -> bytes:
    import math
    return b"".join(struct.pack("<h", int(12000 * math.sin(i * 2 * math.pi / 64)))
                    for i in range(n))


def noise_bytes(n: int = 8192) -> bytes:
    return random.Random(7).randbytes(n)


def png_chunk(typ: bytes, data: bytes = b"") -> bytes:
    return struct.pack(">I", len(data)) + typ + data + struct.pack(">I", zlib.crc32(typ + data))


def png_file(extra=(), tail: bytes = b"", trailing: bytes = b"") -> bytes:
    """A minimal well-formed PNG chunk list (IDAT content is not decoded by the gate)."""
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + b"".join(extra)
            + png_chunk(b"IDAT", bytes(range(0x80, 0xC0)) + tail) + png_chunk(b"IEND")
            + trailing)


def png_bytes(tail: bytes = b"") -> bytes:
    """A positively identified non-audio binary, invalid as UTF-8."""
    return png_file(tail=tail)


def jpeg_seg(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes([marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def jpeg_file(extra=()) -> bytes:
    return (b"\xff\xd8" + jpeg_seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
            + b"".join(extra) + jpeg_seg(0xDB, bytes(65))
            + jpeg_seg(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x12\x34\xff\x00\x56\xff\xd9")


def jpeg_file_app0(payload: bytes) -> bytes:
    """A JPEG whose APP0 segment carries `payload` (identifier checks)."""
    return (b"\xff\xd8" + jpeg_seg(0xE0, payload) + jpeg_seg(0xDB, bytes(65))
            + jpeg_seg(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x12\x34\xff\x00\x56\xff\xd9")


def gif_sub(data: bytes) -> bytes:
    return bytes([len(data)]) + data + b"\x00"


def gif_file(ext: bytes = b"") -> bytes:
    return (b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0, 0, 0) + ext + b"\x2c"
            + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02" + gif_sub(b"\x4c\x01") + b"\x3b")


def riff_chunk(fourcc: bytes, data: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")


def webp_file(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def ico_file(image: bytes = b"") -> bytes:
    image = image or bytes(40)
    return (b"\x00\x00\x01\x00\x01\x00" + bytes([16, 16, 0, 0])
            + struct.pack("<HHII", 1, 32, len(image), 22) + image)


class ExtBase(Scratch):
    """pc repo (manifest, gate sources, pattern file) + a separate content repo."""

    MANIFEST_REL = REL

    def setUp(self):
        super().setUp()
        self.crepo = self.tmp / "content"
        self.crepo.mkdir()
        git(self.crepo, "init", "-q", "-b", "main")
        self.cfiles = {"README.md": b"hello\n", "src/a.py": b"print(1)\n",
                       "docs/d.md": b"doc\n"}
        self.csha = self.commit_content()
        self.root = git(self.crepo, "rev-list", "--max-parents=0", "HEAD")
        self.pfiles = dict(gate_source_files())
        leak = self.pfiles.pop("harness/x/mirror/overlay/provisioning/leak-scan.sh")
        self.pfiles["mirrors/ext/overlay/provisioning/leak-scan.sh"] = leak
        self.pfiles[PATTERNS_REL] = "ZEBRAFISH-[0-9]+\n"
        self.m = {
            "schema": 1, "name": "ext", "source_root": ".",
            "external_source": {"expect_root_commit": self.root},
            "exclude": [{"glob": "docs/*", "reason": "docs"}],
            "include": [{"glob": "src/*", "reason": "code"}],
            "files": [{"path": "README.md", "class": "generated"}],
            "leak_patterns": {"file": PATTERNS_REL},
        }
        self.sha = self.commit_pc()

    def commit_content(self) -> str:
        for rel, data in self.cfiles.items():
            p = self.crepo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        git(self.crepo, "add", "-A")
        git(self.crepo, "commit", "-q", "--allow-empty", "-m", "c")
        return git(self.crepo, "rev-parse", "HEAD")

    def commit_pc(self) -> str:
        for rel, text in self.pfiles.items():
            self.write(rel, text)
        self.write(REL, yaml.safe_dump(self.m, sort_keys=False))
        self.write("harness/x/mirror/manifest.yaml",
                   yaml.safe_dump(self.manifest, sort_keys=False))   # the plain mirror x
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "pc")
        return git(self.repo, "rev-parse", "HEAD")

    def open(self, csha=None, **kw):
        return bhm.open_sources(self.repo, kw.pop("sha", self.sha), "ext", manifest_rel=REL,
                                content_repo=self.crepo, content_sha=csha or self.csha, **kw)

    def ebuild(self, csha=None):
        src, cfg, m, content = self.open(csha)
        return bhm.build(src, cfg, m, content=content)

    def errs(self, res) -> str:
        return "\n".join(res.errors)

    def ecli(self, *args, content=True):
        return self.ecli_out(*args, content=content)[0]

    def ecli_out(self, *args, content=True):
        """(rc, stdout, stderr). External mirrors read the manifest dir from the pc sha."""
        extra = ["--content-repo", str(self.crepo), "--content-sha", self.csha] if content else []
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = bhm.main([args[0], "--mirror", "ext", "--repo", str(self.repo),
                           "--manifest-rel", REL, "--source-sha", self.sha,
                           *extra, *args[1:]])
        return rc, out.getvalue(), err.getvalue()

    RECIPE = "src/clips.json"

    def allow_entry(self, key, path, blob, recipe=None, spec_id=None):
        e = {"path": path, "blob": blob, "reason": "test"}
        if key == "nonutf8_allow":
            e["not_audio"] = "attested: not audio (test fixture)"
        if key == "audio_allow":
            e["synthetic"] = {"recipe": recipe or self.RECIPE, "spec_id": spec_id or path}
        return e

    @staticmethod
    def recipe_json(ids: dict, key="id") -> bytes:
        return json.dumps({"clips": [{key: k, "sha256": hashlib.sha256(v).hexdigest()}
                                     for k, v in ids.items()]}).encode()

    @staticmethod
    def recipe_fenced(ids: dict) -> bytes:
        body = "".join(f"{k} {hashlib.sha256(v).hexdigest()}\n" for k, v in ids.items())
        return f"# clips\n\n```synthetic-sha256\n{body}```\n".encode()

    def put_synth(self, files: dict, ids=None, recipe_path=None, recipe=None):
        """Commit `files` plus a recipe listing `ids` (default: every file by its path)."""
        ids = {k: v for k, v in files.items()} if ids is None else ids
        self.cfiles = dict(files)
        self.cfiles[recipe_path or self.RECIPE] = recipe or self.recipe_json(ids)
        self.csha = self.commit_content()


class TestHappyPath(ExtBase):
    def test_builds_files_and_included_blobs_only(self):
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual(res.leaks, [])
        self.assertEqual([e.path for e in res.entries], ["README.md", "src/a.py"])

    def test_verdict_carries_both_shas(self):
        res = self.ebuild()
        self.assertTrue(res.verdict.startswith("LEAKGATE PASS mirror=ext "), res.verdict)
        self.assertIn(f"source={self.sha}", res.verdict)
        self.assertIn(f"content_sha={self.csha}", res.verdict)
        self.assertIn(f"content_root={self.root[:12]}", res.verdict)

    def test_working_tree_edits_do_not_leak(self):
        before = self.ebuild()
        (self.crepo / "src/a.py").write_bytes(b"ZEBRAFISH-1\n")       # uncommitted edit
        (self.crepo / "src/untracked.py").write_bytes(b"ZEBRAFISH-2\n")
        (self.crepo / "README.md").unlink()
        after = self.ebuild()
        self.assertEqual(after.errors, [])
        self.assertEqual(after.leaks, [])
        self.assertEqual(bhm.tree_sha(bhm.listing_of(after.entries)),
                         bhm.tree_sha(bhm.listing_of(before.entries)))

    def test_cli_build_prints_tree_and_both_shas(self):
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, 0, err)
        built = self.ebuild()
        tree = bhm.tree_sha(bhm.listing_of(built.entries))
        self.assertEqual(out.strip(), tree)
        verdict = [ln for ln in err.splitlines() if ln.startswith("LEAKGATE")]
        self.assertEqual(len(verdict), 1, err)
        self.assertIn(f"source={self.sha}", verdict[0])
        self.assertIn(f"content_sha={self.csha}", verdict[0])
        self.assertIn(f"tree={tree}", verdict[0])

    def test_pc_sha_alias(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = bhm.main(["build", "--mirror", "ext", "--repo", str(self.repo),
                           "--manifest-rel", REL, "--pc-sha", self.sha,
                           "--content-repo", str(self.crepo), "--content-sha", self.csha])
        self.assertEqual(rc, 0)

    def test_both_pc_flags_is_a_config_error(self):
        rc = bhm.main(["build", "--mirror", "ext", "--repo", str(self.repo),
                       "--manifest-rel", REL, "--pc-sha", self.sha,
                       "--source-sha", "0" * 40, "--content-repo", str(self.crepo),
                       "--content-sha", self.csha])
        self.assertEqual(rc, bhm.EXIT_CONFIG)

    def test_working_tree_manifest_is_refused_for_external_mirrors(self):
        rc = bhm.main(["build", "--mirror", "ext", "--repo", str(self.repo),
                       "--manifest-path", str(self.repo / REL), "--source-sha", self.sha,
                       "--content-repo", str(self.crepo), "--content-sha", self.csha])
        self.assertEqual(rc, bhm.EXIT_CONFIG)
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.open_sources(self.repo, self.sha, "ext", manifest_path=self.repo / REL,
                             content_repo=self.crepo, content_sha=self.csha)
        self.assertIn("external", str(cm.exception))

    def test_manifest_rel_and_manifest_path_together_are_refused(self):
        rc = bhm.main(["build", "--mirror", "ext", "--repo", str(self.repo),
                       "--manifest-rel", REL, "--manifest-path", str(self.repo / REL),
                       "--source-sha", self.sha])
        self.assertEqual(rc, bhm.EXIT_CONFIG)

    def test_manifest_rel_reads_the_pc_sha_not_the_working_tree(self):
        # an uncommitted manifest edit that would drop the pattern file must not apply
        edited = dict(self.m)
        edited.pop("leak_patterns")
        (self.repo / REL).write_text(yaml.safe_dump(edited, sort_keys=False))
        res = self.ebuild()
        self.assertIn(" f=", res.verdict)


class TestIdentity(ExtBase):
    def test_wrong_root_commit_is_a_hard_refusal(self):
        self.m["external_source"]["expect_root_commit"] = "0" * 40
        self.sha = self.commit_pc()
        with self.assertRaises(bhm.ManifestError) as cm:
            self.open()
        self.assertIn("identity", str(cm.exception))
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_a_different_repo_is_refused(self):
        other = self.tmp / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        (other / "x").write_text("x")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "o")
        self.crepo = other
        self.csha = git(other, "rev-parse", "HEAD")
        with self.assertRaises(bhm.ManifestError):
            self.open()

    def test_remote_url_mismatch_is_refused_and_match_passes(self):
        self.m["external_source"]["expect_remote_url"] = "git@example.invalid:o/echo.git"
        self.sha = self.commit_pc()
        git(self.crepo, "remote", "add", "origin", "git@example.invalid:o/other.git")
        with self.assertRaises(bhm.ManifestError):
            self.open()
        git(self.crepo, "remote", "set-url", "origin", "git@example.invalid:o/echo.git")
        self.assertEqual(self.ebuild().errors, [])

    def test_external_manifest_without_content_flags_is_exit_two(self):
        self.assertEqual(self.ecli("build", content=False), bhm.EXIT_CONFIG)

    def test_content_flags_on_a_plain_manifest_are_exit_two(self):
        rc = bhm.main(["build", "--mirror", "x", "--repo", str(self.repo),
                       "--manifest-path", str(self.repo / "harness/x/mirror/manifest.yaml"),
                       "--source-sha", self.sha, "--content-repo", str(self.crepo),
                       "--content-sha", self.csha])
        self.assertEqual(rc, bhm.EXIT_CONFIG)


class TestSchema(ExtBase):
    def load(self, mutate):
        m = yaml.safe_load(yaml.safe_dump(self.m))
        mutate(m)
        return bhm.validate_manifest(m)

    def test_include_requires_external_source(self):
        with self.assertRaises(bhm.ManifestError):
            self.load(lambda m: m.pop("external_source"))

    def test_include_glob_first_segment_literal(self):
        for bad in ("*", "**", "*.py", "s*/x", "[a]/x"):
            with self.subTest(bad=bad), self.assertRaises(bhm.ManifestError):
                self.load(lambda m: m["include"].append({"glob": bad, "reason": "r"}))

    def test_dot_root_only_with_external_source(self):
        plain = {"schema": 1, "name": "p", "source_root": ".", "files": []}
        with self.assertRaises(bhm.ManifestError):
            bhm.validate_manifest(plain)

    def test_expect_root_commit_must_be_full_hex(self):
        with self.assertRaises(bhm.ManifestError):
            self.load(lambda m: m["external_source"].update(expect_root_commit="abc"))

    def test_allow_entries_need_exact_keys_and_full_blob(self):
        for key in ("nonutf8_allow", "audio_allow"):
            with self.subTest(key=key):
                with self.assertRaises(bhm.ManifestError):
                    self.load(lambda m: m.update({key: [self.allow_entry(key, "src/b", "abc")]}))
                with self.assertRaises(bhm.ManifestError):
                    self.load(lambda m: m.update({key: [{"path": "src/b", "reason": "r"}]}))
                self.load(lambda m: m.update({key: [self.allow_entry(key, "src/b", "a" * 40)]}))

    def test_nonutf8_entry_needs_a_not_audio_attestation(self):
        base = {"path": "src/b", "blob": "a" * 40, "reason": "r"}
        for bad in (base, {**base, "not_audio": ""}, {**base, "not_audio": 3}):
            with self.subTest(entry=bad), self.assertRaises(bhm.ManifestError):
                self.load(lambda m: m.update(nonutf8_allow=[bad]))
        self.load(lambda m: m.update(nonutf8_allow=[{**base, "not_audio": "a cert chain"}]))

    def test_audio_entry_takes_no_attestation(self):
        with self.assertRaises(bhm.ManifestError):
            self.load(lambda m: m.update(audio_allow=[{**self.allow_entry(
                "audio_allow", "src/b", "a" * 40), "not_audio": "x"}]))

    def test_audio_entry_needs_a_complete_synthetic_block(self):
        good = self.allow_entry("audio_allow", "src/b", "a" * 40)
        no_syn = {k: v for k, v in good.items() if k != "synthetic"}
        bad = {
            "missing block": no_syn,
            "not a mapping": {**good, "synthetic": "recipe"},
            "missing recipe": {**good, "synthetic": {"spec_id": "x"}},
            "missing spec_id": {**good, "synthetic": {"recipe": "src/clips.json"}},
            "empty recipe": {**good, "synthetic": {"recipe": "", "spec_id": "x"}},
            "empty spec_id": {**good, "synthetic": {"recipe": "src/clips.json", "spec_id": ""}},
            "absolute recipe": {**good, "synthetic": {"recipe": "/etc/x", "spec_id": "x"}},
            "extra key": {**good, "synthetic": {"recipe": "src/clips.json", "spec_id": "x",
                                                 "note": "n"}},
        }
        for name, entry in bad.items():
            with self.subTest(case=name), self.assertRaises(bhm.ManifestError):
                self.load(lambda m: m.update(audio_allow=[entry]))
        self.load(lambda m: m.update(audio_allow=[good]))

    def test_leak_patterns_needs_a_file(self):
        with self.assertRaises(bhm.ManifestError):
            self.load(lambda m: m.update(leak_patterns={}))


class TestClassification(ExtBase):
    def test_unclassified_blob_is_fatal(self):
        self.cfiles = {"tools/t.py": b"x\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertIn("UNCLASSIFIED tools/t.py", self.errs(res))
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_include_exclude_overlap_is_an_error(self):
        self.m["exclude"].append({"glob": "src/gen/*", "reason": "gen"})
        self.sha = self.commit_pc()
        self.cfiles = {"src/gen/g.py": b"x\n"}
        self.csha = self.commit_content()
        self.assertIn("OVERLAP src/gen/g.py", self.errs(self.ebuild()))

    def test_files_entry_matching_include_is_an_error(self):
        self.m["files"].append({"path": "src/a.py", "class": "generated"})
        self.sha = self.commit_pc()
        self.assertIn("OVERLAP src/a.py", self.errs(self.ebuild()))

    def test_symlink_under_include_is_refused(self):
        os.symlink("a.py", self.crepo / "src/link.py")
        git(self.crepo, "add", "-A")
        git(self.crepo, "commit", "-q", "-m", "l")
        with self.assertRaises(bhm.ManifestError):
            self.ebuild(git(self.crepo, "rev-parse", "HEAD"))

    def test_included_blob_gets_protect_and_subs(self):
        self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        self.sha = self.commit_pc()
        self.cfiles = {"src/a.py": b"# Ask the operator\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        data = {e.path: e.data for e in res.entries}["src/a.py"]
        self.assertEqual(data, b"# Ask the operator\n")


class TestNonUtf8(ExtBase):
    def put(self, data=None):
        self.cfiles = {"src/blob.bin": data if data is not None else noise_bytes()}
        self.csha = self.commit_content()
        return bhm.blob_oid(self.cfiles["src/blob.bin"])

    def test_unidentified_binary_is_fatal_even_when_allowlisted(self):
        blob = self.put()   # random bytes: not a known type
        self.allow("nonutf8_allow", "src/blob.bin", blob)
        res = self.ebuild()
        self.assertIn("unidentified binary: exclude it or add a positively-identified "
                      "type with a ticket", self.errs(res))
        self.assertNotIn("unused", self.errs(res))
        self.assertNotIn("src/blob.bin", [e.path for e in res.entries])

    def test_identified_binary_not_allowlisted_is_fatal(self):
        self.put(png_bytes())
        msg = self.errs(self.ebuild())
        self.assertIn("NON-UTF-8 src/blob.bin", msg)
        self.assertIn("identified PNG, not allowlisted", msg)

    def test_admitted_binary_is_reported_with_its_not_audio_reason(self):
        blob = self.put(png_bytes())
        self.allow("nonutf8_allow", "src/blob.bin", blob)
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual(res.notes, ["ADMITTED src/blob.bin: PNG binary; not_audio: "
                                     "attested: not audio (test fixture)"])
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, 0, err)
        self.assertIn("ADMITTED src/blob.bin: PNG binary; not_audio:", err)

    def allow(self, key, path, blob):
        self.m[key] = [self.allow_entry(key, path, blob)]
        self.sha = self.commit_pc()

    def test_non_utf8_under_include_is_fatal_without_allowlist(self):
        self.put()
        res = self.ebuild()
        self.assertIn("NON-UTF-8 src/blob.bin", self.errs(res))
        self.assertIn("may be audio; if so it also needs audio_allow", self.errs(res))
        self.assertNotIn("src/blob.bin", [e.path for e in res.entries])

    def test_allowlisted_identified_binary_is_admitted_byte_exact(self):
        blob = self.put(png_bytes())
        self.allow("nonutf8_allow", "src/blob.bin", blob)
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["src/blob.bin"], png_bytes())

    def test_moved_sha_fails_in_both_lists(self):
        for key, data in (("nonutf8_allow", png_bytes()), ("audio_allow", wav_bytes())):
            with self.subTest(key=key):
                self.m.pop("nonutf8_allow", None)
                self.m.pop("audio_allow", None)
                self.put(data)
                self.allow(key, "src/blob.bin", "a" * 40)
                self.assertIn("moved", self.errs(self.ebuild()).lower())

    def test_unused_entry_fails_in_both_lists(self):
        self.cfiles = {"src/ok.py": b"x=1\n"}
        self.csha = self.commit_content()
        for key in ("nonutf8_allow", "audio_allow"):
            with self.subTest(key=key):
                self.m.pop("nonutf8_allow", None)
                self.m.pop("audio_allow", None)
                self.allow(key, "src/never.bin", "b" * 40)
                self.assertIn("unused", self.errs(self.ebuild()).lower())

    def test_changed_blob_after_allowlisting_fails(self):
        blob = self.put(png_bytes())
        self.allow("nonutf8_allow", "src/blob.bin", blob)
        self.assertEqual(self.ebuild().errors, [])
        self.put(png_bytes(b"changed"))
        self.assertIn("moved", self.errs(self.ebuild()).lower())


class TestAudio(ExtBase):
    def put(self, path, data):
        self.cfiles = {path: data}
        self.csha = self.commit_content()

    def test_magic_caught_whatever_the_extension(self):
        cases = {"wav": wav_bytes(), "webm": webm_bytes(), "ogg": b"OggS" + bytes(30),
                 "flac": b"fLaC" + bytes(30), "id3": b"ID3\x04\x00" + bytes(30),
                 "mp3": b"\xff\xfb\x90\x00" + bytes(30)}
        for name, data in cases.items():
            with self.subTest(kind=name):
                self.put("src/notes.txt", data)
                self.assertIn("AUDIO src/notes.txt", self.errs(self.ebuild()))

    def test_wav_named_txt_is_still_caught(self):
        self.put("src/readme.txt", wav_bytes())
        res = self.ebuild()
        self.assertIn("AUDIO src/readme.txt", self.errs(res))
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_raw_pcm_heuristic(self):
        self.put("src/pcm.dat", sine_pcm())
        self.assertIn("AUDIO src/pcm.dat", self.errs(self.ebuild()))

    def test_random_binary_is_not_audio_but_still_fatal_as_non_utf8(self):
        self.put("src/rnd.dat", noise_bytes())
        msg = self.errs(self.ebuild())
        self.assertNotIn("AUDIO", msg)
        self.assertIn("NON-UTF-8 src/rnd.dat", msg)

    def test_extension_is_a_second_line(self):
        for ext in ("wav", "webm", "pcm", "mel.f32", "ogg", "flac", "mp3", "WAV"):
            with self.subTest(ext=ext):
                self.put(f"src/clip.{ext}", b"plain text, no magic\n")
                self.assertIn(f"AUDIO src/clip.{ext}", self.errs(self.ebuild()))

    def test_nonutf8_allowlist_alone_never_admits_audio(self):
        self.put("src/clip.wav", wav_bytes())
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "src/clip.wav",
                                                    bhm.blob_oid(wav_bytes()))]
        self.sha = self.commit_pc()
        self.assertIn("AUDIO src/clip.wav", self.errs(self.ebuild()))

    def test_audio_allow_with_a_recipe_admits_a_text_blob_and_a_moved_sha_fails(self):
        data = b"plain text, no magic\n"
        self.put_synth({"src/clip.wav": data})
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "src/clip.wav",
                                                  bhm.blob_oid(data))]
        self.sha = self.commit_pc()
        self.assertEqual(self.ebuild().errors, [])
        self.put_synth({"src/clip.wav": data + b"x"})
        self.assertIn("moved", self.errs(self.ebuild()).lower())

    def test_audio_in_files_list_is_caught_too(self):
        self.m["files"].append({"path": "fx.txt", "class": "generated"})
        self.sha = self.commit_pc()
        self.put("fx.txt", wav_bytes())
        self.assertIn("AUDIO fx.txt", self.errs(self.ebuild()))


class TestBinaryAndNul(ExtBase):
    """Finding 1: a NUL byte makes a blob BINARY (UTF-16 without a BOM is valid UTF-8)."""

    HIT = "token = 'ZEBRAFISH-42'\n"

    def test_utf16_without_bom_is_fatal_under_an_include(self):
        for name, enc in (("le", "utf-16-le"), ("be", "utf-16-be")):
            with self.subTest(enc=name):
                self.cfiles = {"src/a.py": self.HIT.encode(enc)}
                self.csha = self.commit_content()
                res = self.ebuild()
                self.assertIn("NON-UTF-8 src/a.py", self.errs(res))
                self.assertNotIn("src/a.py", [e.path for e in res.entries])
                self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_utf16_without_bom_is_fatal_in_files_too(self):
        for enc in ("utf-16-le", "utf-16-be"):
            with self.subTest(enc=enc):
                self.cfiles = {"README.md": self.HIT.encode(enc)}
                self.csha = self.commit_content()
                self.assertIn("NON-UTF-8 README.md", self.errs(self.ebuild()))

    def test_utf16_with_bom_is_labelled_utf16_not_mp3(self):
        self.cfiles = {"src/a.py": "hello world\n".encode("utf-16")}
        self.csha = self.commit_content()
        msg = self.errs(self.ebuild())
        self.assertIn("NON-UTF-8 src/a.py", msg)
        self.assertIn("UTF-16", msg)
        self.assertNotIn("AUDIO", msg)

    def test_a_nul_in_otherwise_utf8_text_is_binary(self):
        self.cfiles = {"src/a.py": b"ok = 1\x00\n"}
        self.csha = self.commit_content()
        self.assertIn("NON-UTF-8 src/a.py", self.errs(self.ebuild()))

    def test_allowlisted_nul_blob_ships_byte_exact_without_subs(self):
        data = png_bytes(b"the operator\x00ok\n")
        self.cfiles = {"src/a.py": data}
        self.csha = self.commit_content()
        self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "src/a.py",
                                                    bhm.blob_oid(data))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["src/a.py"], data)

    def test_external_files_entry_that_is_not_utf8_is_fatal(self):
        self.cfiles = {"README.md": b"caf\xe9 latin-1\n"}
        self.csha = self.commit_content()
        self.assertIn("NON-UTF-8 README.md", self.errs(self.ebuild()))

    def test_external_files_entry_allowlisted_binary_ships_raw(self):
        data = png_bytes()
        self.cfiles = {"README.md": data}
        self.csha = self.commit_content()
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "README.md",
                                                    bhm.blob_oid(data))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["README.md"], data)

    def test_gitlink_under_an_include_is_refused(self):
        subprocess.run(["git", "-C", str(self.crepo), "update-index", "--add", "--cacheinfo",
                        f"160000,{self.csha},src/sub"], check=True)
        git(self.crepo, "commit", "-q", "-m", "gitlink")
        with self.assertRaises(bhm.ManifestError):
            self.ebuild(git(self.crepo, "rev-parse", "HEAD"))

    def test_gitlink_matching_nothing_is_unclassified(self):
        subprocess.run(["git", "-C", str(self.crepo), "update-index", "--add", "--cacheinfo",
                        f"160000,{self.csha},vendor/sub"], check=True)
        git(self.crepo, "commit", "-q", "-m", "gitlink")
        self.assertIn("UNCLASSIFIED vendor/sub", self.errs(self.ebuild(
            git(self.crepo, "rev-parse", "HEAD"))))


class TestOverlayAndShadowVetting(ExtBase):
    """Finding 2: overlay and shadow bytes are vetted in an external mirror."""

    def put_config(self, rel, data):
        p = self.repo / "mirrors/ext" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    README = {"path": "README.md", "class": "generated"}

    def overlay(self, data=wav_bytes(), rel="fixtures/clip.wav"):
        self.put_config(f"overlay/{rel}", data)
        self.m["files"] = [self.README, {"path": rel, "class": "overlay"}]
        self.sha = self.commit_pc()

    def shadow(self, data=wav_bytes(), path="README.md"):
        self.put_config("shadows/README.md", data)
        self.m["files"] = [{"path": path, "class": "shadow", "shadow": "shadows/README.md",
                            "source_blob": bhm.blob_oid(b"hello\n")}]
        self.sha = self.commit_pc()

    def test_wav_overlay_is_fatal(self):
        self.overlay()
        self.assertIn("AUDIO fixtures/clip.wav", self.errs(self.ebuild()))

    def test_wav_shadow_is_fatal(self):
        self.shadow()
        self.assertIn("AUDIO README.md", self.errs(self.ebuild()))

    def test_binary_non_audio_overlay_and_shadow_are_fatal(self):
        self.overlay(noise_bytes(), "fixtures/blob.bin")
        self.assertIn("NON-UTF-8 fixtures/blob.bin", self.errs(self.ebuild()))
        self.shadow(b"nul\x00byte\n")
        self.assertIn("NON-UTF-8 README.md", self.errs(self.ebuild()))

    def test_overlay_wav_admitted_by_audio_allow_and_a_content_recipe(self):
        self.overlay()
        self.put_synth({}, ids={"fixtures/clip.wav": wav_bytes()})
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "fixtures/clip.wav",
                                                  bhm.blob_oid(wav_bytes()))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["fixtures/clip.wav"],
                         wav_bytes())

    def test_identified_overlay_binary_admitted_by_allowlist(self):
        self.put_config("overlay/fixtures/logo.png", png_bytes())
        self.m["files"] = [self.README, {"path": "fixtures/logo.png", "class": "overlay"}]
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "fixtures/logo.png",
                                                    bhm.blob_oid(png_bytes()))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["fixtures/logo.png"],
                         png_bytes())

    def test_text_overlay_and_shadow_still_build(self):
        self.overlay(b"#!/bin/sh\necho ok\n", "fixtures/run.sh")
        self.assertEqual(self.ebuild().errors, [])
        self.shadow(b"shadow text\n")
        self.assertEqual(self.ebuild().errors, [])


class TestScanTree(ExtBase):
    """Finding 3: `scan --tree` of an external mirror rebuilds at both pins."""

    def tree_of(self, extra=()):
        res = self.ebuild()
        return bhm.write_tree(list(res.entries) + [
            bhm.Entry(p, "100644", d, "x", "x") for p, d in extra], self.repo)

    def scan(self, tree, content=True):
        return self.ecli_out("scan", "--tree", tree, content=content)

    def test_a_matching_tree_passes(self):
        rc, out, err = self.scan(self.tree_of())
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"content_sha={self.csha}", out)

    def test_extra_wav_fails(self):
        rc, out, err = self.scan(self.tree_of([("voice.wav", wav_bytes())]))
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("AUDIO voice.wav", out + err)

    def test_extra_random_binary_fails(self):
        rc, out, err = self.scan(self.tree_of([("blob.bin", noise_bytes())]))
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("NON-UTF-8 blob.bin", out + err)

    def test_extra_clean_text_still_fails_on_tree_mismatch(self):
        rc, out, err = self.scan(self.tree_of([("extra.txt", b"harmless\n")]))
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("tree mismatch", out + err)

    def test_tree_built_from_another_content_sha_fails(self):
        tree = self.tree_of()
        self.cfiles = {"src/new.py": b"n=1\n"}
        self.csha = self.commit_content()
        rc, out, err = self.scan(tree)
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)

    def test_scan_without_content_flags_is_a_config_error(self):
        rc, out, err = self.scan(self.tree_of(), content=False)
        self.assertEqual(rc, bhm.EXIT_CONFIG)


class TestAudioDetectionBreadth(unittest.TestCase):
    """Finding 4. The PCM/float checks are HEURISTICS; magic and extension are the lines."""

    SR = 16000

    @classmethod
    def tone(cls, f, amp=8000, n=16000):
        return [amp * math.sin(2 * math.pi * f * i / cls.SR) for i in range(n)]

    @staticmethod
    def i16(xs, fmt="<h"):
        return b"".join(struct.pack(fmt, max(-32768, min(32767, int(x)))) for x in xs)

    def audio(self, data, path="src/x.bin"):
        return bhm.detect_audio(path, data)

    def test_widened_extensions(self):
        for ext in (".f32", ".raw", ".m4a", ".aac", ".opus", ".mp4", ".aiff", ".aif", ".npy",
                    ".s16", ".u8", ".flac", ".wav", ".webm", ".pcm", ".ogg", ".mp3", ".mel.f32"):
            with self.subTest(ext=ext):
                self.assertTrue(self.audio(b"text\n", "src/a" + ext), ext)
                self.assertTrue(self.audio(b"text\n", "src/A" + ext.upper()), ext)

    def test_not_audio_by_name(self):
        for name in ("a.wav.bak", "a.pcm.gz", "a.py", "a.txt"):
            self.assertIsNone(self.audio(b"text\n", "src/" + name), name)

    def test_widened_magics(self):
        hi = bytes(range(0x80, 0xA0))
        cases = {
            "m4a ftyp": b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + hi,
            "mp4 ftyp": b"\x00\x00\x00\x18ftypisom" + hi,
            "aiff": b"FORM\x00\x00\x10\x00AIFFCOMM" + hi,
            "aifc": b"FORM\x00\x00\x10\x00AIFCCOMM" + hi,
            "adts f1": b"\xff\xf1\x50\x80" + hi,
            "adts f9": b"\xff\xf9\x50\x80" + hi,
            "rf64": b"RF64\xff\xff\xff\xffWAVEds64" + hi,
            "npy": b"\x93NUMPY\x01\x00v\x00" + hi,
            "mp3 v1 l3": b"\xff\xfb\x90\x00" + bytes(30),
            "mp3 v2 l3": b"\xff\xf3\x90\x00" + bytes(30),
            "id3": b"ID3\x04\x00" + bytes(30),
        }
        for name, data in cases.items():
            with self.subTest(kind=name):
                self.assertTrue(self.audio(data), name)

    def test_mp3_sync_needs_a_valid_header(self):
        for name, data in {"reserved layer": b"\xff\xe1\x90\x00", "reserved version": b"\xff\xe9\x90\x00",
                           "bad bitrate": b"\xff\xfb\xf0\x00", "reserved samplerate": b"\xff\xfb\x9c\x00",
                           "bare ff e0": b"\xff\xe0\x00\x00"}.items():
            with self.subTest(case=name):
                self.assertIsNone(self.audio(data + bytes(30)), name)

    def test_utf16_bom_is_not_mp3(self):
        for enc in ("utf-16", "utf-16-le"):
            self.assertIsNone(self.audio(("hello world\n").encode(enc)))
        self.assertIsNone(self.audio(b"\xff\xfe" + b"h\x00i\x00"))
        self.assertIsNone(self.audio(b"\xfe\xff\x00h\x00i"))

    def test_pcm_variants(self):
        voiced = [a + b + c for a, b, c in zip(self.tone(140), self.tone(700, 4000),
                                              self.tone(2400, 2500))]
        rnd = random.Random(3)
        fric = [rnd.gauss(0, 3000) for _ in range(16000)]
        cases = {
            "250Hz": self.i16(self.tone(250)),
            "1kHz": self.i16(self.tone(1000)),
            "3kHz": self.i16(self.tone(3000)),
            "speech-like mix": self.i16([v + f for v, f in zip(voiced, fric)]),
            "voiced": self.i16(voiced),
            "big-endian": self.i16(self.tone(250), ">h"),
            "1-byte offset": b"\x01" + self.i16(self.tone(250)),
            "float32": b"".join(struct.pack("<f", x / 32768) for x in self.tone(250)),
            "float32 big-endian": b"".join(struct.pack(">f", x / 32768) for x in self.tone(250)),
            "float32 1-byte offset": b"\x01" + b"".join(struct.pack("<f", x / 32768)
                                                         for x in self.tone(1000)),
            "stereo": b"".join(struct.pack("<hh", int(x), int(x * 0.8)) for x in self.tone(250)),
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                why = self.audio(data)
                self.assertTrue(why and why.startswith("content"), (name, why))

    def test_random_and_silent_and_text_are_not_pcm(self):
        self.assertIsNone(self.audio(noise_bytes(16000)))
        self.assertIsNone(self.audio(bytes(8192)))
        self.assertIsNone(self.audio(b"plain text line\n" * 600))
        self.assertIsNone(self.audio(random.Random(5).randbytes(70000)))


class TestIdentifyBinary(unittest.TestCase):
    """Recovery ruling: without `upstream`, nonutf8_allow admits ONLY positively identified
    non-audio types."""

    HI = bytes(range(0x80, 0xA0))

    def cases(self):
        return {
            "PNG": png_file(), "JPEG": jpeg_file(), "GIF": gif_file(),
            "WebP": webp_file(riff_chunk(b"VP8L", bytes(range(0x80, 0x89)))),
            "ICO": ico_file(),
        }

    def test_allowed_png_chunks_and_jpeg_app0_app14_are_clean(self):
        extra = [png_chunk(b"pHYs", bytes(9)), png_chunk(b"gAMA", bytes(4)),
                 png_chunk(b"cHRM", bytes(32)), png_chunk(b"sRGB", bytes(1)),
                 png_chunk(b"bKGD", bytes(2)), png_chunk(b"sBIT", bytes(1)),
                 png_chunk(b"tRNS", bytes(2)), png_chunk(b"PLTE", bytes(3))]
        self.assertEqual(bhm.identify_binary(png_file(extra)), "PNG")
        adobe = jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00")
        self.assertEqual(bhm.identify_binary(jpeg_file([adobe])), "JPEG")

    def test_variable_chunks_at_their_bounds_are_clean(self):
        """T-6832 r1: the upper bounds are inclusive."""
        extra = [png_chunk(b"bKGD", bytes(6)), png_chunk(b"sBIT", bytes(4)),
                 png_chunk(b"tRNS", bytes(256)), png_chunk(b"PLTE", bytes(768))]
        self.assertEqual(bhm.identify_binary(png_file(extra)), "PNG")

    def test_fonts_are_never_identified(self):
        """T-6832 (Recovery D15): WOFF/WOFF2/TTF/OTF carry opaque or unwalked tables, and
        fonts are third-party anyway, so only `upstream` identity admits them."""
        fonts = {"ttf": b"\x00\x01\x00\x00" + struct.pack(">HHHH", 1, 16, 0, 0) + b"head"
                 + struct.pack(">III", 0, 28, 32) + bytes(range(0x80, 0xA0)),
                 "otf": b"OTTO" + struct.pack(">HHHH", 1, 16, 0, 0) + b"CFF "
                 + struct.pack(">III", 0, 28, 32) + bytes(range(0x80, 0xA0)),
                 "woff": b"wOFF" + bytes(range(0x80, 0xA0)) * 3,
                 "woff2": b"wOF2" + bytes(range(0x80, 0xA0)) * 3}
        for name, data in fonts.items():
            with self.subTest(font=name):
                self.assertIsNone(bhm.identify_binary(data))
                self.assertIsNone(bhm.metadata_binary(data))
        for gone in ("_woff", "_woff2", "_ttf"):
            self.assertFalse(hasattr(bhm, gone), gone)
        self.assertEqual([n for n, _ in bhm._NON_AUDIO],
                         ["PNG", "JPEG", "GIF", "WebP", "ICO"])

    def test_gif_netscape_looping_extension_is_clean(self):
        loop = b"\x21\xff\x0b" + b"NETSCAPE2.0" + gif_sub(b"\x01\x00\x00")
        gce = b"\x21\xf9\x04\x00\x00\x00\x00\x00"
        self.assertEqual(bhm.identify_binary(gif_file(gce + loop)), "GIF")

    def test_metadata_in_every_listed_format_is_refused(self):
        cases = {
            "png tEXt": png_file([png_chunk(b"tEXt", b"k\x00v")]),
            "png zTXt": png_file([png_chunk(b"zTXt", b"k\x00\x00x")]),
            "png iTXt": png_file([png_chunk(b"iTXt", b"k\x00\x00\x00\x00\x00x")]),
            "png eXIf": png_file([png_chunk(b"eXIf", b"MM\x00*")]),
            "jpeg APP1": jpeg_file([jpeg_seg(0xE1, b"Exif\x00\x00MM")]),
            "jpeg APP13": jpeg_file([jpeg_seg(0xED, b"Photoshop 3.0\x00")]),
            "jpeg COM": jpeg_file([jpeg_seg(0xFE, b"a comment")]),
            "jpeg APP5": jpeg_file([jpeg_seg(0xE5, b"opaque")]),
            "jpeg APP2": jpeg_file([jpeg_seg(0xE2, b"ICC_PROFILE\x00\x01\x01")]),
            "jpeg JFXX": jpeg_file([jpeg_seg(0xE0, b"JFXX\x00\x10" + bytes(8))]),
            "png iCCP": png_file([png_chunk(b"iCCP", b"icc\x00\x00x")]),
            "png sPLT": png_file([png_chunk(b"sPLT", b"palette\x00\x08")]),
            "png tIME": png_file([png_chunk(b"tIME", bytes(7))]),
            "webp ICCP": webp_file(riff_chunk(b"VP8L", bytes(8)), riff_chunk(b"ICCP", b"icc")),
            "gif comment": gif_file(b"\x21\xfe" + gif_sub(b"hello")),
            "gif other app ext": gif_file(b"\x21\xff\x0b" + b"XMP DataXMP" + gif_sub(b"x")),
            "gif plain text": gif_file(b"\x21\x01" + bytes([12]) + bytes(12) + gif_sub(b"hi")),
            "webp EXIF": webp_file(riff_chunk(b"VP8L", bytes(8)), riff_chunk(b"EXIF", b"MM\x00*")),
            "webp XMP": webp_file(riff_chunk(b"VP8L", bytes(8)), riff_chunk(b"XMP ", b"<x/>")),
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(bhm.identify_binary(data), name)
                self.assertEqual(bhm.metadata_binary(data), name.split()[0].upper()
                                 .replace("WEBP", "WebP").replace("JPEG", "JPEG"))

    # ---- T-6856: JFIF APP0 length is pinned to 16 + 3*Xthumb*Ythumb ----
    @staticmethod
    def _jfif(xt=0, yt=0, extra=b"", thumb=None):
        thumb = bytes(3 * xt * yt) if thumb is None else thumb
        return jpeg_file_app0(b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01"
                              + bytes([xt, yt]) + thumb + extra)

    def test_jfif_app0_exact_length_is_clean(self):
        self.assertEqual(bhm.identify_binary(self._jfif()), "JPEG")

    def test_jfif_app0_with_an_extra_trailing_byte_is_refused(self):
        data = self._jfif(extra=b"x")
        self.assertIsNone(bhm.identify_binary(data))
        self.assertIsNone(bhm.metadata_binary(data))   # malformed, not metadata

    def test_jfif_app0_thumbnail_is_metadata_when_length_matches(self):
        data = self._jfif(1, 1)
        self.assertIsNone(bhm.identify_binary(data))
        self.assertEqual(bhm.metadata_binary(data), "JPEG")

    def test_jfif_app0_thumbnail_with_a_wrong_length_is_refused(self):
        for data in (self._jfif(1, 1, thumb=bytes(2)), self._jfif(1, 1, thumb=bytes(4)),
                     self._jfif(0, 5, thumb=bytes(3))):
            self.assertIsNone(bhm.identify_binary(data))
            self.assertIsNone(bhm.metadata_binary(data))

    def test_malformed_walks_are_unidentified(self):
        good = png_file()
        cases = {
            "png truncated": good[:-5], "png trailing bytes after IEND": png_file(trailing=b"x"),
            "png unknown chunk": png_file([png_chunk(b"zzZz", b"payload")]),
            "png hIST (not in the allowed set)": png_file([png_chunk(b"hIST", bytes(4))]),
            "png APNG acTL": png_file([png_chunk(b"acTL", bytes(8))]),
            "png gAMA length 5": png_file([png_chunk(b"gAMA", bytes(5))]),
            "png gAMA length 0": png_file([png_chunk(b"gAMA", b"")]),
            "png cHRM length 33": png_file([png_chunk(b"cHRM", bytes(33))]),
            "png cHRM length 31": png_file([png_chunk(b"cHRM", bytes(31))]),
            "png sRGB length 2": png_file([png_chunk(b"sRGB", bytes(2))]),
            "png pHYs length 8": png_file([png_chunk(b"pHYs", bytes(8))]),
            "png pHYs length 64": png_file([png_chunk(b"pHYs", bytes(64))]),
            "png second IHDR": png_file([png_chunk(b"IHDR", bytes(13))]),
            "png IEND with a payload": good[:-12] + png_chunk(b"IEND", b"smuggled!"),
            "png IHDR length 12": good[:8] + png_chunk(b"IHDR", bytes(12))
            + png_chunk(b"IDAT", b"x") + png_chunk(b"IEND"),
            "jpeg APP0 not JFIF/JFXX": jpeg_file_app0(b"NOTJFIF\x00" + bytes(9)),
            "jpeg APP0 empty": jpeg_file_app0(b""),
            "jpeg APP0 JFIF without NUL": jpeg_file_app0(b"JFIFx\x01\x01\x00\x00\x01\x00\x01"),
            "jpeg APP14 not Adobe": jpeg_file([jpeg_seg(0xEE, b"Smuggl\x00" + bytes(6))]),
            "jpeg APP14 empty": jpeg_file([jpeg_seg(0xEE, b"")]),
            "png no IDAT": good[:8] + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + png_chunk(b"IEND"),
            "png bKGD 7": png_file([png_chunk(b"bKGD", bytes(7))]),
            "png sBIT 5": png_file([png_chunk(b"sBIT", bytes(5))]),
            "png tRNS 257": png_file([png_chunk(b"tRNS", bytes(257))]),
            "png PLTE 769": png_file([png_chunk(b"PLTE", bytes(769))]),
            "png PLTE 771 (multiple of 3, too long)": png_file([png_chunk(b"PLTE", bytes(771))]),
            "png PLTE 4 (not a multiple of 3)": png_file([png_chunk(b"PLTE", bytes(4))]),
            "jpeg APP14 Adobe with 13 payload bytes": jpeg_file(
                [jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00\x00")]),
            "jpeg APP14 Adobe with 11 payload bytes": jpeg_file(
                [jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00")]),
            "png no IHDR first": good[:8] + png_chunk(b"IDAT", b"x") + png_chunk(b"IEND"),
            "png chunk length past end": good[:8] + struct.pack(">I", 999) + b"IHDR",
            "jpeg truncated": jpeg_file()[:-4], "jpeg trailing": jpeg_file() + b"x",
            "gif truncated": gif_file()[:-3], "gif trailing": gif_file() + b"x",
            "gif unknown block": gif_file(b"\x99"),
            "webp bad riff size": webp_file(riff_chunk(b"VP8L", bytes(8)))[:-1],
            "webp unknown chunk": webp_file(riff_chunk(b"zzzz", bytes(8))),
            "ico trailing": ico_file() + b"x",
        }
        for name, data in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(bhm.identify_binary(data), name)
                self.assertIsNone(bhm.metadata_binary(data), name)

    def test_png_in_ico_is_refused(self):
        self.assertIsNone(bhm.identify_binary(ico_file(png_file())))
        self.assertIsNone(bhm.metadata_binary(ico_file(png_file())))

    def test_each_listed_type_is_identified(self):
        for name, data in self.cases().items():
            with self.subTest(kind=name):
                self.assertEqual(bhm.identify_binary(data), name)

    def test_webp_is_distinct_from_wave(self):
        self.assertEqual(bhm.identify_binary(webp_file(riff_chunk(b"VP8L", bytes(8)))), "WebP")
        self.assertIsNone(bhm.identify_binary(wav_bytes()))
        self.assertTrue(bhm.detect_audio("src/x.bin", wav_bytes()))

    def test_lookalike_magics_are_not_identified(self):
        for name, data in {"ico, bad offset": b"\x00\x00\x01\x00\x01\x00" + bytes(40),
                           "empty": b"", "short": b"\x89PN"}.items():
            with self.subTest(case=name):
                self.assertIsNone(bhm.identify_binary(data), name)

    def test_no_second_admit_path_pcm_f32_random_and_onnx_shaped_bytes_are_unidentified(self):
        rnd = random.Random(11)
        pcm = struct.pack("<8192h", *[int(8000 * math.sin(i / 7)) for i in range(8192)])
        f32 = struct.pack("<2048f", *[math.sin(i / 7) for i in range(2048)])
        onnx_shaped = b"\x08\x08\x12\x05onnxx\x3a\x03abc\x42\x04\x0a\x00\x10\x0d"
        for name, data in {"random": rnd.randbytes(8192), "pcm": pcm, "f32": f32,
                           "onnx-shaped protobuf": onnx_shaped}.items():
            with self.subTest(case=name):
                self.assertIsNone(bhm.identify_binary(data), name)
        self.assertFalse(hasattr(bhm, "_onnx"))


class TestMetadataRefusalEndToEnd(ExtBase):
    """Recovery round 3: metadata in a positively identified format is fatal, with its own
    message, even with an allowlist entry; upstream identity can still admit it; a clean
    file of each type is admitted by nonutf8_allow."""

    MSG = ("image metadata present (EXIF/text chunk): strip it in the content repo or "
           "admit by upstream identity")

    def clean(self) -> dict:
        return {"src/a.png": png_file([png_chunk(b"pHYs", bytes(9))]),
                "src/a.jpg": jpeg_file([jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00")]),
                "src/a.gif": gif_file(),
                "src/a.webp": webp_file(riff_chunk(b"VP8L", bytes(range(0x80, 0x89)))),
                "src/a.ico": ico_file()}

    def dirty(self) -> dict:
        return {"src/m.png": png_file([png_chunk(b"tEXt", b"k\x00v")]),
                "src/m.jpg": jpeg_file([jpeg_seg(0xE1, b"Exif\x00\x00MM")]),
                "src/m.gif": gif_file(b"\x21\xfe" + gif_sub(b"hello")),
                "src/m.webp": webp_file(riff_chunk(b"VP8L", bytes(8)),
                                        riff_chunk(b"EXIF", b"MM\x00*")),
                "src/m2.png": png_file([png_chunk(b"iCCP", b"icc\x00\x00x")]),
                "src/m3.png": png_file([png_chunk(b"sPLT", b"palette\x00\x08")]),
                "src/m4.png": png_file([png_chunk(b"tIME", bytes(7))]),
                "src/m2.jpg": jpeg_file([jpeg_seg(0xE2, b"ICC_PROFILE\x00\x01\x01")]),
                "src/m2.webp": webp_file(riff_chunk(b"VP8L", bytes(8)),
                                         riff_chunk(b"ICCP", b"icc"))}

    def fresh(self, files):
        for old in (self.crepo / "src").glob("*"):
            old.unlink()
        self.cfiles = dict(files)
        self.csha = self.commit_content()

    def test_clean_file_of_each_type_is_admitted_by_allowlist(self):
        files = self.clean()
        self.fresh(files)
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", p, bhm.blob_oid(d))
                                   for p, d in files.items()]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        got = {e.path: e.data for e in res.entries}
        for p, d in files.items():
            self.assertEqual(got[p], d, p)

    def test_each_metadata_file_is_fatal_even_when_allowlisted(self):
        files = self.dirty()
        self.fresh(files)
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", p, bhm.blob_oid(d))
                                   for p, d in files.items()]
        self.sha = self.commit_pc()
        res = self.ebuild()
        lines = res.errors
        for p in files:
            self.assertTrue(any(ln.startswith(f"NON-UTF-8 {p}: ") and self.MSG in ln
                                for ln in lines), (p, lines))
        self.assertEqual(res.entries[0].path, "README.md")
        self.assertEqual([e.path for e in res.entries], ["README.md"])

    def test_metadata_file_is_admitted_by_upstream_identity(self):
        data = png_file([png_chunk(b"tEXt", b"k\x00v")])
        self.fresh({"src/m.png": data})
        e = self.allow_entry("nonutf8_allow", "src/m.png", bhm.blob_oid(data))
        e["upstream"] = {"url": "https://example.invalid/m.png",
                         "sha256": hashlib.sha256(data).hexdigest(), "license": "CC0"}
        self.m["nonutf8_allow"] = [e]
        self.sha = self.commit_pc()
        self.assertEqual(self.ebuild().errors, [])


class TestUpstreamIdentity(ExtBase):
    """Recovery ruling: nonutf8_allow `upstream` = positive identity by sha256 of the bytes."""

    DATA = b"\x08\x08onnx-like model bytes \x80\x81\x82" + bytes(range(0x80, 0xF0))
    URL = "https://example.invalid/models/silero_vad.onnx"

    def up(self, data=None, **kw):
        data = self.DATA if data is None else data
        return {"url": self.URL, "sha256": hashlib.sha256(data).hexdigest(),
                "license": "MIT", **kw}

    def put(self, data, upstream, blob=None):
        self.cfiles = {"src/model.onnx.bin": data}
        self.csha = self.commit_content()
        e = self.allow_entry("nonutf8_allow", "src/model.onnx.bin",
                             blob or bhm.blob_oid(data))
        if upstream is not None:
            e["upstream"] = upstream
        self.m["nonutf8_allow"] = [e]
        self.sha = self.commit_pc()

    def test_matching_blob_with_upstream_is_admitted_and_reported(self):
        self.put(self.DATA, self.up())
        self.assertIsNone(bhm.identify_binary(self.DATA))      # admitted by identity only
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["src/model.onnx.bin"], self.DATA)
        sha = hashlib.sha256(self.DATA).hexdigest()
        self.assertEqual(len(res.notes), 1)
        self.assertIn(f"url: {self.URL}; sha256: {sha}; license: MIT", res.notes[0])
        self.assertIn(f"upstream={self.URL}#{sha}", res.verdict)
        self.assertNotIn(self.DATA.decode("latin-1"), res.verdict + "".join(res.notes))

    def test_cli_prints_provenance(self):
        self.put(self.DATA, self.up())
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, 0, err)
        self.assertIn("ADMITTED src/model.onnx.bin: upstream binary; url:", err)
        self.assertIn("upstream=" + self.URL + "#", err)

    def test_flipped_byte_with_a_fixed_up_blob_pin_fails_on_sha256(self):
        flipped = bytes([self.DATA[0] ^ 1]) + self.DATA[1:]
        self.put(flipped, self.up(self.DATA))          # blob pin follows the flipped bytes
        res = self.ebuild()
        self.assertIn("upstream sha256 mismatch", self.errs(res))
        self.assertNotIn("src/model.onnx.bin", [e.path for e in res.entries])
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_pcm_blob_with_a_wrong_upstream_sha_fails(self):
        pcm = sine_pcm()
        self.put(pcm, self.up(self.DATA))
        res = self.ebuild()
        self.assertTrue(res.errors)
        self.assertNotIn("src/model.onnx.bin", [e.path for e in res.entries])

    def test_non_audio_binary_with_a_wrong_upstream_sha_names_the_mismatch(self):
        data = b"\x81\x82 not audio, not text " + bytes(range(0x80, 0xC0))
        self.put(data, self.up(self.DATA))
        self.assertIn("upstream sha256 mismatch", self.errs(self.ebuild()))

    def test_blob_pin_still_must_match(self):
        self.put(self.DATA, self.up(), blob="a" * 40)
        self.assertIn("moved", self.errs(self.ebuild()).lower())

    def test_an_entry_without_upstream_still_needs_a_known_type(self):
        self.put(self.DATA, None)
        self.assertIn("unidentified binary", self.errs(self.ebuild()))

    def test_audio_check_still_runs_before_upstream(self):
        self.put(wav_bytes(), self.up(wav_bytes()))
        self.assertIn("AUDIO src/model.onnx.bin", self.errs(self.ebuild()))

    def test_malformed_upstream_is_a_manifest_error(self):
        good = self.up()
        bad = {
            "not a mapping": "https://x",
            "missing url": {k: v for k, v in good.items() if k != "url"},
            "missing sha256": {k: v for k, v in good.items() if k != "sha256"},
            "missing license": {k: v for k, v in good.items() if k != "license"},
            "empty url": {**good, "url": ""},
            "empty license": {**good, "license": ""},
            "short sha256": {**good, "sha256": "abc"},
            "upper sha256": {**good, "sha256": good["sha256"].upper()},
            "url with space": {**good, "url": "https://x/a b"},
            "extra key": {**good, "note": "x"},
        }
        for name, up in bad.items():
            with self.subTest(case=name), self.assertRaises(bhm.ManifestError):
                m = yaml.safe_load(yaml.safe_dump(self.m))
                m["nonutf8_allow"] = [{**self.allow_entry("nonutf8_allow", "src/m", "a" * 40),
                                       "upstream": up}]
                bhm.validate_manifest(m)

    def test_scan_tree_carries_the_upstream_provenance(self):
        self.put(self.DATA, self.up())
        tree = bhm.write_tree(self.ebuild().entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("upstream=" + self.URL + "#", out)


class TestPatternFileByPath(ExtBase):
    """Recovery note: the f pattern file is also named by PATH, next to source d."""

    def test_pattern_file_path_is_a_leak_even_with_other_bytes(self):
        src, cfg, m, _c = self.open()
        ps = bhm.load_gate_patterns(src, cfg, PATTERNS_REL)
        for path in (PATTERNS_REL, "deep/" + PATTERNS_REL):
            with self.subTest(path=path):
                res = gate.scan([(path, b"harmless\n")], ps)
                self.assertEqual(res.leaks,
                                 [f"LEAK {path}: is the gate's identity pattern file"])

    def test_the_path_rule_is_a_whole_segment_match(self):
        """endswith("/" + rel), not a substring: a neighbouring name is not the file."""
        src, cfg, m, _c = self.open()
        ps = bhm.load_gate_patterns(src, cfg, PATTERNS_REL)
        for path in ("x" + PATTERNS_REL, PATTERNS_REL + ".bak", "mirrors/ext/other.txt"):
            with self.subTest(path=path):
                self.assertEqual(gate.scan([(path, b"harmless\n")], ps).leaks, [])

    def test_scan_tree_flags_the_pattern_file_by_path_end_to_end(self):
        res = self.ebuild()
        tree = bhm.write_tree(list(res.entries) + [
            bhm.Entry("pkg/" + PATTERNS_REL, "100644", b"harmless\n", "x", "x")], self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_LEAK, out + err)
        self.assertIn("[d:pattern-file]", out)

    def test_a_plain_mirror_has_no_extra_path_rule(self):
        src, cfg, m, _c = self.open()
        ps = bhm.load_gate_patterns(src, cfg)
        self.assertEqual(gate.scan([(PATTERNS_REL, b"harmless\n")], ps).leaks, [])


class TestExtensionVetRunsOnEveryBlob(ExtBase):
    """A UTF-8-decodable blob named like audio is FATAL (AUDIO by extension) in every
    external-mirror class, unless it is in audio_allow. The extension line never depends
    on the bytes being binary."""

    EXTS = (".pcm", ".mel.f32", ".f32", ".raw", ".wav", ".s16", ".u8", ".m4a")
    TEXT = b"this decodes as plain UTF-8 text, no NUL\n"

    def test_include(self):
        for ext in self.EXTS:
            with self.subTest(ext=ext):
                self.cfiles = {f"src/x{ext}": self.TEXT}
                self.csha = self.commit_content()
                self.assertIn(f"AUDIO src/x{ext}: extension {ext}", self.errs(self.ebuild()))

    def test_files_generated(self):
        for ext in self.EXTS:
            with self.subTest(ext=ext):
                self.m["files"] = [{"path": f"x{ext}", "class": "generated"}]
                self.sha = self.commit_pc()
                self.cfiles = {f"x{ext}": self.TEXT}
                self.csha = self.commit_content()
                self.assertIn(f"AUDIO x{ext}: extension", self.errs(self.ebuild()))

    def test_overlay_and_shadow(self):
        for ext in self.EXTS:
            with self.subTest(ext=ext, cls="overlay"):
                p = self.repo / f"mirrors/ext/overlay/fx/x{ext}"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(self.TEXT)
                self.m["files"] = [{"path": f"fx/x{ext}", "class": "overlay"}]
                self.sha = self.commit_pc()
                self.assertIn(f"AUDIO fx/x{ext}: extension", self.errs(self.ebuild()))
            with self.subTest(ext=ext, cls="shadow"):
                s = self.repo / "mirrors/ext/shadows/s.txt"
                s.parent.mkdir(parents=True, exist_ok=True)
                s.write_bytes(self.TEXT)
                self.m["files"] = [{"path": f"x{ext}", "class": "shadow",
                                    "shadow": "shadows/s.txt",
                                    "source_blob": bhm.blob_oid(b"hello\n")}]
                self.sha = self.commit_pc()
                self.assertIn(f"AUDIO x{ext}: extension", self.errs(self.ebuild()))

    def test_audio_allow_admits_each_class_by_exact_path_sha_and_recipe(self):
        self.put_synth({"src/x.mel.f32": self.TEXT},
                       ids={"src/x.mel.f32": self.TEXT, "fx/x.pcm": self.TEXT})
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "src/x.mel.f32",
                                                  bhm.blob_oid(self.TEXT))]
        self.sha = self.commit_pc()
        self.assertEqual(self.ebuild().errors, [])
        p = self.repo / "mirrors/ext/overlay/fx/x.pcm"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.TEXT)
        self.m["files"] = [{"path": "README.md", "class": "generated"},
                           {"path": "fx/x.pcm", "class": "overlay"}]
        self.m["audio_allow"] = [self.allow_entry("audio_allow", q, bhm.blob_oid(self.TEXT))
                                 for q in ("src/x.mel.f32", "fx/x.pcm")]
        self.sha = self.commit_pc()
        self.assertEqual(self.ebuild().errors, [])

    def test_scan_tree_flags_a_text_blob_named_like_audio(self):
        res = self.ebuild()
        tree = bhm.write_tree(list(res.entries) + [bhm.Entry("clip.pcm", "100644", self.TEXT,
                                                             "x", "x")], self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("AUDIO clip.pcm: extension .pcm", out + err)


class TestSyntheticAudio(ExtBase):
    """Recovery D15 round 2: deliberately published SYNTHETIC audio is admitted only when an
    audio_allow entry names a shipped, content-repo recipe whose digest list vouches for
    the exact bytes."""

    CLIP = "src/clip.wav"
    WAV = wav_bytes()

    def allow(self, path=None, data=None, **kw):
        data = self.WAV if data is None else data
        path = path or self.CLIP
        self.m["audio_allow"] = [self.allow_entry("audio_allow", path, bhm.blob_oid(data),
                                                  **kw)]
        self.sha = self.commit_pc()

    def test_binary_wav_with_a_json_list_recipe_is_admitted(self):
        self.put_synth({self.CLIP: self.WAV}, recipe=self.recipe_json({self.CLIP: self.WAV}))
        self.allow()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}[self.CLIP], self.WAV)
        self.assertIn(f"ADMITTED-SYNTHETIC {self.CLIP} recipe=src/clips.json "
                      f"spec_id={self.CLIP}", res.notes)
        self.assertIn(" synthetic=1 ", res.verdict)

    def test_top_level_list_and_spec_id_key_variants(self):
        doc = json.dumps([{"spec_id": "tone-1k", "sha256": hashlib.sha256(self.WAV).hexdigest()}])
        self.put_synth({self.CLIP: self.WAV}, recipe=doc.encode())
        self.allow(spec_id="tone-1k")
        self.assertEqual(self.ebuild().errors, [])

    def test_binary_wav_with_a_fenced_text_recipe_is_admitted(self):
        self.put_synth({self.CLIP: self.WAV}, recipe_path="src/CLIPS.md",
                       recipe=self.recipe_fenced({"tone-1k": self.WAV}))
        self.allow(recipe="src/CLIPS.md", spec_id="tone-1k")
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertIn("ADMITTED-SYNTHETIC src/clip.wav recipe=src/CLIPS.md spec_id=tone-1k",
                      res.notes)

    def test_recipe_may_be_a_rule_free_files_generated_entry(self):
        self.m["files"].append({"path": "CLIPS.md", "class": "generated"})
        self.put_synth({self.CLIP: self.WAV}, recipe_path="CLIPS.md",
                       recipe=self.recipe_fenced({"t": self.WAV}))
        self.allow(recipe="CLIPS.md", spec_id="t")
        self.assertEqual(self.ebuild().errors, [])

    def test_no_nonutf8_entry_is_needed_and_none_can_admit_a_wav(self):
        self.put_synth({self.CLIP: self.WAV})
        self.allow()
        self.assertEqual(self.ebuild().errors, [])
        self.m.pop("audio_allow")
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", self.CLIP,
                                                    bhm.blob_oid(self.WAV))]
        self.sha = self.commit_pc()
        self.assertIn(f"AUDIO {self.CLIP}", self.errs(self.ebuild()))

    def test_one_byte_flip_fails_on_the_blob_pin(self):
        self.put_synth({self.CLIP: self.WAV})
        self.allow()
        flipped = bytes([self.WAV[0] ^ 1]) + self.WAV[1:]
        self.put_synth({self.CLIP: flipped}, ids={self.CLIP: self.WAV})
        self.assertIn("moved", self.errs(self.ebuild()).lower())

    def test_flip_with_the_blob_pin_fixed_up_fails_on_the_recipe_sha256(self):
        flipped = bytes([self.WAV[0] ^ 1]) + self.WAV[1:]
        self.put_synth({self.CLIP: flipped}, ids={self.CLIP: self.WAV})
        self.allow(data=flipped)
        res = self.ebuild()
        self.assertIn("sha256 mismatch against recipe src/clips.json", self.errs(res))
        self.assertNotIn(self.CLIP, [e.path for e in res.entries])
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_absent_spec_id_fails(self):
        self.put_synth({self.CLIP: self.WAV}, ids={"another": self.WAV})
        self.allow()
        self.assertIn(f"spec_id {self.CLIP!r} is not in recipe", self.errs(self.ebuild()))

    def test_recipe_in_an_excluded_path_fails(self):
        self.put_synth({self.CLIP: self.WAV}, recipe_path="docs/clips.json",
                       recipe=self.recipe_json({self.CLIP: self.WAV}))
        self.allow(recipe="docs/clips.json")
        self.assertIn("not an included, shipped payload file", self.errs(self.ebuild()))

    def test_recipe_that_is_not_shipped_fails(self):
        # in the content repo but matched by nothing: not shipped (and UNCLASSIFIED)
        self.put_synth({self.CLIP: self.WAV}, recipe_path="tools/clips.json",
                       recipe=self.recipe_json({self.CLIP: self.WAV}))
        self.allow(recipe="tools/clips.json")
        msg = self.errs(self.ebuild())
        self.assertIn("not an included, shipped payload file", msg)
        self.assertIn("UNCLASSIFIED tools/clips.json", msg)

    def test_overlay_or_shadow_only_recipe_does_not_count(self):
        self.cfiles = {self.CLIP: self.WAV}
        self.csha = self.commit_content()
        for cls, rel in (("overlay", "overlay/src/clips.json"),
                         ("shadow", "shadows/clips.json")):
            with self.subTest(cls=cls):
                p = self.repo / "mirrors/ext" / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(self.recipe_json({self.CLIP: self.WAV}))
                f = {"path": "src/clips.json", "class": cls}
                if cls == "shadow":
                    f.update(shadow="shadows/clips.json", source_blob="a" * 40)
                self.m["files"] = [{"path": "README.md", "class": "generated"}, f]
                self.allow()
                self.assertIn("is not in the content repo", self.errs(self.ebuild()))

    def test_unusable_recipes_fail(self):
        for name, body in {"bad json": b"{not json", "not utf8": noise_bytes(300),
                           "no list": b'{"a": 1}', "bad digest": b'[{"id":"x","sha256":"zz"}]',
                           "empty list": b"[]",
                           "conflicting ids": json.dumps(
                               [{"id": self.CLIP, "sha256": "a" * 64},
                                {"id": self.CLIP, "sha256": "b" * 64}]).encode()}.items():
            with self.subTest(case=name):
                self.put_synth({self.CLIP: self.WAV}, recipe=body)
                self.allow()
                self.assertIn("recipe", self.errs(self.ebuild()))

    def test_fenced_recipe_without_a_block_or_with_a_bad_line_fails(self):
        for body in (b"just prose\n", b"```synthetic-sha256\nonlyone\n```\n"):
            self.put_synth({self.CLIP: self.WAV}, recipe_path="src/CLIPS.md", recipe=body)
            self.allow(recipe="src/CLIPS.md", spec_id="t")
            self.assertIn("recipe src/CLIPS.md", self.errs(self.ebuild()))

    def test_synthetic_text_blob_admitted_and_scan_tree_agrees(self):
        text = b"synthetic text sample\n"
        self.put_synth({"src/s.wav": text})
        self.allow(path="src/s.wav", data=text)
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        tree = bhm.write_tree(res.entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ADMITTED-SYNTHETIC src/s.wav", out)
        self.assertIn(" synthetic=1 ", out)

    def test_scan_tree_re_vets_with_the_same_rule(self):
        self.put_synth({self.CLIP: self.WAV})
        self.allow()
        res = self.ebuild()
        good = bhm.write_tree(res.entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", good)
        self.assertEqual(rc, 0, out + err)
        rogue = bhm.write_tree(list(res.entries) + [bhm.Entry("src/other.wav", "100644",
                               self.WAV, "x", "x")], self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", rogue)
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("AUDIO src/other.wav", out + err)

    def test_verdict_counts_zero_for_an_external_mirror_with_none(self):
        self.assertIn(" synthetic=0 ", self.ebuild().verdict)

    def test_subs_that_would_change_an_admitted_audio_blob_are_fatal(self):
        text = b"the operator voice sample\n"
        self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        self.put_synth({"src/s.wav": text})
        self.allow(path="src/s.wav", data=text)
        msg = self.errs(self.ebuild())
        self.assertIn("AUDIO src/s.wav: protect/subs/rules would change this audio_allow-"
                      "admitted blob", msg)

    def test_rules_that_would_change_an_admitted_files_entry_are_fatal(self):
        text = b"plain sample\n"
        self.m["files"].append({"path": "x.wav", "class": "generated",
                                "rules": [{"append": "tail\n"}]})
        self.put_synth({"x.wav": text})
        self.allow(path="x.wav", data=text)
        self.assertIn("AUDIO x.wav: protect/subs/rules would change", self.errs(self.ebuild()))

    def test_subs_that_would_change_a_recipe_are_fatal(self):
        self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        doc = json.dumps({"note": "the operator made these",
                          "clips": [{"id": self.CLIP, "sha256":
                                     hashlib.sha256(self.WAV).hexdigest()}]}).encode()
        self.put_synth({self.CLIP: self.WAV}, recipe=doc)
        self.allow()
        self.assertIn("RECIPE src/clips.json: protect/subs/rules would change this synthetic "
                      "recipe", self.errs(self.ebuild()))

    def test_unchanged_by_subs_is_fine(self):
        self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        self.put_synth({self.CLIP: self.WAV})
        self.allow()
        self.assertEqual(self.ebuild().errors, [])

    def test_a_digest_fence_nested_in_an_outer_fence_is_not_a_digest_block(self):
        sha = hashlib.sha256(self.WAV).hexdigest()
        nested = f"````markdown\n```synthetic-sha256\nt {sha}\n```\n````\n".encode()
        self.put_synth({self.CLIP: self.WAV}, recipe_path="src/CLIPS.md", recipe=nested)
        self.allow(recipe="src/CLIPS.md", spec_id="t")
        self.assertIn("no ```synthetic-sha256 block", self.errs(self.ebuild()))

    def test_top_level_fence_after_a_closed_outer_fence_still_counts(self):
        sha = hashlib.sha256(self.WAV).hexdigest()
        doc = f"````text\nexample only\n````\n\n```synthetic-sha256\nt {sha}\n```\n".encode()
        self.put_synth({self.CLIP: self.WAV}, recipe_path="src/CLIPS.md", recipe=doc)
        self.allow(recipe="src/CLIPS.md", spec_id="t")
        self.assertEqual(self.ebuild().errors, [])

    def test_crlf_recipe_is_still_refused(self):
        sha = hashlib.sha256(self.WAV).hexdigest()
        doc = f"```synthetic-sha256\r\nt {sha}\r\n```\r\n".encode()
        self.put_synth({self.CLIP: self.WAV}, recipe_path="src/CLIPS.md", recipe=doc)
        self.allow(recipe="src/CLIPS.md", spec_id="t")
        self.assertIn("recipe src/CLIPS.md", self.errs(self.ebuild()))

    def test_unused_synthetic_entry_is_an_error(self):
        self.put_synth({"src/a.py": b"x=1\n"})
        self.allow(path="src/never.wav", data=b"x")
        self.assertIn("unused", self.errs(self.ebuild()).lower())


class TestRejectedInputNeverPasses(ExtBase):
    """Fix round 3 item 1: a rejected input never carries a LEAKGATE PASS line."""

    def tree_of(self, extra=()):
        res = self.ebuild()
        return bhm.write_tree(list(res.entries) + [
            bhm.Entry(p, "100644", d, "x", "x") for p, d in extra], self.repo)

    def test_scan_rejecting_a_voice_wav_tree_prints_fail_not_pass(self):
        rc, out, err = self.ecli_out("scan", "--tree", self.tree_of([("voice.wav", wav_bytes())]))
        self.assertEqual(rc, bhm.EXIT_MISMATCH)
        self.assertNotIn("LEAKGATE PASS", out + err)
        line = [ln for ln in (out + err).splitlines() if ln.startswith("LEAKGATE")]
        self.assertEqual(len(line), 1)
        self.assertTrue(line[0].startswith("LEAKGATE FAIL mirror=ext "), line[0])
        self.assertRegex(line[0], r"reason=AUDIO,tree-mismatch$")

    def test_scan_rejecting_a_clean_but_unbuilt_tree_prints_fail_not_pass(self):
        rc, out, err = self.ecli_out("scan", "--tree", self.tree_of([("extra.txt", b"ok\n")]))
        self.assertEqual(rc, bhm.EXIT_MISMATCH)
        self.assertNotIn("LEAKGATE PASS", out + err)
        self.assertIn("reason=tree-mismatch", out)

    def test_a_matching_tree_still_prints_pass(self):
        rc, out, err = self.ecli_out("scan", "--tree", self.tree_of())
        self.assertEqual(rc, 0)
        self.assertIn("LEAKGATE PASS mirror=ext ", out)
        self.assertNotIn("reason=", out)

    def _stale(self):
        s = self.repo / "mirrors/ext/shadows/README.md"
        s.parent.mkdir(parents=True, exist_ok=True)
        s.write_bytes(b"shadow text\n")
        self.m["files"] = [{"path": "README.md", "class": "shadow", "shadow": "shadows/README.md",
                            "source_blob": "a" * 40}]
        self.sha = self.commit_pc()

    def test_stale_external_build_and_check_do_not_print_pass(self):
        self._stale()
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_STALE)
        self.assertNotIn("LEAKGATE PASS", out + err)
        self.assertIn("LEAKGATE FAIL", err)
        self.assertIn("reason=stale", err)
        code, report = bhm.check(self.ebuild(), self.open()[2], "0" * 40)
        self.assertEqual(code, bhm.EXIT_STALE)
        self.assertFalse(any(ln.startswith("LEAKGATE PASS") for ln in report), report)

    def test_check_tree_mismatch_on_an_external_mirror_is_not_a_pass(self):
        res = self.ebuild()
        wrong = bhm.write_tree(list(res.entries) + [bhm.Entry("z.txt", "100644", b"z\n",
                                                            "x", "x")], self.repo)
        code, report = bhm.check(res, self.open()[2], wrong, self.repo)
        self.assertEqual(code, bhm.EXIT_MISMATCH)
        self.assertFalse(any(ln.startswith("LEAKGATE PASS") for ln in report), report)


class TestScanStale(ExtBase):
    """Fix round 4: a stale rebuild at the pins is a scan finding (FAIL reason=stale)."""

    def stale(self):
        s = self.repo / "mirrors/ext/shadows/README.md"
        s.parent.mkdir(parents=True, exist_ok=True)
        s.write_bytes(b"shadow text\n")
        self.m["files"] = [{"path": "README.md", "class": "shadow", "shadow": "shadows/README.md",
                            "source_blob": "a" * 40}]
        self.sha = self.commit_pc()

    def test_own_tree_of_a_stale_build_is_not_a_pass(self):
        self.stale()
        tree = bhm.write_tree(self.ebuild().entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_STALE, out + err)
        self.assertNotIn("LEAKGATE PASS", out + err)
        self.assertIn("LEAKGATE FAIL", out)
        self.assertIn("reason=stale", out)
        self.assertIn("STALE README.md", out)

    def test_stale_and_mismatch_together_exit_one_with_both_reasons(self):
        self.stale()
        res = self.ebuild()
        tree = bhm.write_tree(list(res.entries) + [bhm.Entry("extra.txt", "100644", b"x\n",
                                                            "x", "x")], self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_MISMATCH)
        self.assertIn("reason=stale,tree-mismatch", out)


class TestFindingsAreScrubbed(ExtBase):
    """T-6832 (Fable carry-in): the scan/build finding lines (STALE, tree mismatch, the
    diagnostic vet of differing blobs, ADMITTED notes) go through the same withheld-path
    set as the leak lines. A path that is itself a pattern hit never reaches the output,
    and a line the scrubber does not recognise is withheld whole (fail closed)."""

    HIT = "ZEBRAFISH-9"

    def tree_with(self, extra):
        res = self.ebuild()
        return bhm.write_tree(list(res.entries) + [
            bhm.Entry(p, "100644", d, "x", "x") for p, d in extra], self.repo)

    def test_scan_vet_diagnostic_does_not_print_a_path_name_hit(self):
        tree = self.tree_with([(self.HIT + ".wav", wav_bytes()),
                               ("src/" + self.HIT + ".bin", noise_bytes())])
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_LEAK, out + err)
        self.assertNotIn("ZEBRAFISH", out + err)
        self.assertIn("<path withheld>", out)
        self.assertIn("tree mismatch", out)          # the mismatch finding itself stays

    def test_show_matches_is_the_only_way_to_see_the_path(self):
        tree = self.tree_with([(self.HIT + ".wav", wav_bytes())])
        rc, out, err = self.ecli_out("scan", "--tree", tree, "--show-matches")
        self.assertIn("ZEBRAFISH", out + err)

    def test_scan_stale_line_does_not_print_a_path_name_hit(self):
        self.m["files"] = [{"path": self.HIT + ".md", "class": "shadow",
                            "shadow": "shadows/s.md", "source_blob": "a" * 40}]
        self.m["exclude"] = [{"glob": "README.md", "reason": "x"},
                             {"glob": "docs/*", "reason": "docs"}]
        s = self.repo / "mirrors/ext/shadows/s.md"
        s.parent.mkdir(parents=True, exist_ok=True)
        s.write_bytes(b"shadow text\n")
        self.sha = self.commit_pc()
        tree = bhm.write_tree(self.ebuild().entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertNotIn("ZEBRAFISH", out + err)
        self.assertIn("STALE <path withheld>", out)
        rc, out, err = self.ecli_out("build")
        self.assertNotIn("ZEBRAFISH", out + err)

    def test_build_notes_do_not_print_a_path_name_hit(self):
        res = bhm.BuildResult()
        path = f"src/{self.HIT}.png"
        res.leaks = [f"LEAK {path}: [f:L1] {self.HIT!r} in the path"]
        res.notes = [f"ADMITTED {path}: PNG binary; not_audio: x"]
        res.errors = [f"AUDIO {path}: content RIFF/WAVE"]
        bhm.redact_output(res)
        self.assertNotIn("ZEBRAFISH", "\n".join(res.notes + res.errors + res.leaks))
        self.assertEqual(res.notes, ["ADMITTED <path withheld>: PNG binary; not_audio: x"])

    def test_unrecognised_finding_line_is_withheld_whole(self):
        withheld = {"src/ZEBRAFISH-9.py"}
        got = bhm.scrub_finding_lines(
            ["STALE a.md: source a.md is gone", "tree mismatch: scanned x, build y",
             "AUDIO src/ZEBRAFISH-9.py: content RIFF/WAVE", "NON-UTF-8 b: x",
             "something new with ZEBRAFISH-9 in it"], withheld)
        self.assertEqual(got[0], "STALE a.md: source a.md is gone")
        self.assertEqual(got[1], "tree mismatch: scanned x, build y")
        self.assertEqual(got[2], "AUDIO <path withheld>: content RIFF/WAVE")
        self.assertEqual(got[3], "NON-UTF-8 b: x")
        self.assertEqual(got[4], bhm.UNRECOGNISED_FINDING)
        self.assertNotIn("ZEBRAFISH", "".join(got))

    def test_every_finding_prefix_the_tool_emits_is_recognised(self):
        """A new message kind must be added to FINDING_PREFIXES, or it prints withheld."""
        src = Path(bhm.__file__).read_text()
        emitted = set(re.findall(
            r'(?:errors|stale|notes)\.append\(\s*f?"([A-Z][A-Za-z0-9-]*(?: UTF-8| overlay|'
            r' shadow| source)?)[ :]', src))
        emitted |= {"tree mismatch"}
        for kind in emitted:
            with self.subTest(kind=kind):
                self.assertTrue(any(kind.startswith(p) or p.startswith(kind)
                                    for p in bhm.FINDING_PREFIXES), kind)


class TestRegexSubs(ExtBase):
    """T-6832 (B), Recovery's four constraints on `regex_subs`: (1) the replacement is a
    LITERAL string (no backrefs); (2) a `reason` and a real-shape `fixture` per rule, and
    the pattern must match its fixture at load time; (3) only matched spans change;
    (4) a rule that matches nothing across the whole build is a WARN, not a failure."""

    RULE = {"pattern": r"ZEBRAFISH-\d+", "replace": "[id]",
            "reason": "synthetic id token", "fixture": "see ZEBRAFISH-42 here"}

    def setm(self, *rules):
        self.m["regex_subs"] = [dict(r) for r in rules]
        self.sha = self.commit_pc()

    def put(self, files):
        self.cfiles = files
        self.csha = self.commit_content()

    def data(self, res):
        return {e.path: e.data for e in res.entries}

    # (1) literal replacement
    def test_replacement_is_applied_to_included_and_generated_files(self):
        self.setm(self.RULE)
        self.put({"README.md": b"top ZEBRAFISH-7\n", "src/a.py": b"# ZEBRAFISH-1 and ZEBRAFISH-22\n"})
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        d = self.data(res)
        self.assertEqual(d["README.md"], b"top [id]\n")
        self.assertEqual(d["src/a.py"], b"# [id] and [id]\n")

    def test_backref_looking_replacements_are_config_errors(self):
        for bad in (r"\1", r"x\g<0>y", r"\g<name>", r"a\9"):
            with self.subTest(replace=bad):
                self.setm({**self.RULE, "replace": bad})
                with self.assertRaises(bhm.ManifestError) as cm:
                    self.open()
                self.assertIn("backref", str(cm.exception))
                self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_replacement_is_never_interpreted_by_re(self):
        self.setm({**self.RULE, "replace": "$1 \\n %s {0}"})
        self.put({"README.md": b"ZEBRAFISH-7\n"})
        self.assertEqual(self.data(self.ebuild())["README.md"], b"$1 \\n %s {0}\n")

    # (2) reason + fixture, verified at load time
    def test_reason_and_fixture_are_required(self):
        for drop in ("reason", "fixture"):
            with self.subTest(drop=drop):
                rule = {k: v for k, v in self.RULE.items() if k != drop}
                self.setm(rule)
                with self.assertRaises(bhm.ManifestError):
                    self.open()

    def test_empty_reason_or_fixture_is_refused(self):
        for key in ("reason", "fixture"):
            with self.subTest(key=key):
                self.setm({**self.RULE, key: ""})
                with self.assertRaises(bhm.ManifestError):
                    self.open()

    def test_a_pattern_that_misses_its_fixture_is_a_config_error(self):
        self.setm({**self.RULE, "fixture": "nothing to see"})
        with self.assertRaises(bhm.ManifestError) as cm:
            self.open()
        self.assertIn("fixture", str(cm.exception))
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_bad_regex_and_empty_matching_pattern_and_unknown_key_are_refused(self):
        for name, rule in {"uncompilable": {**self.RULE, "pattern": "(ZEBRA"},
                           "matches empty": {**self.RULE, "pattern": r"Z*"},
                           "unknown key": {**self.RULE, "flags": "i"}}.items():
            with self.subTest(case=name):
                self.setm(rule)
                with self.assertRaises(bhm.ManifestError):
                    self.open()

    def test_regex_subs_must_be_a_list_of_mappings(self):
        self.m["regex_subs"] = "ZEBRAFISH"
        self.sha = self.commit_pc()
        with self.assertRaises(bhm.ManifestError):
            self.open()

    # (3) unchanged-bytes guard
    def test_only_matched_spans_change(self):
        text = "a ZEBRAFISH-1\r\n\tb  ZEBRAFISH-22 \u00e9\u4e2d\nZEBRAFISH-3"
        pat = re.compile(self.RULE["pattern"])
        out, n = bhm._spliced(text, pat, "[id]")
        self.assertEqual(n, 3)
        self.assertEqual(out, "a [id]\r\n\tb  [id] \u00e9\u4e2d\n[id]")
        # outside the matches the output is the input, byte for byte
        self.assertEqual(re.split(r"\[id\]", out), re.split(self.RULE["pattern"], text))
        self.assertEqual(bhm.apply_subs(text, [], [], [self.RULE]), out)

    def test_a_file_with_no_match_is_byte_identical(self):
        self.setm(self.RULE)
        self.put({"README.md": b"plain \xc3\xa9 text\r\n", "src/a.py": b"x = 1\n"})
        d = self.data(self.ebuild())
        self.assertEqual(d["README.md"], b"plain \xc3\xa9 text\r\n")
        self.assertEqual(d["src/a.py"], b"x = 1\n")

    def test_protected_literals_survive_a_regex_sub(self):
        self.m["protect"] = ["ZEBRAFISH-99"]
        self.setm(self.RULE)
        self.put({"README.md": b"ZEBRAFISH-99 ZEBRAFISH-5\n"})
        self.assertEqual(self.data(self.ebuild())["README.md"], b"ZEBRAFISH-99 [id]\n")

    # (4) zero-match WARN
    def test_a_rule_matching_nothing_warns_and_does_not_fail(self):
        self.setm(self.RULE, {**self.RULE, "pattern": r"QUOKKA-\d+", "fixture": "QUOKKA-1"})
        self.put({"README.md": b"ZEBRAFISH-1\n"})
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertTrue(res.verdict.startswith("LEAKGATE PASS"), res.verdict)
        warns = [n for n in res.notes if n.startswith("WARN ")]
        self.assertEqual(len(warns), 1, res.notes)
        self.assertIn("regex_subs[1]", warns[0])
        self.assertNotIn("QUOKKA", warns[0])          # the pattern is never echoed

    def test_no_warn_when_every_rule_matched_somewhere_in_the_build(self):
        self.setm(self.RULE)
        self.put({"README.md": b"plain\n", "src/a.py": b"ZEBRAFISH-1\n"})
        self.assertEqual([n for n in self.ebuild().notes if n.startswith("WARN ")], [])

    def test_the_warn_survives_the_cli_scrub(self):
        self.setm(self.RULE)
        self.put({"README.md": b"plain\n"})
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_OK, out + err)
        self.assertIn("WARN regex_subs[0]", out + err)
        self.assertNotIn(bhm.UNRECOGNISED_FINDING, out + err)

    # ---- fix round 1 (Fable): zero-width matches, sentinel handling, gate pins ----
    def test_zero_width_patterns_are_refused_by_the_splice(self):
        for name, pat in {"word boundary": r"\b", "lookahead": r"(?=Q)",
                                "lookbehind": r"(?<=a)",
                                "alternation with an empty branch": r"QUOKKA|(?=h)"}.items():
            with self.subTest(case=name):
                with self.assertRaises(bhm.ManifestError) as cm:
                    bhm._spliced("aQUOKKA h", re.compile(pat), "[x]")
                self.assertIn("zero-width", str(cm.exception))

    def test_zero_width_on_the_fixture_is_a_load_time_config_error(self):
        for pat, fix in ((r"\b", "a b"), (r"(?=Q)", "Q"), (r"(?<=a)", "a")):
            with self.subTest(pattern=pat):
                self.setm({**self.RULE, "pattern": pat, "fixture": fix})
                with self.assertRaises(bhm.ManifestError):
                    self.open()
                self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_a_zero_width_branch_only_hit_at_build_time_is_exit_2(self):
        """The fixture has no zero-width match, a source does: caught in the splice."""
        self.setm({**self.RULE, "pattern": r"QUOKKA|(?=h)", "fixture": "QUOKKA"})
        self.put({"README.md": b"say hi\n"})
        with self.assertRaises(bhm.ManifestError):
            self.ebuild()
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_CONFIG, out + err)

    def test_invalid_regex_error_does_not_echo_the_regex_text(self):
        self.setm({**self.RULE, "pattern": "(QUOKKA"})
        with self.assertRaises(bhm.ManifestError) as cm:
            self.open()
        self.assertNotIn("QUOKKA", str(cm.exception))
        self.assertIn("regex_subs[0]", str(cm.exception))
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_CONFIG)
        self.assertNotIn("QUOKKA", out + err)

    # ---- sentinel handling (nit N1) ----
    def test_a_match_spanning_a_protected_literal_is_refused(self):
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.apply_subs("a ZEBRAFISH-99 \u00e9", ["ZEBRAFISH-99"], [],
                           [{"pattern": r"[^\x00-\x7f]+", "replace": "?"}])
        self.assertIn("protected", str(cm.exception))

    def test_a_pattern_targeting_the_sentinel_is_refused(self):
        rule = {"pattern": r"[\ue000-\uf8ff]|QUOKKA", "replace": "x"}
        with self.assertRaises(bhm.ManifestError):
            bhm.apply_subs("ZEBRAFISH-99 QUOKKA", ["ZEBRAFISH-99"], [], [rule])
        # the same rule with nothing protected is fine
        self.assertEqual(bhm.apply_subs("QUOKKA", [], [], [rule]), "x")

    def test_a_sentinel_left_in_the_output_is_refused(self):
        sent = bhm._mask_key(5)   # no protect literal owns it, so unmasking leaves it
        real = bhm._apply_rule
        try:
            bhm._apply_rule = lambda i, rs, text, path: (text + sent, 1)   # a buggy splice
            with self.assertRaises(bhm.ManifestError) as cm:
                bhm.apply_subs("x ZEBRAFISH-99", ["ZEBRAFISH-99"], [], [self.RULE])
        finally:
            bhm._apply_rule = real
        self.assertIn("sentinel", str(cm.exception))

    def test_a_sentinel_refusal_is_exit_2_through_the_cli(self):
        self.m["protect"] = ["ZEBRAFISH-99"]
        self.setm({"pattern": r"[^\x00-\x7f]+|QUOKKA", "replace": "?", "reason": "r",
                   "fixture": "QUOKKA"})
        self.put({"README.md": b"ZEBRAFISH-99\n"})
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    # ---- unchanged-bytes property (N2) ----
    def test_bytes_outside_matched_spans_are_identical(self):
        text = "head\r\n ZEBRAFISH-1 mid\t\u00e9 ZEBRAFISH-22 tail\n"
        out, n = bhm._spliced(text, re.compile(self.RULE["pattern"]), "")
        self.assertEqual(n, 2)
        self.assertEqual(out, "head\r\n  mid\t\u00e9  tail\n")

    # ---- pins on behaviour that was already correct (item 2) ----
    def test_a_replacement_that_is_itself_a_gate_hit_fails_the_leak_gate(self):
        self.setm({**self.RULE, "pattern": r"QUOKKA", "replace": "ZEBRAFISH-9",
                   "fixture": "QUOKKA"})
        self.put({"README.md": b"a QUOKKA b\n"})
        res = self.ebuild()
        self.assertTrue(res.verdict.startswith("LEAKGATE FAIL"), res.verdict)
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_LEAK, out + err)
        self.assertNotIn("ZEBRAFISH", out + err)

    def test_a_hit_assembled_by_deletion_fails_the_leak_gate(self):
        self.setm({**self.RULE, "pattern": r"QUOKKA-1", "replace": "", "fixture": "QUOKKA-1"})
        self.put({"README.md": b"ZEBRAQUOKKA-1FISH-7\n"})
        res = self.ebuild()
        self.assertEqual(self.data(res)["README.md"], b"ZEBRAFISH-7\n")
        self.assertTrue(res.verdict.startswith("LEAKGATE FAIL"), res.verdict)
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_LEAK, out + err)
        self.assertNotIn("ZEBRAFISH", out + err)

    def test_a_regex_sub_that_would_change_a_synthetic_recipe_is_refused(self):
        self.setm({**self.RULE, "pattern": r"QUOKKA", "replace": "x", "fixture": "QUOKKA"})
        doc = json.dumps({"note": "QUOKKA made these", "clips": [
            {"id": "src/s.wav", "sha256": hashlib.sha256(b"sample\n").hexdigest()}]}).encode()
        self.put_synth({"src/s.wav": b"sample\n"}, recipe=doc)
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "src/s.wav",
                                                  bhm.blob_oid(b"sample\n"))]
        self.sha = self.commit_pc()
        self.assertIn("RECIPE src/clips.json: protect/subs/rules would change this synthetic "
                      "recipe", self.errs(self.ebuild()))

    def test_a_regex_sub_that_would_change_an_audio_allow_blob_is_refused(self):
        self.setm({**self.RULE, "pattern": r"QUOKKA", "replace": "x", "fixture": "QUOKKA"})
        text = b"QUOKKA sample\n"
        self.put_synth({"src/s.wav": text})
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "src/s.wav",
                                                  bhm.blob_oid(text))]
        self.sha = self.commit_pc()
        self.assertIn("AUDIO src/s.wav: protect/subs/rules would change this audio_allow-"
                      "admitted blob", self.errs(self.ebuild()))

    def test_an_admitted_binary_ships_byte_exact_even_when_a_rule_matches_its_bytes(self):
        png = png_file(tail=b"QUOKKA")
        self.setm({**self.RULE, "pattern": r"QUOKKA", "replace": "x", "fixture": "QUOKKA"})
        self.cfiles = {"src/p.png": png}
        self.csha = self.commit_content()
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "src/p.png",
                                                    bhm.blob_oid(png))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual(self.data(res)["src/p.png"], png)


class TestRegexSubsBound(ExtBase):
    """T-6856: a wall-clock bound on regex_subs, and rule index + path in its errors."""
    CAT = {"pattern": r"(x+)+y", "replace": "[r]", "reason": "r", "fixture": "xxy"}
    OK = {"pattern": r"ZEBRAFISH-\d+", "replace": "[id]", "reason": "r",
          "fixture": "ZEBRAFISH-1"}

    def setUp(self):
        super().setUp()
        self._budget = bhm.REGEX_BUDGET_S

    def tearDown(self):
        bhm.REGEX_BUDGET_S = self._budget
        bhm._shutdown_worker()
        super().tearDown()

    def test_catastrophic_pattern_is_bounded_and_names_rule_and_path(self):
        import time
        bhm.REGEX_BUDGET_S = 0.2
        t0 = time.monotonic()
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.apply_subs("x" * 40, [], [], [self.OK, self.CAT], path="docs/a.md")
        self.assertLess(time.monotonic() - t0, 5)
        msg = str(cm.exception)
        self.assertIn("regex_subs[1]", msg)
        self.assertIn("docs/a.md", msg)

    def test_quadratic_single_repeat_scan_is_bounded(self):
        """A lone `[a-z]+@` over a long run is quadratic and NOT signal-interruptible in
        _sre, so only a killable worker bounds it (T-6856 fix round 1)."""
        import time
        bhm.REGEX_BUDGET_S = 0.5
        rule = {**self.OK, "pattern": r"[a-z]+@", "fixture": "ab@"}
        t0 = time.monotonic()
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.apply_subs("a" * 2_000_000, [], [], [self.OK, rule], path="docs/q.md")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertIn("regex_subs[1]", str(cm.exception))
        self.assertIn("docs/q.md", str(cm.exception))

    def test_no_child_process_survives_a_timeout_or_a_normal_build(self):
        import multiprocessing
        bhm.REGEX_BUDGET_S = 0.2
        with self.assertRaises(bhm.ManifestError):
            bhm.apply_subs("x" * 40, [], [], [self.CAT], path="p")
        self.assertEqual(multiprocessing.active_children(), [])
        bhm.REGEX_BUDGET_S = 5.0
        self.m["regex_subs"] = [dict(self.OK)]
        self.sha = self.commit_pc()
        self.cfiles = {"README.md": b"top ZEBRAFISH-7\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertEqual({e.path: e.data for e in res.entries}["README.md"], b"top [id]\n")
        self.assertEqual(multiprocessing.active_children(), [])

    def test_the_worker_is_reused_and_a_dead_worker_is_replaced(self):
        import multiprocessing
        bhm.apply_subs("ZEBRAFISH-1", [], [], [self.OK], path="p")
        w = bhm._WORKER
        bhm.apply_subs("ZEBRAFISH-2", [], [], [self.OK], path="p")
        self.assertIs(bhm._WORKER, w)
        w.proc.kill()
        w.proc.join()
        self.assertEqual(bhm.apply_subs("ZEBRAFISH-3", [], [], [self.OK], path="p"), "[id]")
        self.assertIsNot(bhm._WORKER, w)
        bhm._shutdown_worker()
        self.assertEqual(multiprocessing.active_children(), [])

    def test_hits_are_counted_through_the_worker(self):
        hits = {}
        bhm.apply_subs("ZEBRAFISH-1 ZEBRAFISH-2", [], [], [self.OK], hits, path="p")
        self.assertEqual(hits, {0: 2})

    def test_a_daemonic_caller_fails_closed(self):
        import multiprocessing
        real = multiprocessing.current_process

        class _D:
            daemon = True
        try:
            multiprocessing.current_process = lambda: _D()
            with self.assertRaises(bhm.ManifestError) as cm:
                bhm.apply_subs("ZEBRAFISH-1", [], [], [self.OK], path="docs/f.md")
        finally:
            multiprocessing.current_process = real
        self.assertIn("regex_subs[0]", str(cm.exception))
        self.assertIn("docs/f.md", str(cm.exception))

    def test_zero_width_error_names_rule_and_path(self):
        rule = {**self.OK, "pattern": r"QUOKKA|(?=h)"}
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.apply_subs("say hi", [], [], [self.OK, rule], path="docs/b.md")
        self.assertIn("regex_subs[1]", str(cm.exception))
        self.assertIn("docs/b.md", str(cm.exception))
        self.assertIn("zero-width", str(cm.exception))

    def test_protected_span_error_names_rule_and_path(self):
        rule = {**self.OK, "pattern": r"A.*C"}
        with self.assertRaises(bhm.ManifestError) as cm:
            bhm.apply_subs("A ZEBRAFISH-99 C", ["ZEBRAFISH-99"], [], [rule], path="docs/c.md")
        self.assertIn("regex_subs[0]", str(cm.exception))
        self.assertIn("docs/c.md", str(cm.exception))

    def test_sentinel_survived_error_names_the_path(self):
        sent = bhm._mask_key(5)
        real = bhm._apply_rule
        try:
            bhm._apply_rule = lambda i, rs, text, path: (text + sent, 1)
            with self.assertRaises(bhm.ManifestError) as cm:
                bhm.apply_subs("x ZEBRAFISH-99", ["ZEBRAFISH-99"], [], [self.OK],
                               path="docs/d.md")
        finally:
            bhm._apply_rule = real
        self.assertIn("docs/d.md", str(cm.exception))
        self.assertIn("sentinel", str(cm.exception))

    def test_build_errors_carry_the_source_path(self):
        self.m["regex_subs"] = [{**self.OK, "pattern": r"QUOKKA|(?=h)", "fixture": "QUOKKA"}]
        self.sha = self.commit_pc()
        self.cfiles = {"README.md": b"say hi\n"}
        self.csha = self.commit_content()
        with self.assertRaises(bhm.ManifestError) as cm:
            self.ebuild()
        self.assertIn("regex_subs[0]", str(cm.exception))
        self.assertIn("README.md", str(cm.exception))


class TestOpaqueContainers(ExtBase):
    """Fix round 3 item 2: archives and compressed containers are opaque to the audio vet
    and the leak gate, so only `upstream` sha256 identity can admit them."""

    MSG = ("archive/compressed container: content is opaque to the gate; exclude it, or "
           "admit by upstream identity")

    @staticmethod
    def blobs() -> dict:
        zbuf, nbuf = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("clips/real.wav", wav_bytes() * 3)
            z.writestr("notes.txt", "token ZEBRAFISH-42\n" * 20)
        with zipfile.ZipFile(nbuf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("mel.npy", b"\x93NUMPY\x01\x00v\x00" + bytes(200))
        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
            info = tarfile.TarInfo("clip.wav")
            info.size = len(wav_bytes())
            tf.addfile(info, io.BytesIO(wav_bytes()))
        return {"src/fix.zip": zbuf.getvalue(), "src/mel.npz": nbuf.getvalue(),
                "src/clip.wav.gz": gzip.compress(wav_bytes() * 3),
                "src/bundle.tgz": tbuf.getvalue(),
                "src/doc.pdf": b"%PDF-1.7\n" + bytes(range(0x80, 0xC0)) + b"\nendstream\n"}

    def fresh(self, path, data):
        for old in (self.crepo / "src").glob("*"):
            old.unlink()
        self.cfiles = {path: data}
        self.csha = self.commit_content()

    def test_each_is_fatal_even_with_a_nonutf8_allow_entry(self):
        for path, data in self.blobs().items():
            with self.subTest(path=path):
                self.fresh(path, data)
                self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", path,
                                                            bhm.blob_oid(data))]
                self.sha = self.commit_pc()
                res = self.ebuild()
                self.assertIn(self.MSG, self.errs(res))
                self.assertNotIn(path, [e.path for e in res.entries])
                self.assertNotIn("not allowlisted: add a nonutf8_allow", self.errs(res))
                self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_each_is_fatal_without_any_entry_and_never_invites_an_allowlist(self):
        for path, data in self.blobs().items():
            with self.subTest(path=path):
                self.fresh(path, data)
                self.m.pop("nonutf8_allow", None)
                self.sha = self.commit_pc()
                msg = self.errs(self.ebuild())
                self.assertIn(self.MSG, msg)
                self.assertNotIn("identified", msg)

    def test_each_is_admitted_by_a_matching_upstream_entry(self):
        for path, data in self.blobs().items():
            with self.subTest(path=path):
                self.fresh(path, data)
                e = self.allow_entry("nonutf8_allow", path, bhm.blob_oid(data))
                e["upstream"] = {"url": "https://example.invalid/" + path.rsplit("/", 1)[1],
                                 "sha256": hashlib.sha256(data).hexdigest(), "license": "MIT"}
                self.m["nonutf8_allow"] = [e]
                self.sha = self.commit_pc()
                res = self.ebuild()
                self.assertEqual(res.errors, [])
                self.assertEqual({q.path: q.data for q in res.entries}[path], data)
                self.assertIn(f"upstream={e['upstream']['url']}#", res.verdict)


class TestScanTreeSourceRootAndSubs(ExtBase):
    """Fix round 3 item 3: equality with the rebuild is the scan check."""

    def pkg(self, files, subs=False):
        self.m["source_root"] = "pkg"
        if subs:
            self.m["subs"] = [{"token": "the operator", "boundary": "L", "replace": "the operator"}]
        self.cfiles = {f"pkg/{k}": v for k, v in files.items()}
        self.csha = self.commit_content()

    def test_source_root_pkg_with_an_allowlisted_png_builds_and_scans_its_own_tree(self):
        self.pkg({"README.md": b"hello\n", "src/a.py": b"x=1\n", "src/logo.png": png_bytes()})
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "pkg/src/logo.png",
                                                    bhm.blob_oid(png_bytes()))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertIn("src/logo.png", [e.path for e in res.entries])
        tree = bhm.write_tree(res.entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("LEAKGATE PASS", out)

    def test_subs_rewritten_files_and_an_admitted_text_blob_scan_clean(self):
        self.pkg({"README.md": b"hello\n", "src/a.py": b"# Ask the operator\n"}, subs=True)
        clip = b"synthetic text sample\n"
        self.cfiles["pkg/src/clip.wav"] = clip
        self.cfiles["pkg/src/clips.json"] = self.recipe_json({"src/clip.wav": clip})
        self.csha = self.commit_content()
        self.m["audio_allow"] = [self.allow_entry("audio_allow", "pkg/src/clip.wav",
                                                  bhm.blob_oid(clip), recipe="pkg/src/clips.json",
                                                  spec_id="src/clip.wav")]
        self.sha = self.commit_pc()
        res = self.ebuild()
        self.assertEqual(res.errors, [])
        self.assertEqual({e.path: e.data for e in res.entries}["src/a.py"],
                         b"# Ask the operator\n")
        tree = bhm.write_tree(res.entries, self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ADMITTED-SYNTHETIC pkg/src/clip.wav recipe=pkg/src/clips.json", out)

    def test_mismatch_diagnostic_maps_payload_paths_back_to_git_paths(self):
        self.pkg({"README.md": b"hello\n", "src/logo.png": png_bytes()})
        self.m["nonutf8_allow"] = [self.allow_entry("nonutf8_allow", "pkg/src/logo.png",
                                                    bhm.blob_oid(png_bytes()))]
        self.sha = self.commit_pc()
        res = self.ebuild()
        tree = bhm.write_tree(list(res.entries) + [bhm.Entry("voice.wav", "100644",
                              wav_bytes(), "x", "x")], self.repo)
        rc, out, err = self.ecli_out("scan", "--tree", tree)
        self.assertEqual(rc, bhm.EXIT_MISMATCH, out + err)
        self.assertIn("AUDIO pkg/voice.wav", out)
        self.assertNotIn("src/logo.png", "\n".join(ln for ln in out.splitlines()
                                                  if ln.startswith(("AUDIO", "NON-UTF-8"))))


class TestPatternSource(ExtBase):
    def test_pattern_file_hit_is_fatal(self):
        self.cfiles = {"src/a.py": b"token = 'ZEBRAFISH-42'\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertTrue(any("[f:" in ln for ln in res.leaks), res.leaks)
        self.assertEqual(self.ecli("build"), bhm.EXIT_LEAK)

    def test_hit_in_a_path_is_fatal_and_redacted(self):
        self.cfiles = {"src/ZEBRAFISH-7.py": b"x\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertTrue(res.leaks)
        red, withheld = gate.redact_leak_lines(res.leaks)
        self.assertIn("src/ZEBRAFISH-7.py", withheld)
        self.assertEqual(red, ["LEAK <path withheld: path-name hit> [f:L1]"])
        rc, out, err = self.ecli_out("build")
        self.assertEqual(rc, bhm.EXIT_LEAK)
        self.assertNotIn("ZEBRAFISH", out + err)

    def test_redaction_keeps_class_only(self):
        line = "LEAK src/a.py:3: [f:L1] 'ZEBRAFISH-42'"
        self.assertEqual(gate.redact_leak_line(line), "LEAK src/a.py:3 [f:L1]")

    def test_missing_pattern_file_is_a_config_error(self):
        self.m["leak_patterns"]["file"] = "mirrors/ext/absent.txt"
        self.sha = self.commit_pc()
        self.assertIn("LEAKGATE", self.errs(self.ebuild()))
        self.assertEqual(self.ecli("build"), bhm.EXIT_CONFIG)

    def test_bad_regex_and_empty_file_are_config_errors(self):
        for text in ("(unclosed\n", "# only a comment\n"):
            with self.subTest(text=text):
                self.pfiles[PATTERNS_REL] = text
                self.sha = self.commit_pc()
                self.assertIn("LEAKGATE", self.errs(self.ebuild()))

    def test_union_digest_covers_the_pattern_file(self):
        a = self.ebuild().verdict
        self.pfiles[PATTERNS_REL] = "ZEBRAFISH-[0-9]+\nOTHER-[0-9]+\n"
        self.sha = self.commit_pc()
        b = self.ebuild().verdict
        union = re.compile(r"union=(\w+)")
        self.assertNotEqual(union.search(a)[1], union.search(b)[1])
        self.assertIn(" f=", a)

    def test_no_verify_seed_tier_coupling(self):
        src = (Path(__file__).parent / "mirror_leak_gate.py").read_text()
        self.assertNotIn("CLASS_TIER", src)

    def test_plain_mirror_union_ignores_the_new_source(self):
        res, _m = self.build_plain()
        self.assertNotIn(" f=", res.verdict)

    def build_plain(self):
        src, cfg, m = bhm.open_mirror(self.repo, self.sha, "x",
                                      manifest_rel="harness/x/mirror/manifest.yaml")
        return bhm.build(src, cfg, m), m


class TestDiff(ExtBase):
    def test_diff_lists_every_new_path_since_the_published_tree(self):
        published = bhm.write_tree(self.ebuild().entries, self.repo)
        self.cfiles = {"src/new.py": b"n=1\n", "src/sub/deeper.py": b"d=1\n"}
        self.csha = self.commit_content()
        res = self.ebuild()
        self.assertEqual(bhm.new_since(res, self.repo, published),
                         ["src/new.py", "src/sub/deeper.py"])
        lines = bhm.diff(res, self.repo, published)
        self.assertIn("+++ only in build: src/new.py (100644)", lines)
        self.assertEqual(self.ecli("diff", "--against", published), 0)

    def test_diff_empty_when_nothing_is_new(self):
        published = bhm.write_tree(self.ebuild().entries, self.repo)
        self.assertEqual(bhm.new_since(self.ebuild(), self.repo, published), [])


class TestGoldenRegression(unittest.TestCase):
    """The claude and codex builds at the pre-T-6831 pantheon-config sha, captured from
    the unmodified tool. Tree sha, the union= digest and every per-source digest must be
    byte-identical; only the tool= field (hash of the tool's own source) is masked."""

    PRE = "da564c52b6f25d4345242ab4b6db82294aae0b1e"
    COMMON = ("a=5c2e4961d5a3889dcc4710919b0a5e39db060bf06e1775fa069e18e28f913934 "
              "b=45f305e2bd7bdbc1d91ba6025706f7c256b8a51929ec88370c5402d130a5d5d7 "
              "c=f727695c664b9fdcf6c6d39fd50407ddd42624bb33eb594691cb2d0e41a7ae4e "
              "d=5f3a518d3446d3b0755f1ede86aa705fbb1f6ec4219471aaec6774f14261429e "
              "e=6025e78b48ff9f28c03662e093f811a1538dde521b573369aa2892150288c226 "
              "d_file=2e4a43f0e90869a0cfae6a15d655d7d4fcc8c90d6026a2fd952ae0d4541de52a "
              "union=0523fe313249881050d07832e949d09eb9aa8d83bd3ad037f201c3bc363ac1ae")
    GOLDEN = {
        "claude": ("3e44e9307df679be0e81db63fd47a3f992c9bdbe", 24, 3),
        "codex": ("e5a343dab2d4256b0e302113f6c3ea99b0163cef", 43, 30),
    }

    def test_claude_and_codex_are_byte_identical(self):
        for mirror, (tree, files, allowlisted) in self.GOLDEN.items():
            with self.subTest(mirror=mirror):
                src, cfg, m = bhm.open_mirror(REPO, self.PRE, mirror)
                res = bhm.build(src, cfg, m)
                self.assertEqual(res.errors, [])
                got = bhm.tree_sha(bhm.listing_of(res.entries, res.object_format))
                self.assertEqual(got, tree)
                masked = re.sub(r"tool=\S+", "tool=X", res.verdict)
                want = (f"LEAKGATE PASS mirror={mirror} source={self.PRE} tree={tree} "
                        f"files={files} leaks=0 allowlisted={allowlisted} tool=X "
                        + self.COMMON)
                self.assertEqual(masked, want)


if __name__ == "__main__":
    unittest.main()
