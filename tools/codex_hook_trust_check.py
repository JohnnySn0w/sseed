#!/usr/bin/env python3
"""codex_hook_trust_check.py — is this account's codex worker-guard wired AND trusted? (T-4155)

Codex runs a command hook only once it is TRUSTED; an untrusted hook is skipped with
no error (T-3244). So deleting or editing the T-4144 worker-guard entry, or losing its
trusted_hash, silently leaves codex subagents unguarded, and the Claude-side hook
allowlist check never reads ~/.codex/config.toml. This asks codex itself.

Run AS the seat account, read-only. It drives `codex app-server` over stdio JSON-RPC
(initialize, initialized, hooks/list) from the account's home, which is the same view
the seat's own sessions get. Verdict (ORG-099 parity-axis contract, check_method
file_grep):
  stdout "true"   the worker-guard PreToolUse hook is enabled + trusted, its matcher
                  covers both "Bash" and "apply_patch", and every OTHER enabled hook,
                  trusted or not, is one the codex harness snippet declares (T-4160: the
                  control-plane launch bypasses hook trust, so untrusted hooks run).
                  Every Codex runtime also declares the trusted SessionStart/Stop
                  lifecycle pair installed by the launch adapter (T-4990).
                  The shell-box PreToolUse hook (T-5480, installer op
                  harness.codex-shell-box) is declared by codex_shell_box itself on EVERY
                  seat with a codex runtime, not by the snippet. A Claude seat (its codex
                  runtime is only a fallback) declares those lifecycle hooks, the
                  guard, the shell-box hook, and the exact ticket-claim gate.
  stdout "false"  any of that fails. The reasons go to stderr as JSON.
  (no stdout, exit 3)  could not evaluate (app-server, snippet or instance.yaml
                  unreadable, or this account has no harness binding), which parity
                  classifies UNMEASURABLE rather than a false FAIL.

Seat type (T-4763): instance.yaml `roles.<role>.harness` for the role whose `account`
is this one, plus that same role's validated `harness_runtime` fallbacks. `codex` is
a codex-primary seat, which declares the snippet's hooks. A `claude-code` primary
declares the canonical ticket gate only when its manifest role carries a Codex
fallback; a pure Claude role declares no Codex ticket gate. runtime.json is an
observation, never allowlist authority. Until T-4763 the signal was the PRESENCE of
~/codex-config/templates/config.toml.snippet, which stops meaning anything once the
snippet lives in the in-repo harness every seat clones (ORG-091).

The injection direction (a trusted hook nobody declared) compares against the
codex harness template (harness/codex/templates/config.toml.snippet in the clone
this file runs from, `{{ codex_home }}` bound to this account's home). The
worker-guard command is always expected, so a snippet that predates T-4144 can't
flag the guard itself. The guard is the worker-guard-v2.py hook (T-5695). The v1
worker-guard.py was retired (T-5695 step 6): a seat whose only guard entry is v1 FAILS
CLOSED ("no PreToolUse worker-guard hook configured"), and a v1 hook is flagged as undeclared. The active guard is declared by this file's own
constants, never by the snippet.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import selectors
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

# The only guard: worker-guard v2 (T-5695; v1 retired in step 6).
GUARD_SUFFIX = "/pantheon-config/tools/hooks/worker-guard-v2.py"
TICKET_GATE_SUFFIX = "/pantheon-config/tools/hooks/ticket-claim-gate.py"
HARNESS_RUNTIME_SCHEMA = "pantheon-harness-runtime/v1"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SNIPPET = REPO_ROOT / "harness" / "codex" / "templates" / "config.toml.snippet"
DEFAULT_INSTANCE = REPO_ROOT / "instance.yaml"
# instance.yaml harness value -> does the seat declare the codex snippet's hooks?
_HARNESS_DECLARES_SNIPPET = {"codex": True, "claude-code": False}
GUARDED_TOOLS = ("Bash", "apply_patch")
EXIT_UNMEASURABLE = 3
# The ORG-099 axes run this file from each SEAT's clone. Contract 3 adds the
# T-4990 lifecycle-only verdict; contract 4 adds the T-6216 worker-guard-only
# verdict; contract 5 adds the T-7256 default-combined ticket-gate verdict.
# Stale clones remain UNMEASURABLE.
CHECK_CONTRACT = 5
# parity_render's file_grep branch reads these stderr strings as "required file
# absent" -> HARD FAIL, whatever the exit code. An UNMEASURABLE reason must never
# carry them (T-4160: an unreadable snippet paged as a missing guard).
_PARITY_FAIL_MARKERS = {"No such file or directory": "ENOENT", "FileNotFoundError": "ENOENT"}


def _parity_safe(text: str) -> str:
    for marker, replacement in _PARITY_FAIL_MARKERS.items():
        text = text.replace(marker, replacement)
    return text


class Unavailable(RuntimeError):
    """The check could not be evaluated (not a verdict)."""


@dataclass(frozen=True)
class SeatHookContract:
    """Immutable hook declaration inputs resolved from one instance manifest."""

    role: str
    primary_harness: str
    codex_surface: bool


def _codex_bin() -> str:
    home = Path.home()
    path = os.pathsep.join([str(home / ".npm-global" / "bin"), os.environ.get("PATH", ""), "/usr/bin"])
    found = shutil.which("codex", path=path)
    if not found:
        raise Unavailable("codex binary not found for this account")
    return found


def list_hooks(*, codex_bin: str, cwd: Path, timeout: float = 30.0) -> list[dict]:
    """Every hook codex's app-server reports for `cwd`, flattened."""
    try:
        proc = subprocess.Popen([codex_bin, "app-server"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, bufsize=1, cwd=str(cwd))
    except OSError as exc:
        raise Unavailable(f"could not start codex app-server: {exc}") from exc
    deadline = time.time() + timeout

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def reply(want_id: int) -> dict:
        # T-5872: selectors, not select.select() (ValueError for fd >= 1024).
        with selectors.PollSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while time.time() < deadline:
                if not sel.select(0.5):
                    continue
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == want_id:
                    return msg
        raise Unavailable(f"no app-server reply to request {want_id} within {timeout:.0f}s")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "codex-hook-trust-check", "version": "1"}}})
        reply(1)
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}})
        res = reply(2)
    except (OSError, ValueError) as exc:
        raise Unavailable(f"app-server exchange failed: {exc}") from exc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        # T-5872: release the pipes (no ResourceWarning leak)
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass
    if "error" in res:
        raise Unavailable(f"hooks/list error: {res['error']}")
    hooks: list[dict] = []
    for entry in (res.get("result") or {}).get("data") or []:
        hooks.extend(h for h in entry.get("hooks") or [] if isinstance(h, dict))
    return hooks


