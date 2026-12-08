"""build_gate snapshot bundles: strict header, receipt limits, verification and exact checkout (real git)."""
from __future__ import annotations

import os
import unittest

from tools.build_gate import build_gate as bg
from tools.test_build_gate_support import BASE, SEAT, RemoteCase, git

TIP = "b" * 40


def hdr(base=BASE, tip=TIP, ref="refs/heads/snap", ver="v2", caps="", extra_pre="", extra_ref=""):
    return (f"# {ver} git bundle\n{caps}-{base} comment\n{extra_pre}{tip} {ref}\n{extra_ref}").encode().rstrip(b"\n")


class HeaderTest(unittest.TestCase):
    def bad(self, head, needle=None):
        with self.assertRaises(bg.Refusal) as cm:
            bg.parse_bundle_header(head, BASE)
        if needle:
            self.assertIn(needle, str(cm.exception))

    def test_valid_v2_and_v3_sha1(self):
        self.assertEqual(bg.parse_bundle_header(hdr(), BASE), bg.BundleInfo(BASE, TIP, "refs/heads/snap"))
        bg.parse_bundle_header(hdr(ver="v3", caps="@object-format=sha1\n"), BASE)
        bg.parse_bundle_header(hdr(ver="v3"), BASE)

    def test_v3_other_capabilities_refused(self):
        self.bad(hdr(ver="v3", caps="@object-format=sha256\n"), "capability")
        self.bad(hdr(ver="v3", caps="@filter=blob:none\n"), "capability")
        self.bad(hdr(ver="v3", caps="@object-format=sha1\n@filter=blob:none\n"), "capability")
        self.bad(hdr(ver="v3", caps="@object-format=sha1\n@object-format=sha1\n"), "capability")
        self.bad(hdr(ver="v3", caps="@future=1\n"), "capability")
        self.bad(hdr(ver="v2", caps="@object-format=sha1\n"), "capability")

    def test_sha256_ids_refused(self):
        self.bad(hdr(base="a" * 64, tip="b" * 64), None)

    def test_prerequisite_rules(self):
        self.bad(hdr(base="c" * 40), "does not match")
        self.bad(hdr(extra_pre="-" + "d" * 40 + " x\n"), "exactly one prerequisite")
        self.bad(b"# v2 git bundle\n" + TIP.encode() + b" refs/heads/snap", "exactly one prerequisite")
        self.bad(hdr() + b"\n-" + b"d" * 40, "after ref")

    def test_ref_rules(self):
        self.bad(hdr(extra_ref="e" * 40 + " refs/heads/other\n"), "exactly one ref")
        self.bad(b"# v2 git bundle\n-" + BASE.encode(), "exactly one ref")
        for ref in ("refs/tags/x", "HEAD", "refs/heads/../x", "refs/heads/a.lock", "refs/heads/a/", "refs/heads/-x",
                    "refs/remotes/o/x", "refs/heads/a b", "refs/heads/" + "a" * 101, "refs/gate/x"):
            self.bad(hdr(ref=ref))

    def test_tip_equals_base_refused(self):
        self.bad(hdr(tip=BASE), "tip equals base")

    def test_garbage(self):
        for g in (b"", b"hello", b"\x00\x01", b"# v1 git bundle\n", b"# v2 git bundle", "# v2 git bundle\né".encode(),
                  b"# v4 git bundle\n"):
            self.bad(g)


