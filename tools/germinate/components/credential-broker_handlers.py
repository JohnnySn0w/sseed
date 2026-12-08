"""credential-broker component: executor-side registration (ORG-107, ORG-080 §2; T-5092 tranche GG, retargeted by T-6597).

``OP_KINDS`` is literal data (read with ast.literal_eval): seat privilege, in the component's own
non-reserved ``credential-broker.attest`` class. The component has NO kind that touches
credential material; the only mutation is the engine's own attestation record.

``HANDLERS`` holds ONE handler, and it is SIMULATED (CI tier, nothing live): ``CredentialProxySim``
keeps OBSERVATIONS only, per the install recipe (tools/credential_proxy.install-recipe.md):

* the proxy, health per Recovery's ORG-107 steward ruling, over MANAGER fields (is-enabled /
  is-active, ActiveState, Result), never a socket-file existence check: BOTH socket units
  (``pantheon-credential-proxy.socket`` and ``pantheon-credential-proxy-admin.socket``) must be
  ENABLED and ACTIVE; the data socket (``/run/pantheon-credential-proxy/proxy.sock``) must be
  listening with owner ``pantheon-credproxy``, group ``pantheon-credproxy-clients``, mode 0660;
  the admin socket (``admin.sock``) root:root 0600; and the proxy SERVICE
  (``pantheon-credential-proxy.service``) must be NOT FAILED. ActiveState ``inactive`` and
  ``active`` are both healthy; ActiveState ``failed``, or a Result other than ``success`` (for
  example ``start-limit-hit``), refuses by the ``proxy-unit`` check. An idle socket-activated host
  (the service not yet started, ActiveState ``inactive``) is healthy BY DESIGN: the recipe's
  Steps 5-6 (tools/credential_proxy.install-recipe.md) start the units by hand to verify, stop them,
  and enable only the two socket units, so the service starts on the first connection. The service
  has no [Install] section, so it reads ``static`` and its enablement is NOT checked;
* OpenBao: ``openbao.service`` active, ``127.0.0.1:8200`` listening, and sys/health modeled as
  ``initialized`` and not ``sealed``. The mapping to tools/fleet_health.py's probe, which reads the
  HTTP status of ``/v1/sys/health``: 200 is initialized and unsealed (healthy), 503 is sealed, 501
  is uninitialized, and no answer is ``health: null`` (unreachable). The sim holds the decoded
  booleans, not the status code; the live handler (T-7227) decides how to observe it;
* the credentials JSON and seats JSON documents, which are NON-SECRET policy. Each observation
  writes them into a throwaway temp dir and parses them with the real, unchanged
  ``credential_proxy.load_credentials`` / ``load_seats``. A parse failure is the loader's own
  PolicyError reason. The report carries metadata only: per-check ok and detail, the sorted
  references with tier and kind, and the document sha256 digests.

A credentials document with no credential references is refused by the planner (nothing to
attest). This handler never constructs the proxy's OpenBao store, never reads an approle value, never reads
the systemd credential directory, and never opens a live proxy configuration file or the live
sockets. It imports nothing from the homegrown broker modules (retired by T-6597).

Observe-and-attest install (T-5947): the ``credential-broker.adopt-attest`` op carries the
evidence (``verify_rc``, ``report_sha256``, ``refs``, ``creds_sha256``, ``seats_sha256``) in ``desired``, so the
approved plan digest binds it and the receipt records it; its only mutation is the attestation
entry in this handler's state, and its inverse restores the prior entry. ``verify_operation``
compares the CURRENT evidence with the attested evidence and names the drifted keys. Dependency
satisfaction comes from run history, not the live host (``_dependency_standing`` /
``select_install_standing``, T-5954).

On a real host this refuses today: only this simulated handler exists, and it observes nothing live.

Simulated state::

    proxy:       {unit: {active_state, result}, socket_units: {data: {active, enabled}, admin: {active, enabled}},
                  data_socket: {present, owner, group, mode}, admin_socket: {...}}
    openbao:     {unit_active, listening, health: null | {initialized, sealed}}   (health null = unreachable)
    creds_doc:   null | str    (the non-secret credentials JSON text)
    seats_doc:   null | str    (the non-secret seats JSON text)
    attestation: null | {evidence key: str}
    group:       {present: bool, gid?: int}   (pantheon-credproxy-clients; CB1 verify, T-7822; default absent)
"""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from pathlib import Path