def seat_contract(account: str, instance: Path) -> SeatHookContract:
    """Resolve one account's hook contract from one parsed instance manifest.

    A role without `harness:` takes `instance.harness_default`. Any doubt (manifest
    unreadable, no unique role bound to the account, malformed or unknown fallback,
    or a harness this check has no expectation for) is Unavailable, never a guess.
    Persistent hook declarations follow manifest capability, not runtime.json's
    transient observation."""
    try:
        import yaml  # lazy: a missing PyYAML is "could not evaluate", not a crash
        text = instance.read_text(encoding="utf-8")
    except (OSError, ImportError, UnicodeDecodeError) as exc:
        raise Unavailable(f"instance.yaml unreadable: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise Unavailable(f"instance.yaml does not parse: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("roles"), dict):
        raise Unavailable("instance.yaml has no roles mapping")
    instance_block = data.get("instance") if isinstance(data.get("instance"), dict) else {}
    default = instance_block.get("harness_default")
    found = [(role, binding) for role, binding in data["roles"].items()
             if isinstance(binding, dict) and binding.get("account") == account]
    if not found:
        raise Unavailable(f"no instance.yaml role binds account {account!r}")
    if len(found) != 1:
        raise Unavailable(f"instance.yaml account {account!r} must bind exactly one role; "
                          f"found {sorted(str(role) for role, _ in found)}")
    role, binding = found[0]
    primary = binding.get("harness", default)
    if primary not in _HARNESS_DECLARES_SNIPPET:
        raise Unavailable(
            f"account {account!r} harness {primary!r} has no trust-check expectation"
        )

    fallback_providers: set[str] = set()
    runtime = data.get("harness_runtime")
    if runtime is not None:
        if not isinstance(runtime, dict):
            raise Unavailable("instance.yaml harness_runtime is not a mapping")
        if runtime.get("schema") != HARNESS_RUNTIME_SCHEMA:
            raise Unavailable(
                f"instance.yaml harness_runtime schema {runtime.get('schema')!r} is not "
                f"{HARNESS_RUNTIME_SCHEMA!r}"
            )
        runtime_roles = runtime.get("roles", {})
        harnesses = runtime.get("harnesses", {})
        if not isinstance(runtime_roles, dict) or not isinstance(harnesses, dict):
            raise Unavailable("instance.yaml harness_runtime roles/harnesses are not mappings")
        role_runtime = runtime_roles.get(role, {})
        if not isinstance(role_runtime, dict):
            raise Unavailable(f"instance.yaml runtime role {role!r} is not a mapping")
        fallbacks = role_runtime.get("fallbacks", [])
        if not isinstance(fallbacks, list):
            raise Unavailable(f"instance.yaml runtime role {role!r} fallbacks are not a list")
        for fallback in fallbacks:
            if not isinstance(fallback, str) or fallback.count("/") != 1:
                raise Unavailable(f"instance.yaml runtime role {role!r} has malformed fallback "
                                  f"{fallback!r}")
            provider, profile = fallback.split("/", 1)
            provider_spec = harnesses.get(provider)
            if not provider or not profile or not isinstance(provider_spec, dict):
                raise Unavailable(f"instance.yaml runtime role {role!r} has unknown fallback "
                                  f"{fallback!r}")
            profiles = provider_spec.get("profiles")
            if (not isinstance(profiles, dict)
                    or profile not in profiles
                    or not isinstance(profiles[profile], dict)):
                raise Unavailable(f"instance.yaml runtime role {role!r} has unknown fallback "
                                  f"{fallback!r}")
            fallback_providers.add(provider)
    return SeatHookContract(
        role=str(role),
        primary_harness=primary,
        codex_surface=primary == "codex" or "codex" in fallback_providers,
    )