class ReceiveTest(RemoteCase):
    def recv(self, data: bytes, allow=True, max_bytes=1 << 20, base=None):
        src = self.path("in.bin")
        with open(src, "wb") as fh:
            fh.write(data)
        fd = os.open(src, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        return bg.receive_snapshot(fd, self.path("out.bundle"), allow, max_bytes, 1.0, base or self.sha)

    def snapshot_bundle(self):
        tip = self.commit(self.origin, "n.txt", "n\n")
        return tip, self.bundle(self.origin, self.sha, tip)

    def test_empty_stdin_is_no_snapshot(self):
        self.assertIsNone(self.recv(b""))
        self.assertIsNone(self.recv(b"", allow=False))

    def test_valid_bundle_stored_with_info(self):
        tip, data = self.snapshot_bundle()
        info = self.recv(data)
        self.assertEqual((info.prereq, info.tip, info.ref), (self.sha, tip, "refs/heads/snap"))
        with open(self.path("out.bundle"), "rb") as fh:
            self.assertEqual(fh.read(), data)
        self.assertEqual(os.stat(self.path("out.bundle")).st_mode & 0o777, 0o600)

    def test_committed_only_command_refuses_any_stdin(self):
        _, data = self.snapshot_bundle()
        for junk in (data, b"x", b"\n"):
            with self.assertRaises(bg.Refusal) as cm:
                self.recv(junk, allow=False)
            self.assertIn("snapshot refused", str(cm.exception))

    def test_oversized_refused_while_reading(self):
        _, data = self.snapshot_bundle()
        with self.assertRaises(bg.Refusal) as cm:
            self.recv(data, max_bytes=len(data) - 1)
        self.assertIn("size cap", str(cm.exception))
        self.recv(data, max_bytes=len(data))

    def test_wrong_base_and_garbage_and_truncated_header(self):
        _, data = self.snapshot_bundle()
        for bad, base in ((data, "c" * 40), (b"garbage" * 100, None), (b"# v2 git bundle\n-" + self.sha.encode(), None),
                          (b"x" * (bg.HEADER_MAX + 10), None)):
            with self.assertRaises(bg.Refusal):
                self.recv(bad, base=base)

    def test_idle_timeout(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        with self.assertRaises(bg.Refusal) as cm:
            bg.receive_snapshot(r, self.path("o"), True, 100, 0.1, self.sha)
        self.assertIn("idle", str(cm.exception))


class CheckoutTest(RemoteCase):
    def checkout(self, job, bundle=None, info=None, run_id="20261124T000000Z-aaaaaaaa"):
        mirror = bg.call_helper(self.cfg, ["fetch", job.repo, job.base])
        self.src = self.path("lane", "src")
        return bg.prepare_checkout(self.cfg, job, self.src, mirror, bundle, info, run_id)

    def test_base_only_checkout(self):
        head, tree = self.checkout(self.job())
        self.assertEqual(head, self.sha)
        self.assertEqual(tree, git("rev-parse", "HEAD^{tree}", cwd=self.origin))
        self.assertTrue(os.path.exists(os.path.join(self.src, "README")))

    def test_bundle_checks_out_exactly_the_tip(self):
        tip = self.commit(self.origin, "n.txt", "n\n")
        data = self.bundle(self.origin, self.sha, tip)
        bpath = self.path("b.bundle")
        info = bg.parse_bundle_header(data[:data.index(b"\n\n")], self.sha)
        head, tree = self.checkout(self.job(), bpath, info)
        self.assertEqual(head, tip)
        self.assertEqual(tree, git("rev-parse", f"{tip}^{{tree}}", cwd=self.origin))
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.src), tip)
        self.assertEqual(git("status", "--porcelain", cwd=self.src), "")
        self.assertEqual(git("for-each-ref", "refs/gate", cwd=self.src), "")  # private ref removed

    def test_previous_run_leftovers_are_cleaned_and_hooks_never_run(self):
        self.checkout(self.job())
        marker = self.path("hook-ran")
        hook = os.path.join(self.src, ".git", "hooks", "post-checkout")
        with open(hook, "w") as fh:
            fh.write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        with open(os.path.join(self.src, "leftover.txt"), "w") as fh:
            fh.write("x")
        with open(os.path.join(self.src, "README"), "w") as fh:
            fh.write("dirty")
        tip = self.commit(self.origin, "n.txt", "n\n")
        data = self.bundle(self.origin, self.sha, tip)
        with open(self.path("b.bundle"), "wb") as fh:
            fh.write(data)
        info = bg.parse_bundle_header(data[:data.index(b"\n\n")], self.sha)
        bg.prepare_checkout(self.cfg, self.job(), self.src, bg.mirror_path(self.cfg, "r"), self.path("b.bundle"), info, "20261124T000000Z-bbbbbbbb")
        self.assertFalse(os.path.exists(marker))
        self.assertFalse(os.path.exists(os.path.join(self.src, "leftover.txt")))
        self.assertEqual(git("status", "--porcelain", cwd=self.src), "")

    def test_not_a_descendant_refused(self):
        c1 = self.commit(self.origin, "n.txt", "n\n")
        git("checkout", "-q", "-b", "side", self.sha, cwd=self.origin)
        side = self.commit(self.origin, "s.txt", "s\n")
        git("checkout", "-q", "main", cwd=self.origin)
        data = self.bundle(self.origin, self.sha, side)
        head = data.index(b"\n\n")
        forged = data[:head].replace(self.sha.encode(), c1.encode()) + data[head:]
        with open(self.path("b.bundle"), "wb") as fh:
            fh.write(forged)
        info = bg.parse_bundle_header(forged[:head], c1)
        with self.assertRaises(bg.Refusal) as cm:
            self.checkout(self.job(base=c1), self.path("b.bundle"), info)
        self.assertRegex(str(cm.exception), "not a descendant|verify failed|fetch failed")

    def test_garbage_pack_refused(self):
        tip = self.commit(self.origin, "n.txt", "n\n")
        data = self.bundle(self.origin, self.sha, tip)
        cut = data.index(b"\n\n") + 2
        with open(self.path("b.bundle"), "wb") as fh:
            fh.write(data[:cut] + b"PACK" + b"\x00" * 64)
        info = bg.parse_bundle_header(data[:cut - 2], self.sha)
        with self.assertRaises(bg.Refusal):
            self.checkout(self.job(), self.path("b.bundle"), info)

    def test_unknown_base_is_a_clear_refusal(self):
        job = self.job(base="f" * 40)
        with self.assertRaises(bg.Refusal) as cm:
            bg.call_helper(self.cfg, ["fetch", "r", job.base])
        self.assertIn("unknown-sha", str(cm.exception))


