"""T-6736 (T-6167 F3): DARK, read-only live readers for the persona installer's operator attestations.

Two readers observe a seat's REAL state so ``operator.mailbox-acl`` and ``operator.credential.<ref>``
stop resting on operator self-attestation (ORG-080; prerequisite for the T-6305 live flip):

* ``MailboxAclReader`` -- the seat account's mailbox-group membership (injected ``HostIdentity``) and
  ``/usr/bin/getfacl -p`` over the seat's own maildir (RECEIVE: every group member) and every sibling
  persona maildir (SEND: this seat's account only), judged by ``tools.mailbox_onboard.acl_gaps``.
  It never lists, opens or reads maildir contents and never runs systemctl.
* ``CredentialGrantReader`` -- the credential proxy CONTROL PLANE only: exactly ``GET /v1/whoami`` then
  ``GET /v1/grants`` on a unix socket. It never opens a credential file and never imports the credential
  broker or any OpenBao code (ORG-105 / T-6129: no host-file credential producer; ORG-107: the proxy
  is the observation surface). Evidence keeps only {cred, decision, issued_at, expires_at} per grant.

DARK BY CONSTRUCTION: ``LIVE_ATTEST_SEATS`` maps a TARGET seat account to the literal ``False`` (no env
var, flag or override). Each reader's constructor refuses unless the pin for its seat is the literal
``True``; enabling a seat is a separate reviewed one-line change. No production caller constructs a
reader or hands the installer a ``LiveAttestSource`` (T-6305 wiring is out of scope), and a test pins that.

TRUST BOUNDARY (T-6793): the installer's ``live_attest_source`` callable is the trust boundary. The installer
judges whatever evidence it returns, so production wiring must build that evidence only through
``LiveAttestSource`` plus these readers, never as a hand-built ``LiveAttestEvidence``.

The evidence types and the judgement of them live in ``persona_installer_attest_evidence`` (pure) so the
installer never imports this module. ``classify_mailbox`` here is pure too (no I/O, no pin).
"""

from __future__ import annotations

import json
import pwd
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Final, Mapping, Sequence

from tools import credential_proxy as _cp
from tools import persona_installer_attest_evidence as ev
from tools import persona_installer_proxy_refs as _pr
from tools._organ_lifecycle import CommandResult, CommandRunner
from tools.mailbox_onboard import HostIdentity, MailboxContext, acl_gaps, acl_is_exact, all_persona_bindings, parse_getfacl

#: Per TARGET seat account: the literal False until a reviewed flip (mirrors germinate preflight_live).
LIVE_ATTEST_SEATS: Final[Mapping[str, bool]] = {"agent_sub2": False}

GETFACL: Final = "/usr/bin/getfacl"
MAILBOX_SUBDIRS: Final = ("", "new", "tmp")
COMMAND_TIMEOUT_SECONDS: Final = 15
PROXY_TIMEOUT_SECONDS: Final = 5.0
MAX_PROXY_TIMEOUT_SECONDS: Final = 30.0
MAX_RESPONSE_BYTES: Final = 1 << 20
WHOAMI_PATH: Final = "/v1/whoami"
GRANTS_PATH: Final = "/v1/grants"
_STATUS_RE = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?=[ \r\n]|$)")


class LiveAttestDisabled(RuntimeError):
    """The live attest reader is dark for this seat (LIVE_ATTEST_SEATS)."""


def _require_enabled(seat: str, what: str) -> None:
    if LIVE_ATTEST_SEATS.get(seat) is not True:
        raise LiveAttestDisabled(
            f"the live {what} reader is dark for seat {seat!r} (LIVE_ATTEST_SEATS; a reviewed flip enables it)"
        )


class _BoundedRunner:
    """The default runner: argv only (no shell), no stdin, a timeout."""

    def __init__(self, timeout: int = COMMAND_TIMEOUT_SECONDS) -> None:
        self.timeout = timeout

    def run(self, argv: Sequence[str]) -> CommandResult:
        completed = subprocess.run(
            list(argv), capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=self.timeout
        )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


