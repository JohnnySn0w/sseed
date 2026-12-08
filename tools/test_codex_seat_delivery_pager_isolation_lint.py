"""T-6674 lint: tests must never launch the real codex_seat_delivery writer unisolated.

``codex_seat_delivery.py run`` pages the live mailbox (``/home/post-office/mailbox``)
through ``_mailbox_pager``.  The only sanctioned launch sites are
``_isolated_writer_argv`` / ``_run_isolated_supervisor`` in
``tools/test_codex_controller_appserver.py``, which redirect the pager to a
disposable sink.  Any other argv-shaped list/tuple literal that launches the
writer's ``run`` path in a test file fails here.

Recognised shapes naming the script: a string constant, ``str()``/``os.fspath()``
wrappers, ``/`` chains, ``Path``/``PurePath``/``PosixPath``/``PurePosixPath``
and ``os.path.join`` calls (last positional arg), ``.joinpath(...)`` (last
positional arg), ``.with_name(x)``, and ``+`` string concatenation.

Limit: indirect launches are not seen.  The supervisor path
(``harness/codex/appserver_supervise.py``, where the writer argv is built) and
the runtime-controller argv are only safe when rewritten by the fixture
(``--fixture-isolated-supervisor`` in the controller-launch fixture, which does
that rewrite today); this lint cannot verify that rewrite.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ALLOWED_FILE = "tools/test_codex_controller_appserver.py"
ALLOWED_FUNCTIONS = frozenset({"_isolated_writer_argv", "_run_isolated_supervisor"})
_SCRIPT_NAME = "codex_seat_delivery.py"
_MODULES = frozenset({"codex_seat_delivery", "tools.codex_seat_delivery"})


_PATH_CTORS = frozenset({"Path", "PurePath", "PosixPath", "PurePosixPath"})


def _is_path_call(node: ast.AST) -> bool:
    """A call that builds a path whose text is its last positional arg:
    ``Path(...)`` family, ``os.path.join(...)``, ``.joinpath(...)``, ``.with_name(x)``."""
    if not isinstance(node, ast.Call) or not node.args or node.keywords:
        return False
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id in _PATH_CTORS
    if not isinstance(fn, ast.Attribute):
        return False
    if fn.attr in ("joinpath", "with_name") or fn.attr in _PATH_CTORS:
        return True
    if fn.attr == "join":
        base = fn.value
        base_name = base.attr if isinstance(base, ast.Attribute) else (
            base.id if isinstance(base, ast.Name) else None)
        return base_name in ("path", "posixpath")
    return False


def _text(node: ast.expr):
    """Best-effort string value: constants, f-string tails, ``str()``/``os.fspath()``
    wrappers, ``/`` path chains (rightmost operand), path-building calls (last
    positional arg) and ``+`` concatenation."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        last = node.values[-1]
        if isinstance(last, ast.Constant) and isinstance(last.value, str):
            return last.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _text(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        return left + right if left is not None and right is not None else right
    if _is_path_call(node):
        return _text(node.args[-1])
    if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords:
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else (
            fn.attr if isinstance(fn, ast.Attribute) else None)
        if name in ("str", "fspath"):
            return _text(node.args[0])
    return None


def _names_script(node: ast.expr) -> bool:
    text = _text(node)
    return text is not None and text.endswith(_SCRIPT_NAME)


def _is_module_run_launch(elements) -> bool:
    texts = [_text(el) for el in elements]
    for index, text in enumerate(texts):
        if text == "-m" and index + 1 < len(texts) and texts[index + 1] in _MODULES:
            return "run" in texts[index + 2:]
    return False


def find_run_launches(source: str) -> list[tuple[int, str | None]]:
    """(lineno, enclosing function) of each place a test names the writer script.

    Flagged, whether or not ``run`` is visible (a variable may carry it):
    a ``codex_seat_delivery.py`` string (through ``str()``/``fspath()``/``/``/
    ``Path()``/``joinpath``/``with_name``/``+``) that is a list/tuple element, the
    right operand of a ``/`` or ``+``, or a path-building call;
    plus ``-m codex_seat_delivery ... run`` argv.  BARE string constants as set
    entries, dict keys or ``.endswith(...)`` arguments are not launches and are not
    flagged; the same positions built with ``/``, ``+`` or a path call ARE flagged
    (fail closed: rewrite the line to a bare constant).
    """
    found: set[tuple[int, str | None]] = set()

    def walk(node: ast.AST, func: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, (ast.List, ast.Tuple)):
            if any(_names_script(el) for el in node.elts) or _is_module_run_launch(node.elts):
                found.add((node.lineno, func))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            if _names_script(node):
                found.add((node.lineno, func))
        elif _is_path_call(node):
            if _names_script(node):
                found.add((node.lineno, func))
        for child in ast.iter_child_nodes(node):
            walk(child, func)

    walk(ast.parse(source), None)
    return sorted(found, key=lambda item: (item[0], item[1] or ""))


def violations(rel: str, source: str) -> list[str]:
    bad = []
    for lineno, func in find_run_launches(source):
        if rel == ALLOWED_FILE and func in ALLOWED_FUNCTIONS:
            continue
        bad.append(f"{rel}:{lineno} launches codex_seat_delivery.py run"
                   f" (in {func or 'module scope'})")
    return bad


def _scanned_files() -> list[Path]:
    files = sorted((REPO / "tools").glob("test_*.py"))
    files += sorted((REPO / "harness").glob("**/tests/*.py"))
    return [path for path in files if path != Path(__file__).resolve()]


class PagerIsolationLintTests(unittest.TestCase):
    PRE_BRANCH_LINE = (
        'p = subprocess.Popen([\n'
        '    sys.executable, str(REPO / "tools/codex_seat_delivery.py"), "run",\n'
        '    "--seat", "x"])\n'
    )

    def test_positive_synthetic_launches_are_flagged(self):
        for src in (
            'import subprocess\nsubprocess.Popen(["python3", "tools/codex_seat_delivery.py", "run", "--seat", "x"])\n',
            self.PRE_BRANCH_LINE,
            'p = [sys.executable, str(REPO / "tools" / "codex_seat_delivery.py"), "run"]\n',
            'W = REPO / "tools/codex_seat_delivery.py"\np = [sys.executable, str(W), "run"]\n',
            'p = [sys.executable, os.fspath(REPO / "tools" / "codex_seat_delivery.py")]\n',
            'p = [sys.executable, "tools/codex_seat_delivery.py", *["run"]]\n',
            'ARGV = ("python3", "-m", "codex_seat_delivery", "run")\n',
            'def helper():\n    return ["py", "-m", "tools.codex_seat_delivery", "--x", "run"]\n',
            'p = [sys.executable, Path("tools", "codex_seat_delivery.py"), "run"]\n',
            'W = Path("tools", "codex_seat_delivery.py")\np = [sys.executable, str(W), "run"]\n',
            'p = [sys.executable, pathlib.PurePosixPath("tools", "codex_seat_delivery.py")]\n',
            'p = [sys.executable, os.path.join("tools", "codex_seat_delivery.py"), "run"]\n',
            'W = os.path.join(D, "codex_seat_delivery.py")\np = [sys.executable, W]\n',
            'p = [sys.executable, str(REPO.joinpath("tools", "codex_seat_delivery.py")), "run"]\n',
            'W = REPO.joinpath("tools", "codex_seat_delivery.py")\np = [sys.executable, str(W), "run"]\n',
            'p = [sys.executable, "tools/" + "codex_seat_delivery.py", "run"]\n',
            'W = "tools/" + "codex_seat_delivery.py"\np = [sys.executable, W, "run"]\n',
            'p = [sys.executable, str(Path(__file__).with_name("codex_seat_delivery.py"))]\n',
            'W = Path(__file__).with_name("codex_seat_delivery.py")\np = [sys.executable, str(W)]\n',
        ):
            self.assertTrue(find_run_launches(src), src)
        outside = violations(
            "tools/test_other.py", 'X = ["python3", "codex_seat_delivery.py", "run"]\n')
        self.assertEqual(len(outside), 1)
        elsewhere = violations(
            ALLOWED_FILE, 'def other():\n    return ["python3", "codex_seat_delivery.py", "run"]\n')
        self.assertEqual(len(elsewhere), 1)

    # Verbatim launch from 63b29afc53^:tools/test_codex_controller_appserver.py:791-796
    # (the unisolated writer launch that paged Recovery's live mailbox). Committed as a
    # string rather than read via `git show`: gated_merge squash-merges and deletes the
    # branch, so that revision becomes unreachable and a git lookup would turn into a
    # permanent CI skip (T-6674 delta review).
    INCIDENT_LAUNCH = (
        'proc = subprocess.Popen([\n'
        '    sys.executable, str(REPO / "tools/codex_seat_delivery.py"), "run",\n'
        '    "--state-dir", str(path.parent), "--sock", str(sock), "--seat", persona,\n'
        '    "--sandbox", "danger-full-access", "--approval-policy", "never",\n'
        '    "--model", "gpt-fake", "--cwd", str(self.binding.launch_cwd),\n'
        '    "--account-email", "watchman@example.test",\n'
        '])\n'
    )

    def test_incident_launch_line_is_flagged(self):
        self.assertTrue(find_run_launches(self.INCIDENT_LAUNCH))

    def test_negative_synthetic_sources_pass(self):
        for src in (
            'X = ["python3", "-m", "codex_seat_delivery", "--help"]\n',
            'assert "codex_seat_delivery.py" in " ".join(argv)\n',
            'ok = any(str(p).endswith("/tools/codex_seat_delivery.py") for p in argv)\n',
            'S = {"tools/codex_seat_delivery.py", "other"}\n',
            'D = {"tools/codex_seat_delivery.py": 1}\n',
            'FAKE = b"python3\\0codex_seat_delivery.py\\0run\\0"\n',
            'X = ["run", "other_tool.py"]\n',
            'X = [Path("tools", "other.py"), REPO.joinpath("tools", "other.py")]\n',
            'X = ["x" + "y.py", Path(__file__).with_name("other.py")]\n',
            'X = os.path.join("tools", "other.py")\n',
            'ok = p.endswith(Path("a", "b.py").name)\n',
        ):
            self.assertEqual(find_run_launches(src), [], src)
        allowed = violations(
            ALLOWED_FILE,
            'def _isolated_writer_argv():\n    return ["py", "codex_seat_delivery.py", "run"]\n')
        self.assertEqual(allowed, [])

    def test_no_test_launches_the_writer_outside_the_isolated_helpers(self):
        bad: list[str] = []
        for path in _scanned_files():
            rel = path.relative_to(REPO).as_posix()
            bad += violations(rel, path.read_text(encoding="utf-8"))
        self.assertEqual(bad, [], (
            "tests must not launch codex_seat_delivery.py run directly: it pages the live "
            "/home/post-office/mailbox. Build the argv with _isolated_writer_argv() in "
            "tools/test_codex_controller_appserver.py (pager redirected to a test sink)."
        ))


if __name__ == "__main__":
    unittest.main()
