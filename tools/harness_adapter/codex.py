"""CodexHarnessAdapter — concrete binding for the OpenAI Codex CLI harness.

Implements PantheonHarnessAdapter for codex (the first non-claude Pantheon daemon,
stood up 2026-06-02T01:05Z per ledger, onboarded per ORG-031).

CRITICAL — session/recovery surface (harvest finding #2):
    Current Codex supports explicit interactive and headless resume. The typed
    binding uses structural JSONL and explicit session IDs. Remaining differences:

      - Storage: SQLite files (~/.codex/*.sqlite), NOT JSONL; no message.usage.
      - Resume mechanism and command shape differ from Claude.
      - Frame format: codex TUI frame does not match ``╭─╮``/``❯`` sentinels →
        context-fill-monitor, restart-drain, inbox-consumer, ho-resumer all
        no-op or time out.

    Do NOT arm Claude-specific recovery monitors against Codex.

Binding deltas encoded from Recovery harvest
(recovery-bringup-gap-harvest-2026-06-09.md):
  - A2 mcp_server_config_path: TOML, NOT JSON; streamable-HTTP-only (SSE→shim
    required: T-0714 FINDING 1); cross-user perms apply (T-0714 FINDING 2).
  - A7 auth_status: OAuth-vs-key distinction; OAuth unlocks keyless image_gen.
  - B1 inbound: durable maildir receipt plus harness-specific wake/resume.
  - B2 approval_defaults: approval_policy × sandbox_mode × per-MCP-tool
    approval_mode (3 orthogonal axes; the MCP-tool gate is independent of
    approval_policy — T-1033 live find); trust_level alone does NOT silence
    prompts (live-proven).

References:
    adr/ORG-031-harness-abstraction-and-daemon-onboarding.md §Decision (i), §Decision (ii)
    knowledge/episodic/2026-06-04-codex-harness-abstraction-synthesis/
      recovery-bringup-gap-harvest-2026-06-09.md
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import sys
import tempfile
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from tools.harness_adapter._common import (
    deliver_to_mailbox,
    finalize_events,
    parse_json_object,
)
from tools.harness_adapter.base import PantheonHarnessAdapter
from tools.harness_adapter.types import (
    AuthDescriptor,
    CommandSpec,
    DeliveryReceipt,
    DiagnosticObservation,
    ExecutionRequest,
    ExecutionResult,
    HarnessLaunchConfig,
    HarnessCapabilities,
    HarnessEvent,
    HarnessSurfaceDescriptors,
    HookCapability,
    InboundRequest,
    PostStartAssessment,
    PostStartPaneSample,
    McpDescriptor,
    MemoryDescriptor,
    RoleDescriptor,
    SessionHandle,
    StandingInstructionsDescriptor,
    TmuxTarget,
    Usage,
)
from tools.harness_permission_posture import (
    CODEX_NATIVE_EXECUTION_BOUNDARY_KEY,
    CODEX_NATIVE_PERMISSION_POSTURE_KEY,
    PermissionPostureError,
    codex_permission_native_overrides,
    codex_permission_native_sandbox,
    validate_codex_permission_native,
)
from tools import codex_schema_contract as codex_appserver_contract
from tools.harness_adapter.provider_quota import (
    CodexAppServerQuotaObserver,
    read_codex_app_server_hooks,
    read_codex_app_server_rate_limits,
)


_APP_SERVER_BINDINGS = Path(__file__).resolve().parents[2] / "harness/codex/appserver_seats.json"
_APP_SERVER_RUNTIME = Path(__file__).resolve().parents[2] / "harness/codex/appserver_supervise.py"
_APP_SERVER_ROUTE_REL = Path(".config/pantheon/codex-appserver-route.json")
_APP_SERVER_READY_SCHEMA = "pantheon-codex-appserver-input-ready/v1"
_APP_SERVER_READY_KEYS = frozenset({"schema", "persona", "thread_id", "launch_nonce"})


# ---------------------------------------------------------------------------
# T-4862: codex usage-limit banner classifier.
#
# Codex has no structural cap signal in its TUI, only the rendered banner
# "You've hit your usage limit ... try again at Oct 14th 4:13 AM".
# The parsed instant is a HINT for when to look again, never a trusted reset.
#
# Residual risk (accepted, bounded -- same posture as the claude T-4047
# decision): the banner is matched only inside the pane's BOTTOM REGION
# (trailing _CODEX_CAP_BOTTOM_LINES lines), and the mid-session caller
# additionally requires two consecutive samples with an identical
# render-span hash. Prose that quotes the banner verbatim as the LAST lines of
# the pane, across two polls, can still classify; a quote followed by further
# output cannot. Post-start classification is baseline-diffed, so a banner
# already in scrollback at launch does not classify.
# ---------------------------------------------------------------------------
_CODEX_CAP_BOTTOM_LINES = 20
_CODEX_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CODEX_CAP_RE = re.compile(r"you['\u2019]ve hit your usage limit", re.IGNORECASE)
_CODEX_RESET_RE = re.compile(
    r"try again at\s+([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?,?\s+"
    r"(\d{1,2}):(\d{2})\s*([AaPp][Mm])",
    re.IGNORECASE,
)
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


@dataclass(frozen=True)
class CodexUsageLimit:
    cap_kind: str
    reset_at: datetime | None
    reset_source: str | None
    render_span_sha256: str


def _codex_bottom_region(text: str) -> str:
    normalized = _CODEX_ANSI_RE.sub("", text).replace("\r", "").rstrip()
    return "\n".join(normalized.splitlines()[-_CODEX_CAP_BOTTOM_LINES:])


def _parse_codex_reset(region: str, *, now: datetime, tz: tzinfo | None) -> datetime | None:
    match = _CODEX_RESET_RE.search(region)
    if match is None:
        return None
    month = _MONTHS.get(match.group(1)[:3].lower())
    if month is None:
        return None
    zone = tz or datetime.now().astimezone().tzinfo or timezone.utc
    try:
        hour12 = int(match.group(4))
        if not 1 <= hour12 <= 12:
            return None
        hour = hour12 % 12 + (12 if match.group(6).lower() == "pm" else 0)
        day, minute = int(match.group(2)), int(match.group(5))
        year = int(match.group(3)) if match.group(3) else now.astimezone(zone).year
        candidate = datetime(year, month, day, hour, minute, tzinfo=zone)
        if not match.group(3):
            # T-5801: nearest year. A banner shown after its reset stays past;
            # only a date more than half a year off crosses a year boundary.
            if candidate < now - timedelta(days=183):
                candidate = datetime(year + 1, month, day, hour, minute, tzinfo=zone)
            elif candidate > now + timedelta(days=183):
                candidate = datetime(year - 1, month, day, hour, minute, tzinfo=zone)
    except (ValueError, OverflowError):
        return None
    return candidate.astimezone(timezone.utc)


def classify_codex_usage_limit(text: str, *, now: datetime, tz: tzinfo | None = None) -> CodexUsageLimit | None:
    """Classify a pane sample as a codex usage-limit banner, or None."""
    if not text:
        return None
    region = _codex_bottom_region(text)
    if _CODEX_CAP_RE.search(region) is None:
        return None
    reset_at = _parse_codex_reset(region, now=now, tz=tz)
    return CodexUsageLimit(
        cap_kind="usage-limit",
        reset_at=reset_at,
        reset_source="parsed" if reset_at is not None else None,
        render_span_sha256=hashlib.sha256(region.encode("utf-8")).hexdigest(),
    )


class CodexHarnessAdapter(PantheonHarnessAdapter):
    """Harness adapter for the OpenAI Codex CLI daemon.

    Args:
        role_domain: ORG-027 instance role-key for the target codex agent.
        codex_home: path to the codex user home; defaults to Path.home().
                    Override in tests to avoid reading real home-dir config.
        controller_route: False skips the controller-owned app-server route
                    (T-6886: disposable acceptance stand-ins only).
    """

    HARNESS_NAME: str = "codex"

    def __init__(
        self,
        role_domain: str,
        codex_home: Path | None = None,
        mailbox_path: Path | None = None,
        launch: HarnessLaunchConfig | None = None,
        persona: str | None = None,
        controller_route: bool = True,
    ) -> None:
        super().__init__(role_domain, launch=launch)
        # T-6886: False = never consult the controller-owned app-server route
        # (disposable acceptance stand-ins only; default keeps today's behaviour).
        self._controller_route = controller_route
        self._codex_home = codex_home if codex_home is not None else Path.home()
        self._mailbox_path = mailbox_path
        # T-6621 R9: the controller-recorded persona (binding.persona). The app-server
        # seat name (`consultant`) may differ from it (`codex`); None keeps the pre-R9
        # behaviour of passing the seat as the persona (Watchman, Specialist: identical).
        self._persona = persona
        self._appserver_readiness: tuple[Path, str, str | None, str] | None = None
        # T-7432: thread ids a fresh-mode readiness receipt must NOT name (retired / abandoned).
        self._retired_thread_ids: frozenset = frozenset()

    # -------------------------------------------------------------------------
    # Typed lifecycle contract
    # -------------------------------------------------------------------------

    def capabilities(self) -> HarnessCapabilities:
        hook_names = (
            "PreToolUse",
            "PermissionRequest",
            "PostToolUse",
            "PreCompact",
            "PostCompact",
            "UserPromptSubmit",
            "SubagentStop",
            "Stop",
            "SessionStart",
            "SubagentStart",
            "SessionEnd",
        )
        hooks = {
            name: HookCapability(
                event=name,
                matchers=name
                in {"PreToolUse", "PermissionRequest", "PostToolUse"},
                can_block=name
                in {
                    "PreToolUse",
                    "PermissionRequest",
                    "UserPromptSubmit",
                    "SubagentStop",
                    "Stop",
                },
                can_continue=name in {"SubagentStop", "Stop"},
                handler_types=("command",),
            )
            for name in hook_names
        }
        return HarnessCapabilities(
            harness="codex",
            session_resume_by_id=True,
            session_resume_last=True,
            structured_progress=True,
            structured_output_schema=True,
            local_generated_memory=True,
            native_stop_continuation=True,
            inbound_mechanisms=("maildir", "poll-and-inject"),
            hook_events=hooks,
        )

    def build_exec(self, request: ExecutionRequest) -> CommandSpec:
        argv = [str(self.executable), "exec", "--json"]
        if request.ephemeral:
            argv.append("--ephemeral")
        model = request.model or (self.launch.model if self.launch else None)
        if model:
            argv.extend(["--model", model])
        self._append_native_args(argv)
        if request.output_schema:
            argv.extend(["--output-schema", str(request.output_schema)])
        argv.append("-")
        return CommandSpec(
            argv=tuple(argv),
            stdin=request.prompt,
            cwd=request.cwd,
            env={"CODEX_HOME": str(self._codex_home / ".codex")},
        )

    def build_resume(
        self,
        session: SessionHandle,
        prompt: str | None = None,
    ) -> CommandSpec:
        cwd = session.cwd if session.cwd is not None else Path.cwd()
        argv = [str(self.executable), "exec", "resume", "--json", session.session_id]
        self._append_native_args(argv)
        if prompt is not None:
            argv.append("-")
        return CommandSpec(
            argv=tuple(argv),
            stdin=prompt,
            cwd=cwd,
            env={"CODEX_HOME": str(self._codex_home / ".codex")},
        )

    def parse_event(self, line: str) -> HarnessEvent | None:
        raw, parse_error = parse_json_object(line)
        if parse_error:
            return HarnessEvent(
                harness="codex",
                kind="error",
                session_id=None,
                message=parse_error,
                usage=None,
                raw={"line": line.rstrip("\n"), "category": "provider"},
            )
        if raw is None:
            return None

        native_type = raw.get("type")
        thread_id = raw.get("thread_id")
        session_id = thread_id if isinstance(thread_id, str) else None
        usage = _codex_usage(raw.get("usage"))
        message: str | None = None
        kind = "progress"

        if native_type == "thread.started":
            kind = "session_started"
        elif native_type == "turn.started":
            kind = "turn_started"
        elif native_type == "turn.completed":
            kind = "turn_completed"
        elif native_type == "turn.failed":
            kind = "turn_failed"
            error = raw.get("error")
            if isinstance(error, dict):
                raw_message = error.get("message")
                message = raw_message if isinstance(raw_message, str) else str(error)
            elif error is not None:
                message = str(error)
        elif native_type in {"item.started", "item.completed"}:
            item = raw.get("item")
            item = item if isinstance(item, dict) else {}
            item_type = item.get("type")
            item_id = item.get("id")
            if item_type == "agent_message":
                raw_text = item.get("text")
                message = raw_text if isinstance(raw_text, str) else None
                kind = "message_completed" if native_type == "item.completed" else "progress"
            elif item_type in {"collaboration_tool_call", "subagent"}:
                kind = (
                    "subagent_completed"
                    if native_type == "item.completed"
                    else "subagent_started"
                )
            else:
                kind = "tool_completed" if native_type == "item.completed" else "tool_started"
            if message is None and isinstance(item_id, str):
                message = item_id
        elif native_type in {"error", "stream_error"}:
            kind = "error"
            raw_message = raw.get("message") or raw.get("error")
            message = str(raw_message) if raw_message is not None else "codex error event"

        return HarnessEvent(
            harness="codex",
            kind=kind,
            session_id=session_id,
            message=message,
            usage=usage,
            raw=raw,
        )

    def finalize(
        self,
        events: Iterable[HarnessEvent],
        *,
        returncode: int,
        stderr: str,
    ) -> ExecutionResult:
        return finalize_events(
            "codex",
            events,
            returncode=returncode,
            stderr=stderr,
        )

    def deliver_inbound(self, request: InboundRequest) -> DeliveryReceipt:
        return deliver_to_mailbox(
            "codex",
            request,
            default_inbox=self._mailbox_path,
            default_sender="harness-adapter",
        )

    def spawn_error_event(self, exc: OSError) -> HarnessEvent:
        return HarnessEvent(
            harness="codex",
            kind="error",
            session_id=None,
            message=f"{type(exc).__name__}: {exc}",
            usage=None,
            raw={"category": "config", "retryable": False},
        )

    def validate_launch_config(self) -> tuple[DiagnosticObservation, ...]:
        if self.launch is None:
            return (
                DiagnosticObservation(
                    check_id="codex.runtime_profile",
                    status="warn",
                    summary="legacy adapter has no immutable runtime profile",
                    authoritative=True,
                    evidence={"profile": "", "legacy": "true"},
                ),
            )
        allowed_native = {
            "sandbox",
            "config_overrides",
            CODEX_NATIVE_PERMISSION_POSTURE_KEY,
            CODEX_NATIVE_EXECUTION_BOUNDARY_KEY,
        }
        unknown = sorted(set(self.launch.native) - allowed_native)
        status = "fail" if unknown else "pass"
        return (
            DiagnosticObservation(
                check_id="codex.runtime_profile",
                status=status,
                summary=(
                    "codex runtime profile is valid"
                    if status == "pass"
                    else "codex runtime profile contains unknown native keys"
                ),
                authoritative=True,
                evidence={
                    "harness": self.launch.harness,
                    "profile": self.launch.profile,
                    "mode": self.launch.mode,
                    "meter": self.launch.meter,
                    "quota_source": self.launch.quota_source,
                    "unknown_native_keys": ",".join(unknown),
                    "native_namespace": "codex",
                },
            ),
        )

    def describe_surfaces(self, cwd: Path) -> HarnessSurfaceDescriptors:
        standing = self.standing_prompt_filename()
        discovered = _find_upward(cwd, standing)
        return HarnessSurfaceDescriptors(
            standing=StandingInstructionsDescriptor(
                filename=standing,
                discovered=(discovered,) if discovered else (),
                load_order=("cwd-upward", "codex-home"),
                authoritative=True,
                evidence={"harness": "codex", "cwd": str(cwd)},
            ),
            auth=self.auth_descriptor(),
            memory=MemoryDescriptor(
                available=True,
                enabled=False,
                readable=None,
                writable=None,
                evidence={
                    "harness": "codex",
                    "enabled_by_adapter": "false",
                    "claim": "descriptor-only",
                },
            ),
            mcp=McpDescriptor(
                config_paths=(self.mcp_server_config_path(),),
                configured_servers=(),
                scope=("user",),
                authoritative=False,
                evidence={"harness": "codex", "native_format": "toml"},
            ),
            roles=RoleDescriptor(
                config_paths=(self._codex_home / ".codex" / "config.toml",),
                configured_roles=(),
                delegation_modes=("multi_agent.spawn_agent",),
                authoritative=False,
                evidence={"harness": "codex", "schema": "codex-config-toml"},
            ),
        )

    def auth_descriptor(self) -> AuthDescriptor:
        return AuthDescriptor(
            mechanisms=("oauth", "api-key"),
            material_paths=(self._codex_home / ".codex" / "auth.json",),
            observed_state="unverified",
            authoritative=False,
            evidence={
                "harness": "codex",
                "descriptor_only": "true",
                "live_probe": "not-run",
            },
        )

    def build_interactive_launch(self, target: TmuxTarget, *, cwd: Path) -> CommandSpec:
        # Route selection is per launch. A prior app-server generation must never
        # make a later bare launch on this adapter poll its stale receipt.
        self._appserver_readiness = None
        appserver = self._controller_appserver_launch(target, cwd=cwd)
        if appserver is not None:
            return appserver
        argv = [str(self.executable)]
        model = self.launch.model if self.launch else None
        if model:
            argv.extend(["--model", model])
        self._append_native_args(argv)
        self._append_writable_root_args(argv)
        # Wedge #6 (T-2597 wedge-map): --dangerously-bypass-hook-trust is a
        # CLI-only flag (codex-rs/cli/src/main.rs:1994,3048), NOT a
        # config.toml key -- it cannot be pre-seeded like the trust/update/
        # migration levers below, so it must be appended on every
        # interactive launch. Already documented in approval_defaults()/
        # sandbox_config but was previously dead documentation: neither
        # _append_native_args (sandbox + config_overrides only) nor anything
        # else in this method actually appended it. Currently inert only
        # because ~/.codex/hooks.json doesn't exist; goes live the moment
        # one does (startup-hooks-trust review screen, wedge #6).
        argv.append("--dangerously-bypass-hook-trust")
        return CommandSpec(
            argv=tuple(argv),
            stdin=None,
            cwd=cwd,
            env={
                "CODEX_HOME": str(self._codex_home / ".codex"),
                "PANTHEON_TMUX_SESSION": target.session,
                "PANTHEON_TMUX_WINDOW": target.window,
                "PANTHEON_TMUX_PANE": target.pane,
            },
        )

    def _controller_appserver_launch(self, target: TmuxTarget, *, cwd: Path) -> CommandSpec | None:
        """Select the controller-owned route only for a valid explicit switch."""
        if not self._controller_route:
            return None
        switch_path = self._codex_home / _APP_SERVER_ROUTE_REL
        try:
            switch = json.loads(switch_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return None
        if type(switch) is not dict or switch.get("enabled") is not True:
            return None
        try:
            bindings = json.loads(_APP_SERVER_BINDINGS.read_text(encoding="utf-8"))["seats"]
            seat = switch["seat"]
            binding = bindings[seat]
            raw_state = str(switch["state_dir"])
            state_dir = raw_state.replace("~/", str(self._codex_home) + "/", 1)
            socket_path = Path(str(switch["socket"]))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"invalid enabled app-server route {switch_path}: {exc}") from exc
        if binding.get("account") != self._codex_home.name:
            raise ValueError(
                f"app-server seat {seat!r} belongs to account {binding.get('account')!r}, "
                f"not {self._codex_home.name!r}"
            )
        binding_cwd = codex_appserver_contract.resolve_binding_cwd(
            binding, instance_root=_APP_SERVER_BINDINGS.parents[2]
        )
        expected = {
            "codex_bin": str(self.executable),
            "cwd": str(cwd),
            "model": self.launch.model if self.launch else None,
        }
        if self.launch is not None:
            sandbox = codex_permission_native_sandbox(self.launch.native)
            if sandbox is None:
                sandbox = self.launch.native.get("sandbox")
            overrides = codex_permission_native_overrides(self.launch.native)
            raw_overrides = self.launch.native.get("config_overrides")
            if isinstance(raw_overrides, dict):
                overrides = {**overrides, **raw_overrides}
            expected["sandbox"] = sandbox
            expected["approval_policy"] = overrides.get("approval_policy")
        for key, value in expected.items():
            bound = binding_cwd if key == "cwd" else binding.get(key)
            if bound != value:
                raise ValueError(
                    f"app-server seat {seat!r} {key}={bound!r} does not match runtime {value!r}"
                )
        if socket_path.name != "as.sock" or not socket_path.is_absolute():
            raise ValueError(f"app-server public socket must be an absolute as.sock path: {socket_path}")
        argv = [
            sys.executable, str(_APP_SERVER_RUNTIME),
            "--controller-owned", "--manage-writer",
            "--persona", self._persona or seat,
            "--seat", seat,
            "--account", str(binding["account"]),
            "--codex-bin", str(binding["codex_bin"]),
            "--codex-home", str(self._codex_home / ".codex"),
            "--rundir", str(socket_path.parent),
            "--state-dir", state_dir,
            "--sandbox", str(binding["sandbox"]),
            "--approval-policy", str(binding["approval_policy"]),
            "--model", str(binding["model"]),
            "--cwd", binding_cwd,
            "--route-switch", str(switch_path),
        ]
        # Keep the random token safe as a separate argv value at both the
        # controller->supervisor and supervisor->writer boundaries.  A raw
        # token_urlsafe value may begin with "-", which argparse treats as an
        # option and rejects before either process can publish readiness.
        launch_nonce = "n_" + secrets.token_urlsafe(32)
        receipt_path = Path(state_dir) / "input-ready.json"
        from tools import codex_launch_rotation as clr

        self._rotate_at_launch(Path(state_dir), seat, socket_path,
                               pane_target=f"{target.session}:{target.window}.{target.pane}")
        try:
            # T-7432: the expectation follows the supervisor's own decide_thread rule, so a
            # fresh start (rotated, died-before-record, or unmaterialised-no-rollout) never pins
            # an id the supervisor will not resume.
            exp = clr.launch_expectation(Path(state_dir), self._codex_home / ".codex")
            expected_thread = exp.thread_id
            self._retired_thread_ids = exp.retired
            receipt_path.unlink(missing_ok=True)
        except (OSError, KeyError, ValueError, TypeError) as exc:
            raise ValueError(f"cannot prepare app-server readiness receipt: {exc}") from exc
        self._appserver_readiness = (receipt_path, seat, expected_thread, launch_nonce)
        argv += ["--readiness-receipt", str(receipt_path), "--launch-nonce", launch_nonce]
        return CommandSpec(
            argv=tuple(argv), stdin=None, cwd=cwd,
            env={
                "CODEX_HOME": str(self._codex_home / ".codex"),
                "PANTHEON_TMUX_SESSION": target.session,
                "PANTHEON_TMUX_WINDOW": target.window,
                "PANTHEON_TMUX_PANE": target.pane,
            },
        )

    def _rotate_at_launch(self, state_dir: Path, seat: str, socket_path: Path, *,
                          pane_target: str | None = None) -> str | None:
        """T-7432: bounded thread rotation before the launch. The seat is NOT guaranteed down here
        (the controller builds the spec before ``respawn-pane -k``), so a live app-server on the
        seat's public socket declines. Returns the retired thread id when it rotated, else None.
        FAIL OPEN: any exception leaves thread.json exactly as it was and the old thread resumes."""
        persona = self._persona or seat
        try:
            from tools import codex_launch_rotation as clr

            # T-7639: with the seat's pane, an orphaned wrapper still serving as.sock no longer reads as
            # alive (it would block rotation forever); every unknown still reads as alive.
            alive = clr.runtime_alive_reason(socket_path, pane_target=pane_target)
            # T-7723: once per launch; alerts once per orphan episode, clears only when it is gone.
            clr.report_orphan_wrapper(state_dir, alive, clr.default_alert(persona), persona)
            if alive is not None:
                what = alive if clr.is_orphan_wrapper_reason(alive) else "seat runtime is alive"
                print(f"[codex_launch_rotation persona={persona}] declined: {what} "
                      f"({socket_path}); old thread resumes", file=sys.stderr)
                return None
            result = clr.maybe_rotate_at_launch(
                persona=persona, home=self._codex_home, state_dir=state_dir,
                codex_home=self._codex_home / ".codex")
            clr.report_decline(state_dir, result, clr.default_alert(persona))
            if result.status == "rotated":
                print(f"[codex_launch_rotation persona={persona}] {result.reason}", file=sys.stderr)
                return result.retired_thread_id
        except Exception as exc:  # noqa: BLE001
            print(f"[codex_launch_rotation] failed open (old thread resumes): {exc!r}", file=sys.stderr)
        return None

    def _current_thread_id(self, state_dir: Path) -> str | None:
        """The thread id in thread.json NOW, read O_NOFOLLOW from a regular file; else None."""
        fd = -1
        try:
            fd = os.open(state_dir / "thread.json", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            doc = json.loads(os.read(fd, 1 << 20))
        except (OSError, ValueError, UnicodeError):
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        tid = doc.get("thread_id") if type(doc) is dict else None
        return tid if type(tid) is str and tid else None

    def appserver_input_readiness_enabled(self) -> bool:
        return self._appserver_readiness is not None

    def appserver_input_ready(self) -> bool:
        """Validate the exact current-generation writer receipt. Never trusts pixels."""
        return self.appserver_ready_thread_id() is not None

    def appserver_ready_thread_id(self) -> str | None:
        """T-7917: the thread id of the exact current-generation writer receipt once it validates (the
        same checks ``appserver_input_ready`` makes; that method is this one's non-None-ness), else None."""
        if self._appserver_readiness is None:
            return None
        path, persona, expected_thread, nonce = self._appserver_readiness
        fd = -1
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096):
                return None
            raw = os.read(fd, 4097)
            if len(raw) > 4096 or len(raw) != info.st_size:
                return None
            doc = json.loads(raw)
        except (OSError, ValueError, UnicodeError):
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        valid = (
            type(doc) is dict
            and frozenset(doc) == _APP_SERVER_READY_KEYS
            and type(doc.get("schema")) is str
            and doc["schema"] == _APP_SERVER_READY_SCHEMA
            and type(doc.get("persona")) is str
            and doc["persona"] == persona
            and type(doc.get("thread_id")) is str
            and self._thread_matches(doc["thread_id"], expected_thread, path.parent)
            and type(doc.get("launch_nonce")) is str
            and doc["launch_nonce"] == nonce
        )
        return doc["thread_id"] if valid and doc["thread_id"] else None

    def _thread_matches(self, receipt_thread: str, expected: str | None, state_dir: Path) -> bool:
        if expected is not None:
            return receipt_thread == expected
        # T-7432 fresh-after-rotation: the nonce and persona checks stay strict; the thread must be
        # non-empty, equal the CURRENT thread.json id, and differ from the retired id.
        current = self._current_thread_id(state_dir)
        return (bool(receipt_thread) and current is not None and receipt_thread == current
                and receipt_thread not in self._retired_thread_ids)

    def assess_post_start_readiness(
        self,
        *,
        harness: str,
        profile: str,
        baseline: PostStartPaneSample,
        samples: Iterable[PostStartPaneSample],
        now: datetime | None = None,
    ) -> PostStartAssessment:
        """T-4862: fail closed on a codex usage-limit banner that appeared AFTER
        launch (baseline-diffed); otherwise defer to the generic assessment."""
        sample_tuple = tuple(samples)
        resolved_now = now if now is not None else datetime.now(timezone.utc)
        baseline_hit = classify_codex_usage_limit(baseline.text, now=resolved_now)
        for sample in sample_tuple:
            if sample.sha256 == baseline.sha256:
                continue
            hit = classify_codex_usage_limit(sample.text, now=resolved_now)
            if hit is None or (baseline_hit is not None and hit.render_span_sha256 == baseline_hit.render_span_sha256):
                continue
            return PostStartAssessment(
                schema="pantheon-harness-post-start-assessment/v1",
                harness=harness,
                profile=profile,
                status="subscription-cap",
                cause="codex-usage-limit-banner",
                pattern_id="codex-usage-limit-banner",
                baseline_sha256=baseline.sha256,
                capture_count=len(sample_tuple),
                changed_capture_indices=tuple(
                    item.capture_index for item in sample_tuple if item.sha256 != baseline.sha256
                ),
                cap_kind=hit.cap_kind,
                reset_at=hit.reset_at,
            )
        return super().assess_post_start_readiness(
            harness=harness, profile=profile, baseline=baseline, samples=sample_tuple, now=now
        )

    def quota_observer(self, state_dir: Path) -> CodexAppServerQuotaObserver:
        del state_dir
        profile = self.launch.profile if self.launch else "legacy"
        return CodexAppServerQuotaObserver(
            lambda: read_codex_app_server_rate_limits(
                self.executable,
                codex_home=self._codex_home / ".codex",
            ),
            profile=f"codex/{profile}",
        )

    def _append_native_args(self, argv: list[str]) -> None:
        if self.launch is None:
            return
        try:
            validate_codex_permission_native(self.launch.native, role="adapter")
        except PermissionPostureError as exc:
            raise ValueError(str(exc)) from exc
        try:
            sandbox = codex_permission_native_sandbox(self.launch.native)
        except PermissionPostureError as exc:
            raise ValueError(str(exc)) from exc
        if sandbox is None:
            sandbox = self.launch.native.get("sandbox")
        if isinstance(sandbox, str):
            argv.extend(["--sandbox", sandbox])
        try:
            posture_overrides = codex_permission_native_overrides(self.launch.native)
        except PermissionPostureError as exc:
            raise ValueError(str(exc)) from exc
        raw_overrides = self.launch.native.get("config_overrides")
        overrides: dict[str, Any] = dict(posture_overrides)
        if isinstance(raw_overrides, dict):
            overrides.update(raw_overrides)
        if overrides:
            for key, value in sorted(overrides.items()):
                argv.extend(["--config", f"{key}={_toml_scalar(value)}"])

    def _append_writable_root_args(self, argv: list[str]) -> None:
        if self.launch is None:
            return
        for root in self.launch.writable_roots:
            argv.extend(["--add-dir", str(root)])

    # -------------------------------------------------------------------------
    # Partition 1 — Generalized surfaces
    # -------------------------------------------------------------------------

    def standing_prompt_filename(self) -> str:
        """Return "AGENTS.md" — the codex-native standing-prompt filename.

        Codex auto-loads AGENTS.md from the working directory (dir-scoped).
        Stronger levers: model_instructions_file (full base-prompt replacement),
        developer_instructions.  Degrades when git is not detected (run with
        ``codex -C <repo>`` or ``--skip-git-repo-check`` to avoid scope degradation).

        Note: the running daemon as of 2026-06-09 has NO AGENTS.md or
        model_instructions_file set (stock defaults); standing prompt is an open
        deployment gap (Recovery harvest §A1).
        """
        return "AGENTS.md"

    def mcp_server_config_path(self) -> Path:
        """Return ~/.codex/config.toml — where [mcp_servers.<id>] tables are declared.

        BINDING DELTA from claude (TWO non-mechanical differences):
          (a) Transport: ``--url`` is streamable-HTTP ONLY.  The Pantheon bridge
              serves legacy SSE; codex required a stdio shim (T-0714 FINDING 1).
          (b) Cross-user perms: /home/claude is 0750; codex (uid N) cannot
              traverse.  MCP binary must be deployed to a codex-owned path
              (T-0714 FINDING 2).

        Callers must account for these binding deltas; mechanical key-name
        translation alone is insufficient for MCP wiring.
        """
        return self._codex_home / ".codex" / "config.toml"

    def hooks_config_path(self) -> Path:
        """Return ~/.codex/hooks.json — the codex-native hooks config file.

        Codex supports hooks inline in config.toml as [[hooks.<Event>]] tables OR
        in a separate hooks.json.  This binding returns the standalone file path.
        The current event catalog is returned by ``capabilities()``. This path
        does not imply that every hook is configured or trusted.
        """
        return self._codex_home / ".codex" / "hooks.json"

    def spawn_subagent(self, role: str, config_overrides: dict[str, Any]) -> dict[str, Any]:
        """Return a codex spawn_agent descriptor for the given role.

        Codex uses native multi_agent (features.multi_agent=true, live-verified):
        spawn_agent / send_input / wait_agent / resume_agent / close_agent.
        Roles map to [agents.<name>] tables in config.toml with per-role config_file.
        Bounds are first-class: agents.max_depth / max_threads /
        job_max_runtime_seconds.

        Persona worker-configs (implementer/reviewer) BUILT + live-verified
        2026-06-09 (T-1045 / Recovery; agents/implementer.toml + agents/reviewer.toml +
        AGENTS.md committed to codex-config). Full cycle proven: root spawn_agent
        (implementer role) -> codex spawned a distinct-identity worker (gpt-5.5 high
        from [agents.implementer]) that received the Pantheon implementer system
        prompt, did real committed file/git work, and was collected via wait_agent.
        This is the ORG-031 proof that codex maps cleanly onto the dispatch pattern.

        Two load-bearing spawn learnings (T-1045):
          - The [agents.<role>] config_file MUST set ``model`` explicitly. Omitting
            it (relying on inherit) fails the spawn: "multi-agent spawn rejected role
            fork, then failed child model resolution". Setting model=gpt-5.5 unblocked.
          - The spawn must be FRESH (not a full-history fork) when overriding role.
          - Role discipline attaches via ``developer_instructions`` inside the
            config_file (= the role system prompt); shared base discipline lives in
            ~/.codex/AGENTS.md. [agents.<name>] itself takes only config_file +
            description (no per-agent instructions key).

        No TeamCreate analog — codex spawns per-agent, not per-team.

        Shape (skeleton stub; not wired to real subprocess):
            {"harness": "codex", "role": role, "multi_agent": True,
             "spawn_tool": "spawn_agent", "config_overrides": config_overrides}
        """
        return {
            "harness": "codex",
            "role": role,
            "multi_agent": True,
            "spawn_tool": "spawn_agent",
            "config_overrides": config_overrides,
        }

    def resume_session(self, session_id: str) -> dict[str, Any]:
        """Return the current ``codex exec resume <id>`` descriptor.

        The resume-by-id concept generalizes; storage and surrounding recovery
        mechanics still do not:

          - Storage: ~/.codex/*.sqlite (SQLite), NOT JSONL; no message.usage.
          - Mechanism: ``codex exec resume <id>`` for headless continuation
            rather than Claude's flag shape.
          - Frame sentinels: codex TUI frame does not match the ``╭─╮``/``❯``
            patterns that context-fill-monitor, restart-drain, inbox-consumer, and
            ho-resumer depend on.

        Do not arm Claude TUI/session monitors against Codex merely because
        explicit resume exists.

        The legacy dict shape is retained for callers that have not moved to
        ``build_resume`` yet.
        """
        return {
            "harness": "codex",
            "cli_args": ["exec", "resume", "--json", session_id],
            "session_id": session_id,
        }

    def exec_headless(self, prompt: str, **kwargs: Any) -> list[str]:
        """Return ["codex", "exec", prompt] — the codex headless execution args.

        ``codex exec`` (alias: ``codex e``) is the ``claude -p`` analog.

        Args:
            prompt: the prompt string to pass to ``codex exec``.
            **kwargs: reserved for future harness-specific flags.

        Returns:
            CLI args list suitable for subprocess.run().

        Note: if any MCP server is configured with ``required=true``, ``codex exec``
        will EXIT on MCP-start failure (vs the interactive TUI's graceful-degrade).
        Callers must ensure required MCPs are reachable before running headless.
        """
        return [str(self.executable), "exec", prompt]

    def auth_status(self) -> dict[str, Any]:
        """Return auth state dict for codex.

        BINDING DELTA from claude — OAuth-vs-API-key distinction has capability
        consequences the mechanical map hides:

          - The running daemon uses the operator's ChatGPT-Plus OAuth session (device-code
            flow), NOT an API key.  Auth stored at ~/.codex/auth.json (0600).
          - OAuth session unlocks built-in multimodal tools (e.g. image_gen) keyless
            off the ChatGPT-Plus quota; the API-key path may NOT expose these tools.
            (Recovery harvest §A7; undocumented in any SOP/ADR as of 2026-06-09.)

        Shape:
            {"harness": "codex",
             "key_source": "oauth",
             "auth_file": "<codex_home>/.codex/auth.json",
             "oauth_note": "OAuth session unlocks built-in tools (e.g. image_gen) ..."}
        """
        return {
            "harness": "codex",
            "key_source": "oauth",
            "auth_file": str(self._codex_home / ".codex" / "auth.json"),
            "observed_state": self.auth_descriptor().observed_state,
            "descriptor_only": True,
            "oauth_note": (
                "OAuth session (ChatGPT-Plus device-code flow) unlocks built-in "
                "multimodal tools (e.g. image_gen) keyless off the Plus quota.  "
                "The API-key path may NOT expose these tools (Recovery harvest §A7)."
            ),
        }

    # -------------------------------------------------------------------------
    # Partition 2 — Bridge surfaces
    # -------------------------------------------------------------------------

    def inject_inbound(self, message: str, **kwargs: Any) -> None:
        """Compatibility shim over durable maildir delivery.

        BRIDGE SURFACE — this is the central proven harness-specific finding:

          - OUTBOUND works: codex MCP tool-call → curl sendMessage → 200 → device
            (live-verified T-0714).
          - INBOUND does NOT generalize: claude inbound rides
            ``capabilities.experimental.claude/channel`` which codex does NOT
            implement.  Live test (T-0714): Telegram messages reached the bridge
            SSE session but never appeared as a turn in the codex pane.
          - Codex inbound = poll-and-inject via ``tmux send-keys`` (live kick) or
            ``codex exec`` per-inbound.  No Telegram plugin in codex's marketplace;
            not turnkey (SOP §12.4).

        Durable queueing is structural delivery, not a claim that a pane has
        acknowledged the turn.  New callers should use ``deliver_inbound`` and
        inspect its receipt.
        """
        request = InboundRequest(
            message=message,
            correlation_id=str(kwargs.pop("correlation_id", "legacy-inbound")),
            source=str(kwargs.pop("source", "legacy")),
            reply_route={str(key): str(value) for key, value in kwargs.items()},
        )
        self.deliver_inbound(request)
        return None
    def approval_defaults(self) -> dict[str, Any]:
        """Return codex unattended-mode approval and hook-trust defaults.

        THREE orthogonal axes — ALL must be pre-answered at bringup or the daemon
        wedges on a tool call:

          (1) approval_policy="never" — silences model-generated *shell/command*
              prompts ONLY. ``trust_level`` alone does NOT silence prompts
              (live-proven, Recovery harvest §B2 + §3).
          (2) sandbox_mode="danger-full-access" — ORG-031 §(ii) as amended
              (the operator TG 11733/11741/11742, T-4929): every harness runs fully
              unlocked; the unix account is the security boundary, not the
              harness sandbox. No workspace-write sub-config applies.
          (3) [mcp_servers.<srv>.tools.<tool>] approval_mode="approve" — a SEPARATE
              per-MCP-tool gate, INDEPENDENT of approval_policy. Live find
              2026-06-09 (T-1033): under approval_policy="never", a freshly-
              registered MCP tool STILL prompts on first use (codex wedged on
              "Allow the telegram MCP server to run tool 'reply'?"). Must be
              pre-set per tool (or "Always allow" once in-TUI, which persists
              exactly that one tool). Claude has no exact analog.

        Hook trust: new hooks also require explicit /hooks trust (or managed
        requirements.toml, or --dangerously-bypass-hook-trust).  Pre-answered
        at bringup per the wedge-bypass script.

        Shape (ORG-031 §(ii) as amended + the per-tool MCP gate):
            {"approval_policy": "never",
             "sandbox_mode": "danger-full-access",
             "mcp_tool_approval": "approve",  # per [mcp_servers.*.tools.*]
             "hook_trust": "--dangerously-bypass-hook-trust"}
        """
        return {
            "approval_policy": "never",
            "sandbox_mode": "danger-full-access",
            # Per-MCP-tool gate, independent of approval_policy (T-1033 live find):
            # set [mcp_servers.<srv>.tools.<tool>] approval_mode="approve" per tool.
            "mcp_tool_approval": "approve",
            "hook_trust": "--dangerously-bypass-hook-trust",
        }

    # -------------------------------------------------------------------------
    # Partition 3 — NOT abstracted (per-harness documented attributes)
    # -------------------------------------------------------------------------

    @property
    def sandbox_config(self) -> dict[str, Any]:
        """Codex sandbox and approval policy config (ORG-031 §(ii) as amended).

        approval_policy × sandbox_mode (2 orthogonal axes). Full-unlock default
        per the operator TG 11733/11742 (T-4929); see HarnessAdapter.approval_defaults
        for the principle. ``sandbox_workspace_write`` only applies to
        workspace-write and is not part of the default.

        Ratified config:
            approval_policy="never"
            sandbox_mode="danger-full-access"

        Backup of pre-unattended config at: ~/.codex/config.toml.bak.preunattended
        """
        return {
            "harness": "codex",
            "approval_policy": "never",
            "sandbox_mode": "danger-full-access",
            "config_backup": "~/.codex/config.toml.bak.preunattended",
            "ratified_by": "ORG-031 §(ii) as amended; the operator TG 11733/11742",
        }

    @property
    def profiles_config(self) -> dict[str, Any]:
        """Codex profile layering config.

        ``codex -p <name>`` layers $CODEX_HOME/<name>.config.toml +
        [permissions.<name>].  No claude-code analog.
        """
        return {
            "harness": "codex",
            "mechanism": "-p <name> layers $CODEX_HOME/<name>.config.toml + [permissions.<name>]",
            "description": (
                "Profile layering via -p <name>; no claude-code analog. "
                "Each profile can extend base config with additional permissions."
            ),
        }

    @property
    def app_server_config(self) -> dict[str, Any]:
        """Codex app-server / remote-control / exec-server config.

        Experimental JSON-RPC daemons; no claude-code analog.
        """
        return {
            "harness": "codex",
            "supported": True,
            "surfaces": ["app-server", "remote-control", "exec-server"],
            "description": (
                "Experimental JSON-RPC daemon surfaces. No claude-code analog. "
                "Not currently used in Pantheon; documented for completeness."
            ),
        }

    @property
    def cloud_config(self) -> dict[str, Any]:
        """Codex cloud-task ingest config.

        Codex cloud-task ingest surface; no claude-code analog.
        """
        return {
            "harness": "codex",
            "supported": True,
            "description": (
                "Codex cloud-task ingest surface. No claude-code analog. "
                "Not currently used in Pantheon; documented for completeness."
            ),
        }

    @property
    def doctor_config(self) -> dict[str, Any]:
        """Codex doctor / health-check config.

        ``codex doctor`` provides structured env/runtime/install/search health output.

        Note: ``codex doctor`` reports a git warning when repo is not detected in
        the home dir; run with ``codex -C <repo>`` or ``--skip-git-repo-check``
        to avoid scope degradation (Recovery harvest §C).

        An org-tier codex-doctor-equivalent for Pantheon is an open follow-up
        (Recovery harvest §D5; target=recovery, unfiled).
        """
        return {
            "harness": "codex",
            "command": "codex doctor",
            "description": (
                "Structured env/runtime/install/search health output. "
                "Run with 'codex -C <repo>' or '--skip-git-repo-check' to avoid "
                "git-scope degradation (Recovery harvest §C). "
                "Org-tier Pantheon health equiv is an open follow-up (Recovery harvest §D5)."
            ),
        }


