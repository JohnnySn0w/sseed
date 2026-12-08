"""Generator-emitted: T-1677/T-1688 expected-failures skip consumer.

Reads bugs/seed-own-suite-expected-failures.manifest.json (sibling to this
file, since this conftest.py sits at the seed root) and SKIPS (not xfail —
xfail still executes the test body, which would ERROR on missing CLEAR-set
data rather than being cleanly skipped) every collected test item matching a
manifest target, at module, module+class or (T-5486) single-test granularity. Silently a no-op if
the manifest is absent, unreadable, or malformed — including valid JSON with
the WRONG SHAPE (e.g. a top-level array instead of an object, or a
"classes": null) — a fork that deletes, never regenerates, or somehow ships
a broken manifest gets the full un-skipped failure set back, never a crash.
Every manifest-processing step is defensively shape-checked, and the whole
pass is additionally wrapped so ANY unexpected exception degrades to a
no-op rather than a pytest INTERNALERROR (which would be worse than the
failures this file exists to paper over — this runs unattended in forks).

NOTE: module matching uses item.nodeid's first "::"-segment, which pytest
reports relative to its ROOTDIR. This assumes pytest is invoked from the seed
root (`pytest tools -q`) — invoking pytest from INSIDE tools/ changes rootdir
and drops the "tools/" prefix from nodeids, so the manifest's
"tools/test_....py"-shaped targets won't match and nothing will be skipped
(fails open silently, same posture as an absent manifest, not an error).

SECOND NOTE, and read it before relying on this file (T-1981): this hook binds
under pytest ONLY, because unittest never reads a conftest.py — and the seed
documents `python3 -m unittest discover tools` as its runner and ships no
.github/ at all. So in a stock seed there is no invocation that reaches this
file unless a user reaches for pytest themselves. It is not dead code (a fork
that adds CI, or any pytest user, gets the curated view), but it is NOT the
path most seed users take, and it must never be assumed to be running. The
honest baseline is stated in tools/README.md instead. An earlier revision of
this docstring asserted "as CI does" — there is no seed CI; that claim was
inherited from the upstream repo, where `python -m pytest tools/ -q` genuinely
does run in .github/workflows/ci.yml.

Regenerated verbatim on every seed build (tools/neutralize_seed.py in the
upstream pantheon-config repo); do not hand-edit — changes are overwritten on
the next refresh.
"""
import json
from pathlib import Path

import pytest

_MANIFEST_REL = "bugs/seed-own-suite-expected-failures.manifest.json"


def _load_manifest():
    # T-7376: active only at a seed root (a tools/ dir beside it); inert anywhere else.
    if not (Path(__file__).parent / "tools").is_dir():
        return None
    manifest_path = Path(__file__).parent / _MANIFEST_REL
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _build_module_targets(manifest):
    module_targets = {}
    classes = manifest.get("classes")
    if not isinstance(classes, list):
        return module_targets
    for cls in classes:
        if not isinstance(cls, dict):
            continue
        class_id = cls.get("id", "?")
        targets = cls.get("targets")
        if not isinstance(targets, list):
            continue
        for target in targets:
            if not isinstance(target, dict):
                continue
            module = target.get("module")
            if not module:
                continue
            module_targets.setdefault(module, []).append(
                (target.get("test_class"), target.get("test"), class_id))
    return module_targets


def _skip_expected_failures(items):
    manifest = _load_manifest()
    if not manifest:
        return

    module_targets = _build_module_targets(manifest)
    if not module_targets:
        return

    for item in items:
        module_part = item.nodeid.split("::", 1)[0]
        targets = module_targets.get(module_part)
        if not targets:
            continue
        item_cls = getattr(item, "cls", None)
        cls_name = item_cls.__name__ if item_cls is not None else None
        test_name = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
        for test_class, test, class_id in targets:
            if test_class is not None and test_class != cls_name:
                continue
            if test is not None and test != test_name:
                continue
            reason = (
                f"expected failure per {_MANIFEST_REL} (T-1677): class {class_id}"
                + (f", {test_class}" if test_class else "")
                + (f"::{test}" if test else "")
            )
            item.add_marker(pytest.mark.skip(reason=reason))
            break


