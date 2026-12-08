"""Effect-incapable observation adapters for component Health1 providers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import string
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from tools import mailbox_onboard
from tools._organ_lifecycle import CommandResult
from tools.checkout_spec import CheckoutSpec
from tools.germinate.components import mailbox_legacy
from tools.germinate.components import watch as watch_component
from tools.germinate.components.health1_provider import ObservationDeadline, ObservationTimedOut
from tools.germinate.host_substrate import ports as host_ports
from tools.repo_reconciler import same_remote_identity


PC_LOGICAL_REPO = "pantheon-config"
PC_REPO_HANDLER = "pantheon-config-repo"
PC_LOCAL_HANDLER = "pantheon-config-local"
PC_HOOKS_PATH = ".githooks"
PC_HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push")
PC_MANIFEST_MAX_BYTES = 1 << 20


def _pc_norm(url: str | None) -> str:
    return (url or "").rstrip("/").removesuffix(".git")


def _pc_hooks_path_is_own(value: object, toplevel: str) -> tuple[bool, str]:
    if not isinstance(value, str) or not value:
        return False, "not a path"
    path = value if os.path.isabs(value) else os.path.join(toplevel, value)
    real = os.path.realpath(path)
    expected = os.path.join(os.path.realpath(toplevel), PC_HOOKS_PATH)
    if real != expected:
        return False, f"resolves to {real}, not {expected}"
    if not os.path.isdir(real):
        return False, "not an existing directory"
    return True, "own"


def _pc_manifest_validity(text: str) -> tuple[bool, str]:
    import tempfile
    from tools import agent_role_map as role_map

    with tempfile.TemporaryDirectory(prefix="germinate-health-manifest-") as tmp:
        path = Path(tmp) / "instance.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            role_map._load_membership_projection(path)
        except role_map.MembershipSourceMissing as exc:
            return False, str(exc).replace(str(path), "instance.yaml")
        finally:
            role_map._MANIFEST_CACHE.pop(os.path.abspath(path), None)
    return True, ""


class TimedCommandRunner(Protocol):
    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult: ...


class DeadlineCommandRunner:
    def __init__(self, runner: TimedCommandRunner, deadline: ObservationDeadline) -> None:
        self._runner = runner
        self._deadline = deadline
        self.records: list[tuple[tuple[str, ...], CommandResult]] = []

    def run(self, argv: Sequence[str]) -> CommandResult:
        self._deadline.checkpoint()
        result = self._runner.run(tuple(argv), timeout=self._deadline.remaining())
        self._deadline.checkpoint()
        if not isinstance(result, CommandResult):
            raise TypeError("timed command runner returned an invalid result")
        self.records.append((tuple(argv), result))
        return result


class SubprocessTimedCommandRunner:
    """Read-only subprocess runner whose every invocation is deadline bounded."""

    @staticmethod
    def _pass_fds(argv: Sequence[str]) -> tuple[int, ...]:
        descriptors = set()
        for value in argv:
            text = str(value)
            if not text.startswith("/proc/self/fd/"):
                continue
            token = text.removeprefix("/proc/self/fd/").split("/", 1)[0]
            if token.isdigit():
                descriptors.add(int(token))
        return tuple(sorted(descriptors))

    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ObservationTimedOut("no observation time remains")
        env = os.environ.copy()
        # Even inspection-only Git commands may opportunistically refresh and rewrite
        # .git/index.  Health observation is effect-incapable, so suppress every optional
        # Git lock; non-Git commands ignore this variable.
        env["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            # A checkout observer may bind a mutable pathname to an already-open directory
            # descriptor and address it through /proc.  Keep only those explicit descriptors
            # across exec; every unrelated descriptor remains closed.
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
                pass_fds=self._pass_fds(argv),
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise ObservationTimedOut(f"observation command timed out: {argv[0]}") from exc
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


class HostSubstrateObservationAdapter:
    def __init__(self, manifest, runner: TimedCommandRunner) -> None:
        self._manifest = manifest
        self._runner = runner

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        runner = DeadlineCommandRunner(self._runner, deadline)
        subjects = {}
        # T-7827: never a template's or a static unit's enabled: (real systemd refuses / answers static; both raise).
        for subject in sorted(host_ports.readable_subjects(self._manifest)):
            deadline.checkpoint()
            results = [runner.run(argv) for argv in host_ports.observe_argv(subject)]
            subjects[subject] = host_ports.parse_observation(subject, results)
            deadline.checkpoint()
        return {"host-substrate": {"subjects": subjects}}


class MailboxObservationStateReader(Protocol):
    def load(self) -> Mapping[str, object]: ...


class JsonMailboxObservationStateReader:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def load(self) -> Mapping[str, object]:
        try:
            if self._path.is_symlink() or not self._path.is_file() or self._path.stat().st_size > (1 << 20):
                raise ValueError("durable mailbox state is missing, not regular, or oversized")
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"durable mailbox state is unreadable: {exc}") from None
        if not isinstance(value, dict) or value.get("schema") != 1:
            raise ValueError("durable mailbox state has an unsupported schema")
        installed, managed = value.get("installed"), value.get("managed_wake")
        if not isinstance(installed, list) or not all(isinstance(item, str) for item in installed):
            raise ValueError("durable mailbox installed targets are malformed")
        if not isinstance(managed, list) or not all(isinstance(item, str) for item in managed):
            raise ValueError("durable mailbox managed wake attestations are malformed")
        attestation = value.get("attestation")
        if attestation is not None and not isinstance(attestation, dict):
            raise ValueError("durable mailbox attestation is malformed")
        return {
            "schema": 1,
            "installed": sorted(set(installed)),
            "managed_wake": sorted(set(managed)),
            "attestation": attestation,
        }


class MailboxObservationAdapter:
    def __init__(self, ctx, bindings, runner: TimedCommandRunner, host_identity,
                 state_reader: MailboxObservationStateReader, *, euid: Callable[[], int]) -> None:
        self._ctx = ctx
        self._bindings = tuple(bindings)
        self._runner = runner
        self._host_identity = host_identity
        self._state_reader = state_reader
        self._euid = euid

    @staticmethod
    def _sha(value: object) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _ordinary_directory(path: Path) -> tuple[bool, os.stat_result | None]:
        try:
            result = path.lstat()
        except FileNotFoundError:
            return False, None
        return stat.S_ISDIR(result.st_mode) and not stat.S_ISLNK(result.st_mode), result

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        deadline.checkpoint()
        state = self._state_reader.load()
        deadline.checkpoint()
        runner = DeadlineCommandRunner(self._runner, deadline)

        group_exists = bool(self._host_identity.group_exists(self._ctx.mailbox_group))
        hub_owner_exists = bool(self._host_identity.user_exists(self._ctx.hub_owner))
        hub_root_exists, _hub_stat = self._ordinary_directory(self._ctx.mailbox_hub)
        deadline.checkpoint()

        checks = mailbox_legacy.verify_bindings(
            self._ctx, self._bindings, runner, self._host_identity
        )
        deadline.checkpoint()
        report = [
            {"persona": row.persona, "name": row.name, "ok": row.ok, "detail": row.detail}
            for row in checks
        ]
        managed = frozenset(state["managed_wake"])
        maildirs: dict[str, object] = {}
        units: dict[str, object] = {}
        acl_text: dict[str, str] = {}
        record_by_argv = {argv: result for argv, result in runner.records}
        for binding in self._bindings:
            deadline.checkpoint()
            path = self._ctx.mailbox_hub / binding.persona
            present, result = self._ordinary_directory(path)
            if result is None:
                maildirs[binding.persona] = {"present": False, "kind": "absent", "owned": True}
            else:
                maildirs[binding.persona] = {
                    "present": present,
                    "mode": format(stat.S_IMODE(result.st_mode), "o"),
                    "kind": "directory" if present else "hostile",
                    "owned": result.st_uid == self._euid(),
                }
            timer = f"{mailbox_onboard.WAKE_UNIT_STEM}@{binding.persona}.timer"
            enabled_result = record_by_argv.get(("systemctl", "--user", "is-enabled", timer))
            enabled = bool(
                enabled_result
                and enabled_result.returncode == 0
                and enabled_result.stdout.strip() == "enabled"
            )
            units[binding.persona] = {
                "file": binding.persona in managed,
                "managed": binding.persona in managed,
                "enabled": enabled,
            }
            argv = ("getfacl", "-p", str(path), str(path / "new"), str(path / "tmp"))
            acl_result = record_by_argv.get(argv)
            if acl_result is not None:
                acl_text[binding.persona] = acl_result.stdout
            deadline.checkpoint()

        substrate = {
            "group": group_exists,
            "hub_owner": hub_owner_exists,
            "hub_root": hub_root_exists,
        }
        facts = {
            "substrate": substrate,
            "maildir_modes": {
                persona: value.get("mode")
                for persona, value in sorted(maildirs.items())
                if isinstance(value, dict) and value.get("present")
            },
            "maildir_acls": {
                persona: self._sha(acl_text.get(persona))
                for persona, value in sorted(maildirs.items())
                if isinstance(value, dict) and value.get("present")
            },
            "unit_markers": {
                persona: bool(value.get("managed"))
                for persona, value in sorted(units.items())
                if isinstance(value, dict) and value.get("file")
            },
        }
        evidence = {
            "verify_rc": "0" if all(row["ok"] is True for row in report) else "1",
            "report_sha256": self._sha(report),
            "facts_sha256": self._sha(facts),
            "hub": str(self._ctx.mailbox_hub),
            "group": self._ctx.mailbox_group,
            "hub_owner": self._ctx.hub_owner,
            "personas": ",".join(sorted(binding.persona for binding in self._bindings)),
        }

        def wake(persona: str) -> str:
            if persona in self._ctx.wake_timer_personas:
                return "sole"
            if persona in self._ctx.wake_timer_secondary_personas:
                return "secondary"
            return "none"

        observation = {
            "context": {
                "hub": str(self._ctx.mailbox_hub),
                "group": self._ctx.mailbox_group,
                "hub_owner": self._ctx.hub_owner,
                "maildir_mode": format(mailbox_onboard.MAILBOX_DIR_MODE, "o"),
                "personas": {
                    binding.persona: {"account": binding.account, "wake": wake(binding.persona)}
                    for binding in self._bindings
                },
            },
            "substrate": substrate,
            "verify": {"rc": int(evidence["verify_rc"]), "report": report},
            "evidence": evidence,
            "attestation": state["attestation"],
            "maildirs": maildirs,
            "units": units,
            "installed": state["installed"],
        }
        deadline.checkpoint()
        return {"mailbox-organ": observation}


class PantheonConfigAttestationReader(Protocol):
    def load(self, checkout_id: str) -> Mapping[str, object]: ...


class PantheonConfigObservationAdapter:
    """Effect-incapable live observation for the pantheon-config Health1 emitter.

    The adapter emits the two existing handler views consumed by the canonical
    ``pantheon_config_handlers.VERIFY`` function.  It never fetches or writes a
    checkout: remote currency is read with ``ls-remote`` and every local git
    operation is an inspection verb bounded by the provider deadline.

    Attestation state is deliberately optional.  Until the live attestation
    handler lands, omission means "could not evaluate" (PC-6 degraded), never
    the stronger and false claim that no attestation exists.
    """

    def __init__(
        self,
        spec: CheckoutSpec,
        runner: TimedCommandRunner,
        remote_resolver: Callable[[str, ObservationDeadline], str],
        *,
        wall_clock: Callable[[], float] = time.time,
        attestation_reader: PantheonConfigAttestationReader | None = None,
    ) -> None:
        entries = spec.by_logical_repo(PC_LOGICAL_REPO)
        if not entries:
            raise ValueError("checkout spec has no pantheon-config checkout")
        self._entries = entries
        self._runner = runner
        self._remote_resolver = remote_resolver
        self._wall_clock = wall_clock
        self._attestation_reader = attestation_reader

    @staticmethod
    def _open_directory(path: Path) -> tuple[int, tuple[int, int]] | None:
        try:
            fd = os.open(
                path,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
        except OSError:
            return None
        try:
            observed = os.fstat(fd)
            if not stat.S_ISDIR(observed.st_mode):
                os.close(fd)
                return None
            return fd, (observed.st_dev, observed.st_ino)
        except Exception:
            os.close(fd)
            raise

    @staticmethod
    def _directory_still_bound(path: Path, identity: tuple[int, int]) -> bool:
        try:
            observed = path.lstat()
        except OSError:
            return False
        return (
            stat.S_ISDIR(observed.st_mode)
            and not stat.S_ISLNK(observed.st_mode)
            and (observed.st_dev, observed.st_ino) == identity
        )

    @staticmethod
    def _count(result: CommandResult) -> int:
        try:
            value = int(result.stdout.strip()) if result.returncode == 0 else -1
        except ValueError:
            return -1
        return value if value >= 0 else -1

    @staticmethod
    def _remote_refs(result: CommandResult) -> dict[str, str]:
        if result.returncode != 0:
            return {}
        refs: dict[str, str] = {}
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and len(fields[0]) == 40 and all(c in string.hexdigits for c in fields[0]):
                refs[fields[1]] = fields[0]
        return refs

    @staticmethod
    def _read_manifest(directory_fd: int) -> dict[str, object] | None:
        fd = -1
        try:
            fd = os.open(
                "instance.yaml",
                os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=directory_fd,
            )
            observed = os.fstat(fd)
            if not stat.S_ISREG(observed.st_mode) or observed.st_size > PC_MANIFEST_MAX_BYTES:
                return None
            chunks = []
            remaining = PC_MANIFEST_MAX_BYTES + 1
            while remaining:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > PC_MANIFEST_MAX_BYTES:
                return None
            text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        valid, detail = _pc_manifest_validity(text)
        return {
            "digest": hashlib.sha256(raw).hexdigest(),
            "valid": valid,
            "detail": detail,
        }

    def _observe_one(self, entry, deadline: ObservationDeadline) -> tuple[dict[str, object], dict[str, object] | None, str]:
        runner = DeadlineCommandRunner(self._runner, deadline)
        try:
            remote = self._remote_resolver(entry.logical_repo, deadline)
        except Exception as exc:
            raise ValueError(f"{entry.checkout_id}: remote resolution failed") from exc
        if not isinstance(remote, str) or not remote or remote.startswith("-") or "\0" in remote:
            raise ValueError(f"{entry.checkout_id}: remote resolution returned an unsafe value")

        path = Path(entry.target_path)
        opened = self._open_directory(path)
        exists = opened is not None
        directory_fd, identity = opened if opened is not None else (-1, (-1, -1))
        bound_root = f"/proc/self/fd/{directory_fd}" if exists else str(path)
        prefix = ("git", "-C", bound_root)
        try:
            top = runner.run(prefix + ("rev-parse", "--show-toplevel")) if exists else CommandResult(1, "", "absent")
            origin = runner.run(prefix + ("remote", "get-url", "origin")) if top.returncode == 0 else CommandResult(1, "", "not a checkout")
            try:
                top_stat = os.stat(top.stdout.strip()) if top.returncode == 0 else None
            except OSError:
                top_stat = None
            is_managed = bool(
                top_stat is not None
                and origin.returncode == 0
                and (top_stat.st_dev, top_stat.st_ino) == identity
                and same_remote_identity(origin.stdout.strip(), remote)
            )

            pattern = f"refs/heads/{entry.mode.tracking}" if not entry.mode.is_pinned else None
            # Match RepoReconciler's read-only authority boundary: inspect the remote's complete
            # advertised refs so a pinned commit at a tag/other tip is not misclassified absent.
            remote_result = runner.run(("git", "ls-remote", "--", remote))
            refs = self._remote_refs(remote_result)
            remote_reachable = remote_result.returncode == 0
            if entry.mode.is_pinned:
                desired_target = entry.mode.pinned
                desired_present = desired_target in refs.values()
            else:
                desired_target = refs.get(pattern)
                desired_present = desired_target is not None

            head_sha = None
            branch = None
            dirty: object = False
            desired_resolvable = False
            ahead = behind = 0
            probe_failure = None
            oldest_unpushed = None
            if is_managed:
                head = runner.run(prefix + ("rev-parse", "HEAD"))
                head_sha = head.stdout.strip() if head.returncode == 0 and head.stdout.strip() else None
                symbolic = runner.run(prefix + ("symbolic-ref", "--short", "-q", "HEAD"))
                branch = symbolic.stdout.strip() if symbolic.returncode == 0 and symbolic.stdout.strip() else "HEAD"
                status = runner.run(prefix + ("status", "--porcelain"))
                if status.returncode == 0:
                    dirty = bool(status.stdout.strip())
                else:
                    probe_failure = f"git status failed (rc={status.returncode})"
                if desired_target:
                    present = runner.run(prefix + ("cat-file", "-e", f"{desired_target}^{{commit}}"))
                    desired_resolvable = present.returncode == 0
                    if entry.mode.is_pinned and desired_resolvable:
                        desired_present = True
                    if desired_resolvable and head_sha:
                        ahead = self._count(runner.run(prefix + ("rev-list", "--count", f"{desired_target}..HEAD")))
                        behind = self._count(runner.run(prefix + ("rev-list", "--count", f"HEAD..{desired_target}")))
                        if ahead < 0 or behind < 0:
                            probe_failure = probe_failure or "git rev-list failed"
                            desired_resolvable = False
                            ahead = behind = 0
                        if ahead > 0:
                            stamps = runner.run(prefix + ("log", "--format=%ct", f"{desired_target}..HEAD"))
                            if stamps.returncode == 0:
                                values = []
                                for value in stamps.stdout.splitlines():
                                    try:
                                        values.append(int(value))
                                    except ValueError:
                                        values = []
                                        break
                                oldest_unpushed = min(values) if values else None

            repo = {
                "remote_reachable": remote_reachable,
                "desired_present": desired_present,
                "exists": exists,
                "is_managed": is_managed,
                "dirty": dirty,
                "head_sha": head_sha,
                "ahead": ahead,
                "behind": behind,
                "desired_resolvable": desired_resolvable,
                "desired_target": desired_target,
                "installed_sha": None,
                "tracking": entry.mode.tracking,
                "branch": branch,
                "oldest_unpushed_commit_ts": oldest_unpushed,
                "observed_at": int(self._wall_clock()),
                "probe_failure": probe_failure,
            }

            local = None
            if exists:
                hooks = runner.run(prefix + ("config", "--get", "core.hooksPath"))
                hooks_path = hooks.stdout.strip() if hooks.returncode == 0 and hooks.stdout.strip() else None
                if hooks_path is None:
                    own, detail = None, "hooksPath unset"
                else:
                    own, detail = _pc_hooks_path_is_own(hooks_path, bound_root)
                modes: dict[str, str] = {}
                for name in PC_HOOK_NAMES:
                    try:
                        mode = os.stat(f"{PC_HOOKS_PATH}/{name}", dir_fd=directory_fd).st_mode
                    except OSError:
                        modes[name] = "missing"
                    else:
                        modes[name] = "exec" if stat.S_ISREG(mode) and mode & 0o111 else "noexec"
                active = own is True and all(modes[name] == "exec" for name in PC_HOOK_NAMES)
                local = {
                    "hooks_path": hooks_path,
                    "hooks_path_own": own,
                    "hooks_path_detail": detail,
                    "hook_modes": modes,
                    "hooks_active": active,
                    "engine_hooks": False,
                    "manifest": self._read_manifest(directory_fd),
                    "evidence": {
                        "checkout_id": entry.checkout_id,
                        "origin": _pc_norm(remote) if is_managed else None,
                        "hooks_path": hooks_path,
                        "hook_modes": modes,
                        "observed_head": head_sha,
                    },
                }
                if self._attestation_reader is not None:
                    facts = self._attestation_reader.load(entry.checkout_id)
                    if not isinstance(facts, Mapping) or set(facts) != {"attestation", "manifest_attestation"}:
                        raise ValueError(f"{entry.checkout_id}: attestation reader returned malformed facts")
                    local.update(facts)
            deadline.checkpoint()
            if exists and not self._directory_still_bound(path, identity):
                raise ValueError(f"{entry.checkout_id}: checkout directory identity changed during observation")
            return repo, local, remote
        finally:
            if directory_fd >= 0:
                os.close(directory_fd)

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        repo_checkouts: dict[str, object] = {}
        local_checkouts: dict[str, object] = {}
        remotes: set[str] = set()
        for entry in self._entries:
            repo, local, remote = self._observe_one(entry, deadline)
            repo_checkouts[entry.checkout_id] = repo
            if local is not None:
                local_checkouts[entry.checkout_id] = local
            remotes.add(remote)
        return {
            PC_REPO_HANDLER: {
                "remote_url": next(iter(remotes)) if len(remotes) == 1 else "",
                "checkouts": repo_checkouts,
            },
            PC_LOCAL_HANDLER: {"checkouts": local_checkouts},
        }


class WatchObservationAdapter:
    def __init__(self, reader, context_factory: Callable[[float], object]) -> None:
        self._reader = reader
        self._context_factory = context_factory

    def observe(self, deadline: ObservationDeadline) -> Mapping[str, object]:
        deadline.checkpoint()
        context = self._context_factory(deadline.expires_at)
        deadline.checkpoint()
        value = self._reader.observe_with_deadline(context, "system", deadline)
        deadline.checkpoint()
        if not isinstance(value, Mapping):
            raise TypeError("watch evidence reader returned a non-mapping observation")
        return {
            watch_component.HANDLER: dict(value),
            self._reader.name: dict(value),
        }
