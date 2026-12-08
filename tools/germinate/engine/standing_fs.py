"""The standing tree's filesystem half (T-6738 / T-6167 F5). THE ONLY module that touches the tree.

Recovery D15 co-signs this file (conditions C1-C6, T-6738 note 2026-11-16T16:58Z). Layout (ORG-080 gate-tree class)::

    <root>/                       anchor:anchor 0755   (production: /var/lib/pantheon-germinate/standing)
      <instance>/                 anchor:anchor 0755
        <scope>/                  anchor:anchor 0755   system | seat-<account>
          <component>/            <writer uid>  0755   no g/o-write, no special bits  (the LEAF)
            standing.json         <writer uid>  0644   regular, nlink 1, <= MAX_BYTES

* ``read_projection`` (runs as ANY uid): walks from ``cfg.walk_from`` (production ``/``) through ``openat`` fds
  with O_NOFOLLOW, requiring every ancestor to be anchor-owned and free of group/other write and special bits
  (C3); opens the file O_NOFOLLOW|O_NONBLOCK, fstats the FD and requires S_ISREG, nlink 1, mode 0644 and
  the expected writer as owner, then a byte-capped read (C1); cross-checks the body (C4: writer_uid equals the
  owner; C6: writer_account equals the resolved account, so a reused uid does not inherit a stale file).
  Any failure is ``stale`` (forward) or ``maybe-installed`` (reverse, C2): an unknown never stands in for "no".
  There is no max-age check: standing does not decay with time.
* ``publish_projection`` (runs as the WRITER uid): verifies the same chain and that it owns the leaf, then
  temp + fsync + rename inside the leaf fd.
* ``ensure_leaf`` (runs as root at bootstrap): lays missing anchor-owned directories and the leaf only,
  through fds; chowns and chmods only a leaf it just created; never descends into a leaf, never repairs a
  wrong-owner or wrong-mode leaf (it refuses), never deletes (C5).
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from typing import Any, Mapping

from tools.germinate.engine import standing as S
from tools.germinate.engine.run_state import RunStateError, encode_segment
from tools.germinate.planner_sandbox.wal import canonical_json_bytes, load_canonical_json

FORWARD = S.FORWARD
REVERSE = S.REVERSE

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_UNSAFE_BITS = 0o7022  # setuid, setgid, sticky, group-write, other-write


class _Missing(S.StandingError):
    """A path component does not exist (distinct from a refused one)."""


def _segments(*names: str) -> list[str]:
    try:
        return [encode_segment(n) for n in names]
    except RunStateError as exc:
        raise S.StandingError(str(exc)) from None


def _open_dir(name: str | Path, dir_fd: int | None = None) -> int:
    try:
        return os.open(name, _DIR, dir_fd=dir_fd)
    except FileNotFoundError:
        raise _Missing(f"{name} does not exist") from None
    except OSError as exc:
        raise S.StandingError(f"{name} is not a plain directory: {exc.strerror}") from None


def _check_ancestor(fd: int, anchor_uid: int, name: str | Path) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != anchor_uid or st.st_mode & _UNSAFE_BITS:
        raise S.StandingError(
            f"ancestor {name} is not an anchor-owned (uid {anchor_uid}) directory without group/other write or special bits"
        )


def _check_leaf(fd: int, writer_uid: int, name: str | Path) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise S.StandingError(f"leaf {name} is not a directory")
    if st.st_uid != writer_uid:
        raise S.StandingError(f"leaf {name} is owned by uid {st.st_uid}, not the expected writer uid {writer_uid}")
    if st.st_mode & _UNSAFE_BITS:
        raise S.StandingError(f"leaf {name} has group/other write or special bits (mode {stat.S_IMODE(st.st_mode):04o})")


def _relative_parts(cfg: S.StandingConfig, names: list[str]) -> list[str]:
    try:
        base = list(cfg.root.relative_to(cfg.walk_from).parts)
    except ValueError:
        raise S.StandingError(f"standing root {cfg.root} is not below the walk root {cfg.walk_from}") from None
    return base + names


def _walk(cfg: S.StandingConfig, parts: list[str], leaf_mode: int | None = None) -> int:
    """Open ``walk_from`` then each of ``parts`` (all must be verified ancestors); return the last fd. The
    caller closes it. Every intermediate fd is closed here. With ``leaf_mode`` (T-6808) the LAST part is not
    held to the ancestor rule but must be an anchor-owned directory whose permission bits equal ``leaf_mode``."""

    fd = _open_dir(cfg.walk_from)
    try:
        _check_ancestor(fd, cfg.anchor_uid, cfg.walk_from)
        for i, part in enumerate(parts):
            nxt = _open_dir(part, fd)
            os.close(fd)
            fd = nxt
            if leaf_mode is not None and i == len(parts) - 1:
                st = os.fstat(fd)
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != cfg.anchor_uid or stat.S_IMODE(st.st_mode) != leaf_mode:
                    raise S.StandingError(
                        f"leaf {part} is uid {st.st_uid} mode {stat.S_IMODE(st.st_mode):04o}, "
                        f"expected anchor uid {cfg.anchor_uid} mode {leaf_mode:04o}"
                    )
            else:
                _check_ancestor(fd, cfg.anchor_uid, part)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_verified_dir(cfg: S.StandingConfig, *names: str, leaf_mode: int | None = None) -> int:
    """T-6808: open ``<cfg.root>/<names...>`` with every ancestor verified by the standing tree's anchor rules
    (anchor-owned, no group/other write, no special bits, no symlinks) and return the last directory's fd; the
    caller closes it. By default the last directory is held to the ancestor rule too; with ``leaf_mode`` it
    must instead be anchor-owned with exactly that permission bits (the shared gate leaf, 1777). A missing or
    refused component raises ``StandingError``. The shared gate tree's reader reuses this, so there is one
    chain check."""

    return _walk(cfg, _relative_parts(cfg, _segments(*names)), leaf_mode)


def _read_capped(fd: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while size <= S.MAX_BYTES:
        chunk = os.read(fd, S.MAX_BYTES + 1 - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    data = b"".join(chunks)
    if len(data) > S.MAX_BYTES:
        raise S.StandingError(f"standing file is larger than {S.MAX_BYTES} bytes")
    return data


def _read_body(cfg: S.StandingConfig, writer: S.Writer, instance: str, scope: str, component: str) -> dict[str, Any]:
    names = _segments(instance, scope, component)
    parts = _relative_parts(cfg, names)
    anc = _walk(cfg, parts[:-1])
    try:
        leaf = _open_dir(parts[-1], anc)
    finally:
        os.close(anc)
    try:
        _check_leaf(leaf, writer.uid, parts[-1])
        try:
            fd = os.open(S.FILE_NAME, _FILE, dir_fd=leaf)
        except FileNotFoundError:
            raise _Missing("standing.json does not exist") from None
        except OSError as exc:
            raise S.StandingError(f"standing.json cannot be opened: {exc.strerror}") from None
        try:
            st = os.fstat(fd)  # C1: the FD, never the path
            if not stat.S_ISREG(st.st_mode):
                raise S.StandingError("standing.json is not a regular file")
            if st.st_nlink != 1:
                raise S.StandingError(f"standing.json has {st.st_nlink} links")
            if st.st_uid != writer.uid:
                raise S.StandingError(f"standing.json owner uid {st.st_uid} is not the expected writer uid {writer.uid}")
            if stat.S_IMODE(st.st_mode) != S.FILE_MODE:
                raise S.StandingError(f"standing.json mode {stat.S_IMODE(st.st_mode):04o} is not {S.FILE_MODE:04o}")
            data = _read_capped(fd)
        finally:
            os.close(fd)
    finally:
        os.close(leaf)
    try:
        body = load_canonical_json(data, max_bytes=S.MAX_BYTES)
    except Exception as exc:  # noqa: BLE001 -- every unreadable body refuses
        raise S.StandingError(f"standing.json is not canonical JSON: {exc}") from None
    S.validate_body(body)
    if (body["instance"], body["component"], body["scope"]) != (instance, component, scope):
        raise S.StandingError("projection tuple does not equal the path tuple")
    if body["writer_uid"] != st.st_uid:
        raise S.StandingError(f"projection writer_uid {body['writer_uid']} does not equal the file owner {st.st_uid}")
    if body["writer_account"] != writer.account:
        raise S.StandingError(f"projection writer_account {body['writer_account']!r} is not the current account {writer.account!r} of that uid")
    return body


def read_projection(
    cfg: S.StandingConfig,
    instance: str,
    scope: str,
    component: str,
    *,
    direction: str = FORWARD,
    current_digest: str | None = None,
) -> S.StandingResult:
    """The published standing of ``component`` in ``scope``. Never raises on a bad tree: it answers fail-closed."""

    reverse = direction == REVERSE
    if direction not in (FORWARD, REVERSE):
        raise ValueError(f"direction {direction!r}")
    unknown = S.StandingResult("maybe-installed" if reverse else "stale")
    writer = cfg.resolve(component, scope)
    if writer is None:
        return S.StandingResult("maybe-installed" if reverse else "absent", f"no writer resolves for {component} in {scope}")
    try:
        body = _read_body(cfg, writer, instance, scope, component)
    except _Missing as exc:
        return S.StandingResult("maybe-installed" if reverse else "absent", str(exc))
    except (S.StandingError, OSError) as exc:
        return S.StandingResult(unknown.kind, f"standing projection refused: {exc}")
    standing = body["standing"]
    if reverse:
        return S.StandingResult("none" if standing == "absent" else "maybe-installed", body["detail"], body)
    if standing == "absent":
        return S.StandingResult("absent", body["detail"], body)
    if standing != "ok":
        return S.StandingResult("stale", body["detail"] or f"published standing is {standing}", body)
    if current_digest is not None and body["contract_digest"] != current_digest:
        return S.StandingResult(
            "stale",
            f"install run {body['install_run_id']} was made under contract {body['contract_digest'][:19]}, current is {current_digest[:19]}",
            body,
        )
    if cfg.current_bound is not None:
        try:
            want = cfg.current_bound(component, scope)
        except Exception as exc:  # noqa: BLE001 -- cannot compute the live digest: refuse, never skip (T-6809)
            return S.StandingResult("stale", f"standing projection refused: cannot compute the current bound digests ({exc}); forward: refuse", body)
        if want is not None and dict(want) != dict(body["bound"]):
            return S.StandingResult("stale", "install was made under a different manifest than the current one (bound digests differ)", body)
    return S.StandingResult("ok", "", body)


def publish_projection(cfg: S.StandingConfig, body: Mapping[str, Any]) -> None:
    """Write ``body`` as the leaf's standing.json. Runs as the writer uid; raises StandingError when it may not."""

    S.validate_body(body)
    instance, scope, component = body["instance"], body["scope"], body["component"]
    writer = cfg.resolve(component, scope)
    if writer is None or body["writer_uid"] != writer.uid or body["writer_account"] != writer.account:
        raise S.StandingError("projection writer is not the resolved writer of this component")
    if os.geteuid() != writer.uid:
        raise S.StandingError(f"this process (uid {os.geteuid()}) is not the writer uid {writer.uid}")
    try:
        data = canonical_json_bytes(dict(body), max_bytes=S.MAX_BYTES)
    except Exception as exc:  # noqa: BLE001
        raise S.StandingError(f"projection cannot be encoded: {exc}") from None
    parts = _relative_parts(cfg, _segments(instance, scope, component))
    anc = _walk(cfg, parts[:-1])
    try:
        leaf = _open_dir(parts[-1], anc)
    except _Missing:
        raise S.StandingError("the leaf has not been laid (engine.standing-tree.ensure)") from None
    finally:
        os.close(anc)
    tmp = f".standing.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        _check_leaf(leaf, writer.uid, parts[-1])
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, S.FILE_MODE, dir_fd=leaf)
        try:
            os.fchmod(fd, S.FILE_MODE)  # the umask must not decide the mode
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, S.FILE_NAME, src_dir_fd=leaf, dst_dir_fd=leaf)
        os.fsync(leaf)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=leaf)
        except OSError:
            pass
        raise
    finally:
        os.close(leaf)


