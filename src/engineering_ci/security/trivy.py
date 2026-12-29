"""Trivy native inventory, SBOM conversion, vulnerability and rule scanning.

Canonical home of ``SEC.trivy`` (``IP09.S3``):
- ``bind_scan_target``: bind an immutable filesystem, artifact or OCI-digest
  target, verify the pinned Trivy executable BEFORE launching it, observe DB /
  CheckBundle identity for the chosen cache directory, isolate ``TRIVY_*``
  environment variables, and enforce optional S1 protected admission (X23).
- ``observe_inventory``: run native Trivy JSON inventory (``--list-all-pkgs``)
  without requiring a vulnerability DB, recording full package attributes,
  TOCTOU target/config digests and raw native JSON bytes.
- ``convert_sbom``: run native ``trivy convert`` (CycloneDX or SPDX-JSON) on
  the exact same inventory JSON bytes without rescanning the target and verify
  converted SBOM package coverage.
- ``evaluate_vulnerabilities``: evaluate vulnerabilities independently against
  either an adequate verified SBOM (``trivy sbom``) or the original target,
  binding DB identity and preserving native exit codes and sanitized findings.
- ``scan_native_rules``: run native ``secret`` / ``misconfig`` scans strictly
  against real source files (never SBOMs), stripping raw secrets/content and
  separating ``FAIL`` / ``PASS`` / ``EXCEPTION`` misconfiguration statuses.

Migrates the verified filesystem slice from unmerged PR #106 into the current
``ToolAsset`` / ``NativeInvocation`` / ``CheckContract`` architecture without
duplicating OSV lock scanning or Gitleaks Git-history obligations.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .. import check_contract, tool_assets
from .._io import ReadContract, commit_bytes, observe_bytes
from ..evidence import process as evidence_process
from ..identity import wire as identity_wire

TRIVY_VERSION = "0.76.1"
TRIVY_WINDOWS_X64_SHA256 = (
    "94618922c9eb324d7099bf217b01504bfc1f87a0d46d6008cb24ec89b1d1a4bb"
)
MAX_TRIVY_REPORT_BYTES = 32 * 1024 * 1024
MAX_TRIVY_CONFIG_BYTES = 2 * 1024 * 1024
RAW_ARTIFACT_MANIFEST_KIND = "engineering-ci-trivy-raw-artifact"
RAW_ARTIFACT_SCHEMA_VERSION = 1
RawArtifactKind = Literal[
    "trivy_vuln_report_raw",
    "trivy_rule_report_raw",
    "trivy_filesystem_report_raw",
]
FsRawArtifactKind = Literal[
    "trivy_rule_report_raw",
    "trivy_filesystem_report_raw",
]
_RAW_ARTIFACT_KIND_FILENAMES: Mapping[str, str] = {
    "trivy_vuln_report_raw": "vuln-report.raw.json",
    "trivy_rule_report_raw": "rule-report.raw.json",
    "trivy_filesystem_report_raw": "filesystem-report.raw.json",
}
_VULN_SOURCE_FORMAT_ARTIFACT_TYPES: Mapping[tuple[str, str], frozenset[str]] = {
    ("sbom", "cyclonedx"): frozenset({"cyclonedx"}),
    ("sbom", "spdx-json"): frozenset({"spdx"}),
    ("target", "filesystem"): frozenset({"filesystem"}),
    ("target", "artifact"): frozenset({"filesystem"}),
    ("target", "image"): frozenset({"container_image"}),
}
_SHA256_PREFIXED_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_UNSET: Any = object()
_SEVERITIES = frozenset({"UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"})
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_SCANNERS = frozenset({"vuln", "misconfig", "secret"})
_RULE_SCANNERS = frozenset({"misconfig", "secret"})
_FS_RAW_ARTIFACT_SCANNER_SPECS: Mapping[
    FsRawArtifactKind, tuple[frozenset[str], frozenset[str]]
] = {
    # (allowed_scanners, required_scanners) shared by producer & independent reader.
    "trivy_rule_report_raw": (_RULE_SCANNERS, frozenset()),
    "trivy_filesystem_report_raw": (_SCANNERS, frozenset({"vuln"})),
}
_SBOM_FORMATS = frozenset({"cyclonedx", "spdx-json"})
_OCI_DIGEST_REF = re.compile(
    r"^[A-Za-z0-9._/-]+(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$"
)
_TRIVY_ACCESS_IDS = frozenset(
    {"trivy/scan", "trivy/inventory", "trivy/convert", "trivy/sbom"}
)


TargetKind = Literal["filesystem", "artifact", "image"]
DbMode = Literal["offline_pinned", "online"]
SbomFormat = Literal["cyclonedx", "spdx-json"]


class TrivyError(ValueError):
    def __init__(self, code: str, *, native_exit_code: int | None = None) -> None:
        self.code = code
        self.native_exit_code = native_exit_code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class TrivyTargetRef:
    """Immutable target identity bound before any Trivy execution."""

    kind: TargetKind
    root: Path | None
    relative_path: str | None
    resolved_path: Path | None
    image_ref: str | None
    input_sha256: str


@dataclass(frozen=True, slots=True)
class TrivyDatabaseIdentity:
    """Observed Trivy vulnerability DB & check-bundle metadata for one cache dir."""

    mode: DbMode
    authority: Literal["observed_local_db", "unknown"]
    db_version: int | None
    updated_at: str | None
    next_update: str | None
    downloaded_at: str | None
    check_bundle_digest: str | None
    check_bundle_downloaded_at: str | None
    freshness_verified: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "authority": self.authority,
            "version": self.db_version,
            "updated_at": self.updated_at,
            "next_update": self.next_update,
            "downloaded_at": self.downloaded_at,
            "check_bundle_digest": self.check_bundle_digest,
            "check_bundle_downloaded_at": self.check_bundle_downloaded_at,
            "freshness_verified": self.freshness_verified,
        }


@dataclass(frozen=True, slots=True)
class BoundTrivyTarget:
    """Pre-bound Trivy target, verified tool asset, DB metadata and isolated env."""

    target: TrivyTargetRef
    scanners: tuple[str, ...]
    severities: tuple[str, ...]
    tool: tool_assets.PreparedToolAsset
    binary_path: Path
    config_path: Path | None
    config_sha256: str | None
    cache_dir: Path | None
    db: TrivyDatabaseIdentity
    child_env: dict[str, str]
    ignored_env_keys: tuple[str, ...]
    inventory_cache_key: str
    evaluation_cache_key: str | None
    admission_fn: Callable[..., Mapping[str, Any]] | None = None
    binding_evaluation_cache_key: str | None = None


@dataclass(frozen=True, slots=True)
class TrivyInventoryPackage:
    """One package observed by native Trivy ``--list-all-pkgs`` inventory."""

    target: str
    target_class: str | None
    ecosystem_type: str | None
    package_id: str | None
    name: str
    version: str
    purl: str | None
    uid: str | None
    relationship: str | None
    analyzed_by: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "target_class": self.target_class,
            "ecosystem_type": self.ecosystem_type,
            "package_id": self.package_id,
            "name": self.name,
            "version": self.version,
            "purl": self.purl,
            "uid": self.uid,
            "relationship": self.relationship,
            "analyzed_by": self.analyzed_by,
        }


@dataclass(frozen=True, slots=True)
class TrivyInventoryObservation:
    """Native Trivy JSON inventory bound to target, tool and raw bytes."""

    bound_target: BoundTrivyTarget
    status: Literal["observed", "error"]
    reason: str | None
    native_exit_code: int | None
    launch_outcome: evidence_process.LaunchOutcome
    artifact_type: str | None
    results_present: bool
    packages: tuple[TrivyInventoryPackage, ...]
    adequate_for_sbom_vuln_eval: bool
    inadequacy_reasons: tuple[str, ...]
    target_after_sha256: str | None
    config_after_sha256: str | None
    raw_report_bytes: bytes | None
    raw_report_sha256: str | None
    sanitized_findings: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class TrivySbomArtifact:
    """SBOM converted from one observed Trivy JSON inventory without rescanning."""

    sbom_format: SbomFormat
    spec_version: str
    source_inventory_sha256: str
    target_sha256: str
    tool: tool_assets.PreparedToolAsset
    sbom_bytes: bytes
    sbom_sha256: str
    package_count: int
    coverage_verified: bool
    missing_packages: tuple[str, ...]
    adequate_for_vuln_eval: bool
    native_exit_code: int | None
    launch_outcome: evidence_process.LaunchOutcome


@dataclass(frozen=True, slots=True)
class RawArtifactDeliveryReceipt:
    """Controlled delivery receipt for one invocation's unmodified native Trivy JSON."""

    status: Literal["delivered", "not_requested", "not_available", "failed"]
    invocation_id: str
    artifact_kind: RawArtifactKind
    artifact_path: str | None
    manifest_path: str | None
    sha256: str | None
    size_bytes: int | None
    restricted_access: bool = True
    error: str | None = None
    manifest_sha256: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "invocation_id": self.invocation_id,
            "artifact_kind": self.artifact_kind,
            "artifact_path": self.artifact_path,
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "restricted_access": self.restricted_access,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class TrivyVulnerabilityEvaluation:
    """Independent Trivy vulnerability evaluation bound to DB, target/SBOM and exit."""

    status: Literal["passed", "findings", "error"]
    reason: str | None
    evaluation_source: Literal["sbom", "target"]
    source_digest: str
    target_sha256: str
    native_exit_code: int | None
    launch_outcome: evidence_process.LaunchOutcome
    findings: tuple[dict[str, Any], ...]
    report_sha256: str | None
    db: TrivyDatabaseIdentity
    evaluation_cache_key: str | None
    tool: tool_assets.PreparedToolAsset
    artifact_type: str | None
    coverage: dict[str, Any]
    policy: dict[str, Any]
    raw_delivery: RawArtifactDeliveryReceipt | None = None


@dataclass(frozen=True, slots=True)
class TrivyRuleScanResult:
    """Native Trivy secret/misconfiguration scan on original source files."""

    status: Literal["passed", "findings", "error"]
    reason: str | None
    native_exit_code: int | None
    launch_outcome: evidence_process.LaunchOutcome
    findings: tuple[dict[str, Any], ...]
    misconfig_summary: dict[str, int]
    report_sha256: str | None
    target: dict[str, Any]
    tool: tool_assets.PreparedToolAsset
    scanners: tuple[str, ...]
    coverage: dict[str, Any]
    policy: dict[str, Any]
    db: TrivyDatabaseIdentity
    limitations: tuple[str, ...]
    raw_delivery: RawArtifactDeliveryReceipt | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "native_exit_code": self.native_exit_code,
            "findings": list(self.findings),
            "report_sha256": self.report_sha256,
            "target": dict(self.target),
            "tool": {
                "access_id": self.tool.access.access_id,
                "tool_id": self.tool.asset.tool_id,
                "tool_id_source": self.tool.asset.tool_id_source,
                "authority": self.tool.access.authority,
                "version": self.tool.asset.version,
                "artifact_sha256": "sha256:" + self.tool.asset.artifact_sha256,
                "executable_sha256": (
                    "sha256:" + self.tool.executable_sha256
                    if self.tool.executable_sha256
                    else None
                ),
                "platform": self.tool.asset.platform,
                "path": self.tool.executable_path,
            },
            "scanners": list(self.scanners),
            "coverage": dict(self.coverage),
            "misconfig_summary": dict(self.misconfig_summary),
            "policy": dict(self.policy),
            "db": self.db.as_dict(),
            "limitations": list(self.limitations),
            "raw_delivery": (
                self.raw_delivery.as_dict() if self.raw_delivery is not None else None
            ),
        }


def _canonical_host_platform() -> str:
    raw_os = sys.platform.casefold()
    if raw_os.startswith("linux"):
        norm_os = "linux"
    elif raw_os == "win32":
        norm_os = "windows"
    elif raw_os == "darwin":
        norm_os = "darwin"
    else:
        norm_os = platform.system().strip().casefold()
    raw_arch = platform.machine().strip().casefold()
    arch_map = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "x64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    return f"{norm_os}/{arch_map.get(raw_arch, raw_arch)}"


def _hash_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _observe_regular_sha256(
    path: Path, *, error_code: str, max_bytes: int | None = None
) -> str:
    obs = observe_bytes(
        path,
        ReadContract(max_bytes=max_bytes, follow_symlinks=False, include_bytes=False),
    )
    if obs.status == "unavailable" and obs.reason == "link":
        raise TrivyError("trivy_target_symlink")
    if obs.status == "oversized":
        raise TrivyError(error_code)
    if obs.status != "observed" or not obs.sha256:
        raise TrivyError(error_code)
    return obs.sha256