def seat_harness(account: str, instance: Path) -> str:
    """Compatibility accessor for callers that only need the primary harness."""
    return seat_contract(account, instance).primary_harness


def ticket_gate_command(home: Path) -> str:
    """The one canonical persistent Codex ticket-gate command."""
    return (
        f"/usr/bin/python3 {home}/pantheon-config/tools/hooks/"
        "ticket-claim-gate.py --runtime codex"
    )


def _is_ticket_gate_family(command: object) -> bool:
    """Whether a command attempts to invoke the ticket-gate entrypoint family."""
    return TICKET_GATE_SUFFIX in str(command or "")


def snippet_commands(snippet: Path, codex_home: Path) -> set[str]:
    """Hook commands the codex harness template declares, bound to this account."""
    try:
        text = snippet.read_text(encoding="utf-8")
    except OSError as exc:
        raise Unavailable(f"codex harness snippet unreadable: {exc}") from exc
    try:
        parsed = tomllib.loads(text.replace("{{ codex_home }}", str(codex_home)))
    except tomllib.TOMLDecodeError as exc:
        raise Unavailable(f"codex harness snippet does not parse: {exc}") from exc
    commands: set[str] = set()
    for groups in (parsed.get("hooks") or {}).values():
        if not isinstance(groups, list):
            continue  # e.g. a [hooks.state] table
        for group in groups:
            for hook in group.get("hooks") or []:
                if isinstance(hook, dict) and hook.get("command"):
                    commands.add(hook["command"])
    return commands


def _matcher_covers(matcher: object, tool: str) -> bool:
    if matcher in (None, "", "*"):
        return True  # no matcher: the hook sees every tool
    try:
        return re.fullmatch(str(matcher), tool) is not None
    except re.error:
        return False


