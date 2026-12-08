"""Tests for stale_worktree_sweeper.py (T-1324b VPS disk-full prevention).

Safety-critical: prove the sweeper removes a worktree ONLY when every guard passes
(non-main, throwaway path, clean tree, merged HEAD) and NEVER an unmerged or dirty
one. git subprocess calls are mocked so no real worktrees are touched.

T-2616: also prove the age guard exempts only KNOWN-young worktrees, never widens
what an old/unmeasurable-age worktree is subject to (guards 3+4 still decide it).
"""
from __future__ import annotations

import getpass
import grp
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tools.stale_worktree_sweeper as sw


def _cp(rc=0, out=""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


class Classify(unittest.TestCase):
    REPO = "/home/claude/echo-prismatic"

    def _classify(self, wt, *, status_out="", status_rc=0, is_ancestor_rc=0,
                  stat_rc=0, stat_out="0", unit_references=()):
        """Drive classify with mocked git status + merge-base + stat(birth) results.

        Default stat_out="0" means "birth unmeasurable" (T-2616 fallback direction)
        so pre-existing tests that don't care about age keep their original guard
        3/4-only behavior.
        """
        def fake_run(user, args, **kw):
            if "status" in args:
                return _cp(status_rc, status_out)
            if "merge-base" in args:
                return _cp(is_ancestor_rc)
            if args[0] == "stat":
                return _cp(stat_rc, stat_out)
            return _cp(0)
        with mock.patch.object(sw, "_run", side_effect=fake_run):
            return sw.classify(
                "claude", self.REPO, wt, unit_references=unit_references
            )

    def _wt(self, path="/tmp/echo-T-1312", main=False, head="abc123"):
        return {"path": path, "head": head, "branch": "refs/heads/x", "main": main}

    def test_main_checkout_kept(self):
        ok, reason = self._classify(self._wt(main=True))
        self.assertFalse(ok)
        self.assertIn("main", reason)

    def test_non_throwaway_path_kept(self):
        ok, reason = self._classify(self._wt(path="/home/claude/echo-prismatic-wt"))
        self.assertFalse(ok)
        self.assertIn("throwaway", reason)

    def test_dirty_worktree_kept(self):
        ok, reason = self._classify(self._wt(), status_out=" M src/main.rs")
        self.assertFalse(ok)
        self.assertIn("dirty", reason)

    def test_unmerged_head_kept(self):
        # merge-base --is-ancestor returns nonzero → HEAD not in main → keep.
        ok, reason = self._classify(self._wt(), is_ancestor_rc=1)
        self.assertFalse(ok)
        self.assertIn("UNMERGED", reason)

    def test_merged_clean_throwaway_removable(self):
        ok, reason = self._classify(self._wt(), status_out="", is_ancestor_rc=0)
        self.assertTrue(ok)
        self.assertIn("merged", reason)

    def test_installed_unit_working_directory_keeps_clean_merged_worktree(self):
        ref = sw.UnitReference(
            manager="user:codex",
            unit="pantheon-inbox-consumer@codex.service",
            working_directory="/tmp/echo-T-1312",
            exec_start="/usr/bin/python3 /tmp/echo-T-1312/tools/inbox_consumer.py",
        )
        ok, reason = self._classify(self._wt(), unit_references=(ref,))
        self.assertFalse(ok)
        self.assertIn("SYSTEMD-REFERENCED", reason)
        self.assertIn("pantheon-inbox-consumer@codex.service", reason)
        self.assertIn("user:codex", reason)

    def test_no_head_kept(self):
        wt = self._wt()
        wt["head"] = None
        ok, reason = self._classify(wt)
        self.assertFalse(ok)
        self.assertIn("no HEAD", reason)

    def test_status_failure_kept(self):
        ok, reason = self._classify(self._wt(), status_rc=128)
        self.assertFalse(ok)
        self.assertIn("status failed", reason)

    # --- T-2616 age guard ---------------------------------------------------

    def test_young_worktree_exempt_even_when_clean_and_merged(self):
        birth = int(time.time() - 5 * 60)  # 5 minutes old, under default 60m
        ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertFalse(ok)
        self.assertIn("too young", reason)

    def test_old_worktree_still_removed(self):
        # Disk-safety must survive the age guard: an OLD clean+merged worktree
        # is removed exactly as before, once past the threshold.
        birth = int(time.time() - 120 * 60)  # 2 hours old, past default 60m
        ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertTrue(ok)
        self.assertIn("merged", reason)

    def test_unmeasurable_age_still_removed_and_warns(self):
        # Unknown age must fall toward the pre-T-2616 safe behavior (still
        # removed if clean+merged), never toward a new silent exemption — but
        # it must be LOUD, so a systemic stat failure doesn't quietly turn the
        # guard into a no-op that reaps fresh worktrees again.
        buf = io.StringIO()
        with redirect_stderr(buf):
            ok, reason = self._classify(self._wt(), stat_rc=1, stat_out="")
        self.assertTrue(ok)
        self.assertIn("merged", reason)
        self.assertIn("WARN", buf.getvalue())
        self.assertIn("unmeasurable", buf.getvalue())

    def test_env_derived_threshold_respected(self):
        # MIN_AGE_MIN is env-derived (PANTHEON_WORKTREE_MIN_AGE_MIN); prove
        # classify() consults the module constant, not a hardcoded default —
        # patched here rather than importlib.reload to avoid bleeding module
        # state into other tests sharing this process (`pytest tools/ -q`).
        birth = int(time.time() - 5 * 60)  # 5 minutes old
        with mock.patch.object(sw, "MIN_AGE_MIN", 2.0):
            ok, reason = self._classify(self._wt(), stat_out=str(birth))
        self.assertTrue(ok)  # 5m now exceeds the lowered 2m threshold
        self.assertIn("merged", reason)


class WorktreeAgeMinutes(unittest.TestCase):
    """T-2616: _worktree_age_minutes reads birth time of `<path>/.git`."""

    def test_computes_minutes_from_birth_epoch(self):
        birth = int(time.time() - 600)  # 10 minutes ago
        with mock.patch.object(sw, "_run", return_value=_cp(0, str(birth))) as run:
            age = sw._worktree_age_minutes("claude", "/tmp/echo-T-1312")
        self.assertIsNotNone(age)
        self.assertAlmostEqual(age, 10.0, delta=0.2)
        run.assert_called_once_with(
            "claude", ["stat", "-c", "%W", "/tmp/echo-T-1312/.git"]
        )

    def test_stat_failure_returns_none(self):
        with mock.patch.object(sw, "_run", return_value=_cp(1, "")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))

    def test_zero_birth_returns_none(self):
        # %W == 0 means the filesystem/kernel doesn't expose birth time.
        with mock.patch.object(sw, "_run", return_value=_cp(0, "0")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))

    def test_unparsable_stdout_returns_none(self):
        with mock.patch.object(sw, "_run", return_value=_cp(0, "not-a-number")):
            self.assertIsNone(sw._worktree_age_minutes("claude", "/tmp/x"))


class ListWorktrees(unittest.TestCase):
    PORCELAIN = (
        "worktree /home/claude/echo-prismatic\nHEAD aaa\nbranch refs/heads/main\n\n"
        "worktree /tmp/echo-T-1312\nHEAD bbb\nbranch refs/heads/T-1312\n\n"
    )

    def test_parses_and_marks_main(self):
        with mock.patch.object(sw, "_git", return_value=_cp(0, self.PORCELAIN)):
            trees = sw.list_worktrees("claude", "/home/claude/echo-prismatic")
        self.assertEqual(len(trees), 2)
        self.assertTrue(trees[0]["main"])
        self.assertFalse(trees[1]["main"])
        self.assertEqual(trees[1]["path"], "/tmp/echo-T-1312")
        self.assertEqual(trees[1]["head"], "bbb")

    def test_missing_repo_returns_empty(self):
        with mock.patch.object(sw, "_git", return_value=_cp(128, "")):
            self.assertEqual(sw.list_worktrees("claude", "/nope"), [])


def _g(cwd, *args, env_extra=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True, env=env).stdout