def _codex_usage(value: Any) -> Usage | None:
    if not isinstance(value, dict):
        return None
    return Usage(
        input_tokens=_optional_int(value.get("input_tokens")),
        cached_input_tokens=_optional_int(value.get("cached_input_tokens")),
        output_tokens=_optional_int(value.get("output_tokens")),
        reasoning_output_tokens=_optional_int(value.get("reasoning_output_tokens")),
    )


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def ensure_project_trusted(codex_home: Path, cwd: Path) -> bool:
    """Idempotently mark ``cwd`` as a codex-trusted project directory.

    codex's ``trust_level`` (per-project, under ``[projects."<cwd>"]`` in
    ``~/.codex/config.toml``) gates the one-time first-run "Do you trust the
    contents of this directory?" startup modal specifically -- a SEPARATE,
    orthogonal axis from ``approval_policy`` (which gates ongoing per-tool
    approval prompts during a session and is already pre-answered
    ``"never"`` in every codex role's manifest native config; live-verified
    distinction: ``knowledge/episodic/2026-06-04-codex-harness-abstraction-
    synthesis/recovery-bringup-gap-harvest-2026-06-09.md``). Pre-establishing
    trust here means the real bringup path
    (``runtime_controller._start_runtime``) never needs to dismiss a trust
    dialog by keystroke -- see ``tools.codex_modal`` for the keystroke-risk
    half of first-run-modal safety (the drifty update-available modal, which
    has no config lever). Trust-dialog-gates-on-trust_level is live-probed:
    ``bugs/harness-swap-bench-second-claude-live-poller-blank-pane.md``.

    Never overwrites an EXISTING ``[projects."<cwd>"]`` table, even one
    without ``trust_level`` or with a value other than ``"trusted"`` -- an
    operator's prior explicit choice (including an explicit distrust) is
    left alone; only a project with NO entry at all gets a fresh trusted
    block appended. Refuses (raises) rather than blind-appending into a
    config.toml it cannot parse -- never risk corrupting or duplicating a
    table in unknown content.

    Pure config-file mutation -- never touches a live pane. Returns True iff
    ``config.toml`` was modified.
    """
    config_path = codex_home / "config.toml"
    cwd_key = str(cwd)
    try:
        existing_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing_text = ""
    try:
        parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-append a trust entry into unparseable content"
        ) from exc
    projects = parsed.get("projects")
    if isinstance(projects, dict) and cwd_key in projects:
        return False
    codex_home.mkdir(parents=True, exist_ok=True)
    with config_path.open("a", encoding="utf-8") as handle:
        handle.write(f'\n[projects.{_toml_scalar(cwd_key)}]\ntrust_level = "trusted"\n')
    return True


