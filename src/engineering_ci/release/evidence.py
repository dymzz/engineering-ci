"""Read-only Release evidence verification and published Release observation.

Canonical home of ``REL.evidence:read_original_release_evidence`` and
``REL.evidence:read_published_release`` as well as the single-read local
evidence/facts verifier. Separating read-only observation from
``release.publishing`` breaks the historical ``manifest`` <-> ``publishing``
cycle (SCC3) and lets ``security_policy`` consume previously published release
proofs without depending on publication write operations.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .. import dependency_security, pytest_contracts
from .._io import ReadContract, observe_bytes
from ..github_cli import ApiError, GitHub
from . import manifest as release_manifest
from . import version as release_version
from .registry import DAGGER_POLICY_CHECKS, REQUIRED_TOOLS

SHA = re.compile(r"^[0-9a-f]{40}$")
SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024
MAX_RELEASE_ASSET_BYTES = 1024 * 1024
MAX_REMOTE_METADATA_BYTES = 1024 * 1024
MANIFEST_ASSET_NAME = "release-manifest.json"
SecurityEvidenceFormat = Literal["current_bundle", "legacy_report_only"]
_SECURITY_EVIDENCE_FORMATS = frozenset({"current_bundle", "legacy_report_only"})


class ReleaseAssetTrustError(ValueError):
    """A Release or its uploaded assets failed read-only trust verification."""


@dataclass(frozen=True, slots=True)
class VerifiedReleaseInputs:
    """Single-read validated local release evidence directory observation."""

    pytest_report: dict[str, Any]
    security_report: dict[str, Any]
    core_coverage: dict[str, Any]
    file_digests: dict[str, str]


@dataclass(frozen=True, slots=True)
class OriginalReleaseEvidence:
    """Verified provider observation of an original Release Run attempt."""

    schema_version: int
    repository: str
    tag: str
    head_sha: str
    mode: Literal["validation", "publication"]
    run_id: int
    run_attempt: int
    manifest: dict[str, Any]
    canonical_sha256: str
    raw_sha256: str | None
    artifact_digests_complete: bool
    missing_artifact_digests: tuple[str, ...]
    jobs: tuple[dict[str, Any], ...]
    artifacts: tuple[dict[str, Any], ...]
    verification_mode: Literal["validation", "publication", "historical_attempt"]


@dataclass(frozen=True, slots=True)
class PublishedReleaseAsset:
    """Verified read-only bytes of one uploaded GitHub Release asset."""

    asset_id: int
    name: str
    size: int
    state: str
    digest: str | None
    raw_bytes: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class PublishedReleaseEvidence:
    """Verified read-only observation of an existing GitHub Release."""

    status: Literal["published", "draft"]
    repository: str
    tag: str
    commit_sha: str
    release_id: int
    release_url: str
    html_url: str
    manifest: dict[str, Any] | None
    manifest_canonical_sha256: str | None
    manifest_raw_sha256: str | None
    original_evidence: OriginalReleaseEvidence | None
    assets: dict[str, PublishedReleaseAsset]
    version_metadata: release_version.VersionMetadataSnapshot


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key in release evidence")
        result[key] = value
    return result


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite number in release evidence")
    return value


def _read_bounded_bytes(
    path: Path, oversized_error: str, *, max_bytes: int = MAX_EVIDENCE_BYTES
) -> tuple[bytes, str]:
    observed = observe_bytes(path, ReadContract(max_bytes=max_bytes))
    if observed.status == "oversized":
        raise ValueError(oversized_error)
    raw = observed.require_bytes()
    return raw, observed.sha256 or hashlib.sha256(raw).hexdigest()


def _read_evidence_text(path: Path, oversized_error: str) -> tuple[str, str]:
    raw, digest = _read_bounded_bytes(path, oversized_error)
    return raw.decode("utf-8"), digest


def read_json(path: Path) -> Any:
    """Read one bounded strict JSON file (object or list root, no duplicates/NaN)."""
    text, _ = _read_evidence_text(Path(path), "Release evidence exceeds limit")
    return json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )


def _pytest_junit_gate(xml_text: str) -> dict[str, Any]:
    """Return JUnit counts and status from the shared library contract."""
    if not xml_text.strip():
        raise ValueError("Pytest evidence missing, inconsistent, or duplicated")
    try:
        root = ET.fromstring(xml_text)
        _, counts = pytest_contracts.parse_junit_suites_and_counts(root)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError(
            "Pytest evidence missing, inconsistent, or duplicated"
        ) from exc
    return {
        "report_available": True,
        "status": pytest_contracts.native_pytest_status(0, counts),
        "counts": counts,
    }


def read_release_inputs(
    directory: Path,
    *,
    root: Path | None = None,
    lock_sha256: str | None = None,
    security_evidence_format: SecurityEvidenceFormat = "current_bundle",
) -> VerifiedReleaseInputs:
    """Validate and return local release evidence files using a single read per file."""
    if security_evidence_format not in _SECURITY_EVIDENCE_FORMATS:
        raise ValueError("Invalid security evidence format")
    base = Path(directory)
    digests: dict[str, str] = {}

    pytest_dir = base / "pytest"
    if pytest_contracts.recorded_pytest_exit_code(pytest_dir) != 0:
        raise ValueError("Original pytest execution failed")
    report_text, digests["pytest/report.json"] = _read_evidence_text(
        pytest_dir / "report.json", "Release evidence exceeds limit"
    )
    report = json.loads(
        report_text,
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )
    junit_text, digests["pytest/junit.xml"] = _read_evidence_text(
        pytest_dir / "junit.xml", "Release evidence exceeds limit"
    )
    parsed = _pytest_junit_gate(junit_text)
    invocations_text, digests["pytest/fixture-invocations.txt"] = _read_evidence_text(
        pytest_dir / "fixture-invocations.txt", "Release evidence exceeds limit"
    )
    summary_text, digests["pytest/summary.md"] = _read_evidence_text(
        pytest_dir / "summary.md", "Release evidence exceeds limit"
    )
    if (
        not isinstance(report, dict)
        or not parsed["report_available"]
        or parsed["status"] != "passed"
        or report.get("report_available") is not True
        or report.get("counts") != parsed["counts"]
        or report.get("status") != "passed"
        or invocations_text.strip() != "1"
        or not summary_text.strip()
    ):
        raise ValueError("Pytest evidence missing, inconsistent, or duplicated")

    if lock_sha256 is not None:
        expected_lock_sha = lock_sha256
    else:
        _, expected_lock_sha = _read_bounded_bytes(
            (Path(root) if root is not None else release_version.ROOT) / "uv.lock",
            "Root lockfile exceeds limit",
        )
    security_dir = base / "security"
    if security_evidence_format == "current_bundle":
        try:
            verified_bundle = dependency_security.read_scan_bundle(
                security_dir,
                expected_lock_sha256=expected_lock_sha,
                require_manifest=True,
            )
        except dependency_security.SecurityError as exc:
            raise ValueError(
                f"Required real-project security evidence invalid: {exc.category}"
            ) from exc
        security = verified_bundle.report
        for member_name, member_sha in verified_bundle.member_digests.items():
            digests[f"security/{member_name}"] = member_sha
    else:
        security_text, digests["security/report.json"] = _read_evidence_text(
            security_dir / "report.json", "Release evidence exceeds limit"
        )
        security = json.loads(
            security_text,
            object_pairs_hook=_unique_object,
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    if (
        not isinstance(security, dict)
        or not isinstance(security.get("gate"), dict)
        or security["gate"].get("mode") != "enforce"
        or security.get("status") != "passed"
        or security.get("lock_sha256") != expected_lock_sha
        or (
            security.get("input_digests") is not None
            and (
                not isinstance(security.get("input_digests"), Mapping)
                or security["input_digests"].get("lock_sha256") != expected_lock_sha
            )
        )
        or (
            security_evidence_format == "current_bundle"
            and (
                not isinstance(security.get("input_digests"), Mapping)
                or security["input_digests"].get("lock_sha256") != expected_lock_sha
            )
        )
        or security["gate"].get("passed") is not True
        or not isinstance(security.get("integrity"), dict)
        or security["integrity"].get("status") != "passed"
        or (
            security_evidence_format == "current_bundle"
            and (
                type(security["integrity"].get("exit_code")) is not int
                or security["integrity"].get("exit_code") != 0
            )
        )
        or not isinstance(security.get("scanner"), dict)
        or security["scanner"].get("status") != "complete"
        or (
            security_evidence_format == "current_bundle"
            and (
                type(security["scanner"].get("exit_code")) is not int
                or security["scanner"].get("exit_code") != 0
            )
        )
    ):
        raise ValueError("Required real-project security evidence unavailable")

    core_junit_text, digests["core/core-junit.xml"] = _read_evidence_text(
        base / "core/core-junit.xml", "Core JUnit exceeds limit"
    )
    suites = ET.fromstring(core_junit_text)
    if not list(suites.iter("testcase")) or any(
        list(suites.iter(kind)) for kind in ("failure", "error")
    ):
        raise ValueError("Core JUnit unavailable or failing")

    coverage_text, digests["core/core-coverage.json"] = _read_evidence_text(
        base / "core/core-coverage.json", "Release evidence exceeds limit"
    )
    coverage = json.loads(
        coverage_text,
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )
    if not isinstance(coverage, dict) or not coverage.get("files"):
        raise ValueError("Core coverage evidence unavailable")

    coverage_xml_text, digests["core/core-coverage.xml"] = _read_evidence_text(
        base / "core/core-coverage.xml", "Release evidence exceeds limit"
    )
    ET.fromstring(coverage_xml_text)

    return VerifiedReleaseInputs(
        pytest_report=report,
        security_report=security,
        core_coverage=coverage,
        file_digests=digests,
    )


def require_evidence(
    directory: Path,
    *,
    root: Path | None = None,
    lock_sha256: str | None = None,
    security_evidence_format: SecurityEvidenceFormat = "current_bundle",
) -> VerifiedReleaseInputs:
    """Validate required local release evidence files and return verified inputs."""
    return read_release_inputs(
        directory,
        root=root,
        lock_sha256=lock_sha256,
        security_evidence_format=security_evidence_format,
    )


def facts(
    directory: Path,
    *,
    root: Path | None = None,
    lock_sha256: str | None = None,
    verify: bool = True,
    security_evidence_format: SecurityEvidenceFormat = "current_bundle",
) -> dict[str, Any]:
    """Extract verified tool versions and Dagger policy check facts in one pass."""
    base = Path(directory)
    if verify:
        verified = read_release_inputs(
            base,
            root=root,
            lock_sha256=lock_sha256,
            security_evidence_format=security_evidence_format,
        )
        security = verified.security_report
    else:
        security = read_json(base / "security/report.json")
    if not isinstance(security, Mapping) or not isinstance(
        security.get("scanner"), Mapping
    ):
        raise ValueError(  # noqa: TRY004 - release metadata validation raises ValueError
            "Required real-project security evidence unavailable"
        )

    core_tools = read_json(base / "core/tool-versions.json")
    ruff_tools = read_json(base / "ruff/tool-versions.json")
    if not isinstance(core_tools, list) or not isinstance(ruff_tools, list):
        raise TypeError("Invalid tool version evidence")
    records: list[Any] = list(core_tools) + list(ruff_tools)
    dagger_text, _ = _read_evidence_text(
        base / "pytest/dagger-version.txt", "Release evidence exceeds limit"
    )
    records.append(
        {
            "name": "dagger",
            "version": release_manifest.dagger_cli_version(dagger_text.strip()),
            "scope": "dagger_cli",
        }
    )
    records.append(
        {
            "name": "osv-scanner",
            "version": security["scanner"]["version"],
            "scope": "root_lock",
        }
    )
    checks_text, _ = _read_evidence_text(
        base / "pytest/remaining-checks.txt", "Release evidence exceeds limit"
    )
    checks = checks_text.splitlines()
    if not set(DAGGER_POLICY_CHECKS.values()).issubset(checks):
        raise ValueError("Existing Dagger policy execution evidence missing")
    cleaned = release_manifest.clean_tools(records)
    if {(item["scope"], item["name"]) for item in cleaned} != REQUIRED_TOOLS:
        raise ValueError("Required tool version evidence missing")
    return {"tools": cleaned, "dagger_checks": sorted(set(checks))}


def optional(api: Any, path: str) -> Any:
    try:
        return api(path)
    except ApiError as exc:
        if exc.status == 404:
            return None
        raise


def tag_commit(api: Any, tag: str) -> str | None:
    ref = optional(api, f"git/ref/tags/{tag}")
    if ref is None:
        return None
    if not isinstance(ref, Mapping) or not isinstance(ref.get("object"), Mapping):
        raise ValueError(  # noqa: TRY004 - release metadata validation raises ValueError
            "Tag does not resolve to a commit"
        )
    obj = ref["object"]
    for _ in range(8):
        sha = obj.get("sha")
        if obj.get("type") == "commit" and isinstance(sha, str) and SHA.fullmatch(sha):
            return sha
        if (
            obj.get("type") != "tag"
            or not isinstance(sha, str)
            or not SHA.fullmatch(sha)
        ):
            break
        tag_obj = api(f"git/tags/{sha}")
        if not isinstance(tag_obj, Mapping) or not isinstance(
            tag_obj.get("object"), Mapping
        ):
            break
        obj = tag_obj["object"]
    raise ValueError("Tag does not resolve to a commit")


def find_release(api: Any, tag: str) -> dict[str, Any] | None:
    release = optional(api, f"releases/tags/{tag}")
    if release is not None:
        if not isinstance(release, Mapping):
            raise ValueError("Invalid Release metadata")
        return dict(release)
    # The by-tag endpoint may omit drafts; authenticated list includes them.
    for page in range(1, 21):
        items = api(f"releases?per_page=100&page={page}")
        if not isinstance(items, list):
            raise ValueError(  # noqa: TRY004 - release metadata validation raises ValueError
                "Invalid Release pagination response"
            )
        matches = [
            dict(item)
            for item in items
            if isinstance(item, Mapping) and item.get("tag_name") == tag
        ]
        if len(matches) > 1:
            raise ValueError("Conflicting Releases for tag")
        if matches:
            return matches[0]
        if len(items) < 100:
            return None
    raise ValueError("Release pagination exceeds limit")


def release_url(release: Mapping[str, Any], repository: str) -> str:
    # The resource URL is stable when a Draft's browser URL changes at publication.
    release_id = release.get("id")
    actual = release.get("url")
    if (
        type(release_id) is not int
        or release_id <= 0
        or actual != f"https://api.github.com/repos/{repository}/releases/{release_id}"
    ):
        raise ValueError("Release resource URL mismatch")
    return str(actual)


def list_release_assets(
    api: Any,
    release_id: int,
    *,
    names: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Read-only paginated listing of GitHub Release assets."""
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("Invalid Release ID")
    wanted = set(names) if names is not None else None
    assets: list[dict[str, Any]] = []
    for page in range(1, 21):
        items = api(f"releases/{release_id}/assets?per_page=100&page={page}")
        if not isinstance(items, list):
            raise ValueError(  # noqa: TRY004 - release metadata validation raises ValueError
                "Invalid Release asset pagination response"
            )
        for item in items:
            if not isinstance(item, Mapping):
                raise ValueError(  # noqa: TRY004 - release metadata validation raises ValueError
                    "Invalid Release asset metadata"
                )
            if wanted is None or item.get("name") in wanted:
                assets.append(dict(item))
        if len(items) < 100:
            return assets
    raise ValueError("Release asset pagination exceeds limit")