import yaml

from tools import credential_proxy as CP
from tools.persona_installer_contracts import MutationRecord, OperationEvidence, PreflightResult

OP_KINDS = {
    "credential-broker.adopt-attest": ("credential-broker.attest", "seat"),
    "credential-broker.attest-retire": ("credential-broker.attest", "seat"),
}

EVIDENCE_KEYS = ("verify_rc", "report_sha256", "refs", "creds_sha256", "seats_sha256")
DATA_SOCKET = ("pantheon-credproxy", "pantheon-credproxy-clients", "0660")
ADMIN_SOCKET = ("root", "root", "0600")


def _default_state():
    return {
        "proxy": {
            "unit": {"active_state": "inactive", "result": "success"},
            "socket_units": {"data": {"active": False, "enabled": False}, "admin": {"active": False, "enabled": False}},
            "data_socket": {"present": False},
            "admin_socket": {"present": False},
        },
        "openbao": {"unit_active": False, "listening": False, "health": None},
        "creds_doc": None,
        "seats_doc": None,
        "attestation": None,
        "group": {"present": False},
    }


def _sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _sha_text(text):
    return None if not isinstance(text, str) else hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canon(value):
    return json.dumps(value, sort_keys=True)


def _check(name, ok, detail):
    return {"check": name, "ok": bool(ok), "detail": detail}


def _d(value):
    """A dict view of a possibly malformed simulated observation (never raises)."""

    return value if isinstance(value, dict) else {}


SERVICE_HEALTHY_STATES = ("active", "inactive")


def _service_check(unit):
    """The proxy service is healthy unless failed: ActiveState active or inactive, Result success."""

    unit = _d(unit)
    state, result = unit.get("active_state"), unit.get("result")
    if state not in SERVICE_HEALTHY_STATES:
        return _check("proxy-unit", False, f"ActiveState={state!r}: not healthy (expected active or inactive; failed refuses)")
    if result != "success":
        return _check("proxy-unit", False, f"Result={result!r} (for example start-limit-hit): the service is not healthy")
    return _check("proxy-unit", True, f"{state} (not failed)")


def _socket_unit_check(name, unit):
    unit = _d(unit)
    ok = unit.get("active") is True and unit.get("enabled") is True
    return _check(name, ok, "enabled and active" if ok else f"enabled={unit.get('enabled') is True} active={unit.get('active') is True}")


def _socket_check(name, sock, expected):
    owner, group, mode = expected
    sock = _d(sock)
    if sock.get("present") is not True:
        return _check(name, False, "socket absent")
    got = (sock.get("owner"), sock.get("group"), sock.get("mode"))
    ok = got == expected
    return _check(name, ok, f"{owner}:{group} {mode}" if ok else f"expected {owner}:{group} {mode}, observed {got[0]}:{got[1]} {got[2]}")


def _openbao_health_check(health):
    if health is None:
        return _check("openbao-health", False, "unreachable")
    if not isinstance(health, dict):
        return _check("openbao-health", False, "malformed observation (not a mapping)")
    ok = health.get("initialized") is True and health.get("sealed") is False
    return _check("openbao-health", ok, "initialized and unsealed" if ok
                  else f"initialized={health.get('initialized') is True} sealed={health.get('sealed') is not False}")


def _parse_documents(creds_doc, seats_doc):
    """Parse the two non-secret documents with the real loaders, over a throwaway temp dir.

    Returns ``(creds_check, seats_check, refs)``; ``refs`` is ``[{ref, tier, kind}]`` sorted.
    """

    refs = []
    with tempfile.TemporaryDirectory(prefix="germinate-credproxy-") as tmp:
        root = Path(tmp)
        out = []
        for name, text, loader in (("creds-json", creds_doc, CP.load_credentials), ("seats-json", seats_doc, CP.load_seats)):
            if text is None:
                out.append((_check(name, False, "document not observed"), None))
                continue
            if not isinstance(text, str):
                out.append((_check(name, False, f"malformed observation (document is {type(text).__name__}, not text)"), None))
                continue
            path = root / f"{name}.json"
            path.write_text(text, encoding="utf-8")
            try:
                loaded = loader(path)
            except CP.PolicyError as exc:
                out.append((_check(name, False, f"PolicyError: {str(exc).replace(tmp, '<sim>')}"), None))
                continue
            out.append((_check(name, True, "valid"), loaded))
        (creds_check, creds), (seats_check, _seats) = out
        if creds is not None:
            refs = [{"ref": r, "tier": creds.get(r).tier, "kind": creds.get(r).kind} for r in creds.refs()]
    return creds_check, seats_check, refs