_PROJECT_TABLE_HEADER_RE = re.compile(r'^\[projects\.(.+)\]\s*$')


def _prune_stale_project_entries(text: str) -> tuple[str, int]:
    """Pure text-in/text-out core of the project-trust GC pass (T-2600).

    ``ensure_project_trusted`` appends a fresh ``[projects."<cwd>"]`` table
    per bringup cwd and never prunes -- disposable bench-run cwds (mostly
    ``/tmp/tmp*``) accumulate dead entries forever. This removes ONLY
    ``[projects."<path>"]`` table blocks whose ``<path>`` no longer exists
    as a directory on disk. A deleted directory can never legitimately need
    its trust entry again -- codex re-establishes trust on next real use of
    a real path -- so this is safe; an entry whose path still exists is
    NEVER touched, even one with a non-``"trusted"`` value or extra
    hand-added keys (an operator's explicit prior choice is out of scope
    for a dead-path GC).

    Everything else in *text* -- every other table (``[sandbox_workspace_
    write]``, ``[tui.*]``, etc.), every root-scope key (``check_for_update_
    on_startup`` and friends), and the formatting of surviving content -- is
    preserved byte-for-byte. This is deliberately NOT a
    parse-with-tomllib-then-write-back round trip: stdlib ``tomllib`` is
    read-only, and reaching for a TOML-writing library (``tomlkit`` /
    ``tomli_w``) to do a GC pass would be a new dependency for what's really
    a targeted deletion. Instead this mirrors ``_insert_root_level_toml_bool``
    / ``_insert_into_toml_table`` above: line-based text surgery, using
    ``tomllib`` only to (a) validate the input parses and (b) decode each
    project table's key correctly (TOML string-escaping is non-trivial;
    letting ``tomllib`` do it beats hand-rolling an unescaper).

    A project table's content is its header line plus every following
    non-blank line up to (not including) the next blank line or the next
    ``[``-starting table header, whichever comes first -- covering tables
    with extra operator-added keys, not just the fixed two-line shape this
    module itself writes. A single blank line immediately preceding a
    pruned table's header is removed along with it (that blank line was
    written as part of THIS entry's own append, per ``ensure_project_
    trusted``'s ``f'\\n[projects....'`` format) unless a preceding removed
    block already claimed it -- this keeps adjacent dead/dead and dead/live
    boundaries clean: no doubled blank lines, no lost separator for a
    surviving neighbor.

    Raises RuntimeError on unparseable *text* -- same posture as
    ``ensure_project_trusted``: never guess at which tables are dead inside
    content that doesn't even parse.

    Returns ``(text, 0)`` unchanged when there is nothing to prune --
    idempotent no-op, including when *text* has no ``[projects]`` table at
    all.
    """
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            "codex config.toml text is not valid TOML -- refusing to guess "
            "which [projects.*] tables are dead in unparseable content"
        ) from exc
    projects = parsed.get("projects")
    if not isinstance(projects, dict) or not projects:
        return text, 0
    dead_keys = {key for key in projects if not Path(key).is_dir()}
    if not dead_keys:
        return text, 0

    lines = text.splitlines(keepends=True)
    keep = [True] * len(lines)
    pruned = 0
    index = 0
    while index < len(lines):
        match = _PROJECT_TABLE_HEADER_RE.match(lines[index])
        if match is None:
            index += 1
            continue
        try:
            header_key = next(iter(tomllib.loads(lines[index] + "_x = 1\n")["projects"]))
        except (tomllib.TOMLDecodeError, KeyError, StopIteration):
            index += 1
            continue
        if header_key not in dead_keys:
            index += 1
            continue
        block_start = index
        if block_start > 0 and lines[block_start - 1].strip() == "" and keep[block_start - 1]:
            block_start -= 1
        block_end = index + 1
        while (
            block_end < len(lines)
            and lines[block_end].strip() != ""
            and not lines[block_end].lstrip().startswith("[")
        ):
            block_end += 1
        for i in range(block_start, block_end):
            keep[i] = False
        pruned += 1
        index = block_end
    if pruned == 0:
        return text, 0
    new_text = "".join(line for line, kept in zip(lines, keep) if kept)
    return new_text, pruned