def _ensure_anchor_dir(parent_fd: int, name: str, anchor_uid: int) -> int:
    try:
        os.mkdir(name, S.DIR_MODE, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        created = False
    fd = _open_dir(name, parent_fd)
    try:
        if created:
            os.fchmod(fd, S.DIR_MODE)  # the umask must not decide the mode
        _check_ancestor(fd, anchor_uid, name)
        return fd
    except BaseException:
        os.close(fd)
        raise


def ensure_leaf(cfg: S.StandingConfig, instance: str, scope: str, component: str, writer_uid: int) -> None:
    """Lay ``<root>/<instance>/<scope>/<component>/`` owned by ``writer_uid`` (C5). Idempotent.

    Only a leaf created HERE is chowned/chmodded, through its own fd. An existing leaf is verified, never
    repaired: a wrong owner, mode or type refuses. Nothing under a leaf is read, listed or changed. Nothing
    is deleted. Residual: a crash between mkdir and fchown leaves an empty root-owned leaf, which the next
    run refuses as wrong-owner for the operator to remove (fail closed, never auto-repaired).
    """

    names = _segments(instance, scope, component)
    root_parts = _relative_parts(cfg, [])
    # T-7445: walk the root's ancestors that exist (each verified), then LAY any missing remainder of the
    # root chain the same way as <root> itself, so a fresh host's /var/lib/pantheon-germinate is created
    # anchor-owned 0755 rather than refusing. An existing component is verified, never repaired.
    fd = _open_dir(cfg.walk_from)
    try:
        _check_ancestor(fd, cfg.anchor_uid, cfg.walk_from)
        i = 0
        while i < len(root_parts) - 1:
            try:
                nxt = _open_dir(root_parts[i], fd)
            except _Missing:
                break
            os.close(fd)
            fd = nxt
            _check_ancestor(fd, cfg.anchor_uid, root_parts[i])
            i += 1
    except BaseException:
        os.close(fd)
        raise
    try:
        for name in root_parts[i:] + names[:-1]:
            nxt = _ensure_anchor_dir(fd, name, cfg.anchor_uid)
            os.close(fd)
            fd = nxt
        leaf_name = names[-1]
        try:
            os.mkdir(leaf_name, S.DIR_MODE, dir_fd=fd)
            created = True
        except FileExistsError:
            created = False
        leaf = _open_dir(leaf_name, fd)
        try:
            if created:
                os.fchown(leaf, writer_uid, -1)
                os.fchmod(leaf, S.DIR_MODE)
            _check_leaf(leaf, writer_uid, leaf_name)
        finally:
            os.close(leaf)
    finally:
        os.close(fd)


def verify_run_state_private(path: Path, *, anchor_uid: int = 0) -> None:
    """C3: ``run-state/`` is 0700 at its OWN level (its parent ``germinate/`` is 0755 so the tree is traversable)."""

    fd = _open_dir(path)
    try:
        st = os.fstat(fd)
        if st.st_uid != anchor_uid or stat.S_IMODE(st.st_mode) != 0o700:
            raise S.StandingError(f"{path} is not a mode-0700 directory owned by uid {anchor_uid}")
    finally:
        os.close(fd)