class SafeDirectoryTest(RemoteCase):
    """The mirror is owned by build-fetch in production: git must be told it is safe in a way that reaches
    the local upload-pack child (a -c safe.directory does not)."""

    def test_checkout_survives_a_mirror_owned_by_someone_else(self):
        from unittest import mock
        job = self.job()
        mirror = bg.call_helper(self.cfg, ["fetch", job.repo, job.base])
        src = self.path("lane", "src")
        with mock.patch.dict(bg.GIT_ENV_EXTRA, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            head, tree = bg.prepare_checkout(self.cfg, job, src, mirror, None, None, "20261124T000000Z-aaaaaaaa")
        self.assertEqual(head, self.sha)
        self.assertEqual([n for n in os.listdir(os.path.dirname(src)) if n.startswith(".gitconfig")], [],
                         "the per-run gitconfig is removed again")

    def test_gitconfig_lists_exact_paths_and_rejects_odd_ones(self):
        p = self.path("gc")
        bg.write_safe_gitconfig(p, ["/a/b.git", "/c d/e"])
        self.assertEqual(open(p).read(), "[safe]\n\tdirectory = /a/b.git\n\tdirectory = /c d/e\n")
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        for bad in ("rel/path", '/a"b', "/a\\b", "/a\nb", "/a\rb"):
            with self.assertRaises(bg.Refusal):
                bg.write_safe_gitconfig(p, [bad])


class LinksTest(RemoteCase):
    def setUp(self):
        super().setUp()
        self.vendor = self.path("srv", "vendor")
        os.makedirs(self.vendor)
        self.src = self.path("src")
        os.makedirs(self.src)

    def apply(self, links, roots=None):
        cfg = {**self.cfg, "link_roots": roots or [self.path("srv", "vendor")],
               "repos": {"r": {**self.cfg["repos"]["r"], "links": links}}}
        bg.apply_links(cfg, "r", self.src)

    def test_link_created(self):
        self.apply({"vendor": self.vendor})
        self.assertEqual(os.readlink(os.path.join(self.src, "vendor")), self.vendor)

    def test_bad_names_refused(self):
        for name in ("a/b", ".vendor", "..", "", "a b", "../x", "/abs", "-x"):
            with self.assertRaises(bg.Refusal):
                self.apply({name: self.vendor})

    def test_target_must_be_under_allowed_root(self):
        for t in (self.path("srv", "vendorx"), "/etc", self.vendor + "/../other", "relative/vendor", self.path("srv")):
            with self.assertRaises(bg.Refusal):
                self.apply({"vendor": t})
        self.apply({"vendor": self.vendor + "/ort-1.22"})  # a child of the root is fine

    def test_never_overwrites_a_tracked_path(self):
        with open(os.path.join(self.src, "vendor"), "w") as fh:
            fh.write("tracked")
        with self.assertRaises(bg.Refusal) as cm:
            self.apply({"vendor": self.vendor})
        self.assertIn("already exists", str(cm.exception))
        with open(os.path.join(self.src, "vendor")) as fh:
            self.assertEqual(fh.read(), "tracked")


class ScriptPathTest(RemoteCase):
    def setUp(self):
        super().setUp()
        self.src = self.path("co")
        os.makedirs(os.path.join(self.src, "tools"))
        with open(os.path.join(self.src, "tools", "ok.py"), "w") as fh:
            fh.write("x")
        os.makedirs(self.path("outside"))
        with open(self.path("outside", "evil.py"), "w") as fh:
            fh.write("x")

    def test_regular_file_passes(self):
        bg.check_script_path(self.src, "tools/ok.py")

    def test_symlinked_file_refused(self):
        os.symlink(self.path("outside", "evil.py"), os.path.join(self.src, "tools", "link.py"))
        with self.assertRaises(bg.Refusal) as cm:
            bg.check_script_path(self.src, "tools/link.py")
        self.assertIn("symlink", str(cm.exception))

    def test_symlinked_dir_component_refused(self):
        os.symlink(self.path("outside"), os.path.join(self.src, "linkdir"))
        with self.assertRaises(bg.Refusal):
            bg.check_script_path(self.src, "linkdir/evil.py")

    def test_inside_symlink_also_refused_and_missing_and_dir(self):
        os.symlink("ok.py", os.path.join(self.src, "tools", "alias.py"))
        for rel in ("tools/alias.py", "tools/missing.py", "tools"):
            with self.assertRaises(bg.Refusal):
                bg.check_script_path(self.src, rel)


if __name__ == "__main__":
    unittest.main()