def _target_digest(path: Path) -> str:
    target = Path(path)
    if target.is_symlink():
        raise TrivyError("trivy_target_symlink")
    if target.is_file():
        return "sha256:" + _observe_regular_sha256(
            target, error_code="trivy_target_unreadable"
        )
    digest = hashlib.sha256()
    for item in sorted(
        target.rglob("*"), key=lambda value: value.relative_to(target).as_posix()
    ):
        if item.is_symlink():
            raise TrivyError("trivy_target_symlink")
        rel = item.relative_to(target).as_posix()
        if item.is_dir():
            digest.update(b"D" + rel.encode("utf-8") + b"\0")
        elif item.is_file():
            file_sha = _observe_regular_sha256(
                item, error_code="trivy_target_unreadable"
            )
            digest.update(b"F" + rel.encode("utf-8") + b"\0")
            digest.update(bytes.fromhex(file_sha))
    return "sha256:" + digest.hexdigest()


def find_binary(environ: Mapping[str, str] | None = None) -> Path:
    base = os.environ if environ is None else environ
    configured = base.get("TRIVY_BIN")
    if configured:
        path = Path(configured)
        if path.is_file():
            return path.resolve()
        raise TrivyError("trivy_binary_missing")
    path_value = base.get("PATH", "")
    for directory in path_value.split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / ("trivy.exe" if os.name == "nt" else "trivy")
        if candidate.is_file():
            return candidate.resolve()
    raise TrivyError("trivy_binary_missing")


def _validate_admission_decision(raw: object) -> tuple[bool, str | None]:
    """Strictly enforce S1 admission contract: decision == 'allow' and allowed is True."""
    if not isinstance(raw, Mapping):
        return False, "policy_admission_invalid"
    verdict = raw.get("decision")
    allowed = raw.get("allowed")
    reason = raw.get("reason")
    reason_str = reason if isinstance(reason, str) and reason.strip() else None
    if isinstance(verdict, str) and verdict == "allow" and allowed is True:
        return True, None
    if isinstance(verdict, str) and verdict in {"deny", "unknown"} and allowed is False:
        return False, reason_str or "policy_admission_denied"
    return False, "policy_admission_invalid"


def _call_admission(
    admission_fn: Callable[..., Mapping[str, Any]],
    tool_name: str,
    access_id: str,
    version: str,
    *,
    launch_executable: str | None = None,
    launch_executable_sha256: str | None = None,
    launch_argv: tuple[str, ...] | None = None,
) -> tuple[bool, str | None]:
    try:
        sig = inspect.signature(admission_fn)
        params = sig.parameters
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        params = {}
        accepts_kwargs = False
    extra: dict[str, object] = {}
    if accepts_kwargs or "launch_executable" in params:
        extra["launch_executable"] = launch_executable
    if accepts_kwargs or "launch_executable_sha256" in params:
        extra["launch_executable_sha256"] = launch_executable_sha256
    if accepts_kwargs or "launch_argv" in params:
        extra["launch_argv"] = launch_argv
    raw = admission_fn(tool_name, access_id, version, **extra)
    return _validate_admission_decision(raw)


def _require_admitted(
    admission_fn: Callable[..., Mapping[str, Any]] | None,
    access_id: str,
    version: str,
    *,
    launch_executable: str | None = None,
    launch_executable_sha256: str | None = None,
    launch_argv: tuple[str, ...] | None = None,
) -> None:
    if admission_fn is None:
        return
    admitted, error_reason = _call_admission(
        admission_fn,
        "trivy",
        access_id,
        version,
        launch_executable=launch_executable,
        launch_executable_sha256=launch_executable_sha256,
        launch_argv=launch_argv,
    )
    if not admitted:
        raise TrivyError(error_reason or "policy_admission_denied")


def _recheck_bound_binary(binary_path: Path, expected_sha: str | None) -> str:
    """Re-verify bound Trivy executable path & SHA-256 right before every launch."""
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        raise TrivyError("trivy_asset_binding_mismatch")
    actual_sha = _observe_regular_sha256(binary_path, error_code="trivy_asset_mismatch")
    if actual_sha != expected_sha:
        raise TrivyError("trivy_asset_mismatch")
    return actual_sha


def _recheck_bound_target_binary(bound_target: BoundTrivyTarget) -> str:
    if bound_target.tool.executable_path != str(bound_target.binary_path):
        raise TrivyError("trivy_asset_binding_mismatch")
    return _recheck_bound_binary(
        bound_target.binary_path, bound_target.tool.executable_sha256
    )


def _authorize_and_verify_launch(
    *,
    binary_path: Path,
    expected_sha: str | None,
    access_id: str,
    version: str,
    argv: Sequence[str],
    admission_fn: Callable[..., Mapping[str, Any]] | None,
) -> str:
    """Bind binary identity check before & after S1 admission right prior to spawn."""
    verified_sha = _recheck_bound_binary(binary_path, expected_sha)
    _require_admitted(
        admission_fn,
        access_id,
        version,
        launch_executable=str(binary_path),
        launch_executable_sha256=verified_sha,
        launch_argv=tuple(argv),
    )
    return _recheck_bound_binary(binary_path, verified_sha)


def _run_trivy_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    child_env: Mapping[str, str],
    timeout: int,
    runner: Callable[..., Any] | None = None,
) -> evidence_process.LaunchOutcome:
    if runner is not None:
        return evidence_process.invoke_native_process(
            argv, cwd, runner=runner, env=child_env
        )
    rendered = [str(part) for part in argv]
    try:
        completed = subprocess.run(
            rendered,
            cwd=cwd,
            env=dict(child_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError:
        return evidence_process.LaunchOutcome(
            launch_status="spawn_failed",
            started=False,
            process_exit=None,
            spawn_error="trivy_binary_missing",
            argv=tuple(rendered),
            stdout="",
            stderr="",
        )
    except subprocess.TimeoutExpired:
        raise TrivyError("trivy_timeout") from None
    except OSError:
        return evidence_process.LaunchOutcome(
            launch_status="spawn_failed",
            started=False,
            process_exit=None,
            spawn_error="trivy_spawn_failed",
            argv=tuple(rendered),
            stdout="",
            stderr="",
        )
    return evidence_process.LaunchOutcome(
        launch_status="completed",
        started=True,
        process_exit=completed.returncode,
        spawn_error=None,
        argv=tuple(rendered),
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
        completed=completed,
    )


def _parse_version_and_db(
    stdout: str, *, expected_version: str, db_mode: DbMode
) -> TrivyDatabaseIdentity:
    text = stdout.strip()
    if not text:
        raise TrivyError("trivy_binary_version_mismatch")
    if text.startswith("{"):
        try:
            decoded = identity_wire.decode_document(
                text.encode("utf-8"), max_bytes=1024 * 1024
            )
            payload = decoded.payload
        except identity_wire.WireError:
            raise TrivyError("trivy_binary_version_mismatch") from None
        if (
            not isinstance(payload, Mapping)
            or payload.get("Version") != expected_version
        ):
            raise TrivyError("trivy_binary_version_mismatch")
        vdb = payload.get("VulnerabilityDB")
        cb = payload.get("CheckBundle")
        db_ver: int | None = None
        updated_at: str | None = None
        next_update: str | None = None
        downloaded_at: str | None = None
        if isinstance(vdb, Mapping):
            raw_ver = vdb.get("Version")
            if type(raw_ver) is int:
                db_ver = raw_ver
            if isinstance(vdb.get("UpdatedAt"), str):
                updated_at = vdb["UpdatedAt"]
            if isinstance(vdb.get("NextUpdate"), str):
                next_update = vdb["NextUpdate"]
            if isinstance(vdb.get("DownloadedAt"), str):
                downloaded_at = vdb["DownloadedAt"]
        cb_digest: str | None = None
        cb_dl: str | None = None
        if isinstance(cb, Mapping):
            if isinstance(cb.get("Digest"), str):
                cb_digest = cb["Digest"]
            if isinstance(cb.get("DownloadedAt"), str):
                cb_dl = cb["DownloadedAt"]
        authority: Literal["observed_local_db", "unknown"] = (
            "observed_local_db"
            if db_ver is not None and updated_at is not None
            else "unknown"
        )
        return TrivyDatabaseIdentity(
            mode=db_mode,
            authority=authority,
            db_version=db_ver,
            updated_at=updated_at,
            next_update=next_update,
            downloaded_at=downloaded_at,
            check_bundle_digest=cb_digest,
            check_bundle_downloaded_at=cb_dl,
            freshness_verified=False,
        )
    # Fallback plain-text `trivy --version` output (used by injected test stubs).
    found_version: str | None = None
    for line in text.splitlines():
        if line.strip().startswith("Version:"):
            found_version = line.split(":", 1)[1].strip()
            break
    if found_version != expected_version:
        raise TrivyError("trivy_binary_version_mismatch")
    return TrivyDatabaseIdentity(
        mode=db_mode,
        authority="unknown",
        db_version=None,
        updated_at=None,
        next_update=None,
        downloaded_at=None,
        check_bundle_digest=None,
        check_bundle_downloaded_at=None,
        freshness_verified=False,
    )


def _verify_and_bind_tool(
    *,
    environ: Mapping[str, str] | None,
    tool_asset: tool_assets.PreparedToolAsset | None,
    cache_dir: Path | None,
    db_mode: DbMode,
    child_env: Mapping[str, str],
    cwd: Path,
    timeout: int,
    runner: Callable[..., Any] | None,
    admission_fn: Callable[..., Mapping[str, Any]] | None,
) -> tuple[tool_assets.PreparedToolAsset, Path, TrivyDatabaseIdentity]:
    if tool_asset is not None:
        if (
            not isinstance(tool_asset, tool_assets.PreparedToolAsset)
            or tool_asset.asset.tool_id != "trivy"
            or tool_asset.access.access_id not in _TRIVY_ACCESS_IDS
        ):
            raise TrivyError("trivy_asset_binding_mismatch")
        binary = (
            Path(tool_asset.executable_path).resolve()
            if tool_asset.executable_path is not None
            else find_binary(environ)
        )
        if not binary.is_file():
            raise TrivyError("trivy_binary_missing")
        expected_exe_sha = (
            tool_asset.executable_sha256 or tool_asset.asset.artifact_sha256
        )
        actual_sha = _observe_regular_sha256(binary, error_code="trivy_asset_mismatch")
        if actual_sha != expected_exe_sha:
            raise TrivyError("trivy_asset_mismatch")
        expected_version = tool_asset.asset.version
        prepared = tool_assets.bind_prepared_asset(
            tool_asset.asset,
            tool_asset.access,
            cache_scope=tool_asset.cache_scope,
            executable_path=str(binary),
            executable_sha256=actual_sha,
        )
    else:
        binary = find_binary(environ)
        machine = platform.machine().lower()
        if not (os.name == "nt" and machine in {"amd64", "x86_64"}):
            raise TrivyError("trivy_asset_unverified")
        actual_sha = _observe_regular_sha256(binary, error_code="trivy_asset_mismatch")
        if actual_sha != TRIVY_WINDOWS_X64_SHA256:
            raise TrivyError("trivy_asset_mismatch")
        expected_version = TRIVY_VERSION
        prepared = tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id="trivy",
                tool_id_source="eci_pinned_asset",
                version=TRIVY_VERSION,
                platform=_canonical_host_platform(),
                source=f"https://github.com/aquasecurity/trivy/releases/tag/v{TRIVY_VERSION}",
                artifact_sha256=TRIVY_WINDOWS_X64_SHA256,
            ),
            tool_assets.ToolAccessRef(
                access_id="trivy/scan",
                authority="eci_local_entry",
                tool_id="trivy",
            ),
            executable_path=str(binary),
            executable_sha256=actual_sha,
        )

    version_argv = [str(binary), "version", "--format", "json"]
    if cache_dir is not None:
        version_argv.extend(["--cache-dir", str(cache_dir)])
    _authorize_and_verify_launch(
        binary_path=binary,
        expected_sha=prepared.executable_sha256,
        access_id=prepared.access.access_id,
        version=expected_version,
        argv=version_argv,
        admission_fn=admission_fn,
    )
    outcome = _run_trivy_command(
        version_argv, cwd=cwd, child_env=child_env, timeout=timeout, runner=runner
    )
    if not outcome.started or outcome.process_exit != 0:
        raise TrivyError(
            "trivy_binary_version_mismatch", native_exit_code=outcome.process_exit
        )
    db_identity = _parse_version_and_db(
        outcome.stdout, expected_version=expected_version, db_mode=db_mode
    )
    return prepared, binary, db_identity


