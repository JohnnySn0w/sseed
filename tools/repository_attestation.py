"""Operator-configured CI provenance verification for ORG-083 repository evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from subprocess import run
from typing import Any


GITHUB_ATTESTATION_TYPE = "github_slsa_provenance_v1"
GH_VERSION = "2.106.0"
SLSA_PROVENANCE = "https://slsa.dev/provenance/v1"
IN_TOTO_STATEMENT = "https://in-toto.io/Statement/v1"
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
MAX_BUNDLE_SIZE = 8 * 1024 * 1024
VERIFY_TIMEOUT = 30
SHA256_PATTERN = r"[0-9a-f]{64}"
REVISION_PATTERN = r"[0-9a-f]{40}"
REPO_PATTERN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
WORKFLOW_PATTERN = REPO_PATTERN + r"/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml"


class AttestationProfileError(ValueError):
    """A trusted profile file is invalid or unreadable."""


@dataclass(frozen=True)
class GitHubAttestationProfile:
    trust_root: str
    contract_repository: str
    github_repository: str
    signer_workflow: str
    signer_ref: str
    verifier_version: str
    executable: Path
    executable_sha256: str
    trusted_root_file: Path
    trusted_root_sha256: str


def load_attestation_profile(path: str | Path) -> GitHubAttestationProfile:
    """Read operator choices independently of any submitted evidence contract."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        keys = GitHubAttestationProfile.__dataclass_fields__.keys()
        if not isinstance(data, dict) or data.keys() != keys:
            raise ValueError("unexpected or missing profile fields")
        if any(not isinstance(value, str) or not value.strip() for value in data.values()):
            raise ValueError("profile fields must be non-empty strings")
        data["executable"] = Path(data["executable"])
        data["trusted_root_file"] = Path(data["trusted_root_file"])
        profile = GitHubAttestationProfile(**data)
        if not _valid_profile(profile):
            raise ValueError("invalid version, path, fingerprint, repository, or workflow")
        return profile
    except (OSError, ValueError) as exc:
        raise AttestationProfileError(f"cannot load attestation profile: {exc}") from exc


def _valid_profile(profile: GitHubAttestationProfile) -> bool:
    return (
        profile.verifier_version == GH_VERSION
        and profile.executable.is_absolute()
        and profile.trusted_root_file.is_absolute()
        and bool(re.fullmatch(SHA256_PATTERN, profile.executable_sha256))
        and bool(re.fullmatch(SHA256_PATTERN, profile.trusted_root_sha256))
        and bool(re.fullmatch(REPO_PATTERN, profile.github_repository))
        and bool(re.fullmatch(WORKFLOW_PATTERN, profile.signer_workflow))
        and bool(re.fullmatch(r"refs/[^@\s]+|" + REVISION_PATTERN, profile.signer_ref))
    )


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _verified_result_matches(
    result: Any,
    profile: GitHubAttestationProfile,
    digest: str,
    revision: str,
    invocation_uri: str,
) -> bool:
    verified = _object(_object(result).get("verificationResult"))
    statement = _object(verified.get("statement"))
    certificate = _object(_object(verified.get("signature")).get("certificate"))
    run_details = _object(_object(statement.get("predicate")).get("runDetails"))
    subjects = statement.get("subject")
    workflow_uri = f"https://github.com/{profile.signer_workflow}@{profile.signer_ref}"
    return (
        statement.get("_type") == IN_TOTO_STATEMENT
        and statement.get("predicateType") == SLSA_PROVENANCE
        and isinstance(subjects, list)
        and any(_object(_object(subject).get("digest")).get("sha256") == digest for subject in subjects)
        and certificate.get("issuer") == GITHUB_ISSUER
        and certificate.get("sourceRepositoryURI") == f"https://github.com/{profile.github_repository}"
        and certificate.get("sourceRepositoryDigest") == revision
        and certificate.get("buildSignerURI") == workflow_uri
        and _object(run_details.get("builder")).get("id") == workflow_uri
        and certificate.get("runInvocationURI") == invocation_uri
        and _object(run_details.get("metadata")).get("invocationId") == invocation_uri
    )


def _run_verifier(
    profile: GitHubAttestationProfile,
    revision: str,
    artifact_bytes: bytes,
    bundle_bytes: bytes,
) -> list[Any]:
    if not profile.executable.is_file() or not profile.trusted_root_file.is_file():
        return []
    with profile.executable.open("rb") as stream:
        executable_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    root_bytes = profile.trusted_root_file.read_bytes()
    if (
        executable_digest != profile.executable_sha256
        or hashlib.sha256(root_bytes).hexdigest() != profile.trusted_root_sha256
    ):
        return []
    with tempfile.TemporaryDirectory(prefix="org083-attestation-") as temporary:
        directory = Path(temporary)
        artifact, bundle, root = (directory / name for name in ("artifact", "bundle.jsonl", "root.jsonl"))
        artifact.write_bytes(artifact_bytes)
        bundle.write_bytes(bundle_bytes)
        root.write_bytes(root_bytes)
        environment = {
            "PATH": os.defpath,
            "HOME": temporary,
            "GH_CONFIG_DIR": temporary,
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
        }
        result = run(
            [
                str(profile.executable), "attestation", "verify", str(artifact),
                "--repo", profile.github_repository, "--signer-workflow", profile.signer_workflow,
                "--source-digest", revision, "--custom-trusted-root", str(root),
                "--predicate-type", SLSA_PROVENANCE, "--cert-oidc-issuer", GITHUB_ISSUER,
                "--bundle", str(bundle), "--format", "json",
            ],
            cwd=temporary, env=environment, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", timeout=VERIFY_TIMEOUT, check=False,
        )
    if result.returncode:
        return []
    verified = json.loads(result.stdout)
    return verified if isinstance(verified, list) else []


def verify_github_attestation(
    evidence: Any,
    artifact_bytes: bytes,
    *,
    profile: GitHubAttestationProfile,
    digest: str,
    revision: Any,
    repository: Any,
) -> bool:
    """Verify staged artifact bytes and compare the claims gh authenticated."""
    if (
        not _valid_profile(profile)
        or repository != profile.contract_repository
        or not isinstance(revision, str)
        or not re.fullmatch(REVISION_PATTERN, revision)
        or not isinstance(digest, str)
        or not re.fullmatch(SHA256_PATTERN, digest)
        or hashlib.sha256(artifact_bytes).hexdigest() != digest
    ):
        return False
    claim = _object(evidence)
    if (
        claim.keys() != {"type", "trust_root", "subject_digest", "payload"}
        or claim["type"] != GITHUB_ATTESTATION_TYPE
        or claim["trust_root"] != profile.trust_root
        or claim["subject_digest"] != digest
    ):
        return False
    payload = _object(claim["payload"])
    if payload.keys() != {"run_id", "run_attempt", "bundle"}:
        return False
    run_id, run_attempt, bundle = payload["run_id"], payload["run_attempt"], payload["bundle"]
    if (
        type(run_id) is not int or not 0 < run_id < 2**63
        or type(run_attempt) is not int or not 0 < run_attempt < 2**63
        or not isinstance(bundle, dict)
    ):
        return False
    invocation_uri = f"https://github.com/{profile.github_repository}/actions/runs/{run_id}/attempts/{run_attempt}"
    try:
        bundle_bytes = (json.dumps(bundle, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(bundle_bytes) > MAX_BUNDLE_SIZE:
            return False
        results = _run_verifier(profile, revision, artifact_bytes, bundle_bytes)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        return False
    return any(_verified_result_matches(item, profile, digest, revision, invocation_uri) for item in results)