# --- mailbox -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MailboxTarget:
    hub: Path
    group: str
    hub_owner: str
    persona: str
    account: str
    siblings: tuple[str, ...]  # every OTHER persona the manifest binds: their maildirs are the SEND targets


def mailbox_target_from_context(ctx: MailboxContext, persona: str) -> MailboxTarget:
    binding = ctx.manifest.binding(persona)
    siblings = tuple(b.persona for b in all_persona_bindings(ctx.manifest) if b.persona != persona)
    return MailboxTarget(ctx.mailbox_hub, ctx.mailbox_group, ctx.hub_owner, persona, binding.account, siblings)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """json object hook: a repeated key (at any nesting level) is a conflicting fact, never settled last-wins."""
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


_STICKY_FLAGS = re.compile(r"[s-][s-]t")


def sticky_paths(text: str) -> frozenset[str]:
    """Paths whose getfacl ``# flags:`` line sets the sticky bit (``t`` in position 3). T-6836: derived HERE, from the
    text this reader already holds, so the shared ``parse_getfacl`` (germinate rollback compares its entries by dict
    equality) stays identical to main. A flags line is attributed to the preceding ``# file:`` header."""
    out: set[str] = set()
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("# file: "):
            current = line[len("# file: "):]
        elif line.startswith("# flags:") and current is not None and _STICKY_FLAGS.fullmatch(line.split(":", 1)[1].strip()):
            out.add(current)
    return frozenset(out)