class StandaloneCloneGuards(unittest.TestCase):
    """Real git repos in a private mkdtemp tree; a local bare repo is origin."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.me = getpass.getuser()
        self.origin = self.root / "origin.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        _g(self.root, "clone", "-q", str(self.origin), str(seed))
        (seed / "a").write_text("a")
        _g(seed, "add", "a")
        _g(seed, "commit", "-qm", "a")
        _g(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        _g(seed, "checkout", "-qb", "side")
        (seed / "b").write_text("b")
        _g(seed, "add", "b")
        _g(seed, "commit", "-qm", "b")
        _g(seed, "push", "-q", "origin", "side")
        self.clones = self.root / "clones"
        self.clones.mkdir()
        for patcher in (
            mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(self.clones) + "/",)),
            mock.patch.object(sw, "MIN_AGE_MIN", 0.0),
            mock.patch.object(sw, "_process_references", return_value=(False, None)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def clone(self, name):
        path = self.clones / name
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(path))
        return path

    def verdict(self, path, **kw):
        return sw.classify_standalone(self.me, str(path), **kw)

    def assertKept(self, path, needle):
        ok, reason = self.verdict(path)
        self.assertFalse(ok, reason)
        self.assertIn(needle, reason)
        return reason

    def test_clean_pushed_clone_is_removable_candidate(self):
        ok, reason = self.verdict(self.clone("clean"))
        self.assertTrue(ok, reason)

    def test_a_unpushed_commit_on_non_head_branch_is_kept(self):
        c = self.clone("a1")
        _g(c, "checkout", "-qb", "wip")
        (c / "x").write_text("x")
        _g(c, "add", "x")
        _g(c, "commit", "-qm", "wip")
        _g(c, "checkout", "-q", "main")
        self.assertKept(c, "UNPUSHED-REFS")
        self.assertIn("refs/heads/wip", self.verdict(c)[1])

    def test_a_stash_is_kept(self):
        c = self.clone("a2")
        (c / "a").write_text("changed")
        _g(c, "stash", "push", "-q", "-m", "t6670")
        self.assertKept(c, "UNPUSHED-REFS")
        self.assertIn("refs/stash", self.verdict(c)[1])

    def test_a_local_ref_inside_origin_is_not_unpushed(self):
        c = self.clone("a3")
        _g(c, "branch", "mirror", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_b_detached_head_is_kept(self):
        c = self.clone("b")
        _g(c, "checkout", "-q", "--detach", "origin/side")
        self.assertKept(c, "HEAD-DETACHED")

    def test_c_agent_branch_is_kept_with_and_without_suffix(self):
        for name, branch in (("c1", "agent/T-1"), ("c2", "agent/T-1-fix")):
            c = self.clone(name)
            _g(c, "checkout", "-qb", branch, "origin/side")
            self.assertKept(c, "OPEN-BRANCH")
        c = self.clone("c3")  # not checked out, still an open-branch signal
        _g(c, "branch", "agent/T-77", "origin/side")
        self.assertKept(c, "OPEN-BRANCH")

    def test_c_similar_non_agent_branch_name_is_not_flagged(self):
        c = self.clone("c4")
        _g(c, "branch", "agentx/T-1", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_d_linked_worktrees_are_kept(self):
        c = self.clone("d")
        _g(c, "worktree", "add", "-q", str(self.root / "d_wt"), "-b", "feature")
        self.assertKept(c, "HAS-LINKED-WORKTREES")

    def test_e_alternates_are_kept(self):
        c = self.clone("e")
        info = c / ".git" / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "alternates").write_text(str(self.origin / "objects") + "\n")
        self.assertKept(c, "ALTERNATES")

    def test_f_linked_worktree_is_kept_whatever_the_parent(self):
        parent = self.clone("f_parent")
        wt = self.clones / "f_wt"
        _g(parent, "worktree", "add", "-q", "--detach", str(wt), "origin/side")
        self.assertTrue((wt / ".git").is_file())
        self.assertKept(wt, "LINKED-WORKTREE")

    def test_f_orphaned_linked_worktree_is_kept(self):
        orphan = self.clones / "f_orphan"
        orphan.mkdir()
        (orphan / ".git").write_text("gitdir: /gone/admin\n")
        self.assertKept(orphan, "ORPHANED-LINKED")

    def test_g_ignored_content_is_kept_and_counted(self):
        c = self.clone("g")
        (c / ".git" / "info" / "exclude").write_text("notes/\ntarget/\n")
        (c / "notes").mkdir()
        (c / "notes" / "n.md").write_text("precious")
        (c / "target").mkdir()
        (c / "target" / "o").write_text("o")
        reason = self.assertKept(c, "IGNORED-CONTENT")
        self.assertIn("2 gitignored entries", reason)

    def test_h_probe_failure_is_kept_with_probe_reason(self):
        c = self.clone("h")
        with mock.patch.object(sw, "_process_references",
                               return_value=(True, "cannot inspect /proc/1/cwd: denied")):
            ok, reason = self.verdict(c)
        self.assertFalse(ok)
        self.assertIn("PROCESS-REFERENCED", reason)
        self.assertIn("cannot inspect /proc/1/cwd: denied", reason)

    def test_dirty_tree_and_missing_origin_are_kept(self):
        c = self.clone("dirty")
        (c / "new.txt").write_text("scratch")
        self.assertKept(c, "dirty")
        n = self.clone("noorigin")
        _g(n, "remote", "remove", "origin")
        self.assertKept(n, "REMOTE-UNKNOWN")

    def test_candidate_scan_excludes_registered_and_non_git_children(self):
        root = self.root / "scan"
        (root / "clone").mkdir(parents=True); (root / "clone" / ".git").mkdir()
        (root / "registered").mkdir(); (root / "registered" / ".git").mkdir()
        (root / "plain").mkdir()
        found = sw._standalone_candidates(str(root), registered={str(root / "registered")})
        self.assertEqual(found, [str(root / "clone")])


class ProcessProbe(unittest.TestCase):
    """The probe against a fabricated proc tree (no live /proc)."""

    def setUp(self):
        self.proc = Path(tempfile.mkdtemp(prefix="t6670-proc-"))
        self.cand = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-cand-")))
        self.elsewhere = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-else-")))
        for d in (self.proc, self.cand, self.elsewhere):
            self.addCleanup(shutil.rmtree, d, True)

    def pid(self, n, *, cwd=None, fd=None, environ=b""):
        d = self.proc / str(n)
        (d / "fd").mkdir(parents=True)
        os.symlink(cwd or self.elsewhere, d / "cwd")
        os.symlink("/", d / "root")
        if fd:
            os.symlink(fd, d / "fd" / "3")
        (d / "environ").write_bytes(environ)
        return d

    def probe(self):
        return sw._process_references(str(self.cand), proc_root=str(self.proc))

    def test_unrelated_process_does_not_reference(self):
        self.pid(1)
        self.assertEqual(self.probe(), (False, None))

    def test_cwd_fd_and_cargo_target_dir_are_detected(self):
        self.pid(1, cwd=self.cand)
        self.assertIn("cwd", self.probe()[1])
        shutil.rmtree(self.proc / "1")
        self.pid(2, fd=self.cand / "file")
        self.assertIn("fd open", self.probe()[1])
        shutil.rmtree(self.proc / "2")
        self.pid(3, environ=b"A=b\0CARGO_TARGET_DIR=" + str(self.cand / "target").encode() + b"\0")
        self.assertIn("CARGO_TARGET_DIR", self.probe()[1])

    def test_unreadable_process_state_fails_closed(self):
        self.pid(1)
        real = Path.read_bytes

        def deny(self_, *a, **kw):
            if str(self_).endswith("/1/environ"):
                raise PermissionError(13, "Permission denied", str(self_))
            return real(self_, *a, **kw)
        with mock.patch.object(Path, "read_bytes", deny):
            busy, reason = self.probe()
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)

    def test_unreadable_proc_root_fails_closed(self):
        busy, reason = sw._process_references(str(self.cand), proc_root=str(self.proc / "nope"))
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)


class StandaloneReportOnly(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6670-sweep-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.me = getpass.getuser()
        self.origin = self.root / "origin.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.root / "seed"
        _g(self.root, "clone", "-q", str(self.origin), str(seed))
        (seed / "a").write_text("a")
        _g(seed, "add", "a")
        _g(seed, "commit", "-qm", "a")
        _g(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.scan = self.root / "scan"
        self.scan.mkdir()
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.scan / "clean"))
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.scan / "kept"))
        (self.scan / "kept" / "scratch").write_text("x")

    def run_sweep(self, clean):
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [(self.me, "/nonexistent-repo")]), \
             mock.patch.object(sw, "STANDALONE_ROOT", str(self.scan)), \
             mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(self.scan) + "/",)), \
             mock.patch.object(sw, "MIN_AGE_MIN", 0.0), \
             mock.patch.object(sw, "_process_references", return_value=(False, None)), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[]), \
             mock.patch.object(sw, "_git"), redirect_stdout(out):
            sw.sweep(clean=clean)
        return out.getvalue()

    def test_report_lines_and_summary_in_dry_run_and_clean(self):
        for clean in (False, True):
            text = self.run_sweep(clean)
            self.assertIn(
                f"STANDALONE {self.scan}/clean owner={self.me} verdict=removable-candidate reason=",
                text)
            self.assertIn(
                f"STANDALONE {self.scan}/kept owner={self.me} verdict=keep reason=dirty", text)
            self.assertIn("STANDALONE summary: 1 removable-candidate(s) of 2", text)
            self.assertIn("MiB (du -s)", text)

    def test_clean_never_deletes_a_standalone_candidate(self):
        text = self.run_sweep(clean=True)
        self.assertIn("verdict=removable-candidate", text)
        self.assertTrue((self.scan / "clean" / ".git").is_dir())
        self.assertTrue((self.scan / "kept" / "scratch").is_file())
        self.assertNotIn("[removed]", text)


class DuGib(unittest.TestCase):
    def test_uses_total_even_on_nonzero_rc(self):
        # du exits nonzero from an unreadable subdir but still prints the grand
        # total; the size must be USED, not discarded for rc!=0 (T-3441 sibling).
        with mock.patch.object(sw, "_run", return_value=_cp(rc=1, out="1073741824\t/tmp/wt\n")):
            self.assertAlmostEqual(sw._du_gib("claude", "/tmp/wt"), 1.0, places=3)

    def test_empty_stdout_is_zero(self):
        # A genuine failure (no total on stdout) still reports 0.0, never raises.
        with mock.patch.object(sw, "_run", return_value=_cp(rc=1, out="")):
            self.assertEqual(sw._du_gib("claude", "/tmp/wt"), 0.0)


class SweepDryRun(unittest.TestCase):
    def setUp(self):
        # T-6670: sweep() must never scan the real /tmp under test.
        empty = tempfile.mkdtemp(prefix="t6670-empty-")
        self.addCleanup(shutil.rmtree, empty, True)
        p = mock.patch.object(sw, "STANDALONE_ROOT", empty)
        p.start()
        self.addCleanup(p.stop)

    def test_sweep_under_test_never_lists_real_tmp(self):
        real = []
        orig = Path.iterdir

        def spy(self_):
            real.append(str(self_))
            return orig(self_)
        with mock.patch.object(sw, "REPOS", []), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(Path, "iterdir", spy), redirect_stdout(io.StringIO()):
            sw.sweep(clean=False)
        self.assertNotIn("/tmp", real)
        self.assertEqual(len(real), 1)

    def test_report_failure_does_not_abort_worktree_removal(self):
        wt_main = {"path": "/repo", "head": "a", "main": True}
        wt_stale = {"path": "/tmp/echo-T-1312", "head": "b", "main": False}
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [("claude", "/repo")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_stale]), \
             mock.patch.object(sw, "classify", side_effect=lambda u, r, wt, **kw: (not wt["main"], "x")), \
             mock.patch.object(sw, "_du_gib", return_value=1.0), \
             mock.patch.object(sw, "_report_standalone", side_effect=OSError("boom")), \
             mock.patch.object(sw, "_git", return_value=_cp(0, "")) as git, redirect_stdout(out):
            n = sw.sweep(clean=True)
        self.assertEqual(n, 1)
        self.assertIn("[removed] /tmp/echo-T-1312", out.getvalue())
        self.assertIn("STANDALONE report error", out.getvalue())
        self.assertTrue(any("remove" in c.args for c in git.call_args_list))

    def test_report_git_calls_disable_optional_locks(self):
        with mock.patch.object(sw, "_run", return_value=_cp(0, "")) as run:
            sw._git_out("u", "/p", "status")
        self.assertIn("--no-optional-locks", run.call_args.args[1])

    def test_dry_run_never_calls_remove(self):
        wt_main = {"path": "/home/claude/echo-prismatic", "head": "a", "main": True}
        wt_stale = {"path": "/tmp/echo-T-1312", "head": "b", "main": False}
        with mock.patch.object(sw, "REPOS", [("claude", "/home/claude/echo-prismatic")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_stale]), \
             mock.patch.object(
                 sw, "classify", side_effect=lambda u, r, wt, **kw: (not wt["main"], "x")
             ), \
             mock.patch.object(sw, "_du_gib", return_value=12.0), \
             mock.patch.object(sw, "_git") as git:
            n = sw.sweep(clean=False)
        self.assertEqual(n, 1)
        # No worktree-remove issued in dry-run.
        for call in git.call_args_list:
            self.assertNotIn("remove", call.args)

    def test_live_unit_reference_is_reported_and_never_removed(self):
        wt_main = {"path": "/repo", "head": "a", "main": True}
        wt_live = {"path": "/tmp/live-wt", "head": "b", "main": False}
        ref = sw.UnitReference(
            manager="user:codex",
            unit="pantheon-inbox-consumer@codex.service",
            working_directory="/tmp/live-wt",
            exec_start="/usr/bin/python3 /tmp/live-wt/tools/inbox_consumer.py",
        )
        out = io.StringIO()
        with mock.patch.object(sw, "REPOS", [("codex", "/repo")]), \
             mock.patch.object(sw, "systemd_unit_references", return_value=((ref,), None)), \
             mock.patch.object(sw, "list_worktrees", return_value=[wt_main, wt_live]), \
             mock.patch.object(sw, "_worktree_age_minutes", return_value=120), \
             mock.patch.object(sw, "_run", return_value=_cp(0, "")), \
             mock.patch.object(sw, "_git") as git, redirect_stdout(out):
            n = sw.sweep(clean=False)
        self.assertEqual(n, 0)
        self.assertIn("SYSTEMD-REFERENCED", out.getvalue())
        self.assertIn("pantheon-inbox-consumer@codex.service", out.getvalue())
        self.assertFalse(any("remove" in call.args for call in git.call_args_list))

    def test_systemd_scan_failure_fails_closed_before_classification(self):
        out = io.StringIO()
        with mock.patch.object(
                 sw, "systemd_unit_references",
                 return_value=((), "user:codex list-unit-files rc=1")), \
             mock.patch.object(sw, "list_worktrees") as list_worktrees, \
             redirect_stdout(out):
            n = sw.sweep(clean=True)
        self.assertEqual(n, 0)
        list_worktrees.assert_not_called()
        self.assertIn("FAIL-CLOSED", out.getvalue())
        self.assertIn("user:codex", out.getvalue())


class SystemdUnitReferences(unittest.TestCase):
    def test_installed_and_active_units_are_unioned_and_show_paths_parsed(self):
        responses = {
            ("list-unit-files",): _cp(0, "installed.service enabled\n"),
            ("list-units",): _cp(0, "active.service loaded active running x\n"),
        }

        def fake_systemctl(user, user_manager, args):
            if (args[0],) in responses:
                return responses[(args[0],)]
            self.assertEqual(args[0], "show")
            self.assertIn("installed.service", args)
            self.assertIn("active.service", args)
            return _cp(0, (
                "Id=installed.service\nNames=installed.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
                "WorkingDirectory=/tmp/live-wt\nExecStart={ path=/usr/bin/python3 ; "
                "argv[]=/usr/bin/python3 /tmp/live-wt/tool.py ; }\n\n"
                "Id=active.service\nNames=active.service\n"
                "LoadState=loaded\nActiveState=active\n"
                "WorkingDirectory=\nExecStart={ path=/tmp/other/run ; }\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(accounts=("codex",), include_system=False)
        self.assertIsNone(error)
        self.assertEqual({r.unit for r in refs}, {"installed.service", "active.service"})
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_installed_template_uses_merged_cat_and_expands_user_home(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            self.assertEqual(args[:2], ["cat", "--"])
            return _cp(0, (
                "[Service]\nWorkingDirectory=%h/worktrees/live\n"
                "ExecStart=/usr/bin/python3 %h/worktrees/live/tool.py\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertEqual(refs[0].unit, "worker@.service")
        self.assertTrue(sw._reference_for_path("/home/codex/worktrees/live", refs))

    def test_template_exec_start_continuation_preserves_worktree_path(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "[Service]\nExecStart=/usr/bin/python3 \\\n"
                "  /tmp/live-wt/tools/worker.py\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_template_dangling_continuation_fails_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "worker@.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, "[Service]\nExecStart=/usr/bin/python3 \\\n")

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("dangling continuation", error)

    def test_incomplete_show_blocks_fail_the_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\ntwo.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, "Id=one.service\nWorkingDirectory=\nExecStart=\n")

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("1/2 unit blocks", error)

    def test_duplicate_show_id_cannot_hide_a_requested_unit(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\ntwo.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            block = (
                "Id=one.service\nNames=one.service\nLoadState=loaded\n"
                "ActiveState=inactive\nWorkingDirectory=\nExecStart=\n"
            )
            return _cp(0, block + "\n" + block)

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("two.service", error)

    def test_canonicalized_alias_blocks_are_complete_via_names(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "alias.service alias\n")
            if args[0] == "list-units":
                return _cp(0, "canonical.service loaded inactive dead x\n")
            block = (
                "Id=canonical.service\nNames=canonical.service alias.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
                "WorkingDirectory=/tmp/live-wt\nExecStart=\n"
            )
            return _cp(0, block + "\n" + block)

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertEqual(len(refs), 2)
        self.assertEqual({ref.unit for ref in refs}, {"canonical.service"})

    def test_show_block_missing_a_required_property_fails_inventory(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "one.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "Id=one.service\nNames=one.service\nLoadState=loaded\n"
                "WorkingDirectory=\nExecStart=\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertEqual(refs, ())
        self.assertIn("ActiveState", error)

    def test_repeated_exec_start_entries_are_all_preserved(self):
        def fake_systemctl(user, user_manager, args):
            if args[0] == "list-unit-files":
                return _cp(0, "multi.service enabled\n")
            if args[0] == "list-units":
                return _cp(0, "")
            return _cp(0, (
                "ExecStart={ path=/usr/bin/first ; argv[]=/usr/bin/first ; }\n"
                "ExecStart={ path=/tmp/live-wt/run ; argv[]=/tmp/live-wt/run ; }\n"
                "WorkingDirectory=\nId=multi.service\nNames=multi.service\n"
                "LoadState=loaded\nActiveState=inactive\n"
            ))

        with mock.patch.object(sw, "_systemctl", side_effect=fake_systemctl):
            refs, error = sw.systemd_unit_references(
                accounts=("codex",), include_system=False
            )
        self.assertIsNone(error)
        self.assertTrue(sw._reference_for_path("/tmp/live-wt", refs))

    def test_path_boundary_does_not_match_a_sibling_prefix(self):
        ref = sw.UnitReference("user:codex", "x.service", "/tmp/wt-other", "")
        self.assertIsNone(sw._reference_for_path("/tmp/wt", (ref,)))


class HealStaleGcLog(unittest.TestCase):
    """T-1691: clear a gc-blocking stale gc.log only when fsck proves it stale."""

    def _run(self, *, gc_exists, fsck_rc, rm_rc=0, clean=True):
        calls = []
        def fake_run(user, args, **kw):
            calls.append(args)
            joined = " ".join(args)
            if "test" in args and "-f" in args:
                return mock.Mock(returncode=0 if gc_exists else 1, stdout="", stderr="")
            if "fsck" in joined:
                return mock.Mock(returncode=fsck_rc, stdout="", stderr="corrupt" if fsck_rc else "")
            if args[0] == "rm":
                return mock.Mock(returncode=rm_rc, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(sw, "_run", side_effect=fake_run):
            msg = sw.heal_stale_gc_log("recovery", "/repo", clean=clean)
        return msg, calls

    def test_no_gc_log_is_noop(self):
        msg, _ = self._run(gc_exists=False, fsck_rc=0)
        self.assertIsNone(msg)

    def test_stale_log_clean_fsck_is_cleared(self):
        msg, calls = self._run(gc_exists=True, fsck_rc=0)
        self.assertIn("cleared", msg)
        self.assertTrue(any(a[0] == "rm" for a in calls), "should rm the gc.log")

    def test_failing_fsck_leaves_log(self):
        # Real corruption must stay loud — never clear the log.
        msg, calls = self._run(gc_exists=True, fsck_rc=1)
        self.assertIn("KEPT", msg)
        self.assertFalse(any(a[0] == "rm" for a in calls), "must NOT rm on failing fsck")

    def test_dry_run_reports_but_does_not_remove(self):
        msg, calls = self._run(gc_exists=True, fsck_rc=0, clean=False)
        self.assertIn("would-clear", msg)
        self.assertFalse(any(a[0] == "rm" for a in calls))

    def test_default_main_does_not_issue_mutating_git_command(self):
        with (
            mock.patch.object(sw, "REPOS", [("recovery", "/repo")]),
            mock.patch.object(sw, "sweep") as sweep,
            mock.patch.object(sw, "heal_stale_gc_log", return_value=None) as heal,
            mock.patch.object(sw, "_git") as git_call,
        ):
            self.assertEqual(sw.main([]), 0)

        sweep.assert_called_once_with(clean=False)
        heal.assert_called_once_with("recovery", "/repo", clean=False)
        git_call.assert_not_called()

    def test_clean_gc_log_sweep_still_prunes_before_healing(self):
        events = []

        def git_call(user, repo, *args):
            events.append(("git", user, repo, args))
            return _cp()

        def heal(user, repo, *, clean):
            events.append(("heal", user, repo, clean))

        with (
            mock.patch.object(sw, "REPOS", [("recovery", "/repo")]),
            mock.patch.object(sw, "_git", side_effect=git_call),
            mock.patch.object(sw, "heal_stale_gc_log", side_effect=heal),
        ):
            sw.sweep_gc_logs(clean=True)

        self.assertEqual(events, [
            ("git", "recovery", "/repo", ("worktree", "prune")),
            ("heal", "recovery", "/repo", True),
        ])


class SquashMergedRealGit(unittest.TestCase):
    """T-4674: guard 4 against REAL git (merge-tree semantics can't be shown with mocks).
    pantheon-config squash-merges, so a merged agent/<ticket> HEAD is never an ancestor of
    main; the old ancestry-only test kept every such worktree forever."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp")
        root = Path(self._tmp.name)
        self.origin, self.repo, self.wt = root / "origin.git", root / "repo", root / "wt"
        g = lambda *a, cwd=None: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True)
        self.g = g
        g("init", "-q", "--bare", "-b", "main", str(self.origin))
        g("clone", "-q", str(self.origin), str(self.repo))
        for k, v in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            g("config", k, v, cwd=self.repo)
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n")
        g("add", ".", cwd=self.repo); g("commit", "-q", "-m", "base", cwd=self.repo)
        g("push", "-q", "origin", "main", cwd=self.repo)
        g("worktree", "add", "-q", "-b", "agent/T-1", str(self.wt), cwd=self.repo)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            g("config", k, v, cwd=self.wt)
        (self.wt / "a.txt").write_text("one\nTWO\nthree\n")
        g("commit", "-q", "-am", "edit 1", cwd=self.wt)
        (self.wt / "b.txt").write_text("new\n")
        g("add", ".", cwd=self.wt); g("commit", "-q", "-m", "edit 2", cwd=self.wt)
        self.patches = [mock.patch.object(sw, "MIN_AGE_MIN", 0.0),
                        mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(root) + "/",))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def _squash_merge(self):
        self.g("merge", "--squash", "agent/T-1", cwd=self.repo)
        self.g("commit", "-q", "-m", "squash T-1", cwd=self.repo)
        self.g("push", "-q", "origin", "main", cwd=self.repo)
        self.g("fetch", "-q", "origin", cwd=self.wt)

    def _classify(self):
        head = self.g("rev-parse", "HEAD", cwd=self.wt).stdout.strip()
        wt = {"path": str(self.wt), "head": head, "branch": "refs/heads/agent/T-1", "main": False}
        with redirect_stderr(io.StringIO()):
            return sw.classify(getpass_user(), str(self.repo), wt)

    def test_squash_merged_worktree_is_removable(self):
        self._squash_merge()
        ok, reason = self._classify()
        self.assertTrue(ok, reason)
        self.assertIn("squash", reason)

    def test_unmerged_worktree_is_kept(self):
        self.g("fetch", "-q", "origin", cwd=self.wt)
        ok, reason = self._classify()
        self.assertFalse(ok)
        self.assertIn("UNMERGED", reason)

    def test_extra_commit_after_the_squash_is_kept(self):
        self._squash_merge()
        (self.wt / "c.txt").write_text("more work\n")
        self.g("add", ".", cwd=self.wt); self.g("commit", "-q", "-m", "post-squash work", cwd=self.wt)
        ok, reason = self._classify()
        self.assertFalse(ok, "work committed after the squash must never be swept")

    def test_main_later_rewriting_the_same_lines_keeps_it(self):
        self._squash_merge()
        (self.repo / "a.txt").write_text("one\nTwo-again\nthree\n")
        self.g("commit", "-q", "-am", "later edit on main", cwd=self.repo)
        self.g("push", "-q", "origin", "main", cwd=self.repo)
        self.g("fetch", "-q", "origin", cwd=self.wt)
        ok, _ = self._classify()
        self.assertFalse(ok, "a merge-tree conflict must fail toward keeping")