class CredentialProxySim:
    name = "credential-proxy-observation"
    kinds = frozenset(OP_KINDS)

    def __init__(self):
        self.state = _default_state()

    def report(self):
        """The metadata-only observation report: every check, plus the parsed references and digests."""

        proxy, bao = _d(self.state.get("proxy")), _d(self.state.get("openbao"))
        unit, socket_units = _d(proxy.get("unit")), _d(proxy.get("socket_units"))
        health = bao.get("health")
        creds_check, seats_check, refs = _parse_documents(self.state["creds_doc"], self.state["seats_doc"])
        checks = [
            _service_check(unit),
            _socket_unit_check("data-socket-unit", socket_units.get("data")),
            _socket_unit_check("admin-socket-unit", socket_units.get("admin")),
            _socket_check("data-socket", proxy.get("data_socket"), DATA_SOCKET),
            _socket_check("admin-socket", proxy.get("admin_socket"), ADMIN_SOCKET),
            _check("openbao-unit", bao.get("unit_active") is True, "active" if bao.get("unit_active") is True else "inactive"),
            _check("openbao-listening", bao.get("listening") is True,
                   "127.0.0.1:8200 listening" if bao.get("listening") is True else "127.0.0.1:8200 not listening"),
            _openbao_health_check(health),
            creds_check,
            seats_check,
        ]
        return {
            "checks": checks,
            "refs": refs,
            "creds_sha256": _sha_text(self.state["creds_doc"]),
            "seats_sha256": _sha_text(self.state["seats_doc"]),
        }

    @staticmethod
    def evidence_of(report):
        return {
            "verify_rc": "0" if all(c["ok"] for c in report["checks"]) else "1",
            "report_sha256": _sha(report),
            "refs": ",".join(sorted(r["ref"] for r in report["refs"])),
            "creds_sha256": report["creds_sha256"] or "none",
            "seats_sha256": report["seats_sha256"] or "none",
        }

    def evidence(self):
        return self.evidence_of(self.report())

    # --- EffectHandler -------------------------------------------------------

    def observe(self, component, scope):
        report = self.report()
        evidence = self.evidence_of(report)
        return {
            "verify": {"rc": int(evidence["verify_rc"]), "report": report},
            "evidence": evidence,
            "attestation": copy.deepcopy(self.state["attestation"]),
            "group": copy.deepcopy(_d(self.state.get("group"))),
        }

    def _drift(self, attested):
        current = self.evidence()
        return current, sorted(k for k in EVIDENCE_KEYS if current.get(k) != (attested or {}).get(k))

    @staticmethod
    def _result(op):
        if op.kind == "credential-broker.adopt-attest":
            return {k: op.desired[k] for k in EVIDENCE_KEYS}
        return None

    def preflight(self, op):
        if op.kind == "credential-broker.adopt-attest":
            current, drifted = self._drift(op.desired)
            ok = not drifted and current["verify_rc"] == "0"
            return PreflightResult(ok, self.name, "observation healthy and matches the planned evidence" if ok else f"evidence moved since plan: {drifted or ['verify_rc']}")
        ok = self.state["attestation"] is not None
        return PreflightResult(ok, self.name, "attestation present" if ok else "no attestation to retire")

    def rollback_intent(self, op):
        return MutationRecord(op.operation_id, op.kind, op.target, op.owner, True, {"slot": _canon(self.state["attestation"])}, _canon(self._result(op)))

    def execute(self, op):
        mutation = self.rollback_intent(op)
        self.state["attestation"] = self._result(op)
        return mutation, OperationEvidence(op.operation_id, op.layer, op.kind, True, f"simulated {op.kind}")

    def verify_operation(self, op):
        stored = self.state["attestation"]
        if op.kind == "credential-broker.attest-retire":
            ok = stored is None
            return OperationEvidence(op.operation_id, op.layer, op.kind, ok, "attestation retired" if ok else "attestation still present")
        if stored != self._result(op):
            return OperationEvidence(op.operation_id, op.layer, op.kind, False, "the recorded attestation is not this op's evidence")
        current, drifted = self._drift(stored)
        if drifted:
            return OperationEvidence(op.operation_id, op.layer, op.kind, False, f"drift from the attested evidence: {', '.join(drifted)} (verify_rc now {current['verify_rc']})")
        return OperationEvidence(op.operation_id, op.layer, op.kind, True, f"attested credential proxy and OpenBao observation rc 0 over {stored['refs']}")

    def can_rollback(self, mutation):
        current = _canon(self.state["attestation"])
        if current == mutation.before["slot"]:
            return PreflightResult(True, "not-applied", "attestation still at its preimage")
        owned = current == mutation.after_fingerprint
        return PreflightResult(owned, "owned" if owned else "drifted", "this op's record" if owned else "attestation moved since the op")

    def rollback_mutation(self, mutation):
        self.state["attestation"] = json.loads(mutation.before["slot"])

    def dump_state(self):
        return copy.deepcopy(self.state)

    def load_state(self, state):
        self.state = dict(_default_state(), **copy.deepcopy(dict(state)))  # malformed pieces are tolerated here and refused by name in report()


