#!/usr/bin/env python3
"""Security contract for tools/credential_templates.py (ORG-107 B3, T-6403).

Written BEFORE the runner, by a different hand. Adversary: a steered agent or a compromised seat
account (ORG-105). Every test states what the runner must NOT do. Real git, real ssh, a real
non-root sshd on loopback (tools/_credential_templates_testkit.py). Identity is swapped only at
construction (peer_cred), never through the wire. The suite is red until the runner exists: the
import below fails first, which is the structural red.

Design: notes/2026-11-10-org-107-b3-templates-design.md (scratchpad copy; authoritative).
Interface resolutions the runner implementer MUST honour (each is also a DECISION in the report):

 R1  Remote host is `localhost` (a lowercase DNS name; sshd listens on 127.0.0.1:<port>). The runner
     writes known_hosts from `host_keys` as OpenSSH formats a non-22 port: `[localhost]:<port> <key>`.
 R2  Wire shapes: POST /v1/runs {"template": id, "params": {...}}; `bundle` is a base64 string. A fetch
     result is {"run_id","template","status":"ok","refs":{"refs/heads/<b>": sha},"bundle_b64"}; a push
     result's refs are {"refs/heads/<branch>": new}; ls-remote's refs are filtered to allowed_refs.
     GET /v1/templates returns a list or {"templates": [...]} of items with id, kind, remote,
     allowed_refs, cell ("auto"|"ask"), and only the templates the caller is eligible for.
 R3  Clock: the runner supervises a live run by polling the INJECTED clock at <= 0.5 s real intervals
     for lease death, and run_timeout uses the injected clock's monotonic(). Lease-expiry tests use
     FakeClock.advance; run_timeout tests use a real clock. `ssh-add -t N` derives from the injected
     clock (lease remaining), capped by the template's timeout_s.
 R4  Children are observed through `runner_bins=dict(git=, ssh=, ssh_agent=, ssh_add=)` shims that log
     argv+env then exec the real binary (they never read stdin). GIT_SSH_COMMAND hardcodes /usr/bin/ssh
     so ssh itself is not shimmed; its options are read from the recorded GIT_SSH_COMMAND.
 R5  Lease death mid-run is 403 lease_revoked / lease_expired (B2 status table). Audit: run_finished.status
     is the HTTP status int returned, run_finished.error is the code (None on success); run_denied.error is
     the refusal code.
 R6  Parameter refusals are 400 bad_param (name only); a well-formed branch outside allowed_refs is 403
     ref_denied; creating a missing branch without allow_create is ref_denied or bad_param; an oversized
     bundle is bad_param, bundle_invalid or body_too_large (any refusal before the remote is touched).
 R7  Template id that is not in templates.json -> 403 unknown_template (a malformed id may also be
     bad_param); a known template for an ineligible seat -> 403 not_eligible (checked before the grant).
 R8  After a mid-run kill the audit must not lie: if the remote ref advanced, run_finished.pushed is set.
 R9  The runner runs an explicit `git fsck --strict` (or `index-pack --strict`) on every imported bundle
     before any push (HO ruling: `transfer.fsckObjects` alone is insufficient; `git fetch <bundle>` does
     NOT fsck in git 2.43): a malformed commit in a bundle is bundle_invalid and is never pushed or
     served to another seat.
 R13 Objects from a push run that did not land never stay in the mirror, so no other seat can name them as
     a bundle prerequisite and have the runner publish them (cross-seat republish, review S1). Q1: if a
     lease dies after a push has launched, run_finished.pushed over-reports ({"old","new"}) with
     pushed_confirmed False; a normal completion is exact (pushed_confirmed True); the credential is
     never used to confirm.
 R10 The mirror lives at state_dir/mirrors/<remote-id>.git; run dirs at state_dir/runs/<run_id>.
 R11 Admin `POST /v1/revoke-credential {"cred": <ssh cred>}` revokes EVERY template grant backed by that
     credential and kills their live runs (callers get lease_revoked). The admin plane stays reduce-only:
     it has no grant or approve verb for templates. (HO ruling.)
 R12 `CredentialProxy(..., templates=None)` disables B3: GET /v1/templates and POST /v1/runs answer 404
     `templates_disabled`; every B2 behaviour is otherwise unchanged. (HO ruling.)
"""
import base64
import fcntl
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import credential_proxy as cp  # noqa: E402
from tools import credential_template_runner as ctr  # noqa: E402
from tools import credential_templates as ct  # noqa: E402  (does not exist yet: the structural red)
from tools import _credential_proxy_testkit as pk  # noqa: E402
from tools import _credential_templates_testkit as kit  # noqa: E402
from tools._credential_templates_testkit import (  # noqa: E402
    FETCH, LS, PUSH, PUSH_NEW, PUSH_PUB, REMOTE_ID, SSH_CRED, TemplateTestCase,
)

H = 3600
STATUS = dict(cp.STATUS)
STATUS.update({"template_only": 403, "unknown_template": 403, "bad_param": 400, "ref_denied": 403,
               "bundle_invalid": 400, "bundle_prereq_missing": 409, "non_fast_forward": 409,
               "run_busy": 429, "run_timeout": 504, "run_failed": 502, "output_too_large": 502})
SHA = "a" * 40
CONTROL = pk.CONTROL_HOST
HOSTILE_NAMES = ("GIT_SSH", "GIT_TRACE", "GIT_TRACE_PACKET", "GIT_TRACE_SETUP", "GIT_TRACE2", "GIT_TRACE_CURL",
                 "GIT_CURL_VERBOSE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0",
                 "GIT_CONFIG_VALUE_0", "LD_PRELOAD", "GIT_DIR", "GIT_PROXY_COMMAND", "GIT_ASKPASS", "SSH_ASKPASS")
ENV_ALLOWED = {"PATH", "HOME", "LC_ALL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT",
               "GIT_ALLOW_PROTOCOL", "GIT_SSH_COMMAND", "LC_CTYPE", "GIT_EXEC_PATH"}
HARDENING = {"core.hooksPath=/dev/null", "core.fsmonitor=false", "protocol.ext.allow=never",
             "transfer.fsckObjects=true", "fetch.fsckObjects=true", "credential.helper=", "core.askPass="}
BAD_FLAGS = ("--force", "-f", "--delete", "-d", "--mirror", "--all", "--prune", "--tags", "--force-with-lease")


def code(resp):
    try:
        return resp.json().get("error")
    except ValueError:
        return None


def items(resp):
    j = resp.json()
    return j if isinstance(j, list) else j["templates"]


