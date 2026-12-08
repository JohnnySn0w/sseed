"""T-6736 (T-6167 F3): the DARK live attest readers and the installer seam.

Fixtures only: a fake command runner for getfacl, a fake AF_UNIX credential-proxy server in a temp dir,
a simulated host backend. Nothing here names a live path, opens a credential, or touches a mailbox."""

from __future__ import annotations

import ast
import builtins
import dataclasses
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tools import persona_installer as _pim
from tools import persona_installer_attest_evidence as ev
from tools import persona_installer_live_attest as la
from tools import test_persona_installer as _t
from tools._organ_lifecycle import CommandResult, FakeCommandRunner
from tools.mailbox_onboard import FakeHostIdentity
from tools.persona_installer import ApplyReceipt, SimulatedHostBackend

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc)
FUTURE = "2026-11-16T13:00:00.000Z"
PAST = "2026-11-16T11:00:00.000Z"
ISSUED = "2026-11-16T10:00:00.000Z"
SEAT = "agent_sub2"  # the one key in LIVE_ATTEST_SEATS; tests flip it with patch.dict, never in source
GROUP = "pantheon-mailbox"
OWNER = "hubowner"
ACCOUNT = "agent-recovery"  # recovery's account in the fixture manifest
PEER_ACCOUNT = "codex"  # consultant's
HUB = "/fixture-hub"
CANARY = "CANARY-free-text-9d2e"


def enabled():
    return patch.dict(la.LIVE_ATTEST_SEATS, {SEAT: True})


# --- getfacl fixtures ------------------------------------------------------------------------------


def facl(path, users=None, mask="rwx", default_users="same", default_mask="rwx", owner=OWNER):
    users = {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx"} if users is None else users
    default_users = users if default_users == "same" else default_users
    lines = [f"# file: {path}", f"# owner: {owner}", "# group: x", "user::rwx"]
    lines += [f"user:{name}:{perms}" for name, perms in users.items()]
    lines += ["group::---", f"mask::{mask}", "other::---", "default:user::rwx"]
    lines += [f"default:user:{name}:{perms}" for name, perms in default_users.items()]
    lines += ["default:group::---", f"default:mask::{default_mask}", "default:other::---", ""]
    return "\n".join(lines)


def three(root, **kw):
    return "\n".join(facl(p, **kw) for p in (root, f"{root}/new", f"{root}/tmp"))


def with_extra_line(scripts, hub, extra, own="recovery"):
    """The own maildir's getfacl text with one extra entry line appended (to its last block)."""
    key = argv_for(f"{hub}/{own}")
    scripts[key] = CommandResult(0, scripts[key].stdout + extra + "\n", "")
    return scripts


def edit_facl(scripts, hub, fn, who="recovery"):
    """Apply `fn(text) -> text` to one maildir's scripted getfacl output."""
    key = argv_for(f"{hub}/{who}")
    scripts[key] = CommandResult(0, fn(scripts[key].stdout), "")
    return scripts


#: (label, extra line): a named group on the own maildir is not in the T-6091 closed set; neither is an unknown tag
UNMODELLED_OWN_LINES = (
    ("group:<name>", "group:staff:rwx"),
    ("default:group:<name>", "default:group:staff:rwx"),
    ("numeric gid", "group:4242:rwx"),
    ("unknown entry type", "bogus:staff:rwx"),
)


#: (label, extra line) appended to a SIBLING's last block: each is unmodelled by the closed grammar
SIBLING_UNMODELLED_LINES = (
    ("mask with a qualifier", "mask:x:r--"),
    ("uppercase perms", "mask::R--"),
    ("duplicate user entry", f"user:{ACCOUNT}:---"),
)


#: (label, owner of the SIBLING text, fn): a sibling maildir the hub owner does not own (T-6793 R1d)
def _owned_by_seat_account(text):
    return text.replace(f"# owner: {OWNER}", f"# owner: {ACCOUNT}").replace("\nuser::rwx", "\nuser::---")


def _no_owner_line(text):
    return "\n".join(ln for ln in text.split("\n") if not ln.startswith("# owner:"))


def _owned_by_third_account(text):
    return text.replace(f"# owner: {OWNER}", "# owner: eve")


def _owned_by_case_variant(text):  # differs from the hub owner ONLY by case: kills a case-insensitive compare
    return text.replace(f"# owner: {OWNER}", f"# owner: {OWNER.title()}")


def _non_root_block_owner_only(text):  # only the `<sibling>/new` block's owner line: kills a root-block-only check
    blocks = text.split("# file:")
    assert len(blocks) == 4 and blocks[2].lstrip().split("\n")[0].endswith("/new"), blocks
    blocks[2] = blocks[2].replace(f"# owner: {OWNER}", "# owner: eve")
    return "# file:".join(blocks)


SIBLING_NOT_HUB_OWNER = (
    ("owned by the seat account with user::---", _owned_by_seat_account, ACCOUNT),
    ("no owner line", _no_owner_line, None),
    ("owned by a third account", _owned_by_third_account, "eve"),
    ("owner differs only by case", _owned_by_case_variant, OWNER.title()),
    ("owner differs in a non-root block only", _non_root_block_owner_only, "eve"),
)


def argv_for(root):
    return (la.GETFACL, "-p", root, f"{root}/new", f"{root}/tmp")


def good_scripts(hub=HUB, own="recovery", siblings=("consultant",), own_kw=None, sibling_kw=None):
    scripted = {argv_for(f"{hub}/{own}"): CommandResult(0, three(f"{hub}/{own}", **(own_kw or {})), "")}
    for name in siblings:
        scripted[argv_for(f"{hub}/{name}")] = CommandResult(0, three(f"{hub}/{name}", **(sibling_kw or {})), "")
    return scripted


def host(member=True, members=(ACCOUNT, PEER_ACCOUNT)):
    return FakeHostIdentity(
        memberships={(ACCOUNT, GROUP): (member, "fixture membership")}, members={GROUP: list(members)}
    )


def target(hub=HUB, siblings=("consultant",)):
    return la.MailboxTarget(Path(hub), GROUP, OWNER, "recovery", ACCOUNT, tuple(siblings))


def mailbox_reader(runner, hub=HUB, siblings=("consultant",), member=True, members=(ACCOUNT, PEER_ACCOUNT)):
    with enabled():
        return la.MailboxAclReader(
            SEAT, target(hub, siblings), host_identity=host(member, members), runner=runner
        )


# --- fake credential proxy -------------------------------------------------------------------------


def grant(
    cred="cred:svc/one", decision="auto", expires=FUTURE, reason=CANARY, request_id="r_" + "0" * 32, issued=ISSUED
):
    return {
        "grant_id": "g_fixture",
        "cred": cred,
        "decision": decision,
        "request_id": request_id,
        "reason": reason,
        "issued_at": issued,
        "expires_at": expires,
        "uses": 0,
    }


class FakeProxy:
    """A one-thread AF_UNIX HTTP server. Records (method, path) and the Host header per request."""

    def __init__(self, case, script, silent=False):
        self.script = script
        self.silent = silent
        self.requests: list[tuple[str, str]] = []
        self.hosts: list[str] = []
        self._dir = tempfile.TemporaryDirectory(dir="/tmp")  # tmp_path can exceed the 108-byte sun_path limit
        case.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "p.sock")
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(8)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        case.addCleanup(self.close)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=3)
        self._srv.close()

    def _loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                try:
                    self._serve(conn)
                except OSError:
                    pass

    def _serve(self, conn):
        conn.settimeout(2)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        lines = data.decode("latin-1").split("\r\n")
        method, path, _ver = lines[0].split(" ")
        self.requests.append((method, path))
        self.hosts.extend(line.split(":", 1)[1].strip() for line in lines[1:] if line.lower().startswith("host:"))
        if self.silent:
            self._stop.wait(2)
            return
        status, body = self.script.get(path, (404, b"{}"))
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        conn.sendall(f"HTTP/1.1 {status} X\r\nConnection: close\r\n\r\n".encode() + payload)


PROXY_UID = 1234  # the uid the fake proxy reports, and the one the injected lookup returns


def good_script(seat="recovery", grants=None, whoami=None):
    return {
        "/v1/whoami": (200, {"seat": seat, "uid": PROXY_UID} if whoami is None else whoami),
        "/v1/grants": (200, {"grants": [grant()] if grants is None else grants}),
    }