def gc_stale_project_trust_entries(codex_home: Path) -> int:
    """Prune ``[projects."<path>"]`` entries whose path no longer exists.

    Standalone maintenance pass -- deliberately NOT called from
    ``ensure_project_trusted`` or anywhere on the bringup hot path (T-2600).
    Folding GC into that already-hot, per-bringup call would turn its
    documented no-op-on-repeat-call behavior into one that can mutate
    config.toml on every session start; that's a production-activation
    decision distinct from authoring and testing the GC logic itself, and is
    deliberately left to a separate follow-up (whether to wire this into
    ``ensure_project_trusted``, a periodic timer, or leave it manual/CLI-run
    via ``gc_trust_entries_cli`` below).

    Pure config-file mutation -- never touches a live pane. Returns the
    number of entries pruned; 0 (no write) if ``config.toml`` is absent, has
    no ``[projects]`` table, or has nothing stale -- idempotent, matching
    ``ensure_project_trusted``'s own no-write-when-unchanged contract.
    """
    config_path = codex_home / "config.toml"
    try:
        existing_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    new_text, pruned = _prune_stale_project_entries(existing_text)
    if pruned:
        config_path.write_text(new_text, encoding="utf-8")
    return pruned


def gc_trust_entries_cli(argv: list[str] | None = None) -> int:
    """Thin, manually-runnable consumer for ``gc_stale_project_trust_entries``.

    Ops/manual surface only -- guarded behind ``__main__`` below, never run
    as an import side effect. NOT wired into any bringup path or timer
    (T-2600 scope); periodic activation is a separate follow-up decision.
    """
    parser = argparse.ArgumentParser(
        description='Prune dead [projects."<path>"] trust entries from codex config.toml.',
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=Path.home() / ".codex",
        help="codex home directory containing config.toml (default: ~/.codex)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report how many entries WOULD be pruned; never writes",
    )
    args = parser.parse_args(argv)
    config_path = args.codex_home / "config.toml"

    if args.dry_run:
        try:
            existing_text = config_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            print("gc_trust_entries_cli: no config.toml found; nothing to prune")
            return 0
        _new_text, pruned = _prune_stale_project_entries(existing_text)
        noun = "entry" if pruned == 1 else "entries"
        print(f"gc_trust_entries_cli: would prune {pruned} stale project {noun} (dry-run, no write)")
        return 0

    pruned = gc_stale_project_trust_entries(args.codex_home)
    noun = "entry" if pruned == 1 else "entries"
    print(f"gc_trust_entries_cli: pruned {pruned} stale project {noun} from {config_path}")
    return 0


_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(key: str) -> str:
    """Return *key* formatted as a syntactically valid TOML key.

    Bare (unquoted) if it matches TOML's bare-key charset (letters, digits,
    underscore, hyphen); quoted otherwise. Load-bearing for codex's own
    ``hide_gpt-5.1-codex-max_migration_prompt`` notice key: it contains a
    literal ``.``, which TOML would otherwise parse as dotted-key table
    nesting (``hide_gpt-5`` -> ``1-codex-max_migration_prompt``) rather than
    one flat key -- exactly the byte sequence the wedge-map's own citation
    shows quoted (``knowledge/episodic/2026-08-05-codex-startup-wedge-map/
    notes.md`` wedge #4).
    """
    if _BARE_TOML_KEY_RE.match(key):
        return key
    return _toml_scalar(key)


def _insert_root_level_toml_bool(existing_text: str, key: str, value: bool) -> str:
    """Insert ``key = value`` as a bare ROOT-scope TOML key into ``existing_text``.

    Unlike ``ensure_project_trusted``'s own append-at-end style (safe there
    because it appends a brand-new ``[table]``), a bare key appended after an
    existing ``[table]`` header would silently become a member of that table
    instead of root scope -- TOML scopes any key to whichever ``[table]``
    most recently preceded it. This walks the existing text for the FIRST
    line that opens a table (a line whose stripped form starts with ``[``)
    and inserts before it, so the key lands at root scope regardless of what
    tables already exist or the call order relative to other config-seed
    writers. Appends at file end (root scope, since no table exists yet) if
    there is no table header at all.

    Naive to a table-header-shaped byte sequence appearing mid-value (e.g. a
    multi-line array literal opening bracket alone at column 0) -- an
    accepted simplification for a text this module itself writes and that
    codex only otherwise appends simple scalar/table content to, mirroring
    ``ensure_project_trusted``'s own text-based (non-round-tripping) approach.
    """
    line = f"{_toml_key(key)} = {_toml_scalar(value)}\n"
    lines = existing_text.splitlines(keepends=True)
    for index, existing_line in enumerate(lines):
        if existing_line.lstrip().startswith("["):
            return "".join(lines[:index]) + line + "".join(lines[index:])
    prefix = existing_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + line


def _insert_into_toml_table(
    existing_text: str, table_name: str, new_keys: dict[str, bool | str]
) -> str:
    """Insert ``new_keys`` into ``[table_name]`` within ``existing_text``.

    If ``[table_name]`` does not already appear as its own header line,
    appends a fresh ``[table_name]`` block (with ``new_keys``) at file end --
    always TOML-legal regardless of what precedes it. If the table already
    exists, inserts the new key lines into its body (right before the next
    table header, or at EOF if it is the last table) rather than declaring a
    duplicate header, which TOML forbids.

    ``table_name`` may itself be dotted (e.g. ``"notice.model_migrations"``)
    -- TOML's own dotted-table-header syntax, so the header line lands as a
    nested table without any special-casing here. ``new_keys`` values may be
    ``bool`` (T-2597's ``[notices]`` hide-key seeding) or ``str`` (T-2674's
    ``[notice.model_migrations]`` from-model -> to-model seeding); both are
    already handled generically by ``_toml_scalar``/``_toml_key``, including
    quoting dotted-looking keys like ``"gpt-5.1-codex-max"`` or
    ``"gpt-5.4"``.
    """
    body_lines = [f"{_toml_key(k)} = {_toml_scalar(v)}\n" for k, v in sorted(new_keys.items())]
    header = f"[{table_name}]"
    lines = existing_text.splitlines(keepends=True)
    header_index = next(
        (index for index, existing_line in enumerate(lines) if existing_line.strip() == header),
        None,
    )
    if header_index is None:
        prefix = existing_text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        return f"{prefix}\n{header}\n" + "".join(body_lines)
    insert_at = header_index + 1
    while insert_at < len(lines) and not lines[insert_at].lstrip().startswith("["):
        insert_at += 1
    head = "".join(lines[:insert_at])
    if head and not head.endswith("\n"):
        # T-6295: an unterminated last line (table is last, no trailing newline)
        # would otherwise get the first new key glued onto it.
        head += "\n"
    return head + "".join(body_lines) + "".join(lines[insert_at:])


def ensure_update_check_disabled(codex_home: Path) -> bool:
    """Idempotently set ``check_for_update_on_startup = false`` at config.toml
    root scope, and ``apps = false`` under ``[features]``.

    T-6257: the built-in ``codex_apps`` service (ChatGPT apps/connectors, the
    stable ``apps`` feature, default on in the pinned codex-cli 0.147.0 per
    ``codex features list``) failed to initialize on repeated Artisan launches,
    including the T-5023 bounded relaunch. No fleet seat uses ChatGPT apps, and
    0.147.0 has no optional-MCP startup-grace key, so the supported control on
    the pin is to not start the service at all. Same respect-prior-choice rule:
    an explicit ``features.apps`` is left alone. If ``features`` is declared in a
    shape a ``[features]`` block cannot extend (dotted keys, inline table) the
    apps seed is skipped rather than writing invalid TOML.

    T-2597 wedge-map wedges #2 (blocking "Update available!" 1/2/3 picker)
    and #3 (non-blocking update banner): both read the same cached
    ``version.json`` via codex's ``get_upgrade_version`` (
    ``codex-rs/tui/src/updates.rs``), gated on this single top-level boolean
    (default ``true``, ``codex-rs/config/src/config_toml.rs:470-473``). This
    one key categorically retires both surfaces rather than papering over
    either -- the highest-value single fix in the wedge map. ``codex_modal``
    stays wired as fallback insurance (per the wedge-map's own
    recommendation) for a not-yet-migrated ``codex_home`` or a future
    version that adds a code path ignoring this flag.

    Never overwrites an existing explicit ``check_for_update_on_startup``
    value -- mirrors ``ensure_project_trusted``'s respect-prior-choice
    philosophy; an operator's earlier explicit choice (including re-enabling
    the check) is left alone.

    Pure config-file mutation -- never touches a live pane. Returns True iff
    ``config.toml`` was modified.
    """
    config_path = codex_home / "config.toml"
    try:
        existing_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing_text = ""
    try:
        parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-insert an update-check entry into unparseable content"
        ) from exc
    new_text = existing_text
    if "check_for_update_on_startup" not in parsed:
        new_text = _insert_root_level_toml_bool(new_text, "check_for_update_on_startup", False)
    features = parsed.get("features")
    if not (isinstance(features, dict) and "apps" in features):
        candidate = _insert_into_toml_table(new_text, "features", {"apps": False})
        try:
            if tomllib.loads(candidate).get("features", {}).get("apps") is False:
                new_text = candidate
            else:
                _worker_guard_log(f"{config_path}: apps seed skipped, [features] apps=false did not take effect")
        except tomllib.TOMLDecodeError:
            _worker_guard_log(f"{config_path}: apps seed skipped, [features] is not extendable (inline or dotted)")
    if new_text == existing_text:
        return False
    codex_home.mkdir(parents=True, exist_ok=True)
    config_path.write_text(new_text, encoding="utf-8")
    return True


# T-2597 wedge #4: codex-rs's Notice struct hide_*_migration_prompt fields
# are a FIXED, compile-time enum -- NOT a generic per-model-slug template.
# Extracted 2026-08-05 via `strings -n 4 <vendor-binary> | grep -o
# 'hide_[a-zA-Z0-9_.-]*'` against the PINNED codex 0.146.0 rust binary
# (/usr/bin/codex is a Node wrapper, not the vendor binary itself; the real
# target is /usr/lib/node_modules/@openai/codex/node_modules/@openai/
# codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex). Corroborated
# by knowledge/episodic/2026-08-05-codex-startup-wedge-map/notes.md wedge #4
# (codex-rs/config/src/types.rs:816-833, codex-rs/tui/src/app.rs:148-149):
# these are the ONLY two migration keys this exact build recognizes. A NEW
# key appears any time OpenAI ships a new default-model migration -- re-run
# the same strings|grep recipe against the then-pinned binary when the
# executable version changes or the live model catalog churns.
_KNOWN_MODEL_MIGRATION_HIDE_KEYS: dict[str, str] = {
    "gpt-5.1": "hide_gpt5_1_migration_prompt",
    "gpt-5.1-codex-max": "hide_gpt-5.1-codex-max_migration_prompt",
}

# T-2674: model-upgrade presets that have NO hide_*_migration_prompt key in
# the pinned binary (see _KNOWN_MODEL_MIGRATION_HIDE_KEYS above) but CAN
# still be suppressed by pre-seeding the acknowledgment codex itself writes
# to config.toml's [notice.model_migrations] table on manual dismissal
# (verified live during T-2599's real-home wet-run, codex-cli 0.146.0:
# dismissing the modal writes "<from-model>" = "<to-model>"). Because that
# entry is what suppresses the modal after acknowledgment, pre-seeding it is
# equivalent by construction -- no separate wet-run needed for this ticket.
# Hardcoded, same shape/precedent as _KNOWN_MODEL_MIGRATION_HIDE_KEYS above --
# deriving the mapping from a live server-fetched cache at seed-time would be
# a fragile source for what is otherwise a static config write. Any active
# slug in NEITHER this dict nor _KNOWN_MODEL_MIGRATION_HIDE_KEYS is NOT
# covered here -- tools.codex_modal's keystroke fallback (T-2599) is the
# safety net for unknown/future presets.
_KNOWN_MODEL_MIGRATIONS: dict[str, str] = {
    "gpt-5.4": "gpt-5.6-terra",
    "gpt-5.4-mini": "gpt-5.6-luna",
}


def ensure_model_migration_prompts_hidden(
    codex_home: Path,
    models_cache_path: Path | None = None,
) -> bool:
    """Idempotently pre-seed migration-prompt suppression config for active,
    known model-migration presets.

    T-2597 wedge-map wedge #4: a blocking full-screen "switch model" modal
    fires when the CURRENT default model has a server-fetched ``ModelUpgrade``
    preset (cached in ``<codex_home>/models_cache.json``, NOT in the OSS
    repo) and the matching suppression config isn't set. There is no
    reliable signal, short of asking codex itself, for which model will
    actually be selected as "current default" at launch time
    (``models_cache.json`` carries no is-default flag) -- so rather than
    guess, this scans EVERY model in the cache for an active ``upgrade`` and
    seeds suppression for any whose slug is known, via ONE of two levers
    depending on which the pinned binary supports for that slug:

    - ``[notices]`` hide-keys (``_KNOWN_MODEL_MIGRATION_HIDE_KEYS``) --
      a fixed, compile-time set of ``hide_*_migration_prompt`` booleans.
    - ``[notice.model_migrations]`` acknowledgment entries
      (``_KNOWN_MODEL_MIGRATIONS``, T-2674) -- the SAME
      ``"<from-model>" = "<to-model>"`` entry codex itself writes on manual
      dismissal; pre-seeding it produces the identical suppressed state.
      Covers presets with no hide-key in the pinned binary (live-verified
      2026-08-05: gpt-5.4 -> gpt-5.6-terra and gpt-5.4-mini -> gpt-5.6-luna).

    Seeding either lever for a migration that turns out not to be in use is
    harmless (never touches a live pane); seeding all currently-active known
    ones correctly covers whichever model actually launches.

    KNOWN RESIDUAL GAP (documented, not fixed by this function): an active
    upgrade whose slug is in NEITHER ``_KNOWN_MODEL_MIGRATION_HIDE_KEYS`` nor
    ``_KNOWN_MODEL_MIGRATIONS`` has no suppression lever this function knows
    of -- ``tools.codex_modal``'s keystroke fallback (T-2599) is the safety
    net for that case (unknown/future presets, e.g. a new default-model
    migration OpenAI ships later).

    No-ops (returns False, never raises) if ``models_cache.json`` is absent
    or unparseable -- a brand-new ``codex_home`` predates any server-fetched
    cache and cannot be probed pre-launch; this narrow gap self-heals on the
    next relaunch once the cache exists. Never re-fetches the cache itself
    (read-only against whatever codex last wrote there) and never overwrites
    an existing explicit value for a key it would otherwise seed, in either
    table.

    Pure config-file mutation -- never touches a live pane. Returns True iff
    ``config.toml`` was modified.
    """
    cache_path = (
        models_cache_path if models_cache_path is not None else codex_home / "models_cache.json"
    )
    try:
        cache_text = cache_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    try:
        cache = json.loads(cache_text)
    except json.JSONDecodeError:
        return False
    models = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(models, list):
        return False
    active_slugs = {
        model.get("slug")
        for model in models
        if isinstance(model, dict)
        and isinstance(model.get("slug"), str)
        and isinstance(model.get("upgrade"), dict)
    }
    candidate_keys = {
        _KNOWN_MODEL_MIGRATION_HIDE_KEYS[slug]: True
        for slug in active_slugs
        if slug in _KNOWN_MODEL_MIGRATION_HIDE_KEYS
    }
    candidate_migrations = {
        slug: _KNOWN_MODEL_MIGRATIONS[slug]
        for slug in active_slugs
        if slug in _KNOWN_MODEL_MIGRATIONS
    }
    if not candidate_keys and not candidate_migrations:
        return False

    config_path = codex_home / "config.toml"
    try:
        existing_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing_text = ""
    try:
        parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-insert a notices entry into unparseable content"
        ) from exc
    existing_notices = parsed.get("notices")
    existing_notices = existing_notices if isinstance(existing_notices, dict) else {}
    new_keys = {k: v for k, v in candidate_keys.items() if k not in existing_notices}

    existing_notice_table = parsed.get("notice")
    existing_notice_table = existing_notice_table if isinstance(existing_notice_table, dict) else {}
    existing_migrations = existing_notice_table.get("model_migrations")
    existing_migrations = existing_migrations if isinstance(existing_migrations, dict) else {}
    new_migrations = {
        slug: to_model
        for slug, to_model in candidate_migrations.items()
        if slug not in existing_migrations
    }

    if not new_keys and not new_migrations:
        return False
    codex_home.mkdir(parents=True, exist_ok=True)
    new_text = existing_text
    if new_keys:
        new_text = _insert_into_toml_table(new_text, "notices", new_keys)
    if new_migrations:
        new_text = _insert_into_toml_table(new_text, "notice.model_migrations", new_migrations)
    config_path.write_text(new_text, encoding="utf-8")
    return True


WORKER_GUARD_MATCHER = "Bash|apply_patch"
# T-4395: Codex FAILS OPEN on a hook timeout (T-4321's live test), so this must sit well above
# the guard's own fail-closed clock (worker_guard_v2.DECIDE_DEADLINE_S, T-4389): the guard's
# deny then always wins the race. tools/test_worker_guard_v2.py pins the margin.
WORKER_GUARD_TIMEOUT_S = 30
# Bound on every app-server hooks/list this module runs, so a wedged app-server cannot hang a
# codex launch (prepare_codex_launch, reached from runtime_controller._start_runtime through
# CodexIntegration.prepare_launch, calls ensure_worker_guard_hook before launch; T-5011 PR-A).
_HOOKS_LIST_TIMEOUT_S = 15.0