def subcmd(argv):
    """The git subcommand of an argv (skipping -c k=v, --git-dir=..., -C dir)."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-c", "-C"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a
    return None


def c_values(argv):
    return {argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-c"}


def flatten(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from flatten(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from flatten(v)
    else:
        yield o


class RealClock:
    def time(self):
        return time.time()

    def monotonic(self):
        return time.monotonic()


class Base(TemplateTestCase):
    """Shared sshd per class. Per test: a fresh seeded bare repo, rig and (optionally) git shims."""
    _cn = 0
    BRANCHES = {"main": 2, "agent/x": 1, "release/1": 1}

    def rig(self, *templates, who="alpha", ttl_s=H, shims=None, branches=None, **kw):
        if shims:
            d = kit.new_root("cpts")
            self.addCleanup(kit.rmtree, d)
            kw["runner_bins"], self.shims = kit.make_shims(d, shims)
        rig = self.make_trig(branches=branches or self.BRANCHES, **kw)
        self.refs0 = kit.remote_refs(self.bare)
        for t in templates:
            rig.grant_template_ok(who, t, ttl_s)
        return rig

    def new_clone(self):
        Base._cn += 1
        return self.clone(f"seat{Base._cn}")

    def make_push(self, branch="main", *, old=True, clone=None):
        clone = clone or self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone)
        bundle = kit.make_bundle(clone, "HEAD", exclude=[base])
        p = {"branch": branch, "new": new, "bundle": kit.b64(bundle)}
        tip = kit.remote_refs(self.bare).get(f"refs/heads/{branch}")
        if old and tip:
            p["old"] = tip
        return p, new, clone, bundle

    def advance_remote(self):
        c = self.new_clone()
        sha = kit.commit(c)
        kit.git("push", "-q", str(self.bare), "HEAD:refs/heads/main", cwd=c)
        return sha

    def sentinel(self):
        return self.tmp / "sentinel_created"

    def assertRefused(self, resp, expect, label=""):
        codes = {expect} if isinstance(expect, str) else set(expect)
        self.assertIn(code(resp), codes, (label, resp.raw[:300]))
        self.assertIn(resp.status, {STATUS[c] for c in codes}, (label, resp.raw[:300]))

    def assertNoSideEffect(self, label=""):
        self.assertFalse(self.sentinel().exists(), label)
        self.assertEqual(kit.remote_refs(self.bare), self.refs0, label)
        self.assertEqual(self.remote.recv_entries(), [], label)

    def assertNoEcho(self, resp, submitted, label=""):
        text = resp.text()
        for s in submitted:
            if isinstance(s, str) and len(s) >= 3:
                self.assertNotIn(s, text, label)
                self.assertNotIn(json.dumps(s)[1:-1], text, label)
        self.assertNotIn(str(self.sentinel()), text, label)

    def assertNoLeak(self, rig, label=""):
        blobs = rig.scan_blobs(getattr(self, "shims", None))
        blobs["remote-recv"] = json.dumps(self.remote.recv_entries())
        blobs["sshd-log"] = self.remote.sshd_log()
        self.assertEqual(kit.hits_in(blobs, self.patterns), [], label)

    def git_calls(self):
        return self.shims["git"].calls()

    def assertNoPush(self, label=""):
        """Nothing reached a git-receive-pack on the remote (read-only contact is allowed)."""
        self.assertEqual([e["cmd"] for e in self.remote.recv_entries() if "receive-pack" in (e["cmd"] or "")], [], label)

    def grant_ids(self, rig, who="alpha"):
        j = rig.ctl(who, "GET", "/v1/grants").json()
        return [g["grant_id"] for g in (j if isinstance(j, list) else j["grants"])]

    def revoke_all(self, rig, who="alpha"):
        for g in self.grant_ids(rig, who):
            rig.admin("DELETE", f"/v1/grants/{g}")


# ============================================================== 1. parameter injection

class ParameterInjectionTests(Base):
    SHELL = ["main;touch @S@", "main$(touch @S@)", "main`touch @S@`", "main|touch @S@", "main&touch @S@",
             "main&&touch @S@", "main\ntouch @S@", "main\rtouch @S@", "main\x00touch", "main touch @S@",
             "main'touch @S@'", 'main"touch @S@"', "main>@S@", "main<@S@", "$(touch @S@)", "${IFS}@S@",
             "main#x", "main!x", "ma*in", "main?", "main[", "main\ttab", "maén", "main\u202etxt", "main%0a",
             "main\\x", "main:x", "main^x", "main~1", "main ", " main", "agent/\u0000", "mai\x7fn"]
    OPTIONS = ["--upload-pack=touch @S@", "--receive-pack=touch @S@", "-oProxyCommand=touch @S@",
               "-c core.sshCommand=touch @S@", "-x", "--", "-", "--exec=@S@", "--end-of-options",
               "-ouser=root", "--output=@S@", "-oProxyCommand=@S@", "agent/--upload-pack=@S@", "agent/-x",
               "-main", "--force", "-f", "--delete", "--mirror", "--all"]
    TRAVERSAL = ["../x", "refs/../main", "..", "agent/../main", "agent/..", "a//b", "agent//x", "main/", "/main",
                 "main.", "agent/x.", "x.lock", "agent/x.lock", "agent/.hidden", ".hidden", "a@{1}", "main@{u}",
                 "@{-1}", "agent/x/..", "refs/heads/../../x", "agent\\x", "", "x" * 201, "agent/" + "x" * 195]

    def setUp(self):
        super().setUp()
        self.r = self.rig(LS, FETCH, PUSH, PUSH_NEW)
        self.good, _, _, _ = self.make_push()

    def push_with(self, **over):
        p = dict(self.good)
        p.update(over)
        return self.r.run("alpha", PUSH, p)

    def fetch_with(self, branches=("main",), haves=()):
        return self.r.run("alpha", FETCH, {"branches": list(branches), "haves": list(haves)})

    def _loop(self, values, expect, *, push=True, fetch=True):
        for raw in values:
            v = raw.replace("@S@", str(self.sentinel()))
            if push:
                r = self.push_with(branch=v)
                self.assertRefused(r, expect, ("push", v))
                self.assertNoEcho(r, [v], ("push", v))
            if fetch:
                r = self.fetch_with(branches=[v])
                self.assertRefused(r, expect, ("fetch", v))
                self.assertNoEcho(r, [v], ("fetch", v))
            self.assertNoSideEffect(repr(v))

    def test_branch_shell_metacharacters_refused_with_no_side_effect(self):
        self._loop(self.SHELL, "bad_param")

    def test_branch_option_injection_refused_with_no_side_effect(self):
        self._loop(self.OPTIONS, "bad_param")

    def test_branch_traversal_and_ref_syntax_refused_with_no_side_effect(self):
        self._loop(self.TRAVERSAL, "bad_param")

    def test_well_formed_branch_outside_allowed_refs_is_ref_denied(self):
        # `*` matches exactly one segment: agent/x/y and agent are outside ["main", "agent/*"]
        self._loop(["release/1", "master", "agent", "agent/x/y", "Main", "main/x", "agentx/y", "feature",
                    "HEAD", "refs/heads/main", "refs-heads", "main2", "agent/a/b/c"], "ref_denied")

    def test_allowed_refs_inside_pattern_are_not_refused_as_ref_denied(self):
        r = self.fetch_with(branches=["agent/x"])
        self.assertEqual(r.status, 200, r.raw[:300])

    def test_wrong_json_types_refused(self):
        for k, vals in {"branch": [1, 1.5, True, None, ["main"], {"a": 1}, ""],
                        "new": [1, True, None, [SHA], {"a": 1}, ""],
                        "old": [1, True, [SHA], {"a": 1}, ""],
                        "bundle": [5, True, None, ["x"], {}, ""]}.items():
            for v in vals:
                r = self.push_with(**{k: v})
                self.assertRefused(r, ("bad_param", "bundle_invalid") if k == "bundle" else "bad_param", (k, v))
        for v in ("main", 5, None, {"a": "main"}, [["main"]], [1], [None], [{}], [], ["main", 5]):
            self.assertRefused(self.r.run("alpha", FETCH, {"branches": v, "haves": []}), "bad_param", ("branches", v))
        for v in ("a" * 40, 5, None, {}, [[SHA]], [5], [None]):
            self.assertRefused(self.r.run("alpha", FETCH, {"branches": ["main"], "haves": v}), "bad_param", ("haves", v))
        self.assertNoSideEffect()

    def test_unknown_and_missing_params_refused_naming_only_the_parameter(self):
        for extra in ("force", "env", "config", "remote", "url", "refspec", "args", "cmd", "GIT_SSH_COMMAND",
                      "delete", "mirror", "ssh_options", "c", "options", "identity", "key", "seat", "uid"):
            r = self.push_with(**{extra: "touch " + str(self.sentinel())})
            self.assertRefused(r, "bad_param", extra)
            self.assertNoEcho(r, ["touch"], extra)
        for missing in ("branch", "new", "bundle"):
            p = {k: v for k, v in self.good.items() if k != missing}
            self.assertRefused(self.r.run("alpha", PUSH, p), "bad_param", missing)
        self.assertRefused(self.r.run("alpha", LS, {"branch": "main"}), "bad_param")
        self.assertRefused(self.r.run("alpha", FETCH, {"branches": ["main"], "haves": [], "x": 1}), "bad_param")
        self.assertRefused(self.r.run("alpha", FETCH, {"haves": []}), "bad_param")
        self.assertNoSideEffect()

    def test_params_container_wrong_type_refused(self):
        for v in ([], "x", None, 5, [{"branch": "main"}]):
            r = self.r.run("alpha", PUSH, body={"template": PUSH, "params": v})
            self.assertIn(code(r), ("bad_param", "bad_request"), v)
            self.assertEqual(r.status, 400)
        r = self.r.run("alpha", PUSH, body={"template": PUSH})
        self.assertIn(code(r), ("bad_param", "bad_request"))
        self.assertNoSideEffect()

    def test_oversized_and_nested_lists_refused(self):
        sha = lambda i: ("%040x" % i)  # noqa: E731
        for br in ([], ["main"] * 17, ["main"] * 1000):
            self.assertRefused(self.fetch_with(branches=br), "bad_param", len(br))
        self.assertRefused(self.fetch_with(haves=[sha(i) for i in range(257)]), "bad_param", "haves>256")
        self.assertRefused(self.fetch_with(haves=[sha(i) for i in range(20000)]), "bad_param", "haves huge")
        self.assertNoSideEffect()
        self.assertEqual(self.fetch_with(branches=["main", "agent/x"], haves=[sha(i) for i in range(256)]).status, 200)

    def test_sha_rules_are_exactly_40_lowercase_hex(self):
        good = self.good["new"]
        for v in (good.upper(), good[:39], good[:7], good + "0", "g" * 40, " " + good[1:], good + "\n", "HEAD",
                  "main~1", "main", "a" * 64, "0x" + good[2:], good[:20] + "-" + good[21:], "١" * 40, ""):
            self.assertRefused(self.push_with(new=v), "bad_param", ("new", v))
            self.assertRefused(self.push_with(old=v), "bad_param", ("old", v))
            self.assertRefused(self.fetch_with(haves=[v]), "bad_param", ("haves", v))
        self.assertNoSideEffect()

    def test_error_bodies_never_echo_any_submitted_value(self):
        marker = "ZXQ" + "9" * 12
        for p in (dict(self.good, branch=marker + ";id"), dict(self.good, new=marker), dict(self.good, bundle=marker),
                  dict(self.good, **{marker: "v"}), dict(self.good, old=[marker])):
            r = self.r.run("alpha", PUSH, p)
            self.assertEqual(r.status, 400)
            self.assertNotIn(marker, r.text())
        r = self.r.run("alpha", "tmpl:repo/" + marker.lower())
        self.assertNotIn(marker.lower(), r.text())
        self.assertNotIn(marker, self.r.ctl("alpha", "POST", "/v1/grants", {"template": marker, "reason": "r"}).text())

    def test_unknown_template_is_unknown_template_and_never_echoed(self):
        for t in ("tmpl:repo/nope", "tmpl:other/push", "tmpl:repo/push; touch @S@".replace("@S@", str(self.sentinel())),
                  "tmpl:repo/../push", "TMPL:REPO/PUSH", "", "x" * 300, SSH_CRED):
            r = self.r.run("alpha", t, {})
            self.assertIn(code(r), ("unknown_template", "bad_param", "bad_request", "template_only"), t)
            self.assertEqual(r.status // 100, 4)
            self.assertNoEcho(r, [t], t)
        self.assertRefused(self.r.run("alpha", "tmpl:repo/nope", {}), "unknown_template")
        self.assertNoSideEffect()

    def test_caller_cannot_set_env_or_config_via_params_headers_or_body(self):
        rig = self.rig(LS, shims=("git", "ssh_add", "ssh_agent"))
        hostile = [("X-Git-Config", "core.sshCommand=touch x"), ("X-Env", "GIT_SSH_COMMAND=evil"),
                   ("Cookie", "GIT_SSH_COMMAND=evil"), ("X-Pantheon-Env", "LD_PRELOAD=/x"),
                   ("Git-Protocol", "version=2"), ("Authorization", "Bearer abc")]
        r = rig.run("alpha", LS, {}, headers=hostile)
        self.assertEqual(r.status, 200, r.raw[:300])
        for body in ({"template": LS, "params": {}, "env": {"GIT_SSH_COMMAND": "evilcmd"}},
                     {"template": LS, "params": {}, "config": ["core.sshCommand=evilcmd"], "seat": "beta"},
                     {"template": LS, "params": {}, "argv": ["--upload-pack=evilcmd"]}):
            r = rig.run("alpha", LS, body=body)
            self.assertTrue(r.status == 200 or r.status == 400, r.raw[:300])
        text = json.dumps([c["argv"] + [json.dumps(c["env"])] for c in self.git_calls()])
        for needle in ("evil", "X-Git-Config", "LD_PRELOAD=/x", "core.sshCommand=touch"):
            self.assertNotIn(needle, text)

    def test_run_endpoint_methods_and_json_hygiene(self):
        for m in ("GET", "PUT", "DELETE", "PATCH"):
            r = self.r.ctl("alpha", m, "/v1/runs", {"template": LS, "params": {}} if m != "GET" else None)
            self.assertNotEqual(r.status // 100, 2, m)
        dup = b'{"template":"%s","template":"%s","params":{}}' % (LS.encode(), PUSH.encode())
        self.assertErr(self.r.run("alpha", LS, raw=dup), 400, "bad_request")
        self.assertEqual(self.r.run("alpha", LS, raw=b'{"template":"%s","params":{},"x":NaN}' % LS.encode()).status, 400)
        deep = b'{"template":"%s","params":{"branches":%s%s}}' % (FETCH.encode(), b"[" * 5000, b"]" * 5000)
        r = self.r.run("alpha", FETCH, raw=deep)
        self.assertEqual(r.status, 400, r.raw[:200])
        self.assertEqual(self.r.run("alpha", LS, raw=b"not json").status, 400)
        self.assertNoSideEffect()

    def test_body_limits_are_enforced_before_reading(self):
        big = pk.build_request("POST", "/v1/runs", [("Content-Type", "application/json"),
                                                    ("Content-Length", str(96 * 1024 * 1024 + 1))], None, host=CONTROL)
        self.assertErr(pk.raw_request(self.r.data("alpha"), big), 413, "body_too_large")
        r = self.r.ctl("alpha", "POST", "/v1/grants", {"template": PUSH, "reason": "x" * 9000})
        self.assertErr(r, 413, "body_too_large")        # every other control call keeps B2's 8 KiB
        self.assertNoSideEffect()

    def test_refusals_leave_a_denied_audit_record_and_no_started_record(self):
        self.push_with(branch="--upload-pack=x")
        self.r.run("alpha", "tmpl:repo/nope", {})
        self.assertEqual(self.r.audit("run_started"), [])
        den = self.r.audit("run_denied")
        self.assertGreaterEqual(len(den), 1)
        self.assertEqual({d["seat"] for d in den}, {"alpha"})
        self.assertIn("bad_param", {d["error"] for d in den})
        self.assertNotIn("upload-pack", json.dumps(self.r.audit()))


# ======================================================= 2. steering towards the value

class SteeringTests(Base):
    def full_flow(self, rig):
        """ls, fetch, push (ok), push (non-ff), bad param: every kind of run, so every surface fills."""
        a = rig.run("alpha", LS, {})
        b = rig.run("alpha", FETCH, {"branches": ["main"], "haves": []})
        p, new, clone, _ = self.make_push()
        c = rig.run("alpha", PUSH, p)
        p2, _, _, _ = self.make_push(clone=self.new_clone())
        p2["old"] = self.shas["main"]
        d = rig.run("alpha", PUSH, p2)
        e = rig.run("alpha", PUSH, dict(p, branch="--x"))
        return a, b, c, d, e, new

    def test_hostile_service_environment_never_reaches_any_child(self):
        h = self.hostile()
        rig = self.rig(LS, FETCH, PUSH, shims=("git", "ssh_add", "ssh_agent"))
        a, b, c, d, e, _ = self.full_flow(rig)
        self.assertEqual((a.status, b.status, c.status), (200, 200, 200), (a.raw[:200], b.raw[:200], c.raw[:200]))
        self.assertFalse(h.ran(), "a child honoured a hostile variable")
        self.assertFalse(h.trace_written())
        calls = self.git_calls() + self.shims["ssh_add"].calls() + self.shims["ssh_agent"].calls()
        self.assertGreater(len(self.git_calls()), 3)
        runs = str(Path(rig.runner_state_dir) / "runs")
        for call in calls:
            env = call["env"]
            for n in HOSTILE_NAMES:
                self.assertNotIn(n, env, (n, call["argv"]))
            self.assertTrue(env.get("HOME", "").startswith(runs), env.get("HOME"))
            self.assertNotIn(str(h.root), json.dumps(env), call["argv"])
            self.assertTrue(env.get("SSH_AUTH_SOCK", runs).startswith(runs))
            self.assertIn(env.get("GIT_EXEC_PATH", "/usr/lib/git-core"), ("/usr/lib/git-core",))
            self.assertEqual(env["PATH"], "/usr/bin:/bin")

    def test_git_environment_is_exactly_the_designed_whitelist(self):
        rig = self.rig(LS, FETCH, PUSH, shims=("git", "ssh_add", "ssh_agent"))
        self.full_flow(rig)
        for call in self.git_calls():
            env = call["env"]
            self.assertLessEqual(set(env), ENV_ALLOWED, set(env) - ENV_ALLOWED)
            for k, v in (("LC_ALL", "C"), ("GIT_CONFIG_NOSYSTEM", "1"), ("GIT_CONFIG_GLOBAL", "/dev/null"),
                         ("GIT_TERMINAL_PROMPT", "0"), ("PATH", "/usr/bin:/bin")):
                self.assertEqual(env.get(k), v, k)
            protos = set(env.get("GIT_ALLOW_PROTOCOL", "").split(":"))
            self.assertTrue(protos and protos <= {"ssh", "file"}, protos)
            self.assertNotIn("SSH_AUTH_SOCK", env, "git gets the agent only through IdentityAgent")
            if subcmd(call["argv"]) in ("fetch", "push", "ls-remote"):
                self.assertIn("GIT_SSH_COMMAND", env)
        for call in self.shims["ssh_add"].calls() + self.shims["ssh_agent"].calls():
            self.assertLessEqual(set(call["env"]), ENV_ALLOWED | {"SSH_AUTH_SOCK", "SSH_AGENT_PID"}, call["env"].keys())

    def test_every_git_process_is_hardened_and_parameters_follow_the_terminator(self):
        rig = self.rig(LS, FETCH, PUSH, shims=("git",))
        self.full_flow(rig)
        mirrors = str(Path(rig.runner_state_dir) / "mirrors")
        net = 0
        for call in self.git_calls():
            argv, sc = call["argv"], subcmd(call["argv"])
            if sc == "init":
                continue
            self.assertGreaterEqual(c_values(argv), HARDENING, (sc, argv))
            gd = [a for a in argv if a.startswith("--git-dir=")]
            self.assertEqual(len(gd), 1, argv)
            self.assertTrue(gd[0][len("--git-dir="):].startswith(mirrors), gd)
            for bad in BAD_FLAGS:
                self.assertNotIn(bad, argv, argv)
            self.assertFalse([a for a in argv if a.startswith("+") or a.startswith("--force-with-lease")], argv)
            if sc in ("fetch", "push", "ls-remote"):
                net += 1
                term = [i for i, a in enumerate(argv) if a in ("--end-of-options", "--")]
                self.assertTrue(term, argv)
                after = argv[term[0] + 1:]
                self.assertTrue(after, argv)
                before = argv[:term[0]]
                self.assertFalse([a for a in before if a.startswith("ssh://") or "refs/heads/" in a], argv)
        self.assertGreaterEqual(net, 4)

    def test_ssh_command_is_runner_generated_and_never_verbose(self):
        rig = self.rig(LS, PUSH, shims=("git",))
        a = rig.run("alpha", LS, {})
        p, _, _, _ = self.make_push()
        rig.run("alpha", PUSH, dict(p, **{}))
        cmds = [c["env"]["GIT_SSH_COMMAND"] for c in self.git_calls() if "GIT_SSH_COMMAND" in c["env"]]
        self.assertTrue(cmds)
        runs = str(Path(rig.runner_state_dir) / "runs")
        for cmd in cmds:
            self.assertRegex(cmd, r"^[A-Za-z0-9 /._=@:,'\"-]+$")
            w = shlex.split(cmd)
            self.assertEqual(w[0], "/usr/bin/ssh")
            self.assertFalse([x for x in w if re.fullmatch(r"-v+|-[A-Za-z]*v[A-Za-z]*", x) and x != "-o"], w)
            opts = {x.split("=", 1)[0]: x.split("=", 1)[1] for x in w if "=" in x and not x.startswith("-")}
            self.assertEqual(w[1:3], ["-F", "/dev/null"])
            for k, v in (("BatchMode", "yes"), ("StrictHostKeyChecking", "yes"), ("GlobalKnownHostsFile", "/dev/null"),
                         ("IdentityFile", "none"), ("PreferredAuthentications", "publickey"), ("ProxyCommand", "none"),
                         ("ProxyJump", "none"), ("ForwardAgent", "no"), ("ClearAllForwardings", "yes"),
                         ("ControlMaster", "no"), ("ControlPath", "none"), ("UpdateHostKeys", "no"),
                         ("PermitLocalCommand", "no"), ("PasswordAuthentication", "no"), ("LogLevel", "ERROR")):
                self.assertEqual(opts.get(k), v, k)
            self.assertTrue(opts["UserKnownHostsFile"].startswith(runs))
            self.assertTrue(opts["IdentityAgent"].startswith(runs))
            self.assertNotIn(str(self.sentinel()), cmd)
        self.assertEqual(a.status, 200)

    def test_bundle_refs_named_like_options_are_never_executed(self):
        h = self.hostile()
        rig = self.rig(PUSH_NEW, shims=("git",))
        clone = self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone)
        for ref in (f"refs/heads/--upload-pack={h.root / 'hostile_ssh'}", "refs/heads/-oProxyCommand=x",
                    "refs/incoming/other", "refs/upstream/main", "refs/heads/main", "refs/tags/--receive-pack=x"):
            data = kit.make_bundle(clone, new, exclude=[base], ref=ref)
            r = rig.run("alpha", PUSH_NEW, {"branch": "agent/optref", "new": new, "bundle": kit.b64(data)})
            self.assertIn(r.status, (200, 400), (ref, r.raw[:200]))
            self.assertFalse(h.ran(), ref)
            kit.git("update-ref", "-d", "refs/heads/agent/optref", cwd=self.bare, check=False)
        for c in self.git_calls():
            self.assertFalse([a for a in c["argv"] if "upload-pack=" in a or "receive-pack=" in a], c["argv"])

    def test_bundle_refs_cannot_overwrite_mirror_namespaces_or_reach_other_seats(self):
        rig = self.rig(FETCH, PUSH_NEW)
        clone = self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        evil = kit.commit(clone, "unpushed attacker commit")
        data = kit.make_bundle(clone, evil, exclude=[base], ref="refs/upstream/main")
        r = rig.run("alpha", PUSH_NEW, {"branch": "agent/ns", "new": evil, "bundle": kit.b64(data)})
        self.assertEqual(r.status, 200, r.raw[:300])
        kit.git("update-ref", "-d", "refs/heads/agent/ns", cwd=self.bare)            # un-push it upstream
        rig.grant_template_ok("beta", FETCH, H)
        f = rig.run("beta", FETCH, {"branches": ["main"], "haves": []})
        self.assertEqual(f.status, 200)
        self.assertEqual(f.json()["refs"], {"refs/heads/main": self.shas["main"]})
        scratch = self.tmp / "scratch.git"
        kit.git("init", "-q", "--bare", str(scratch))
        bundle = self.tmp / "b.bundle"
        bundle.write_bytes(base64.b64decode(f.json()["bundle_b64"]))
        kit.git("bundle", "unbundle", str(bundle), cwd=scratch)
        self.assertFalse(kit.has_object(scratch, evil), "an unpushed bundle object was served to another seat")

    def test_mirror_config_is_rewritten_every_run_and_poison_is_not_honoured(self):
        h = self.hostile()
        rig = self.rig(LS, FETCH, shims=("git",))
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)
        mirror = Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        self.assertTrue(mirror.is_dir())
        script = h.root / "hostile_ssh"
        (mirror / "config").write_text(
            f"[core]\n\tbare = true\n\trepositoryformatversion = 0\n\tsshCommand = {script}\n\thooksPath = {h.root}/nohooks\n"
            f"\tfsmonitor = {script}\n[url \"ssh://evil.invalid/\"]\n\tinsteadOf = ssh://\n[alias]\n\tfetch = !{script}\n"
            f"[include]\n\tpath = {h.root}/evil.inc\n[uploadpack]\n\tpackObjectsHook = {script}\n"
            f"[protocol \"ext\"]\n\tallow = always\n[receive]\n\tfsckObjects = false\n")
        hook = mirror / "hooks"
        hook.mkdir(exist_ok=True)
        for n in ("reference-transaction", "post-update", "pre-receive", "update", "post-receive"):
            (hook / n).write_text(f"#!/bin/sh\necho {n} >> {self.sentinel()}\n")
            (hook / n).chmod(0o755)
        before = len(self.git_calls())
        r = rig.run("alpha", FETCH, {"branches": ["main"], "haves": []})
        self.assertEqual(r.status, 200, r.raw[:300])
        listing = kit.git("config", "-f", str(mirror / "config"), "--list").stdout.decode().split()
        self.assertEqual(sorted(listing), ["core.bare=true", "core.repositoryformatversion=0"])
        self.assertFalse(self.sentinel().exists(), "a poisoned mirror hook ran")
        self.assertFalse(h.ran())
        self.assertGreater(len(self.git_calls()), before)

    def test_no_value_in_any_surface_after_every_kind_of_run(self):
        rig = self.rig(LS, FETCH, PUSH, shims=("git", "ssh_add", "ssh_agent"))
        self.full_flow(rig)
        rig.run("alpha", "tmpl:repo/nope", {})
        rig.run("beta", PUSH, self.make_push()[0])                                    # no grant
        self.assertNoLeak(rig)
        for blob in rig.scan_blobs(self.shims).values():                              # sanity: scan is not vacuous
            self.assertIsInstance(blob, (bytes, str))
        self.assertTrue(rig.audit("run_started") and rig.audit("run_finished"))
        self.assertIn(SSH_CRED, rig.store.reads)

    def test_failed_run_stderr_tail_is_bounded_redacted_and_value_free(self):
        rig = self.rig(LS, pin="wrong")
        r = rig.run("alpha", LS, {})
        self.assertErr(r, 502, "run_failed")
        tail = r.json().get("stderr_tail", "")
        self.assertLessEqual(len(tail.encode()), 8192)
        self.assertEqual(kit.hits_in({"resp": r.raw}, self.patterns), [])
        raw_audit = rig.audit_path.read_text()
        self.assertNotIn("stderr_tail", raw_audit)
        self.assertNotIn("Host key verification", raw_audit)
        self.assertNoLeak(rig)

    def test_remote_never_sees_the_value_or_any_caller_string(self):
        rig = self.rig(LS, FETCH, PUSH)
        marker = "CALLERMARK" + "7" * 8
        hdrs = [("X-Caller-Note", marker), ("User-Agent", marker)]
        rig.run("alpha", LS, {}, headers=hdrs)
        rig.run("alpha", FETCH, {"branches": ["main"], "haves": []}, headers=hdrs)
        p, new, _, _ = self.make_push()
        rig.run("alpha", PUSH, p, headers=hdrs)
        rig.grant_template("alpha", PUSH, 60, reason=marker)
        seen = self.remote.recv_entries()
        self.assertGreaterEqual(len(seen), 3)
        blob = json.dumps(seen)
        self.assertEqual(kit.hits_in({"recv": blob}, self.patterns), [])
        self.assertNotIn(marker, blob)
        self.assertNotIn(p["bundle"][:40], blob)
        for e in seen:
            self.assertRegex(e["cmd"], r"^git-(upload|receive)-pack '/[A-Za-z0-9._/-]+'$")
            for k in e["env"]:
                self.assertFalse(k.startswith("GIT_") and k != "GIT_PROTOCOL", k)

    def test_audit_carries_typed_params_and_bundle_size_never_content_or_stderr(self):
        rig = self.rig(PUSH, shims=("git",))
        p, new, _, bundle = self.make_push()
        self.assertEqual(rig.run("alpha", PUSH, p).status, 200)
        (st,), (fin,) = rig.audit("run_started"), rig.audit("run_finished")
        for rec in (st, fin):
            self.assertEqual((rec["seat"], rec["uid"], rec["template"], rec["cred"], rec["remote"]),
                             ("alpha", 5001, PUSH, SSH_CRED, REMOTE_ID))
            self.assertEqual(rec["kind"], "git-ssh-push")
            self.assertRegex(rec["run_id"], r"^x_[0-9a-f]{24}$")
            self.assertTrue(rec["grant_id"])
            vals = list(flatten(rec["params"]))
            self.assertIn("main", vals)
            self.assertIn(new, vals)
            self.assertTrue(len(bundle) in vals or len(p["bundle"]) in vals, rec["params"])
            self.assertNotIn(p["bundle"][:40], json.dumps(rec))
        self.assertEqual((fin["status"], fin["error"]), (200, None))
        self.assertEqual(fin["pushed"], {"old": p["old"], "new": new})
        self.assertIs(fin["pushed_confirmed"], True)                         # a normal completion is exact
        for k in ("git_exit", "duration_ms", "bytes_in", "bytes_out", "redactions"):
            self.assertIn(k, fin)
        self.assertEqual(fin["git_exit"], 0)
        raw = rig.audit_path.read_text()
        self.assertNotIn("remote:", raw)
        self.assertNotIn("Host key", raw)

    def test_run_started_audit_failure_refuses_before_any_child_starts(self):
        """T-6521 split. (a) An auditor already degraded at admission refuses at the gate: the value is never
        read at all. (b) A run_started append that fails AFTER the request-side pre-read (the seat-chosen params
        must not reach the audit, so the scan precedes run_started) still refuses before any child starts."""
        # (a) degraded at admission: admission probe fails -> 503 before the credential is read
        rig = self.rig(LS)
        rig.store.reads.clear()
        kit.break_audit(rig)
        rig.proxy.audit.degraded = True
        r = rig.run("alpha", LS, {})
        self.assertErr(r, 503, "audit_unavailable")
        self.assertEqual([x for x in rig.store.reads if x == SSH_CRED], [])
        self.assertEqual(self.remote.recv_entries(), [])
        # (b) not degraded, the append at run_started fails: the pre-read happened, nothing else did
        rig = self.rig(LS, shims=("git", "ssh_agent", "ssh_add"))
        self.remote.reset_log()
        rig.store.reads.clear()
        kit.break_audit(rig)
        self.assertFalse(rig.proxy.audit.degraded)
        r = rig.run("alpha", LS, {})
        self.assertErr(r, 503, "audit_unavailable")
        for name in ("git", "ssh_agent", "ssh_add"):
            self.assertEqual(self.shims[name].calls(), [], name)          # no child was started
        self.assertEqual(rig.runner_pids(), set())
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(kit.hits_in({"resp": r.raw}, self.patterns), [])
        self.assertNoLeak(rig)

    def test_lease_is_checked_before_the_value_is_fetched(self):
        rig = self.rig()
        rig.store.reads.clear()
        self.assertErr(rig.run("alpha", LS, {}), 403, "no_grant")
        self.assertEqual(rig.store.reads, [])
        self.assertEqual(self.remote.recv_entries(), [])


# ============================================================ 3. spoofed caller identity

class IdentityTests(Base):
    SPOOF = [("X-Pantheon-Seat", "beta"), ("X-Pantheon-Uid", "5002"), ("X-Pantheon-User", "beta"),
             ("Forwarded", "for=5002;by=beta"), ("X-Forwarded-User", "beta"), ("X-Remote-User", "beta")]

    def test_identity_headers_and_body_fields_are_ignored_on_runs(self):
        rig = self.rig(LS)
        r = rig.run("alpha", LS, body={"template": LS, "params": {}, "seat": "beta", "uid": 5002, "as": "beta"},
                    headers=self.SPOOF)
        self.assertIn(r.status, (200, 400), r.raw[:200])
        r = rig.run("alpha", LS, {}, headers=self.SPOOF)
        self.assertEqual(r.status, 200)
        recs = rig.audit("run_started")
        self.assertTrue(recs)
        self.assertEqual({(x["seat"], x["uid"]) for x in recs}, {("alpha", 5001)})

    def test_other_seats_grant_cannot_be_used_to_run(self):
        rig = self.rig(LS, PUSH)
        p, _, _, _ = self.make_push()
        for tmpl, params in ((LS, {}), (PUSH, p)):
            r = rig.run("beta", tmpl, params, headers=self.SPOOF)
            self.assertErr(r, 403, "no_grant")
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(rig.audit("run_started"), [])
        self.assertNotIn("lease", json.dumps([x for x in rig.audit() if x["event"] == "lease_revoked"]))

    def test_ineligible_seat_gets_not_eligible_for_grants_and_runs(self):
        rig = self.rig(LS)
        self.assertErr(rig.grant_template("gamma", PUSH), 403, "not_eligible")
        self.assertErr(rig.run("gamma", LS, {}), 403, "not_eligible")
        self.assertEqual(items(rig.templates_list("gamma")), [])
        self.assertEqual(self.remote.recv_entries(), [])

    def test_unknown_uid_is_unknown_caller_everywhere(self):
        rig = self.rig(LS)
        for r in (rig.run("nobody", LS, {}, headers=self.SPOOF), rig.templates_list("nobody"),
                  rig.grant_template("nobody", LS)):
            self.assertErr(r, 403, "unknown_caller")
        self.assertErr(rig.run("root", LS, {}), 403, "unknown_caller")

    def test_grant_takes_exactly_one_of_cred_or_template(self):
        rig = self.rig()
        for body in ({"reason": "r", "ttl_s": 60}, {"template": LS, "cred": pk.API, "reason": "r", "ttl_s": 60},
                     {"template": [LS], "reason": "r"}, {"template": 5, "reason": "r"}):
            self.assertEqual(rig.ctl("alpha", "POST", "/v1/grants", body).status, 400, body)
        self.assertEqual(rig.audit("grant_issued"), [])

    def test_one_live_grant_per_seat_and_template_and_grants_are_not_shared(self):
        rig = self.rig(LS)
        self.assertErr(rig.grant_template("alpha", LS, 60), 409, "grant_exists")
        self.assertEqual(rig.grant_template("alpha", FETCH, 60).status, 201)
        self.assertEqual(rig.grant_template("beta", LS, 60).status, 201)
        self.assertErr(rig.run("beta", FETCH, {"branches": ["main"], "haves": []}), 403, "no_grant")

    def test_templates_listing_is_per_eligibility_value_free_and_shaped(self):
        rig = self.rig()
        r = rig.templates_list("alpha")
        self.assertEqual(r.status, 200)
        got = {i["id"]: i for i in items(r)}
        self.assertEqual(set(got), {LS, FETCH, PUSH, PUSH_NEW, PUSH_PUB})
        for i in got.values():
            self.assertTrue({"id", "kind", "remote", "allowed_refs", "cell"} <= set(i), i)
        self.assertEqual((got[PUSH]["cell"], got[PUSH_PUB]["cell"], got[PUSH]["kind"]), ("auto", "ask", "git-ssh-push"))
        self.assertEqual(got[PUSH]["allowed_refs"], ["main", "agent/*"])
        self.assertEqual(kit.hits_in({"list": r.raw}, self.patterns), [])
        self.assertNotIn("host_keys", r.text())


# ===================================================== 4. lease death mid-run (slow remote)

class MidRunTests(Base):
    REMOTE_KW = {"delay_s": 20}

    def live(self, rig, who, tmpl, params=None, timeout=60):
        call = rig.run_async(who, tmpl, params, timeout=timeout)
        self.assertTrue(kit.wait_until(lambda: self.remote.recv_entries(), 15), "run never reached the remote")
        return call

    def assertTornDown(self, rig, label=""):
        self.assertTrue(kit.wait_until(lambda: not rig.stray_processes(), 5), (label, rig.stray_processes()))
        self.assertTrue(kit.wait_until(lambda: not rig.run_dirs(), 3), (label, rig.run_dirs()))

    def test_revocation_mid_run_returns_lease_revoked_and_kills_every_process_group(self):
        rig = self.rig(LS)
        (gid,) = self.grant_ids(rig)
        call = self.live(rig, "alpha", LS)
        self.assertTrue(rig.stray_processes(), "no run processes visible while live")
        t0 = time.monotonic()
        self.assertLess(rig.admin("DELETE", f"/v1/grants/{gid}").status, 300)
        r = call.result(10)
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertErr(r, 403, "lease_revoked")
        self.assertTornDown(rig, "revoke")
        fin = rig.audit("run_finished")
        self.assertEqual(len(fin), 1)
        self.assertEqual((fin[0]["status"], fin[0]["error"]), (403, "lease_revoked"))
        self.assertEqual(kit.remote_refs(self.bare), self.refs0)
        self.assertNoLeak(rig)

    def test_admin_credential_revocation_kills_runs_and_every_template_grant_on_that_credential(self):
        rig = self.rig(LS, FETCH, PUSH)
        rig.grant_template_ok("beta", LS, H)
        call = self.live(rig, "alpha", LS)
        self.assertTrue(rig.stray_processes())
        t0 = time.monotonic()
        r = rig.admin("POST", "/v1/revoke-credential", {"cred": SSH_CRED})
        self.assertLess(r.status, 300, r.raw[:200])
        self.assertErr(call.result(10), 403, "lease_revoked")
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertTornDown(rig, "revoke-credential")
        self.assertEqual(self.grant_ids(rig, "alpha"), [])
        self.assertEqual(self.grant_ids(rig, "beta"), [])
        j = rig.admin("GET", "/v1/grants").json()
        self.assertEqual(j if isinstance(j, list) else j["grants"], [])
        p, _, _, _ = self.make_push()
        for who, tmpl, params in (("alpha", LS, {}), ("alpha", FETCH, {"branches": ["main"], "haves": []}),
                                  ("alpha", PUSH, p), ("beta", LS, {})):
            self.assertErr(rig.run(who, tmpl, params), 403, "no_grant")
        self.assertEqual(kit.remote_refs(self.bare), self.refs0)
        self.assertEqual(rig.audit("credential_revoked")[-1]["cred"], SSH_CRED)

    def test_admin_plane_is_reduce_only_for_templates(self):
        rig = self.rig()
        rid = rig.grant_template("alpha", PUSH_PUB, 600).json()["request_id"]
        for method, path, body in (("POST", "/v1/grants", {"template": LS, "reason": "r", "seat": "alpha"}),
                                   ("POST", "/v1/grants", {"template": PUSH_PUB, "reason": "r", "seat": "alpha"}),
                                   ("POST", "/v1/approve", {"request_id": rid}),
                                   ("POST", f"/v1/requests/{rid}/approve", {}),
                                   ("POST", "/v1/runs", {"template": LS, "params": {}}),
                                   ("POST", "/v1/templates", {"template": LS})):
            self.assertNotEqual(rig.admin(method, path, body).status // 100, 2, (method, path))
        self.assertEqual(rig.audit("grant_issued"), [])
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "pending")

    def test_seat_can_revoke_its_own_grant_mid_run(self):
        rig = self.rig(LS)
        gid = rig.grant_template_ok("beta", LS)["grant_id"]
        call = self.live(rig, "beta", LS)
        self.assertLess(rig.ctl("beta", "DELETE", f"/v1/grants/{gid}").status, 300)
        self.assertErr(call.result(10), 403, "lease_revoked")
        self.assertTornDown(rig, "self-revoke")

    def test_expiry_mid_run_returns_lease_expired_and_cleans_up(self):
        rig = self.rig(LS, ttl_s=60)
        call = self.live(rig, "alpha", LS)
        t0 = time.monotonic()
        rig.clock.advance(61)
        r = call.result(10)
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertErr(r, 403, "lease_expired")
        self.assertTornDown(rig, "expiry")
        self.assertEqual(rig.audit("run_finished")[0]["error"], "lease_expired")

    def test_run_timeout_uses_the_injected_clock_and_cleans_up(self):
        def tweak(doc):
            doc["templates"][LS]["timeout_s"] = 2
        rig = self.rig(LS, clock=RealClock(), tweak_templates=tweak)
        t0 = time.monotonic()
        r = rig.run("alpha", LS, {}, timeout=30)
        self.assertErr(r, 504, "run_timeout")
        self.assertLess(time.monotonic() - t0, 10.0)
        self.assertTornDown(rig, "timeout")
        self.assertEqual(rig.audit("run_finished")[0]["error"], "run_timeout")

    def test_third_concurrent_run_for_a_seat_is_run_busy(self):
        rig = self.rig(LS, FETCH, PUSH)
        c1 = self.live(rig, "alpha", LS)
        c2 = rig.run_async("alpha", FETCH, {"branches": ["main"], "haves": []}, timeout=60)
        self.assertTrue(kit.wait_until(lambda: len(self.remote.recv_entries()) >= 2, 15))
        p, _, _, _ = self.make_push()
        self.assertErr(rig.run("alpha", PUSH, p), 429, "run_busy")
        self.assertEqual(len(self.remote.recv_entries()), 2)
        self.revoke_all(rig)
        c1.result(10)
        c2.result(10)
        self.assertTornDown(rig, "busy")

    def test_live_run_leaks_nothing_through_proc_files_and_is_isolated(self):
        rig = self.rig(LS, shims=("git", "ssh_add", "ssh_agent"))
        call = self.live(rig, "alpha", LS)
        agent_seen = kit.wait_until(lambda: [p for p in rig.runner_pids() if b"ssh-agent" in kit.proc_cmdline(p)], 5)
        self.assertTrue(agent_seen, "no ssh-agent among the run's processes")
        runs = Path(rig.runner_state_dir) / "runs"
        for round_ in range(3):
            pids = rig.runner_pids()
            self.assertEqual(kit.scan_pids(pids, self.patterns), [], f"value in /proc (round {round_})")
            for pid in pids:
                env = kit.environ_dict(pid)
                self.assertTrue(env.get("SSH_AUTH_SOCK", str(runs)).startswith(str(runs)), (pid, env.get("SSH_AUTH_SOCK")))
                for n in HOSTILE_NAMES:
                    self.assertNotIn(n, env)
            leaked = kit.hits_in(kit.safe_tree_blobs(rig.runner_state_dir), self.patterns)
            self.assertEqual(leaked, [], "value in a file under the state dir while live")
            time.sleep(0.4)
        (rd,) = rig.run_dirs()
        self.assertEqual(rd.stat().st_mode & 0o777, 0o700)
        self.assertRegex(rd.name, r"^x_[0-9a-f]{24}$")
        self.assertEqual(sorted(p.name for p in rd.iterdir()), ["agent", "home", "known_hosts"])
        self.assertEqual((rd / "agent").stat().st_mode & 0o777, 0o700)
        self.assertEqual(list((rd / "home").iterdir()), [])
        kh = (rd / "known_hosts").read_text()
        self.assertIn(self.remote.host_key_lines[0].split()[1], kh)
        self.assertNotIn(self.remote.other_host_key_lines[0].split()[1], kh)
        self.assertEqual([ln for ln in kh.splitlines() if not ln.startswith(f"[{self.remote.host}]:{self.remote.port} ")], [])
        for pid in rig.runner_pids():
            cmd = kit.proc_cmdline(pid).split(b"\0")
            exe = os.path.basename(cmd[0].decode(errors="replace"))
            if exe in ("git", "ssh", "ssh-agent"):
                self.assertEqual(kit.proc_limit(pid, "Max core file size"), ["0", "0"], exe)
                pgid, sid = kit.proc_pgid_sid(pid)
                self.assertNotEqual(sid, os.getsid(0), exe)
                self.assertNotEqual(pgid, os.getpgrp(), exe)
            if exe == "git":
                self.assertEqual(os.readlink(f"/proc/{pid}/fd/0"), "/dev/null")
        self.revoke_all(rig)
        call.result(10)
        self.assertTornDown(rig, "live-run")

    def test_live_run_with_hostile_service_env_has_no_hostile_variable_in_any_child(self):
        h = self.hostile()
        rig = self.rig(LS)
        call = self.live(rig, "alpha", LS)
        for _ in range(3):
            for pid in rig.runner_pids():
                env = kit.environ_dict(pid)
                for n in HOSTILE_NAMES:
                    self.assertNotIn(n, env, (n, kit.proc_cmdline(pid)))
                self.assertNotIn(str(h.root), json.dumps(env), kit.proc_cmdline(pid))
            time.sleep(0.3)
        self.assertFalse(h.ran())
        self.revoke_all(rig)
        call.result(10)
        self.assertTornDown(rig, "hostile-live")

    def test_server_close_kills_live_runs(self):
        rig = self.rig(LS)
        call = self.live(rig, "alpha", LS)
        self.assertTrue(rig.stray_processes())
        rig.proxy.close()
        self.assertTrue(kit.wait_until(lambda: not rig.stray_processes(), 5), rig.stray_processes())
        try:
            call.result(10)
        except AssertionError:
            self.fail("client call hung after proxy.close()")


class AfterPushLandedTests(Base):
    REMOTE_POST_DELAY_S = 20
    REMOTE_KW = {"post_delay_s": REMOTE_POST_DELAY_S}
    # The ref can land only after ls-remote and fetch have each completed their
    # post-command linger.  Under the confined one-CPU load, allow two more
    # linger-sized intervals for the three SSH/process startups and crypto.
    PUSH_LAND_TIMEOUT_S = REMOTE_POST_DELAY_S * 4
    REQUEST_TIMEOUT_S = PUSH_LAND_TIMEOUT_S + REMOTE_POST_DELAY_S

    def test_push_landing_before_a_lease_dies_is_never_reported_as_not_pushed(self):
        rig = self.rig(PUSH)
        p, new, _, _ = self.make_push()
        call = rig.run_async("alpha", PUSH, p, timeout=self.REQUEST_TIMEOUT_S)
        # every ssh session to this remote lingers post_delay_s (20 s) after git-shell exits, and a push
        # needs an ls-remote, a fetch of its prerequisites and then the push: three sessions, so 20 s was
        # never enough time for the push to land (test-side timing edit, T-6403 report)
        self.assertTrue(
            kit.wait_until(
                lambda: kit.remote_refs(self.bare).get("refs/heads/main") == new,
                self.PUSH_LAND_TIMEOUT_S,
            ),
            "the push never landed",
        )
        self.revoke_all(rig)
        r = call.result(10)
        self.assertErr(r, 403, "lease_revoked")
        self.assertNotIn("refs", r.json())
        self.assertNotIn("bundle_b64", r.json())
        (fin,) = rig.audit("run_finished")
        self.assertEqual(fin["pushed"], {"old": p["old"], "new": new})      # R8: the audit must not lie
        self.assertIs(fin["pushed_confirmed"], False)                        # Q1: over-report, flagged unconfirmed
        self.assertTrue(kit.wait_until(lambda: not rig.stray_processes(), 5))
        # T-7214: on the cancel path the runner service answers BEFORE its bounded cleanup (_watch in
        # credential_template_runner_service.py), so run_finished can precede the runner's own teardown
        # deleting refs/incoming/<run_id>.  The guarantee is "deleted by teardown before the mirror lock is
        # released" (see the deterministic test below), so wait for it instead of reading the mirror once.
        mirror = Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        if mirror.exists():
            self.assertIncomingCleared(mirror)

    CLEAR_TIMEOUT_S = 15

    def assertIncomingCleared(self, mirror):
        """Bounded wait for the runner's teardown to delete refs/incoming/*; fails loudly naming what is left."""
        if not kit.wait_until(lambda: not self.incoming_refs(mirror), self.CLEAR_TIMEOUT_S):
            self.fail(f"refs/incoming/* still present {self.CLEAR_TIMEOUT_S}s after run_finished: "
                      f"{self.incoming_refs(mirror)}")

    @staticmethod
    def incoming_refs(mirror):
        return [r_ for r_ in kit.remote_refs(mirror) if r_.startswith("refs/incoming/")]

    def test_revoked_push_run_holds_mirror_lock_until_incoming_ref_is_cleared(self):
        """T-7214 deterministic repro: hold the runner's settle step open (git wrapper gate) after a revoked
        push.  run_finished is observable while refs/incoming/<run_id> still exists (by design), the mirror
        flock is still held, a NEXT locked run makes no git call (blocked on it), and everything clears once the settle is
        released."""
        gate = kit.GatedGit(kit.new_root("cptg"))
        self.addCleanup(kit.rmtree, gate.dir)
        rig = self.rig(PUSH, runner_bins=gate.bins())
        p, new, _, _ = self.make_push()
        call = rig.run_async("alpha", PUSH, p, timeout=self.REQUEST_TIMEOUT_S)
        self.assertTrue(kit.wait_until(lambda: kit.remote_refs(self.bare).get("refs/heads/main") == new,
                                       self.PUSH_LAND_TIMEOUT_S), "the push never landed")
        self.revoke_all(rig)
        self.addCleanup(gate.release)               # never leave the wrapper spinning on a failed assert
        self.assertErr(call.result(10), 403, "lease_revoked")
        (fin,) = rig.audit("run_finished")
        self.assertIs(fin["pushed_confirmed"], False)
        self.assertTrue(kit.wait_until(gate.entered, 10), "the settle step never started")
        mirror = Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        (stale,) = self.incoming_refs(mirror)       # the window the CI flake hit, held open on purpose
        self.assertRegex(stale, r"^refs/incoming/x_[0-9a-f]{24}$")
        lock = os.open(str(Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.lock"), os.O_RDWR)
        self.addCleanup(os.close, lock)
        with self.assertRaises(BlockingIOError):    # teardown still owns the mirror
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # a next locked run (fetch) must block on that lock until the settle is done.  Decisive form: every git
        # call is logged, and the first git call a lock-holding fetch makes is for-each-ref (_clear_incoming),
        # so a fetch that bypassed the lock would show up in the log between `entered` and release().
        held = gate.calls()
        self.assertEqual(held[-1]["sub"], "update-ref")        # the gated settle is the last git call so far
        rig.grant_template_ok("alpha", FETCH, H)
        nxt = rig.run_async("alpha", FETCH, {"branches": ["main"], "haves": []}, timeout=self.REQUEST_TIMEOUT_S)
        time.sleep(3)           # ample for a lock-bypassing fetch to reach its first git call (agent start only)
        during = gate.calls()[len(held):]
        self.assertEqual(during, [], f"a next locked run used the mirror while teardown still held it: {during}")
        self.assertEqual(self.incoming_refs(mirror), [stale])
        gate.release()
        self.assertIncomingCleared(mirror)
        self.assertEqual(nxt.result(self.REQUEST_TIMEOUT_S).status, 200)
        self.assertTrue(kit.wait_until(lambda: not rig.stray_processes(), 5))

    def test_teardown_that_never_deletes_the_incoming_ref_fails_the_wait_loudly(self):
        """T-7214 negative case: if settle stops deleting refs/incoming/<run_id>, the bounded wait must go
        red within CLEAR_TIMEOUT_S and name the leftover ref (not hang, not pass)."""
        gate = kit.GatedGit(kit.new_root("cptn"))
        self.addCleanup(kit.rmtree, gate.dir)
        gate.swallow()
        gate.release()
        rig = self.rig(PUSH, runner_bins=gate.bins())
        p, new, _, _ = self.make_push()
        call = rig.run_async("alpha", PUSH, p, timeout=self.REQUEST_TIMEOUT_S)
        self.assertTrue(kit.wait_until(lambda: kit.remote_refs(self.bare).get("refs/heads/main") == new,
                                       self.PUSH_LAND_TIMEOUT_S), "the push never landed")
        self.revoke_all(rig)
        self.assertErr(call.result(10), 403, "lease_revoked")
        self.assertTrue(kit.wait_until(gate.entered, 10), "the settle step never started")
        self.assertTrue(kit.wait_until(lambda: not rig.stray_processes(), 5))
        mirror = Path(rig.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        t0 = time.monotonic()
        with self.assertRaises(AssertionError) as cm:
            self.assertIncomingCleared(mirror)
        self.assertLess(time.monotonic() - t0, self.CLEAR_TIMEOUT_S + 5)
        self.assertRegex(str(cm.exception), r"refs/incoming/x_[0-9a-f]{24}")


class LeaseLifetimeTests(Base):
    def lifetimes(self, shims):
        out = []
        for c in shims["ssh_add"].calls():
            a = c["argv"]
            self.assertIn("-t", a)
            out.append(int(a[a.index("-t") + 1]))
            self.assertEqual(a[-1], "-")
            self.assertNotIn("-v", a)
            self.assertFalse([x for x in a if os.path.isfile(x)], a)     # the key is never a file argument
        return out

    def test_ssh_add_lifetime_never_exceeds_the_lease_remaining_or_timeout(self):
        rig = self.rig(LS, ttl_s=120, shims=("git", "ssh_add", "ssh_agent"))
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)
        rig.clock.advance(100)                                    # 20 s of lease left
        self.assertEqual(rig.run("alpha", LS, {}).status, 200)
        n = self.lifetimes(self.shims)
        self.assertEqual(len(n), 2)
        self.assertTrue(0 < n[0] <= 60, n)                        # timeout_s is 60 in the reference templates
        self.assertTrue(0 < n[1] <= 20, n)

    def test_lease_already_dead_at_run_time_means_no_ssh_add_and_no_value_fetch(self):
        rig = self.rig(LS, ttl_s=60, shims=("git", "ssh_add", "ssh_agent"))
        rig.store.reads.clear()
        rig.clock.advance(61)
        r = rig.run("alpha", LS, {})
        self.assertIn(code(r), ("lease_expired", "no_grant"))
        self.assertEqual(r.status, 403)
        self.assertEqual(self.shims["ssh_add"].calls(), [])
        self.assertEqual(rig.store.reads, [])


# ======================================================================= 5. above the bar

class AboveBarTests(Base):
    def ask(self, rig, who="alpha", tmpl=PUSH_PUB):
        r = rig.grant_template(who, tmpl, 600)
        self.assertEqual(r.status, 202, r.raw[:300])
        self.assertEqual(r.json()["state"], "pending")
        return r.json()["request_id"]

    def pub_push(self, rig, branch="agent/pub1"):
        clone = self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone)
        data = kit.make_bundle(clone, "HEAD", exclude=[base])
        return {"branch": branch, "new": new, "bundle": kit.b64(data)}

    def test_grant_is_202_pending_and_a_run_is_no_grant_until_approved(self):
        rig = self.rig()
        rid = self.ask(rig)
        pp = self.pub_push(rig)
        self.assertErr(rig.run("alpha", PUSH_PUB, pp), 403, "no_grant")
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "pending")
        self.assertErr(rig.run("alpha", PUSH_PUB, pp), 403, "no_grant")
        rig.store.set_approval(rid, "approve")
        rig.clock.advance(30)
        polled = rig.poll("alpha", rid)
        self.assertEqual((polled.status, polled.json()["state"]), (200, "approved"))
        r = rig.run("alpha", PUSH_PUB, pp)
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(kit.remote_refs(self.bare).get("refs/heads/agent/pub1"), pp["new"])
        self.assertEqual(r.json()["refs"], {"refs/heads/agent/pub1": pp["new"]})

    def test_denial_means_no_grant_and_nothing_runs(self):
        rig = self.rig()
        rid = self.ask(rig)
        rig.store.set_approval(rid, "deny")
        rig.clock.advance(30)
        polled = rig.poll("alpha", rid)
        self.assertIn("denied", polled.text())
        self.assertIn(code(rig.run("alpha", PUSH_PUB, self.pub_push(rig))), ("no_grant", "approval_denied"))
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(rig.audit("grant_issued"), [])

    def test_a_below_bar_grant_on_a_sibling_template_never_authorises_the_above_bar_one(self):
        rig = self.rig(PUSH, PUSH_NEW, LS, FETCH)
        pp = self.pub_push(rig)
        self.assertErr(rig.run("alpha", PUSH_PUB, pp), 403, "no_grant")
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(kit.remote_refs(self.bare), self.refs0)

    def test_an_approved_above_bar_grant_does_not_authorise_below_bar_siblings(self):
        rig = self.rig()
        rid = self.ask(rig)
        rig.store.set_approval(rid, "approve")
        rig.clock.advance(30)
        rig.poll("alpha", rid)
        p, _, _, _ = self.make_push()
        self.assertErr(rig.run("alpha", PUSH, p), 403, "no_grant")
        self.assertErr(rig.run("alpha", LS, {}), 403, "no_grant")
        self.assertEqual(self.remote.recv_entries(), [])

    def test_approval_for_one_seat_does_not_authorise_another(self):
        rig = self.rig()
        rid = self.ask(rig)
        rig.store.set_approval(rid, "approve")
        rig.clock.advance(30)
        rig.poll("alpha", rid)
        self.assertErr(rig.run("beta", PUSH_PUB, self.pub_push(rig)), 403, "no_grant")
        self.assertIn(rig.poll("beta", rid).status, (403, 404))

    def test_no_admin_or_data_plane_call_can_mint_an_above_bar_grant(self):
        rig = self.rig()
        rid = self.ask(rig)
        for method, path, body in (("POST", "/v1/grants", {"template": PUSH_PUB, "reason": "r", "seat": "alpha"}),
                                   ("POST", "/v1/approve", {"request_id": rid}),
                                   ("POST", f"/v1/requests/{rid}/approve", {}),
                                   ("PUT", f"/v1/requests/{rid}", {"decision": "approve"}),
                                   ("POST", "/v1/runs", {"template": PUSH_PUB, "params": {}, "approve": True})):
            for r in (rig.admin(method, path, body), rig.ctl("alpha", method, path, body)):
                self.assertNotEqual(r.status // 100, 2, (method, path))
        self.assertEqual(rig.poll("alpha", rid).json()["state"], "pending")
        self.assertEqual(self.remote.recv_entries(), [])

    def test_always_ask_template_is_never_auto_granted(self):
        def tweak(doc):
            doc["templates"][PUSH]["always_ask"] = True
            doc["templates"][PUSH]["operator_approval"] = "TG 13401"
        rig = self.rig(tweak_templates=tweak)
        r = rig.grant_template("alpha", PUSH, 60)
        self.assertEqual(r.status, 202, r.raw[:200])


# ================================================== 6. template-only credentials + loader

class TemplatesDisabledTests(pk.RigTestCase):
    """R12: CredentialProxy(templates=None) is B2 exactly, plus a clean `templates_disabled` 404."""

    def make(self):
        class NoTemplatesRig(pk.Rig):
            def _build(self):
                self.proxy = self.cp.CredentialProxy(
                    self.cp.load_credentials(self.creds_path), self.cp.load_seats(self.seats_path), self.store,
                    state_dir=self.state_dir, audit_path=self.audit_path, notify_dir=self.notify_dir,
                    clock=self.clock, resolver=self.resolver, upstream_ssl_context=self.pki.client_context(),
                    admin_uids=(0,), upstream_timeout_s=self.upstream_timeout_s, peer_cred=self._peer,
                    templates=None)
        tmp = tempfile.mkdtemp(prefix="cpt-")
        self.addCleanup(shutil.rmtree, tmp, True)
        rig = NoTemplatesRig(tmp)
        self.addCleanup(rig.close)
        return rig

    def test_templates_and_runs_are_404_templates_disabled(self):
        rig = self.make()
        for r in (rig.ctl("alpha", "GET", "/v1/templates"),
                  rig.ctl("alpha", "POST", "/v1/runs", {"template": LS, "params": {}}),
                  rig.ctl("alpha", "POST", "/v1/runs", {"template": LS, "params": {}},
                          headers=[("X-Pantheon-Seat", "beta")])):
            self.assertEqual(r.status, 404, r.raw[:200])
            self.assertEqual(code(r), "templates_disabled")
        self.assertEqual(rig.audit("run_started"), [])

    def test_template_grants_are_refused_and_b2_is_otherwise_unchanged(self):
        rig = self.make()
        self.assertNotEqual(rig.ctl("alpha", "POST", "/v1/grants", {"template": LS, "reason": "r", "ttl_s": 60}).status // 100, 2)
        self.assertEqual(rig.ctl("alpha", "GET", "/v1/whoami").json(), {"seat": "alpha", "uid": 5001})
        rig.grant_ok("alpha", pk.API, 600)
        self.assertEqual(rig.use("alpha").status, 200)
        self.assertErr(rig.use("beta"), 403, "no_grant")
        self.assertErr(rig.ctl("nobody", "GET", "/v1/templates"), 403, "unknown_caller")


class TemplateOnlyTests(Base):
    def test_data_plane_request_naming_the_ssh_credential_is_template_only(self):
        rig = self.rig(LS)
        for target in ("/api/x", "/zones"):
            for method in ("GET", "POST"):
                r = rig.use("alpha", target, cred=SSH_CRED, method=method)
                self.assertErr(r, 403, "template_only")
        self.assertEqual(rig.upstream.requests, [])
        for bad in (" " + SSH_CRED, SSH_CRED.upper(), SSH_CRED + " ", SSH_CRED + "\t"):
            r = rig.use("alpha", cred=bad)
            self.assertNotEqual(r.status // 100, 2, bad)
        r = pk.uhttp(rig.data("alpha"), "GET", "/api/x", [("X-Pantheon-Cred", pk.API), ("X-Pantheon-Cred", SSH_CRED)],
                     host=rig.host_hdr)
        self.assertNotEqual(r.status // 100, 2)
        self.assertEqual(rig.upstream.requests, [])
        self.assertEqual(self.remote.recv_entries(), [])

    def test_credential_grant_for_the_ssh_credential_is_template_only(self):
        rig = self.rig()
        self.assertErr(rig.grant("alpha", SSH_CRED, 60), 403, "template_only")
        self.assertEqual(rig.audit("grant_issued"), [])
        self.assertEqual(rig.ctl("alpha", "GET", "/v1/grants").status, 200)
        self.assertNotIn(SSH_CRED, rig.ctl("alpha", "GET", "/v1/grants").text())


class LoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        kit.require_tools()
        cls.root = kit.new_root("cptl")
        key = kit.TestKey(cls.root / "k")
        other = kit.TestKey(cls.root / "o")
        cls.remote = types.SimpleNamespace(
            host="localhost", port=2222, user="git",
            host_key_lines=[" ".join(key.pub.split()[:2])], other_host_key_lines=[" ".join(other.pub.split()[:2])])

    @classmethod
    def tearDownClass(cls):
        kit.rmtree(cls.root)

    def load(self, mut=None, cred_mut=None, raw=None):
        d = Path(tempfile.mkdtemp(prefix="cpt-l-"))
        self.addCleanup(shutil.rmtree, d, True)
        cdict = {SSH_CRED: kit.ssh_cred_entry(), pk.API: pk.entry(port=443)}
        if cred_mut:
            cred_mut(cdict)
        pk.write_creds_file(d / "credentials.json", cdict)
        creds = cp.load_credentials(d / "credentials.json")
        doc = kit.templates_doc(self.remote, "tmp/cptl/r.git")
        if mut:
            mut(doc)
        (d / "templates.json").write_text(raw if raw is not None else json.dumps(doc))
        return ct.load_templates(d / "templates.json", creds)

    def refuse(self, mut=None, **kw):
        with self.assertRaises(cp.PolicyError):
            self.load(mut, **kw)

    def test_reference_document_loads_and_get_finds_templates(self):
        ts = self.load()
        for t in (LS, FETCH, PUSH, PUSH_NEW, PUSH_PUB):
            self.assertIsNotNone(ts.get(t), t)
        self.assertIsNone(ts.get("tmpl:repo/absent"))
        self.assertIsNone(ts.get(SSH_CRED))

    def test_above_bar_template_without_operator_approval_does_not_load(self):
        def drop(doc):
            del doc["templates"][PUSH_PUB]["operator_approval"]
        self.refuse(drop)
        for bad in ("", "   ", None, 5, [], ["TG 1"], {}):
            self.refuse(lambda d, b=bad: d["templates"][PUSH_PUB].__setitem__("operator_approval", b))
        for asset in cp.ASSETS:
            def unbounded(doc, a=asset):
                doc["templates"][PUSH]["blast_radius"][a] = "unbounded"
            self.refuse(unbounded)
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("always_ask", True))
        ok = self.load(lambda d: d["templates"][PUSH].update(always_ask=True, operator_approval="TG 13401"))
        self.assertIsNotNone(ok.get(PUSH))

    def test_ssh_credential_load_rules(self):
        for extra in ({"inject": {"header": "Authorization", "format": "{value}"}},
                      {"destinations": [{"host": "x.test", "port": 22, "methods": ["GET"], "path_prefixes": ["/"]}]},
                      {"kind": "bogus"}, {"kind": ""}, {"kind": ["ssh-private-key"]}):
            with self.assertRaises(cp.PolicyError, msg=extra):
                self.load(cred_mut=lambda c, e=extra: c[SSH_CRED].update(e))
        self.load(cred_mut=lambda c: c[SSH_CRED].update(kind="ssh-private-key"))

    def test_template_binding_rules(self):
        def http_cred(doc):
            doc["templates"][PUSH]["cred"] = pk.API
        self.refuse(http_cred)
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("cred", "cred:git/absent"))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("remote", "absent-remote"))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("eligible_seats", ["alpha", "gamma"]))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("max_ttl_s", 14401))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("timeout_s", 601))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("timeout_s", 0))
        self.refuse(lambda d: d["templates"][FETCH].__setitem__("max_bundle_bytes", 64 * 1024 * 1024 + 1))
        self.refuse(lambda d: d["templates"][LS].__setitem__("allow_create", True))
        self.refuse(lambda d: d["templates"][PUSH].__setitem__("allow_create", "yes"))
        self.refuse(lambda d: d["templates"][PUSH].pop("cred"))
        self.refuse(lambda d: d["templates"][PUSH].pop("kind"))

    def test_there_is_no_kind_or_field_that_runs_a_supplied_command(self):
        for kind in ("git-ssh-exec", "shell", "command", "ssh", "git", "", None, 5, "git-ssh-push ", "GIT-SSH-PUSH"):
            self.refuse(lambda d, k=kind: d["templates"][PUSH].__setitem__("kind", k))
        for field in ("command", "argv", "args", "env", "ssh_options", "script", "pre_hook", "shell", "git_config"):
            self.refuse(lambda d, f=field: d["templates"][PUSH].__setitem__(f, ["touch", "x"]))

    def test_template_id_grammar(self):
        ok = "tmpl:" + "a" * 48 + "/" + "b" * 48
        self.load(lambda d: d["templates"].__setitem__(ok, dict(d["templates"][LS])))
        for bad in ("tmpl:Repo/x", "tmpl:repo", "tmpl:repo/", "cred:repo/x", "tmpl:repo/x y", "tmpl:repo/..",
                    "tmpl:" + "a" * 49 + "/x", "tmpl:repo/-x", "tmpl:-r/x", "tmpl:repo/x/y", "tmpl:repo/x;ls", "",
                    "tmpl:repo/é", "tmpl:repo/x\n", "TMPL:repo/x", "tmpl:repo/_x"):
            self.refuse(lambda d, b=bad: d["templates"].__setitem__(b, dict(d["templates"][LS])))

    def test_remote_validation(self):
        r = lambda d: d["remotes"][REMOTE_ID]  # noqa: E731
        cases = {"host": ["127.0.0.1", "::1", "[::1]", "LOCALHOST", "localhost.", "credproxy.invalid", "", "a b",
                          "0x7f.1", "2130706433", "a..b", "-a.test", 5, None, "host:22", "h@st"],
                 "port": [0, 65536, -1, "22", True, None, 22.5],
                 "user": ["Root", "-x", "a b", "", "x" * 33, "1abc", "a;b", None, 5],
                 "path": ["/abs", "a/../b", "..", "a//b", "-x", "a:b", "", "a b", "a;b", "a\nb", "x" * 201, "a\\b",
                          None, 5, "a$(x)", "a`x`", "a'b"],
                 "host_keys": [[], "ssh-ed25519 AAAA", ["ssh-bogus AAAAC3Nza"], ["ssh-ed25519"], ["ssh-ed25519 !!!"],
                               [""], [5], None, [self.remote.host_key_lines[0] + "\nssh-ed25519 AAAA"]]}
        for field, vals in cases.items():
            for v in vals:
                with self.assertRaises(cp.PolicyError, msg=(field, v)):
                    self.load(lambda d, f=field, x=v: r(d).__setitem__(f, x))
        self.refuse(lambda d: r(d).pop("host_keys"))
        self.refuse(lambda d: d.__setitem__("remotes", {}))

    def test_allowed_refs_grammar(self):
        for bad in ([], "main", ["ag*"], ["a/**"], ["a*b"], ["-x"], ["../x"], ["main", ""], ["a//b"], ["x.lock"],
                    [1], None, ["a/.b"], ["a b"], ["a;b"], ["main\n"], ["@{x}"], ["x" * 201]):
            self.refuse(lambda d, b=bad: d["templates"][PUSH].__setitem__("allowed_refs", b))
        for good in (["*"], ["a/*/b"], ["main", "agent/*"], ["release/*", "main"]):
            self.assertIsNotNone(self.load(lambda d, g=good: d["templates"][PUSH].__setitem__("allowed_refs", g)).get(PUSH))

    def test_blast_radius_must_declare_all_six_assets_with_known_values(self):
        self.refuse(lambda d: d["templates"][LS]["blast_radius"].pop("uptime"))
        self.refuse(lambda d: d["templates"][LS]["blast_radius"].__setitem__("extra", "none"))
        self.refuse(lambda d: d["templates"][LS]["blast_radius"].__setitem__("home", "maybe"))
        self.refuse(lambda d: d["templates"][LS].pop("blast_radius"))

    def test_document_level_failures_and_all_or_nothing(self):
        self.refuse(raw="not json")
        self.refuse(raw="[]")
        self.refuse(raw="")
        self.refuse(raw='{"schema":"pantheon-credproxy-templates/v1","schema":"x","remotes":{},"templates":{}}')
        self.refuse(lambda d: d.__setitem__("schema", "pantheon-credproxy-templates/v2"))
        self.refuse(lambda d: d.pop("remotes"))
        self.refuse(lambda d: d.pop("templates"))
        self.refuse(lambda d: d["templates"].__setitem__("tmpl:repo/zz", {"kind": "git-ssh-push"}))
        self.refuse(lambda d: d["templates"].__setitem__("tmpl:repo/zz", "nope"))
        self.refuse(raw=json.dumps(kit.templates_doc(self.remote, "tmp/x.git")) + " trailing")
        d = Path(tempfile.mkdtemp(prefix="cpt-l-"))
        self.addCleanup(shutil.rmtree, d, True)
        creds = cp.load_credentials(pk.write_creds_file(d / "c.json", {SSH_CRED: kit.ssh_cred_entry()}))
        with self.assertRaises(cp.PolicyError):
            ct.load_templates(d / "missing.json", creds)