def _unimportable_modules(manifest):
    """T-7376: module targets of a class marked "unimportable" (the module imports a file the
    publication boundary excludes). They cannot be collected, so they are not collected.
    Returns {relative path: (class id, is_directory)}.

    T-7446: a broken conftest.py cannot be ignored as a file (pytest imports a conftest before it
    asks the ignore hook about it), so its whole directory is ignored instead."""
    out = {}
    for cls in manifest.get("classes") or []:
        if not isinstance(cls, dict) or cls.get("unimportable") is not True:
            continue
        for target in cls.get("targets") or []:
            if (isinstance(target, dict) and isinstance(target.get("module"), str)
                    and target["module"].endswith(".py")
                    and "test_class" not in target and "test" not in target):
                module = target["module"]
                if Path(module).name == "conftest.py":
                    parent = Path(module).parent.as_posix()
                    if parent == ".":
                        continue   # T-7480: a root conftest.py would name the whole root; refused
                    out[parent] = (cls.get("id", "?"), True)
                else:
                    out[module] = (cls.get("id", "?"), False)
    return out


_IGNORED = set()   # {(relative path, class id, is_directory)}; a set, pytest may ask about one path twice


def pytest_ignore_collect(collection_path, config):
    try:
        manifest = _load_manifest()
        if not manifest:
            return None
        rel = Path(collection_path).resolve().relative_to(Path(__file__).parent.resolve()).as_posix()
        hit = _unimportable_modules(manifest).get(rel)
        if hit is None:
            return None
        class_id, is_directory = hit
        # a directory that merely has a .py name must not be ignored as if it were the module
        # T-7480: a conftest target is only a reason to drop its directory while the conftest.py
        # is really there; a stale target must not take a healthy directory out of collection
        path = Path(collection_path)
        if is_directory:
            if not (path.is_dir() and (path / "conftest.py").is_file()):
                return None
        elif not path.is_file():
            return None
        _IGNORED.add((rel, class_id, bool(is_directory)))
        return True
    except Exception:
        return None


def _is_xdist_worker(config):
    return hasattr(config, "workerinput")


def pytest_sessionfinish(session, exitstatus):
    # T-7446: under xdist the workers collect, so each hands what it ignored to the controller.
    try:
        if _is_xdist_worker(session.config):
            session.config.workeroutput["seed_not_collected"] = sorted(list(i) for i in _IGNORED)
    except Exception:
        pass


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    try:
        for entry in (getattr(node, "workeroutput", None) or {}).get("seed_not_collected", []):
            # tolerate an older worker's 2-item entries (is_directory unknown -> module)
            _IGNORED.add((entry[0], entry[1], bool(entry[2]) if len(entry) > 2 else False))
    except Exception:
        pass


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    # the controller (or a plain run) prints once; a worker has no report of its own
    if _IGNORED and not _is_xdist_worker(config):
        # T-7480: a dropped DIRECTORY (a broken conftest.py) is counted apart, so it is loud.
        # T-7489 (3): judged by the is_directory flag (a directory named pkg.py/ is a directory),
        # and each dropped directory is NAMED, so a stale target over a healthy one is visible.
        dirs = sorted({rel for rel, _, is_dir in _IGNORED if is_dir})
        counts = f"{len(_IGNORED) - len(dirs)} module(s) not collected"
        if dirs:
            counts += f", {len(dirs)} DIRECTORY(IES) not collected ({', '.join(dirs)})"
        terminalreporter.write_line(
            f"{counts}: expected failures per {_MANIFEST_REL} "
            f"(classes: {', '.join(sorted({c for _, c, _ in _IGNORED}))})")


def pytest_collection_modifyitems(config, items):
    # Belt+braces: shape-checking in _load_manifest/_build_module_targets
    # already covers the known malformed-JSON cases; this outer guard is the
    # backstop for anything unforeseen. A manifest-processing crash must
    # never escalate to a pytest INTERNALERROR (zero tests run) — that is
    # strictly worse than leaving the un-skipped failures un-skipped.
    try:
        _skip_expected_failures(items)
    except Exception:
        return