def _canonical_key(payload: Mapping[str, Any]) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )


def bind_scan_target(
    root: Path | str | None = None,
    *,
    target: str = ".",
    target_kind: TargetKind = "filesystem",
    scanners: Sequence[str] = ("vuln", "secret", "misconfig"),
    severities: Sequence[str] | None = None,
    config_path: Path | str | None = None,
    cache_dir: Path | str | None = None,
    db_mode: DbMode = "offline_pinned",
    tool_asset: tool_assets.PreparedToolAsset | None = None,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
) -> BoundTrivyTarget:
    """Bind immutable Trivy target, pinned tool, DB metadata and cache keys."""
    if target_kind not in {"filesystem", "artifact", "image"}:
        raise TrivyError("trivy_target_kind_invalid")
    if db_mode not in {"offline_pinned", "online"}:
        raise TrivyError("trivy_db_mode_invalid")

    selected_scanners = tuple(dict.fromkeys(scanners))
    if not selected_scanners or any(
        item not in _SCANNERS for item in selected_scanners
    ):
        raise TrivyError("trivy_scanners_invalid")

    if severities is None:
        selected_severities: tuple[str, ...] = (
            "UNKNOWN",
            "LOW",
            "MEDIUM",
            "HIGH",
            "CRITICAL",
        )
    else:
        selected_severities = tuple(dict.fromkeys(severities))
        if not selected_severities or any(
            not isinstance(item, str) or item not in _SEVERITIES
            for item in selected_severities
        ):
            raise TrivyError("trivy_severities_invalid")

    if target_kind in {"filesystem", "artifact"}:
        if root is None:
            raise TrivyError("trivy_root_missing")
        resolved_root = Path(root).resolve()
        raw_target = resolved_root / target
        if raw_target.is_symlink():
            raise TrivyError("trivy_target_symlink")
        target_path = raw_target.resolve()
        try:
            relative_target = target_path.relative_to(resolved_root).as_posix()
        except ValueError:
            raise TrivyError("trivy_target_outside_root") from None
        if not target_path.exists():
            raise TrivyError("trivy_target_missing")
        if target_kind == "artifact" and not target_path.is_file():
            raise TrivyError("trivy_artifact_not_file")
        input_sha256 = _target_digest(target_path)
        target_ref = TrivyTargetRef(
            kind=target_kind,
            root=resolved_root,
            relative_path=relative_target,
            resolved_path=target_path,
            image_ref=None,
            input_sha256=input_sha256,
        )
        cwd = resolved_root
    else:
        if not isinstance(target, str) or not _OCI_DIGEST_REF.fullmatch(target):
            raise TrivyError("trivy_image_digest_required")
        digest_part = target.split("@", 1)[1]
        target_ref = TrivyTargetRef(
            kind="image",
            root=Path(root).resolve() if root is not None else None,
            relative_path=None,
            resolved_path=None,
            image_ref=target,
            input_sha256=digest_part,
        )
        cwd = Path(root).resolve() if root is not None else Path.cwd()

    resolved_config: Path | None = None
    config_sha: str | None = None
    if config_path is not None:
        cfg = Path(config_path)
        if not cfg.is_absolute():
            if target_ref.root is None:
                raise TrivyError("trivy_config_missing")
            cfg = (target_ref.root / cfg).resolve()
        else:
            cfg = cfg.resolve()
        if cfg.is_symlink() or not cfg.is_file():
            raise TrivyError("trivy_config_missing")
        config_sha = "sha256:" + _observe_regular_sha256(
            cfg, error_code="trivy_config_missing", max_bytes=MAX_TRIVY_CONFIG_BYTES
        )
        resolved_config = cfg

    resolved_cache = Path(cache_dir).resolve() if cache_dir is not None else None
    base_env = os.environ if environ is None else environ
    ignored_env = tuple(sorted(key for key in base_env if key.startswith("TRIVY_")))
    child_env = {
        key: value for key, value in base_env.items() if not key.startswith("TRIVY_")
    }

    prepared_tool, binary_path, db_identity = _verify_and_bind_tool(
        environ=environ,
        tool_asset=tool_asset,
        cache_dir=resolved_cache,
        db_mode=db_mode,
        child_env=child_env,
        cwd=cwd,
        timeout=timeout,
        runner=runner,
        admission_fn=admission_fn,
    )

    inventory_cache_key = _canonical_key(
        {
            "kind": "trivy-inventory-v1",
            "target_kind": target_ref.kind,
            "target_sha256": target_ref.input_sha256,
            "tool_version": prepared_tool.asset.version,
            "tool_executable_sha256": prepared_tool.executable_sha256,
            "config_sha256": config_sha,
        }
    )
    binding_eval_key = _compute_binding_evaluation_key(
        target_ref=target_ref,
        tool=prepared_tool,
        config_sha=config_sha,
        db=db_identity,
        scanners=selected_scanners,
        severities=selected_severities,
    )

    return BoundTrivyTarget(
        target=target_ref,
        scanners=selected_scanners,
        severities=selected_severities,
        tool=prepared_tool,
        binary_path=binary_path,
        config_path=resolved_config,
        config_sha256=config_sha,
        cache_dir=resolved_cache,
        db=db_identity,
        child_env=child_env,
        ignored_env_keys=ignored_env,
        inventory_cache_key=inventory_cache_key,
        evaluation_cache_key=binding_eval_key,
        admission_fn=admission_fn,
        binding_evaluation_cache_key=binding_eval_key,
    )


def _compute_binding_evaluation_key(
    *,
    target_ref: TrivyTargetRef,
    tool: tool_assets.PreparedToolAsset,
    config_sha: str | None,
    db: TrivyDatabaseIdentity,
    scanners: Sequence[str],
    severities: Sequence[str],
) -> str | None:
    """Pre-execution binding estimate key (distinct from completed evaluation reuse key)."""
    if db.mode != "offline_pinned" or db.authority != "observed_local_db":
        return None
    if db.db_version is None or not db.updated_at:
        return None
    return _canonical_key(
        {
            "kind": "trivy-binding-eval-v1",
            "target_kind": target_ref.kind,
            "target_sha256": target_ref.input_sha256,
            "tool_version": tool.asset.version,
            "tool_executable_sha256": tool.executable_sha256,
            "config_sha256": config_sha,
            "db_version": db.db_version,
            "db_updated_at": db.updated_at,
            "check_bundle_digest": db.check_bundle_digest,
            "scanners": sorted(scanners),
            "severities": sorted(severities),
        }
    )


def _compute_completed_evaluation_cache_key(
    *,
    evaluation_source: Literal["sbom", "target"],
    source_format: str,
    source_digest: str,
    target_ref: TrivyTargetRef,
    tool: tool_assets.PreparedToolAsset,
    config_sha: str | None,
    db: TrivyDatabaseIdentity,
    scanners: Sequence[str],
    severities: Sequence[str],
    effective_exit_code: int,
) -> str | None:
    """Completed evaluation reuse key bound to actual source, digest, exit rule and DB."""
    if db.mode != "offline_pinned" or db.authority != "observed_local_db":
        return None
    if db.db_version is None or not db.updated_at:
        return None
    return _canonical_key(
        {
            "kind": "trivy-completed-eval-v1",
            "evaluation_source": evaluation_source,
            "source_format": source_format,
            "source_digest": source_digest,
            "target_kind": target_ref.kind,
            "target_sha256": target_ref.input_sha256,
            "tool_version": tool.asset.version,
            "tool_executable_sha256": tool.executable_sha256,
            "config_sha256": config_sha,
            "db_version": db.db_version,
            "db_updated_at": db.updated_at,
            "check_bundle_digest": db.check_bundle_digest,
            "scanners": sorted(scanners),
            "severities": sorted(severities),
            "effective_exit_code": effective_exit_code,
        }
    )


def _severity(value: object) -> str:
    return value if isinstance(value, str) and value in _SEVERITIES else "UNKNOWN"


def _checked_severity(item: Mapping[str, Any]) -> str:
    value = item.get("Severity")
    if value is not None and not isinstance(value, str):
        raise TrivyError("trivy_report_invalid")
    return _severity(value)


def _decode_trivy_report(
    raw: bytes,
    *,
    expected_version: str,
    allowed_artifact_types: frozenset[str],
) -> dict[str, Any]:
    try:
        decoded = identity_wire.decode_document(raw, max_bytes=MAX_TRIVY_REPORT_BYTES)
    except identity_wire.WireError:
        raise TrivyError("trivy_report_invalid") from None
    report = decoded.payload
    if not isinstance(report, dict):
        raise TrivyError("trivy_report_invalid")
    trivy_block = report.get("Trivy")
    if (
        type(report.get("SchemaVersion")) is not int
        or report.get("SchemaVersion") != 2
        or not isinstance(trivy_block, dict)
        or trivy_block.get("Version") != expected_version
        or report.get("ArtifactType") not in allowed_artifact_types
    ):
        raise TrivyError("trivy_report_invalid")
    if "Results" in report and not isinstance(report["Results"], list):
        raise TrivyError("trivy_report_invalid")
    metadata = report.get("Metadata", {})
    if not isinstance(metadata, dict):
        raise TrivyError("trivy_report_invalid")
    return report