def classify_mailbox(
    *,
    member_ok: bool,
    members: Sequence[str],
    account: str,
    owner: str,
    own_paths: Sequence[str],
    own_parsed: Mapping[str, dict],
    siblings: Mapping[str, tuple[Sequence[str], Mapping[str, dict]]],
    own_sticky: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...]]:
    """(status, gaps). Pure. An unobserved path is ``unobservable`` (not a gap); a non-member is
    ``not-member``; otherwise ``acl_gaps`` (effective rwx, access + default) decides: every group member on
    the seat's own maildir (receive) and this seat's account on each sibling maildir (send). The own maildir
    must also be EXACTLY the closed set (``acl_is_exact``): an extra principal, a named group or an unmodelled
    line is a ``gap`` too (listed first). A sticky bit on the own ``new/`` is a ``gap`` (T-6836: it refuses the seat's
    claim rename, so mail is silently not delivered; only when the seat account is not the hub/maildir
    owner). Known residuals getfacl cannot show, so ``attested`` does not rule them out: immutable attrs
    (chattr +i), LSM denials, read-only mounts and hub-traversal denials. An account missing from the observed members contradicts ``member_ok``: ``gap``."""
    if not member_ok:
        return "not-member", ()
    if not members:
        return "unobservable", ("no mailbox group members observed (cannot evaluate)",)
    if account not in members:
        # member_ok (user_in_group) and the observed member list contradict each other: not a clean not-member
        return "gap", (f"seat account {account} is not in the observed group members",)
    if not own_paths:  # nothing observed cannot support an attested claim
        return "unobservable", ("no own maildir paths to evaluate",)
    for name, (paths, _parsed) in siblings.items():
        if not paths:  # a sibling with nothing observed cannot support an attested send claim
            return "unobservable", (f"no paths for sibling {name}",)
    unobserved = [p for p in own_paths if p not in own_parsed]
    for _name, (paths, parsed) in siblings.items():
        unobserved.extend(p for p in paths if p not in parsed)
    if unobserved:
        return "unobservable", tuple(f"{p}: no ACL observed" for p in unobserved)
    # T-6793 exactness: the seat's OWN maildir (receive surface) must be exactly the closed set, so an extra
    # principal, a named group, an unmodelled line or a non-closed base entry is not confirmed. Siblings stay on
    # the send-direction gap check. These gaps go FIRST so the evidence clip (_MAX_GAPS) can never drop them.
    gaps: list[str] = []
    closed = {member for member in members if member != owner}
    for path in own_paths:
        # T-6836: the seat's claim rename (tools/mailbox.py _claim, which swallows OSError: silent non-delivery) out of
        # a sender-owned file in new/ is EPERM under a sticky bit (`# flags: --t`) unless the seat owns the directory
        # or the file, so a seat account that IS the hub/maildir owner is not blocked. A sticky tmp/ or root is not a
        # claim blocker, and the shared acl_is_exact deliberately does not read sticky (germinate cannot repair it).
        if account != owner and path in own_sticky and path.rsplit("/", 1)[-1] == "new":
            gaps.append(f"{path}: sticky bit set on own new/ (claim rename refused; mail silently not delivered)")
    for path in own_paths:
        if acl_is_exact(own_parsed, (path,), tuple(members), owner):
            continue
        entry = own_parsed[path]
        extras = sorted({n for kind in ("access", "default") for n in entry.get(kind, {})} - closed)
        extras += [f"group:{n}" for n in sorted(entry.get("group_named", {}))]
        extras += [f"default:group:{n}" for n in sorted(entry.get("default_group_named", {}))]
        notes = [f"extra: {', '.join(extras)}"] if extras else []
        if entry.get("unmodelled"):  # a count only: raw ACL text never enters evidence
            notes.append(f"unmodelled entries: {len(entry['unmodelled'])}")
        suffix = f" ({'; '.join(notes)})" if notes else ""
        gaps.append(f"{path}: ACL is not the exact closed set{suffix}")
    # acl_gaps ignores `unmodelled` and treats a missing mask as no mask (shared with T-6009/germinate), so the
    # sibling facts it cannot judge are surfaced here, as counts only, BEFORE the (possibly long) acl_gaps output
    # so the evidence clip (_MAX_GAPS) can never drop them
    for name, (paths, parsed) in siblings.items():
        for path in paths:
            entry = parsed.get(path, {})
            if entry.get("owner") != owner:  # the kernel judges the owner by user::; never echo the observed owner
                gaps.append(f"send to {name}: {path}: owner is not the hub owner")
            n = len(entry.get("unmodelled", ()))
            if n:
                gaps.append(f"send to {name}: {path}: ACL has {n} unmodelled entries")
            named_access = bool(entry.get("access") or entry.get("group_named"))
            named_default = bool(entry.get("default") or entry.get("default_group_named"))
            if (named_access and entry.get("mask") is None) or (named_default and entry.get("default_mask") is None):
                gaps.append(f"send to {name}: {path}: named ACL entries without a mask")
    gaps.extend(acl_gaps(own_parsed, tuple(own_paths), tuple(members), owner))
    for name, (paths, parsed) in siblings.items():
        gaps.extend(f"send to {name}: {g}" for g in acl_gaps(parsed, tuple(paths), (account,), owner))
    return ("gap", tuple(gaps)) if gaps else ("attested", ())


class MailboxAclReader:
    """Read-only mailbox ACL observer for one seat binding. DARK (see module doc)."""

    def __init__(
        self,
        seat: str,
        target: MailboxTarget,
        *,
        host_identity: HostIdentity,
        runner: CommandRunner | None = None,
    ) -> None:
        _require_enabled(seat, "mailbox ACL")
        self.seat = seat
        self.target = target
        self._host = host_identity
        self._runner: CommandRunner = runner if runner is not None else _BoundedRunner()

    def _evidence(self, status: str, gaps: Sequence[str] = (), detail: str = "") -> ev.MailboxAclEvidence:
        t = self.target
        return ev.MailboxAclEvidence(t.persona, t.account, str(t.hub), status, tuple(gaps), detail)

    def _getfacl_text(self, paths: Sequence[str]) -> str:
        # fixed argv (absolute getfacl, -p): read-only; a nonzero rc for a missing path simply leaves it out
        return self._runner.run((GETFACL, "-p", *paths)).stdout

    def _getfacl(self, paths: Sequence[str]) -> dict[str, dict]:
        return parse_getfacl(self._getfacl_text(paths))

    def observe(self) -> ev.MailboxAclEvidence:
        t = self.target
        try:
            member_ok, member_detail = self._host.user_in_group(t.account, t.group)
            if not member_ok:
                return self._evidence("not-member", (), member_detail)
            members = tuple(self._host.group_members(t.group))
            own_paths = tuple(str(t.hub / t.persona / sub) if sub else str(t.hub / t.persona) for sub in MAILBOX_SUBDIRS)
            own_text = self._getfacl_text(own_paths)
            own_parsed = parse_getfacl(own_text)
            own_sticky = sticky_paths(own_text)
            siblings: dict[str, tuple[tuple[str, ...], dict[str, dict]]] = {}
            for name in t.siblings:
                paths = tuple(str(t.hub / name / sub) if sub else str(t.hub / name) for sub in MAILBOX_SUBDIRS)
                siblings[name] = (paths, self._getfacl(paths))
        except (OSError, subprocess.SubprocessError) as exc:
            return self._evidence("unobservable", (), f"cannot observe: {type(exc).__name__}")
        status, gaps = classify_mailbox(
            member_ok=True,
            members=members,
            account=t.account,
            owner=t.hub_owner,
            own_paths=own_paths,
            own_parsed=own_parsed,
            siblings=siblings,
            own_sticky=own_sticky,
        )
        return self._evidence(status, gaps)