def remote_content(api: Any, path: str, head: str) -> str:
    item = api(f"contents/{path}?ref={head}")
    if (
        not isinstance(item, Mapping)
        or item.get("path") != path
        or item.get("encoding") != "base64"
        or not isinstance(item.get("content"), str)
    ):
        raise ValueError("Remote version metadata identity unavailable")
    raw = base64.b64decode("".join(item["content"].split()), validate=True)
    if len(raw) > MAX_REMOTE_METADATA_BYTES:
        raise ValueError("Remote version metadata exceeds limit")
    return raw.decode("utf-8")


def remote_version_metadata(
    api: Any, head: str
) -> release_version.VersionMetadataSnapshot:
    """Read exact-commit remote metadata through the shared REL.metadata contract."""
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise ValueError("Remote commit identity unavailable")
    try:
        raw_docs = {
            path: remote_content(api, path, head)
            for path in release_version.VERSION_METADATA_PATHS
        }
        snapshot = release_version.read_version_metadata(
            raw_docs, allow_historical_layout=True
        )
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError("Remote version metadata is missing or invalid") from error
    if not snapshot.consistent or snapshot.version is None:
        raise ValueError("Remote version does not match all project metadata fields")
    return snapshot


def read_original_release_evidence(
    api: Any,
    value: bytes | str | Mapping[str, Any],
    repository: str,
    tag: str,
    head: str,
    *,
    mode: Literal["validation", "publication", "historical_attempt"] = "validation",
    require_passed: bool = True,
    require_published_url: bool = False,
    require_artifact_digests: bool = False,
    ref: str | None = None,
    run_attempt: Mapping[str, Any] | None = None,
) -> OriginalReleaseEvidence:
    """Validate Manifest first, then verify original Actions Run attempt and artifacts.

    Canonical ``REL.evidence:read_original_release_evidence`` entry. Preserves
    exact Attempt attribution across ``validation``, ``publication`` and
    ``historical_attempt`` reads without re-selecting a newer Run attempt.
    """
    validated = release_manifest.validate_manifest_versioned(
        value,
        repository,
        tag,
        head,
        published=require_published_url,
        require_artifact_digests=require_artifact_digests,
    )
    manifest_doc = validated.manifest
    if mode == "publication":
        if (
            manifest_doc["mode"] != "publication"
            or (require_passed and manifest_doc["result"] != "passed")
            or not manifest_doc["tools"]
        ):
            raise ValueError("Publication requires complete passed evidence")
    elif require_passed and manifest_doc["result"] != "passed":
        raise ValueError("Required release verification did not pass")

    workflow = manifest_doc["workflow"]
    run_id = int(workflow["run_id"])
    attempt = int(workflow["run_attempt"])

    if mode == "publication":
        release_manifest.run_context(
            api, repository, head, run_id, attempt, publication=True
        )
    elif mode == "validation":
        current = api(f"actions/runs/{run_id}")
        if not isinstance(current, Mapping):
            raise ValueError(
                "Verification Run did not complete successfully for this commit"
            )
        if current.get("run_attempt") != attempt:
            raise ValueError("Verification is stale: Run attempt changed")
        release_manifest.run_context(api, repository, head, run_id, attempt)
        if (
            current.get("id") != run_id
            or current.get("head_sha") != head
            or current.get("status") != "completed"
            or current.get("conclusion") != "success"
            or (ref is not None and current.get("head_branch") != ref)
        ):
            raise ValueError(
                "Verification Run did not complete successfully for this commit"
            )
    elif mode == "historical_attempt":
        run_attempt_payload = (
            api(f"actions/runs/{run_id}/attempts/{attempt}")
            if run_attempt is None
            else run_attempt
        )
        release_manifest.run_context(
            api, repository, head, run_id, attempt, run=run_attempt_payload
        )
        if (
            not isinstance(run_attempt_payload, Mapping)
            or run_attempt_payload.get("status") != "completed"
            or run_attempt_payload.get("conclusion") != "success"
            or (ref is not None and run_attempt_payload.get("head_branch") != ref)
        ):
            raise ValueError(
                "Verification Run did not complete successfully for this commit"
            )
    else:
        raise ValueError(f"Unsupported original evidence mode: {mode}")

    jobs, verified_artifacts = release_manifest.verify_original_evidence(
        api, manifest_doc, repository, head
    )
    manifest_mode: Literal["validation", "publication"] = (
        "publication" if manifest_doc["mode"] == "publication" else "validation"
    )
    return OriginalReleaseEvidence(
        schema_version=validated.schema_version,
        repository=repository,
        tag=tag,
        head_sha=head,
        mode=manifest_mode,
        run_id=run_id,
        run_attempt=attempt,
        manifest=manifest_doc,
        canonical_sha256=validated.canonical_sha256,
        raw_sha256=validated.raw_sha256,
        artifact_digests_complete=validated.artifact_digests_complete,
        missing_artifact_digests=validated.missing_artifact_digests,
        jobs=tuple(jobs),
        artifacts=tuple(verified_artifacts),
        verification_mode=mode,
    )