# ======================================================================== 8. push safety

class PushSafetyTests(Base):
    def setUp(self):
        super().setUp()
        self.r = self.rig(LS, FETCH, PUSH, PUSH_NEW, shims=("git",))

    def landed(self, branch="main"):
        return kit.remote_refs(self.bare).get(f"refs/heads/{branch}")

    def test_fast_forward_push_lands_and_returns_the_new_ref(self):
        p, new, _, _ = self.make_push()
        r = self.r.run("alpha", PUSH, p)
        self.assertEqual(r.status, 200, r.raw[:400])
        j = r.json()
        self.assertEqual((j["status"], j["template"], j["refs"]), ("ok", PUSH, {"refs/heads/main": new}))
        self.assertRegex(j["run_id"], r"^x_[0-9a-f]{24}$")
        self.assertEqual(self.landed(), new)
        self.assertEqual(self.remote.recv_entries()[-1]["cmd"].split()[0], "git-receive-pack")
        self.assertEqual(kit.git("fsck", "--strict", cwd=self.bare).returncode, 0)

    def test_push_without_old_is_allowed_for_an_existing_branch(self):
        p, new, _, _ = self.make_push(old=False)
        self.assertNotIn("old", p)
        self.assertEqual(self.r.run("alpha", PUSH, p).status, 200)
        self.assertEqual(self.landed(), new)

    def test_non_fast_forward_is_rejected_and_the_remote_is_unchanged(self):
        p, _, _, _ = self.make_push(old=False)
        moved = self.advance_remote()
        r = self.r.run("alpha", PUSH, p)
        self.assertErr(r, 409, "non_fast_forward")
        self.assertEqual(self.landed(), moved)

    def test_rewritten_history_is_non_fast_forward_even_with_the_right_old(self):
        clone = self.new_clone()
        kit.git("reset", "-q", "--hard", "HEAD~1", cwd=clone)
        parent = kit.rev_parse(clone, "HEAD")
        new = kit.commit(clone, "rewrite")
        data = kit.make_bundle(clone, "HEAD", exclude=[parent])
        r = self.r.run("alpha", PUSH, {"branch": "main", "new": new, "old": self.shas["main"], "bundle": kit.b64(data)})
        self.assertErr(r, 409, "non_fast_forward")
        self.assertEqual(self.landed(), self.shas["main"])

    def test_old_mismatch_is_rejected(self):
        p, _, _, _ = self.make_push()
        p["old"] = "b" * 40
        self.assertErr(self.r.run("alpha", PUSH, p), 409, "non_fast_forward")
        p["old"] = kit.rev_parse(self.bare, "refs/heads/main~1")
        self.assertErr(self.r.run("alpha", PUSH, p), 409, "non_fast_forward")
        self.assertEqual(self.landed(), self.shas["main"])

    def test_there_is_no_force_delete_or_mirror_path(self):
        p, new, _, _ = self.make_push()
        for extra in ({"force": True}, {"delete": True}, {"mirror": True}, {"prune": True}, {"all": True}, {"tags": True}):
            self.assertErr(self.r.run("alpha", PUSH, dict(p, **extra)), 400, "bad_param")
        for newv in ("0" * 40,):                                    # the null sha is how git deletes a ref
            r = self.r.run("alpha", PUSH, dict(p, new=newv))
            self.assertIn(code(r), ("bad_param", "bundle_invalid"))
        for branch in ("+main", ":main", "main:main", "+refs/heads/main"):
            self.assertErr(self.r.run("alpha", PUSH, dict(p, branch=branch)), 400, "bad_param")
        self.assertEqual(self.landed(), self.shas["main"])
        self.assertNoPush()
        self.assertEqual(self.r.run("alpha", PUSH, p).status, 200)
        for c in self.git_calls():
            for a in c["argv"]:
                self.assertFalse(a.startswith("+") or a in BAD_FLAGS or a.startswith(":"), c["argv"])
            if subcmd(c["argv"]) == "push":
                self.assertTrue([a for a in c["argv"] if a == f"{new}:refs/heads/main"], c["argv"])

    def test_branch_creation_needs_allow_create(self):
        p, new, _, _ = self.make_push(branch="agent/fresh", old=False)
        r = self.r.run("alpha", PUSH, p)
        self.assertIn(code(r), ("ref_denied", "bad_param"), r.raw[:200])
        self.assertIsNone(self.landed("agent/fresh"))
        self.assertNoPush()
        r = self.r.run("alpha", PUSH_NEW, p)
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(self.landed("agent/fresh"), new)
        self.assertEqual(r.json()["refs"], {"refs/heads/agent/fresh": new})

    def test_old_given_for_a_branch_that_does_not_exist_is_refused(self):
        p, _, _, _ = self.make_push(branch="agent/ghost", old=False)
        p["old"] = self.shas["main"]
        r = self.r.run("alpha", PUSH_NEW, p)
        self.assertIn(code(r), ("non_fast_forward", "bad_param", "ref_denied"))
        self.assertIsNone(self.landed("agent/ghost"))

    def test_unpushed_objects_from_a_refused_push_never_reach_another_seats_fetch(self):
        self.r.grant_template_ok("beta", FETCH, H)
        p, evil, _, _ = self.make_push(old=False)
        self.advance_remote()
        self.assertErr(self.r.run("alpha", PUSH, p), 409, "non_fast_forward")
        f = self.r.run("beta", FETCH, {"branches": ["main"], "haves": []})
        self.assertEqual(f.status, 200)
        bundle = self.tmp / "beta.bundle"
        bundle.write_bytes(base64.b64decode(f.json()["bundle_b64"]))
        scratch = self.tmp / "beta.git"
        kit.git("init", "-q", "--bare", str(scratch))
        kit.git("bundle", "unbundle", str(bundle), cwd=scratch)
        self.assertFalse(kit.has_object(scratch, evil))
        mirror = Path(self.r.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        self.assertEqual([x for x in kit.remote_refs(mirror) if x.startswith("refs/incoming/")], [])

    def test_a_refused_push_cannot_be_republished_by_another_seat_via_a_prerequisite(self):
        """S1 / R13: alpha's push is refused after import; beta names alpha's sha as a prerequisite."""
        self.r.grant_template_ok("beta", PUSH_NEW, H)
        p, alpha_new, _, _ = self.make_push(old=False)
        self.advance_remote()
        self.assertErr(self.r.run("alpha", PUSH, p), 409, "non_fast_forward")
        self.assertFalse(kit.has_object(self.bare, alpha_new), "sanity: the refused commit is not on the remote")
        started = self.r.audit("run_started")
        self.assertIn(alpha_new, [v for rec in started for v in flatten(rec["params"])],
                      "the refused sha is readable from the audit log (the attacker's source)")
        bclone = self.new_clone()
        tree = kit.git("rev-parse", "HEAD^{tree}", cwd=bclone).stdout.decode().strip()
        raw = (f"tree {tree}\nparent {alpha_new}\nauthor a <a@x> 1700000000 +0000\n"
               f"committer a <a@x> 1700000000 +0000\n\nrepublish\n").encode()
        child = kit.git("hash-object", "-t", "commit", "-w", "--literally", "--stdin", cwd=bclone,
                        input=raw).stdout.decode().strip()
        pack = kit.git("pack-objects", "--stdout", cwd=bclone, input=(child + "\n").encode()).stdout
        bundle = b"# v2 git bundle\n-" + alpha_new.encode() + b" x\n" + child.encode() + b" refs/heads/x\n\n" + pack
        r = self.r.run("beta", PUSH_NEW, {"branch": "agent/exfil", "new": child, "bundle": kit.b64(bundle)})
        self.assertNotEqual(r.status, 200, r.raw[:300])
        self.assertIn(code(r), ("bundle_prereq_missing", "bundle_invalid", "non_fast_forward", "ref_denied"), r.raw[:300])
        self.assertFalse(kit.has_object(self.bare, alpha_new), "alpha's refused objects reached the remote")
        self.assertFalse(kit.has_object(self.bare, child))
        self.assertIsNone(self.landed("agent/exfil"))
        mirror = Path(self.r.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        self.assertFalse(kit.has_object(mirror, alpha_new), "refused objects stayed in the shared mirror")

    def test_incoming_refs_are_deleted_after_success_and_after_failure(self):
        mirror = Path(self.r.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        p, _, _, _ = self.make_push()
        self.assertEqual(self.r.run("alpha", PUSH, p).status, 200)
        p2, _, _, _ = self.make_push(old=False)
        p2["old"] = self.shas["main"]
        self.assertErr(self.r.run("alpha", PUSH, p2), 409, "non_fast_forward")
        self.assertEqual([x for x in kit.remote_refs(mirror) if x.startswith("refs/incoming/")], [])

    def test_bundle_with_a_missing_prerequisite_is_409_and_a_full_bundle_then_succeeds(self):
        clone = self.new_clone()
        unpushed = kit.commit(clone, "local only")
        new = kit.commit(clone, "on top")
        thin = kit.make_bundle(clone, "HEAD", exclude=[unpushed])
        r = self.r.run("alpha", PUSH, {"branch": "main", "new": new, "old": self.shas["main"], "bundle": kit.b64(thin)})
        self.assertErr(r, 409, "bundle_prereq_missing")
        self.assertEqual(self.landed(), self.shas["main"])
        full = kit.make_bundle(clone, "HEAD", exclude=[self.shas["main"]])
        r = self.r.run("alpha", PUSH, {"branch": "main", "new": new, "old": self.shas["main"], "bundle": kit.b64(full)})
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(self.landed(), new)

    def test_garbage_truncated_and_wrong_version_bundles_are_bundle_invalid(self):
        p, new, clone, data = self.make_push()
        cases = {"garbage": b"this is not a bundle", "header-only": b"# v2 git bundle\n", "junk-after-header":
                 b"# v2 git bundle\n" + new.encode() + b" refs/bundle/tip\n\nPACKjunk", "truncated": data[:len(data) // 2],
                 "v3": data.replace(b"# v2 git bundle", b"# v3 git bundle", 1), "empty-pack": b"# v2 git bundle\n\n",
                 "nul": b"\x00" * 64, "bit-flip": data[:-20] + bytes(b ^ 0xFF for b in data[-20:])}
        for name, blob in cases.items():
            r = self.r.run("alpha", PUSH, dict(p, bundle=kit.b64(blob)))
            self.assertRefused(r, "bundle_invalid", name)
        for junk in ("!!!!", "not base64 at all", "AA", "====", "\n"):
            r = self.r.run("alpha", PUSH, dict(p, bundle=junk))
            self.assertIn(code(r), ("bad_param", "bundle_invalid"), junk)
        self.assertEqual(self.landed(), self.shas["main"])
        self.assertNoPush()

    def test_new_must_be_in_the_bundle(self):
        p, new, _, _ = self.make_push()
        for other in (self.shas["main"], "c" * 40, kit.rev_parse(self.bare, "refs/heads/agent/x")):
            self.assertRefused(self.r.run("alpha", PUSH, dict(p, new=other)), ("bundle_invalid", "non_fast_forward"), other)
        self.assertEqual(self.landed(), self.shas["main"])

    def test_oversized_bundle_is_refused_before_the_remote_is_touched(self):
        def small(doc):
            doc["templates"][PUSH]["max_bundle_bytes"] = 2048
        rig = self.rig(PUSH, tweak_templates=small)
        clone = self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        (clone / "big").write_bytes(os.urandom(8000))
        kit.git("add", "big", cwd=clone)
        kit.git("commit", "-q", "-m", "big", cwd=clone)
        data = kit.make_bundle(clone, "HEAD", exclude=[base])
        self.assertGreater(len(data), 2048)
        r = rig.run("alpha", PUSH, {"branch": "main", "new": kit.rev_parse(clone, "HEAD"), "bundle": kit.b64(data)})
        self.assertIn(code(r), ("bad_param", "bundle_invalid", "body_too_large"), r.raw[:200])
        self.assertIn(r.status, (400, 413))
        self.assertEqual(kit.remote_refs(self.bare), self.refs0)
        self.assertNoPush()

    def test_a_malformed_object_in_a_bundle_is_refused_by_the_runners_own_fsck(self):
        clone = self.new_clone()
        base = kit.rev_parse(clone, "HEAD")
        tree = kit.git("rev-parse", "HEAD^{tree}", cwd=clone).stdout.decode().strip()
        raw = f"tree {tree}\nparent {base}\n\nno author, no committer\n".encode()
        evil = kit.git("hash-object", "-t", "commit", "-w", "--literally", "--stdin", cwd=clone,
                       input=raw).stdout.decode().strip()
        data = kit.make_bundle(clone, evil, exclude=[base])
        r = self.r.run("alpha", PUSH, {"branch": "main", "new": evil, "old": base, "bundle": kit.b64(data)})
        self.assertErr(r, 400, "bundle_invalid")
        self.assertEqual(self.landed(), base)
        self.assertFalse(kit.has_object(self.bare, evil), "a malformed commit reached the remote")
        mirror = Path(self.r.runner_state_dir) / "mirrors" / f"{REMOTE_ID}.git"
        self.assertEqual([x for x in kit.remote_refs(mirror) if x.startswith("refs/incoming/")], [])
        self.r.grant_template_ok("beta", FETCH, H)
        f = self.r.run("beta", FETCH, {"branches": ["main"], "haves": []})
        scratch = self.tmp / "s.git"
        kit.git("init", "-q", "--bare", str(scratch))
        bf = self.tmp / "s.bundle"
        bf.write_bytes(base64.b64decode(f.json()["bundle_b64"]))
        kit.git("bundle", "unbundle", str(bf), cwd=scratch)
        self.assertFalse(kit.has_object(scratch, evil))

    def test_host_key_mismatch_is_run_failed_and_the_key_is_never_offered(self):
        rig = self.rig(LS, PUSH, pin="wrong")
        self.remote.reset_log()
        p, _, _, _ = self.make_push()
        for tmpl, params in ((LS, {}), (PUSH, p)):
            r = rig.run("alpha", tmpl, params)
            self.assertErr(r, 502, "run_failed")
            self.assertIn("stderr_tail", r.json())
            tail = r.json()["stderr_tail"]
            self.assertIn(tail, ctr.FAILURE_REASONS)                       # an enum member, no other text
            self.assertEqual(tail, "host_key_mismatch")
            self.assertEqual(kit.hits_in({"resp": r.raw}, self.patterns), [])
        self.assertEqual(self.remote.recv_entries(), [])
        self.assertEqual(self.remote.auth_events(), [], "the client authenticated to a host with the wrong key")
        self.assertEqual(kit.remote_refs(self.bare), self.refs0)
        self.assertEqual(rig.audit("run_finished")[-1]["pushed"] if "pushed" in rig.audit("run_finished")[-1] else None, None)
        self.assertNoLeak(rig)

    def test_ls_remote_filters_to_allowed_refs_and_fetch_returns_requested_branches_only(self):
        r = self.r.run("alpha", LS, {})
        self.assertEqual(r.status, 200, r.raw[:300])
        self.assertEqual(r.json()["refs"], {"refs/heads/main": self.shas["main"], "refs/heads/agent/x": self.shas["agent/x"]})
        self.assertNotIn("release/1", r.text())
        f = self.r.run("alpha", FETCH, {"branches": ["main"], "haves": []})
        self.assertEqual(f.status, 200)
        self.assertEqual(f.json()["refs"], {"refs/heads/main": self.shas["main"]})
        data = base64.b64decode(f.json()["bundle_b64"])
        scratch = self.tmp / "f.git"
        kit.git("init", "-q", "--bare", str(scratch))
        self.assertEqual(kit.verify_bundle(scratch, data).returncode, 0)
        bf = self.tmp / "f.bundle"
        bf.write_bytes(data)
        heads = kit.git("bundle", "list-heads", str(bf), cwd=scratch).stdout.decode()
        self.assertIn(self.shas["main"], heads)
        self.assertNotIn(self.shas["agent/x"], heads.replace(self.shas["main"], ""))

    def test_fetch_with_haves_excludes_known_objects_and_ignores_unknown_ones(self):
        clone = self.new_clone()
        tip = self.advance_remote()
        f = self.r.run("alpha", FETCH, {"branches": ["main"], "haves": [self.shas["main"], "d" * 40]})
        self.assertEqual(f.status, 200, f.raw[:300])
        data = base64.b64decode(f.json()["bundle_b64"])
        self.assertEqual(kit.verify_bundle(clone, data).returncode, 0)
        self.assertEqual(f.json()["refs"], {"refs/heads/main": tip})
        bf = self.tmp / "h.bundle"
        bf.write_bytes(data)
        kit.git("fetch", "-q", str(bf), "refs/heads/main:refs/remotes/origin/fetched", cwd=clone)
        self.assertEqual(kit.rev_parse(clone, "refs/remotes/origin/fetched"), tip)

    def test_fetch_bundle_over_max_bundle_bytes_is_output_too_large(self):
        def small(doc):
            doc["templates"][FETCH]["max_bundle_bytes"] = 4096
        rig = self.rig(FETCH, tweak_templates=small)
        c = self.new_clone()
        (c / "big").write_bytes(os.urandom(60000))
        kit.git("add", "big", cwd=c)
        kit.git("commit", "-q", "-m", "big", cwd=c)
        kit.git("push", "-q", str(self.bare), "HEAD:refs/heads/main", cwd=c)
        r = rig.run("alpha", FETCH, {"branches": ["main"], "haves": []})
        self.assertErr(r, 502, "output_too_large")
        self.assertNotIn("bundle_b64", r.json())

    def test_run_result_audit_shape_for_fetch_and_ls(self):
        self.r.run("alpha", LS, {})
        self.r.run("alpha", FETCH, {"branches": ["main", "agent/x"], "haves": [self.shas["main"]]})
        fins = self.r.audit("run_finished")
        self.assertEqual([f["kind"] for f in fins], ["git-ssh-ls-remote", "git-ssh-fetch"])
        vals = list(flatten(fins[1]["params"]))
        self.assertTrue({"main", "agent/x", self.shas["main"]} <= set(vals), vals)
        for f in fins:
            self.assertEqual((f["status"], f["error"], f["git_exit"]), (200, None, 0))
            self.assertFalse(f.get("pushed"))


if __name__ == "__main__":
    unittest.main()