def worker_guard_command(account_home: Path) -> str:
    """The canonical PreToolUse worker-guard command for a seat: the v2 guard (T-5695, T-6123).

    ``-I`` (T-4397 part A): an isolated interpreter ignores PYTHON* env vars and the user
    site-packages, so a worker-written usercustomize/sitecustomize/.pth cannot run before the
    guard. Decision-identical to the plain invocation (T-4395 smoke: 1040 payloads, 0 diffs).
    """
    return f"/usr/bin/python3 -I {account_home}/pantheon-config/tools/hooks/worker-guard-v2.py"


def _legacy_worker_guard_commands(account_home: Path) -> tuple[str, ...]:
    """Stale guard forms, upgraded in place to the canonical v2 command: the plain invocations
    (no ``-I``) of v1 and v2 (codex-config da8c863, T-4144/T-4160/T-4166), and the exact v1
    ``-I`` command, the one-time rollback form that T-5695 step 6 retired along with v1 itself."""
    return (f"/usr/bin/python3 {account_home}/pantheon-config/tools/hooks/worker-guard.py",
            f"/usr/bin/python3 {account_home}/pantheon-config/tools/hooks/worker-guard-v2.py",
            f"/usr/bin/python3 -I {account_home}/pantheon-config/tools/hooks/worker-guard.py")


_GUARD_SCRIPT_RE = re.compile(r"/pantheon-config/tools/hooks/worker-guard(?:-v2)?\.py(?![\w.-])")


def _guard_like_positions(parsed: dict[str, Any]) -> list[tuple[int, int]]:
    """(group, hook) of EVERY PreToolUse hook whose command names a worker-guard script, however
    edited (extra args, another interpreter): the never-two-guards scan (T-6123)."""
    groups = (parsed.get("hooks") or {}).get("PreToolUse") or []
    return [
        (g, h)
        for g, group in enumerate(groups if isinstance(groups, list) else [])
        for h, hook in enumerate((group or {}).get("hooks") or [])
        if isinstance(hook, dict) and isinstance(hook.get("command"), str)
        and _GUARD_SCRIPT_RE.search(hook["command"])
    ]


_WORKER_GUARD_BLOCK = """
# PreToolUse worker-guard (T-4144 / T-4166): the fleet's SUBAGENT denies on this
# seat's codex runtime. codex 0.147 ships multi_agent default-on and sets agent_type
# only on a spawned subagent's tool calls, so the main loop is never restricted.
# Seeded by tools.harness_adapter.codex.ensure_worker_guard_hook; source of truth is
# harness/codex/templates/config.toml.snippet; worker-guard-v2.py is the only guard
# since T-5695 (v1 retired, step 6). python3 -I
# (T-4397 A); timeout 30
# sits above the guard's own fail-closed deadline, since a codex hook timeout fails open (T-4395).
[[hooks.PreToolUse]]
matcher = "Bash|apply_patch"

[[hooks.PreToolUse.hooks]]
type = "command"
command = {command}
timeout = 30
"""


def _worker_guard_log(message: str) -> None:
    """Loud, greppable trail on stderr (the controller's log) for every upgrade/restore (T-4395)."""
    print(f"[worker-guard-hook] {message}", file=sys.stderr, flush=True)


def _guard_positions(parsed: dict[str, Any], command: str) -> list[tuple[int, int]]:
    """(group, hook) indices of `command` under [[hooks.PreToolUse]]: codex's key suffix."""
    return _hook_positions(parsed, "PreToolUse", command)


def _hook_positions(parsed: dict[str, Any], event: str, command: str) -> list[tuple[int, int]]:
    """(group, hook) indices of ``command`` for one Codex lifecycle event."""
    groups = (parsed.get("hooks") or {}).get(event) or []
    return [
        (g, h)
        for g, group in enumerate(groups if isinstance(groups, list) else [])
        for h, hook in enumerate((group or {}).get("hooks") or [])
        if isinstance(hook, dict) and hook.get("command") == command
    ]


def _guard_hook(parsed: dict[str, Any], pos: tuple[int, int]) -> tuple[dict[str, Any], dict[str, Any]]:
    return _hook_at(parsed, "PreToolUse", pos)


def _hook_at(parsed: dict[str, Any], event: str,
             pos: tuple[int, int]) -> tuple[dict[str, Any], dict[str, Any]]:
    group = parsed["hooks"][event][pos[0]]
    return group, group["hooks"][pos[1]]


def _key_config_path(codex_home: Path) -> Path:
    """The config path inside codex's hook keys: the REALPATH of CODEX_HOME + "/config.toml".

    Live-verified on codex-cli 0.147 (T-4395 r1): a symlinked CODEX_HOME is resolved, a
    symlinked config.toml itself is not.
    """
    return Path(os.path.realpath(codex_home)) / "config.toml"


def _guard_key(codex_home: Path, pos: tuple[int, int]) -> str:
    """codex's hook key: position-based, NOT derived from the command (live-verified)."""
    return _hook_key(codex_home, "pre_tool_use", pos)


def _hook_key(codex_home: Path, event_key: str, pos: tuple[int, int]) -> str:
    return f"{_key_config_path(codex_home)}:{event_key}:{pos[0]}:{pos[1]}"


def _guard_definition_current(parsed: dict[str, Any], pos: tuple[int, int], command: str) -> bool:
    group, hook = _guard_hook(parsed, pos)
    return (hook.get("command") == command and hook.get("type") == "command"
            and hook.get("timeout") == WORKER_GUARD_TIMEOUT_S
            and group.get("matcher") == WORKER_GUARD_MATCHER)


def _stored_trusted_hash(parsed: dict[str, Any], key: str) -> str | None:
    entry = ((parsed.get("hooks") or {}).get("state") or {}).get(key)
    value = entry.get("trusted_hash") if isinstance(entry, dict) else None
    return value if isinstance(value, str) and value else None


def _toml_inline(value: Any) -> str | None:
    if isinstance(value, (str, bool, int, float)):
        return _toml_scalar(value)
    if isinstance(value, list):
        items = [_toml_inline(v) for v in value]
        return None if any(i is None for i in items) else "[" + ", ".join(items) + "]"
    return None


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_scalar(key)


def _guard_definition_toml(parsed: dict[str, Any], pos: tuple[int, int]) -> str | None:
    """A standalone config holding EXACTLY the guard's definition as it sits in `parsed`: its
    group's own keys (the matcher) and the guard hook with every key verbatim (T-4395 r1: codex's
    currentHash covers the matcher and any extra hook key, e.g. statusMessage). Sibling hooks of
    the group are left out (the hash is per hook). None when a value can't be rendered exactly;
    the round-trip below proves the rendering."""
    return _hook_definition_toml(parsed, "PreToolUse", pos)


def _hook_definition_toml(parsed: dict[str, Any], event: str,
                          pos: tuple[int, int]) -> str | None:
    """Standalone TOML for exactly one hook definition, for Codex hash precomputation."""
    group, hook = _hook_at(parsed, event, pos)
    group_keys = {k: v for k, v in group.items() if k != "hooks"}
    lines = [f"[[hooks.{event}]]"]
    for table, items in ((None, group_keys), (f"[[hooks.{event}.hooks]]", hook)):
        if table:
            lines += ["", table]
        for k, v in items.items():
            rendered = _toml_inline(v)
            if rendered is None:
                return None
            lines.append(f"{_toml_key(k)} = {rendered}")
    text = "\n".join(lines) + "\n"
    [rt_group] = tomllib.loads(text)["hooks"][event]
    rt_hooks = rt_group.pop("hooks")
    return text if (rt_group, rt_hooks) == (group_keys, [hook]) else None


def _precompute_guard_hash(definition: str, command: str, *, executable: Path, account_home: Path,
                           read_hooks) -> str | None:
    """codex's currentHash for `definition` (the EXACT guard definition about to be written),
    read from a SCRATCH CODEX_HOME (T-4395).

    Live-verified on codex-cli 0.147.0: the hash covers the hook definition (command, timeout,
    matcher, any extra hook key), not the config path, comments or the hook's position, so a
    scratch home holding that same definition yields the hash the real home will report.
    Reading it first lets the block and its trusted_hash land in ONE write: never a window in
    which the real home holds an untrusted/"modified" guard (codex skips those without
    --dangerously-bypass-hook-trust, i.e. fails open). None on any failure.
    """
    return _precompute_hook_hash(
        definition, command, event_name="preToolUse", event_key="pre_tool_use",
        executable=executable, account_home=account_home, read_hooks=read_hooks,
    )