def _download_manifest_asset(
    api: Any, asset: Mapping[str, Any], *, max_bytes: int = MAX_RELEASE_ASSET_BYTES
) -> bytes | dict[str, Any]:
    asset_id = asset.get("id")
    size = asset.get("size", 0)
    if type(asset_id) is not int or asset_id <= 0:
        raise ReleaseAssetTrustError("Invalid Manifest asset identity")
    if (
        asset.get("state") != "uploaded"
        or type(size) is not int
        or not 0 < size <= max_bytes
    ):
        raise ReleaseAssetTrustError("Manifest upload incomplete")
    if isinstance(api, GitHub) or (
        hasattr(api, "download_bytes") and not hasattr(api, "download")
    ):
        raw = api.download_bytes(asset_id)
        if not isinstance(raw, bytes) or len(raw) != size:
            raise ReleaseAssetTrustError("Manifest asset bytes mismatch")
        digest = asset.get("digest")
        if digest is not None and (
            not isinstance(digest, str)
            or not SHA256_DIGEST.fullmatch(digest)
            or digest != "sha256:" + hashlib.sha256(raw).hexdigest()
        ):
            raise ReleaseAssetTrustError("Manifest asset digest mismatch")
        return raw
    downloaded = api.download(asset_id)
    if isinstance(downloaded, bytes):
        if len(downloaded) != size:
            raise ReleaseAssetTrustError("Manifest asset bytes mismatch")
        digest = asset.get("digest")
        if digest is not None and (
            not isinstance(digest, str)
            or not SHA256_DIGEST.fullmatch(digest)
            or digest != "sha256:" + hashlib.sha256(downloaded).hexdigest()
        ):
            raise ReleaseAssetTrustError("Manifest asset digest mismatch")
        return downloaded
    if not isinstance(downloaded, dict):
        raise ReleaseAssetTrustError("Manifest asset payload invalid")
    return downloaded