def shell_box_commands(codex_home: Path) -> set[str]:
    """The shell-box hook command, from codex_shell_box (single source, no re-spelled path).

    Lazy import: this file runs as a plain script, where `tools` may not be importable.
    Any failure is Unavailable (UNMEASURABLE), never a false FAIL."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from tools.harness_adapter import codex_shell_box
        return {codex_shell_box.hook_command(codex_home)}
    except Exception as exc:  # noqa: BLE001 - includes ImportError
        raise Unavailable(f"codex_shell_box unavailable: {type(exc).__name__}: {exc}") from exc


def lifecycle_commands(home: Path, account: str) -> tuple[set[str], set[str]]:
    """Accepted SessionStart/Stop commands: seat-clone canonical plus Consultant legacy."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from tools import agent_role_map
        from tools.harness_adapter import codex as codex_adapter
        persona = agent_role_map.account_persona(account)
    except Exception as exc:  # noqa: BLE001
        raise Unavailable(f"persona mapping unavailable: {type(exc).__name__}: {exc}") from exc
    if persona is None:
        raise Unavailable(f"no persona mapping for account {account!r}")
    source = codex_adapter.lifecycle_source_path(home, persona)
    if source is None or not source.is_file():
        raise Unavailable(f"no persona-owned lifecycle source for {persona!r}")
    canonical = codex_adapter.lifecycle_hook_commands(home, source)
    starts, stops = {canonical[0]}, {canonical[1]}
    legacy = codex_adapter.accepted_legacy_lifecycle_commands(home, persona)
    if legacy:
        starts.add(legacy[0])
        stops.add(legacy[1])
    return starts, stops


