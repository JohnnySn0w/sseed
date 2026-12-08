"""test_pin_merge.py -- the pin-merge verifier V and the author-side `merge-main` (T-6837 U1).

Real git, real repin; no mocks of git. The fixture repo is a seed of the real germinate layout
(the oracle code + tools/germinate + registry), copied from this checkout's working tree and
committed once. Refusal tests forge a merge commit M off a correct one: extract its tree, mutate,
optionally re-run repin ("pins recomputed to match"), and commit it with the wanted parents.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["PANTHEON_DISABLE_LIVE_TELEGRAM"] = "1"  # before gated_merge can be imported anywhere

from tools import gated_merge as gm  # noqa: E402
from tools.germinate.registry import pin_grammar as PG  # noqa: E402
from tools.germinate.registry import pin_merge as PM  # noqa: E402
from tools.germinate.registry import pin_merge_git as PGIT  # noqa: E402
from tools.germinate.registry import repin as R  # noqa: E402

REPO = Path(__file__).resolve().parents[4]
SEED = tuple(gm.PIN_TRUST_BASE) + tuple(gm.PIN_DATA_PATHS)
COMP = "tools/germinate/components/"
HM_YAML, KINO_YAML = COMP + "harness-manager.yaml", COMP + "kino.yaml"
HM_H = COMP + "harness-manager_handlers.py"
REG = "registry/systems.yaml"
OK_LINE = re.compile(r"^ok: (\d+) component\(s\) pinned", re.M)
HEX = "ab" * 32
ENV = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE")}
ENV.update({"PYTHONDONTWRITEBYTECODE": "1", "PANTHEON_DISABLE_LIVE_TELEGRAM": "1", "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
_PATCH = None
FX = None


def sh(cwd, *cmd, check=True, env=None, input=None):
    p = subprocess.run(list(cmd), cwd=str(cwd), env=env or ENV, capture_output=True, text=True, timeout=600, input=input)
    if check and p.returncode != 0:
        raise AssertionError("%s -> rc=%d\n%s\n%s" % (cmd, p.returncode, p.stdout, p.stderr))
    return p


def git(cwd, *args, check=True):
    return sh(cwd, "git", *args, check=check)


def germinate(*args, cwd=REPO, check=False, env=None):
    return sh(cwd, sys.executable, "-m", "tools.germinate", "registry", *args, check=check, env=env)


def rd(d, rel):
    return (Path(d) / rel).read_bytes().decode("utf-8")


def wr(d, rel, text):
    (Path(d) / rel).write_bytes(text.encode("utf-8"))


def sub1(d, rel, old, new):
    text = rd(d, rel)
    assert text.count(old) == 1, (rel, old, text.count(old))
    wr(d, rel, text.replace(old, new))


def setUpModule():
    global FX, _PATCH
    _PATCH = mock.patch.object(gm, "_send_page")  # never a real page, even if something reaches it
    _PATCH.start()
    FX = Fixture()


def tearDownModule():
    FX.close()
    _PATCH.stop()


class Fixture:
    """One seeded repo with base commit O, the test-1 shape (A, B, good M), and helpers."""

    def __init__(self, o_edit=None, make_m=True):
        self.tmp = tempfile.mkdtemp(prefix="pin-merge-t-")
        self.repo = Path(self.tmp) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for rel in sorted(SEED, key=lambda r: not (REPO / r).is_dir()):  # whole dirs first, then single files
            src = REPO / rel
            if src.is_dir():
                shutil.copytree(src, self.repo / rel, ignore=shutil.ignore_patterns("__pycache__", "tests"), dirs_exist_ok=True)
            else:
                (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, self.repo / rel)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "O")
        self.o = self.rev("HEAD")
        self.ids = R.pinned_components(self.repo / REG)
        self.n = 0
        if o_edit is not None:  # a base that already carries the shape under test
            self.o = self.branch(self.o, o_edit, name="main")
        self.a, self.b = self.branch_pair(self.o, edit_a, edit_b)
        self.m = PM.create_merge_commit(self.repo, self.a, self.b) if make_m else None

    def close(self):
        shutil.rmtree(self.tmp)  # exact mkdtemp path, no variable parent

    def rev(self, ref):
        return git(self.repo, "rev-parse", ref).stdout.strip()

    def repin_all(self, d):
        r = germinate("repin", *self.ids, "--repo-root", str(d))
        assert r.returncode == 0, r.stderr

    def branch(self, base, edit, repin=True, name=None):
        self.n += 1
        git(self.repo, "checkout", "-q", "-f", "-B", name or "br%d" % self.n, base)
        edit(self.repo)
        if repin:
            self.repin_all(self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "edit")
        return self.rev("HEAD")

    def branch_pair(self, base, ea, eb):
        return self.branch(base, ea), self.branch(base, eb)

    def commit_tree(self, tree, parents, msg="m"):
        args = ["commit-tree", tree, "-m", msg]
        for p in parents:
            args += ["-p", p]
        return git(self.repo, *args).stdout.strip()

    def commit_canonical(self, tree, a, b):
        """A commit of `tree` over (a, b) built exactly as create_merge_commit builds the real child: the canonical
        message, no signing, UTF-8. V's commit-bytes check passes on it, so only a tree-level check can refuse it."""

        msg = PM.canonical_message(PM.load_inputs(str(self.repo), a, b, None))
        return git(self.repo, "-c", "commit.gpgSign=false", "-c", "i18n.commitEncoding=UTF-8", "commit-tree", "--no-gpg-sign",
                   tree, "-p", a, "-p", b, "-m", msg).stdout.strip()

    def tree_of(self, commit):
        return self.rev(commit + "^{tree}")

    def extract(self, commit, dest):
        raw = subprocess.run(["git", "-C", str(self.repo), "archive", "--format=tar", commit], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
            tf.extractall(dest, filter="data")

    def tree_from_dir(self, d):
        with tempfile.TemporaryDirectory(prefix="pin-merge-idx-") as idx:
            env = dict(ENV, GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(d), GIT_INDEX_FILE=str(Path(idx) / "index"))
            sh(d, "git", "add", "-A", env=env)
            return sh(d, "git", "write-tree", env=env).stdout.strip()

    def tree_from_dir_with(self, commit, mutate):
        """The tree of `commit` after `mutate(dir)`."""

        with tempfile.TemporaryDirectory(prefix="pin-merge-with-") as d:
            self.extract(commit, d)
            mutate(d)
            return self.tree_from_dir(d)

    def forge(self, mutate, repin=False, post=None, base=None, parents=None):
        """A commit shaped like the good M (or `base`), with `mutate(dir)`, an optional repin, then `post(dir)`."""

        base = base or self.m
        with tempfile.TemporaryDirectory(prefix="pin-merge-forge-") as d:
            self.extract(base, d)
            mutate(d)
            if repin:
                self.repin_all(d)
            if post:
                post(d)
            tree = self.tree_from_dir(d)
        a, b = parents or (self.a, self.b)
        try:
            return self.commit_canonical(tree, a, b)  # canonical bytes: a refusal here is the tree-level check's, not the message's
        except PM.Refusal:  # (a, b) is itself refused (a base that already carries a bad shape): no canonical message exists
            return self.commit_tree(tree, (a, b))

    def clone_for(self, a, b):
        """An author worktree on agent/T-6837 at `a`, with origin/mainx = `b`."""

        d = Path(self.tmp) / ("wt%d" % self.n)
        self.n += 1
        git(self.tmp, "clone", "-q", "--no-checkout", str(self.repo), str(d))
        git(d, "update-ref", "refs/remotes/origin/mainx", b)
        git(d, "checkout", "-q", "-b", "agent/T-6837", a)
        return d


def edit_a(d):
    sub1(d, HM_H, "T-5868 Phase B: the single atomic replace", "T-5868 Phase B: the single atomic replace (A)")


def edit_b(d):
    sub1(d, HM_H, "the apply-time half of the plan refusal", "the apply-time half of the plan refusal (B)")


def edit_c(d):
    sub1(d, HM_H, "``HarnessUpdateSim`` keeps,", "``HarnessUpdateSim`` keeps (C),")


def same_line_a(d):
    sub1(d, HM_H, "T-5868 Phase B: the single atomic replace", "T-5868 Phase B: the single atomic replace AAA")


def same_line_b(d):
    sub1(d, HM_H, "T-5868 Phase B: the single atomic replace", "T-5868 Phase B: the single atomic replace BBB")


def other_file(d):
    (Path(d) / "probe-notes.txt").write_text("x\n")


def V(a, m, b, repo=None):
    v = PM.verify(repo or FX.repo, a, m, b)
    return (0 if v["ok"] else 1), v


def refused(case, a, m, b, needle=None, repo=None):
    rc, v = V(a, m, b, repo)
    case.assertEqual(rc, 1, v)
    case.assertFalse(v["ok"])
    case.assertTrue(v["reasons"])
    if needle:
        case.assertIn(needle, " | ".join(v["reasons"]))
    return v


class TestMaskMergeResolves(unittest.TestCase):
    def test_mask_merge_pin_only_conflict_resolves(self):
        _tree, conflicts = PGIT.merge_tree(FX.repo, FX.b, FX.a)
        self.assertEqual(set(conflicts), {HM_YAML, REG})  # exactly the pin lines' files conflict
        wt = FX.clone_for(FX.a, FX.b)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        verdict = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertTrue(verdict["ok"], verdict)
        head = git(wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(PGIT.parents(wt, head), [FX.a, FX.b])
        self.assertEqual(git(wt, "status", "--porcelain").stdout, "")
        rc, v = V(FX.a, head, FX.b, repo=wt)
        self.assertEqual((rc, v["reasons"]), (0, []))
        with tempfile.TemporaryDirectory(prefix="pin-merge-chk-") as d:
            FX.extract(FX.m, d)
            chk = germinate("repin", "--check", "--repo-root", d)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertGreaterEqual(int(OK_LINE.search(chk.stdout).group(1)), 1)
        self.assertEqual(FX.tree_of(FX.m), git(wt, "rev-parse", head + "^{tree}").stdout.strip())  # same builder, same tree

    def test_real_handler_conflict_not_pin_only(self):
        a, b = FX.branch_pair(FX.o, same_line_a, same_line_b)
        wt = FX.clone_for(a, b)
        before = (git(wt, "rev-parse", "HEAD").stdout, git(wt, "for-each-ref").stdout, git(wt, "status", "--porcelain").stdout)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("harness-manager_handlers.py", r.stdout + r.stderr)
        after = (git(wt, "rev-parse", "HEAD").stdout, git(wt, "for-each-ref").stdout, git(wt, "status", "--porcelain").stdout)
        self.assertEqual(before, after)

    def test_merge_main_refuses_dirty_worktree_and_writes_nothing(self):
        for label, dirty in (
            ("tracked", lambda wt: (wt / HM_H).write_text((wt / HM_H).read_text() + "# d\n")),
            ("staged", lambda wt: (wt.joinpath("staged.txt").write_text("s\n"), git(wt, "add", "staged.txt"))),
            ("untracked", lambda wt: wt.joinpath("untracked.txt").write_text("u\n")),
        ):
            with self.subTest(label):
                wt = FX.clone_for(FX.a, FX.b)
                dirty(wt)
                before = (git(wt, "rev-parse", "HEAD").stdout, git(wt, "for-each-ref").stdout, git(wt, "status", "--porcelain").stdout)
                r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                after = (git(wt, "rev-parse", "HEAD").stdout, git(wt, "for-each-ref").stdout, git(wt, "status", "--porcelain").stdout)
                self.assertEqual(before, after)

    def _advance_main(self, wt, base):
        """A new main tip C (edit_c on `base`, repinned), fetched into `wt` as origin/mainx."""

        c = FX.branch(base, edit_c)
        branch = git(FX.repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        git(wt, "fetch", "-q", "origin", "refs/heads/%s:refs/remotes/origin/mainx" % branch)
        git(wt, "update-ref", "refs/remotes/origin/mainx", c)
        return c

    @staticmethod
    def _snap(wt):
        return (git(wt, "rev-parse", "HEAD").stdout, git(wt, "for-each-ref").stdout, git(wt, "status", "--porcelain").stdout)

    def test_merge_main_refuses_on_existing_pin_child(self):
        wt = FX.clone_for(FX.a, FX.b)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        m1 = git(wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(PGIT.parents(wt, m1), [FX.a, FX.b])
        self._advance_main(wt, FX.b)
        before = self._snap(wt)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("HEAD is already a pin-only merge child of %s; reset the branch to the approved sha %s, then re-run merge-main" % (FX.a, FX.a), r.stdout + r.stderr)
        self.assertEqual(before, self._snap(wt))

    def test_merge_main_allows_ordinary_merge_head(self):
        # an approved head that is an ordinary merge of (older) main, NOT a verified pin child: V refuses it
        h = FX.commit_tree(FX.tree_from_dir_with(FX.m, lambda d: wr(d, "probe-notes.txt", "x\n")), (FX.a, FX.b), msg="ordinary merge")
        self.assertFalse(PM.verify(FX.repo, FX.a, h, FX.b)["ok"])
        git(FX.repo, "branch", "-f", "ordinary-head", h)
        wt = FX.clone_for(h, FX.b)
        self._advance_main(wt, FX.b)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertNotIn("already a pin-only merge child", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = git(wt, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(PGIT.parents(wt, new)[0], h)


class TestRefusals(unittest.TestCase):
    def test_verify_refuses_smuggled_handler_byte(self):
        m = FX.forge(lambda d: wr(d, HM_H, rd(d, HM_H) + "# smuggled\n"), repin=True)
        refused(self, FX.a, m, FX.b, "harness-manager_handlers.py")

    def test_verify_refuses_extra_nonpin_byte_in_pin_file(self):
        for label, fn in (
            ("comment", lambda d: sub1(d, HM_YAML, "# harness-manager component contract", "# harness-manager component contracT")),
            ("value", lambda d: sub1(d, HM_YAML, "  version: 1\n", "  version: 2\n")),
        ):
            with self.subTest(label):
                refused(self, FX.a, FX.forge(fn, repin=True), FX.b, "outside its pin values")

    def test_verify_refuses_content_on_pin_line(self):
        hd = lambda d: re.search(r"^  handlers_digest: (sha256:[0-9a-f]{64})$", rd(d, HM_YAML), re.M).group(1)  # noqa: E731
        cases = {
            "key spelling": lambda d: sub1(d, HM_YAML, "  handlers_digest:", "  handlers_digest :"),
            "key misspelt": lambda d: sub1(d, HM_YAML, "  handlers_digest:", "  handlers_digests:"),
            "indentation": lambda d: sub1(d, HM_YAML, "\n  handlers_digest:", "\n   handlers_digest:"),
            "trailing comment": lambda d: sub1(d, HM_YAML, "handlers_digest: " + hd(d), "handlers_digest: " + hd(d) + "  # c"),
            "trailing whitespace": lambda d: sub1(d, HM_YAML, "handlers_digest: " + hd(d), "handlers_digest: " + hd(d) + " "),
            "quoted value": lambda d: sub1(d, HM_YAML, "handlers_digest: " + hd(d), 'handlers_digest: "' + hd(d) + '"'),
        }
        for label, post in cases.items():
            with self.subTest(label):
                refused(self, FX.a, FX.forge(lambda d: None, post=post), FX.b)

    def test_verify_refuses_changed_non_listed_sha256(self):
        ext = re.compile(r"(repo: echo-prismatic\n\s+module: pantheon-component.yaml\n\s+digest: )sha256:[0-9a-f]{64}")

        def ext_row(d):
            wr(d, REG, ext.sub(lambda m: m.group(1) + "sha256:" + HEX, rd(d, REG)))

        with self.subTest("external row digest"):
            refused(self, FX.a, FX.forge(ext_row), FX.b, "outside its pin values")

        def seed_extras(d):
            sub1(d, REG, "schema:", "# sha256:%s\nschema:" % ("11" * 32))
            sub1(d, HM_YAML, "  steward: orchestrator\n", "  steward: orchestrator\n  extra_digest: sha256:%s\n" % ("22" * 32))

        o2 = FX.branch(FX.o, seed_extras, repin=True)
        a2, b2 = FX.branch_pair(o2, edit_a, edit_b)
        m2 = PM.create_merge_commit(FX.repo, a2, b2)
        self.assertEqual(V(a2, m2, b2)[0], 0)

        def comment(d):
            sub1(d, REG, "# sha256:" + "11" * 32, "# sha256:" + "33" * 32)

        def other_key(d):
            sub1(d, HM_YAML, "extra_digest: sha256:" + "22" * 32, "extra_digest: sha256:" + "44" * 32)

        for label, fn in (("sha256 in a comment", comment), ("sha256 under another key", other_key)):
            with self.subTest(label):
                refused(self, a2, FX.forge(fn, repin=True, base=m2, parents=(a2, b2)), b2, "outside its pin values")

    def test_verify_refuses_pin_not_equal_recompute(self):
        def set_hd(value):
            return lambda d: wr(d, HM_YAML, re.sub(r"(?m)^(  handlers_digest: )sha256:[0-9a-f]{64}$", lambda m: m.group(1) + value, rd(d, HM_YAML)))

        def val(commit, key):
            return re.search(r"(?m)^  %s: (sha256:[0-9a-f]{64})$" % key, git(FX.repo, "show", "%s:%s" % (commit, HM_YAML)).stdout).group(1)

        for label, value in (("A's value", val(FX.a, "handlers_digest")), ("B's value", val(FX.b, "handlers_digest")), ("random", "sha256:" + HEX)):
            with self.subTest(label):
                refused(self, FX.a, FX.forge(lambda d: None, post=set_hd(value)), FX.b, "recomputed")

    def test_verify_refuses_renamed_or_mode_changed_pin_file(self):
        def rename(d):
            os.rename(Path(d) / KINO_YAML, Path(d) / (COMP + "kino2.yaml"))

        def exec_bit(d):
            os.chmod(Path(d) / KINO_YAML, 0o755)

        def symlink(d):
            os.unlink(Path(d) / REG)
            os.symlink(KINO_YAML, Path(d) / REG)

        for label, fn in (("rename in M", rename), ("chmod +x in M", exec_bit), ("symlink in M", symlink)):
            with self.subTest(label):
                refused(self, FX.a, FX.forge(fn), FX.b, "regular 100644 blob")
        for side in ("A", "B"):
            with self.subTest("rename on side " + side):
                renamed = FX.branch(FX.o, rename, repin=False)
                a, b = (renamed, FX.b) if side == "A" else (FX.a, renamed)
                refused(self, a, FX.commit_tree(FX.tree_of(a), (a, b)), b, "regular 100644 blob")
        with self.subTest("chmod +x on side A"):
            a = FX.branch(FX.o, exec_bit, repin=False)
            refused(self, a, FX.commit_tree(FX.tree_of(a), (a, FX.b)), FX.b, "regular 100644 blob")

    def test_verify_refuses_main_moved(self):
        b2 = FX.branch(FX.b, other_file, repin=False)
        refused(self, FX.a, FX.m, b2, "parent")
        self.assertEqual(V(FX.a, FX.m, FX.b)[0], 0)

    def test_verify_refuses_wrong_parents(self):
        tree = FX.tree_of(FX.m)
        for label, parents in (
            ("one parent", (FX.a,)),
            ("three parents", (FX.a, FX.b, FX.o)),
            ("(B, A) order", (FX.b, FX.a)),
            ("first parent not A", (FX.o, FX.b)),
            ("B is an ancestor only", (FX.a, FX.o)),
        ):
            with self.subTest(label):
                refused(self, FX.a, FX.commit_tree(tree, parents), FX.b, "parent")

    def test_verify_refuses_trust_base_touched(self):
        targets = (
            "tools/germinate/registry/repin.py",
            "tools/germinate/engine/handlers_digest.py",
            "tools/germinate/engine/planner_digest.py",
            "tools/germinate/registry/pin_merge.py",
            "tools/gated_merge.py",
            "tools/ticket.py",
        )

        def touch(rel):
            return lambda d: wr(d, rel, rd(d, rel) + "\n# t6837 trust-base probe\n")

        for rel in targets:
            for side in ("A", "B"):
                with self.subTest("%s on %s" % (rel, side)):
                    touched = FX.branch(FX.o, touch(rel), repin=False)
                    a, b = (touched, FX.b) if side == "A" else (FX.a, touched)
                    refused(self, a, FX.commit_tree(FX.tree_of(a), (a, b)), b, "trust base")

    def test_verify_refuses_hand_resolved_conflict_hunk(self):
        def both_lines(d):
            sub1(d, HM_YAML, "\n  handlers_digest:", "\n  handlers_digest: sha256:%s\n  handlers_digest:" % HEX)

        def reordered(d):
            text = rd(d, HM_YAML)
            c = re.search(r"(?m)^  contract_digest: .*\n", text).group(0)
            h = re.search(r"(?m)^  handlers_digest: .*\n", text).group(0)
            wr(d, HM_YAML, text.replace(c + h, h + c))

        for label, fn in (("both lines kept", both_lines), ("reordered", reordered)):
            with self.subTest(label):
                refused(self, FX.a, FX.forge(lambda d: None, post=fn), FX.b)
        with self.subTest("conflicted non-pin file resolved by hand"):
            a, b = FX.branch_pair(FX.o, same_line_a, same_line_b)
            refused(self, a, FX.commit_tree(FX.tree_of(a), (a, b)), b, "harness-manager_handlers.py")

    def test_external_row_digest_is_not_masked(self):
        ext = re.compile(r"(repo: echo-prismatic\n\s+module: pantheon-component.yaml\n\s+digest: )sha256:[0-9a-f]{64}")

        def edit(hexbyte):
            return lambda d: wr(d, REG, ext.sub(lambda m: m.group(1) + "sha256:" + hexbyte * 32, rd(d, REG)))

        a = FX.branch(FX.o, lambda d: (edit_a(d), edit("11")(d)))
        b = FX.branch(FX.o, lambda d: (edit_b(d), edit("22")(d)))
        refused(self, a, FX.commit_tree(FX.tree_of(a), (a, b)), b, "conflicts")
        wt = FX.clone_for(a, b)
        r = germinate("merge-main", "--main-ref", "origin/mainx", "--worktree", str(wt))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_sentinel_in_input_refused(self):
        def mark(d):
            sub1(d, REG, "schema:", "# %s\nschema:" % PG.SENTINEL)

        o2 = FX.branch(FX.o, mark, repin=False)
        for label in ("O", "A", "B", "M"):
            with self.subTest(label):
                if label == "O":
                    a, b = FX.branch_pair(o2, edit_a, edit_b)
                    m = FX.commit_tree(FX.tree_of(a), (a, b))
                elif label == "A":
                    a, b = FX.branch(FX.o, mark, repin=False), FX.b
                    m = FX.commit_tree(FX.tree_of(a), (a, b))
                elif label == "B":
                    a, b = FX.a, FX.branch(FX.o, mark, repin=False)
                    m = FX.commit_tree(FX.tree_of(a), (a, b))
                else:
                    a, b, m = FX.a, FX.b, FX.forge(mark)
                refused(self, a, m, b, "sentinel")


SHAPES = {
    "pin key moved under another parent": lambda d: (
        sub1(d, HM_YAML, "\n  handlers_digest: ", "\n  moved_digest: "),
        sub1(d, HM_YAML, "  desired_schema:\n", "  desired_schema:\n    handlers_digest: sha256:%s\n" % HEX),
    ),
    "pin-like line in a block scalar": lambda d: sub1(d, HM_YAML, "  depends_on:", "  note_block: |\n    contract_digest: sha256:%s\n  depends_on:" % HEX),
    "anchor on a pin value": lambda d: sub1(d, HM_YAML, "\n  handlers_digest: ", "\n  handlers_digest: &hd "),
    "alias on a pin value": lambda d: (
        sub1(d, HM_YAML, "  planner_kind: python\n", "  planner_kind: python\n  src_digest: &sd sha256:%s\n" % HEX),
        wr(d, HM_YAML, re.sub(r"(?m)^(  handlers_digest: )sha256:[0-9a-f]{64}$", r"\1*sd", rd(d, HM_YAML))),
    ),
    "duplicate pin key": lambda d: sub1(d, HM_YAML, "\n  handlers_digest: ", "\n  handlers_digest: sha256:%s\n  handlers_digest: " % HEX),
    "unpinned row pinned": lambda d: wr(d, REG, rd(d, REG).replace("      digest: unpinned", "      digest: sha256:%s" % HEX, 1)),
    "CRLF line": lambda d: (Path(d) / HM_YAML).write_bytes((Path(d) / HM_YAML).read_bytes().replace(b"\n", b"\r\n", 1)),
    "BOM": lambda d: (Path(d) / HM_YAML).write_bytes(b"\xef\xbb\xbf" + (Path(d) / HM_YAML).read_bytes()),
    "tab": lambda d: sub1(d, HM_YAML, "# harness-manager component contract", "# harness-manager component contract\t"),
}


class TestPositions(unittest.TestCase):
    def test_pin_position_must_match_across_versions(self):
        for label, shape in SHAPES.items():
            with self.subTest("M: " + label):
                refused(self, FX.a, FX.forge(lambda d: None, post=shape), FX.b)
            with self.subTest("A: " + label):
                a = FX.branch(FX.o, shape, repin=False)
                refused(self, a, FX.commit_tree(FX.tree_of(a), (a, FX.b)), FX.b)

    def test_mask_is_idempotent_and_keeps_non_pin_bytes(self):
        text = rd(FX.repo, HM_YAML)
        once = PG.mask_contract(text)
        self.assertEqual(PG.mask_contract(once), once)
        self.assertGreaterEqual(once.count(PG.SENTINEL), 4)
        planner = "  planner_digest: sha256:%s\n" % HEX
        self.assertEqual(PG.mask_contract(planner), "  planner_digest: %s\n" % PG.SENTINEL)
        ref = "      invariant_list_ref: 'org.x/v1@sha256:%s'  # keep me\n" % HEX
        self.assertEqual(PG.mask_contract(ref), ref.replace(HEX, PG.SENTINEL[len("sha256:"):]))
        self.assertEqual(PG.mask_contract("  contract_digest: sha256:%s # c\n" % HEX), "  contract_digest: sha256:%s # c\n" % HEX)

    def test_merge_tree_parser_stage_two_is_first_argument(self):
        _tree, conflicts = PGIT.merge_tree(FX.repo, FX.b, FX.a)
        stages = conflicts[HM_YAML]
        self.assertEqual(set(stages), {1, 2, 3})
        blob = lambda s: PGIT.blob(FX.repo, stages[s][1])  # noqa: E731
        self.assertEqual(blob(2), git(FX.repo, "show", "%s:%s" % (FX.b, HM_YAML)).stdout.encode())
        self.assertEqual(blob(3), git(FX.repo, "show", "%s:%s" % (FX.a, HM_YAML)).stdout.encode())

    def test_multiple_merge_bases_refused(self):
        x = FX.branch(FX.o, lambda d: wr(d, "probe-x.txt", "x\n"), repin=False)
        y = FX.branch(FX.o, lambda d: wr(d, "probe-y.txt", "y\n"), repin=False)
        mx = FX.commit_tree(FX.tree_of(x), (x, y))
        my = FX.commit_tree(FX.tree_of(y), (y, x))  # criss-cross: mx and my share two merge bases
        refused(self, mx, FX.commit_tree(FX.tree_of(mx), (mx, my)), my, "merge base")

    def test_verify_moves_no_ref_and_writes_no_worktree(self):
        before = (git(FX.repo, "for-each-ref").stdout, git(FX.repo, "rev-parse", "HEAD").stdout, git(FX.repo, "status", "--porcelain").stdout)
        V(FX.a, FX.m, FX.b)
        V(FX.a, FX.forge(lambda d: wr(d, HM_H, rd(d, HM_H) + "#\n"), repin=True), FX.b)
        after = (git(FX.repo, "for-each-ref").stdout, git(FX.repo, "rev-parse", "HEAD").stdout, git(FX.repo, "status", "--porcelain").stdout)
        self.assertEqual(before[0], after[0])
        self.assertEqual(before[2], after[2])
        self.assertTrue(before[1] and after[1])

    def test_duplicate_row_id_across_all_rows_refused(self):
        pinned = "  - kind: component\n    id: dup\n    contract:\n      repo: pantheon-config\n      module: m.yaml\n      digest: sha256:%s\n" % HEX
        ext = "  - kind: component\n    id: dup\n    contract:\n      repo: other-repo\n      module: x.yaml\n      digest: sha256:%s\n" % HEX
        unpinned = "  - kind: component\n    id: dup\n    contract:\n      repo: pantheon-config\n      module: m.yaml\n      digest: unpinned\n"
        cases = {"external row first": ext + pinned, "unpinned internal row first": unpinned + pinned, "pinned row duplicated after": pinned + pinned,
                 "pinned then external": pinned + ext}
        for label, rows in cases.items():
            with self.subTest("unit: " + label):
                doc = PP._load("schema: pantheon-system-registry/v0\nsystems:\n" + rows, "t")
                with self.assertRaises(PP.Refusal) as cm:
                    PP.internal_pinned_rows(doc, "t")
                self.assertIn("duplicate row id 'dup'", str(cm.exception))
        # one real-git verify(): a duplicate of a real pinned row's id placed FIRST in the registry of M
        dup = "  - kind: component\n    id: host-substrate\n    contract:\n      repo: other-repo\n      module: x.yaml\n"
        forged = FX.forge(lambda d: sub1(d, REG, "systems:\n", "systems:\n" + dup))
        refused(self, FX.a, forged, FX.b, "duplicate row id 'host-substrate'")


class TestCliAndGrammar(unittest.TestCase):
    def cli(self, *args):
        return germinate("verify-pin-merge", *args, check=False)

    def test_verify_cli_verdict_json_shape(self):
        base = ["--git-dir", str(FX.repo)]
        ok = self.cli(*base, "--approved", FX.a, "--head", FX.m, "--main", FX.b)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(len(ok.stdout.splitlines()), 1)
        v = json.loads(ok.stdout)
        for key in ("ok", "reasons", "approved", "head", "main", "merge_base", "parents", "pins", "verifier"):
            self.assertIn(key, v)
        self.assertEqual((v["ok"], v["reasons"], v["approved"], v["head"], v["main"], v["merge_base"], v["parents"]),
                         (True, [], FX.a, FX.m, FX.b, FX.o, [FX.a, FX.b]))
        self.assertEqual(v["verifier"]["schema"], 1)
        src = (REPO / "tools/germinate/registry/pin_merge.py").read_bytes()
        import hashlib
        self.assertEqual(v["verifier"]["pin_merge_sha256"], hashlib.sha256(src).hexdigest())
        self.assertIn("grammar_sha256", v["verifier"])

        def at(commit, rel, key):
            return re.search(
                r"(?m)^\s*%s: (?:\S*@)?(sha256:[0-9a-f]{64})$" % re.escape(key),
                git(FX.repo, "show", "%s:%s" % (commit, rel)).stdout,
            ).group(1)

        pin = next(p for p in v["pins"] if p["file"] == HM_YAML and p["key"] == "component.handlers_digest")
        self.assertEqual(set(pin), {"file", "key", "approved", "main", "merged"})
        self.assertEqual((pin["approved"], pin["main"], pin["merged"]),
                         tuple(re.search(r"(?m)^  handlers_digest: (sha256:[0-9a-f]{64})$", git(FX.repo, "show", "%s:%s" % (c, HM_YAML)).stdout).group(1) for c in (FX.a, FX.b, FX.m)))
        planner_pin = next(p for p in v["pins"] if p["file"] == HM_YAML and p["key"] == "component.planner_digest")
        self.assertEqual((planner_pin["approved"], planner_pin["main"], planner_pin["merged"]),
                         tuple(at(c, HM_YAML, "planner_digest") for c in (FX.a, FX.b, FX.m)))
        self.assertTrue(any(p["file"] == REG and p["key"] == "systems[harness-manager].contract.digest" for p in v["pins"]))
        bad = FX.forge(lambda d: wr(d, HM_H, rd(d, HM_H) + "#\n"), repin=True)
        refused_run = self.cli(*base, "--approved", FX.a, "--head", bad, "--main", FX.b)
        self.assertEqual(refused_run.returncode, 1)
        self.assertEqual(len(refused_run.stdout.splitlines()), 1)
        self.assertFalse(json.loads(refused_run.stdout)["ok"])
        for label, args in (
            ("bad sha", [*base, "--approved", "nope", "--head", FX.m, "--main", FX.b]),
            ("not a clone", ["--git-dir", str(FX.tmp), "--approved", FX.a, "--head", FX.m, "--main", FX.b]),
            ("unknown commit", [*base, "--approved", "0" * 40, "--head", FX.m, "--main", FX.b]),
        ):
            with self.subTest(label):
                r = self.cli(*args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(len(r.stdout.splitlines()), 1)
                self.assertFalse(json.loads(r.stdout)["ok"])

    def test_verify_loads_no_module_from_the_extracted_tree(self):
        probe = (
            "import contextlib, io, json, os, runpy, sys\n"
            "sys.argv = ['tools.germinate', 'registry', 'verify-pin-merge'] + sys.argv[1:]\n"
            "buf, rc = io.StringIO(), 0\n"
            "with contextlib.redirect_stdout(buf):\n"
            "    try:\n"
            "        runpy.run_module('tools.germinate', run_name='__main__', alter_sys=True)\n"
            "    except SystemExit as e:\n"
            "        rc = e.code or 0\n"
            "tmp = os.path.realpath(os.environ['TMPDIR']) + os.sep\n"
            "bad = [f for m in list(sys.modules.values()) for f in [getattr(m, '__file__', None)] if f and os.path.realpath(f).startswith(tmp)]\n"
            "print(json.dumps({'rc': rc, 'out': buf.getvalue(), 'bad': bad}))\n"
        )
        with tempfile.TemporaryDirectory(prefix="pin-merge-tmpdir-") as tmpdir:
            env = dict(ENV, TMPDIR=tmpdir)
            r = sh(REPO, sys.executable, "-c", probe, "--git-dir", str(FX.repo), "--approved", FX.a, "--head", FX.m, "--main", FX.b, env=env)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((got["rc"], got["bad"]), (0, []), got)
        self.assertTrue(json.loads(got["out"])["ok"])

    def test_repin_shares_pin_grammar(self):
        self.assertIs(R._FIELD_LINE, PG.FIELD_LINE)
        self.assertIs(R._REF_LINE, PG.REF_LINE)
        self.assertIs(R._REF_REST, PG.REF_REST)
        self.assertTrue(PG.SENTINEL.startswith("sha256:") and len(PG.SENTINEL) == 71)
        self.assertRegex(PG.SENTINEL, r"^sha256:[0-9a-f]{64}$")
        self.assertIs(PM.PG, PG)


AB_YAML = COMP + "action-broker.yaml"  # has no invariant_list_digest of its own
CARRIER = "  note: !!null |\n    invariant_list_ref: x@sha256:%s\n" % ("a" * 64)  # masked by the line grammar, no node


def _balanced_base(balancer):
    """A base whose action-broker holds a null block-scalar carrier (-1 node) plus a balancer (+1 node)."""

    def edit(d):
        if balancer == "escape":
            esc = "\\x73" + PG.SENTINEL[1:]  # a double-quoted escape that spells the sentinel head
            sub1(d, AB_YAML, "  receipts:\n", '  emitter:\n    invariant_list_ref: "%s@sha256:%s"\n' % (esc, "2" * 64) + CARRIER + "  receipts:\n")
        else:
            sub1(d, AB_YAML, "  legs:\n    install: plan_install\n", "  legs:\n    install: plan_install\n    verify: *e\n")
            sub1(d, AB_YAML, "  receipts:\n", CARRIER + "  receipts:\n")
            sub1(d, AB_YAML, "  scopes: [system]\n", "  scopes: [system]\n  emitter: &e\n    invariant_list_ref: y@sha256:%s\n" % ("2" * 64))

    return edit


class TestBalancedCarrier(unittest.TestCase):
    """REBOUND #1: a masked line with no node, balanced by a node with two sentinels (or one node twice)."""

    def _run(self, balancer):
        fx = Fixture(o_edit=_balanced_base(balancer), make_m=False)
        try:
            # the legitimate merge, built without V: both edits over main, then main's own repin
            good = fx.forge(lambda d: edit_a(d), repin=True, base=fx.b)
            smuggled = fx.forge(lambda d: sub1(d, AB_YAML, "x@sha256:" + "a" * 64, "x@sha256:" + "f" * 64), base=good)
            v = PM.verify(fx.repo, fx.a, smuggled, fx.b)
            self.assertFalse(v["ok"], "a changed carrier byte was verified: %r" % (v["reasons"],))
            self.assertTrue(any("mask" in r or "node" in r or "anchor" in r or "quoted" in r for r in v["reasons"]), v["reasons"])
        finally:
            fx.close()

    def test_verify_refuses_balanced_null_carrier_escape_balancer(self):
        self._run("escape")

    def test_verify_refuses_balanced_null_carrier_alias_balancer(self):
        self._run("alias")


from tools.germinate.registry import pin_positions as PP  # noqa: E402

KINO_TEXT = (REPO / KINO_YAML).read_text(encoding="utf-8")


def _check(text):
    return PP.check_positions(PG.mask_contract(text), "t", set(PP.CONTRACT_POSITIONS))


class TestPinFileGrammar(unittest.TestCase):
    def test_pin_file_with_anchor_alias_or_tag_refused(self):
        self.assertTrue(_check(KINO_TEXT))  # control: the real contract passes
        cases = {
            "anchor": "  steward: orchestrator\n  note: &a hello\n",
            "alias": "  steward: orchestrator\n  note: &a hello\n  other: *a\n",
            "merge key": "  steward: orchestrator\n  mk:\n    <<: {y: 2}\n",
            "!!str": "  steward: orchestrator\n  note: !!str hello\n",
            "!!null": "  steward: orchestrator\n  note: !!null |\n    foo\n",
            "custom !tag": "  steward: orchestrator\n  note: !tag hello\n",
        }
        for label, add in cases.items():
            with self.subTest(label):
                text = KINO_TEXT.replace("  steward: orchestrator\n", add, 1)
                self.assertNotEqual(text, KINO_TEXT)
                with self.assertRaises(PP.Refusal):
                    _check(text)

    def test_mask_spans_equal_node_spans(self):
        h = HEX
        head = "component:\n"
        # a pin-shaped line inside a block scalar: masked, no node -> refused
        with self.assertRaises(PP.Refusal):
            _check(head + "  note: |\n    contract_digest: sha256:%s\n" % h)
        # a pin-shaped line in a multi-line flow mapping: masked at a real node -> accepted
        seen = _check(head + "  legs: {verify: {\n    invariant_list_ref: org.x/v1@sha256:%s\n  }}\n" % h)
        self.assertEqual(seen, {("component", "legs", "verify", "invariant_list_ref")})
        # same mapping, the ref glued to the closing braces: not in the grammar, left content, then the
        # position has a value but no mask -> refused
        with self.assertRaises(PP.Refusal):
            _check(head + "  legs: {verify: {\n    invariant_list_ref: org.x/v1@sha256:%s}}\n" % h)
        # quoted values: a quoted digest stays content (refused: position unmasked); a quoted ref is masked
        # but is not a plain scalar (refused)
        with self.assertRaises(PP.Refusal):
            _check(head + '  contract_digest: "sha256:%s"\n' % h)
        with self.assertRaises(PP.Refusal):
            _check(head + "  legs:\n    verify:\n      invariant_list_ref: 'org.x/v1@sha256:%s'\n" % h)
        # NEL / LS / PS in comments before the pin: spans are character offsets and still line up
        for brk in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(repr(brk)):
                text = "# a%s# b\n" % brk + head + "  # c%s# d\n  contract_digest: sha256:%s\n" % (brk, h)
                self.assertEqual(_check(text), {("component", "contract_digest")})
                self.assertEqual(PG.mask_contract(text).count(PG.SENTINEL), 1)
        # a comment holding a pin-like token is never masked and never a node
        text = head + "  # contract_digest: sha256:%s\n  contract_digest: sha256:%s\n" % (h, h)
        self.assertEqual(_check(text), {("component", "contract_digest")})
        # a position with a value but a masked line that is a different key's (expected != seen) is refused
        with self.assertRaises(PP.Refusal):
            _check(head + "  handlers_digest: sha256:%s # note\n" % h)

    def test_trust_base_and_verify_leave_environ_unchanged(self):
        saved = dict(os.environ)
        os.environ.pop("PANTHEON_DISABLE_LIVE_TELEGRAM", None)
        try:
            before = dict(os.environ)
            PM.trust_base()
            PM.verify(FX.repo, FX.a, FX.m, FX.b)
            self.assertEqual(dict(os.environ), before)
            self.assertNotIn("PANTHEON_DISABLE_LIVE_TELEGRAM", os.environ)
        finally:
            os.environ.clear()
            os.environ.update(saved)


class TestGitReplaceRefsIgnored(unittest.TestCase):
    def test_git_helpers_set_no_replace_objects(self):
        seen = []
        real = subprocess.run

        def spy(cmd, *a, **kw):
            seen.append((cmd[:2], (kw.get("env") or {}).get("GIT_NO_REPLACE_OBJECTS")))
            return real(cmd, *a, **kw)

        with mock.patch.object(PGIT.subprocess, "run", spy):
            PGIT.run(FX.repo, "rev-parse", "HEAD")
            PGIT.merge_file("a\n", "a\n", "a\n")
        self.assertEqual([v for _c, v in seen], ["1", "1"], seen)

    def test_replace_ref_does_not_change_v_view(self):
        with tempfile.TemporaryDirectory(prefix="pin-merge-repl-") as d:
            git(d, "init", "-q", "-b", "main")
            (Path(d) / "f").write_text("1\n")
            git(d, "add", "-A")
            git(d, "commit", "-q", "-m", "one")
            one = git(d, "rev-parse", "HEAD").stdout.strip()
            (Path(d) / "f").write_text("2\n")
            git(d, "commit", "-q", "-am", "two")
            two = git(d, "rev-parse", "HEAD").stdout.strip()
            git(d, "replace", "-f", two, one)  # an honoured replace would show `two` as the root commit
            self.assertEqual(PGIT.parents(d, two), [one])


def raw_git(args, input=None):
    p = subprocess.run(["git", "-C", str(FX.repo), *args], capture_output=True, input=input, env=ENV, timeout=600)
    assert p.returncode == 0, (args, p.stderr)
    return p.stdout


def tree_entries(oid):
    raw, ents, i = raw_git(["cat-file", "tree", oid]), [], 0
    while i < len(raw):
        j = raw.index(b"\0", i)
        hdr = raw[i:j]
        ents.append((hdr.split(b" ", 1)[0], hdr.split(b" ", 1)[1], raw[j + 1:j + 21]))
        i = j + 21
    return ents


def tree_bytes(ents):
    return b"".join(mode + b" " + name + b"\0" + oid for mode, name, oid in ents)


def rewrite_tree(oid, parts, fn):
    """A new tree oid: the tree at ``parts`` under ``oid`` with its raw entries replaced by ``fn(entries)``."""

    ents = tree_entries(oid)
    if parts:
        ents = [(m, n, bytes.fromhex(rewrite_tree(o.hex(), parts[1:], fn)) if n == parts[0].encode() else o) for m, n, o in ents]
    else:
        ents = fn(ents)
    return raw_git(["hash-object", "-t", "tree", "-w", "--literally", "--stdin"], input=tree_bytes(ents)).decode().strip()


def raw_commit(tree, parents, message=b"", extra_headers=b"", before=b"", author=b"t <t@t>", committer=b"t <t@t>"):
    head = b"tree " + tree.encode() + b"\n" + b"".join(b"parent " + p.encode() + b"\n" for p in parents)
    head += before + b"author " + author + b" 1700000000 +0000\ncommitter " + committer + b" 1700000000 +0000\n" + extra_headers
    return raw_git(["hash-object", "-t", "commit", "-w", "--literally", "--stdin"], input=head + b"\n" + message).decode().strip()


class TestForgedObjects(unittest.TestCase):
    """T-6837 Fable r1: V compares the final tree OID and M's exact commit bytes, not a path dict or a parsed view."""

    def evil_blob(self):
        return raw_git(["hash-object", "-w", "--stdin"], input=b"EVIL attacker bytes\n").decode().strip()

    def evil_for(self, mode, oid):
        if mode != b"40000":
            return self.evil_blob()
        evil = self.evil_blob()  # a subtree: the expected one with engine/backend.py swapped for the attacker blob
        return rewrite_tree(oid.hex(), ["germinate", "engine"], lambda ents: [(m, n, bytes.fromhex(evil) if n == b"backend.py" else o) for m, n, o in ents])

    def dup_non_pin(self, parts, name):
        def fn(ents):
            out = []
            for m, n, o in ents:
                if n == name.encode():
                    out.append((m, n, bytes.fromhex(self.evil_for(m, o))))  # attacker object first, expected second
                out.append((m, n, o))
            return out
        return rewrite_tree(FX.tree_of(FX.m), parts, fn)

    def test_verify_refuses_duplicate_tree_entry(self):
        # a regression guard: the root-level subtree duplicate is caught incidentally by the subtree swap, not by the duplicate
        # check itself; the root-level FILE duplicate is test_verify_refuses_root_level_duplicate_file_entry
        for label, parts, name in (("root-level subtree entry (incidental: swapped subtree)", [], "tools"),
                                   ("nested non-pin file", ["tools", "germinate", "engine"], "backend.py")):
            with self.subTest(label):
                m = FX.commit_canonical(self.dup_non_pin(parts, name), FX.a, FX.b)
                v = refused(self, FX.a, m, FX.b, "more than once")
                self.assertFalse(v["ok"])

    def test_verify_refuses_root_level_duplicate_file_entry(self):
        """A duplicate of a ROOT-level file entry (the T-6837 rv2 must-fix): the attacker blob listed first, the expected entry second."""

        fx = Fixture(o_edit=other_file)  # probe-notes.txt is a plain root-level file of O, hence of M
        try:
            with mock.patch.dict(globals(), FX=fx):  # the raw-object helpers read the module-level FX
                evil = raw_git(["hash-object", "-w", "--stdin"], input=b"EVIL root bytes\n").decode().strip()
                self.assertIn(b"probe-notes.txt", [n for _, n, _ in tree_entries(fx.tree_of(fx.m))])
                for label, evil_mode in (("same-mode duplicate, attacker first", b"100644"), ("mode-variant duplicate (100755), attacker first", b"100755")):
                    def fn(ents, evil_mode=evil_mode):
                        out = []
                        for m, n, o in ents:
                            if n == b"probe-notes.txt":
                                out.append((evil_mode, n, bytes.fromhex(evil)))
                            out.append((m, n, o))
                        return out
                    with self.subTest(label):
                        m = fx.commit_canonical(rewrite_tree(fx.tree_of(fx.m), [], fn), fx.a, fx.b)
                        refused(self, fx.a, m, fx.b, "more than once", repo=fx.repo)
        finally:
            fx.close()

    def test_canonical_commit_of_the_good_tree_is_accepted(self):
        """The sanity control for every forge below: the canonical-commit helper does not itself trip a check."""

        self.assertEqual(V(FX.a, FX.commit_canonical(FX.tree_of(FX.m), FX.a, FX.b), FX.b)[0], 0)

    def test_verify_refuses_empty_tree_entry(self):
        # `ls-tree -r` never lists an empty subtree, so the path-level checks cannot see it: only the tree-oid gate refuses
        empty = raw_git(["hash-object", "-t", "tree", "-w", "--stdin"], input=b"").decode().strip()
        for label, parts in (("root", []), ("nested", ["tools", "germinate"])):
            with self.subTest(label):
                tree = rewrite_tree(FX.tree_of(FX.m), parts, lambda ents: ents + [(b"40000", b"zz-unreviewed", bytes.fromhex(empty))])
                v = refused(self, FX.a, FX.commit_canonical(tree, FX.a, FX.b), FX.b, "!= the expected tree")
                self.assertEqual(len(v["reasons"]), 1, v["reasons"])  # the oid gate is the ONLY refuser
                self.assertRegex(v["reasons"][0], r"^M's tree [0-9a-f]{40} != the expected tree [0-9a-f]{40}$")

    def test_tree_oid_gate_is_sole_refuser_of_a_duplicate(self):
        """With the ls-tree duplicate check off (ls_tree keeps one entry, the expected one), an evil-first duplicate
        committed with canonical bytes is STILL refused: by the tree-oid gate alone."""

        real = PGIT.ls_tree

        def lenient(clone, treeish):  # the DuplicateEntry raise path removed: a later duplicate silently overwrites
            out = PGIT.run(clone, "ls-tree", "-r", "-z", "--full-tree", treeish).stdout
            tree = {}
            for rec in out.split(b"\0"):
                if rec:
                    meta, _, path = rec.partition(b"\t")
                    mode, typ, oid = meta.decode().split(" ")
                    tree[path.decode("utf-8", "surrogateescape")] = (mode, typ, oid)
            return tree

        m = FX.commit_canonical(self.dup_non_pin(["tools", "germinate", "engine"], "backend.py"), FX.a, FX.b)
        with mock.patch.object(PGIT, "ls_tree", lenient):
            rc, v = V(FX.a, m, FX.b)
        self.assertEqual(rc, 1, v)
        self.assertEqual(len(v["reasons"]), 1, v["reasons"])
        self.assertIn("!= the expected tree", v["reasons"][0])
        self.assertIs(PGIT.ls_tree, real)

    def test_verify_refuses_tree_encodings_only_the_oid_gate_sees(self):
        """Trees that list the same paths, modes and blobs as the expected one but encode differently: a distinct tree oid."""

        sort_key = lambda e: e[1] + (b"/" if e[0] in (b"40000", b"040000") else b"")  # noqa: E731  (git's tree sort order)

        def zero_padded(ents):  # a subtree mode spelled 040000
            return [(b"040000" if m == b"40000" else m, n, o) for m, n, o in ents]

        def misordered(ents):  # the first two entries swapped: every path, mode and blob unchanged
            ents = sorted(ents, key=sort_key)
            return [ents[1], ents[0]] + ents[2:]

        for label, parts, fn in (("root: zero-padded subtree mode", [], zero_padded),
                                 ("nested: zero-padded subtree mode", ["tools"], zero_padded),
                                 # (a ROOT-level misorder is refused earlier, by the pin-path rename/retype check, not by the oid gate)
                                 ("nested: first two entries out of git sort order", ["tools", "germinate"], misordered)):
            with self.subTest(label):
                good = FX.tree_of(FX.m)
                tree = rewrite_tree(good, parts, fn)
                self.assertNotEqual(tree, good, "the forge must be a different tree object")
                refused(self, FX.a, FX.commit_canonical(tree, FX.a, FX.b), FX.b, "!= the expected tree")

    def test_verify_refuses_noncanonical_message(self):
        good = PGIT.run(FX.repo, "cat-file", "commit", FX.m).stdout
        head, _, msg = good.partition(b"\n\n")
        tree = FX.tree_of(FX.m)
        cases = {
            "extra trailer line": dict(message=msg + b"Reviewed-by: someone\n"),
            "changed body": dict(message=msg.replace(b"approved:", b"approved by me:")),
            "different encoding header": dict(message=msg, extra_headers=b"encoding ISO-8859-1\n"),
            "extra unknown header": dict(message=msg, extra_headers=b"x-evil smuggled\n"),
            "gpgsig header": dict(message=msg, extra_headers=b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n"),
            "non-utf8 message": dict(message=msg + b"\xff\xfe\n"),
            "message without its trailing newline": dict(message=msg[:-1]),
            "extra leading newline before the message": dict(message=b"\n" + msg),
            "extra header before author": dict(message=msg, before=b"x-before smuggled\n"),
            "mergetag header after committer": dict(message=msg, extra_headers=b"mergetag object " + FX.b.encode() + b"\n type commit\n"),
        }
        msg_needle, hdr_needle = "commit message is not the canonical", "commit headers are not exactly"
        needles = {"extra trailer line": msg_needle, "changed body": msg_needle, "different encoding header": hdr_needle,
                   "extra unknown header": hdr_needle, "gpgsig header": hdr_needle, "non-utf8 message": msg_needle,
                   "message without its trailing newline": msg_needle, "extra leading newline before the message": msg_needle,
                   "extra header before author": hdr_needle, "mergetag header after committer": hdr_needle}
        for label, kw in cases.items():
            with self.subTest(label):
                refused(self, FX.a, raw_commit(tree, (FX.a, FX.b), **kw), FX.b, needles[label])
        # the control: the same builder with the canonical bytes is accepted
        self.assertEqual(V(FX.a, raw_commit(tree, (FX.a, FX.b), message=msg), FX.b)[0], 0)

    def _canon(self):
        return PGIT.run(FX.repo, "cat-file", "commit", FX.m).stdout.partition(b"\n\n")[2], FX.tree_of(FX.m)

    def test_verify_refuses_nul_in_author_or_committer(self):
        msg, tree = self._canon()
        for who in ("author", "committer"):
            for part, ident in (("name", b"t\x00x <t@t>"), ("email", b"t <t\x00x@t>")):
                with self.subTest("%s %s" % (who, part)):
                    m = raw_commit(tree, (FX.a, FX.b), message=msg, **{who: ident})
                    refused(self, FX.a, m, FX.b, "commit headers are not exactly")

    def test_verify_refuses_cr_in_author_or_committer(self):
        msg, tree = self._canon()
        for who in ("author", "committer"):
            for part, ident in (("name", b"t\rx <t@t>"), ("email", b"t <t\rx@t>")):
                with self.subTest("%s %s" % (who, part)):
                    m = raw_commit(tree, (FX.a, FX.b), message=msg, **{who: ident})
                    refused(self, FX.a, m, FX.b, "commit headers are not exactly")

    def test_verify_refuses_author_name_not_approved(self):
        msg, tree = self._canon()
        m = raw_commit(tree, (FX.a, FX.b), message=msg, author=b"someone-else <t@t>")
        v = refused(self, FX.a, m, FX.b, "author name/email != the approved head's author")
        self.assertEqual(len(v["reasons"]), 1, v["reasons"])

    def test_verify_refuses_author_email_not_approved(self):
        msg, tree = self._canon()
        m = raw_commit(tree, (FX.a, FX.b), message=msg, author=b"t <other@t>")
        v = refused(self, FX.a, m, FX.b, "author name/email != the approved head's author")
        self.assertEqual(len(v["reasons"]), 1, v["reasons"])

    def test_verify_accepts_a_different_committer_and_timestamps(self):
        """The committer line is free (well-formedness only), and so are both timestamps."""

        msg, tree = self._canon()
        m = raw_commit(tree, (FX.a, FX.b), message=msg, committer=b"Some One Else <else@example.org>")
        self.assertEqual(V(FX.a, m, FX.b)[0], 0)


class TestMergeMainConfigIndependence(unittest.TestCase):
    def test_merge_main_child_independent_of_git_config(self):
        """The author seat's git config (signing on, a legacy encoding) must not change M's bytes: V never refuses its own child."""

        with tempfile.TemporaryDirectory(prefix="pin-merge-cfg-") as d:
            cfg = Path(d) / "gitconfig"
            cfg.write_text("[user]\n\tname = cfg-user\n\temail = cfg@cfg\n[commit]\n\tgpgSign = true\n[i18n]\n\tcommitEncoding = ISO-8859-1\n[gpg]\n\tprogram = /nonexistent-gpg\n")
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"}):
                m = PM.create_merge_commit(FX.repo, FX.a, FX.b)
                rc, v = V(FX.a, m, FX.b)
            raw = PGIT.run(FX.repo, "cat-file", "commit", m).stdout
        head = raw.split(b"\n\n", 1)[0]
        self.assertEqual(rc, 0, v)
        self.assertNotIn(b"\nencoding ", b"\n" + head)
        self.assertNotIn(b"gpgsig", head)
        self.assertEqual(raw.split(b"\n\n", 1)[1], PGIT.run(FX.repo, "cat-file", "commit", FX.m).stdout.split(b"\n\n", 1)[1])  # same message as under a clean config
        self.assertIn(b"\nauthor t <t@t> ", b"\n" + head)  # the author is the approved head's, not the seat's config
        self.assertIn(b"\ncommitter cfg-user <cfg@cfg> ", b"\n" + head)  # the committer is the only thing the config feeds

    def test_merge_main_child_takes_the_approved_authors_identity(self):
        """A committer (and an author env) that differ from A's author: M's author is still A's, V accepts it."""

        env = {"GIT_COMMITTER_NAME": "Some Committer", "GIT_COMMITTER_EMAIL": "c@c", "GIT_AUTHOR_NAME": "env-author",
               "GIT_AUTHOR_EMAIL": "env@a", "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z"}
        with mock.patch.dict(os.environ, env):
            m = PM.create_merge_commit(FX.repo, FX.a, FX.b)
            rc, v = V(FX.a, m, FX.b)
        head = PGIT.run(FX.repo, "cat-file", "commit", m).stdout.split(b"\n\n", 1)[0]
        self.assertEqual(rc, 0, v)
        self.assertIn(b"\nauthor t <t@t> ", b"\n" + head)
        self.assertNotIn(b" 978307200 ", head)  # A's date is not copied, nor is the env's: the author date is the current time
        self.assertIn(b"\ncommitter Some Committer <c@c> ", b"\n" + head)


class TestBuilderRefusesUnstorableAuthor(unittest.TestCase):
    """T-6921: git commit-tree strips/refuses some identities, so M could not carry A's exact author and V would refuse it.
    The builder refuses early, naming the field (never the raw bytes), before any commit object is written."""

    def _a_with(self, author):
        """A hand-made approved head: A's tree and parents, a stored author git itself would never write."""

        return raw_commit(FX.tree_of(FX.a), tuple(PGIT.parents(FX.repo, FX.a)), message=b"edit\n", author=author)

    def _commits(self):
        """Every commit object in the clone, reachable or not (merge-tree and the temp-index tree write trees and blobs, never a commit)."""

        out = raw_git(["cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"]).decode().split("\n")
        return sorted(ln for ln in out if ln.startswith("commit "))

    def test_odd_author_name_refused_early_naming_the_field(self):
        for label, author in (("quotes", b"'Foo' <t@t>"), ("leading space", b" Foo <t@t>"), ("trailing space", b"Foo  <t@t>"),
                              ("colon/comma/semicolon", b",;:Foo;: <t@t>"), ("control char", b"\x07Foo\x07 <t@t>")):
            with self.subTest(label):
                a = self._a_with(author)
                before = self._commits()
                with self.assertRaises(PM.Refusal) as cm:
                    PM.create_merge_commit(FX.repo, a, FX.b)
                self.assertIn("author name", str(cm.exception))
                self.assertNotIn("\x07", str(cm.exception))
                self.assertNotIn("Foo", str(cm.exception))
                self.assertEqual(self._commits(), before)  # refused before commit-tree: no commit object written

    def test_odd_author_email_refused_early_naming_the_field(self):
        a = self._a_with(b"t <'x@t'>")
        with self.assertRaises(PM.Refusal) as cm:
            PM.create_merge_commit(FX.repo, a, FX.b)
        self.assertIn("author email", str(cm.exception))
        self.assertNotIn("x@t", str(cm.exception))

    def test_name_empty_after_strip_or_empty_refused(self):
        for label, author in (("only quotes", b"'' <t@t>"), ("empty", b" <t@t>"), ("only spaces", b"   <t@t>")):
            with self.subTest(label):
                a = self._a_with(author)
                with self.assertRaises(PM.Refusal) as cm:
                    PM.create_merge_commit(FX.repo, a, FX.b)
                self.assertIn("author name", str(cm.exception))

    def test_normal_author_still_builds_a_child_v_accepts(self):
        a = self._a_with(b"Jane Q. Public-O'Neil <jane.q@example.org>")  # inner quote, dots, hyphen: git keeps them
        m = PM.create_merge_commit(FX.repo, a, FX.b)
        rc, v = V(a, m, FX.b)
        self.assertEqual(rc, 0, v)
        self.assertIn(b"\nauthor Jane Q. Public-O'Neil <jane.q@example.org> ", b"\n" + PGIT.run(FX.repo, "cat-file", "commit", m).stdout)


if __name__ == "__main__":
    unittest.main()