def _download_verified_asset(
    api: Any, asset: Mapping[str, Any], *, max_bytes: int
) -> PublishedReleaseAsset:
    asset_id = asset.get("id")
    name = asset.get("name")
    size = asset.get("size")
    state = asset.get("state")
    digest = asset.get("digest")
    if (
        type(asset_id) is not int
        or asset_id <= 0
        or not isinstance(name, str)
        or not name
        or state != "uploaded"
        or type(size) is not int
        or not 0 < size <= max_bytes
    ):
        raise ReleaseAssetTrustError("Release asset metadata invalid or incomplete")
    raw = api.download_bytes(asset_id)
    if not isinstance(raw, bytes) or len(raw) != size:
        raise ReleaseAssetTrustError("Release asset size mismatch")
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if digest is not None and (
        not isinstance(digest, str)
        or not SHA256_DIGEST.fullmatch(digest)
        or digest != "sha256:" + actual_sha256
    ):
        raise ReleaseAssetTrustError("Release asset digest mismatch")
    return PublishedReleaseAsset(
        asset_id=asset_id,
        name=name,
        size=size,
        state=state,
        digest=digest,
        raw_bytes=raw,
        sha256=actual_sha256,
    )


def read_published_release(
    api: Any,
    repository: str,
    tag: str,
    *,
    head: str | None = None,
    required_assets: Iterable[str] = (),
    max_asset_bytes: int = MAX_RELEASE_ASSET_BYTES,
    allow_draft: bool = True,
    require_artifact_digests: bool = False,
) -> PublishedReleaseEvidence | None:
    """Read-only observation of an existing GitHub Release, its Manifest, and assets.

    Canonical ``REL.evidence:read_published_release`` entry. Never mutates tags,
    drafts, or assets. Suitable for both historical release inspection and
    independent ``security_policy.receive_verified_policy`` verification without
    waiting on or depending on ``release.publishing``.
    """
    release = find_release(api, tag)
    if release is None:
        return None
    actual = tag_commit(api, tag)
    if actual is None or (head is not None and actual != head):
        raise ValueError("Existing Release tag points to another commit")
    if release.get("prerelease") or release.get("tag_name") != tag:
        raise ValueError("Existing Release identity differs from the final version")
    metadata = remote_version_metadata(api, actual)
    if metadata.version is None or "v" + metadata.version != tag:
        raise ValueError("Published version differs from its commit metadata")
    release_id = release.get("id")
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("Release resource URL mismatch")
    resource_url = release_url(release, repository)
    html_url = release.get("html_url")
    if not isinstance(html_url, str) or not html_url:
        raise ValueError("Existing Release HTML URL unavailable")

    if release.get("draft"):
        if not allow_draft:
            raise ReleaseAssetTrustError("Existing Release is still a draft")
        return PublishedReleaseEvidence(
            status="draft",
            repository=repository,
            tag=tag,
            commit_sha=actual,
            release_id=release_id,
            release_url=resource_url,
            html_url=html_url,
            manifest=None,
            manifest_canonical_sha256=None,
            manifest_raw_sha256=None,
            original_evidence=None,
            assets={},
            version_metadata=metadata,
        )

    requested_names = tuple(dict.fromkeys(required_assets))
    tracked_names = {MANIFEST_ASSET_NAME, *requested_names}
    listed = list_release_assets(api, release_id, names=tracked_names)
    by_name: dict[str, dict[str, Any]] = {}
    for item in listed:
        name = item.get("name")
        if not isinstance(name, str):
            continue
        if name in by_name:
            raise ReleaseAssetTrustError(f"Conflicting Release assets: {name}")
        by_name[name] = item

    manifest_entry = by_name.get(MANIFEST_ASSET_NAME)
    if manifest_entry is None:
        raise ValueError("Published Release lacks validation evidence")
    manifest_payload = _download_manifest_asset(api, manifest_entry)
    original = read_original_release_evidence(
        api,
        manifest_payload,
        repository,
        tag,
        actual,
        mode="publication",
        require_published_url=True,
        require_artifact_digests=require_artifact_digests,
    )
    if (
        original.manifest["mode"] != "publication"
        or original.manifest["release"]["release_url"] != resource_url
    ):
        raise ValueError("Release Manifest does not match publication")

    downloaded_assets: dict[str, PublishedReleaseAsset] = {}
    for name in requested_names:
        asset_entry = by_name.get(name)
        if asset_entry is None:
            raise ReleaseAssetTrustError(
                f"Published Release lacks required asset: {name}"
            )
        downloaded_assets[name] = _download_verified_asset(
            api, asset_entry, max_bytes=max_asset_bytes
        )

    return PublishedReleaseEvidence(
        status="published",
        repository=repository,
        tag=tag,
        commit_sha=actual,
        release_id=release_id,
        release_url=resource_url,
        html_url=html_url,
        manifest=original.manifest,
        manifest_canonical_sha256=original.canonical_sha256,
        manifest_raw_sha256=original.raw_sha256,
        original_evidence=original,
        assets=downloaded_assets,
        version_metadata=metadata,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("facts",))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--security-evidence-format",
        choices=("current_bundle", "legacy_report_only"),
        default="current_bundle",
    )
    args = parser.parse_args(argv)
    try:
        release_manifest.write(
            args.output,
            facts(
                args.directory,
                security_evidence_format=args.security_evidence_format,
            ),
        )
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        parser.exit(
            1, "Release evidence unavailable; inspect original job diagnostics.\n"
        )


if __name__ == "__main__":
    raise SystemExit(main())