CLIENTS_GROUP = "pantheon-credproxy-clients"
MANIFEST = Path(__file__).with_name("host-substrate.manifest.yaml")


def declared_group_gid(manifest_path=MANIFEST):
    """The gid host-substrate.manifest.yaml declares for the clients group (the declared source)."""

    doc = yaml.safe_load(Path(manifest_path).read_text(encoding="utf-8"))
    gid = ((doc.get("groups") or {}).get(CLIENTS_GROUP) or {}).get("gid")
    if isinstance(gid, bool) or not isinstance(gid, int):
        raise ValueError(f"{CLIENTS_GROUP}: no integer gid declared in {Path(manifest_path).name}")
    return gid


def group_finding(group, expected_gid):
    """PURE: ``None`` when the observed group is present with the expected gid, else the breach message.

    Input is the observation dict plus the manifest gid, so a live (getent-backed) observation feeds it unchanged."""

    group = _d(group)
    if group.get("present") is not True:
        return f"group {CLIENTS_GROUP} is absent (expected gid {expected_gid})"
    gid = group.get("gid")
    if isinstance(gid, bool) or not isinstance(gid, int):
        return f"group {CLIENTS_GROUP} gid {gid!r} was not observed as an integer (expected {expected_gid})"
    if gid != expected_gid:
        return f"group {CLIENTS_GROUP} gid is {gid}, declared {expected_gid}"
    return None


def VERIFY(list_doc, observed, scope):  # noqa: N802 -- the engine's registration name (components.py)
    """Evaluate org.pantheon.credential-broker/v1 (CB1) over the observed group; any breach is unhealthy."""

    observation = (observed or {}).get(CredentialProxySim.name)
    if not isinstance(observation, dict) or "group" not in observation:
        raise ValueError("no credential-broker observation: could not ask")
    expected = declared_group_gid()
    results, bad = [], False
    for entry in list_doc.get("invariants") or []:
        iid = entry.get("id") if isinstance(entry, dict) else None
        if iid != "CB1-clients-group":
            results.append({"id": str(iid), "status": "alarm", "detail": "no evaluator for this invariant"})
            bad = True
            continue
        message = group_finding(observation["group"], expected)
        bad = bad or message is not None
        results.append({"id": iid, "status": "fail" if message else "pass",
                        "detail": message or f"group {CLIENTS_GROUP} present with the declared gid {expected}"})
    if not any(r["id"] == "CB1-clients-group" for r in results):  # never ready on a list that skipped CB1
        results.append({"id": "CB1-clients-group", "status": "alarm", "detail": "CB1 absent from the list: not evaluated"})
        bad = True
    return {"results": results, "state": "unhealthy" if bad else "ready"}


HANDLERS = [CredentialProxySim()]