def _precompute_hook_hash(definition: str, command: str, *, event_name: str, event_key: str,
                          executable: Path, account_home: Path, read_hooks) -> str | None:
    """Ask a scratch Codex home for the hash of one exact hook definition."""
    with tempfile.TemporaryDirectory(prefix="codex-hook-hash-") as tmp:
        scratch = Path(tmp)
        feature = "[features]\nhooks = true\n\n" if event_name in {"sessionStart", "stop"} else ""
        (scratch / "config.toml").write_text(feature + definition, encoding="utf-8")
        try:
            hooks = read_hooks(executable, codex_home=scratch, cwd=account_home,
                               timeout=_HOOKS_LIST_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - best-effort read, never fatal to a launch
            _worker_guard_log(f"hash precompute failed: {exc!r}")
            return None
        prefix = f"{_key_config_path(scratch)}:{event_key}:"
        matches = [
            h for h in hooks or []
            if h.get("command") == command and h.get("eventName") == event_name
            and str(h.get("key") or "").startswith(prefix)
        ]
    digest = matches[0].get("currentHash") if len(matches) == 1 else None
    return digest if isinstance(digest, str) and digest.startswith("sha256:") else None


def _table_bounds(lines: list[str], index: int) -> tuple[int, int]:
    """[start, end) of the TOML table holding line `index`: from its header to the next header."""
    start = index
    while start > 0 and not lines[start].lstrip().startswith("["):
        start -= 1
    end = index + 1
    while end < len(lines) and not lines[end].lstrip().startswith("["):
        end += 1
    return start, end


def _key_line(line: str, name: str) -> Any:
    """The value of a one-line `name = value` TOML pair, or None when `line` isn't one."""
    if not re.match(rf"\s*{re.escape(name)}\s*=", line):
        return None
    try:
        return tomllib.loads(line.strip()).get(name)
    except tomllib.TOMLDecodeError:
        return None


def _set_line(lines: list[str], start: int, end: int, name: str, value: Any, *, after: int) -> bool:
    """Replace the single `name = ...` line in lines[start:end], or insert one after `after`."""
    hits = [i for i in range(start, end) if _key_line(lines[i], name) is not None]
    if len(hits) > 1:
        return False
    indent = re.match(r"\s*", lines[hits[0] if hits else after]).group(0) if hits else ""
    new = f"{indent}{name} = {_toml_scalar(value)}\n"
    if hits:
        lines[hits[0]] = new
    else:
        lines.insert(after + 1, new)
    return True


def _rewrite_guard_definition(
    text: str, parsed: dict[str, Any], pos: tuple[int, int], old_command: str, command: str,
) -> str | None:
    """The config text with the guard at `pos` rewritten IN PLACE (same key) to the canonical
    command, timeout and matcher (T-4395 r1: a narrower matcher is a weaker guard, so it is
    normalized), every other key kept. None unless the result parses to exactly the original
    document with only those values changed. A matcher change is refused when the group holds
    other hooks too (it would silently widen them)."""
    group, _hook = _guard_hook(parsed, pos)
    if group.get("matcher") != WORKER_GUARD_MATCHER and len(group.get("hooks") or []) != 1:
        return None
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    cmd_lines = [i for i, line in enumerate(lines) if _key_line(line, "command") == old_command]
    if len(cmd_lines) != 1:
        return None
    ci = cmd_lines[0]
    start, end = _table_bounds(lines, ci)
    indent = re.match(r"\s*", lines[ci]).group(0)
    lines[ci] = f"{indent}command = {_toml_scalar(command)}\n"
    if not _set_line(lines, start, end, "timeout", WORKER_GUARD_TIMEOUT_S, after=ci):
        return None
    group_headers = [i for i in range(start - 1, -1, -1) if lines[i].strip() == "[[hooks.PreToolUse]]"]
    if not group_headers:
        return None
    gh = group_headers[0]
    _gs, ge = _table_bounds(lines, gh)
    if not _set_line(lines, gh + 1, ge, "matcher", WORKER_GUARD_MATCHER, after=gh):
        return None
    new_text = "".join(lines)
    expected = copy.deepcopy(parsed)
    exp_group, exp_hook = _guard_hook(expected, pos)
    exp_hook["command"] = command
    exp_hook["timeout"] = WORKER_GUARD_TIMEOUT_S
    exp_group["matcher"] = WORKER_GUARD_MATCHER
    try:
        return new_text if tomllib.loads(new_text) == expected else None
    except tomllib.TOMLDecodeError:
        return None


def _set_hook_state_value(text: str, parsed: dict[str, Any], key: str,
                          name: str, value: Any) -> str | None:
    """Set one ``hooks.state[key]`` scalar, preserving every sibling key."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    header = f"[hooks.state.{_toml_scalar(key)}]"
    headers = [i for i, line in enumerate(lines) if line.strip() == header]
    if len(headers) > 1:
        return None
    if headers:
        hs, he = _table_bounds(lines, headers[0])
        if not _set_line(lines, hs + 1, he, name, value, after=hs):
            return None
        new_text = "".join(lines)
    else:
        new_text = ("".join(lines).rstrip("\n")
                    + f"\n\n{header}\n{name} = {_toml_scalar(value)}\n")
    expected = copy.deepcopy(parsed)
    expected.setdefault("hooks", {}).setdefault("state", {}).setdefault(key, {})[name] = value
    try:
        return new_text if tomllib.loads(new_text) == expected else None
    except tomllib.TOMLDecodeError:
        return None


def _set_trusted_hash(text: str, parsed: dict[str, Any], key: str, digest: str) -> str | None:
    """Set one trusted hash through the generic, provably-minimal state editor."""
    return _set_hook_state_value(text, parsed, key, "trusted_hash", digest)


# T-4428: a verified-marker in CODEX_HOME lets a launch skip the real home's hooks/list (median
# 1.47s, up to _HOOKS_LIST_TIMEOUT_S on a wedged app-server) when NOTHING codex's trust verdict
# depends on has changed since a hooks/list last said "current + trusted": config.toml's exact
# bytes (the definition AND its [hooks.state] trusted_hash), the realpath key, and the codex
# binary (a codex upgrade can change currentHash, turning a stored hash "modified"). It is only
# ever a reason to SKIP THE READ; any mismatch, a missing/unreadable/malformed marker or an
# exception falls back to the read, and so to the unchanged trust/repair logic.
_VERIFIED_MARKER_NAME = ".pantheon-worker-guard-verified.json"
_VERIFIED_MARKER_VERSION = 1


def _codex_binary_identity(executable: Path) -> dict[str, Any]:
    """Stat-only identity of the codex install (no subprocess). ctime_ns and the inode move on
    ANY replacement even if an installer preserves mtime; for the npm layout (bin/codex.js, a thin
    launcher whose bytes can outlive a version) the package.json holding the version and the
    pinned native-binary versions is hashed too. Raises when the executable can't be stat'ed."""
    real = os.path.realpath(executable)
    st = os.stat(real)
    identity: dict[str, Any] = {
        "path": str(executable), "realpath": real, "dev": st.st_dev, "ino": st.st_ino,
        "size": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
    }
    package_json = Path(real).parent.parent / "package.json"
    if package_json.is_file():
        identity["package_json_sha256"] = hashlib.sha256(package_json.read_bytes()).hexdigest()
    return identity


def _verified_marker_body(codex_home: Path, key: str, command: str, config_bytes: bytes,
                          executable: Path) -> dict[str, Any]:
    return {
        "version": _VERIFIED_MARKER_VERSION,
        "key": key,
        "command": command,
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "codex": _codex_binary_identity(executable),
    }


def _verified_marker_hit(codex_home: Path, key: str, command: str, *, executable: Path,
                         marker_name: str = _VERIFIED_MARKER_NAME) -> bool:
    """True only when the marker matches the CURRENT config bytes, key, command and binary."""
    try:
        config_bytes = (codex_home / "config.toml").read_bytes()
        expected = _verified_marker_body(codex_home, key, command, config_bytes, executable)
        stored = json.loads((codex_home / marker_name).read_text(encoding="utf-8"))
        return stored == expected
    except Exception:  # noqa: BLE001 - missing/unreadable/malformed: no hit, read instead
        return False


def _write_verified_marker(codex_home: Path, body: dict[str, Any], *,
                           marker_name: str = _VERIFIED_MARKER_NAME) -> None:
    """Atomic (temp + rename), 0600. Best-effort: a failure only costs the next launch a read."""
    tmp_name = None
    try:
        directory = Path(os.path.realpath(codex_home))
        fd, tmp_name = tempfile.mkstemp(prefix=f"{marker_name}.", suffix=".tmp",
                                        dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(body, handle, sort_keys=True)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, directory / marker_name)
        tmp_name = None
    except Exception as exc:  # noqa: BLE001 - never fatal to a launch
        _worker_guard_log(f"{codex_home}: verified-marker not written: {exc!r}")
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_real_guard(codex_home: Path, account_home: Path, key: str, *, executable: Path, read_hooks):
    """The real home's hooks/list entry for `key` ({} if absent); None if the read failed or timed out."""
    try:
        hooks = read_hooks(executable, codex_home=codex_home, cwd=account_home,
                           timeout=_HOOKS_LIST_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - treated as "could not read"
        _worker_guard_log(f"hooks/list on {codex_home} raised {exc!r}")
        return None
    if hooks is None:
        return None
    return next((h for h in hooks if h.get("key") == key), {})


def _read_real_hooks(codex_home: Path, account_home: Path, *, executable: Path, read_hooks):
    """One bounded hooks/list read; None is the common unverifiable result."""
    try:
        return read_hooks(executable, codex_home=codex_home, cwd=account_home,
                          timeout=_HOOKS_LIST_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - best-effort launch preparation
        _worker_guard_log(f"hooks/list on {codex_home} raised {exc!r}")
        return None


LIFECYCLE_SESSION_MATCHER = "startup|resume|clear|compact"
LIFECYCLE_TIMEOUT_S = 5
LIFECYCLE_CONTEXT_LIMIT = 1200
_LIFECYCLE_MARKERS = {
    "SessionStart": ".pantheon-session-start-hook-verified.json",
    "Stop": ".pantheon-stop-hook-verified.json",
}


def resolve_lifecycle_persona(account_home: Path, persona: str | None = None) -> str | None:
    if persona is not None:
        return persona
    try:
        from tools import agent_role_map
        return agent_role_map.account_persona(account_home.name)
    except Exception:  # noqa: BLE001 - unknown accounts have no safe identity source
        return None


def lifecycle_source_path(account_home: Path, persona: str | None = None) -> Path | None:
    """The persona-owned pinned standing source passed to SessionStart explicitly.

    Codex compatibility layers take precedence when present.  A persona's canonical
    pinned rules are the fallback for Codex-primary personas and fallback seats that
    have no compatibility layer.  Consultant's ``codex.md`` is Consultant-only: an unknown or
    source-less persona returns ``None`` rather than inheriting another identity.
    """
    persona = resolve_lifecycle_persona(account_home, persona)
    names = (["codex.md"] if persona in {"consultant", "codex"}
             else ([f"{persona}-codex.md", f"{persona}.md"] if persona else []))
    for name in names:
        candidate = account_home / "pantheon-config" / "pinned-rules" / name
        if candidate.is_file():
            return candidate
    return None


def lifecycle_hook_commands(account_home: Path, source_path: Path) -> tuple[str, str]:
    hook_dir = account_home / "pantheon-config" / "harness" / "codex"
    return (
        f"/usr/bin/python3 {hook_dir}/run_codex_session_start_hook.py --source {source_path}",
        f"/usr/bin/python3 {hook_dir}/run_codex_stop_hook.py",
    )


def _legacy_lifecycle_commands(account_home: Path) -> tuple[str, str]:
    return (
        f"/usr/bin/python3 {account_home}/codex-telegram/run_codex_session_start_hook.py",
        f"/usr/bin/python3 {account_home}/codex-telegram/run_codex_stop_hook.py",
    )


def accepted_legacy_lifecycle_commands(
    account_home: Path, persona: str | None = None,
) -> tuple[str, str] | None:
    """Consultant-only legacy pair, and only while both legacy entrypoints still exist."""
    persona = resolve_lifecycle_persona(account_home, persona)
    legacy_dir = account_home / "codex-telegram"
    if persona not in {"consultant", "codex"} or not all(
        (legacy_dir / name).is_file()
        for name in ("run_codex_session_start_hook.py", "run_codex_stop_hook.py")
    ):
        return None
    return _legacy_lifecycle_commands(account_home)


def _lifecycle_entrypoints(account_home: Path, event: str) -> tuple[Path, Path]:
    """The exact repo and legacy script paths that define one lifecycle family."""
    hook_dir = account_home / "pantheon-config" / "harness" / "codex"
    legacy_dir = account_home / "codex-telegram"
    names = {
        "SessionStart": "run_codex_session_start_hook.py",
        "Stop": "run_codex_stop_hook.py",
    }
    name = names[event]
    return hook_dir / name, legacy_dir / name


def _raw_lifecycle_entrypoint_in_family(
    account_home: Path, event: str, command: Any,
) -> bool:
    """Find exact entrypoint evidence without requiring shell-valid quoting."""
    if not isinstance(command, str):
        return False
    interpreter = "/usr/bin/python3"
    if not command.startswith(interpreter):
        return False
    remainder = command[len(interpreter):]
    if not remainder or not remainder[0].isspace():
        return False
    remainder = remainder.lstrip()
    for path in map(str, _lifecycle_entrypoints(account_home, event)):
        for opener in ("", "'", '"'):
            candidate = f"{opener}{path}"
            if not remainder.startswith(candidate):
                continue
            tail = remainder[len(candidate):]
            if opener and tail.startswith(opener):
                tail = tail[1:]
            if not tail or tail[0].isspace():
                return True
    return False


def lifecycle_command_in_family(account_home: Path, event: str, command: Any) -> bool:
    """Whether raw ``command`` names this account's exact lifecycle entrypoint.

    Family evidence is deliberately broader than a valid/accepted command: once the
    exact entrypoint follows ``/usr/bin/python3``, an unmatched opening quote or extra
    arguments must not make the hook disappear from installer/checker inventory.
    ``_lifecycle_command_migration_target`` separately enforces argv validity before
    any existing family command can be migrated or normalized.
    """
    return _raw_lifecycle_entrypoint_in_family(account_home, event, command)


def _lifecycle_command_migration_target(
    account_home: Path,
    event: str,
    command: str,
    *,
    canonical: str,
    legacy: str,
    accepted: tuple[str, ...],
) -> str | None:
    """Return the safe final command, or ``None`` for malformed family evidence.

    The preflight has already proved this is the event's only family candidate.
    Accepted commands stay as-is.  The exact non-Consultant legacy form retains its prior
    deterministic migration.  For the repo SessionStart entrypoint, exactly one
    ``--source PATH`` argument is safe to normalize to the persona-canonical command.
    No other argument-bearing or malformed family use is migrated.
    """
    if command in accepted:
        return command
    if command == legacy:
        return canonical
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    repo_start, _legacy_start = _lifecycle_entrypoints(account_home, "SessionStart")
    if event == "SessionStart" and argv[:2] == ["/usr/bin/python3", str(repo_start)]:
        if len(argv) == 4 and argv[2] == "--source" and argv[3]:
            return canonical
    return None


def _lifecycle_family_positions(
    parsed: dict[str, Any], event: str, account_home: Path,
) -> list[tuple[tuple[int, int], str]]:
    """Every hook position using this account's lifecycle entrypoint family."""
    groups = (parsed.get("hooks") or {}).get(event) or []
    found: list[tuple[tuple[int, int], str]] = []
    for group_index, group in enumerate(groups if isinstance(groups, list) else []):
        if not isinstance(group, dict):
            continue
        hooks = group.get("hooks") or []
        for hook_index, hook in enumerate(hooks if isinstance(hooks, list) else []):
            if not isinstance(hook, dict):
                continue
            command = hook.get("command")
            if lifecycle_command_in_family(account_home, event, command):
                found.append(((group_index, hook_index), command))
    return found


def _replace_lifecycle_command(text: str, old: str, new: str) -> str | None:
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if _key_line(line, "command") == old]
    if len(hits) != 1:
        return None
    indent = re.match(r"\s*", lines[hits[0]]).group(0)
    lines[hits[0]] = f"{indent}command = {_toml_scalar(new)}\n"
    candidate = "".join(lines)
    try:
        tomllib.loads(candidate)
    except tomllib.TOMLDecodeError:
        return None
    return candidate


def _lifecycle_definition_current(parsed: dict[str, Any], event: str,
                                  pos: tuple[int, int], commands: tuple[str, ...]) -> bool:
    group, hook = _hook_at(parsed, event, pos)
    common = (hook.get("command") in commands and hook.get("type") == "command"
              and hook.get("timeout") == LIFECYCLE_TIMEOUT_S)
    if event == "SessionStart":
        return (common and group.get("matcher") == LIFECYCLE_SESSION_MATCHER
                and hook.get("statusMessage") == "Loading Codex orientation"
                and hook.get("additionalContextLimit") == LIFECYCLE_CONTEXT_LIMIT)
    return common


def _set_features_hooks(text: str, parsed: dict[str, Any]) -> str | None:
    features = parsed.get("features")
    if features is None:
        return _insert_into_toml_table(text, "features", {"hooks": True})
    if not isinstance(features, dict):
        return None
    if features.get("hooks") is True:
        return text
    lines = text.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.strip() == "[features]"]
    if len(headers) != 1:
        return None
    start, end = _table_bounds(lines, headers[0])
    if not _set_line(lines, start + 1, end, "hooks", True, after=headers[0]):
        return None
    candidate = "".join(lines)
    try:
        return candidate if tomllib.loads(candidate).get("features", {}).get("hooks") is True else None
    except tomllib.TOMLDecodeError:
        return None


def _lifecycle_block(event: str, command: str) -> str:
    matcher = (f"matcher = {_toml_scalar(LIFECYCLE_SESSION_MATCHER)}\n" if event == "SessionStart" else "")
    extras = (f"statusMessage = {_toml_scalar('Loading Codex orientation')}\n"
              f"additionalContextLimit = {LIFECYCLE_CONTEXT_LIMIT}\n" if event == "SessionStart" else "")
    return (f"\n[[hooks.{event}]]\n{matcher}\n[[hooks.{event}.hooks]]\n"
            f"type = \"command\"\ncommand = {_toml_scalar(command)}\n{extras}"
            f"timeout = {LIFECYCLE_TIMEOUT_S}\n")


def _normalize_lifecycle_definition(text: str, event: str, command: str) -> str | None:
    """Normalize one uniquely identified known lifecycle definition in place."""
    lines = text.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if _key_line(line, "command") == command]
    if len(hits) != 1:
        return None

    def set_hook_value(name: str, value: Any) -> bool:
        current_hits = [i for i, line in enumerate(lines) if _key_line(line, "command") == command]
        if len(current_hits) != 1:
            return False
        start, end = _table_bounds(lines, current_hits[0])
        return _set_line(lines, start, end, name, value, after=current_hits[0])

    for name, value in (("type", "command"), ("timeout", LIFECYCLE_TIMEOUT_S)):
        if not set_hook_value(name, value):
            return None
    if event == "SessionStart":
        for name, value in (("statusMessage", "Loading Codex orientation"),
                            ("additionalContextLimit", LIFECYCLE_CONTEXT_LIMIT)):
            if not set_hook_value(name, value):
                return None
        command_index = next(i for i, line in enumerate(lines) if _key_line(line, "command") == command)
        group_headers = [i for i in range(command_index - 1, -1, -1)
                         if lines[i].strip() == "[[hooks.SessionStart]]"]
        if not group_headers:
            return None
        header = group_headers[0]
        _start, end = _table_bounds(lines, header)
        if not _set_line(lines, header + 1, end, "matcher", LIFECYCLE_SESSION_MATCHER, after=header):
            return None
    candidate = "".join(lines)
    try:
        parsed = tomllib.loads(candidate)
    except tomllib.TOMLDecodeError:
        return None
    positions = _hook_positions(parsed, event, command)
    return candidate if len(positions) == 1 and _lifecycle_definition_current(
        parsed, event, positions[0], (command,)
    ) else None


def ensure_lifecycle_hooks(
    codex_home: Path,
    account_home: Path,
    *,
    executable: Path,
    source_path: Path | None = None,
    persona: str | None = None,
    read_hooks=read_codex_app_server_hooks,
) -> bool:
    """Install and Codex-trust SessionStart/Stop orientation hooks before launch (T-4990).

    Definitions and both trusted hashes land in one atomic config write. Known Consultant
    ``~/codex-telegram`` commands remain valid and are trusted in place. Any failed
    post-write verification restores the exact prior bytes with compare-and-swap.
    """
    hook_dir = account_home / "pantheon-config" / "harness" / "codex"
    if not all((hook_dir / name).is_file() for name in (
        "run_codex_session_start_hook.py", "run_codex_stop_hook.py"
    )):
        return False
    persona = resolve_lifecycle_persona(account_home, persona)
    source_path = source_path or lifecycle_source_path(account_home, persona)
    if source_path is None or not source_path.is_file():
        _worker_guard_log(
            f"{account_home}: lifecycle install refused; no persona-owned standing source"
        )
        return False
    canonical = lifecycle_hook_commands(account_home, source_path)
    legacy = _legacy_lifecycle_commands(account_home)
    accepted_legacy = accepted_legacy_lifecycle_commands(account_home, persona)
    specs = {
        "SessionStart": (
            "sessionStart", "session_start",
            (canonical[0], *((accepted_legacy[0],) if accepted_legacy else ())),
            legacy[0],
        ),
        "Stop": (
            "stop", "stop",
            (canonical[1], *((accepted_legacy[1],) if accepted_legacy else ())),
            legacy[1],
        ),
    }
    config_path = codex_home / "config.toml"
    try:
        original = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = ""
    try:
        parsed = tomllib.loads(original) if original.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-insert lifecycle hooks into unparseable content"
        ) from exc

    # Inventory BOTH events from the original bytes before constructing any candidate.
    # A hook cannot escape by being untrusted/disabled (state is position-keyed and not
    # part of this definition scan), by carrying the wrong source, or by adding malformed
    # arguments after an exact account-local lifecycle entrypoint.
    inventory: dict[str, tuple[tuple[int, int], str, str] | None] = {}
    for index, (event, (_wire, _key_event, accepted, legacy_command)) in enumerate(specs.items()):
        positions = _lifecycle_family_positions(parsed, event, account_home)
        if len(positions) > 1:
            raise RuntimeError(
                f"{config_path}: {len(positions)} {event} lifecycle-family hooks; "
                "refusing ambiguity before mutation"
            )
        if not positions:
            inventory[event] = None
            continue
        pos, command = positions[0]
        target = _lifecycle_command_migration_target(
            account_home, event, command, canonical=canonical[index],
            legacy=legacy_command, accepted=accepted,
        )
        if target is None:
            raise RuntimeError(
                f"{config_path}: malformed or non-canonical {event} lifecycle-family "
                "command; refusing before mutation"
            )
        inventory[event] = pos, command, target

    candidate = _set_features_hooks(original, parsed)
    if candidate is None:
        _worker_guard_log(f"{config_path}: lifecycle install refused; ambiguous [features]")
        return False
    parsed = tomllib.loads(candidate) if candidate.strip() else {}
    selected: dict[str, tuple[int, int]] = {}
    for index, (event, (_wire, _key_event, accepted, _legacy_command)) in enumerate(specs.items()):
        existing = inventory[event]
        if existing is None:
            candidate = candidate.rstrip("\n") + "\n" + _lifecycle_block(event, canonical[index])
        else:
            pos, command, target = existing
            if command != target:
                migrated = _replace_lifecycle_command(candidate, command, target)
                if migrated is None:
                    raise RuntimeError(
                        f"{config_path}: could not isolate {event} lifecycle migration; "
                        "refusing before mutation"
                    )
                candidate = migrated
                command = target
                parsed = tomllib.loads(candidate)
                (pos,) = _hook_positions(parsed, event, command)
            if not _lifecycle_definition_current(parsed, event, pos, accepted):
                normalized = _normalize_lifecycle_definition(candidate, event, command)
                if normalized is None:
                    _worker_guard_log(f"{config_path}: could not safely normalize {event}")
                    return False
                candidate = normalized
        parsed = tomllib.loads(candidate)

    # Resolve final positions and allow a verified-marker fast path only when the bytes are
    # already current. A config change invalidates every marker through config_sha256.
    selected_commands: dict[str, str] = {}
    for event, (_wire, _key_event, accepted, _legacy_command) in specs.items():
        matches = [(pos, command) for command in accepted
                   for pos in _hook_positions(parsed, event, command)]
        if len(matches) != 1 or not _lifecycle_definition_current(parsed, event, matches[0][0], accepted):
            return False
        selected[event] = matches[0][0]
        selected_commands[event] = matches[0][1]
    if candidate == original and all(
        _verified_marker_hit(
            codex_home, _hook_key(codex_home, specs[event][1], selected[event]),
            selected_commands[event], executable=executable, marker_name=_LIFECYCLE_MARKERS[event],
        ) for event in specs
    ):
        return False

    desired_hashes: dict[str, str] = {}
    if candidate != original:
        for event, (wire_event, event_key, _accepted, _legacy_command) in specs.items():
            definition = _hook_definition_toml(parsed, event, selected[event])
            digest = definition and _precompute_hook_hash(
                definition, selected_commands[event], event_name=wire_event, event_key=event_key,
                executable=executable, account_home=account_home, read_hooks=read_hooks,
            )
            if not digest:
                _worker_guard_log(f"{config_path}: lifecycle hash precompute failed for {event}")
                return False
            desired_hashes[event] = digest
    else:
        hooks = _read_real_hooks(codex_home, account_home, executable=executable, read_hooks=read_hooks)
        if hooks is None:
            return False
        by_key = {hook.get("key"): hook for hook in hooks}
        for event, (_wire, event_key, _accepted, _legacy_command) in specs.items():
            key = _hook_key(codex_home, event_key, selected[event])
            hook = by_key.get(key) or {}
            if hook.get("command") != selected_commands[event]:
                return False
            digest = hook.get("currentHash")
            if not isinstance(digest, str) or not digest.startswith("sha256:"):
                return False
            desired_hashes[event] = digest

    final = candidate
    enable_events = {
        event for event, (_wire, event_key, _accepted, _legacy_command) in specs.items()
        if (((tomllib.loads(final).get("hooks") or {}).get("state") or {}).get(
            _hook_key(codex_home, event_key, selected[event])
        ) or {}).get("enabled") is False
    }
    if candidate == original:
        # A real hooks/list verdict is authoritative even if a future Codex version
        # reports disabled without serializing the flag in the shape we expect.
        enable_events.update(
            event for event, (_wire, event_key, _accepted, _legacy_command) in specs.items()
            if (by_key.get(_hook_key(codex_home, event_key, selected[event])) or {}).get("enabled") is False
        )
    for event, (_wire, event_key, _accepted, _legacy_command) in specs.items():
        current_parsed = tomllib.loads(final)
        key = _hook_key(codex_home, event_key, selected[event])
        updated = _set_trusted_hash(final, current_parsed, key, desired_hashes[event])
        if updated is None:
            return False
        final = updated
        if event in enable_events:
            current_parsed = tomllib.loads(final)
            updated = _set_hook_state_value(final, current_parsed, key, "enabled", True)
            if updated is None:
                return False
            final = updated
    if final == original:
        config_bytes = original.encode()
        for event, (_wire, event_key, _accepted, _legacy_command) in specs.items():
            key = _hook_key(codex_home, event_key, selected[event])
            _write_verified_marker(
                codex_home, _verified_marker_body(codex_home, key, selected_commands[event],
                                                  config_bytes, executable),
                marker_name=_LIFECYCLE_MARKERS[event],
            )
        return False

    if not _file_holds(config_path, original):
        return False
    _write_config_preserving_mode(config_path, final)
    hooks = _read_real_hooks(codex_home, account_home, executable=executable, read_hooks=read_hooks)
    by_key = {hook.get("key"): hook for hook in hooks or []}
    verified = all(
        (by_key.get(_hook_key(codex_home, event_key, selected[event])) or {}).get("trustStatus") == "trusted"
        and (by_key.get(_hook_key(codex_home, event_key, selected[event])) or {}).get("enabled") is True
        and (by_key.get(_hook_key(codex_home, event_key, selected[event])) or {}).get("currentHash")
        == desired_hashes[event]
        for event, (_wire, event_key, _accepted, _legacy_command) in specs.items()
    )
    if not verified:
        _restore_if_unchanged(config_path, final, original)
        return False
    config_bytes = final.encode()
    for event, (_wire, event_key, _accepted, _legacy_command) in specs.items():
        key = _hook_key(codex_home, event_key, selected[event])
        _write_verified_marker(
            codex_home, _verified_marker_body(codex_home, key, selected_commands[event],
                                              config_bytes, executable),
            marker_name=_LIFECYCLE_MARKERS[event],
        )
    _worker_guard_log(f"{config_path}: lifecycle SessionStart/Stop installed and trusted")
    return True