class UntrackedScratchRealGit(unittest.TestCase):
    """T-4675: guard 3 against REAL git. A merged worktree holding an untracked,
    NON-ignored file (notes, a half-written new file) must be kept; one holding only
    an ignored build dir must still go. `status.showUntrackedFiles=no` is set on the
    repo so the guard can't lean on git's default: it must ask for untracked files
    itself."""

    # Reuse the squash fixture without inheriting (and re-running) its tests.
    tearDown = SquashMergedRealGit.tearDown
    _squash_merge = SquashMergedRealGit._squash_merge
    _classify = SquashMergedRealGit._classify

    def setUp(self):
        SquashMergedRealGit.setUp(self)
        (self.repo / ".git" / "info" / "exclude").write_text("target/\n")
        self.g("config", "status.showUntrackedFiles", "no", cwd=self.repo)
        self._squash_merge()

    def test_untracked_non_ignored_scratch_is_kept(self):
        (self.wt / "notes.md").write_text("half-written\n")
        ok, reason = self._classify()
        self.assertFalse(ok, "untracked scratch in a merged worktree must never be swept")
        self.assertIn("dirty", reason)

    def test_only_ignored_build_dir_is_still_removed(self):
        (self.wt / "target").mkdir()
        (self.wt / "target" / "big.rlib").write_text("x")
        ok, reason = self._classify()
        self.assertTrue(ok, reason)