def head_parity_declared(home: Path, account: str) -> set[str]:
    """Exact PreToolUse commands the head seat's Codex runtime declares (T-6445).

    Single source: harness_adapter.codex.HEAD_PARITY_HOOKS via head_parity_commands, so the
    guard that wires them and the check that accepts them cannot drift. Empty for every
    persona but the head (a look-alike on another seat is still flagged as undeclared)."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from tools import agent_role_map
        from tools.harness_adapter import codex as codex_adapter
        return set(codex_adapter.head_parity_commands(home, agent_role_map.account_persona(account)))
    except Exception as exc:  # noqa: BLE001
        raise Unavailable(f"head parity declaration unavailable: {type(exc).__name__}: {exc}") from exc


def evaluate_lifecycle(
    hooks: list[dict], starts: set[str], stops: set[str], *, home: Path | None = None,
) -> list[str]:
    """Problems, or [] when exactly one trusted/live lifecycle pair is reported.

    With ``home`` (the production path), inventory is entrypoint-family based rather
    than accepted-command based.  Thus a wrong source, malformed argument tail, or
    disabled/untrusted duplicate remains evidence under ``--lifecycle-only``.
    """
    problems: list[str] = []
    adapter = None
    if home is not None:
        try:
            if str(REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(REPO_ROOT))
            from tools.harness_adapter import codex as adapter
        except Exception as exc:  # noqa: BLE001
            problems.append(f"lifecycle family classifier unavailable: {type(exc).__name__}: {exc}")
            return problems
    for event, config_event, commands, matcher in (
        ("sessionStart", "SessionStart", starts, "startup|resume|clear|compact"),
        ("stop", "Stop", stops, None),
    ):
        found = [
            hook for hook in hooks
            if hook.get("eventName") == event
            and (
                hook.get("command") in commands
                if adapter is None
                else adapter.lifecycle_command_in_family(home, config_event, hook.get("command"))
            )
        ]
        if len(found) != 1:
            problems.append(f"expected exactly one {event} lifecycle hook, found {len(found)}")
            continue
        hook = found[0]
        if hook.get("command") not in commands:
            problems.append(
                f"{event} lifecycle hook uses a non-canonical or wrong-source command: "
                f"{hook.get('command')!r}"
            )
            continue
        if hook.get("trustStatus") != "trusted" or not hook.get("enabled", True):
            problems.append(
                f"{event} lifecycle hook not live: trust={hook.get('trustStatus')} "
                f"enabled={hook.get('enabled')}"
            )
        if hook.get("timeoutSec") != 5:
            problems.append(f"{event} lifecycle hook timeout is {hook.get('timeoutSec')!r}, not 5")
        if matcher is not None and hook.get("matcher") != matcher:
            problems.append(f"{event} lifecycle matcher is {hook.get('matcher')!r}")
    return problems


def _is_pretooluse_ending(hook: dict, suffix: str) -> bool:
    return (hook.get("eventName") == "preToolUse"
            and str(hook.get("command") or "").endswith(suffix))


def _guards(hooks: list[dict]) -> list[dict]:
    """The guard hooks: the worker-guard-v2.py PreToolUse ones (v1 is not a guard)."""
    return [h for h in hooks if _is_pretooluse_ending(h, GUARD_SUFFIX)]


HEAD_PARITY_TOOLS = ("Bash", "apply_patch")


def evaluate_head_parity(hooks: list[dict], required: set[str]) -> list[str]:
    """Problems for each REQUIRED head-parity command (T-6445); [] when ``required`` is empty.

    Each must be present EXACTLY once as a PreToolUse hook, enabled, trusted, and with a matcher
    covering Bash and apply_patch. Trusted is required too: a manual (non-bypass) Codex launch
    skips an untrusted hook, and the adapter always writes the trusted hash, so anything else is
    drift. Accepting a command (the ``expected`` set) is not enough: absence must fail."""
    problems: list[str] = []
    for command in sorted(required):
        found = [h for h in hooks if h.get("command") == command]
        pre = [h for h in found if h.get("eventName") == "preToolUse"]
        name = command.rsplit("/", 1)[-1]
        if len(pre) != 1 or len(found) != 1:
            problems.append(f"head parity hook {name} must be configured exactly once as "
                            f"PreToolUse, found {len(pre)} PreToolUse / {len(found)} total")
            continue
        hook = pre[0]
        if not hook.get("enabled", True):
            problems.append(f"head parity hook {name} is disabled")
        if hook.get("trustStatus") != "trusted":
            problems.append(f"head parity hook {name} is not trusted "
                            f"(trust={hook.get('trustStatus')})")
        uncovered = [t for t in HEAD_PARITY_TOOLS if not _matcher_covers(hook.get("matcher"), t)]
        if uncovered:
            problems.append(f"head parity hook {name} matcher {hook.get('matcher')!r} "
                            f"does not cover {', '.join(uncovered)}")
    return problems


def evaluate(hooks: list[dict], expected: set[str]) -> list[str]:
    """Problems, or [] when the seat is guarded and carries no undeclared trusted hook."""
    problems: list[str] = []
    guards = _guards(hooks)
    guard_ids = {id(h) for h in guards}
    live = [h for h in guards
            if h.get("trustStatus") == "trusted" and h.get("enabled", True)
            and all(_matcher_covers(h.get("matcher"), t) for t in GUARDED_TOOLS)]
    if not guards:
        problems.append("no PreToolUse worker-guard hook configured")
    elif not live:
        problems.append("worker-guard hook present but not live: " + "; ".join(
            f"{h.get('key')}: trust={h.get('trustStatus')} enabled={h.get('enabled')} "
            f"matcher={h.get('matcher')!r}" for h in guards))
    # T-4160: the injection direction counts every ENABLED undeclared hook, trusted or
    # not. The control-plane codex launch passes --dangerously-bypass-hook-trust
    # (harness_adapter/codex.py:402), so an untrusted hook RUNS on those seats.
    for hook in hooks:
        if id(hook) in guard_ids or not hook.get("enabled", True):
            continue
        if hook.get("command") not in expected:
            problems.append(f"hook not declared by the codex harness snippet "
                            f"(trust={hook.get('trustStatus')}): "
                            f"{hook.get('key')} -> {hook.get('command')!r}")
    return problems


def evaluate_ticket_gate(hooks: list[dict], canonical: str) -> list[str]:
    """Problems for the default-combined Codex ticket-gate requirement."""
    family = [hook for hook in hooks if _is_ticket_gate_family(hook.get("command"))]
    if len(family) != 1:
        return [f"expected exactly one ticket-claim gate, found {len(family)}"]
    hook = family[0]
    problems: list[str] = []
    if hook.get("command") != canonical:
        problems.append(f"ticket-claim gate uses a non-canonical command: {hook.get('command')!r}")
    if hook.get("eventName") != "stop":
        problems.append(f"ticket-claim gate event is {hook.get('eventName')!r}, not 'stop'")
    if hook.get("trustStatus") != "trusted" or not hook.get("enabled", True):
        problems.append(
            f"ticket-claim gate not live: trust={hook.get('trustStatus')} "
            f"enabled={hook.get('enabled')}"
        )
    if hook.get("timeoutSec") != 5:
        problems.append(f"ticket-claim gate timeout is {hook.get('timeoutSec')!r}, not 5")
    if hook.get("matcher") is not None:
        problems.append(f"ticket-claim gate matcher is {hook.get('matcher')!r}, not empty")
    return problems


def _account() -> str:
    """The OS account this check runs as (parity runs it AS the seat account)."""
    return pwd.getpwuid(os.geteuid()).pw_name


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--snippet", type=Path, default=None,
                   help="alternate codex-primary config.toml.snippet declaration source; "
                        "instance capability and the canonical ticket gate remain manifest-"
                        "governed (default: harness/codex/templates/config.toml.snippet)")
    p.add_argument("--instance", type=Path, default=DEFAULT_INSTANCE,
                   help="instance.yaml to read the seat type from (default: this clone's)")
    p.add_argument("--timeout", type=float, default=30.0)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--lifecycle-only", action="store_true",
                      help="check only the trusted SessionStart/Stop lifecycle pair")
    mode.add_argument("--worker-guard-only", action="store_true",
                      help="check only the worker guard and undeclared hooks (T-6216); "
                           "a lifecycle-hook fault is the codex-lifecycle-hooks-trusted "
                           "axis's verdict, not this one's; it never evaluates the head "
                           "parity hooks (T-6445), which have their own mode")
    mode.add_argument("--head-parity-only", action="store_true",
                      help="check only that the head seat's Codex runtime carries each "
                           "required parity hook (T-6445; orchestrator only, other accounts: true)")
    args = p.parse_args(argv)
    home = Path.home()
    try:
        account = _account()
        contract = seat_contract(account, args.instance)
        if _HARNESS_DECLARES_SNIPPET[contract.primary_harness]:
            # --snippet can change the codex-primary declaration source, never the
            # immutable seat capability or the canonical gate identity.
            expected = snippet_commands(args.snippet or DEFAULT_SNIPPET, home)
        else:
            # A Claude-primary seat never declares the primary Codex snippet wholesale.
            expected = set()
        expected = {command for command in expected if not _is_ticket_gate_family(command)}
        gate = ticket_gate_command(home)
        if contract.codex_surface:
            expected.add(gate)
        starts, stops = lifecycle_commands(home, account)
        expected |= starts | stops
        # Every seat with a codex runtime gets the shell-box hook (installer op
        # harness.codex-shell-box), Claude fallback seats included.
        expected = expected | shell_box_commands(home)
        # T-6445: the head seat's Codex runtime also wires root-env-guard + pin recall
        # (adapter ensure_head_parity_hooks); accepted by exact command, orchestrator only.
        head_parity = head_parity_declared(home, account)
        expected = expected | head_parity
        hooks = list_hooks(codex_bin=_codex_bin(), cwd=home, timeout=args.timeout)
    except Unavailable as exc:
        print(_parity_safe(json.dumps({"unmeasurable": str(exc)})), file=sys.stderr)
        return EXIT_UNMEASURABLE
    except Exception as exc:  # noqa: BLE001 - a crash is "could not evaluate", not a verdict
        print(_parity_safe(json.dumps({"unmeasurable": f"{type(exc).__name__}: {exc}"})),
              file=sys.stderr)
        return EXIT_UNMEASURABLE
    # Default (no mode flag) stays the combined verdict for CLI compatibility.
    problems: list[str] = []
    if not (args.worker_guard_only or args.head_parity_only):
        problems += evaluate_lifecycle(hooks, starts, stops, home=home)
    if not (args.lifecycle_only or args.head_parity_only):
        # `expected` still ACCEPTS the head parity commands, so under --worker-guard-only
        # their presence is never flagged as undeclared.
        problems += evaluate(hooks, expected)
    if not (args.lifecycle_only or args.worker_guard_only):
        # T-6445: declared is not enough for the head seat; each hook must be PRESENT. Kept
        # out of --worker-guard-only so the HARD codex-hook-trusted axis cannot read false
        # in the window before the adapter has next wired the hooks.
        problems += evaluate_head_parity(hooks, head_parity)
    if not (args.lifecycle_only or args.worker_guard_only or args.head_parity_only):
        if contract.codex_surface:
            problems += evaluate_ticket_gate(hooks, gate)
    if problems:
        print(json.dumps({"problems": problems}), file=sys.stderr)
    print("false" if problems else "true")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