def ensure_worker_guard_hook(
    codex_home: Path,
    account_home: Path,
    *,
    executable: Path,
    read_hooks=read_codex_app_server_hooks,
    trust_marker: bool = True,
) -> bool:
    """Idempotently wire, UPGRADE and trust the worker-guard PreToolUse hook in ``config.toml``
    (T-4166; upgrade path T-4395 / T-4397 part A; v2 only since T-5695 step 6).

    Every seat with a codex runtime needs it (T-4160): codex 0.147 ships multi_agent
    default-on, so without the hook a failover can spawn codex subagents that hold nothing
    back. Skipped entirely when the seat's clone has no worker-guard-v2.py (every write targets
    v2; a PreToolUse hook whose script is missing could fail every main-loop tool call). Refuses
    (raises) on a config.toml it cannot parse. Hook keys use the REALPATH of CODEX_HOME, as
    codex does. Cases:

    * CURRENT guard (the v2 ``-I`` command, timeout 30, matcher Bash|apply_patch): the real
      home's hooks/list (bounded) is asked; trusted -> no-op. Untrusted or "modified" (a stale
      hash): codex's own currentHash for the definition ON DISK is written as trusted_hash, the
      only change, in one write. T-4428: a "current + trusted" verdict records a verified-marker
      (sha256 of config.toml's bytes + key + command + codex binary identity); while all of those
      are unchanged the hooks/list read is skipped (``trust_marker=False`` always reads). A codex
      upgrade changes the binary identity, so a stale hash it causes is still read and repaired.
    * STALE guard (any other recognised form: the plain no-``-I`` v1/v2 commands, the v1 ``-I``
      command (v1 is retired and is never trusted as a guard), or v2 with a stale timeout/matcher): rewritten IN PLACE (so its position-based key is unchanged) to the
      canonical v2 command/timeout/matcher, every other key kept. The new hash is precomputed in a
      scratch CODEX_HOME holding EXACTLY that rewritten definition (the hash covers only the
      definition), then the definition AND its trusted_hash land in ONE atomic write. Codex never
      sees an untrusted/"modified" guard: no fail-open window. After the write the real home is
      re-read (bounded); unless it reports the guard trusted under that hash, the ORIGINAL bytes
      are restored, but only if the file still holds what was written (compare-and-swap; a
      concurrent edit is left alone and logged). A failed precompute, or an edit that isn't
      provably minimal, leaves the file untouched.
    * NO guard of either generation: the canonical v2 block is appended with its precomputed
      trusted_hash in one write; if the hash can't be read the block is still wired (T-4166
      best-effort: an untrusted hook runs under this adapter's --dangerously-bypass-hook-trust
      launch, and the parity axis codex-worker-guard-hook-trusted flags it).
    * NEVER TWO GUARDS: a guard is only appended when no PreToolUse command names a worker-guard
      script at all. An entry that does but matches no recognised form (an edited command) is
      refused, logged and left untouched; several recognised positions are an ambiguity refusal
      (a current one wins, trust only), never an append.

    Every upgrade/repair/restore/refusal is logged to stderr. Returns True iff ``config.toml``
    was left modified.
    """
    if not (account_home / "pantheon-config" / "tools" / "hooks" / "worker-guard-v2.py").is_file():
        return False
    config_path = codex_home / "config.toml"
    command = worker_guard_command(account_home)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-insert the worker-guard hook into unparseable content"
        ) from exc
    positions = [
        (pos, cmd)
        for cmd in (command, *_legacy_worker_guard_commands(account_home))
        for pos in _guard_positions(parsed, cmd)
    ]
    current = [pos for pos, cmd in positions if cmd == command and _guard_definition_current(parsed, pos, command)]
    if current:
        return _trust_current_guard(codex_home, account_home, config_path, text, parsed, current[0],
                                    executable=executable, read_hooks=read_hooks,
                                    trust_marker=trust_marker)
    if positions:
        if len(positions) != 1:
            _worker_guard_log(f"{config_path}: {len(positions)} stale worker-guard hooks; refusing "
                              "to upgrade an ambiguous config (left untouched)")
            return False
        (pos, old_command), = positions
        return _upgrade_guard(codex_home, account_home, config_path, text, parsed, pos, old_command,
                              command, executable=executable, read_hooks=read_hooks)
    if _guard_like_positions(parsed):
        _worker_guard_log(f"{config_path}: unrecognised worker-guard entry; refusing to append a "
                          "second guard (left untouched)")
        return False
    wired = (text.rstrip("\n") + "\n" if text.strip() else "") + _WORKER_GUARD_BLOCK.format(
        command=_toml_scalar(command)
    )
    wired_parsed = tomllib.loads(wired)
    (pos,) = _guard_positions(wired_parsed, command)
    definition = _guard_definition_toml(wired_parsed, pos)
    digest = definition and _precompute_guard_hash(definition, command, executable=executable,
                                                   account_home=account_home, read_hooks=read_hooks)
    trusted = digest and _set_trusted_hash(wired, wired_parsed, _guard_key(codex_home, pos), digest)
    _write_config_preserving_mode(config_path, trusted or wired)
    _worker_guard_log(f"{config_path}: wired the worker-guard "
                      + ("with its trusted_hash" if trusted else "UNTRUSTED (hash unreadable)"))
    return True


def _trust_current_guard(codex_home, account_home, config_path, text, parsed, pos, *,
                         executable, read_hooks, trust_marker: bool = True) -> bool:
    """A current definition: no-op when codex reports it trusted; otherwise (untrusted, or a
    STALE hash reading "modified") write codex's currentHash for the on-disk definition as its
    trusted_hash, the only change, in one write (T-4395 r1). The reported entry must be OUR
    command, and the write is a compare-and-swap against the bytes read at the start (r2), so a
    config edited between the read and the app-server call is never re-trusted blind."""
    key = _guard_key(codex_home, pos)
    command = _guard_hook(parsed, pos)[1]["command"]
    if trust_marker and _verified_marker_hit(codex_home, key, command, executable=executable):
        return False  # T-4428: nothing the verdict depends on changed since codex said trusted
    try:
        bytes_before = config_path.read_bytes()
    except OSError:
        bytes_before = None
    # The marker body (the binary identity included) is taken BEFORE the read: a verdict from
    # the old binary must never be recorded under an upgraded one's identity (T-4428 r2).
    body_before = None
    if bytes_before is not None:
        try:
            body_before = _verified_marker_body(codex_home, key, command, bytes_before, executable)
        except Exception:  # noqa: BLE001 - no body: no marker, the next launch reads
            body_before = None
    guard = _read_real_guard(codex_home, account_home, key, executable=executable, read_hooks=read_hooks)
    if not guard:
        _worker_guard_log(f"{config_path}: unverifiable, hooks/list "
                          + ("failed or timed out" if guard is None else f"reported no hook at {key}")
                          + "; left as is")
        return False
    if guard.get("command") != command:
        _worker_guard_log(f"{config_path}: re-trust REFUSED, codex reports {guard.get('command')!r} at "
                          f"{key}, not the guard (config changed under us?)")
        return False
    if guard.get("trustStatus") == "trusted":
        # Record the verdict only for the bytes AND binary codex actually judged: config bytes
        # and binary identity unchanged across the read, and still what this run parsed.
        if (body_before is not None and _file_holds(config_path, text)
                and _file_bytes(config_path) == bytes_before):
            try:
                body_after = _verified_marker_body(codex_home, key, command, bytes_before, executable)
            except Exception:  # noqa: BLE001
                body_after = None
            if body_after == body_before:
                _write_verified_marker(codex_home, body_before)
        return False
    digest = guard.get("currentHash")
    if not (isinstance(digest, str) and digest.startswith("sha256:")):
        return False
    new_text = _set_trusted_hash(text, parsed, key, digest)
    if new_text is None:
        _worker_guard_log(f"{config_path}: re-trust REFUSED, no provably minimal edit of {key}")
        return False
    if not _file_holds(config_path, text):
        _worker_guard_log(f"{config_path}: re-trust NOT WRITTEN, config.toml changed since it was "
                          "read (concurrent edit?); left as found")
        return False
    stale = _stored_trusted_hash(parsed, key)
    _write_config_preserving_mode(config_path, new_text)
    _worker_guard_log(f"{config_path}: {'REPAIRED stale' if stale else 'TRUSTED'} {key} "
                      f"(was {guard.get('trustStatus')}), trusted_hash {stale} -> {digest}")
    return True


def _file_holds(config_path: Path, expected: str) -> bool:
    try:
        return config_path.read_text(encoding="utf-8") == expected
    except FileNotFoundError:
        return expected == ""
    except OSError:
        return False


def _file_bytes(config_path: Path) -> bytes | None:
    try:
        return config_path.read_bytes()
    except OSError:
        return None


def _restore_if_unchanged(config_path: Path, written: str, original: str) -> bool:
    """Compare-and-swap restore: only when the file still holds exactly what we wrote."""
    if not _file_holds(config_path, written):
        _worker_guard_log(f"{config_path}: NOT RESTORED, config.toml changed since the upgrade "
                          "write (concurrent edit?); left as found -- check it by hand")
        return False
    _write_config_preserving_mode(config_path, original)
    return True


def _upgrade_guard(codex_home, account_home, config_path, text, parsed, pos, old_command, command, *,
                   executable, read_hooks) -> bool:
    """One-write upgrade of a stale guard + its trusted_hash, verified, else restored (T-4395)."""
    key = _guard_key(codex_home, pos)
    rewritten = _rewrite_guard_definition(text, parsed, pos, old_command, command)
    if rewritten is None:
        _worker_guard_log(f"{config_path}: upgrade REFUSED, no provably minimal in-place edit of "
                          f"{key}; left untouched")
        return False
    rewritten_parsed = tomllib.loads(rewritten)
    definition = _guard_definition_toml(rewritten_parsed, pos)
    digest = definition and _precompute_guard_hash(definition, command, executable=executable,
                                                   account_home=account_home, read_hooks=read_hooks)
    if not digest:
        _worker_guard_log(f"{config_path}: upgrade SKIPPED, new hash unreadable; the existing "
                          "guard is left untouched")
        return False
    new_text = _set_trusted_hash(rewritten, rewritten_parsed, key, digest)
    if new_text is None:
        _worker_guard_log(f"{config_path}: upgrade REFUSED, no provably minimal state edit of "
                          f"{key}; left untouched")
        return False
    old_hash = _stored_trusted_hash(parsed, key)
    _write_config_preserving_mode(config_path, new_text)
    _worker_guard_log(f"{config_path}: UPGRADED {key} to {command!r} timeout "
                      f"{WORKER_GUARD_TIMEOUT_S} matcher {WORKER_GUARD_MATCHER!r}, trusted_hash "
                      f"{old_hash} -> {digest}")
    guard = _read_real_guard(codex_home, account_home, key, executable=executable,
                             read_hooks=read_hooks)
    if guard and guard.get("trustStatus") == "trusted" and guard.get("currentHash") == digest:
        _worker_guard_log(f"{config_path}: verified {key} trusted under {digest}")
        if guard.get("enabled") is False:
            _worker_guard_log(f"{config_path}: WARNING {key} is DISABLED (enabled = false in its "
                              "state entry): trusted but it will NOT run -- fail-open until re-enabled")
        return True
    reason = "hooks/list failed or timed out" if guard is None else (
        f"trust={guard.get('trustStatus')} hash={guard.get('currentHash')}")
    if _restore_if_unchanged(config_path, new_text, text):
        _worker_guard_log(f"{config_path}: RESTORED the original config, could not verify the "
                          f"upgraded guard ({reason}); the previous guard is back in force")
        return False
    return True


def _is_codex_process(argv: list[str]) -> bool:
    heads = [os.path.basename(a) for a in argv[:2]]
    return (any(h in ("codex", "codex.js") for h in heads)
            or any("/@openai/codex/" in a for a in argv[:2]))