# --- credential proxy --------------------------------------------------------------------------------


class _Unobservable(Exception):
    """Internal: the proxy observation failed. Carries a fixed-vocabulary reason, never network text."""


class CredentialGrantReader:
    """Read-only, value-free observer of the credential proxy control plane for one seat. DARK."""

    def __init__(
        self,
        seat: str,
        *,
        persona: str,
        account: str,
        expected_proxy_seat: str | None = None,
        socket_path: str = _cp.DEFAULT_PROXY_SOCKET,
        ref_map: Mapping[str, str] | None = None,
        timeout_s: float = PROXY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] | None = None,
        uid_lookup: Callable[[str], int] | None = None,
    ) -> None:
        _require_enabled(seat, "credential grant")
        if not 0 < timeout_s <= MAX_PROXY_TIMEOUT_SECONDS:
            raise ValueError("timeout_s must be in (0, 30]")
        mapped: dict[str, str] = {}
        for ref_id, cred in (ref_map or {}).items():
            canonical = _cp.canonical_ref(cred)
            if not isinstance(ref_id, str) or not ref_id or canonical is None:
                raise ValueError("ref_map must map an installer ref id to a cred:<service>/<purpose> ref")
            mapped[ref_id] = canonical
        self.seat = seat
        self.persona = persona
        self.account = account
        self._expected = expected_proxy_seat if expected_proxy_seat is not None else persona
        self._socket = socket_path
        self._ref_map = mapped
        self._timeout = timeout_s
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # the account's real uid, cross-checked against the proxy's whoami uid; injected so tests never
        # resolve a real account
        self._uid_lookup: Callable[[str], int] = uid_lookup or (lambda name: pwd.getpwnam(name).pw_uid)

    @classmethod
    def from_binding(cls, seat: str, binding: Any, **kwargs: Any) -> "CredentialGrantReader":
        """T-6792: build from a manifest ``PersonaBinding``; ``ref_map`` is the binding's DECLARED ``proxy_ref``
        set (refs without one read ``unmapped`` and keep the capability check). Still dark: the constructor's
        LIVE_ATTEST_SEATS pin applies, and ``ref_map`` may not be overridden here."""
        return cls(
            seat,
            persona=binding.persona,
            account=binding.account,
            ref_map=_pr.credential_ref_map(binding.credential_refs),
            **kwargs,
        )

    def _get_json(self, path: str) -> Any:
        """One bounded GET (the only verb this class can send); any failure is ``_Unobservable``."""
        if path not in (WHOAMI_PATH, GRANTS_PATH):
            raise _Unobservable("path not allowed")
        request = f"GET {path} HTTP/1.1\r\nHost: {_cp.CONTROL_HOST}\r\nConnection: close\r\n\r\n".encode()
        deadline = time.monotonic() + self._timeout
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self._timeout)
            sock.connect(self._socket)
            sock.sendall(request)
            chunks: list[bytes] = []
            size = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _Unobservable("timeout")
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise _Unobservable("response too large")
                chunks.append(chunk)
        except _Unobservable:
            raise
        except OSError as exc:  # includes socket.timeout, connect refusal, an absent socket
            raise _Unobservable(f"socket: {type(exc).__name__}") from None
        finally:
            sock.close()
        head, sep, payload = b"".join(chunks).partition(b"\r\n\r\n")
        match = _STATUS_RE.match(head)
        if not sep or match is None:
            raise _Unobservable("malformed response")
        if not 200 <= int(match.group(1)) < 300:
            raise _Unobservable(f"http status {int(match.group(1))}")
        try:
            return json.loads(payload.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        except (ValueError, RecursionError):  # a hostile deeply nested body must never raise out of observe()
            raise _Unobservable("body is not json") from None

    def _unobservable(self, detail: str) -> ev.CredentialEvidence:
        return ev.CredentialEvidence(self.persona, self.account, "unobservable", (), detail)

    def observe(self, ref_ids: Sequence[str]) -> ev.CredentialEvidence:
        try:
            whoami = self._get_json(WHOAMI_PATH)
        except _Unobservable as exc:
            return self._unobservable(str(exc))
        seat_known = isinstance(whoami, Mapping) and isinstance(whoami.get("seat"), str)
        if not seat_known:
            return self._unobservable("whoami body malformed")
        try:
            uid = self._uid_lookup(self.account)
        except (KeyError, OSError, ValueError):
            return self._unobservable("account unknown to pwd")
        # the whoami must name the expected seat AND the account's uid before grants are fetched at all
        refusal = ev.whoami_refusal(
            persona=self.persona, account=self.account, expected_seat=self._expected, expected_uid=uid, whoami=whoami
        )
        if refusal is not None:
            return refusal
        try:
            grants_doc = self._get_json(GRANTS_PATH)
        except _Unobservable as exc:
            return self._unobservable(str(exc))
        return ev.classify_credentials(
            persona=self.persona,
            account=self.account,
            expected_seat=self._expected,
            expected_uid=uid,
            whoami=whoami,
            grants_doc=grants_doc,
            ref_map=self._ref_map,
            ref_ids=tuple(ref_ids),
            now=self._clock(),
        )


# --- the installer-facing source ---------------------------------------------------------------------


class LiveAttestSource:
    """The callable ``PersonaInstaller(live_attest_source=...)`` takes: plan -> typed evidence.

    TRUST BOUNDARY: the installer judges whatever this callable returns. Production wiring must build
    evidence only through this class plus the readers, never a hand-built ``LiveAttestEvidence``.

    A reader that is not supplied leaves its action on today's capability check. A reader that raises
    yields ``unobservable`` evidence (the installer refuses it), never an exception carrying text."""

    def __init__(
        self, *, mailbox: MailboxAclReader | None = None, credential: CredentialGrantReader | None = None
    ) -> None:
        self._mailbox = mailbox
        self._credential = credential

    def __call__(self, plan: Any) -> ev.LiveAttestEvidence:
        mailbox = credential = None
        if self._mailbox is not None:
            try:
                mailbox = self._mailbox.observe()
            except Exception as exc:
                t = self._mailbox.target
                mailbox = ev.MailboxAclEvidence(
                    t.persona, t.account, str(t.hub), "unobservable", (), f"reader failed: {type(exc).__name__}"
                )
        if self._credential is not None:
            ref_ids = tuple(
                a.target for a in plan.operator_actions if a.action_id == f"{ev.CREDENTIAL_ACTION_PREFIX}{a.target}"
            )
            try:
                credential = self._credential.observe(ref_ids)
            except Exception as exc:
                credential = ev.CredentialEvidence(
                    self._credential.persona,
                    self._credential.account,
                    "unobservable",
                    (),
                    f"reader failed: {type(exc).__name__}",
                )
        return ev.LiveAttestEvidence(mailbox=mailbox, credential=credential)