class _SelfFixture:
    """T-6798: real git, a bare remote + a pantheon-config stand-in, a temp root in
    place of /tmp and a fake proc tree.  Never touches the real /tmp or /proc."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="t6798-")))
        self.addCleanup(self._rm_tree, self.root)
        self.me = getpass.getuser()
        self.uid = os.getuid()
        self.origin = self.root / "origin.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.seed = self.root / "seed"
        _g(self.root, "clone", "-q", str(self.origin), str(self.seed))
        (self.seed / "a").write_text("a")
        _g(self.seed, "add", "a")
        _g(self.seed, "commit", "-qm", "a")
        _g(self.seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        _g(self.seed, "checkout", "-qb", "side")
        (self.seed / "b").write_text("b")
        _g(self.seed, "add", "b")
        _g(self.seed, "commit", "-qm", "b")
        _g(self.seed, "push", "-q", "origin", "side")
        _g(self.seed, "checkout", "-q", "main")
        # pantheon-config stand-in: tickets/done/T-1.md on origin/main only.
        self.pcfg_origin = self.root / "pcfg.git"
        _g(self.root, "init", "-q", "--bare", "-b", "main", str(self.pcfg_origin))
        pseed = self.root / "pseed"
        _g(self.root, "clone", "-q", str(self.pcfg_origin), str(pseed))
        (pseed / "tickets" / "done").mkdir(parents=True)
        (pseed / "tickets" / "done" / "T-1.md").write_text("done")
        (pseed / "tickets" / "active").mkdir()
        (pseed / "tickets" / "active" / "T-2.md").write_text("active")
        _g(pseed, "add", ".")
        _g(pseed, "commit", "-qm", "tickets")
        _g(pseed, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.pcfg = self.root / "pcfg"
        _g(self.root, "clone", "-q", str(self.pcfg_origin), str(self.pcfg))
        self.clones = self.root / "clones"
        self.clones.mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.pid(1)
        self.real_is_network = sw._is_network_url
        for patcher in (
            mock.patch.object(sw, "THROWAWAY_PREFIXES", (str(self.clones) + "/",)),
            mock.patch.object(sw, "MIN_AGE_MIN", 0.0),
            mock.patch.object(sw, "MIN_INACTIVE_MIN", 0.0),
            mock.patch.object(sw, "_is_network_url", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _rm_tree(path):
        for dirpath, dirs, _files in os.walk(path):
            for d in dirs:
                try:
                    os.chmod(os.path.join(dirpath, d), 0o755)
                except OSError:
                    pass
        shutil.rmtree(path, True)

    def pid(self, n, *, cwd=None, uids=None, gids=None, environ=b"", comm="x"):
        d = self.proc / str(n)
        (d / "fd").mkdir(parents=True, exist_ok=True)
        os.symlink(cwd or self.root, d / "cwd")
        os.symlink("/", d / "root")
        (d / "environ").write_bytes(environ)
        u = uids or (self.uid,) * 4
        g = gids or (1000,) * 4
        (d / "comm").write_text(comm + "\n")
        (d / "status").write_text(
            "Name:\tx\nUid:\t" + "\t".join(map(str, u))
            + "\nGid:\t" + "\t".join(map(str, g)) + "\n")
        return d

    def deny(self, n, what="fd"):
        """PermissionError on <proc>/<n>/<what> (listing fd, or readlink cwd/root);
        patched, so it also works as root."""
        target = str(self.proc / str(n) / what)
        name = "readlink" if what in ("cwd", "root") else "listdir"
        real = getattr(os, name)

        def fake(p, *a, **kw):
            if str(p) == target:
                raise PermissionError(13, "Permission denied", target)
            return real(p, *a, **kw)
        patcher = mock.patch.object(os, name, fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def gid_env(self, egid=1000, res=None, groups=(1000, 2000)):
        for name, value in (("getegid", egid), ("getresgid", res or (egid,) * 3),
                            ("getgroups", list(groups))):
            patcher = mock.patch.object(os, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def clone(self, name):
        path = self.clones / name
        _g(self.root, "clone", "-q", "-b", "main", str(self.origin), str(path))
        return path

    def run_sweep(self, *, clean=False, **kw):
        buf = io.StringIO()
        args = dict(root=str(self.clones), proc_root=str(self.proc),
                    trash_root=str(self.clones), main_checkout=str(self.pcfg),
                    unit_references=())
        args.update(kw)
        with redirect_stdout(buf):
            sw.sweep_standalone_self(clean=clean, **args)
        return buf.getvalue()

    def checker(self):
        return sw._ticket_done_checker(str(self.pcfg))

    def verdict(self, path, **kw):
        args = dict(live_remote=True, proc_root=str(self.proc), only_uid=self.uid,
                    ticket_done=self.checker())
        args.update(kw)
        return sw.classify_standalone(self.me, str(path), **args)

    def assertKept(self, path, needle, **kw):
        ok, reason = self.verdict(path, **kw)
        self.assertFalse(ok, reason)
        self.assertIn(needle, reason)
        return reason

    def squash_into_main(self, name="s.txt", content="s"):
        _g(self.seed, "checkout", "-q", "main")
        (self.seed / name).write_text(content)
        _g(self.seed, "add", name)
        _g(self.seed, "commit", "-qm", "squash")
        _g(self.seed, "push", "-q", "origin", "HEAD:refs/heads/main")

    def agent_branch_with_commit(self, c, branch, name="s.txt", content="s"):
        _g(c, "checkout", "-qb", branch)
        (c / name).write_text(content)
        _g(c, "add", name)
        _g(c, "commit", "-qm", "work")
        _g(c, "checkout", "-q", "main")


class SelfLiveRemote(_SelfFixture, unittest.TestCase):
    def test_clean_pushed_clone_is_removable_and_removed(self):
        c = self.clone("clean")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)
        out = self.run_sweep(clean=True)
        self.assertFalse(c.exists())
        self.assertIn("[removed]", out)

    def test_pushed_branch_then_remote_branch_deleted_is_kept(self):
        c = self.clone("gone")
        _g(c, "checkout", "-qb", "feat")
        (c / "f").write_text("f")
        _g(c, "add", "f")
        _g(c, "commit", "-qm", "f")
        _g(c, "push", "-q", "origin", "feat")
        _g(c, "checkout", "-q", "main")
        # cached refs/remotes/origin/feat still contains it ...
        self.assertIn("origin/feat", _g(c, "branch", "-r", "--contains", "feat"))
        _g(self.origin, "update-ref", "-d", "refs/heads/feat")  # ... the live remote does not
        self.assertKept(c, "UNPUSHED-REFS")

    def test_cached_refs_say_pushed_but_live_remote_rewound_is_kept(self):
        c = self.clone("rewound")
        _g(c, "branch", "mirror", "origin/side")  # inside cached origin/side
        _g(self.origin, "update-ref", "refs/heads/side", _g(self.origin, "rev-parse", "main").strip())
        self.assertKept(c, "UNPUSHED-REFS")

    def test_a_stash_is_kept(self):
        c = self.clone("stash")
        (c / "a").write_text("changed")
        _g(c, "stash", "push", "-q", "-m", "t6798")
        self.assertKept(c, "STASH-PRESENT")

    def test_ls_remote_unreachable_is_kept(self):
        c = self.clone("unreach")
        _g(c, "remote", "set-url", "origin", str(self.root / "nonexistent.git"))
        self.assertKept(c, "LIVE-REMOTE-UNREACHABLE")

    def test_fetch_failure_is_kept(self):
        c = self.clone("fetchfail")
        real = sw._git_live

        def fake(user, path, *args, **kw):
            if args[0] == "fetch":
                return subprocess.CompletedProcess([], 1, "", "boom")
            return real(user, path, *args, **kw)
        with mock.patch.object(sw, "_git_live", fake):
            self.assertKept(c, "LIVE-REMOTE-UNREACHABLE")

    def test_remote_moving_between_ls_remote_and_fetch_is_a_mismatch(self):
        c = self.clone("moving")
        real = sw._git_live

        def fake(user, path, *args, **kw):
            if args[0] == "fetch":
                (self.seed / "m").write_text("m")
                _g(self.seed, "add", "m")
                _g(self.seed, "commit", "-qm", "m")
                _g(self.seed, "push", "-q", "origin", "HEAD:refs/heads/main")
            return real(user, path, *args, **kw)
        with mock.patch.object(sw, "_git_live", fake):
            self.assertKept(c, "FETCH-MISMATCH")

    def test_non_agent_unpushed_branch_is_kept_even_if_ticket_done(self):
        c = self.clone("unpushed")
        self.agent_branch_with_commit(c, "wip", "w", "w")
        self.assertKept(c, "UNPUSHED-REFS")

    def test_non_agent_branch_content_in_main_is_not_squash_relaxed(self):
        c = self.clone("nosq")
        self.agent_branch_with_commit(c, "wip")
        self.squash_into_main()
        self.assertKept(c, "UNPUSHED-REFS")


class SelfAgentBranches(_SelfFixture, unittest.TestCase):
    def test_squash_merged_done_ticket_is_removable(self):
        c = self.clone("sq")
        self.agent_branch_with_commit(c, "agent/T-1")
        self.squash_into_main()
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)
        self.run_sweep(clean=True)
        self.assertFalse(c.exists())

    def test_squash_merged_but_ticket_not_done_is_kept(self):
        c = self.clone("sq2")
        self.agent_branch_with_commit(c, "agent/T-2")
        self.squash_into_main()
        self.assertKept(c, "OPEN-BRANCH")

    def test_done_ticket_but_content_not_in_main_is_kept(self):
        c = self.clone("sq3")
        self.agent_branch_with_commit(c, "agent/T-1")
        self.assertKept(c, "UNPUSHED-REFS")

    def test_done_ticket_extra_work_after_squash_is_kept(self):
        c = self.clone("sq4")
        self.agent_branch_with_commit(c, "agent/T-1")
        self.squash_into_main()
        _g(c, "checkout", "-q", "agent/T-1")
        (c / "extra").write_text("e")
        _g(c, "add", "extra")
        _g(c, "commit", "-qm", "post-squash")
        _g(c, "checkout", "-q", "main")
        self.assertKept(c, "UNPUSHED-REFS")

    def test_done_ticket_branch_live_on_remote_is_removable(self):
        c = self.clone("live")
        _g(c, "branch", "agent/T-1-fix", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_ticket_check_fetch_failure_is_kept(self):
        c = self.clone("tk")
        _g(c, "branch", "agent/T-1", "origin/side")
        _g(self.pcfg, "remote", "set-url", "origin", str(self.root / "nonexistent.git"))
        reason = self.assertKept(c, "OPEN-BRANCH")
        self.assertIn("unknown", reason)

    def test_ticket_fetch_is_limited_to_main(self):
        calls = []
        real = subprocess.run

        def spy(cmd, *a, **kw):
            calls.append(list(cmd))
            return real(cmd, *a, **kw)
        with mock.patch.object(sw.subprocess, "run", spy):
            self.assertTrue(self.checker()("T-1"))
        fetches = [c for c in calls if "fetch" in c]
        self.assertEqual(len(fetches), 1)
        self.assertEqual(fetches[0][-4:], ["fetch", "--quiet", "origin", "main"])
        self.assertEqual(fetches[0][-1], "main")
        self.assertEqual(fetches[0][-2], "origin")

    def test_checker_distinguishes_done_not_done(self):
        chk = self.checker()
        self.assertIs(chk("T-1"), True)
        self.assertIs(chk("T-2"), False)
        self.assertIs(chk("T-999"), False)


class SelfIgnoredAllowlist(_SelfFixture, unittest.TestCase):
    def exclude(self, c, text):
        (c / ".git" / "info" / "exclude").write_text(text)

    def test_target_only_is_removable(self):
        c = self.clone("t1")
        self.exclude(c, "target/\nnotes.txt\n")
        (c / "target").mkdir()
        (c / "target" / "o.rlib").write_text("o")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_target_plus_ignored_notes_is_kept_naming_the_entry(self):
        c = self.clone("t2")
        self.exclude(c, "target/\nnotes.txt\n")
        (c / "target").mkdir()
        (c / "target" / "o.rlib").write_text("o")
        (c / "notes.txt").write_text("precious")
        reason = self.assertKept(c, "IGNORED-CONTENT")
        self.assertIn("notes.txt", reason)

    def test_nested_pycache_counts_as_cache(self):
        c = self.clone("t3")
        (c / "pkg").mkdir()
        (c / "pkg" / "m.py").write_text("x")
        _g(c, "add", "pkg")
        _g(c, "commit", "-qm", "pkg")
        _g(c, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.exclude(c, "__pycache__/\n")
        (c / "pkg" / "__pycache__").mkdir()
        (c / "pkg" / "__pycache__" / "m.pyc").write_text("x")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_every_allowlisted_cache_name_is_accepted_and_others_not(self):
        lines = [f"!! {n}/" for n in ("target", "node_modules", "__pycache__", ".pytest_cache",
                                      ".mypy_cache", ".ruff_cache", "build", "dist", ".venv")]
        lines += ["!! a/b/target/", "!! x/__pycache__/"]
        self.assertEqual(sw._ignored_non_cache(lines), [])
        self.assertEqual(sw._ignored_non_cache(["!! .env", "!! scratch/", "!! targets/"]),
                         [".env", "scratch/", "targets/"])

    def test_non_self_mode_keeps_strict_ignored_guard(self):
        c = self.clone("t5")
        self.exclude(c, "target/\n")
        (c / "target").mkdir()
        (c / "target" / "o").write_text("o")
        with mock.patch.object(sw, "_process_references", return_value=(False, None)):
            ok, reason = sw.classify_standalone(self.me, str(c))  # non-self: cached refs
        self.assertFalse(ok)
        self.assertIn("IGNORED-CONTENT (1 gitignored entry)", reason)


class SelfProcessProbe(_SelfFixture, unittest.TestCase):
    def test_same_uid_cwd_in_clone_is_kept(self):
        c = self.clone("p1")
        self.pid(2, cwd=c)
        self.assertKept(c, "PROCESS-REFERENCED")

    def test_foreign_uid_process_is_skipped_by_uid_in_self_mode(self):
        c = self.clone("p2")
        d = self.pid(2, cwd=c, uids=(99999,) * 4)  # the documented blind spot
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)
        # non-self probe still sees (and keeps) it
        busy, _ = sw._process_references(str(c), proc_root=str(self.proc))
        self.assertTrue(busy)

    def test_foreign_uid_unreadable_is_skipped_in_self_mode_only(self):
        c = self.clone("p3")
        self.pid(2, uids=(99999,) * 4)
        self.deny(2)
        self.assertEqual(sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid),
                         (False, None))
        busy, reason = sw._process_references(str(c), proc_root=str(self.proc))
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)

    def test_same_uid_permission_denied_with_our_gid_is_nondumpable_skipped_and_counted(self):
        c = self.clone("p4")
        self.pid(2)
        self.deny(2)
        self.gid_env()
        stats = {}
        self.assertEqual(sw._process_references(str(c), proc_root=str(self.proc),
                                                only_uid=self.uid, stats=stats), (False, None))
        self.assertEqual(stats["nondumpable"], 1)
        # non-self mode is unchanged: the same process fails closed
        busy, _ = sw._process_references(str(c), proc_root=str(self.proc))
        self.assertTrue(busy)
        out = self.run_sweep(clean=False)
        self.assertIn("skipped 1 non-dumpable same-uid processes", out)

    def test_same_uid_other_error_still_fails_closed(self):
        c = self.clone("p4b")
        d = self.pid(2)
        (d / "environ").unlink()
        (d / "environ").mkdir()  # IsADirectoryError: an OSError that is not PermissionError
        busy, reason = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid)
        self.assertTrue(busy)
        self.assertIn("cannot inspect", reason)

    def test_status_oserror_fails_closed(self):
        c = self.clone("p4c")
        d = self.pid(2)
        (d / "status").unlink()
        (d / "status").mkdir()
        busy, reason = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid)
        self.assertTrue(busy)
        self.assertIn("status", reason)

    def test_mixed_uid_fields_fail_closed_even_when_cwd_is_elsewhere(self):
        c = self.clone("p5")
        self.pid(2, cwd=self.root, uids=(99999, self.uid, self.uid, self.uid))
        reason = self.assertKept(c, "PROCESS-REFERENCED")
        self.assertIn("mixed Uid", reason)

    def test_malformed_or_missing_uid_line_fails_closed(self):
        c = self.clone("p6")
        d = self.pid(2)
        (d / "status").write_text("Name:\tx\nUid:\tnope\n")
        busy, reason = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid)
        self.assertTrue(busy)
        self.assertIn("status", reason)
        (d / "status").write_text("Name:\tx\n")
        busy, _ = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid)
        self.assertTrue(busy)

    def test_pid_without_status_is_a_vanished_process(self):
        c = self.clone("p7")
        d = self.pid(2)
        (d / "status").unlink()
        self.assertEqual(sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid),
                         (False, None))


class SelfSweepModes(_SelfFixture, unittest.TestCase):
    def test_owner_mismatch_is_report_only_even_with_clean(self):
        c = self.clone("om")
        with mock.patch.object(sw, "_owner_name", return_value=("someone-else", None)):
            out = self.run_sweep(clean=True)
        self.assertTrue(c.exists())
        self.assertIn("OWNER-MISMATCH", out)
        self.assertNotIn("[removed]", out)

    def test_dry_run_never_removes_and_reports_size(self):
        c = self.clone("dry")
        out = self.run_sweep(clean=False)
        self.assertTrue(c.exists())
        self.assertIn("verdict=removable-candidate", out)
        self.assertRegex(out, r"STANDALONE \S+ owner=\S+ verdict=\S+ size=\d")
        self.assertNotIn("[removed]", out)

    def test_report_only_does_not_create_or_empty_trash(self):
        c = self.clone("ro")
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        self.run_sweep(clean=False)
        self.assertFalse(trash.exists())
        trash.mkdir(mode=0o700)
        left = trash / "old-clone"
        left.mkdir()
        (left / "f").write_text("x")
        self.run_sweep(clean=False)
        self.assertTrue((left / "f").exists())
        self.assertTrue(c.exists())

    def test_clean_run_empties_leftover_trash(self):
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir(mode=0o700)
        (trash / "old-clone").mkdir()
        (trash / "old-clone" / "f").write_text("x")
        (trash / "link").symlink_to(self.root)
        self.run_sweep(clean=True)
        self.assertEqual(os.listdir(trash), [])
        self.assertTrue(self.root.exists())  # the symlink target was never followed

    def test_removal_goes_through_trash_rename_then_rm(self):
        c = self.clone("tr")
        order = []
        real_rename, real_rmtree = os.rename, shutil.rmtree

        def rn(a, b):
            order.append(("rename", a, b))
            return real_rename(a, b)

        def rm(p, *a, **kw):
            order.append(("rmtree", p))
            self.assertFalse(c.exists(), "rmtree must run after the clone left its path")
            return real_rmtree(p, *a, **kw)
        with mock.patch.object(sw.os, "rename", rn), mock.patch.object(sw.shutil, "rmtree", rm):
            self.run_sweep(clean=True)
        self.assertEqual([o[0] for o in order], ["rename", "rmtree"])
        self.assertEqual(order[0][1], str(c))
        trash = str(self.clones / f".pantheon-sweeper-trash-{self.uid}")
        self.assertTrue(order[0][2].startswith(trash + "/tr-"))
        self.assertEqual(order[1][1], order[0][2])
        self.assertEqual(os.listdir(trash), [])
        self.assertEqual(oct(os.stat(trash).st_mode & 0o777), "0o700")

    def test_symlink_trash_dir_is_refused(self):
        c = self.clone("sl")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep").write_text("k")
        os.symlink(elsewhere, self.clones / f".pantheon-sweeper-trash-{self.uid}")
        out = self.run_sweep(clean=True)
        self.assertIn("TRASH-REFUSED", out)
        self.assertTrue(c.exists())
        self.assertTrue((elsewhere / "keep").exists())

    def test_wrong_mode_or_foreign_owner_trash_is_refused(self):
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir()
        trash.chmod(0o755)
        with self.assertRaises(sw.TrashRefused):
            sw._ensure_trash(str(trash), self.uid, create=True)
        trash.chmod(0o700)
        with self.assertRaises(sw.TrashRefused):
            sw._ensure_trash(str(trash), self.uid + 1, create=True)
        sw._ensure_trash(str(trash), self.uid, create=True)

    def test_rm_failure_leaves_only_the_trash_entry(self):
        c = self.clone("rmf")
        real = shutil.rmtree

        def partial(p, *a, **kw):
            real(os.path.join(p, ".git", "objects"), True)
            raise OSError("disk says no")
        with mock.patch.object(sw.shutil, "rmtree", partial):
            out = self.run_sweep(clean=True)
        self.assertFalse(c.exists(), "no half clone may remain at the original path")
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        self.assertEqual(len(os.listdir(trash)), 1)
        self.assertIn("RM-FAILED", out)
        self.run_sweep(clean=True)  # next run empties the leftover
        self.assertEqual(os.listdir(trash), [])

    def test_rename_failure_keeps_the_clone(self):
        import errno
        c = self.clone("exdev")
        with mock.patch.object(sw.os, "rename", side_effect=OSError(errno.EXDEV, "cross-device")):
            out = self.run_sweep(clean=True)
        self.assertTrue((c / ".git").is_dir())
        self.assertIn("RENAME-FAILED", out)

    def test_reclassified_before_acting(self):
        c = self.clone("re")
        calls = []
        real = sw._process_references

        def probe(path, proc_root="/proc", only_uid=None, stats=None):
            calls.append(path)
            # classification = local pass, network, local pass (2 probes); the third
            # probe is the pre-rename recheck
            if len(calls) <= 2:
                return (False, None)
            return (True, "process 9 cwd references path")
        with mock.patch.object(sw, "_process_references", probe):
            out = self.run_sweep(clean=True)
        self.assertTrue(c.exists())
        self.assertEqual(len(calls), 3)
        self.assertIn("RECHECK-KEEP", out)

    def test_owned_by_gate_blocks_removal(self):
        c = self.clone("mine")
        with mock.patch.object(sw, "_owned_by", return_value=False):
            out = self.run_sweep(clean=True)
        self.assertTrue(c.exists())
        self.assertNotIn("[removed]", out)

    def test_kept_clones_print_no_size(self):
        c = self.clone("sz")
        _g(c, "stash", "list")
        (c / "x").write_text("x")  # dirty -> keep
        out = self.run_sweep(clean=False)
        self.assertRegex(out, r"verdict=keep size=- reason=dirty")

    def test_fix_perms_and_rmtree_refuse_paths_outside_the_trash(self):
        if os.geteuid() == 0:
            self.skipTest("privileged")
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir(mode=0o700)
        outside = self.root / "outside2"
        (outside / "sub").mkdir(parents=True)
        (outside / "sub" / "f").write_text("x")
        outside.chmod(0o555)
        self.addCleanup(outside.chmod, 0o755)
        sw._fix_perms(str(outside), str(trash))
        self.assertEqual(oct(outside.stat().st_mode & 0o777), "0o555")
        with self.assertRaises(OSError):
            sw._rmtree_in_trash(str(outside), str(trash))
        self.assertTrue((outside / "sub" / "f").exists())
        self.assertEqual(sw._empty_trash(str(trash)), [])

    def test_symlink_in_trashed_tree_is_never_followed_by_perm_fix(self):
        if os.geteuid() == 0:
            self.skipTest("privileged")
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir(mode=0o700)
        outside = self.root / "outside3"
        outside.mkdir()
        (outside / "keep").write_text("k")
        outside.chmod(0o555)
        self.addCleanup(outside.chmod, 0o755)
        entry = trash / "x-1"
        (entry / "ro").mkdir(parents=True)
        (entry / "ro" / "f").write_text("x")
        os.symlink(outside, entry / "ro" / "link")
        (entry / "ro").chmod(0o555)  # forces the perm-fix retry
        self.assertEqual(sw._empty_trash(str(trash)), [])
        self.assertEqual(oct(outside.stat().st_mode & 0o777), "0o555")
        self.assertTrue((outside / "keep").exists())

    def test_readonly_dirs_inside_the_clone_are_removed(self):
        if os.geteuid() == 0:
            self.skipTest("privileged")
        c = self.clone("ro2")
        (c / ".git" / "info" / "exclude").write_text("target/\n")
        ro = c / "target" / "ro"  # like Go module dirs: listable, not writable
        ro.mkdir(parents=True)
        (ro / "f").write_text("x")
        ro.chmod(0o555)
        out = self.run_sweep(clean=True)
        self.assertFalse(c.exists(), out)
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        self.assertEqual(os.listdir(trash), [])

    def test_unreadable_dirs_in_trash_are_emptied(self):
        if os.geteuid() == 0:
            self.skipTest("privileged")
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir(mode=0o700)
        deep = trash / "x-1" / "a" / "b"
        deep.mkdir(parents=True)
        (deep / "f").write_text("x")
        deep.chmod(0)
        (trash / "x-1" / "a").chmod(0o555)
        sw._empty_trash(str(trash))
        self.assertEqual(os.listdir(trash), [])

    def test_perm_fix_never_touches_paths_outside_the_trash(self):
        if os.geteuid() == 0:
            self.skipTest("privileged")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "f").write_text("x")
        outside.chmod(0o555)
        self.addCleanup(outside.chmod, 0o755)
        trash = self.clones / f".pantheon-sweeper-trash-{self.uid}"
        trash.mkdir(mode=0o700)
        (trash / "e").symlink_to(outside)
        sw._empty_trash(str(trash))
        self.assertEqual(os.listdir(trash), [])
        self.assertEqual(oct(outside.stat().st_mode & 0o777), "0o555")
        self.assertTrue((outside / "f").exists())

    def test_main_standalone_self_wiring(self):
        with mock.patch.object(sw, "sweep_standalone_self") as s, \
                mock.patch.object(sw, "sweep") as sweep, \
                mock.patch.object(sw, "sweep_gc_logs") as gc:
            self.assertEqual(sw.main(["--standalone-self", "--clean"]), 0)
        s.assert_called_once_with(clean=True)
        sweep.assert_not_called()
        gc.assert_not_called()
        with mock.patch.object(sw, "sweep_standalone_self") as s:
            sw.main(["--standalone-self"])
        s.assert_called_once_with(clean=False)

    def test_inventory_error_keeps_everything(self):
        c = self.clone("inv")
        with mock.patch.object(sw, "systemd_unit_references", return_value=((), "boom")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                sw.sweep_standalone_self(
                    clean=True, root=str(self.clones), proc_root=str(self.proc),
                    trash_root=str(self.clones), main_checkout=str(self.pcfg))
        self.assertTrue(c.exists())
        self.assertIn("FAIL-CLOSED", buf.getvalue())


class SelfAllRefs(_SelfFixture, unittest.TestCase):
    def test_lightweight_tag_on_unpushed_commit_is_kept(self):
        c = self.clone("tag")
        self.agent_branch_with_commit(c, "tmpb", "t", "t")
        _g(c, "tag", "keepme", "tmpb")
        _g(c, "branch", "-D", "tmpb")
        self.assertKept(c, "UNPUSHED-REFS")

    def test_tag_on_pushed_commit_is_fine(self):
        c = self.clone("tag2")
        _g(c, "tag", "ok", "origin/side")
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_backup_ref_is_kept(self):
        c = self.clone("bk")
        _g(c, "update-ref", "refs/backup/x", "origin/side")
        self.assertKept(c, "UNKNOWN-REF-NAMESPACE")

    def test_notes_ref_is_kept(self):
        c = self.clone("nt")
        _g(c, "notes", "add", "-m", "n", "HEAD")
        self.assertKept(c, "UNKNOWN-REF-NAMESPACE")

    def test_other_remote_tracking_ref_is_kept(self):
        c = self.clone("fk")
        _g(c, "update-ref", "refs/remotes/fork/x", "origin/side")
        self.assertKept(c, "UNKNOWN-REF-NAMESPACE")


class SelfLocalGuards(_SelfFixture, unittest.TestCase):
    def test_gitmodules_file_alone_is_kept(self):
        c = self.clone("sm1")
        (c / ".gitmodules").write_text("[submodule \"x\"]\n\tpath = x\n\turl = ssh://h/x\n")
        _g(c, "add", ".gitmodules")
        _g(c, "commit", "-qm", "gm")
        _g(c, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertFalse((c / ".git" / "modules").exists())
        self.assertKept(c, "SUBMODULES")

    def test_git_modules_dir_alone_is_kept(self):
        c = self.clone("sm2")
        (c / ".git" / "modules" / "x").mkdir(parents=True)
        self.assertFalse((c / ".gitmodules").exists())
        self.assertKept(c, "SUBMODULES")

    def test_empty_git_modules_dir_is_not_a_submodule(self):
        c = self.clone("sm3")
        (c / ".git" / "modules").mkdir()
        ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)

    def test_unreadable_git_modules_is_kept(self):
        c = self.clone("sm4")
        (c / ".git" / "modules").mkdir()
        real = os.listdir

        def fake(p=".", *a, **kw):
            if str(p).endswith(".git/modules"):
                raise PermissionError(13, "denied", str(p))
            return real(p, *a, **kw)
        with mock.patch.object(os, "listdir", fake):
            self.assertKept(c, "SUBMODULES")

    def test_local_path_origin_is_kept_with_the_real_predicate(self):
        c = self.clone("lo")
        with mock.patch.object(sw, "_is_network_url", self.real_is_network):
            self.assertKept(c, "ORIGIN-LOCAL")
            _g(c, "remote", "set-url", "origin", str(c))
            self.assertKept(c, "ORIGIN-LOCAL")
            _g(c, "remote", "set-url", "origin", "file://" + str(self.origin))
            self.assertKept(c, "ORIGIN-LOCAL")

    def test_network_url_predicate(self):
        f = self.real_is_network
        for ok in ("ssh://git@h/o/r", "https://h/o/r.git", "http://h/r", "git://h/r",
                   "git@github.com:o/r.git", "github.com:Owner/repo.git"):
            self.assertTrue(f(ok), ok)
        for bad in ("/tmp/x", "../x", "./a:b", "/x:y", "~/x:y", "file:///x", "ftp://h/r",
                    "relative/path", "", "C:\\x", "a:b", "host: with space"):
            self.assertFalse(f(bad), bad)

    def test_skip_worktree_and_assume_unchanged_are_kept(self):
        c = self.clone("sw1")
        _g(c, "update-index", "--skip-worktree", "a")
        (c / "a").write_text("hidden local edit")  # status cannot see it
        self.assertKept(c, "SKIP-WORKTREE-OR-ASSUME-UNCHANGED")
        c2 = self.clone("sw2")
        _g(c2, "update-index", "--assume-unchanged", "a")
        (c2 / "a").write_text("hidden local edit")
        self.assertKept(c2, "SKIP-WORKTREE-OR-ASSUME-UNCHANGED")

    def test_linked_worktree_is_not_a_candidate_and_skips_the_probe(self):
        par = self.clone("par")
        wt = self.clones / "wt"
        _g(par, "worktree", "add", "-q", "--detach", str(wt), "origin/side")
        self.assertNotIn(str(wt), sw._standalone_candidates(str(self.clones), skip_linked=True))
        self.assertIn(str(wt), sw._standalone_candidates(str(self.clones)))
        with mock.patch.object(sw, "_process_references",
                               side_effect=AssertionError("probe ran before guard (f)")):
            self.assertKept(wt, "LINKED-WORKTREE")
        out = self.run_sweep(clean=False)
        self.assertNotIn(f"STANDALONE {wt} ", out)

    def test_orphaned_linked_worktree_stays_a_reported_candidate(self):
        orphan = self.clones / "orph"
        orphan.mkdir()
        (orphan / ".git").write_text("gitdir: /gone/admin\n")
        self.assertIn(str(orphan), sw._standalone_candidates(str(self.clones), skip_linked=True))
        self.assertKept(orphan, "ORPHANED-LINKED")

    def test_mount_inside_is_kept(self):
        c = self.clone("mnt")
        (c / ".git" / "info" / "exclude").write_text("target/\n")
        (c / "target" / "sub").mkdir(parents=True)
        real = os.lstat

        def fake(p, *a, **kw):
            r = real(p, *a, **kw)
            if str(p).endswith("target/sub"):
                lst = list(r)
                lst[2] = r.st_dev + 1
                return os.stat_result(tuple(lst))
            return r
        with mock.patch.object(sw.os, "lstat", fake):
            reason = self.assertKept(c, "MOUNT-INSIDE")
        self.assertFalse(reason.startswith("CHANGED"), reason)

    def test_repo_or_env_inside_cache_dir_is_kept(self):
        c = self.clone("envrepo")
        (c / ".git" / "info" / "exclude").write_text("target/\n")
        (c / "target" / "vendor" / ".git").mkdir(parents=True)
        reason = self.assertKept(c, "CACHE-HOLDS-REPO-OR-ENV")
        self.assertFalse(reason.startswith("CHANGED"), reason)
        c2 = self.clone("envfile")
        (c2 / ".git" / "info" / "exclude").write_text("target/\n")
        (c2 / "target").mkdir()
        (c2 / "target" / ".env.local").write_text("SECRET=1")
        self.assertKept(c2, "CACHE-HOLDS-REPO-OR-ENV")


class SelfNetworkStepRecheck(_SelfFixture, unittest.TestCase):
    def _patched_fetch(self, action):
        real = sw._git_live

        def fake(user, path, *args, **kw):
            if args[0] == "fetch":
                action(path)
            return real(user, path, *args, **kw)
        return mock.patch.object(sw, "_git_live", fake)

    def test_file_written_during_fetch_is_kept(self):
        c = self.clone("race1")
        with self._patched_fetch(lambda p: Path(p, "late.txt").write_text("new work")):
            reason = self.assertKept(c, "CHANGED-DURING-NETWORK-STEP")
        self.assertIn("dirty", reason)

    def test_ref_created_during_fetch_is_kept(self):
        c = self.clone("race2")
        with self._patched_fetch(lambda p: _g(p, "tag", "late", "origin/side")):
            self.assertKept(c, "CHANGED-DURING-NETWORK-STEP")

    def test_process_appearing_during_fetch_is_kept(self):
        c = self.clone("race3")
        with self._patched_fetch(lambda p: self.pid(7, cwd=c)):
            self.assertKept(c, "PROCESS-REFERENCED")

    def test_candidate_fetch_does_not_write_fetch_head(self):
        c = self.clone("fh")
        seen = []
        real = sw._git_live

        def spy(user, path, *args, **kw):
            seen.append(args)
            return real(user, path, *args, **kw)
        with mock.patch.object(sw, "_git_live", spy):
            ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)
        fetch = [a for a in seen if a[0] == "fetch"][0]
        self.assertIn("--no-write-fetch-head", fetch)
        self.assertFalse((c / ".git" / "FETCH_HEAD").exists())


class SelfInactivityFloor(_SelfFixture, unittest.TestCase):
    def age_all(self, c, secs=7 * 86400):
        old = time.time() - secs
        for dirpath, dirs, files in os.walk(c):
            for n in files + dirs:
                os.utime(os.path.join(dirpath, n), (old, old), follow_symlinks=False)
        os.utime(c, (old, old))

    def test_fresh_clone_is_kept_and_aged_clone_passes(self):
        c = self.clone("idle")
        with mock.patch.object(sw, "MIN_INACTIVE_MIN", 24 * 60.0):
            self.assertKept(c, "RECENTLY-ACTIVE")
            self.age_all(c)
            ok, reason = self.verdict(c)
            self.assertTrue(ok, reason)

    def test_each_input_resets_the_floor_and_fetch_artifacts_do_not(self):
        c = self.clone("idle2")
        git = c / ".git"
        with mock.patch.object(sw, "MIN_INACTIVE_MIN", 24 * 60.0):
            for target in (git / "index", git / "HEAD", git / "logs" / "HEAD",
                           git / "refs" / "heads" / "main", c):
                self.age_all(c)
                os.utime(target, None)
                self.assertKept(c, "RECENTLY-ACTIVE")
            self.age_all(c)
            (git / "FETCH_HEAD").write_text("x")  # excluded input (touches .git's own mtime)
            os.utime(git / "refs" / "remotes" / "origin", None)  # excluded input
            os.utime(git / "objects", None)  # excluded input
            ok, reason = self.verdict(c)
            self.assertTrue(ok, reason)

    def test_new_file_under_an_existing_cache_subdir_resets_the_floor(self):
        c = self.clone("idle3")
        (c / ".git" / "info" / "exclude").write_text("target/\n")
        (c / "target" / "debug").mkdir(parents=True)
        (c / "target" / "debug" / "old.o").write_text("o")
        with mock.patch.object(sw, "MIN_INACTIVE_MIN", 24 * 60.0):
            self.age_all(c)
            ok, reason = self.verdict(c)
            self.assertTrue(ok, reason)
            (c / "target" / "debug" / "new.o").write_text("build output")  # a build step ran
            reason = self.assertKept(c, "RECENTLY-ACTIVE")

    def test_our_own_fetch_does_not_move_the_floor(self):
        c = self.clone("idle4")
        with mock.patch.object(sw, "MIN_INACTIVE_MIN", 24 * 60.0):
            self.age_all(c)
            _g(self.seed, "checkout", "-q", "main")
            (self.seed / "n").write_text("n")
            _g(self.seed, "add", "n")
            _g(self.seed, "commit", "-qm", "n")
            _g(self.seed, "push", "-q", "origin", "HEAD:refs/heads/main")  # fetch will bring objects
            ok, reason = self.verdict(c)
            self.assertTrue(ok, reason)
            newest = sw._newest_activity(str(c))
            self.assertLess(newest, time.time() - 6 * 86400)


class SelfRealProc(_SelfFixture, unittest.TestCase):
    """B1: the probe against the REAL /proc with a tempdir clone, scoped to our own
    pids so host processes (sudo, ssh-agent, other seats) cannot make it flaky."""

    def real(self, c, pids):
        return self.verdict(c, proc_root="/proc", _probe_pids=pids)

    def test_clean_clone_is_removable_candidate_on_the_real_proc(self):
        c = self.clone("real1")
        ok, reason = self.real(c, [os.getpid()])
        self.assertTrue(ok, reason)

    def test_live_child_in_the_clone_keeps_it(self):
        c = self.clone("real2")
        child = subprocess.Popen(["sleep", "60"], cwd=c)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        ok, reason = self.real(c, [child.pid, os.getpid()])
        self.assertFalse(ok)
        self.assertIn("PROCESS-REFERENCED", reason)

    def test_pid_filter_restricts_the_scan(self):
        c = self.clone("filt")
        self.pid(2, cwd=c)
        self.assertTrue(sw._process_references(str(c), proc_root=str(self.proc))[0])
        self.assertEqual(sw._process_references(str(c), proc_root=str(self.proc), _pids=[1]),
                         (False, None))
        self.assertTrue(sw._process_references(str(c), proc_root=str(self.proc), _pids=[1, 2])[0])

    def test_production_never_passes_the_pid_filter(self):
        self.clone("prod")
        seen = []
        real = sw._process_references

        def spy(*args, **kw):
            seen.append(kw)
            return real(*args, **kw)
        with mock.patch.object(sw, "_process_references", spy):
            self.run_sweep(clean=True)
        self.assertTrue(seen)
        self.assertTrue(all("_pids" not in kw for kw in seen), seen)
        import inspect
        self.assertIsNone(inspect.signature(sw._process_references).parameters["_pids"].default)


sw_orig_helpers = sw.SETGID_SYSTEM_HELPERS


class SelfSetgidHelper(_SelfFixture, unittest.TestCase):
    """The narrow ssh-agent exemption: every condition flipping fails closed."""

    S_OFF = 7  # real/effective gid = saved + S_OFF: a gid we "are", saved differs

    def setUp(self):
        super().setUp()
        self.binary = self.root / "ssh-agent-bin"
        self.binary.write_text("#!/bin/sh\n")
        self.binary.chmod(0o2755)
        self.saved = self.binary.stat().st_gid
        self.ours = self.saved + self.S_OFF
        self.gid_env(egid=self.ours, groups=(self.ours, 2000))
        p = mock.patch.object(sw, "SETGID_SYSTEM_HELPERS",
                              frozenset({("ssh-agent", str(self.binary))}))
        p.start()
        self.addCleanup(p.stop)

    def agent(self, n=2, *, comm="ssh-agent", uids=None, gids=None, argv0="/usr/bin/ssh-agent",
              cwd=None):
        if (self.proc / str(n)).exists():
            shutil.rmtree(self.proc / str(n))
        d = self.pid(n, comm=comm, uids=uids, cwd=cwd,
                     gids=gids or (self.ours, self.ours, self.saved, self.ours))
        (d / "cmdline").write_bytes(argv0.encode() + b"\0-D\0-a\0/tmp/sock\0")
        self.deny(n)
        return d

    def probe(self, c):
        stats = {}
        r = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid, stats=stats)
        return r, stats

    def assertBlocked(self, c, needle=None):
        (busy, reason), stats = self.probe(c)
        self.assertTrue(busy)
        self.assertTrue("pid 2" in reason or "/2/" in reason, reason)
        if needle:
            self.assertIn(needle, reason)
        return stats

    def test_exact_match_is_skipped_and_counted_apart(self):
        c = self.clone("sg0")
        self.agent()
        (busy, reason), stats = self.probe(c)
        self.assertEqual((busy, reason), (False, None))
        self.assertEqual(stats["setgid_helpers"], 1)
        self.assertEqual(stats["nondumpable"], 0)
        out = self.run_sweep(clean=False)
        self.assertIn("exempted 1 setgid system helper", out)
        self.assertNotIn("probe blocked", out)

    def test_exempt_real_and_effective_gid_may_be_a_group_we_belong_to(self):
        c = self.clone("sg0b")
        self.agent(gids=(2000, 2000, self.saved, 2000))
        (busy, _), stats = self.probe(c)
        self.assertFalse(busy)
        self.assertEqual(stats["setgid_helpers"], 1)

    def test_comm_must_match(self):
        c = self.clone("sg1")
        self.agent(comm="sudo")
        self.assertBlocked(c)

    def test_a_sudo_style_uid_mix_still_fails_closed(self):
        c = self.clone("sg2")
        self.agent(uids=(self.uid, 0, 0, 0), comm="sudo")
        self.assertBlocked(c, "mixed Uid")
        c2 = self.clone("sg2b")
        self.agent(uids=(self.uid, 0, 0, 0))  # even named ssh-agent
        self.assertBlocked(c2, "mixed Uid")

    def test_real_and_effective_gid_must_be_ours(self):
        c = self.clone("sg3")
        self.agent(gids=(3000, 3000, self.saved, 3000))  # not ours, not in our groups
        self.assertBlocked(c)
        c2 = self.clone("sg3b")
        self.agent(gids=(self.ours, 2000, self.saved, self.ours))  # real != effective
        self.assertBlocked(c2)

    def test_saved_gid_must_differ(self):
        c = self.clone("sg4")
        self.agent(gids=(self.ours,) * 4)  # not mixed: handled by the ordinary gid rules
        (busy, _), stats = self.probe(c)
        self.assertEqual(stats["setgid_helpers"], 0)
        self.assertEqual(stats["nondumpable"], 1)

    def test_saved_gid_equal_to_real_is_not_the_exemption_even_if_binary_group_matches(self):
        c = self.clone("sg4b")
        self.gid_env(egid=self.saved, groups=(self.saved, 2000))
        self.agent(gids=(self.saved,) * 4)  # binary st_gid == saved == real
        (busy, _), stats = self.probe(c)
        self.assertEqual(stats["setgid_helpers"], 0)
        self.assertEqual(stats["nondumpable"], 1)

    def test_predicate_rejects_uid_that_is_not_all_ours(self):
        d = self.agent()
        egid, groups = self.ours, [self.ours, 2000]
        self.assertTrue(sw._setgid_helper_exempt(d, self.uid, egid, groups))
        self.assertFalse(sw._setgid_helper_exempt(d, self.uid + 1, egid, groups))
        (d / "status").write_text(
            f"Uid:\t{self.uid}\t0\t0\t0\nGid:\t{self.ours}\t{self.ours}\t{self.saved}\t{self.ours}\n")
        self.assertFalse(sw._setgid_helper_exempt(d, self.uid, egid, groups))

    def test_binary_must_exist(self):
        c = self.clone("sg5")
        self.agent()
        self.binary.unlink()
        self.assertBlocked(c)

    def test_binary_must_have_the_setgid_bit(self):
        c = self.clone("sg6")
        self.agent()
        self.binary.chmod(0o755)
        self.assertBlocked(c)

    def test_binary_group_must_equal_the_saved_gid(self):
        c = self.clone("sg7")
        self.agent(gids=(self.ours, self.ours, self.saved + 1, self.ours))
        self.assertBlocked(c)

    def test_argv0_basename_must_match(self):
        c = self.clone("sg8")
        self.agent(argv0="/tmp/evil/not-ssh-agent")
        self.assertBlocked(c)

    def test_missing_or_unreadable_cmdline_fails_closed(self):
        c = self.clone("sg9")
        d = self.agent()
        (d / "cmdline").unlink()
        self.assertBlocked(c)

    def test_only_ssh_agent_is_listed(self):
        self.assertEqual({c for c, _ in sw_orig_helpers}, {"ssh-agent"})


class SelfGidProbe(_SelfFixture, unittest.TestCase):
    """F1: a same-uid PermissionError is resolved by the Gid line."""

    def setUp(self):
        super().setUp()
        self.gid_env()  # our gid 1000, groups 1000 + 2000
        gp = mock.patch.object(sw.grp, "getgrgid",
                               side_effect=lambda g: types.SimpleNamespace(gr_name=f"g{g}"))
        gp.start()
        self.addCleanup(gp.stop)

    def probe(self, c, **kw):
        stats = {}
        r = sw._process_references(str(c), proc_root=str(self.proc), only_uid=self.uid,
                                   stats=stats)
        return r, stats

    def denied_pid(self, n, gids, **kw):
        d = self.pid(n, gids=gids, **kw)
        self.deny(n)
        return d

    @staticmethod
    def answer(pids, **kw):
        out = {"checked": list(pids), "referenced": [], "denied": [], "errors": []}
        out.update(kw)
        return out

    def test_a_our_gid_is_nondumpable(self):
        c = self.clone("ga")
        self.denied_pid(2, (1000,) * 4)
        with mock.patch.object(sw, "_gid_reprobe", side_effect=AssertionError("no helper")):
            r, stats = self.probe(c)
        self.assertEqual(r, (False, None))
        self.assertEqual(stats["nondumpable"], 1)

    def test_a_requires_real_and_saved_gid_to_match_too(self):
        c = self.clone("ga2")
        self.denied_pid(2, (1000,) * 4)
        self.gid_env(egid=1000, res=(1000, 1000, 5))
        (busy, reason), _ = self.probe(c)
        self.assertTrue(busy)
        self.assertIn("pid 2", reason)

    def test_b_other_group_we_belong_to_is_reprobed_and_a_reference_keeps(self):
        c = self.clone("gb1")
        self.denied_pid(2, (2000,) * 4, cwd=c)
        self.deny(2, "cwd")
        calls = []

        def helper(group, path, proc_root, pids):
            calls.append((group, path, proc_root, pids))
            return self.answer(pids, referenced=["process 2 cwd references path"])
        with mock.patch.object(sw, "_gid_reprobe", helper):
            (busy, reason), stats = self.probe(c)
        self.assertTrue(busy)
        self.assertIn("process 2 cwd references path", reason)
        self.assertIn("seen from gid 2000", reason)
        self.assertEqual(calls, [("g2000", str(c), str(self.proc), [2])])
        self.assertEqual(stats["nondumpable"], 0)

    def test_b_still_denied_from_that_gid_is_nondumpable(self):
        c = self.clone("gb2")
        self.denied_pid(2, (2000,) * 4)
        with mock.patch.object(sw, "_gid_reprobe", lambda g, p, r, pids: self.answer(pids, denied=pids)):
            r, stats = self.probe(c)
        self.assertEqual(r, (False, None))
        self.assertEqual(stats["nondumpable"], 1)

    def test_b_helper_failure_timeout_or_bad_output_keeps(self):
        c = self.clone("gb3")
        self.denied_pid(2, (2000,) * 4)
        for bad in (None, {}, {"checked": [], "referenced": [], "denied": [], "errors": []},
                    {"checked": [2], "referenced": "x", "denied": [], "errors": []},
                    self.answer([2], errors=["cannot inspect something"])):
            with mock.patch.object(sw, "_gid_reprobe", return_value=bad):
                (busy, reason), _ = self.probe(c)
            self.assertTrue(busy, bad)
            self.assertIn("pid 2", reason)

    def test_b_pids_sharing_a_gid_are_one_helper_call(self):
        c = self.clone("gb4")
        for n in (3, 2):
            self.denied_pid(n, (2000,) * 4)
        calls = []

        def helper(group, path, proc_root, pids):
            calls.append(pids)
            return self.answer(pids, denied=pids)
        with mock.patch.object(sw, "_gid_reprobe", helper):
            r, stats = self.probe(c)
        self.assertEqual(r, (False, None))
        self.assertEqual(calls, [[2, 3]])
        self.assertEqual(stats["nondumpable"], 2)

    def test_c_mixed_gids_unreachable_gid_and_malformed_line_fail_closed_naming_pid(self):
        c = self.clone("gc")
        d = self.denied_pid(5, (1000, 1000, 2000, 1000))
        (busy, reason), stats = self.probe(c)
        self.assertTrue(busy)
        self.assertIn("pid 5", reason)
        self.assertIn("mixed Gid", reason)
        self.assertEqual(stats["blocked"]["pid"], "5")
        (d / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\nGid:\t1\n")
        (busy, reason), _ = self.probe(c)
        self.assertTrue(busy)
        self.assertIn("pid 5", reason)
        self.assertIn("malformed Gid", reason)
        (d / "status").write_text(f"Uid:\t{self.uid}\t{self.uid}\t{self.uid}\t{self.uid}\nGid:\t3000\t3000\t3000\t3000\n")
        with mock.patch.object(sw, "_gid_reprobe", side_effect=AssertionError("no helper")):
            (busy, reason), _ = self.probe(c)
        self.assertTrue(busy)
        self.assertIn("pid 5", reason)
        self.assertIn("gid 3000 unreachable", reason)

    def test_helper_entry_reports_referenced_denied_and_checked(self):
        c = self.clone("gh")
        self.pid(2, cwd=c)
        self.pid(3)
        self.deny(3)
        self.pid(4)
        buf = io.StringIO()
        blob = json.dumps({"path": str(c), "proc_root": str(self.proc), "pids": [2, 3, 4]})
        with redirect_stdout(buf):
            self.assertEqual(sw.main(["--probe-pids-json", blob]), 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["checked"], [2, 3, 4])
        self.assertEqual(len(data["referenced"]), 1)
        self.assertEqual(data["denied"], [3])
        self.assertEqual(data["errors"], [])

    def test_gid_reprobe_invokes_sg_batched_and_fails_closed(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.answer([2, 3])), "")
        with mock.patch.object(sw.subprocess, "run", run):
            data = sw._gid_reprobe("grp1", "/p", "/proc", [3, 2])
        self.assertEqual(data["checked"], [2, 3])
        self.assertEqual(calls[0][:3], ["sg", "grp1", "-c"])
        self.assertIn("-I", calls[0][3])
        self.assertIn("--probe-pids-json", calls[0][3])
        for outcome in (subprocess.CompletedProcess([], 1, "{}", ""),
                        subprocess.CompletedProcess([], 0, "not json", ""),
                        subprocess.CompletedProcess([], 0, "[1]", ""),
                        subprocess.TimeoutExpired("sg", 60), OSError("no sg")):
            def run2(cmd, _o=outcome, **kw):
                if isinstance(_o, BaseException):
                    raise _o
                return _o
            with mock.patch.object(sw.subprocess, "run", run2):
                self.assertIsNone(sw._gid_reprobe("grp1", "/p", "/proc", [2]))


def _read_comm(pid):
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return None


class SelfRealGid(_SelfFixture, unittest.TestCase):
    def spawn(self, name):
        others = [g for g in os.getgroups() if g != os.getegid()]
        if not others or shutil.which("sg") is None:
            self.skipTest("no second group or no sg on this host")
        gname = grp.getgrgid(others[0]).gr_name
        c = self.clone(name)
        child = subprocess.Popen(["sg", gname, "-c", "exec sleep 60"], cwd=c,
                                 stdin=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(1.0)
        if child.poll() is not None:
            self.skipTest("sg could not start the child here")
        kids = subprocess.run(["pgrep", "-P", str(child.pid)], capture_output=True,
                              text=True).stdout.split()
        # sg is setuid-root: its own process is a waiting parent with Uid [ours,0,0,0];
        # the command's process is the one with the clone as cwd (comm "sleep").
        pids = [p for p in [child.pid] + [int(k) for k in kids]
                if _read_comm(p) == "sleep"]
        if not pids:
            self.skipTest("could not find the sleep child under sg here")
        return others[0], gname, c, pids

    def test_child_under_another_group_we_belong_to_keeps_the_clone(self):
        gid, _gname, c, pids = self.spawn("realgid")
        ok, reason = self.verdict(c, proc_root="/proc", _probe_pids=pids + [os.getpid()])
        self.assertFalse(ok, "a process under another gid must not be skipped")
        self.assertIn("PROCESS-REFERENCED", reason)
        self.assertIn(f"seen from gid {gid}", reason)

    def test_reprobe_helper_under_real_sg_sees_the_reference(self):
        _gid, gname, c, pids = self.spawn("realgid2")
        data = sw._gid_reprobe(gname, str(c), "/proc", pids)
        self.assertIsNotNone(data, "helper under sg failed")
        self.assertTrue(data["referenced"], data)


class SelfProbeBlocked(_SelfFixture, unittest.TestCase):
    def test_sudo_like_blocker_is_one_summary_line_and_short_circuits_clones(self):
        a, b = self.clone("blk1"), self.clone("blk2")
        self.pid(2, cwd=self.root, uids=(self.uid, 0, 0, 0), comm="sudo")
        calls = []
        real = sw._process_references

        def spy(*args, **kw):
            calls.append(args)
            return real(*args, **kw)
        with mock.patch.object(sw, "_process_references", spy):
            out = self.run_sweep(clean=True)
        self.assertEqual(out.count("probe blocked by pid 2 (sudo)"), 1, out)
        self.assertIn("all clones kept", out)
        self.assertEqual(len(calls), 1, "later clones must not probe again")
        self.assertIn("PROBE-BLOCKED (pid 2)", out)
        self.assertTrue(a.exists() and b.exists())
        self.assertNotIn("[removed]", out)

    def test_clone_specific_reference_does_not_block_other_clones(self):
        a, b = self.clone("nb1"), self.clone("nb2")
        self.pid(2, cwd=a)
        out = self.run_sweep(clean=False)
        self.assertNotIn("probe blocked", out)
        self.assertNotIn("PROBE-BLOCKED", out)
        self.assertRegex(out, rf"STANDALONE {b} owner=\S+ verdict=removable-candidate")


class SelfSnapshotAndRecheck(_SelfFixture, unittest.TestCase):
    def _fetch_hook(self, action):
        real = sw._git_live

        def fake(user, path, *args, **kw):
            if args[0] == "fetch":
                action(path)
            return real(user, path, *args, **kw)
        return mock.patch.object(sw, "_git_live", fake)

    def test_moved_ref_sha_during_network_step_is_kept(self):
        c = self.clone("mv")
        _g(c, "branch", "feature", "origin/side")
        with self._fetch_hook(lambda p: _g(p, "branch", "-f", "feature", "origin/main")):
            reason = self.assertKept(c, "CHANGED-DURING-NETWORK-STEP")
        self.assertIn("refs or HEAD differ", reason)

    def test_switched_head_during_network_step_is_kept(self):
        c = self.clone("sw")
        _g(c, "branch", "alt", "origin/main")
        with self._fetch_hook(lambda p: _g(p, "checkout", "-q", "alt")):
            reason = self.assertKept(c, "CHANGED-DURING-NETWORK-STEP")
        self.assertIn("refs or HEAD differ", reason)

    def test_tag_created_in_the_du_window_is_kept_at_recheck(self):
        c = self.clone("du")

        def du(user, path):
            _g(path, "tag", "late", "origin/side")
            return 0
        with mock.patch.object(sw, "_du_bytes", du):
            out = self.run_sweep(clean=True)
        self.assertTrue(c.exists())
        self.assertIn("RECHECK-KEEP", out)
        self.assertIn("CHANGED-BEFORE-RENAME", out)

    def test_fetch_argv_pins_no_gc_no_maintenance_no_tags(self):
        c = self.clone("argv")
        seen = []
        real = subprocess.run

        def spy(cmd, *a, **kw):
            seen.append(list(cmd))
            return real(cmd, *a, **kw)
        with mock.patch.object(sw.subprocess, "run", spy):
            ok, reason = self.verdict(c)
        self.assertTrue(ok, reason)
        fetch = [argv for argv in seen if "fetch" in argv and str(c) in argv][0]
        for opt in ("gc.auto=0", "maintenance.auto=false"):
            self.assertEqual(fetch[fetch.index(opt) - 1], "-c")
        self.assertIn("--no-tags", fetch)
        self.assertIn("--no-write-fetch-head", fetch)


class StandaloneSweeperUnit(unittest.TestCase):
    SYSTEMD = Path(__file__).resolve().parent / "systemd"

    def test_service_is_report_only_user_unit_with_onfailure(self):
        text = (self.SYSTEMD / "pantheon-standalone-sweeper.service").read_text()
        self.assertIn("stale_worktree_sweeper.py --standalone-self\n", text)
        self.assertNotIn("--clean\n", text)
        self.assertRegex(text, r"(?m)^OnFailure=pantheon-unit-failure-alert@%n\.service$")
        self.assertIn("WorkingDirectory=%h/pantheon-config", text)
        self.assertRegex(text, r"(?m)^TimeoutStartSec=")

    def test_timer_targets_the_service(self):
        text = (self.SYSTEMD / "pantheon-standalone-sweeper.timer").read_text()
        self.assertIn("Unit=pantheon-standalone-sweeper.service", text)
        self.assertIn("WantedBy=timers.target", text)


def getpass_user():
    import getpass
    return getpass.getuser()


if __name__ == "__main__":
    unittest.main()