def live_codex_sessions(codex_home: Path, *, proc_root: Path = Path("/proc")) -> dict[str, Any]:
    """Running codex processes of THIS account whose CODEX_HOME resolves to `codex_home`, each
    marked as started before or after config.toml's mtime (Recovery, T-4395 r1).

    A codex session keeps the hooks + trust it read at startup, so a home can be current ON DISK
    while a session started before the upgrade still runs the old block. Read-only and
    best-effort from /proc: process start = boot time + starttime ticks; a process whose
    environ/stat can't be read is counted in ``unreadable``. ``measurable`` is False when
    /proc itself can't be listed. Informational only: it never gates ``ok``.
    """
    config = Path(os.path.realpath(codex_home)) / "config.toml"
    want = os.path.realpath(codex_home)
    try:
        mtime = config.stat().st_mtime
    except OSError:
        mtime = None
    try:
        btime = next(int(line.split()[1]) for line in (proc_root / "stat").read_text().splitlines()
                     if line.startswith("btime "))
        entries = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except (OSError, StopIteration, ValueError, IndexError):
        return {"measurable": False, "config_mtime": mtime, "sessions": [], "unreadable": 0}
    ticks = os.sysconf("SC_CLK_TCK")
    uid = os.getuid()
    sessions: list[dict[str, Any]] = []
    unreadable = 0
    for entry in sorted(entries, key=lambda p: int(p.name)):
        try:
            if entry.stat().st_uid != uid:
                continue
            argv = [a for a in (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0") if a]
            if not _is_codex_process(argv):
                continue
        except OSError:
            continue  # exited, or not ours: not a session of this account
        try:
            env = dict(
                kv.split("=", 1) for kv in (entry / "environ").read_bytes().decode("utf-8", "replace").split("\0")
                if "=" in kv
            )
            stat = (entry / "stat").read_text()
            start_ticks = int(stat[stat.rindex(")") + 2:].split()[19])
        except (OSError, ValueError, IndexError):
            unreadable += 1
            continue
        home = env.get("CODEX_HOME") or os.path.join(env.get("HOME", ""), ".codex")
        if os.path.realpath(home) != want:
            continue
        started = btime + start_ticks / ticks
        sessions.append({
            "pid": int(entry.name),
            "argv0": argv[0] if argv else "",
            "started_at": started,
            "started_before_config_mtime": None if mtime is None else started < mtime,
        })
    return {"measurable": True, "config_mtime": mtime, "sessions": sessions, "unreadable": unreadable}


def worker_guard_hook_status(
    codex_home: Path,
    account_home: Path,
    *,
    executable: Path,
    read_hooks=read_codex_app_server_hooks,
    proc_root: Path = Path("/proc"),
) -> dict[str, Any]:
    """Per-home rollout verdict for Recovery (T-4395): is the block current, enabled and codex-trusted?

    ``generation``: "v2" or None (v1 is retired: a v1 entry is never a current guard). ``block_current``: the primary guard has its
    generation's exact command, timeout 30 and the canonical matcher; ``legacy_present``: ANY
    other guard-like entry exists (stale forms, v1 beside v2, an edited command), which fails ``ok``. ``hash_matches``: its stored trusted_hash equals codex's own currentHash.
    ``enabled``: codex's view (a disabled guard never runs, i.e. fails open). ``measurable`` is
    False when the app-server read failed (trust fields are then None). ``ok`` needs all of it,
    trustStatus "trusted", and no leftover legacy guard. That is the ON-DISK verdict;
    ``live_sessions`` (informational, never part of ``ok``) says which running codex sessions
    of this home started before the config's last write and so still run their startup snapshot.
    """
    config_path = codex_home / "config.toml"
    v2_command = worker_guard_command(account_home)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    parsed = tomllib.loads(text) if text.strip() else {}
    v2_positions = _guard_positions(parsed, v2_command)
    # The primary guard is the v2 entry. Any OTHER guard-like entry (stale forms, a v1 entry, an
    # edited command, a second copy) is "legacy_present" and fails ok.
    pos = (v2_positions or [None])[0]
    command = v2_command
    legacy = [p for p in _guard_like_positions(parsed) if p != pos]
    key = _guard_key(codex_home, pos) if pos else None
    block_current = bool(pos) and _guard_definition_current(parsed, pos, command)
    generation = "v2" if block_current else None
    stored = _stored_trusted_hash(parsed, key) if key else None
    guard = _read_real_guard(codex_home, account_home, key, executable=executable,
                             read_hooks=read_hooks) if key else None
    measurable = not key or guard is not None
    trust = (guard or {}).get("trustStatus")
    current_hash = (guard or {}).get("currentHash")
    enabled = (guard or {}).get("enabled") if guard else None
    hash_matches = bool(stored) and stored == current_hash
    return {
        "config_path": str(config_path),
        "key": key,
        "command": command,
        "generation": generation,
        "block_current": block_current,
        "legacy_present": bool(legacy),
        "stored_hash": stored,
        "current_hash": current_hash,
        "trust_status": trust,
        "enabled": enabled,
        "hash_matches": hash_matches,
        "measurable": measurable,
        "ok": (block_current and trust == "trusted" and enabled is True and hash_matches
               and not legacy),
        # ON DISK above; LIVE below (informational: a session keeps its startup snapshot).
        "live_sessions": live_codex_sessions(codex_home, proc_root=proc_root),
    }


def _write_config_preserving_mode(config_path: Path, text: str) -> None:
    """Atomic replace; keeps an existing file's mode, creates a new one 0600 (it can hold
    MCP env and per-project trust). Writes through a symlink, as the siblings' write_text does."""
    config_path = Path(os.path.realpath(config_path))
    mode = (config_path.stat().st_mode & 0o777) if config_path.exists() else 0o600
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_name(f".{config_path.name}.t4166.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, config_path)


def _find_upward(cwd: Path, filename: str) -> Path | None:
    current = cwd.resolve()
    while True:
        candidate = current / filename
        if candidate.is_file():
            return candidate
        if current.parent == current:
            return None
        current = current.parent


HEAD_PARITY_PERSONA = "orchestrator"
HEAD_PARITY_MATCHER = "Bash|apply_patch"
HEAD_PARITY_TIMEOUT_S = 30
# (id, script, isolated interpreter): the PreToolUse hooks wired for the head seat's Codex
# runtime only (T-6445). root-env-guard is the password-file accident guard (fail-closed, so -I
# like the worker guard); codex-recall-feedback is the advisory pin-recall tool-shape adapter.
# Other codex-primary seats are a separate per-seat rollout (T-7201). Single source for the
# adapter, tools/codex_hook_trust_check.py and tools/test_head_runtime_parity.py.
HEAD_PARITY_HOOKS: tuple[tuple[str, str, bool], ...] = (
    ("root-env-guard", "root-env-guard.py", True),
    ("pin-recall", "codex-recall-feedback.py", False),
)


def head_parity_command(account_home: Path, script: str, isolated: bool) -> str:
    flag = " -I" if isolated else ""
    return f"/usr/bin/python3{flag} {account_home}/pantheon-config/tools/hooks/{script}"


def head_parity_commands(account_home: Path, persona: str | None) -> tuple[str, ...]:
    """Exact commands declared for ``persona`` (empty for every non-head persona)."""
    if persona != HEAD_PARITY_PERSONA:
        return ()
    return tuple(head_parity_command(account_home, script, iso)
                 for _id, script, iso in HEAD_PARITY_HOOKS)


def _head_parity_block(command: str) -> str:
    return (f"\n[[hooks.PreToolUse]]\nmatcher = {_toml_scalar(HEAD_PARITY_MATCHER)}\n\n"
            f"[[hooks.PreToolUse.hooks]]\ntype = \"command\"\ncommand = {_toml_scalar(command)}\n"
            f"timeout = {HEAD_PARITY_TIMEOUT_S}\n")


def _head_parity_current(parsed: dict[str, Any], pos: tuple[int, int], command: str) -> bool:
    group, hook = _hook_at(parsed, "PreToolUse", pos)
    return (hook.get("command") == command and hook.get("type") == "command"
            and hook.get("timeout") == HEAD_PARITY_TIMEOUT_S
            and group.get("matcher") == HEAD_PARITY_MATCHER)


def ensure_head_parity_hooks(
    codex_home: Path,
    account_home: Path,
    *,
    executable: Path,
    persona: str | None = None,
    read_hooks=read_codex_app_server_hooks,
    problems: list[str] | None = None,
) -> bool:
    """Wire and Codex-trust the head seat's parity PreToolUse hooks (T-6445).

    Only for the head persona (orchestrator) and only for hooks whose script exists in the seat's
    clone. Appends the missing blocks (existing PreToolUse positions never move), precomputes
    each hash in a scratch home so definitions and trusted hashes land in ONE atomic write, then
    re-reads the real home; unless every hook reports trusted+enabled under that hash the
    original bytes are restored (compare-and-swap). An already-wired hook with a non-canonical
    definition, a duplicate, or a same-script hook with another command is REFUSED (logged, no
    write). Returns True iff ``config.toml`` was left modified.

    A False return is NOT always benign: every case where a parity hook is left unwired or
    untrusted (missing script, refusal, hash/hooks-list failure, failed post-verify) is logged
    loudly to stderr and appended to ``problems`` (when given) so the caller can surface it.
    The launch itself is never blocked here; tools/codex_hook_trust_check.py REQUIRES the hooks
    for the head seat and is the fail-closed detector.
    """
    def fail(reason: str) -> bool:
        message = f"{codex_home / 'config.toml'}: head parity hooks NOT guarded: {reason}"
        print(f"[head-parity-hook] ERROR {message}", file=sys.stderr, flush=True)
        if problems is not None:
            problems.append(reason)
        return False

    persona = resolve_lifecycle_persona(account_home, persona)
    if persona != HEAD_PARITY_PERSONA:
        return False
    hook_dir = account_home / "pantheon-config" / "tools" / "hooks"
    missing = [script for _hid, script, _iso in HEAD_PARITY_HOOKS
               if not (hook_dir / script).is_file()]
    if missing:
        fail(f"script(s) missing from the seat clone: {', '.join(missing)}")
    specs = [(hid, script, head_parity_command(account_home, script, iso))
             for hid, script, iso in HEAD_PARITY_HOOKS if (hook_dir / script).is_file()]
    if not specs:
        return False
    config_path = codex_home / "config.toml"
    try:
        original = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = ""
    try:
        parsed = tomllib.loads(original) if original.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(
            f"codex config.toml at {config_path} is not valid TOML -- refusing to "
            "blind-insert head parity hooks into unparseable content"
        ) from exc

    groups = (parsed.get("hooks") or {}).get("PreToolUse") or []
    for hid, script, command in specs:
        like = [(g, h) for g, group in enumerate(groups if isinstance(groups, list) else [])
                for h, hook in enumerate((group or {}).get("hooks") or [])
                if isinstance(hook, dict) and isinstance(hook.get("command"), str)
                and re.search(rf"/tools/hooks/{re.escape(script)}(?![\w.-])", hook["command"])]
        exact = _hook_positions(parsed, "PreToolUse", command)
        if len(like) != len(exact) or len(exact) > 1:
            return fail(f"{hid}: duplicate or non-canonical entry, left untouched")

    candidate = original
    for _hid, _script, command in specs:
        if not _hook_positions(tomllib.loads(candidate) if candidate.strip() else {},
                               "PreToolUse", command):
            candidate = candidate.rstrip("\n") + ("\n" if candidate.strip() else "") \
                + _head_parity_block(command)
    cparsed = tomllib.loads(candidate)
    positions: dict[str, tuple[int, int]] = {}
    for hid, _script, command in specs:
        matches = _hook_positions(cparsed, "PreToolUse", command)
        if len(matches) != 1 or not _head_parity_current(cparsed, matches[0], command):
            return fail(f"{hid}: definition not canonical, left untouched")
        positions[hid] = matches[0]
    markers = {hid: f".pantheon-head-parity-{hid}-verified.json" for hid, _s, _c in specs}
    keys = {hid: _hook_key(codex_home, "pre_tool_use", positions[hid]) for hid in positions}
    if candidate == original and all(
        _verified_marker_hit(codex_home, keys[hid], command, executable=executable,
                             marker_name=markers[hid]) for hid, _s, command in specs
    ):
        return False

    digests: dict[str, str] = {}
    by_key: dict[Any, dict[str, Any]] = {}
    if candidate != original:
        for hid, _script, command in specs:
            definition = _hook_definition_toml(cparsed, "PreToolUse", positions[hid])
            digest = definition and _precompute_hook_hash(
                definition, command, event_name="preToolUse", event_key="pre_tool_use",
                executable=executable, account_home=account_home, read_hooks=read_hooks)
            if not digest:
                return fail(f"hash precompute failed for {hid}; hooks left unwired")
            digests[hid] = digest
    else:
        hooks = _read_real_hooks(codex_home, account_home, executable=executable,
                                 read_hooks=read_hooks)
        if hooks is None:
            return fail("hooks/list unreadable; trust not verified")
        by_key = {hook.get("key"): hook for hook in hooks}
        for hid, _script, command in specs:
            hook = by_key.get(keys[hid]) or {}
            digest = hook.get("currentHash")
            if hook.get("command") != command or not (
                    isinstance(digest, str) and digest.startswith("sha256:")):
                return fail(f"{hid}: not reported by hooks/list as the canonical command")
            digests[hid] = digest

    final = candidate
    for hid, _script, _command in specs:
        current = tomllib.loads(final)
        updated = _set_trusted_hash(final, current, keys[hid], digests[hid])
        if updated is None:
            return fail(f"{hid}: trusted_hash could not be written")
        final = updated
        state = ((tomllib.loads(final).get("hooks") or {}).get("state") or {}).get(keys[hid]) or {}
        if state.get("enabled") is False or (by_key.get(keys[hid]) or {}).get("enabled") is False:
            updated = _set_hook_state_value(final, tomllib.loads(final), keys[hid], "enabled", True)
            if updated is None:
                return fail(f"{hid}: could not re-enable the hook")
            final = updated

    def _write_markers(config_text: str) -> None:
        for hid, _script, command in specs:
            _write_verified_marker(
                codex_home, _verified_marker_body(codex_home, keys[hid], command,
                                                  config_text.encode(), executable),
                marker_name=markers[hid])

    if final == original:
        _write_markers(original)
        return False
    if not _file_holds(config_path, original):
        return fail("config.toml changed during preparation; hooks left unwired")
    _write_config_preserving_mode(config_path, final)
    hooks = _read_real_hooks(codex_home, account_home, executable=executable, read_hooks=read_hooks)
    live = {hook.get("key"): hook for hook in hooks or []}
    if not all((live.get(keys[hid]) or {}).get("trustStatus") == "trusted"
               and (live.get(keys[hid]) or {}).get("enabled") is True
               and (live.get(keys[hid]) or {}).get("currentHash") == digests[hid]
               for hid in keys):
        _restore_if_unchanged(config_path, final, original)
        return fail("post-write hooks/list did not report every hook trusted+enabled under "
                    "the precomputed hash; original config restored")
    _write_markers(final)
    _worker_guard_log(f"{config_path}: head parity hooks installed and trusted")
    return True


def prepare_codex_launch(binding: Any, *, cwd: Path) -> None:
    """Seed a codex runtime's config before its interactive launch (T-5011 PR-A).

    Moved verbatim out of ``runtime_controller._start_runtime`` (T-4924 plan
    §2.4), same order and arguments. The home is ``binding.account_home /
    ".codex"``, NEVER an adapter's ``codex_home``: that is what the controller
    always seeded, and the two differ on the codex seat (its manifest
    ``codex_home`` is the account home itself).
    """
    codex_home = binding.account_home / ".codex"
    # TRUST modal -> config, never a keystroke (T-2594). cwd is the ACTUAL
    # resolved launch cwd, never a hardcoded guess -- see
    # ensure_project_trusted's own docstring.
    ensure_project_trusted(codex_home, cwd)
    # Update-picker/banner suppression (T-2597 wedges #2/#3) -- same
    # config-seed path as the trust fix above.
    ensure_update_check_disabled(codex_home)
    # Model-migration prompt suppression for known-hideable active
    # presets (T-2597 wedge #4) -- see ensure_model_migration_prompts_
    # hidden's own docstring for the documented residual gap.
    ensure_model_migration_prompts_hidden(codex_home)
    # T-4990: orientation/active-step lifecycle hooks come from the seat's own
    # clone and must be trusted before Codex starts; never hand-patch a seat.
    ensure_lifecycle_hooks(
        codex_home,
        binding.account_home,
        executable=Path(binding.launch.executable),
        persona=binding.persona,
    )
    # T-4166: codex 0.147 ships multi_agent default-on, so every codex runtime
    # (the codex seat and each Claude seat's fallback) gets the worker-guard
    # PreToolUse hook wired + trusted before launch -- see
    # ensure_worker_guard_hook's own docstring.
    ensure_worker_guard_hook(
        codex_home,
        binding.account_home,
        executable=Path(binding.launch.executable),
    )
    # T-6445: the head seat's Codex runtime also carries the password-file guard and pin
    # recall (orchestrator only; no-op for every other persona).
    parity_problems: list[str] = []
    ensure_head_parity_hooks(
        codex_home,
        binding.account_home,
        executable=Path(binding.launch.executable),
        persona=binding.persona,
        problems=parity_problems,
    )
    if parity_problems:
        # Never block the launch (a wedged head seat is worse than an unguarded one the trust
        # check already flags); but do not let it pass quietly either.
        print(f"[head-parity-hook] ERROR launching {binding.persona} with {len(parity_problems)} "
              "head parity problem(s); codex_hook_trust_check will FAIL: "
              + "; ".join(parity_problems), file=sys.stderr, flush=True)


if __name__ == "__main__":
    # Manual/ops entrypoint only (T-2600) -- `python3 -m tools.harness_adapter.codex
    # [--codex-home PATH] [--dry-run]`. NOT invoked on import; NOT wired into any
    # bringup path or timer.
    sys.exit(gc_trust_entries_cli())