def _sanitize_findings(
    report: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    results = report.get("Results", [])
    if not isinstance(results, list):
        raise TrivyError("trivy_report_invalid")
    findings: list[dict[str, Any]] = []
    misconfig_summary = {"fail": 0, "pass": 0, "exception": 0}
    for result in results:
        if not isinstance(result, dict):
            raise TrivyError("trivy_report_invalid")
        target = result.get("Target")
        if not isinstance(target, str):
            raise TrivyError("trivy_report_invalid")
        target_hash = _hash_text(target)
        secrets = result.get("Secrets", [])
        vulnerabilities = result.get("Vulnerabilities", [])
        misconfigurations = result.get("Misconfigurations", [])
        if not all(
            isinstance(value, list)
            for value in (secrets, vulnerabilities, misconfigurations)
        ):
            raise TrivyError("trivy_report_invalid")
        for item in secrets:
            if not isinstance(item, dict) or not isinstance(item.get("RuleID"), str):
                raise TrivyError("trivy_report_invalid")
            start = item.get("StartLine")
            if type(start) is not int or start < 1:
                raise TrivyError("trivy_report_invalid")
            finding: dict[str, Any] = {
                "kind": "secret",
                "rule_sha256": _hash_text(item["RuleID"]),
                "severity": _checked_severity(item),
                "target_sha256": target_hash,
                "start_line": start,
                "redacted": True,
            }
            end = item.get("EndLine")
            if type(end) is int and end >= start:
                finding["end_line"] = end
            findings.append(finding)
        for item in vulnerabilities:
            if not isinstance(item, dict) or not isinstance(
                item.get("VulnerabilityID"), str
            ):
                raise TrivyError("trivy_report_invalid")
            vuln_id = item["VulnerabilityID"]
            if not _SAFE_ID.fullmatch(vuln_id):
                raise TrivyError("trivy_report_invalid")
            finding = {
                "kind": "vulnerability",
                "vulnerability_sha256": _hash_text(vuln_id),
                "severity": _checked_severity(item),
                "target_sha256": target_hash,
                "redacted": True,
            }
            package = item.get("PkgName")
            if isinstance(package, str):
                finding["package_sha256"] = _hash_text(package)
            findings.append(finding)
        for item in misconfigurations:
            if not isinstance(item, dict) or not isinstance(item.get("ID"), str):
                raise TrivyError("trivy_report_invalid")
            status = item.get("Status")
            if not isinstance(status, str) or status not in {
                "FAIL",
                "PASS",
                "EXCEPTION",
            }:
                raise TrivyError("trivy_report_invalid")
            misconfig_summary[status.lower()] += 1
            if status != "FAIL":
                continue
            findings.append(
                {
                    "kind": "misconfiguration",
                    "rule_sha256": _hash_text(item["ID"]),
                    "severity": _checked_severity(item),
                    "target_sha256": target_hash,
                    "redacted": True,
                }
            )
    return findings, misconfig_summary


def _sanitize(report: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Validate Trivy filesystem SchemaVersion 2 JSON and return sanitized findings."""
    if not isinstance(report, Mapping):
        raise TrivyError("trivy_report_invalid")
    trivy_block = report.get("Trivy")
    if (
        type(report.get("SchemaVersion")) is not int
        or report.get("SchemaVersion") != 2
        or not isinstance(trivy_block, Mapping)
        or trivy_block.get("Version") != TRIVY_VERSION
        or report.get("ArtifactType") != "filesystem"
    ):
        raise TrivyError("trivy_report_invalid")
    metadata = report.get("Metadata", {})
    if not isinstance(metadata, Mapping):
        raise TrivyError("trivy_report_invalid")
    return _sanitize_findings(report)


def _extract_inventory_packages(
    report: Mapping[str, Any],
) -> tuple[tuple[TrivyInventoryPackage, ...], bool, tuple[str, ...]]:
    results = report.get("Results", [])
    if not isinstance(results, list):
        raise TrivyError("trivy_report_invalid")
    packages: list[TrivyInventoryPackage] = []
    inadequacy_reasons: list[str] = []
    for result in results:
        if not isinstance(result, dict):
            raise TrivyError("trivy_report_invalid")
        target = result.get("Target")
        if not isinstance(target, str):
            raise TrivyError("trivy_report_invalid")
        target_class = (
            result.get("Class") if isinstance(result.get("Class"), str) else None
        )
        eco_type = result.get("Type") if isinstance(result.get("Type"), str) else None
        raw_pkgs = result.get("Packages", [])
        if not isinstance(raw_pkgs, list):
            raise TrivyError("trivy_report_invalid")
        for pkg in raw_pkgs:
            if not isinstance(pkg, dict):
                raise TrivyError("trivy_report_invalid")
            name = pkg.get("Name")
            version = pkg.get("Version")
            if not isinstance(name, str) or not name or not isinstance(version, str):
                raise TrivyError("trivy_report_invalid")
            ident = pkg.get("Identifier")
            purl: str | None = None
            uid: str | None = None
            if isinstance(ident, dict):
                if isinstance(ident.get("PURL"), str) and ident["PURL"].strip():
                    purl = ident["PURL"].strip()
                if isinstance(ident.get("UID"), str) and ident["UID"].strip():
                    uid = ident["UID"].strip()
            pkg_id = pkg.get("ID") if isinstance(pkg.get("ID"), str) else None
            rel = (
                pkg.get("Relationship")
                if isinstance(pkg.get("Relationship"), str)
                else None
            )
            analyzed_by = (
                pkg.get("AnalyzedBy")
                if isinstance(pkg.get("AnalyzedBy"), str)
                else None
            )
            packages.append(
                TrivyInventoryPackage(
                    target=target,
                    target_class=target_class,
                    ecosystem_type=eco_type,
                    package_id=pkg_id,
                    name=name,
                    version=version,
                    purl=purl,
                    uid=uid,
                    relationship=rel,
                    analyzed_by=analyzed_by,
                )
            )
            if not version or (purl is None and eco_type is None):
                inadequacy_reasons.append(f"incomplete_package_attributes:{name}")
    if "Results" not in report:
        inadequacy_reasons.append("results_absent")
    adequate = len(inadequacy_reasons) == 0
    return tuple(packages), adequate, tuple(dict.fromkeys(inadequacy_reasons))


def _target_trivy_subcommand(bound_target: BoundTrivyTarget) -> tuple[str, str]:
    if bound_target.target.kind == "image":
        assert bound_target.target.image_ref is not None
        return "image", bound_target.target.image_ref
    assert bound_target.target.resolved_path is not None
    return "fs", str(bound_target.target.resolved_path)


def _allowed_artifact_types_for_target(kind: TargetKind) -> frozenset[str]:
    if kind == "image":
        return frozenset({"container_image"})
    return frozenset({"filesystem"})


def _bind_config_file(
    config_path: Path | str, *, root: Path | None
) -> tuple[Path, str]:
    cfg = Path(config_path)
    if not cfg.is_absolute():
        if root is None:
            raise TrivyError("trivy_config_missing")
        cfg = (root / cfg).resolve()
    else:
        cfg = cfg.resolve()
    if cfg.is_symlink() or not cfg.is_file():
        raise TrivyError("trivy_config_missing")
    config_sha = "sha256:" + _observe_regular_sha256(
        cfg, error_code="trivy_config_missing", max_bytes=MAX_TRIVY_CONFIG_BYTES
    )
    return cfg, config_sha


def _check_target_digest(
    bound_target: BoundTrivyTarget,
) -> tuple[str | None, str | None]:
    after_target: str | None = None
    if bound_target.target.resolved_path is not None:
        try:
            after_target = _target_digest(bound_target.target.resolved_path)
        except TrivyError:
            return None, "trivy_target_changed"
    if after_target is not None and after_target != bound_target.target.input_sha256:
        return after_target, "trivy_target_changed"
    return after_target, None


def _check_config_digest(
    config_path: Path | None,
    expected_sha: str | None,
) -> tuple[str | None, str | None]:
    if config_path is None:
        if expected_sha is not None:
            return None, "trivy_config_changed"
        return None, None
    try:
        after_config = "sha256:" + _observe_regular_sha256(
            config_path,
            error_code="trivy_config_missing",
            max_bytes=MAX_TRIVY_CONFIG_BYTES,
        )
    except TrivyError:
        return None, "trivy_config_changed"
    if expected_sha is not None and after_config != expected_sha:
        return after_config, "trivy_config_changed"
    return after_config, None


def _check_post_digests(
    bound_target: BoundTrivyTarget,
) -> tuple[str | None, str | None, str | None]:
    after_target, target_err = _check_target_digest(bound_target)
    after_config, config_err = _check_config_digest(
        bound_target.config_path, bound_target.config_sha256
    )
    if target_err is not None:
        return after_target, after_config, target_err
    if config_err is not None:
        return after_target, after_config, config_err
    return after_target, after_config, None


def _raw_artifact_kind_for_fs_scanners(
    scanners: Sequence[str],
) -> FsRawArtifactKind:
    """Select canonical filesystem raw artifact kind shared by producer & reader."""
    if "vuln" in scanners:
        return "trivy_filesystem_report_raw"
    return "trivy_rule_report_raw"


def _validate_fs_raw_artifact_scanners(
    artifact_kind: FsRawArtifactKind,
    scanners: object,
) -> bool:
    """Validate scanners list against shared kind-specific allow/require spec."""
    if not isinstance(scanners, list) or not scanners:
        return False
    if any(not isinstance(item, str) for item in scanners):
        return False
    if len(set(scanners)) != len(scanners):
        return False
    allowed, required = _FS_RAW_ARTIFACT_SCANNER_SPECS[artifact_kind]
    scanner_set = set(scanners)
    return scanner_set <= allowed and required <= scanner_set


def _deliver_raw_report_artifact(
    raw_artifact_dir: Path | str | None,
    *,
    raw: bytes | None,
    report_sha256: str | None,
    invocation_id: str,
    artifact_kind: RawArtifactKind,
    metadata: Mapping[str, Any],
    unavailable_reason: str | None = None,
) -> RawArtifactDeliveryReceipt:
    """Persist unmodified native Trivy JSON to a controlled directory before temp cleanup.

    Delivery errors never alter or replace the authentic tool exit code or findings.
    """
    if raw is None or report_sha256 is None:
        return RawArtifactDeliveryReceipt(
            status="not_available",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=None,
            size_bytes=None,
            restricted_access=True,
            error=unavailable_reason,
        )
    if raw_artifact_dir is None:
        return RawArtifactDeliveryReceipt(
            status="not_requested",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error=None,
        )
    raw_root = Path(raw_artifact_dir)
    if raw_root.is_symlink():
        return RawArtifactDeliveryReceipt(
            status="failed",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error="raw_artifact_dir_symlink",
        )
    if raw_root.exists() and not raw_root.is_dir():
        return RawArtifactDeliveryReceipt(
            status="failed",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error="raw_artifact_dir_invalid",
        )
    if artifact_kind in (
        "trivy_rule_report_raw",
        "trivy_filesystem_report_raw",
    ) and not _validate_fs_raw_artifact_scanners(
        artifact_kind, metadata.get("scanners")
    ):
        return RawArtifactDeliveryReceipt(
            status="failed",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error="raw_artifact_metadata_invalid",
        )
    raw_filename = _RAW_ARTIFACT_KIND_FILENAMES[artifact_kind]
    try:
        raw_root.mkdir(parents=True, exist_ok=True)
        inv_dir = raw_root / invocation_id
        inv_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
        raw_path = inv_dir / raw_filename
        commit_bytes(raw_path, raw, replace_policy="create_only", mode=0o600)
        verify_obs = observe_bytes(
            raw_path,
            ReadContract(
                max_bytes=MAX_TRIVY_REPORT_BYTES,
                follow_symlinks=False,
                include_bytes=False,
            ),
        )
        if (
            verify_obs.status != "observed"
            or not verify_obs.sha256
            or f"sha256:{verify_obs.sha256}" != report_sha256
            or verify_obs.length != len(raw)
        ):
            return RawArtifactDeliveryReceipt(
                status="failed",
                invocation_id=invocation_id,
                artifact_kind=artifact_kind,
                artifact_path=None,
                manifest_path=None,
                sha256=report_sha256,
                size_bytes=len(raw),
                restricted_access=True,
                error="raw_artifact_digest_mismatch",
            )
        manifest_doc: dict[str, Any] = {
            "kind": RAW_ARTIFACT_MANIFEST_KIND,
            "schema_version": RAW_ARTIFACT_SCHEMA_VERSION,
            "invocation_id": invocation_id,
            "artifact_kind": artifact_kind,
            "raw_filename": raw_filename,
            "sha256": report_sha256,
            "size_bytes": len(raw),
            "restricted_access": True,
            **dict(metadata),
        }
        manifest_bytes = (
            json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        manifest_sha = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
        manifest_path = inv_dir / "artifact-manifest.json"
        commit_bytes(
            manifest_path, manifest_bytes, replace_policy="create_only", mode=0o600
        )
        return RawArtifactDeliveryReceipt(
            status="delivered",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=str(raw_path),
            manifest_path=str(manifest_path),
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error=None,
            manifest_sha256=manifest_sha,
        )
    except OSError:
        return RawArtifactDeliveryReceipt(
            status="failed",
            invocation_id=invocation_id,
            artifact_kind=artifact_kind,
            artifact_path=None,
            manifest_path=None,
            sha256=report_sha256,
            size_bytes=len(raw),
            restricted_access=True,
            error="raw_artifact_delivery_failed",
        )


def _is_safe_artifact_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith(".")
        and ".." not in value
        and bool(_SAFE_ID.fullmatch(value))
    )


def _is_sha256_prefixed(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_PREFIXED_RE.fullmatch(value))


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def read_raw_report_artifact(
    path: Path | str,
    *,
    expected_sha256: str | None = None,
    expected_invocation_id: str | None = None,
    expected_manifest_sha256: str | None = None,
    expected_artifact_kind: RawArtifactKind | None = None,
    expected_target_sha256: str | None = None,
    expected_source_digest: str | None = None,
    expected_tool_version: str | None = None,
    expected_tool_executable_sha256: str | None = None,
    expected_native_exit_code: int | None = _UNSET,
    expected_receipt: RawArtifactDeliveryReceipt | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Independently read and verify a controlled raw Trivy report artifact.

    Strictly validates manifest schema types, ``artifact_kind`` / filename pairing,
    raw JSON consistency, and optional trusted manifest digest or expected
    execution identity. Explicitly reports which metadata fields were verified vs
    left unverified when no trusted comparison source was provided.
    """
    if expected_receipt is not None:
        if (
            expected_receipt.status != "delivered"
            or not expected_receipt.manifest_sha256
        ):
            raise TrivyError("trivy_raw_artifact_mismatch")
        if (
            expected_invocation_id is not None
            and expected_invocation_id != expected_receipt.invocation_id
        ):
            raise TrivyError("trivy_raw_artifact_mismatch")
        if expected_sha256 is not None and expected_sha256 != expected_receipt.sha256:
            raise TrivyError("trivy_raw_artifact_mismatch")
        if (
            expected_manifest_sha256 is not None
            and expected_manifest_sha256 != expected_receipt.manifest_sha256
        ):
            raise TrivyError("trivy_raw_artifact_mismatch")
        if (
            expected_artifact_kind is not None
            and expected_artifact_kind != expected_receipt.artifact_kind
        ):
            raise TrivyError("trivy_raw_artifact_mismatch")
        expected_invocation_id = expected_receipt.invocation_id
        expected_sha256 = expected_receipt.sha256
        expected_manifest_sha256 = expected_receipt.manifest_sha256
        expected_artifact_kind = expected_receipt.artifact_kind

    candidate = Path(path)
    manifest_path = (
        candidate / "artifact-manifest.json" if candidate.is_dir() else candidate
    )
    obs_man = observe_bytes(
        manifest_path,
        ReadContract(max_bytes=1024 * 1024, follow_symlinks=False, include_bytes=True),
    )
    if obs_man.status != "observed" or not obs_man.sha256:
        raise TrivyError("trivy_raw_artifact_invalid")
    observed_manifest_sha = f"sha256:{obs_man.sha256}"
    if (
        expected_manifest_sha256 is not None
        and observed_manifest_sha != expected_manifest_sha256
    ):
        raise TrivyError("trivy_raw_artifact_manifest_mismatch")
    try:
        decoded = identity_wire.decode_document(
            obs_man.require_bytes(), max_bytes=1024 * 1024
        )
    except identity_wire.WireError:
        raise TrivyError("trivy_raw_artifact_invalid") from None
    manifest = decoded.payload
    if not isinstance(manifest, Mapping) or "verification" in manifest:
        raise TrivyError("trivy_raw_artifact_invalid")
    artifact_kind = manifest.get("artifact_kind")
    raw_filename = manifest.get("raw_filename")
    if (
        manifest.get("kind") != RAW_ARTIFACT_MANIFEST_KIND
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != RAW_ARTIFACT_SCHEMA_VERSION
        or manifest.get("restricted_access") is not True
        or not _is_safe_artifact_token(manifest.get("invocation_id"))
        or not isinstance(artifact_kind, str)
        or artifact_kind not in _RAW_ARTIFACT_KIND_FILENAMES
        or not isinstance(raw_filename, str)
        or not _is_safe_artifact_token(raw_filename)
        or raw_filename != _RAW_ARTIFACT_KIND_FILENAMES[artifact_kind]
        or not _is_sha256_prefixed(manifest.get("sha256"))
        or type(manifest.get("size_bytes")) is not int
        or manifest["size_bytes"] < 0
        or not _is_sha256_prefixed(manifest.get("target_sha256"))
        or not isinstance(manifest.get("tool_version"), str)
        or not manifest["tool_version"].strip()
        or (
            manifest.get("tool_executable_sha256") is not None
            and not _is_hex64(manifest.get("tool_executable_sha256"))
        )
        or (
            manifest.get("config_sha256") is not None
            and not _is_sha256_prefixed(manifest.get("config_sha256"))
        )
        or (
            manifest.get("native_exit_code") is not None
            and type(manifest.get("native_exit_code")) is not int
        )
    ):
        raise TrivyError("trivy_raw_artifact_invalid")

    if artifact_kind == "trivy_vuln_report_raw":
        eval_source = manifest.get("evaluation_source")
        source_format = manifest.get("source_format")
        if (
            not isinstance(eval_source, str)
            or not isinstance(source_format, str)
            or (eval_source, source_format) not in _VULN_SOURCE_FORMAT_ARTIFACT_TYPES
            or not _is_sha256_prefixed(manifest.get("source_digest"))
            or (
                eval_source == "target"
                and manifest.get("source_digest") != manifest.get("target_sha256")
            )
        ):
            raise TrivyError("trivy_raw_artifact_invalid")
    elif artifact_kind in ("trivy_rule_report_raw", "trivy_filesystem_report_raw"):
        scanners_val = manifest.get("scanners")
        severities_val = manifest.get("severities")
        if (
            not _validate_fs_raw_artifact_scanners(artifact_kind, scanners_val)
            or not isinstance(severities_val, list)
            or not severities_val
            or any(
                not isinstance(s, str) or s not in _SEVERITIES for s in severities_val
            )
            or len(set(severities_val)) != len(severities_val)
        ):
            raise TrivyError("trivy_raw_artifact_invalid")
    else:
        raise TrivyError("trivy_raw_artifact_invalid")

    if (
        expected_invocation_id is not None
        and manifest["invocation_id"] != expected_invocation_id
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    if expected_sha256 is not None and manifest["sha256"] != expected_sha256:
        raise TrivyError("trivy_raw_artifact_mismatch")
    if expected_artifact_kind is not None and artifact_kind != expected_artifact_kind:
        raise TrivyError("trivy_raw_artifact_mismatch")
    if (
        expected_target_sha256 is not None
        and manifest["target_sha256"] != expected_target_sha256
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    if (
        expected_source_digest is not None
        and manifest.get("source_digest") != expected_source_digest
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    if (
        expected_tool_version is not None
        and manifest["tool_version"] != expected_tool_version
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    if (
        expected_tool_executable_sha256 is not None
        and manifest.get("tool_executable_sha256") != expected_tool_executable_sha256
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    if expected_native_exit_code is not _UNSET and (
        type(expected_native_exit_code) is bool
        or manifest.get("native_exit_code") != expected_native_exit_code
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")

    raw_file = manifest_path.parent / raw_filename
    obs_raw = observe_bytes(
        raw_file,
        ReadContract(
            max_bytes=MAX_TRIVY_REPORT_BYTES,
            follow_symlinks=False,
            include_bytes=True,
        ),
    )
    if obs_raw.status != "observed" or not obs_raw.sha256:
        raise TrivyError("trivy_raw_artifact_invalid")
    if (
        f"sha256:{obs_raw.sha256}" != manifest["sha256"]
        or obs_raw.length != manifest["size_bytes"]
    ):
        raise TrivyError("trivy_raw_artifact_mismatch")
    raw_bytes = obs_raw.require_bytes()

    # Cross-check decoded Trivy JSON version and ArtifactType against manifest kind.
    allowed_artifact_types: frozenset[str]
    if artifact_kind == "trivy_vuln_report_raw":
        allowed_artifact_types = _VULN_SOURCE_FORMAT_ARTIFACT_TYPES[
            (manifest["evaluation_source"], manifest["source_format"])
        ]
    else:
        allowed_artifact_types = frozenset({"filesystem"})
    try:
        _decode_trivy_report(
            raw_bytes,
            expected_version=manifest["tool_version"],
            allowed_artifact_types=allowed_artifact_types,
        )
    except TrivyError:
        raise TrivyError("trivy_raw_artifact_mismatch") from None

    metadata_fields = sorted(
        key
        for key in manifest
        if key not in {"kind", "schema_version", "restricted_access"}
    )
    if expected_manifest_sha256 is not None:
        verified_fields = list(metadata_fields)
        unverified_fields: list[str] = []
    else:
        verified_set: set[str] = {
            "sha256",
            "size_bytes",
            "raw_filename",
            "tool_version",
        }
        if expected_invocation_id is not None:
            verified_set.add("invocation_id")
        if expected_artifact_kind is not None:
            verified_set.add("artifact_kind")
        if expected_target_sha256 is not None:
            verified_set.add("target_sha256")
        if expected_source_digest is not None:
            verified_set.add("source_digest")
        if expected_tool_executable_sha256 is not None:
            verified_set.add("tool_executable_sha256")
        if expected_native_exit_code is not _UNSET:
            verified_set.add("native_exit_code")
        verified_fields = sorted(verified_set & set(metadata_fields))
        unverified_fields = sorted(set(metadata_fields) - verified_set)

    result_manifest = dict(manifest)
    result_manifest["verification"] = {
        "manifest_sha256": observed_manifest_sha,
        "manifest_digest_verified": expected_manifest_sha256 is not None,
        "raw_bytes_verified": True,
        "verified_fields": verified_fields,
        "unverified_fields": unverified_fields,
    }
    return raw_bytes, result_manifest


def observe_inventory(
    bound_target: BoundTrivyTarget,
    *,
    include_vulnerabilities: bool = False,
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> TrivyInventoryObservation:
    """Extract native Trivy JSON inventory (``--list-all-pkgs``) for one bound target."""
    effective_admission = admission_fn or bound_target.admission_fn
    subcmd, target_arg = _target_trivy_subcommand(bound_target)
    cwd = bound_target.target.root or Path.cwd()
    verified_exe_sha = _recheck_bound_target_binary(bound_target)
    pre_cfg, pre_cfg_err = _check_config_digest(
        bound_target.config_path, bound_target.config_sha256
    )
    if pre_cfg_err is not None:
        return TrivyInventoryObservation(
            bound_target=bound_target,
            status="error",
            reason=pre_cfg_err,
            native_exit_code=None,
            launch_outcome=evidence_process.LaunchOutcome(
                launch_status="preparation_refused",
                started=False,
                process_exit=None,
                spawn_error=pre_cfg_err,
                argv=(),
                stdout="",
                stderr="",
            ),
            artifact_type=None,
            results_present=False,
            packages=(),
            adequate_for_sbom_vuln_eval=False,
            inadequacy_reasons=(),
            target_after_sha256=None,
            config_after_sha256=pre_cfg,
            raw_report_bytes=None,
            raw_report_sha256=None,
            sanitized_findings=(),
        )
    with tempfile.TemporaryDirectory(prefix="eci-trivy-inv-") as temporary:
        report_path = Path(temporary) / "inventory.json"
        command = [
            str(bound_target.binary_path),
            subcmd,
            target_arg,
            "--scanners",
            "vuln" if include_vulnerabilities else "",
            "--list-all-pkgs",
            "--format",
            "json",
            "--output",
            str(report_path),
            "--quiet",
            "--no-progress",
            "--config",
            str(bound_target.config_path)
            if bound_target.config_path is not None
            else "",
            "--ignorefile",
            "",
            "--secret-config",
            "",
            "--exit-code",
            "0",
        ]
        if bound_target.cache_dir is not None:
            command.extend(["--cache-dir", str(bound_target.cache_dir)])
        if include_vulnerabilities and bound_target.db.mode == "offline_pinned":
            command.extend(["--skip-db-update", "--offline-scan"])
        _authorize_and_verify_launch(
            binary_path=bound_target.binary_path,
            expected_sha=verified_exe_sha,
            access_id="trivy/inventory",
            version=bound_target.tool.asset.version,
            argv=command,
            admission_fn=effective_admission,
        )
        outcome = _run_trivy_command(
            command,
            cwd=cwd,
            child_env=bound_target.child_env,
            timeout=timeout,
            runner=runner,
        )
        raw: bytes | None = None
        report: dict[str, Any] = {}
        packages: tuple[TrivyInventoryPackage, ...] = ()
        adequate = False
        inadequacy_reasons: tuple[str, ...] = ()
        sanitized_findings: list[dict[str, Any]] = []
        report_error: str | None = None

        if not outcome.started:
            report_error = outcome.spawn_error or "trivy_spawn_failed"
        elif outcome.process_exit != 0:
            report_error = (
                "trivy_db_missing"
                if "--skip-db-update" in (outcome.stderr or "")
                else "trivy_inventory_failed"
            )
        elif not report_path.is_file():
            report_error = "trivy_report_missing"
        else:
            obs_file = observe_bytes(
                report_path,
                ReadContract(
                    max_bytes=MAX_TRIVY_REPORT_BYTES,
                    follow_symlinks=False,
                    include_bytes=True,
                ),
            )
            if obs_file.status != "observed":
                report_error = "trivy_report_invalid"
            else:
                raw = obs_file.require_bytes()
                try:
                    report = _decode_trivy_report(
                        raw,
                        expected_version=bound_target.tool.asset.version,
                        allowed_artifact_types=_allowed_artifact_types_for_target(
                            bound_target.target.kind
                        ),
                    )
                    packages, adequate, inadequacy_reasons = (
                        _extract_inventory_packages(report)
                    )
                    sanitized_findings, _ = _sanitize_findings(report)
                except TrivyError as err:
                    report_error = err.code
                    report = {}

    after_target, after_config, toctou_err = _check_post_digests(bound_target)
    if toctou_err is not None:
        report_error = toctou_err

    status: Literal["observed", "error"] = (
        "observed" if report_error is None else "error"
    )
    return TrivyInventoryObservation(
        bound_target=bound_target,
        status=status,
        reason=report_error,
        native_exit_code=outcome.process_exit,
        launch_outcome=outcome,
        artifact_type=(
            report.get("ArtifactType")
            if isinstance(report.get("ArtifactType"), str)
            else None
        ),
        results_present="Results" in report,
        packages=packages,
        adequate_for_sbom_vuln_eval=adequate and status == "observed",
        inadequacy_reasons=inadequacy_reasons,
        target_after_sha256=after_target,
        config_after_sha256=after_config,
        raw_report_bytes=raw if status == "observed" else None,
        raw_report_sha256=(
            "sha256:" + hashlib.sha256(raw).hexdigest() if raw is not None else None
        ),
        sanitized_findings=tuple(sanitized_findings),
    )


def _verify_sbom_package_coverage(
    sbom_doc: Mapping[str, Any],
    sbom_format: SbomFormat,
    expected_packages: Sequence[TrivyInventoryPackage],
) -> tuple[str, int, tuple[str, ...]]:
    entries: list[tuple[tuple[str, ...], str | None, str | None]] = []
    if sbom_format == "cyclonedx":
        if sbom_doc.get("bomFormat") != "CycloneDX" or not isinstance(
            sbom_doc.get("specVersion"), str
        ):
            raise TrivyError("trivy_sbom_invalid")
        spec_version = sbom_doc["specVersion"]
        components = sbom_doc.get("components", [])
        if not isinstance(components, list):
            raise TrivyError("trivy_sbom_invalid")
        for comp in components:
            if not isinstance(comp, dict):
                raise TrivyError("trivy_sbom_invalid")
            raw_purl = comp.get("purl")
            purls = (
                (raw_purl.strip(),)
                if isinstance(raw_purl, str) and raw_purl.strip()
                else ()
            )
            comp_name = comp.get("name") if isinstance(comp.get("name"), str) else None
            comp_ver = (
                comp.get("version") if isinstance(comp.get("version"), str) else None
            )
            entries.append((purls, comp_name, comp_ver))
    else:
        spdx_version = sbom_doc.get("spdxVersion")
        if not isinstance(spdx_version, str) or not spdx_version.startswith("SPDX-"):
            raise TrivyError("trivy_sbom_invalid")
        spec_version = spdx_version
        packages = sbom_doc.get("packages", [])
        if not isinstance(packages, list):
            raise TrivyError("trivy_sbom_invalid")
        for pkg_obj in packages:
            if not isinstance(pkg_obj, dict):
                raise TrivyError("trivy_sbom_invalid")
            pkg_name = (
                pkg_obj.get("name") if isinstance(pkg_obj.get("name"), str) else None
            )
            pkg_ver = (
                pkg_obj.get("versionInfo")
                if isinstance(pkg_obj.get("versionInfo"), str)
                else None
            )
            ext_refs = pkg_obj.get("externalRefs", [])
            found_purls: list[str] = []
            if isinstance(ext_refs, list):
                for ref in ext_refs:
                    if (
                        isinstance(ref, dict)
                        and ref.get("referenceType") == "purl"
                        and isinstance(ref.get("referenceLocator"), str)
                        and ref["referenceLocator"].strip()
                    ):
                        found_purls.append(ref["referenceLocator"].strip())
            entries.append((tuple(found_purls), pkg_name, pkg_ver))

    # Match 1-to-1 with strict identity: explicit PURLs NEVER fall back to
    # (name, version), and one SBOM component can satisfy at most one package.
    used = [False] * len(entries)
    missing: list[str] = []
    with_purl = [pkg for pkg in expected_packages if pkg.purl is not None]
    without_purl = [pkg for pkg in expected_packages if pkg.purl is None]

    for pkg in with_purl:
        assert pkg.purl is not None
        matched_idx: int | None = None
        for idx, (entry_purls, _ename, _ever) in enumerate(entries):
            if not used[idx] and pkg.purl in entry_purls:
                matched_idx = idx
                break
        if matched_idx is None:
            missing.append(pkg.purl)
        else:
            used[matched_idx] = True

    for pkg in without_purl:
        matched_idx = None
        for idx, (entry_purls, ename, ever) in enumerate(entries):
            if (
                not used[idx]
                and not entry_purls
                and ename == pkg.name
                and ever == pkg.version
            ):
                matched_idx = idx
                break
        if matched_idx is None:
            eco = pkg.ecosystem_type or "unknown"
            missing.append(f"{eco}:{pkg.name}@{pkg.version}")
        else:
            used[matched_idx] = True

    return spec_version, len(entries), tuple(sorted(missing))


def convert_sbom(
    inventory: TrivyInventoryObservation,
    *,
    sbom_format: SbomFormat = "cyclonedx",
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> TrivySbomArtifact:
    """Convert an observed Trivy JSON inventory to CycloneDX/SPDX-JSON without rescanning."""
    if sbom_format not in _SBOM_FORMATS:
        raise TrivyError("trivy_sbom_format_invalid")
    if (
        inventory.status != "observed"
        or inventory.raw_report_bytes is None
        or inventory.raw_report_sha256 is None
    ):
        raise TrivyError("trivy_inventory_unavailable")
    actual_inv_sha = "sha256:" + hashlib.sha256(inventory.raw_report_bytes).hexdigest()
    if actual_inv_sha != inventory.raw_report_sha256:
        raise TrivyError("trivy_inventory_digest_mismatch")

    bound_target = inventory.bound_target
    verified_exe_sha = _recheck_bound_target_binary(bound_target)
    effective_admission = admission_fn or bound_target.admission_fn
    cwd = bound_target.target.root or Path.cwd()
    with tempfile.TemporaryDirectory(prefix="eci-trivy-sbom-") as temporary:
        temp_dir = Path(temporary)
        inv_path = temp_dir / "inventory.json"
        sbom_path = temp_dir / (
            "sbom.cdx.json" if sbom_format == "cyclonedx" else "sbom.spdx.json"
        )
        inv_path.write_bytes(inventory.raw_report_bytes)
        command = [
            str(bound_target.binary_path),
            "convert",
            "--format",
            sbom_format,
            "--output",
            str(sbom_path),
            "--quiet",
            "--config",
            "",
            "--ignorefile",
            "",
            str(inv_path),
        ]
        _authorize_and_verify_launch(
            binary_path=bound_target.binary_path,
            expected_sha=verified_exe_sha,
            access_id="trivy/convert",
            version=bound_target.tool.asset.version,
            argv=command,
            admission_fn=effective_admission,
        )
        outcome = _run_trivy_command(
            command,
            cwd=cwd,
            child_env=bound_target.child_env,
            timeout=timeout,
            runner=runner,
        )
        if not outcome.started:
            raise TrivyError(
                outcome.spawn_error or "trivy_spawn_failed",
                native_exit_code=outcome.process_exit,
            )
        if outcome.process_exit != 0:
            raise TrivyError(
                "trivy_convert_failed", native_exit_code=outcome.process_exit
            )
        if not sbom_path.is_file():
            raise TrivyError("trivy_sbom_missing")
        obs_sbom = observe_bytes(
            sbom_path,
            ReadContract(
                max_bytes=MAX_TRIVY_REPORT_BYTES,
                follow_symlinks=False,
                include_bytes=True,
            ),
        )
        if obs_sbom.status != "observed":
            raise TrivyError("trivy_sbom_invalid")
        sbom_bytes = obs_sbom.require_bytes()

    try:
        decoded = identity_wire.decode_document(
            sbom_bytes, max_bytes=MAX_TRIVY_REPORT_BYTES
        )
    except identity_wire.WireError:
        raise TrivyError("trivy_sbom_invalid") from None
    if not isinstance(decoded.payload, Mapping):
        raise TrivyError("trivy_sbom_invalid")
    spec_version, pkg_count, missing = _verify_sbom_package_coverage(
        decoded.payload, sbom_format, inventory.packages
    )
    if missing:
        raise TrivyError("trivy_sbom_coverage_mismatch")
    return TrivySbomArtifact(
        sbom_format=sbom_format,
        spec_version=spec_version,
        source_inventory_sha256=inventory.raw_report_sha256,
        target_sha256=bound_target.target.input_sha256,
        tool=bound_target.tool,
        sbom_bytes=sbom_bytes,
        sbom_sha256="sha256:" + hashlib.sha256(sbom_bytes).hexdigest(),
        package_count=pkg_count,
        coverage_verified=True,
        missing_packages=missing,
        adequate_for_vuln_eval=inventory.adequate_for_sbom_vuln_eval,
        native_exit_code=outcome.process_exit,
        launch_outcome=outcome,
    )


def evaluate_vulnerabilities(
    bound_target: BoundTrivyTarget,
    *,
    sbom: TrivySbomArtifact | None = None,
    severities: Sequence[str] | None = None,
    config_path: Path | str | None = _UNSET,
    cache_dir: Path | str | None = None,
    db_mode: DbMode | None = None,
    exit_code: int | None = None,
    raw_artifact_dir: Path | str | None = None,
    invocation_id: str | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> TrivyVulnerabilityEvaluation:
    """Evaluate vulnerabilities independently against a verified SBOM or original target."""
    if exit_code is not None and (type(exit_code) is not int or exit_code < 0):
        raise TrivyError("trivy_exit_code_invalid")
    if invocation_id is not None and not _is_safe_artifact_token(invocation_id):
        raise TrivyError("trivy_invocation_id_invalid")
    effective_invocation_id = invocation_id or f"trivy-vuln-{uuid4().hex}"
    effective_exit = 0 if exit_code is None else exit_code
    effective_severities = (
        bound_target.severities
        if severities is None
        else tuple(dict.fromkeys(severities))
    )
    if not effective_severities or any(
        not isinstance(item, str) or item not in _SEVERITIES
        for item in effective_severities
    ):
        raise TrivyError("trivy_severities_invalid")
    effective_db_mode: DbMode = bound_target.db.mode if db_mode is None else db_mode
    if effective_db_mode not in {"offline_pinned", "online"}:
        raise TrivyError("trivy_db_mode_invalid")
    effective_cache_dir = (
        Path(cache_dir).resolve() if cache_dir is not None else bound_target.cache_dir
    )

    if sbom is not None:
        if sbom.target_sha256 != bound_target.target.input_sha256:
            raise TrivyError("trivy_sbom_target_mismatch")
        if not sbom.coverage_verified or not sbom.adequate_for_vuln_eval:
            raise TrivyError("trivy_sbom_inadequate_for_vuln_eval")
        if "sha256:" + hashlib.sha256(sbom.sbom_bytes).hexdigest() != sbom.sbom_sha256:
            raise TrivyError("trivy_sbom_digest_mismatch")

    eval_source: Literal["sbom", "target"] = "sbom" if sbom is not None else "target"
    source_format = sbom.sbom_format if sbom is not None else bound_target.target.kind
    source_digest = (
        sbom.sbom_sha256 if sbom is not None else bound_target.target.input_sha256
    )

    if config_path is _UNSET:
        effective_config_path = bound_target.config_path
        effective_config_sha = bound_target.config_sha256
        pre_cfg_after, pre_cfg_err = _check_config_digest(
            effective_config_path, effective_config_sha
        )
        if pre_cfg_err is not None:
            no_launch = evidence_process.LaunchOutcome(
                launch_status="preparation_refused",
                started=False,
                process_exit=None,
                spawn_error=pre_cfg_err,
                argv=(),
                stdout="",
                stderr="",
            )
            raw_delivery = _deliver_raw_report_artifact(
                raw_artifact_dir,
                raw=None,
                report_sha256=None,
                invocation_id=effective_invocation_id,
                artifact_kind="trivy_vuln_report_raw",
                metadata={},
                unavailable_reason=pre_cfg_err,
            )
            return TrivyVulnerabilityEvaluation(
                status="error",
                reason=pre_cfg_err,
                evaluation_source=eval_source,
                source_digest=source_digest,
                target_sha256=bound_target.target.input_sha256,
                native_exit_code=None,
                launch_outcome=no_launch,
                findings=(),
                report_sha256=None,
                db=bound_target.db,
                evaluation_cache_key=None,
                tool=bound_target.tool,
                artifact_type=None,
                coverage={
                    "artifact_type": None,
                    "results_present": False,
                    "process_terminated": False,
                    "report_valid": False,
                    "scan_completed": False,
                    "evaluation_source": eval_source,
                    "rule_closure_verified": False,
                },
                policy={
                    "config_sha256": effective_config_sha,
                    "config_after_sha256": pre_cfg_after,
                    "config_scope": "explicit-file-only",
                    "effective_exit_code": effective_exit,
                    "exit_code_source": "cli"
                    if exit_code is not None
                    else "default-zero",
                    "severities": list(effective_severities),
                    "implicit_config": False,
                    "implicit_ignore": False,
                    "env_isolated": True,
                    "ignored_env_keys": list(bound_target.ignored_env_keys),
                },
                raw_delivery=raw_delivery,
            )
    elif config_path is None:
        effective_config_path = None
        effective_config_sha = None
    else:
        effective_config_path, effective_config_sha = _bind_config_file(
            config_path, root=bound_target.target.root
        )

    verified_exe_sha = _recheck_bound_target_binary(bound_target)
    effective_admission = admission_fn or bound_target.admission_fn
    cwd = bound_target.target.root or Path.cwd()

    # Observe live DB metadata for effective_cache_dir prior to vulnerability evaluation
    # so DB updates invalidate evaluation_cache_key without re-extracting inventory.
    version_argv = [str(bound_target.binary_path), "version", "--format", "json"]
    if effective_cache_dir is not None:
        version_argv.extend(["--cache-dir", str(effective_cache_dir)])
    _authorize_and_verify_launch(
        binary_path=bound_target.binary_path,
        expected_sha=verified_exe_sha,
        access_id="trivy/sbom" if sbom is not None else "trivy/scan",
        version=bound_target.tool.asset.version,
        argv=version_argv,
        admission_fn=effective_admission,
    )
    ver_outcome = _run_trivy_command(
        version_argv,
        cwd=cwd,
        child_env=bound_target.child_env,
        timeout=timeout,
        runner=runner,
    )
    if not ver_outcome.started or ver_outcome.process_exit != 0:
        raise TrivyError(
            "trivy_binary_version_mismatch",
            native_exit_code=ver_outcome.process_exit,
        )
    observed_db = _parse_version_and_db(
        ver_outcome.stdout,
        expected_version=bound_target.tool.asset.version,
        db_mode=effective_db_mode,
    )

    raw_delivery: RawArtifactDeliveryReceipt
    with tempfile.TemporaryDirectory(prefix="eci-trivy-vuln-") as temporary:
        temp_dir = Path(temporary)
        report_path = temp_dir / "vuln-report.json"
        if sbom is not None:
            sbom_file = temp_dir / (
                "input.cdx.json"
                if sbom.sbom_format == "cyclonedx"
                else "input.spdx.json"
            )
            sbom_file.write_bytes(sbom.sbom_bytes)
            command = [
                str(bound_target.binary_path),
                "sbom",
                str(sbom_file),
                "--format",
                "json",
                "--output",
                str(report_path),
                "--quiet",
                "--no-progress",
                "--config",
                str(effective_config_path) if effective_config_path is not None else "",
                "--ignorefile",
                "",
                "--severity",
                ",".join(effective_severities),
                "--exit-code",
                str(effective_exit),
            ]
            allowed_types = frozenset(
                {"cyclonedx"} if sbom.sbom_format == "cyclonedx" else {"spdx"}
            )
            access_id = "trivy/sbom"
        else:
            subcmd, target_arg = _target_trivy_subcommand(bound_target)
            command = [
                str(bound_target.binary_path),
                subcmd,
                target_arg,
                "--scanners",
                "vuln",
                "--list-all-pkgs",
                "--format",
                "json",
                "--output",
                str(report_path),
                "--quiet",
                "--no-progress",
                "--config",
                str(effective_config_path) if effective_config_path is not None else "",
                "--ignorefile",
                "",
                "--secret-config",
                "",
                "--severity",
                ",".join(effective_severities),
                "--exit-code",
                str(effective_exit),
            ]
            allowed_types = _allowed_artifact_types_for_target(bound_target.target.kind)
            access_id = "trivy/scan"

        if effective_cache_dir is not None:
            command.extend(["--cache-dir", str(effective_cache_dir)])
        if effective_db_mode == "offline_pinned":
            command.extend(["--skip-db-update", "--offline-scan"])

        _authorize_and_verify_launch(
            binary_path=bound_target.binary_path,
            expected_sha=verified_exe_sha,
            access_id=access_id,
            version=bound_target.tool.asset.version,
            argv=command,
            admission_fn=effective_admission,
        )
        outcome = _run_trivy_command(
            command,
            cwd=cwd,
            child_env=bound_target.child_env,
            timeout=timeout,
            runner=runner,
        )
        raw: bytes | None = None
        report: dict[str, Any] = {}
        findings: list[dict[str, Any]] = []
        report_error: str | None = None
        if not outcome.started:
            report_error = outcome.spawn_error or "trivy_spawn_failed"
        elif not report_path.is_file():
            if "--skip-db-update" in (outcome.stderr or "") or "DB error" in (
                outcome.stderr or ""
            ):
                report_error = "trivy_db_missing"
            elif outcome.process_exit != 0:
                report_error = "trivy_scan_failed"
            else:
                report_error = "trivy_report_missing"
        else:
            obs_file = observe_bytes(
                report_path,
                ReadContract(
                    max_bytes=MAX_TRIVY_REPORT_BYTES,
                    follow_symlinks=False,
                    include_bytes=True,
                ),
            )
            if obs_file.status != "observed":
                report_error = "trivy_report_invalid"
            else:
                raw = obs_file.require_bytes()
                try:
                    report = _decode_trivy_report(
                        raw,
                        expected_version=bound_target.tool.asset.version,
                        allowed_artifact_types=allowed_types,
                    )
                    findings, _ = _sanitize_findings(report)
                except TrivyError as err:
                    report_error = err.code
                    report = {}

        # Verify scanned input and config digests BEFORE writing controlled raw
        # artifacts so an artifact directory placed under the target workspace
        # never triggers a false trivy_target_changed verdict, while genuine
        # external mutations during execution are still caught.
        after_config, config_err = _check_config_digest(
            effective_config_path, effective_config_sha
        )
        target_err: str | None = None
        if sbom is None:
            _, target_err = _check_target_digest(bound_target)
        if target_err is not None:
            report_error = target_err
        elif config_err is not None:
            report_error = config_err

        report_sha = (
            "sha256:" + hashlib.sha256(raw).hexdigest() if raw is not None else None
        )
        raw_delivery = _deliver_raw_report_artifact(
            raw_artifact_dir,
            raw=raw,
            report_sha256=report_sha,
            invocation_id=effective_invocation_id,
            artifact_kind="trivy_vuln_report_raw",
            metadata={
                "evaluation_source": eval_source,
                "source_format": source_format,
                "source_digest": source_digest,
                "target_sha256": bound_target.target.input_sha256,
                "config_sha256": effective_config_sha,
                "tool_version": bound_target.tool.asset.version,
                "tool_executable_sha256": bound_target.tool.executable_sha256,
                "native_exit_code": outcome.process_exit,
            },
            unavailable_reason=report_error,
        )

    if report_error is not None:
        status: Literal["passed", "findings", "error"] = "error"
        reason: str | None = report_error
    elif outcome.process_exit == 0:
        status = "findings" if findings else "passed"
        reason = "security_findings" if findings else None
    elif findings and outcome.process_exit == effective_exit:
        status = "findings"
        reason = "security_findings"
    else:
        status = "error"
        reason = "trivy_scan_failed"

    eval_key = (
        _compute_completed_evaluation_cache_key(
            evaluation_source=eval_source,
            source_format=source_format,
            source_digest=source_digest,
            target_ref=bound_target.target,
            tool=bound_target.tool,
            config_sha=effective_config_sha,
            db=observed_db,
            scanners=("vuln",),
            severities=effective_severities,
            effective_exit_code=effective_exit,
        )
        if status in {"passed", "findings"}
        else None
    )
    return TrivyVulnerabilityEvaluation(
        status=status,
        reason=reason,
        evaluation_source=eval_source,
        source_digest=source_digest,
        target_sha256=bound_target.target.input_sha256,
        native_exit_code=outcome.process_exit,
        launch_outcome=outcome,
        findings=tuple(findings),
        report_sha256=report_sha,
        db=observed_db,
        evaluation_cache_key=eval_key,
        tool=bound_target.tool,
        artifact_type=(
            report.get("ArtifactType")
            if isinstance(report.get("ArtifactType"), str)
            else None
        ),
        coverage={
            "artifact_type": report.get("ArtifactType"),
            "results_present": "Results" in report,
            "process_terminated": outcome.started,
            "report_valid": report_error is None,
            "scan_completed": status in {"passed", "findings"},
            "evaluation_source": eval_source,
            "rule_closure_verified": False,
        },
        policy={
            "config_sha256": effective_config_sha,
            "config_after_sha256": after_config,
            "config_scope": "explicit-file-only",
            "effective_exit_code": effective_exit,
            "exit_code_source": "cli" if exit_code is not None else "default-zero",
            "severities": list(effective_severities),
            "implicit_config": False,
            "implicit_ignore": False,
            "env_isolated": True,
            "ignored_env_keys": list(bound_target.ignored_env_keys),
        },
        raw_delivery=raw_delivery,
    )


def _execute_fs_scanners(
    bound_target: BoundTrivyTarget,
    *,
    selected_scanners: tuple[str, ...],
    severities: Sequence[str] | None,
    exit_code: int | None,
    raw_artifact_dir: Path | str | None,
    invocation_id: str | None,
    runner: Callable[..., Any] | None,
    timeout: int,
    admission_fn: Callable[..., Mapping[str, Any]] | None,
    limitations: tuple[str, ...],
) -> TrivyRuleScanResult:
    if exit_code is not None and (type(exit_code) is not int or exit_code < 0):
        raise TrivyError("trivy_exit_code_invalid")
    if invocation_id is not None and not _is_safe_artifact_token(invocation_id):
        raise TrivyError("trivy_invocation_id_invalid")
    effective_invocation_id = invocation_id or f"trivy-rule-{uuid4().hex}"
    fs_artifact_kind = _raw_artifact_kind_for_fs_scanners(selected_scanners)
    effective_severities = (
        bound_target.severities
        if severities is None
        else tuple(dict.fromkeys(severities))
    )
    if not effective_severities or any(
        not isinstance(item, str) or item not in _SEVERITIES
        for item in effective_severities
    ):
        raise TrivyError("trivy_severities_invalid")
    effective_exit = 0 if exit_code is None else exit_code
    effective_admission = admission_fn or bound_target.admission_fn
    assert bound_target.target.resolved_path is not None
    assert bound_target.target.root is not None

    verified_exe_sha = _recheck_bound_target_binary(bound_target)
    pre_cfg_after, pre_cfg_err = _check_config_digest(
        bound_target.config_path, bound_target.config_sha256
    )
    if pre_cfg_err is not None:
        no_launch = evidence_process.LaunchOutcome(
            launch_status="preparation_refused",
            started=False,
            process_exit=None,
            spawn_error=pre_cfg_err,
            argv=(),
            stdout="",
            stderr="",
        )
        raw_delivery = _deliver_raw_report_artifact(
            raw_artifact_dir,
            raw=None,
            report_sha256=None,
            invocation_id=effective_invocation_id,
            artifact_kind=fs_artifact_kind,
            metadata={},
            unavailable_reason=pre_cfg_err,
        )
        return TrivyRuleScanResult(
            status="error",
            reason=pre_cfg_err,
            native_exit_code=None,
            launch_outcome=no_launch,
            findings=(),
            misconfig_summary={"fail": 0, "pass": 0, "exception": 0},
            report_sha256=None,
            target={
                "path": bound_target.target.relative_path,
                "input_sha256": bound_target.target.input_sha256,
                "after_sha256": None,
            },
            tool=bound_target.tool,
            scanners=selected_scanners,
            coverage={
                "artifact_type": None,
                "results_present": False,
                "process_terminated": False,
                "report_valid": False,
                "scan_completed": False,
                "rule_closure_verified": False,
            },
            policy={
                "config_sha256": bound_target.config_sha256,
                "config_after_sha256": pre_cfg_after,
                "config_scope": "explicit-file-only",
                "effective_exit_code": effective_exit,
                "exit_code_source": "cli" if exit_code is not None else "default-zero",
                "severities": list(effective_severities),
                "rule_closure_verified": False,
                "implicit_config": False,
                "implicit_ignore": False,
                "implicit_secret_config": False,
                "env_isolated": True,
                "ignored_env_keys": list(bound_target.ignored_env_keys),
            },
            db=bound_target.db,
            limitations=limitations,
            raw_delivery=raw_delivery,
        )

    with tempfile.TemporaryDirectory(prefix="eci-trivy-") as temporary:
        report_path = Path(temporary) / "report.json"
        command = [
            str(bound_target.binary_path),
            "fs",
            str(bound_target.target.resolved_path),
            "--scanners",
            ",".join(selected_scanners),
            "--severity",
            ",".join(effective_severities),
            "--format",
            "json",
            "--output",
            str(report_path),
            "--quiet",
            "--no-progress",
            "--config",
            str(bound_target.config_path)
            if bound_target.config_path is not None
            else "",
            "--ignorefile",
            "",
            "--secret-config",
            "",
            "--exit-code",
            str(effective_exit),
        ]
        if bound_target.cache_dir is not None:
            command.extend(["--cache-dir", str(bound_target.cache_dir)])
        if "vuln" in selected_scanners and bound_target.db.mode == "offline_pinned":
            command.extend(["--skip-db-update", "--offline-scan"])
        _authorize_and_verify_launch(
            binary_path=bound_target.binary_path,
            expected_sha=verified_exe_sha,
            access_id="trivy/scan",
            version=bound_target.tool.asset.version,
            argv=command,
            admission_fn=effective_admission,
        )
        outcome = _run_trivy_command(
            command,
            cwd=bound_target.target.root,
            child_env=bound_target.child_env,
            timeout=timeout,
            runner=runner,
        )
        raw: bytes | None = None
        report: dict[str, Any] = {}
        findings: list[dict[str, Any]] = []
        misconfig_summary = {"fail": 0, "pass": 0, "exception": 0}
        report_error: str | None = None
        if not outcome.started:
            report_error = outcome.spawn_error or "trivy_spawn_failed"
        elif not report_path.is_file():
            if "--skip-db-update" in (outcome.stderr or "") or "DB error" in (
                outcome.stderr or ""
            ):
                report_error = "trivy_db_missing"
            else:
                report_error = "trivy_report_missing"
        else:
            obs_file = observe_bytes(
                report_path,
                ReadContract(
                    max_bytes=MAX_TRIVY_REPORT_BYTES,
                    follow_symlinks=False,
                    include_bytes=True,
                ),
            )
            if obs_file.status != "observed":
                report_error = "trivy_report_invalid"
            else:
                raw = obs_file.require_bytes()
                try:
                    report = _decode_trivy_report(
                        raw,
                        expected_version=bound_target.tool.asset.version,
                        allowed_artifact_types=frozenset({"filesystem"}),
                    )
                    findings, misconfig_summary = _sanitize_findings(report)
                except TrivyError as err:
                    report_error = err.code
                    report = {}

        # Verify scanned input and config digests BEFORE writing controlled raw
        # artifacts so an artifact directory placed under the target workspace
        # never triggers a false trivy_target_changed verdict, while genuine
        # external mutations during execution are still caught.
        after_target, after_config, toctou_err = _check_post_digests(bound_target)

        report_sha = (
            "sha256:" + hashlib.sha256(raw).hexdigest() if raw is not None else None
        )
        raw_delivery = _deliver_raw_report_artifact(
            raw_artifact_dir,
            raw=raw,
            report_sha256=report_sha,
            invocation_id=effective_invocation_id,
            artifact_kind=fs_artifact_kind,
            metadata={
                "scanners": list(selected_scanners),
                "severities": list(effective_severities),
                "target_sha256": bound_target.target.input_sha256,
                "config_sha256": bound_target.config_sha256,
                "tool_version": bound_target.tool.asset.version,
                "tool_executable_sha256": bound_target.tool.executable_sha256,
                "native_exit_code": outcome.process_exit,
            },
            unavailable_reason=report_error,
        )

    if report_error is not None:
        status: Literal["passed", "findings", "error"] = "error"
        reason: str | None = report_error
    elif outcome.process_exit == 0:
        status = "findings" if findings else "passed"
        reason = "security_findings" if findings else None
    elif findings and outcome.process_exit == effective_exit:
        status = "findings"
        reason = "security_findings"
    else:
        status = "error"
        reason = "trivy_scan_failed"
    if toctou_err is not None:
        status = "error"
        reason = toctou_err

    return TrivyRuleScanResult(
        status=status,
        reason=reason,
        native_exit_code=outcome.process_exit,
        launch_outcome=outcome,
        findings=tuple(findings),
        misconfig_summary=misconfig_summary,
        report_sha256=report_sha,
        target={
            "path": bound_target.target.relative_path,
            "input_sha256": bound_target.target.input_sha256,
            "after_sha256": after_target,
        },
        tool=bound_target.tool,
        scanners=selected_scanners,
        coverage={
            "artifact_type": report.get("ArtifactType"),
            "results_present": "Results" in report,
            "process_terminated": outcome.started,
            "report_valid": report_error is None,
            "scan_completed": status in {"passed", "findings"},
            "rule_closure_verified": False,
        },
        policy={
            "config_sha256": bound_target.config_sha256,
            "config_after_sha256": after_config,
            "config_scope": "explicit-file-only",
            "effective_exit_code": effective_exit,
            "exit_code_source": "cli" if exit_code is not None else "default-zero",
            "severities": list(effective_severities),
            "rule_closure_verified": False,
            "implicit_config": False,
            "implicit_ignore": False,
            "implicit_secret_config": False,
            "env_isolated": True,
            "ignored_env_keys": list(bound_target.ignored_env_keys),
        },
        db=bound_target.db,
        limitations=limitations,
        raw_delivery=raw_delivery,
    )


def scan_native_rules(
    bound_target: BoundTrivyTarget,
    *,
    scanners: Sequence[str] = ("secret", "misconfig"),
    severities: Sequence[str] | None = None,
    exit_code: int | None = None,
    raw_artifact_dir: Path | str | None = None,
    invocation_id: str | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> TrivyRuleScanResult:
    """Run native secret/misconfiguration scans strictly on real source files."""
    if bound_target.target.kind not in {"filesystem", "artifact"}:
        raise TrivyError("trivy_native_rules_require_source")
    selected = tuple(dict.fromkeys(scanners))
    if not selected or any(item not in _RULE_SCANNERS for item in selected):
        raise TrivyError("trivy_scanners_invalid")
    return _execute_fs_scanners(
        bound_target,
        selected_scanners=selected,
        severities=severities,
        exit_code=exit_code,
        raw_artifact_dir=raw_artifact_dir,
        invocation_id=invocation_id,
        runner=runner,
        timeout=timeout,
        admission_fn=admission_fn,
        limitations=("current_files_only_not_git_history",),
    )


def scan_filesystem(
    root: Path | str,
    *,
    target: str = ".",
    scanners: Sequence[str] = ("secret",),
    severities: Sequence[str] | None = None,
    config_path: Path | str | None = None,
    exit_code: int | None = None,
    raw_artifact_dir: Path | str | None = None,
    invocation_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    db_mode: DbMode = "offline_pinned",
    tool_asset: tool_assets.PreparedToolAsset | None = None,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Run sanitized Trivy filesystem scan (PR #106 contract over IP09.S3 primitives)."""
    bound = bind_scan_target(
        root,
        target=target,
        target_kind="filesystem",
        scanners=scanners,
        severities=severities,
        config_path=config_path,
        cache_dir=cache_dir,
        db_mode=db_mode,
        tool_asset=tool_asset,
        admission_fn=admission_fn,
        environ=environ,
        runner=runner,
        timeout=timeout,
    )
    result = _execute_fs_scanners(
        bound,
        selected_scanners=bound.scanners,
        severities=bound.severities,
        exit_code=exit_code,
        raw_artifact_dir=raw_artifact_dir,
        invocation_id=invocation_id,
        runner=runner,
        timeout=timeout,
        admission_fn=admission_fn,
        limitations=(
            ("current_files_only_not_git_history",)
            if "secret" in bound.scanners
            else ()
        ),
    )
    return result.as_dict()


def _native_check_status(
    scan_result: TrivyRuleScanResult | TrivyVulnerabilityEvaluation,
) -> str:
    """Map Trivy observation status + authentic process exit into CheckContract status.

    Never fabricates a native failure exit when Trivy exited 0 with findings:
    - configured non-zero ``--exit-code`` with findings -> ``"failed"``
    - authentic exit 0 with findings -> ``"advisory"`` (not PASS-eligible; M6 policy adjudicates)
    - clean exit 0 -> ``"passed"``
    - blocked / not started -> ``"not_executed"``; other errors -> ``"unknown"``
    """
    code = scan_result.native_exit_code
    if scan_result.status == "passed":
        return "passed" if code == 0 else "unknown"
    if scan_result.status == "findings":
        if type(code) is int and code != 0:
            return "failed"
        if code == 0:
            return "advisory"
        return "unknown"
    if not scan_result.launch_outcome.started and code is None:
        return "not_executed"
    return "unknown"


def to_native_check_result(
    scan_result: TrivyRuleScanResult | TrivyVulnerabilityEvaluation,
    *,
    source: check_contract.SourceRef,
    result_instance: str,
    result_origin: str = "host",
    runner_ref: str = "execution:host",
) -> dict[str, Any]:
    """Project one Trivy scan/evaluation into ECI's registered Process Check result."""
    definition = check_contract.definition_for("trivy")
    if definition is None:
        raise TrivyError("trivy_check_unregistered")
    status = _native_check_status(scan_result)
    raw_delivery = scan_result.raw_delivery
    artifact_refs: list[str] = []
    if (
        raw_delivery is not None
        and raw_delivery.status == "delivered"
        and raw_delivery.artifact_path is not None
        and raw_delivery.manifest_path is not None
    ):
        artifact_refs = [raw_delivery.artifact_path, raw_delivery.manifest_path]
    if isinstance(scan_result, TrivyRuleScanResult):
        access_id = "trivy/scan"
        evidence: dict[str, Any] = {
            "report_sha256": scan_result.report_sha256,
            "scanners": list(scan_result.scanners),
            "findings": list(scan_result.findings),
            "misconfig_summary": dict(scan_result.misconfig_summary),
            "coverage": dict(scan_result.coverage),
            "policy": dict(scan_result.policy),
            "db": scan_result.db.as_dict(),
            "limitations": list(scan_result.limitations),
            "raw_delivery": (
                raw_delivery.as_dict() if raw_delivery is not None else None
            ),
        }
        input_refs = [{"kind": "trivy_target", **scan_result.target}]
    else:
        access_id = (
            "trivy/sbom" if scan_result.evaluation_source == "sbom" else "trivy/scan"
        )
        evidence = {
            "report_sha256": scan_result.report_sha256,
            "evaluation_source": scan_result.evaluation_source,
            "source_digest": scan_result.source_digest,
            "findings": list(scan_result.findings),
            "coverage": dict(scan_result.coverage),
            "policy": dict(scan_result.policy),
            "db": scan_result.db.as_dict(),
            "raw_delivery": (
                raw_delivery.as_dict() if raw_delivery is not None else None
            ),
        }
        input_refs = [
            {
                "kind": f"trivy_{scan_result.evaluation_source}",
                "source_digest": scan_result.source_digest,
                "target_sha256": scan_result.target_sha256,
            }
        ]
    tool_ref_obj = check_contract.tool_ref(
        access_id,
        tool_id=scan_result.tool.asset.tool_id,
        tool_id_source=scan_result.tool.asset.tool_id_source,
        version=scan_result.tool.asset.version,
        artifact_sha256=scan_result.tool.asset.artifact_sha256,
        authority=scan_result.tool.access.authority,
        executable=scan_result.tool.executable_path,
    )
    return check_contract.native_result(
        definition,
        source=source,
        status=status,
        result_origin=result_origin,
        result_instance=result_instance,
        native_exit_code=scan_result.native_exit_code,
        input_refs=input_refs,
        artifact_refs=artifact_refs,
        reason=scan_result.reason,
        runner_ref=runner_ref,
        tool=tool_ref_obj,
        evidence=evidence,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Trivy filesystem scans")
    subparsers = parser.add_subparsers(dest="command", required=True)
    scan_parser = subparsers.add_parser("scan")
    scan_parser.add_argument("--root", default=".")
    scan_parser.add_argument("--target", default=".")
    scan_parser.add_argument("--scanners", default="secret")
    scan_parser.add_argument("--severity")
    scan_parser.add_argument("--config")
    scan_parser.add_argument("--cache-dir")
    scan_parser.add_argument("--exit-code", type=int)
    scan_parser.add_argument("--raw-artifact-dir")
    scan_parser.add_argument("--invocation-id")
    scan_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = scan_filesystem(
            Path(args.root),
            target=args.target,
            scanners=tuple(item for item in args.scanners.split(",") if item),
            severities=(
                tuple(item for item in args.severity.split(",") if item)
                if args.severity
                else None
            ),
            config_path=args.config,
            cache_dir=args.cache_dir,
            exit_code=args.exit_code,
            raw_artifact_dir=args.raw_artifact_dir,
            invocation_id=args.invocation_id,
        )
    except TrivyError as error:
        print(error.code, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(
            f"{result['status']} exit={result['native_exit_code']} "
            f"findings={len(result['findings'])}"
        )
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