def cred_reader(
    path, ref_map=None, timeout_s=2.0, persona="recovery", account=ACCOUNT, expected=None, uid_lookup=lambda _a: PROXY_UID
):
    with enabled():
        return la.CredentialGrantReader(
            SEAT,
            persona=persona,
            account=account,
            expected_proxy_seat=expected,
            socket_path=path,
            ref_map={"fixture/one": "cred:svc/one"} if ref_map is None else ref_map,
            timeout_s=timeout_s,
            clock=lambda: NOW,
            uid_lookup=uid_lookup,
        )


# --- pins ------------------------------------------------------------------------------------------


class PinTests(unittest.TestCase):
    def test_live_attest_pins_are_literal_false(self) -> None:
        tree = ast.parse(Path(la.__file__).read_text(encoding="utf-8"))
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "LIVE_ATTEST_SEATS":
                found.append(node.value)
            elif isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "LIVE_ATTEST_SEATS" for t in node.targets):
                found.append(node.value)
        self.assertEqual(len(found), 1)
        self.assertIsInstance(found[0], ast.Dict)
        self.assertTrue(found[0].values)
        for value in found[0].values:
            self.assertIsInstance(value, ast.Constant)
            self.assertIs(value.value, False)
        self.assertEqual(dict(la.LIVE_ATTEST_SEATS), {"agent_sub2": False})

    def test_readers_refuse_when_seat_pin_dark(self) -> None:
        for seat in ("agent_sub2", "nobody"):
            with self.subTest(seat=seat):
                with self.assertRaises(la.LiveAttestDisabled):
                    la.MailboxAclReader(seat, target(), host_identity=host(), runner=FakeCommandRunner())
                with self.assertRaises(la.LiveAttestDisabled):
                    la.CredentialGrantReader(seat, persona="recovery", account=ACCOUNT)

    def test_pure_classifiers_need_no_pin(self) -> None:
        self.assertEqual(la.LIVE_ATTEST_SEATS[SEAT], False)
        status, gaps = la.classify_mailbox(
            member_ok=False, members=(), account=ACCOUNT, owner=OWNER, own_paths=(), own_parsed={}, siblings={}
        )
        self.assertEqual((status, gaps), ("not-member", ()))
        out = ev.classify_credentials(
            persona="recovery", account=ACCOUNT, expected_seat="recovery", whoami={"seat": "recovery", "uid": PROXY_UID},
            grants_doc={"grants": []}, ref_map={}, ref_ids=("a/b",), now=NOW, expected_uid=PROXY_UID,
        )
        self.assertEqual([r.status for r in out.refs], ["unmapped"])


# --- mailbox reader --------------------------------------------------------------------------------


class MailboxReaderTests(unittest.TestCase):
    def test_mailbox_reader_attests_both_directions(self) -> None:
        runner = FakeCommandRunner(good_scripts())
        out = mailbox_reader(runner).observe()
        self.assertEqual((out.status, out.gaps), ("attested", ()))
        self.assertEqual((out.persona, out.account, out.hub), ("recovery", ACCOUNT, HUB))
        self.assertEqual(len(runner.calls), 2)  # own maildir + one sibling

    def test_mailbox_reader_reports_receive_gap(self) -> None:
        own = {"default_users": {ACCOUNT: "rwx"}}  # codex missing from the own maildir default ACL
        out = mailbox_reader(FakeCommandRunner(good_scripts(own_kw=own))).observe()
        self.assertEqual(out.status, "gap")
        self.assertTrue(any(PEER_ACCOUNT in g and f"{HUB}/recovery" in g and "default" in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_reports_send_gap(self) -> None:
        sib = {"users": {PEER_ACCOUNT: "rwx"}, "default_users": {PEER_ACCOUNT: "rwx"}}  # no entry for this seat
        out = mailbox_reader(FakeCommandRunner(good_scripts(sibling_kw=sib))).observe()
        self.assertEqual(out.status, "gap")
        self.assertTrue(any("consultant" in g and f"{HUB}/consultant" in g and ACCOUNT in g for g in out.gaps), out.gaps)
        self.assertFalse(any(PEER_ACCOUNT in g.split(":")[0] for g in out.gaps), out.gaps)  # send checks THIS seat only

    def test_mailbox_reader_masked_entry_is_a_gap(self) -> None:
        own = {"users": {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx"}, "mask": "r-x"}
        out = mailbox_reader(FakeCommandRunner(good_scripts(own_kw=own))).observe()
        self.assertEqual(out.status, "gap")
        self.assertTrue(any("masked" in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_non_member_is_not_attested(self) -> None:
        runner = FakeCommandRunner(good_scripts())
        out = mailbox_reader(runner, member=False).observe()
        self.assertEqual(out.status, "not-member")
        self.assertNotEqual(out.status, "attested")
        self.assertEqual(runner.calls, [])  # nothing to observe once membership fails

    def test_mailbox_reader_getfacl_missing_is_unobservable(self) -> None:
        class Missing:
            def run(self, argv):
                raise FileNotFoundError(argv[0])

        out = mailbox_reader(Missing()).observe()
        self.assertEqual(out.status, "unobservable")
        self.assertNotIn(HUB, out.detail)

    def test_mailbox_reader_timeout_is_unobservable(self) -> None:
        import subprocess

        class Slow:
            def run(self, argv):
                raise subprocess.TimeoutExpired(argv, 1)

        self.assertEqual(mailbox_reader(Slow()).observe().status, "unobservable")

    def test_mailbox_reader_no_members_is_unobservable(self) -> None:
        out = mailbox_reader(FakeCommandRunner(good_scripts()), members=()).observe()
        self.assertEqual(out.status, "unobservable")

    def test_mailbox_reader_unobserved_path_is_unobservable(self) -> None:
        # rc 1 and only the top directory printed: new/ and tmp/ were never observed
        partial = {argv_for(f"{HUB}/recovery"): CommandResult(1, facl(f"{HUB}/recovery"), "no such file")}
        scripted = good_scripts()
        scripted.update(partial)
        out = mailbox_reader(FakeCommandRunner(scripted)).observe()
        self.assertEqual(out.status, "unobservable")
        self.assertTrue(any(f"{HUB}/recovery/new" in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_runs_only_getfacl_and_never_reads_maildirs(self) -> None:
        runner = FakeCommandRunner(good_scripts())
        seen: list[str] = []

        def spy(real):
            def wrapper(path, *a, **k):
                seen.append(str(path))
                return real(path, *a, **k)

            return wrapper

        with patch.object(builtins, "open", spy(builtins.open)), patch.object(
            os, "listdir", spy(os.listdir)
        ), patch.object(os, "scandir", spy(os.scandir)), patch.object(os, "stat", spy(os.stat)):
            out = mailbox_reader(runner).observe()
        self.assertEqual(out.status, "attested")
        self.assertTrue(runner.calls)
        for argv in runner.calls:
            self.assertEqual(argv[:2], ("/usr/bin/getfacl", "-p"))
            self.assertFalse(any("systemctl" in part for part in argv))
        self.assertEqual([p for p in seen if p.startswith(HUB)], [])

    def test_mailbox_reader_extra_named_entry_on_own_maildir_is_gap(self) -> None:
        both = {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx", "mallory": "rwx"}
        cases = {
            "access": {"users": both, "default_users": {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx"}},
            "default": {"users": {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx"}, "default_users": both},
        }
        for label, own in cases.items():
            with self.subTest(label):
                out = mailbox_reader(FakeCommandRunner(good_scripts(own_kw=own))).observe()
                self.assertEqual(out.status, "gap")
                exact = [g for g in out.gaps if "not the exact closed set" in g]
                self.assertTrue(exact and f"{HUB}/recovery" in exact[0] and "mallory" in exact[0], out.gaps)

    def test_mailbox_reader_non_closed_base_entry_on_own_maildir_is_gap(self) -> None:
        scripts = good_scripts()
        key = argv_for(f"{HUB}/recovery")
        scripts[key] = CommandResult(0, scripts[key].stdout.replace("group::---", "group::r-x"), "")
        out = mailbox_reader(FakeCommandRunner(scripts)).observe()
        self.assertEqual(out.status, "gap")
        self.assertTrue(any("not the exact closed set" in g and "extra" not in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_named_group_on_own_maildir_is_gap(self) -> None:
        for label, extra in UNMODELLED_OWN_LINES:
            with self.subTest(label):
                out = mailbox_reader(FakeCommandRunner(with_extra_line(good_scripts(), HUB, extra))).observe()
                self.assertEqual(out.status, "gap")
                exact = [g for g in out.gaps if "not the exact closed set" in g]
                self.assertTrue(exact and f"{HUB}/recovery" in exact[0], out.gaps)

    def test_mailbox_reader_exactness_gap_survives_gap_clipping(self) -> None:
        many = tuple(f"m{i}" for i in range(17))  # members with no ACL entries: 17 * 3 paths * 2 kinds of gaps
        both = {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx", "mallory": "rwx"}
        own = {"users": both, "default_users": both}
        runner = FakeCommandRunner(good_scripts(own_kw=own))
        out = mailbox_reader(runner, members=(ACCOUNT, PEER_ACCOUNT, *many)).observe()
        self.assertEqual(out.status, "gap")
        self.assertGreater(len(out.gaps), ev._MAX_GAPS)  # the clip is real
        clipped = out.to_dict()["gaps"]
        self.assertEqual(len(clipped), ev._MAX_GAPS)
        exact = [g for g in clipped if "not the exact closed set" in g]
        self.assertEqual(len(exact), 3, clipped)  # one per own path, none clipped away
        self.assertEqual(clipped[:3], exact)

    def test_mailbox_reader_account_not_in_members_is_gap(self) -> None:
        out = mailbox_reader(FakeCommandRunner(good_scripts()), member=True, members=(PEER_ACCOUNT,)).observe()
        self.assertEqual(out.status, "gap")
        self.assertEqual(out.gaps, (f"seat account {ACCOUNT} is not in the observed group members",))

    def test_mailbox_extras_string_names_groups_and_counts_unmodelled_without_raw_text(self) -> None:
        scripts = with_extra_line(good_scripts(), HUB, "group:staff:rwx")
        scripts = with_extra_line(scripts, HUB, f"bogus:{CANARY}:rwx")
        out = mailbox_reader(FakeCommandRunner(scripts)).observe()
        self.assertEqual(out.status, "gap")
        (gap,) = [g for g in out.gaps if "not the exact closed set" in g]
        self.assertIn("extra: group:staff", gap)
        self.assertIn("unmodelled entries: 1", gap)
        self.assertNotIn(CANARY, " ".join(out.gaps))
        self.assertNotIn(CANARY, json.dumps(out.to_dict()))

    def test_mailbox_reader_extra_entry_on_sibling_maildir_does_not_block(self) -> None:
        # a sibling's closed set is that sibling's own install's concern: only this seat's send access is checked
        sib = {"users": {ACCOUNT: "rwx", "mallory": "rwx"}, "default_users": {ACCOUNT: "rwx", "mallory": "rwx"}}
        out = mailbox_reader(FakeCommandRunner(good_scripts(sibling_kw=sib))).observe()
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    def test_mailbox_reader_sibling_unmodelled_entry_is_gap(self) -> None:
        # T-6793 R1b F1: a sibling line the parser cannot model (mask with a qualifier, uppercase perms, a duplicate
        # slot) must not read as attested; the gap is a count only, never the raw line
        for label, extra in SIBLING_UNMODELLED_LINES:
            with self.subTest(label):
                scripts = with_extra_line(good_scripts(), HUB, extra, own="consultant")
                out = mailbox_reader(FakeCommandRunner(scripts)).observe()
                self.assertEqual(out.status, "gap")
                self.assertTrue(
                    any(g.startswith("send to consultant:") and "ACL has 1 unmodelled entries" in g for g in out.gaps),
                    out.gaps,
                )
                self.assertNotIn(extra, " ".join(out.gaps))
                self.assertNotIn(extra, json.dumps(out.to_dict()))

    def test_classify_mailbox_empty_own_paths_is_unobservable(self) -> None:
        got = la.classify_mailbox(
            member_ok=True, members=(ACCOUNT, PEER_ACCOUNT), account=ACCOUNT, owner=OWNER,
            own_paths=(), own_parsed={}, siblings={},
        )
        self.assertEqual(got, ("unobservable", ("no own maildir paths to evaluate",)))

    # --- T-6793 R1c --------------------------------------------------------------------------------

    def test_mailbox_reader_duplicate_owner_header_is_gap(self) -> None:
        # wrong owner first, right owner last: last-wins would read attested
        def fn(text):
            return text.replace(f"# owner: {OWNER}", "# owner: eve", 1).replace("user::rwx", f"# owner: {OWNER}\nuser::rwx", 1)

        for who in ("recovery", "consultant"):
            with self.subTest(who):
                out = mailbox_reader(FakeCommandRunner(edit_facl(good_scripts(), HUB, fn, who=who))).observe()
                self.assertEqual(out.status, "gap")
                self.assertTrue(any("unmodelled" in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_inconsistent_effective_suffix_is_gap(self) -> None:
        def fn(text):
            return text.replace(f"user:{ACCOUNT}:rwx\n", f"user:{ACCOUNT}:rwx\t#effective:---\n", 1)

        for who, needle in (("recovery", "unmodelled entries"), ("consultant", "unmodelled entries")):
            with self.subTest(who):
                scripts = edit_facl(good_scripts(), HUB, fn, who=who)
                self.assertTrue(any("#effective" in r.stdout for r in scripts.values()))
                out = mailbox_reader(FakeCommandRunner(scripts)).observe()
                self.assertEqual(out.status, "gap")
                self.assertTrue(any(needle in g for g in out.gaps), out.gaps)

    def test_mailbox_reader_invalid_flags_value_is_gap(self) -> None:
        # T-6793 R1e: an invalid `# flags:` value is not positively recognised -> unmodelled -> not attested
        def fn(flags):
            return lambda text: text.replace("# group: x\n", f"# group: x\n# flags: {flags}\n")

        out = mailbox_reader(FakeCommandRunner(edit_facl(good_scripts(), HUB, fn("zzz")))).observe()
        self.assertEqual(out.status, "gap")
        self.assertTrue(any("unmodelled" in g for g in out.gaps), out.gaps)
        # a VALID non-sticky value is modelled and attested (sticky: see StickyOwnMaildirTests, T-6836)
        out = mailbox_reader(FakeCommandRunner(edit_facl(good_scripts(), HUB, fn("-s-")))).observe()
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    def test_mailbox_reader_consistent_effective_suffix_is_attested(self) -> None:
        def fn(text):  # rwx entry, rwx mask: a getfacl -e style suffix equal to perms
            return text.replace(f"user:{ACCOUNT}:rwx\n", f"user:{ACCOUNT}:rwx\t#effective:rwx\n", 1)

        out = mailbox_reader(FakeCommandRunner(edit_facl(good_scripts(), HUB, fn))).observe()
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    def test_mailbox_reader_sibling_named_entries_without_mask_is_gap(self) -> None:
        def drop(*prefixes):
            return lambda text: "\n".join(ln for ln in text.split("\n") if not ln.startswith(prefixes))

        def only_named(text):  # keep just the header and the named lines, so there is no mask line of either kind
            keep = ("# file", "# owner", f"user:{ACCOUNT}", f"default:user:{ACCOUNT}")
            return "\n".join(ln for ln in text.split("\n") if ln.startswith(keep))

        cases = {
            "no mask": drop("mask::"),
            "no default mask": drop("default:mask::"),
            "only the named lines": only_named,
        }
        for label, fn in cases.items():
            with self.subTest(label):
                scripts = edit_facl(good_scripts(), HUB, fn, who="consultant")
                out = mailbox_reader(FakeCommandRunner(scripts)).observe()
                self.assertEqual(out.status, "gap")
                self.assertTrue(
                    any(g.startswith("send to consultant:") and "named ACL entries without a mask" in g for g in out.gaps),
                    out.gaps,
                )

    def test_mailbox_reader_sibling_gap_survives_gap_clipping(self) -> None:
        many = tuple(f"m{i}" for i in range(17))
        scripts = edit_facl(
            good_scripts(), HUB, lambda t: "\n".join(ln for ln in t.split("\n") if not ln.startswith("mask::")), who="consultant"
        )
        runner = FakeCommandRunner(scripts)
        out = mailbox_reader(runner, members=(ACCOUNT, PEER_ACCOUNT, *many)).observe()
        self.assertEqual(out.status, "gap")
        self.assertGreater(len(out.gaps), ev._MAX_GAPS)  # the clip is real
        clipped = out.to_dict()["gaps"]
        self.assertTrue(any("named ACL entries without a mask" in g for g in clipped), clipped)

        # an unmodelled sibling line is a count-only gap that must also outrank the own acl_gaps output
        scripts = with_extra_line(good_scripts(), HUB, "mask::R--", own="consultant")
        out = mailbox_reader(FakeCommandRunner(scripts), members=(ACCOUNT, PEER_ACCOUNT, *many)).observe()
        clipped = out.to_dict()["gaps"]
        self.assertTrue(any("unmodelled entries" in g for g in clipped), clipped)

    def test_mailbox_reader_sibling_owner_not_hub_owner_is_gap(self) -> None:
        # T-6793 R1d: the kernel judges the owner by user::, the shared send-side check by the named entry; a
        # sibling the hub owner does not own is not attested, and the gap never echoes the observed owner
        for label, fn, seen in SIBLING_NOT_HUB_OWNER:
            with self.subTest(label):
                scripts = edit_facl(good_scripts(), HUB, fn, who="consultant")
                out = mailbox_reader(FakeCommandRunner(scripts)).observe()
                self.assertEqual(out.status, "gap")
                self.assertTrue(
                    any(g.startswith("send to consultant:") and "owner is not the hub owner" in g for g in out.gaps),
                    out.gaps,
                )
                if seen:
                    self.assertNotIn(seen, " ".join(out.gaps))

    def test_classify_mailbox_sibling_with_no_paths_is_unobservable(self) -> None:
        got = la.classify_mailbox(
            member_ok=True, members=(ACCOUNT, PEER_ACCOUNT), account=ACCOUNT, owner=OWNER,
            own_paths=(f"{HUB}/recovery",), own_parsed={f"{HUB}/recovery": {}}, siblings={"consultant": ((), {})},
        )
        self.assertEqual(got, ("unobservable", ("no paths for sibling consultant",)))

    def test_all_persona_bindings_public_accessor_and_alias(self) -> None:
        from tools import mailbox_onboard as mo

        self.assertTrue(callable(mo.all_persona_bindings))
        self.assertIs(mo._all_persona_bindings, mo.all_persona_bindings)
        tree = ast.parse(Path(la.__file__).read_text(encoding="utf-8"))
        imported = [a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names]
        self.assertIn("all_persona_bindings", imported)
        self.assertNotIn("_all_persona_bindings", imported)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertNotIn("_all_persona_bindings", names)

    def test_mailbox_target_from_context_lists_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "instance.yaml"
            import yaml

            path.write_text(yaml.safe_dump(_t._manifest_dict(second_persona=True)), encoding="utf-8")
            manifest = _pim.Manifest.load(path)
        ctx = type("Ctx", (), {})()
        ctx.manifest, ctx.mailbox_hub, ctx.mailbox_group, ctx.hub_owner = manifest, Path("/mailbox"), GROUP, OWNER
        got = la.mailbox_target_from_context(ctx, "recovery")
        self.assertEqual((got.persona, got.account, got.siblings), ("recovery", ACCOUNT, ("consultant",)))


# --- credential reader -----------------------------------------------------------------------------


class CredentialReaderTests(unittest.TestCase):
    def test_credential_reader_classifies_granted_not_granted_unmapped(self) -> None:
        proxy = FakeProxy(self, good_script())
        reader = cred_reader(proxy.path, ref_map={"A": "cred:svc/one", "B": "cred:svc/two"})
        out = reader.observe(["A", "B", "C"])
        self.assertEqual(out.status, "observed")
        self.assertEqual([(r.ref_id, r.status) for r in out.refs], [("A", "granted"), ("B", "not-granted"), ("C", "unmapped")])

    def test_from_binding_maps_declared_proxy_refs(self) -> None:
        """T-6792: ref_map comes from the manifest's declared proxy_ref; mapped+granted attests, mapped+not-granted
        and unmapped fall back (ORG-107 s4: no live lease at install time is normal, never a refusal)."""
        import tempfile as _tf
        import yaml as _yaml

        raw = _t._manifest_dict()
        base = {"kind": "bearer-token", "provider": "broker", "owner": ACCOUNT, "scope": ["x"],
                "rotation": {"strategy": "s", "revoke": "r"}}
        raw["roles"]["recovery"]["credential_refs"] = [
            dict(base, id="a/granted", proxy_ref="cred:svc/one"),
            dict(base, id="a/held", proxy_ref="cred:svc/two"),
            dict(base, id="a/unmapped"),
        ]
        with _tf.TemporaryDirectory() as d:
            mp = Path(d) / "instance.yaml"
            mp.write_text(_yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            binding = _pim.Manifest.load(mp).binding("recovery")
        proxy = FakeProxy(self, good_script())
        with enabled():
            reader = la.CredentialGrantReader.from_binding(
                SEAT, binding, socket_path=proxy.path, timeout_s=2.0, clock=lambda: NOW,
                uid_lookup=lambda _a: PROXY_UID,
            )
        out = reader.observe(["a/granted", "a/held", "a/unmapped"])
        self.assertEqual(
            [(r.ref_id, r.status) for r in out.refs],
            [("a/granted", "granted"), ("a/held", "not-granted"), ("a/unmapped", "unmapped")],
        )
        verdicts = {
            t: ev.judge_action(f"operator.credential.{t}", t, ev.LiveAttestEvidence(mailbox=None, credential=out),
                               persona="recovery", account=ACCOUNT).verdict
            for t in ("a/granted", "a/held", "a/unmapped")
        }
        self.assertEqual(verdicts, {"a/granted": ev.VERDICT_SATISFIED, "a/held": ev.VERDICT_FALLBACK,
                                    "a/unmapped": ev.VERDICT_FALLBACK})

    def test_from_binding_is_still_dark_by_default(self) -> None:
        binding = _pim.PersonaBinding("r", "recovery", ACCOUNT, "claude")
        with self.assertRaises(la.LiveAttestDisabled):
            la.CredentialGrantReader.from_binding(SEAT, binding)

    def test_credential_reader_expired_grant_is_not_granted(self) -> None:
        proxy = FakeProxy(self, good_script(grants=[grant(expires=PAST)]))
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(out.refs[0].status, "not-granted")

    def test_credential_reader_non_granting_decision_is_not_granted(self) -> None:
        proxy = FakeProxy(self, good_script(grants=[grant(decision="ask")]))
        self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).refs[0].status, "not-granted")

    def test_credential_reader_seat_mismatch(self) -> None:
        proxy = FakeProxy(self, good_script(seat="someone-else"))
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual((out.status, out.refs), ("seat-mismatch", ()))
        self.assertEqual([p for _m, p in proxy.requests], ["/v1/whoami"])  # no grants fetched for a stranger

    def test_credential_reader_expected_proxy_seat_is_explicit(self) -> None:
        proxy = FakeProxy(self, good_script(seat=ACCOUNT))  # the proxy names seats by account here
        self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "seat-mismatch")
        self.assertEqual(cred_reader(proxy.path, expected=ACCOUNT).observe(["fixture/one"]).status, "observed")

    def test_credential_reader_absent_socket_is_unobservable(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            out = cred_reader(os.path.join(td, "absent.sock")).observe(["fixture/one"])
        self.assertEqual(out.status, "unobservable")

    def test_credential_reader_sends_only_two_gets(self) -> None:
        proxy = FakeProxy(self, good_script())
        cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(proxy.requests, [("GET", "/v1/whoami"), ("GET", "/v1/grants")])
        self.assertEqual(set(proxy.hosts), {"credproxy.invalid"})

    def test_credential_reader_evidence_drops_reason_and_request_id(self) -> None:
        proxy = FakeProxy(self, good_script())
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(out.refs[0].status, "granted")
        text = json.dumps(out.to_dict())
        for banned in ("reason", "request_id", CANARY, "r_" + "0" * 32, "grant_id", "uses"):
            self.assertNotIn(banned, text)
        self.assertEqual(
            set(out.refs[0].grants[0].to_dict()), {"cred", "decision", "issued_at", "expires_at"}
        )

    def test_credential_reader_never_touches_credential_store(self) -> None:
        opened: list[str] = []
        proxy = FakeProxy(self, good_script())
        real_open = builtins.open

        def spy(path, *a, **k):
            opened.append(str(path))
            return real_open(path, *a, **k)

        with patch.object(builtins, "open", spy):
            out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(out.status, "observed")
        self.assertEqual([p for p in opened if "cred" in p.lower() or p.startswith("/etc")], [])
        tree = ast.parse(Path(la.__file__).read_text(encoding="utf-8"))
        names = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names += [node.module or ""] + [a.name for a in node.names]
        for name in names:
            self.assertNotIn("credential_broker", name)
            self.assertNotIn("openbao", name.lower())

    def test_credential_reader_bad_json_non_2xx_and_timeout_are_unobservable(self) -> None:
        cases = {
            "bad json": {"/v1/whoami": (200, b"not json")},
            "non-2xx": {"/v1/whoami": (503, {"seat": "recovery"})},
            "empty": {"/v1/whoami": (200, b"")},
        }
        for label, script in cases.items():
            with self.subTest(label):
                proxy = FakeProxy(self, script)
                self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "unobservable")
        silent = FakeProxy(self, {}, silent=True)
        self.assertEqual(cred_reader(silent.path, timeout_s=0.2).observe(["fixture/one"]).status, "unobservable")

    def test_credential_reader_four_digit_status_is_unobservable(self) -> None:
        # T-6793 R1b A2: `HTTP/1.1 2000 X` must not read as 200
        proxy = FakeProxy(self, good_script() | {"/v1/whoami": (2000, {"seat": "recovery", "uid": PROXY_UID})})
        self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "unobservable")

    def test_credential_reader_deeply_nested_body_is_unobservable(self) -> None:
        # T-6793 R1b A3: a hostile deeply nested body raises RecursionError in json.loads; observe() must not raise
        proxy = FakeProxy(self, {"/v1/whoami": (200, b"[" * 100000 + b"]" * 100000)})
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(out.status, "unobservable")

    def test_credential_reader_duplicate_json_keys_are_unobservable(self) -> None:
        # T-6793 R1c F4: json.loads is last-wins; a conflicting repeated key must never be settled silently
        with self.subTest("whoami repeats seat"):
            proxy = FakeProxy(self, good_script() | {"/v1/whoami": (200, b'{"seat":"eve","seat":"recovery","uid":%d}' % PROXY_UID)})
            out = cred_reader(proxy.path).observe(["fixture/one"])
            self.assertEqual((out.status, out.detail), ("unobservable", "body is not json"))
        with self.subTest("a nested grants entry repeats decision"):
            body = json.dumps({"grants": [grant()]}).replace('"decision": "auto"', '"decision": "denied", "decision": "auto"')
            self.assertIn('"denied", "decision"', body)
            proxy = FakeProxy(self, good_script() | {"/v1/grants": (200, body.encode())})
            out = cred_reader(proxy.path).observe(["fixture/one"])
            self.assertEqual((out.status, out.detail), ("unobservable", "body is not json"))
        with self.subTest("a clean body is still observed"):
            proxy = FakeProxy(self, good_script())
            self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "observed")

    def test_credential_reader_oversize_response_is_unobservable(self) -> None:
        big = b'{"seat":"recovery","pad":"' + b"x" * (la.MAX_RESPONSE_BYTES + 10) + b'"}'
        proxy = FakeProxy(self, {"/v1/whoami": (200, big)})
        self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "unobservable")

    def test_credential_reader_malformed_grant_entry_is_unobservable(self) -> None:
        for bad in ({"cred": "cred:svc/one"}, "junk", {**grant(), "expires_at": "tomorrow"}):
            with self.subTest(bad=bad):
                proxy = FakeProxy(self, good_script(grants=[bad]))
                self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "unobservable")

    def test_credential_future_issued_at_is_not_granted(self) -> None:
        future_issue = "2026-11-16T12:30:00.000Z"  # after NOW, while expires_at is also after NOW
        proxy = FakeProxy(self, good_script(grants=[grant(issued=future_issue)]))
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual(out.status, "observed")
        self.assertEqual(out.refs[0].status, "not-granted")
        verdict = ev.judge_action(
            "operator.credential.fixture/one", "fixture/one", ev.LiveAttestEvidence(credential=out),
            persona="recovery", account=ACCOUNT,
        )
        self.assertEqual(verdict.verdict, ev.VERDICT_FALLBACK)

    def test_credential_naive_or_malformed_issued_at_is_unobservable(self) -> None:
        for label, issued in (("naive", "2026-11-16T10:00:00"), ("malformed", "yesterday")):
            with self.subTest(label):
                proxy = FakeProxy(self, good_script(grants=[grant(issued=issued)]))
                self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "unobservable")

    def test_credential_whoami_uid_mismatch_is_seat_mismatch(self) -> None:
        proxy = FakeProxy(self, good_script(whoami={"seat": "recovery", "uid": 9999}))
        out = cred_reader(proxy.path).observe(["fixture/one"])
        self.assertEqual((out.status, out.refs), ("seat-mismatch", ()))
        self.assertEqual(proxy.requests, [("GET", "/v1/whoami")])  # no /v1/grants for a uid that is not the account

    def test_credential_whoami_uid_missing_or_malformed_fails_closed(self) -> None:
        for label, uid in (("missing", ...), ("string", "1234"), ("bool", True), ("float", 1234.0), ("null", None)):
            with self.subTest(label):
                body = {"seat": "recovery"} if uid is ... else {"seat": "recovery", "uid": uid}
                proxy = FakeProxy(self, good_script(whoami=body))
                out = cred_reader(proxy.path).observe(["fixture/one"])
                self.assertEqual((out.status, out.refs, out.detail), ("unobservable", (), "whoami body malformed"))
                self.assertEqual(proxy.requests, [("GET", "/v1/whoami")])

    def test_credential_account_unknown_to_pwd_is_unobservable(self) -> None:
        def unknown(_account):
            raise KeyError("getpwnam(): name not found")

        proxy = FakeProxy(self, good_script())
        out = cred_reader(proxy.path, uid_lookup=unknown).observe(["fixture/one"])
        self.assertEqual((out.status, out.refs), ("unobservable", ()))
        self.assertEqual(proxy.requests, [("GET", "/v1/whoami")])

    def test_credential_reader_default_lookup_is_pwd_getpwnam(self) -> None:
        seen = []

        def fake_getpwnam(name):
            seen.append(name)
            return type("Pw", (), {"pw_uid": PROXY_UID})()

        proxy = FakeProxy(self, good_script())
        reader = cred_reader(proxy.path, uid_lookup=None)
        with patch.object(la.pwd, "getpwnam", fake_getpwnam):
            self.assertEqual(reader.observe(["fixture/one"]).status, "observed")
        self.assertEqual(seen, [ACCOUNT])

    def test_credential_expected_uid_must_be_int(self) -> None:
        for label, uid in (("string", "1234"), ("bool", True), ("none", None), ("float", 1234.0)):
            with self.subTest(label):
                proxy = FakeProxy(self, good_script())
                out = cred_reader(proxy.path, uid_lookup=lambda _a, uid=uid: uid).observe(["fixture/one"])
                self.assertEqual((out.status, out.refs, out.detail), ("unobservable", (), "expected uid malformed"))
                self.assertEqual(proxy.requests, [("GET", "/v1/whoami")])  # no grants fetched
        out = ev.whoami_refusal(
            persona="recovery", account=ACCOUNT, expected_seat="recovery", expected_uid="1234",
            whoami={"seat": "recovery", "uid": 1234},
        )
        self.assertEqual(out.status, "unobservable")
        proxy = FakeProxy(self, good_script())
        self.assertEqual(cred_reader(proxy.path).observe(["fixture/one"]).status, "observed")  # a real int still works

    def test_credential_naive_now_is_unobservable(self) -> None:
        kw = dict(
            persona="recovery", account=ACCOUNT, expected_seat="recovery", expected_uid=PROXY_UID,
            whoami={"seat": "recovery", "uid": PROXY_UID}, grants_doc={"grants": [grant()]},
            ref_map={"fixture/one": "cred:svc/one"}, ref_ids=("fixture/one",),
        )
        out = ev.classify_credentials(now=datetime(2026, 11, 16, 12, 0, 0), **kw)
        self.assertEqual((out.status, out.refs, out.detail), ("unobservable", (), "clock not tz-aware"))
        self.assertEqual(ev.classify_credentials(now=NOW, **kw).status, "observed")
        proxy = FakeProxy(self, good_script())
        reader = cred_reader(proxy.path)
        reader._clock = lambda: datetime(2026, 11, 16, 12, 0, 0)
        self.assertEqual(reader.observe(["fixture/one"]).status, "unobservable")

    def test_credential_grant_seat_key_must_match(self) -> None:
        # the real Grant.public() emits no `seat` (the proxy filters per caller server-side): absent is accepted
        cases = (
            ("absent", None, "observed"),
            ("equal", "recovery", "observed"),
            ("different", "someone-else", "unobservable"),
            ("non-str", 5, "unobservable"),
            ("empty", "", "unobservable"),
        )
        for label, seat, want in cases:
            with self.subTest(label):
                entry = grant() if seat is None else {**grant(), "seat": seat}
                proxy = FakeProxy(self, good_script(grants=[entry]))
                out = cred_reader(proxy.path).observe(["fixture/one"])
                self.assertEqual(out.status, want)
                if want == "unobservable":
                    self.assertEqual(out.refs, ())

    def test_credential_reader_against_real_credential_proxy(self) -> None:
        """BLOCKING 2 (D5/D11): the reader against the REAL CredentialProxy data plane, in-process on a unix
        socket under a short temp dir: injected peer_cred, in-memory fake store, fake clock, no upstream."""
        from tools import _credential_proxy_testkit as tk
        from tools import credential_proxy as cp

        tmp = tempfile.TemporaryDirectory(dir="/tmp")  # short: sun_path is limited to 108 bytes
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for sub in ("state", "notify"):
            (root / sub).mkdir(mode=0o700)
        creds = {tk.API: tk.entry(port=1), tk.KEY: tk.entry(port=1)}
        clock = tk.FakeClock()
        proxy = cp.CredentialProxy(
            cp.load_credentials(tk.write_creds_file(root / "c.json", creds)),
            cp.load_seats(tk.write_seats_file(root / "s.json")),  # uid 5001 is seat alpha
            cp.MemoryStore({tk.API: "fake-value-one", tk.KEY: "fake-value-two"}),
            state_dir=root / "state", audit_path=root / "audit.jsonl", notify_dir=root / "notify",
            clock=clock, peer_cred=lambda conn: (os.getpid(), 5001, 0),
        )
        srv = proxy.serve_data(str(root / "d.sock"))
        self.addCleanup(proxy.close)
        self.addCleanup(srv.shutdown)
        sock = str(root / "d.sock")
        made = tk.uhttp(
            sock, "POST", "/v1/grants", [("Content-Type", "application/json")],
            json.dumps({"cred": tk.API, "reason": "t"}).encode(), host=tk.CONTROL_HOST,
        )
        self.assertEqual(made.status, 201, made.raw[:200])
        clock.advance(1)  # now strictly inside the grant window; the reader's clock reads this same instance
        reader_now = lambda: datetime.fromtimestamp(clock.time(), tz=timezone.utc)  # noqa: E731
        refs = {"fixture/one": tk.API, "fixture/two": tk.KEY}

        def reader(uid):
            with enabled():
                r = la.CredentialGrantReader(
                    SEAT, persona="alpha", account=ACCOUNT, socket_path=sock, ref_map=refs,
                    timeout_s=5.0, clock=reader_now, uid_lookup=lambda _a: uid,
                )
            seen = []
            real_get = r._get_json
            r._get_json = lambda path: (seen.append(path), real_get(path))[1]
            return r, seen

        good, seen = reader(5001)
        out = good.observe(["fixture/one", "fixture/two"])
        self.assertEqual(out.status, "observed", out)
        self.assertEqual(
            [(r.ref_id, r.status) for r in out.refs], [("fixture/one", "granted"), ("fixture/two", "not-granted")]
        )
        self.assertEqual(seen, ["/v1/whoami", "/v1/grants"])
        bad, seen = reader(5002)  # peer uid 5001 != the account's uid: seat-mismatch, no grants fetched
        out = bad.observe(["fixture/one"])
        self.assertEqual((out.status, out.refs), ("seat-mismatch", ()))
        self.assertEqual(seen, ["/v1/whoami"])
        # pins non-blocking (c) to the real proxy: the grants it emits carry no `seat` key
        raw_grants = good._get_json("/v1/grants")["grants"]
        self.assertTrue(raw_grants)
        for entry in raw_grants:
            self.assertNotIn("seat", entry)

    def test_credential_reader_ref_map_validates_grammar(self) -> None:
        for bad in ({"a": "not a ref"}, {"a": "cred:Bad/Case"}, {"": "svc/one"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cred_reader("/nonexistent.sock", ref_map=bad)
        reader = cred_reader("/nonexistent.sock", ref_map={"a": "svc/one"})  # bare form is canonicalised
        self.assertEqual(reader._ref_map, {"a": "cred:svc/one"})
        with enabled(), self.assertRaises(ValueError):
            la.CredentialGrantReader(SEAT, persona="recovery", account=ACCOUNT, timeout_s=0)


# --- installer seam --------------------------------------------------------------------------------


class SeamCase(unittest.TestCase):
    write_manifest = _t.InstallerCase.write_manifest
    plan = _t.InstallerCase.plan
    actor = _t.InstallerCase.actor

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest_path = self.root / "instance.yaml"
        data = _t._manifest_dict(second_persona=True)
        data["roles"]["recovery"]["credential_refs"] = [
            {
                "id": "fixture/one",
                "kind": "deploy-key",
                "provider": "host-file",
                "owner": "agent-recovery",
                "scope": ["repo:read"],
                "rotation": {"strategy": "replace", "revoke": "remove old grant"},
                "location": "/nonexistent/fixture/one",
                "direct_use_justification": "fixture",
            }
        ]
        self.write_manifest(data)
        self.manifest = _pim.Manifest.load(self.manifest_path)
        self.installer = _t.ManifestPinnedInstaller(_t.REPO_ROOT)

    def with_source(self, source):
        self.installer = _t.ManifestPinnedInstaller(_t.REPO_ROOT, live_attest_source=source)
        self.installer._last_manifest = self.manifest  # the trusted manifest apply() pins roots against
        return self.installer

    def actor_without(self, plan, *caps):
        base = self.actor(plan)
        return dataclasses.replace(base, capabilities=base.capabilities - frozenset(caps))

    def apply(self, plan, actor):
        backend = SimulatedHostBackend()
        return self.installer.apply(plan, plan.digest, backend, actor)

    def hub_of(self, plan):
        return next(a.target for a in plan.operator_actions if a.action_id == "operator.mailbox-acl")

    def mailbox_source(self, plan, scripted=None, **kw):
        hub = self.hub_of(plan)
        runner = FakeCommandRunner(good_scripts(hub=hub, **kw) if scripted is None else scripted)
        return la.LiveAttestSource(mailbox=mailbox_reader(runner, hub=hub))

    def mailbox_cap(self, plan):
        return next(a.required_capability for a in plan.operator_actions if a.action_id == "operator.mailbox-acl")


CRED_CAP = "credential.check:fixture/one"


class InstallerSeamTests(SeamCase):
    def test_installer_without_source_is_unchanged(self) -> None:
        plain = _t.ManifestPinnedInstaller(_t.REPO_ROOT)
        explicit = _t.ManifestPinnedInstaller(_t.REPO_ROOT, live_attest_source=None)
        p1 = plain.plan(self.manifest, "recovery", root=self.root / "projection")
        p2 = explicit.plan(self.manifest, "recovery", root=self.root / "projection")
        self.assertEqual(p1.digest, p2.digest)
        self.installer = explicit
        cap = self.mailbox_cap(p2)
        result = self.apply(p2, self.actor_without(p2, cap))
        self.assertEqual(result.status, "refused")
        self.assertEqual(
            result.errors,
            (f"operator.mailbox-acl: operator action is incomplete or actor lacks capability {cap!r}",),
        )
        ok = self.apply(p2, self.actor(p2))
        self.assertIn(ok.status, ("applied", "noop"))
        self.assertNotIn("live_attest", ok.receipt.to_dict())
        self.assertEqual(explicit.live_attest_resolution(p2), _pim.LiveAttestResolution((), None))

    def test_attest_does_not_change_plan_digest(self) -> None:
        plan = self.plan()
        configured = self.with_source(self.mailbox_source(plan))
        self.assertEqual(configured.plan(self.manifest, "recovery", root=self.root / "projection").digest, plan.digest)

    def test_installer_attested_mailbox_acl_satisfies_without_capability(self) -> None:
        plan = self.plan()
        cap = self.mailbox_cap(plan)
        actor = self.actor_without(plan, cap)
        context = _pim._context_with_roots(_pim.EXECUTION_CONTEXT_ALL_IN_ONE, plan)

        def preflight_actions_only():
            # empty scopes: no operation is in scope, so ONLY the operator-action gate is exercised
            self.installer._preflight_apply(
                plan, plan.digest, SimulatedHostBackend(), actor,
                context=context, scopes=frozenset(), manifest=self.manifest,
            )

        with self.assertRaises(_pim.PlanRefused) as control:  # no source: the held-capability check refuses
            preflight_actions_only()
        self.assertIn("operator.mailbox-acl", str(control.exception))
        self.with_source(self.mailbox_source(plan))
        preflight_actions_only()  # attested ground truth replaces the capability: no refusal
        # The same capability is ALSO an operation-level privilege gate (connective.mailbox-probe), which
        # live attest deliberately does not touch: apply() gets past the action gate and stops there.
        result = self.apply(plan, actor)
        self.assertEqual(result.status, "refused")
        self.assertNotIn("operator.mailbox-acl", result.errors[0])
        self.assertIn("connective.mailbox-probe", result.errors[0])
        outcomes = [o for o in self.installer.live_attest_for(plan) if o["action_id"] == "operator.mailbox-acl"]
        self.assertEqual([(o["status"], o["verdict"]) for o in outcomes], [("attested", "satisfied")])

    def test_installer_mailbox_gap_refuses_even_with_capability(self) -> None:
        plan = self.plan()
        own = {"default_users": {ACCOUNT: "rwx"}}
        self.with_source(self.mailbox_source(plan, own_kw=own))
        result = self.apply(plan, self.actor(plan))  # every capability held
        self.assertEqual(result.status, "refused")
        self.assertIn("operator.mailbox-acl", result.errors[0])

    def test_attest_refusal_records_failed_receipt_no_mutation(self) -> None:
        plan = self.plan()
        self.with_source(self.mailbox_source(plan, own_kw={"mask": "r-x"}))
        result = self.apply(plan, self.actor(plan))
        self.assertEqual(result.status, "refused")
        self.assertEqual(result.receipt.phase, "failed")
        self.assertEqual(result.receipt.mutations, ())
        self.assertEqual(
            [(o["action_id"], o["verdict"]) for o in result.receipt.live_attest], [("operator.mailbox-acl", "refused")]
        )

    def test_installer_credential_granted_satisfies_without_capability(self) -> None:
        plan = self.plan()
        proxy = FakeProxy(self, good_script())
        self.with_source(la.LiveAttestSource(credential=cred_reader(proxy.path)))
        result = self.apply(plan, self.actor_without(plan, CRED_CAP))
        self.assertIn(result.status, ("applied", "noop"), result.errors)
        self.assertEqual(proxy.requests, [("GET", "/v1/whoami"), ("GET", "/v1/grants")])
        self.assertEqual(
            [(o["status"], o["verdict"]) for o in result.receipt.live_attest], [("granted", "satisfied")]
        )

    def test_installer_credential_not_granted_falls_back_to_capability(self) -> None:
        plan = self.plan()
        for label, grants, ref_map in (
            ("not-granted", [], None),
            ("unmapped", [grant()], {}),
        ):
            with self.subTest(label):
                proxy = FakeProxy(self, good_script(grants=grants))
                self.with_source(la.LiveAttestSource(credential=cred_reader(proxy.path, ref_map=ref_map)))
                ok = self.apply(plan, self.actor(plan))
                self.assertIn(ok.status, ("applied", "noop"), ok.errors)
                self.assertEqual(ok.receipt.live_attest[0]["verdict"], "capability-fallback")
                refused = self.apply(plan, self.actor_without(plan, CRED_CAP))
                self.assertEqual(refused.status, "refused")
                self.assertIn("operator.credential.fixture/one", refused.errors[0])

    def test_installer_unobservable_or_seat_mismatch_refuses(self) -> None:
        plan = self.plan()
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            absent = os.path.join(td, "absent.sock")
            mismatch = FakeProxy(self, good_script(seat="stranger"))
            for label, path in (("unobservable", absent), ("seat-mismatch", mismatch.path)):
                with self.subTest(label):
                    self.with_source(la.LiveAttestSource(credential=cred_reader(path)))
                    result = self.apply(plan, self.actor(plan))  # every capability held
                    self.assertEqual(result.status, "refused")
                    self.assertIn(label, result.errors[0])
                    self.assertIn("operator.credential.fixture/one", result.errors[0])

    def test_installer_evidence_leakage_scan_refuses(self) -> None:
        plan = self.plan()
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0"

        def source(_plan):
            return ev.LiveAttestEvidence(
                mailbox=ev.MailboxAclEvidence("recovery", ACCOUNT, self.hub_of(plan), "attested", (), secret)
            )

        self.with_source(source)
        result = self.apply(plan, self.actor(plan))
        self.assertEqual(result.status, "refused")
        self.assertNotIn(secret, " ".join(result.errors))
        self.assertIn("leakage scan", result.errors[0])
        self.assertNotIn(secret, json.dumps(result.receipt.to_dict()))

    def test_installer_source_raising_refuses_value_free(self) -> None:
        plan = self.plan()
        secret = "ghp_" + "zZ9y8X7w6V5u4T3s2R1q"

        def source(_plan):
            raise RuntimeError(secret)

        self.with_source(source)
        result = self.apply(plan, self.actor(plan))
        self.assertEqual(result.status, "refused")
        self.assertEqual(result.errors, ("live attest source: unreadable",))
        self.assertNotIn(secret, json.dumps(result.receipt.to_dict()))

    def test_installer_evidence_for_another_persona_or_hub_refuses(self) -> None:
        plan = self.plan()
        for label, kw in (
            ("persona", {"persona": "consultant", "hub": self.hub_of(plan)}),
            ("hub", {"persona": "recovery", "hub": "/elsewhere"}),
        ):
            with self.subTest(label):
                account = PEER_ACCOUNT if kw["persona"] == "consultant" else ACCOUNT
                evidence = ev.LiveAttestEvidence(
                    mailbox=ev.MailboxAclEvidence(kw["persona"], account, kw["hub"], "attested")
                )
                self.with_source(lambda _p, e=evidence: e)
                result = self.apply(plan, self.actor(plan))
                self.assertEqual(result.status, "refused")
                self.assertIn("operator.mailbox-acl", result.errors[0])

    def test_non_attest_actions_unchanged(self) -> None:
        plan = self.plan()
        self.with_source(self.mailbox_source(plan))
        for action_id in ("operator.host-identity", "operator.user-systemd"):
            cap = next(a.required_capability for a in plan.operator_actions if a.action_id == action_id)
            with self.subTest(action_id):
                result = self.apply(plan, self.actor_without(plan, cap))
                self.assertEqual(result.status, "refused")
                self.assertIn(action_id, result.errors[0])

    def test_receipt_records_live_attest_outcomes_and_old_receipt_loads(self) -> None:
        plan = self.plan()
        self.with_source(self.mailbox_source(plan))
        receipt = self.apply(plan, self.actor(plan)).receipt
        data = receipt.to_dict()
        self.assertEqual([o["action_id"] for o in data["live_attest"]], ["operator.mailbox-acl"])
        self.assertEqual(set(data["live_attest"][0]), {"action_id", "source", "status", "verdict", "detail"})
        self.assertEqual(ApplyReceipt.from_dict(json.loads(json.dumps(data))).live_attest, receipt.live_attest)
        old = {k: v for k, v in data.items() if k != "live_attest"}
        self.assertEqual(ApplyReceipt.from_dict(old).live_attest, ())
        self.assertNotIn("live_attest", ApplyReceipt.from_dict(old).to_dict())

    def test_installer_mailbox_extra_acl_entry_refuses_even_with_capability(self) -> None:
        both = {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx", "mallory": "rwx"}
        same = {ACCOUNT: "rwx", PEER_ACCOUNT: "rwx"}
        for label, own in (("access", {"users": both, "default_users": same}), ("default", {"users": same, "default_users": both})):
            with self.subTest(label):
                plan = self.plan()
                self.with_source(self.mailbox_source(plan, own_kw=own))
                result = self.apply(plan, self.actor(plan))  # every capability held
                self.assertEqual(result.status, "refused")
                self.assertIn("operator.mailbox-acl", result.errors[0])
                (outcome,) = result.receipt.live_attest
                self.assertEqual((outcome["status"], outcome["verdict"]), ("gap", "refused"))

    def test_installer_mailbox_named_group_refuses_even_with_capability(self) -> None:
        for label, extra in UNMODELLED_OWN_LINES:
            with self.subTest(label):
                plan = self.plan()
                hub = self.hub_of(plan)
                scripts = with_extra_line(good_scripts(hub=hub), hub, extra)
                self.with_source(self.mailbox_source(plan, scripted=scripts))
                result = self.apply(plan, self.actor(plan))  # every capability held
                self.assertEqual(result.status, "refused")
                self.assertIn("operator.mailbox-acl", result.errors[0])
                (outcome,) = result.receipt.live_attest
                self.assertEqual((outcome["status"], outcome["verdict"]), ("gap", "refused"))

    def test_installer_mailbox_sibling_unmodelled_entry_refuses_even_with_capability(self) -> None:
        for label, extra in SIBLING_UNMODELLED_LINES:
            with self.subTest(label):
                plan = self.plan()
                hub = self.hub_of(plan)
                scripts = with_extra_line(good_scripts(hub=hub), hub, extra, own="consultant")
                self.with_source(self.mailbox_source(plan, scripted=scripts))
                result = self.apply(plan, self.actor(plan))  # every capability held
                self.assertEqual(result.status, "refused")
                self.assertIn("operator.mailbox-acl", result.errors[0])
                (outcome,) = result.receipt.live_attest
                self.assertEqual((outcome["status"], outcome["verdict"]), ("gap", "refused"))

    def test_installer_mailbox_sibling_missing_mask_refuses_even_with_capability(self) -> None:
        plan = self.plan()
        hub = self.hub_of(plan)
        scripts = edit_facl(
            good_scripts(hub=hub), hub,
            lambda t: "\n".join(ln for ln in t.split("\n") if not ln.startswith("mask::")), who="consultant",
        )
        self.with_source(self.mailbox_source(plan, scripted=scripts))
        result = self.apply(plan, self.actor(plan))  # every capability held
        self.assertEqual(result.status, "refused")
        self.assertIn("operator.mailbox-acl", result.errors[0])
        (outcome,) = result.receipt.live_attest
        self.assertEqual((outcome["status"], outcome["verdict"]), ("gap", "refused"))

    def test_installer_mailbox_sibling_owner_not_hub_owner_refuses_even_with_capability(self) -> None:
        for label, fn, _seen in SIBLING_NOT_HUB_OWNER:
            with self.subTest(label):
                plan = self.plan()
                hub = self.hub_of(plan)
                scripts = edit_facl(good_scripts(hub=hub), hub, fn, who="consultant")
                self.with_source(self.mailbox_source(plan, scripted=scripts))
                result = self.apply(plan, self.actor(plan))  # every capability held
                self.assertEqual(result.status, "refused")
                self.assertIn("operator.mailbox-acl", result.errors[0])
                (outcome,) = result.receipt.live_attest
                self.assertEqual((outcome["status"], outcome["verdict"]), ("gap", "refused"))

    def test_installer_credential_future_issued_falls_back_to_capability(self) -> None:
        plan = self.plan()
        proxy = FakeProxy(self, good_script(grants=[grant(issued="2026-11-16T12:30:00.000Z")]))
        self.with_source(la.LiveAttestSource(credential=cred_reader(proxy.path)))
        ok = self.apply(plan, self.actor(plan))
        self.assertIn(ok.status, ("applied", "noop"), ok.errors)
        self.assertEqual(ok.receipt.live_attest[0]["verdict"], "capability-fallback")
        refused = self.apply(plan, self.actor_without(plan, CRED_CAP))
        self.assertEqual(refused.status, "refused")
        self.assertIn("operator.credential.fixture/one", refused.errors[0])

    def test_reused_installer_refusal_receipt_carries_only_its_own_attest_outcomes(self) -> None:
        from tools import test_persona_installer_credential_gate as gate

        plan = self.plan()
        report: list[bytes | None] = [None]
        installer = _t.ManifestPinnedInstaller(
            _t.REPO_ROOT,
            credential_report_source=lambda: report[0],
            live_attest_source=self.mailbox_source(plan),
            clock=lambda: gate.NOW,
        )
        installer._last_manifest = self.manifest
        self.installer = installer
        first = self.apply(plan, self.actor(plan))
        self.assertTrue(first.receipt.live_attest, first.errors)  # apply 1 recorded its own mailbox outcome
        report[0] = gate.raw(gate.report_doc())  # a report now appears that the plan was never bound to
        second = self.apply(plan, self.actor(plan))
        self.assertEqual(second.status, "refused")
        self.assertIn("credential", second.errors[0])
        self.assertEqual(second.receipt.phase, "failed")
        self.assertEqual(second.receipt.live_attest, ())  # nothing observed in THIS apply: no stale outcomes


class ProductionIsolationTests(unittest.TestCase):
    def test_no_production_module_imports_live_attest(self) -> None:
        name = "persona_installer_live_attest"
        own = Path(la.__file__).resolve()
        offenders = []
        for path in sorted((REPO / "tools").rglob("*.py")):
            parts = path.relative_to(REPO).parts
            if "__pycache__" in parts or "tests" in parts or path.name.startswith("test_") or path.resolve() == own:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                hit = False
                if isinstance(node, ast.Import):
                    hit = any(a.name.split(".")[-1] == name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    hit = (node.module or "").split(".")[-1] == name or any(a.name == name for a in node.names)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    hit = node.value in (name, f"tools.{name}")  # an importlib/string loader
                if hit:
                    offenders.append(str(path.relative_to(REPO)))
        self.assertEqual(offenders, [])


def _flag_block(text, path, flags, owner=OWNER):
    """Insert a `# flags:` header into the one getfacl block for `path` (real `getfacl -p` shape)."""
    head = f"# file: {path}\n# owner: {owner}\n# group: x\n"
    assert head in text, path
    return text.replace(head, head + f"# flags: {flags}\n")


class StickyOwnMaildirTests(unittest.TestCase):
    """T-6836: a sticky bit on the seat's OWN new/ makes the claim rename EPERM (silent non-delivery); the attest must not read attested."""

    def observe(self, own_flags=None, sibling_flags=None):
        scripts = good_scripts()
        for who, flags in (("recovery", own_flags or {}), ("consultant", sibling_flags or {})):
            for sub, fl in flags.items():
                edit_facl(scripts, HUB, lambda t, sub=sub, fl=fl, who=who: _flag_block(t, f"{HUB}/{who}{sub}", fl), who)
        with enabled():
            return mailbox_reader(FakeCommandRunner(scripts)).observe()

    def test_sticky_on_own_new_is_a_gap_with_claim_message(self) -> None:
        out = self.observe(own_flags={"/new": "--t"})
        self.assertEqual(out.status, "gap")
        self.assertIn(f"{HUB}/recovery/new: sticky bit set on own new/ (claim rename refused; mail silently not delivered)", out.gaps)
        self.assertTrue(out.gaps[0].startswith(f"{HUB}/recovery/new:"), out.gaps)  # front block, ahead of any clip

    def test_sticky_on_own_tmp_or_root_does_not_block_the_claim(self) -> None:
        # only new/ is the claim's rename source dir; the shared acl_is_exact does not read sticky (germinate parity)
        out = self.observe(own_flags={"": "--t", "/tmp": "--t"})
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    def test_sticky_with_seat_account_as_owner_is_not_a_sticky_gap(self) -> None:
        paths = tuple(f"{HUB}/recovery{sub}" for sub in ("", "/new", "/tmp"))
        text = "\n".join(_flag_block(facl(p, owner=ACCOUNT), p, "--t", owner=ACCOUNT) for p in paths)
        kw = dict(member_ok=True, members=(ACCOUNT, PEER_ACCOUNT), own_paths=paths,
                  own_parsed=la.parse_getfacl(text), own_sticky=la.sticky_paths(text), siblings={"consultant": ((f"{HUB}/consultant",), la.parse_getfacl(facl(f"{HUB}/consultant")))})
        _status, gaps = la.classify_mailbox(account=ACCOUNT, owner=ACCOUNT, **kw)
        self.assertFalse(any("sticky" in g for g in gaps), gaps)
        _status, gaps = la.classify_mailbox(account=ACCOUNT, owner=OWNER, **kw)  # control: a non-owner seat is blocked
        self.assertTrue(any("sticky bit set on own new/" in g for g in gaps), gaps)

    def test_sticky_on_a_sibling_maildir_is_not_a_gap(self) -> None:
        out = self.observe(sibling_flags={"": "--t", "/new": "--t", "/tmp": "--t"})
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    def test_setgid_without_sticky_is_unchanged(self) -> None:
        out = self.observe(own_flags={"": "-s-", "/new": "-s-", "/tmp": "-s-"})
        self.assertEqual((out.status, out.gaps), ("attested", ()))

    @unittest.skipUnless(shutil.which("getfacl"), "getfacl not installed")
    def test_real_getfacl_sticky_dir_parses_sticky(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            plain, sticky = Path(d, "plain"), Path(d, "sticky")
            for p, mode in ((plain, 0o2770), (sticky, 0o3770)):
                p.mkdir()
                os.chmod(p, mode)
            out = subprocess.run([shutil.which("getfacl"), "-p", str(plain), str(sticky)],
                                 capture_output=True, text=True, check=True).stdout
        parsed = la.parse_getfacl(out)
        self.assertEqual(la.sticky_paths(out), frozenset({str(sticky)}))
        self.assertFalse(any("sticky" in e for e in parsed.values()))  # the shared parser is unchanged
        self.assertFalse(parsed[str(sticky)].get("unmodelled"))

    def test_sticky_paths_reads_flags_per_file_header(self) -> None:
        def text(*pairs):
            return "".join(f"# file: {p}\n# owner: o\n# group: g\n# flags: {f}\nuser::rwx\n\n" for p, f in pairs)

        got = la.sticky_paths(text(("/a", "-s-"), ("/b", "--t"), ("/c", "-st"), ("/d", "---"), ("/e", "xyz")))
        self.assertEqual(got, frozenset({"/b", "/c"}))
        self.assertEqual(la.sticky_paths("# flags: --t\n"), frozenset())  # no header: nothing to attribute


if __name__ == "__main__":
    unittest.main()
