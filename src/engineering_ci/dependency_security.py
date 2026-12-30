"""Lock consistency and OSV security are independent, explicitly enabled checks.

Canonical home of ``SEC.osv`` (``IP09.S2``):
- ``bind_dependency_scan_input``: bind exact candidate metadata, ``uv.lock``,
  disclosure policy and finite exceptions with workspace confinement.
- ``inventory_locked_dependencies``: build source-aware locked package inventory
  keyed by full ``(ecosystem, name_or_repository, version_or_commit)`` identity.
- ``prepare_scanner_asset``: verify or atomically install the pinned official
  OSV-Scanner binary using an exclusive temporary sibling without treating asset
  preparation as execution admission.
- ``parse_scanner_observation``: validate native all-packages JSON with strict
  group completeness, normalized path collision checks, ecosystem-scoped finding
  merges, raw digest binding and explicit sanitized projection separation.
- ``scan``: execute lock integrity and OSV scanning with optional per-launch
  protected admission (X23) and shared pure gate derivation.
- ``write_scan_bundle`` / ``read_scan_bundle``: write and independently verify
  invocation-bound scan bundles without re-running tools or mistaking sanitized
  projections for unmodified native scanner output (X24).

This module stays Python 3.11+ AST-compatible and stdlib-only so standalone CI
helpers run without installing target project dependencies.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import inspect
import json
import math
import os
import platform
import re
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ._io import ReadContract, commit_bytes, observe_bytes

SCANNER_VERSION = "2.6.0"
SCANNER_ASSETS = {
    ("Linux", "x86_64"): (
        "osv-scanner_linux_amd64",
        "ca69b3d3cd08f889a49dc0a383122f71cc528b83803671df5fd874d97485b108",
    ),
    ("Windows", "AMD64"): (
        "osv-scanner_windows_amd64.exe",
        "e0ed7644118b717b028c249ee9d3515024e55e8510747ca08906eb96765354d6",
    ),
}
_CANONICAL_PLATFORMS = {
    ("Linux", "x86_64"): "linux/x86_64",
    ("Windows", "AMD64"): "windows/x86_64",
}
_PLATFORM_KEY_ALIASES = {
    ("linux", "x86_64"): ("Linux", "x86_64"),
    ("linux", "amd64"): ("Linux", "x86_64"),
    ("linux", "x64"): ("Linux", "x86_64"),
    ("windows", "amd64"): ("Windows", "AMD64"),
    ("windows", "x86_64"): ("Windows", "AMD64"),
    ("windows", "x64"): ("Windows", "AMD64"),
    ("win32", "amd64"): ("Windows", "AMD64"),
    ("win32", "x86_64"): ("Windows", "AMD64"),
}
MAX_LOCK_BYTES = 5 * 1024 * 1024
MAX_RESULT_BYTES = 10 * 1024 * 1024
MAX_BUNDLE_FILE_BYTES = 10 * 1024 * 1024
MAX_PACKAGES = 10_000
BUNDLE_MANIFEST_KIND = "engineering-ci-osv-scan-bundle"
BUNDLE_MANIFEST_SCHEMA_VERSION = 1
PROJECTION_RULE_VERSION = 1
_SANITIZED_SOURCE_LABELS = frozenset({"uv.lock", "approved-git-native-input"})
_REQUIRED_BUNDLE_MEMBERS = frozenset(
    {"report.json", "summary.md", "diagnostics.json", "scanner.json"}
)
BundleFormat = Literal["current", "legacy_v1"]
_BUNDLE_FORMATS = frozenset({"current", "legacy_v1"})
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


class SecurityError(Exception):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


@dataclass(frozen=True, slots=True)
class DependencyDisclosurePolicy:
    """Explicit public registry, immutable Git and finite exception disclosure policy."""

    public_indexes: tuple[str, ...]
    git_sources: dict[str, dict[str, str]]
    git_policy_path: Path | None
    git_policy_sha256: str | None
    exceptions_path: Path | None
    exceptions_sha256: str | None
    exceptions: tuple[dict[str, Any], ...]
    native_exceptions_config: str
    native_exceptions_config_sha256: str


@dataclass(frozen=True, slots=True)
class DependencyScanInput:
    """Bound candidate project metadata, lockfile bytes and disclosure policy."""

    project_root: Path
    workspace_root: Path | None
    pyproject_bytes: bytes
    pyproject_sha256: str
    project_metadata: dict[str, Any]
    lock_bytes: bytes
    lock_sha256: str
    lock_text: str
    disclosure: DependencyDisclosurePolicy
    bound_at: dt.datetime
    helper_ref: str | None = None
    helper_commit: str | None = None


@dataclass(frozen=True, slots=True)
class LockedDependencyInventory:
    """Source-aware inventory keyed by complete package/source identity."""

    expected_pypi: frozenset[tuple[str, str]]
    git_sources: tuple[dict[str, str], ...]
    unsupported: tuple[dict[str, str], ...]
    scanner_lock_text: str
    scanner_lock_sha256: str
    git_custom_lock_bytes: bytes | None
    git_custom_lock_sha256: str | None
    root_editable_excluded: bool
    by_identity: dict[tuple[str, str, str], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class PreparedScannerAsset:
    """Verified pinned OSV-Scanner asset; preparation is never execution admission."""

    tool_id: str
    access_id: str
    version: str
    platform: str
    asset_name: str
    source: str
    artifact_sha256: str
    executable_path: str
    executable_sha256: str
    cache_hit: bool
    admission_verified: bool = False


@dataclass(frozen=True, slots=True)
class ScannerObservation:
    """Parsed native OSV observation keeping raw digest distinct from sanitized projection."""

    status: Literal["passed", "failed"]
    native_exit_code: int
    dependencies_scanned: int
    vulnerabilities: tuple[dict[str, Any], ...]
    vulnerability_records: int
    omitted_findings: int
    raw_sha256: str
    sanitized_projection: dict[str, Any]
    projection_rule_version: int
    groups: tuple[dict[str, Any], ...]
    summary_dict: dict[str, Any]
    sanitized_projection_sha256: str = ""
    package_identities_sha256: str = ""


@dataclass(frozen=True, slots=True)
class ScanBundleReceipt:
    """Delivery receipt for one invocation-bound OSV scan bundle."""

    output_dir: Path
    invocation_id: str
    delivery_status: Literal["complete"]
    manifest_path: Path | None
    members: dict[str, dict[str, Any]]
    scanner_projection_kind: Literal["sanitized_projection", "unavailable"]
    raw_scanner_sha256: str | None


@dataclass(frozen=True, slots=True)
class VerifiedScanBundle:
    """Read-only downstream verification of a delivered OSV scan bundle."""

    directory: Path
    report: dict[str, Any]
    diagnostics: dict[str, Any]
    scanner_projection: dict[str, Any]
    summary_text: str
    manifest: dict[str, Any] | None
    member_digests: dict[str, str]
    invocation_id: str | None
    scanner_projection_kind: Literal["sanitized_projection", "unavailable"]
    raw_native_verified: bool
    raw_observation: ScannerObservation | None
    limitations: tuple[str, ...]


def _read(path: Path | str, limit: int, *, follow_symlinks: bool = True) -> bytes:
    observed = observe_bytes(
        Path(path),
        ReadContract(max_bytes=limit, follow_symlinks=follow_symlinks),
    )
    if observed.status == "oversized":
        raise SecurityError("input_too_large")
    return observed.require_bytes()


def _name(value: object, category: str = "lock_format_invalid") -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value
    ):
        raise SecurityError(category)
    return re.sub(r"[-_.]+", "-", value.lower())


def _resolve_platform_key(
    platform_key: tuple[str, str] | None = None,
) -> tuple[str, str] | None:
    raw_os, raw_arch = (
        platform_key
        if platform_key is not None
        else (platform.system(), platform.machine())
    )
    if (raw_os, raw_arch) in SCANNER_ASSETS:
        return (raw_os, raw_arch)
    return _PLATFORM_KEY_ALIASES.get(
        (str(raw_os).strip().casefold(), str(raw_arch).strip().casefold())
    )


def _canonical_json_sha256(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_admission_decision(
    raw: object,
) -> tuple[bool, dict[str, Any], str | None]:
    """Strictly enforce S1 admission contract: decision == 'allow' and allowed is True."""
    if not isinstance(raw, Mapping):
        invalid = {
            "decision": "unknown",
            "allowed": False,
            "reason": "policy_admission_invalid",
        }
        return False, invalid, "policy_admission_invalid"
    payload = dict(raw)
    verdict = payload.get("decision")
    allowed = payload.get("allowed")
    reason = payload.get("reason")
    reason_str = reason if isinstance(reason, str) and reason.strip() else None
    if isinstance(verdict, str) and verdict == "allow" and allowed is True:
        return True, payload, None
    if isinstance(verdict, str) and verdict in {"deny", "unknown"} and allowed is False:
        return False, payload, reason_str or "policy_admission_denied"
    invalid = {
        **payload,
        "decision": "unknown",
        "allowed": False,
        "reason": "policy_admission_invalid",
    }
    return False, invalid, "policy_admission_invalid"


def _call_admission(
    admission_fn: Callable[..., Mapping[str, Any]],
    tool_name: str,
    access_id: str,
    version: str,
    *,
    launch_executable: str | None = None,
    launch_executable_sha256: str | None = None,
    launch_argv: tuple[str, ...] | None = None,
) -> tuple[bool, dict[str, Any], str | None]:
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
    tool_name: str,
    access_id: str,
    version: str,
    *,
    launch_executable: str | None = None,
    launch_executable_sha256: str | None = None,
    launch_argv: tuple[str, ...] | None = None,
    record: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if admission_fn is None:
        return None
    admitted, decision, error_reason = _call_admission(
        admission_fn,
        tool_name,
        access_id,
        version,
        launch_executable=launch_executable,
        launch_executable_sha256=launch_executable_sha256,
        launch_argv=launch_argv,
    )
    if record is not None:
        record.setdefault("tool_admissions", {})[f"{tool_name}:{access_id}"] = decision
    if not admitted:
        if record is not None:
            record["admission"] = decision
        raise SecurityError(error_reason or "policy_admission_denied")
    return decision


def _recheck_bound_scanner(path: Path, expected_sha: str | None) -> str | None:
    """Re-verify bound executable path & SHA-256 right before every subprocess launch."""
    if expected_sha is None:
        return None
    actual_sha = _hash_regular_file(path, category="scanner_integrity_error")
    if actual_sha != expected_sha:
        raise SecurityError("scanner_integrity_error")
    return actual_sha


def _run(
    args: Sequence[str], cwd: Path | str, timeout: int
) -> subprocess.CompletedProcess[str]:
    # Raw subprocess logs remain ephemeral and are never artifacts or diagnostics.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.run(
            list(args),
            cwd=cwd,
            stdout=stdout,
            stderr=stderr,
            timeout=timeout,
            check=False,
        )
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(
            list(args),
            process.returncode,
            stdout.read(65536).decode("utf-8", "replace"),
            stderr.read(65536).decode("utf-8", "replace"),
        )


def _hash_regular_file(path: Path, *, category: str = "scanner_integrity_error") -> str:
    observed = observe_bytes(
        path, ReadContract(follow_symlinks=False, include_bytes=False)
    )
    if observed.status != "observed" or not observed.sha256:
        raise SecurityError(category)
    return observed.sha256


def prepare_scanner_asset(
    *,
    scanner: Path | str | None = None,
    cache: Path | str | None = None,
    platform_key: tuple[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    cwd: Path | str | None = None,
    timeout: int = 120,
    verify_version: bool = False,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> PreparedScannerAsset:
    """Prepare and verify one pinned official OSV-Scanner asset.

    Uses an exclusive unique temporary sibling during download, verifies exact
    binary SHA-256 before atomic replacement and on every cache hit, and never
    treats asset preparation as protected execution admission.
    """
    resolved_key = _resolve_platform_key(platform_key)
    if resolved_key is None:
        raise SecurityError("scanner_platform_unsupported")
    name, expected = SCANNER_ASSETS[resolved_key]
    canonical_platform = _CANONICAL_PLATFORMS[resolved_key]
    url = f"https://github.com/google/osv-scanner/releases/download/v{SCANNER_VERSION}/{name}"

    if scanner is not None:
        target = Path(scanner).resolve()
        if not target.is_file():
            raise SecurityError("scanner_integrity_error")
        actual_sha = _hash_regular_file(target)
        if actual_sha != expected:
            raise SecurityError("scanner_integrity_error")
        cache_hit = False
    else:
        if cache is None:
            raise SecurityError("scanner_cache_missing")
        cache_dir = Path(cache).resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / name
        cache_hit = target.exists()
        if not cache_hit:
            temporary = target.with_name(f".{name}.{uuid4().hex}.tmp")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            try:
                digest = hashlib.sha256()
                total = 0
                fd = os.open(temporary, flags, 0o600)
                with (
                    urllib.request.urlopen(url, timeout=30) as response,
                    os.fdopen(fd, "wb") as output,
                ):
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > 100 * 1024 * 1024:
                            raise SecurityError("scanner_download_too_large")
                        digest.update(chunk)
                        output.write(chunk)
                    output.flush()
                if digest.hexdigest() != expected:
                    raise SecurityError("scanner_integrity_error")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        actual_sha = _hash_regular_file(target)
        if actual_sha != expected:
            raise SecurityError("scanner_integrity_error")
        target.chmod(target.stat().st_mode | 0o111)

    exe_path = str(target)
    if verify_version:
        _recheck_bound_scanner(target, actual_sha)
        _require_admitted(
            admission_fn,
            "osv-scanner",
            "osv-scanner/scan",
            SCANNER_VERSION,
            launch_executable=exe_path,
            launch_executable_sha256=actual_sha,
            launch_argv=(exe_path, "--version"),
        )
        _recheck_bound_scanner(target, actual_sha)
        run_fn = _run if runner is None else runner
        version = run_fn([exe_path, "--version"], cwd or target.parent, timeout)
        if version.returncode != 0 or not re.search(
            r"(?m)^osv-scanner version: " + re.escape(SCANNER_VERSION) + r"\s*$",
            version.stdout,
        ):
            raise SecurityError("scanner_version_mismatch")

    return PreparedScannerAsset(
        tool_id="osv-scanner",
        access_id="osv-scanner/scan",
        version=SCANNER_VERSION,
        platform=canonical_platform,
        asset_name=name,
        source=url,
        artifact_sha256=expected,
        executable_path=exe_path,
        executable_sha256=actual_sha,
        cache_hit=cache_hit,
        admission_verified=False,
    )


def install_scanner(cache: Path | str) -> tuple[str, bool]:
    """Install one pinned official asset; a cached binary is verified again."""
    asset = prepare_scanner_asset(cache=cache)
    return asset.executable_path, asset.cache_hit


_DEFAULT_INSTALL_SCANNER = install_scanner


def exceptions_policy(
    path: Path | str | None, now: dt.datetime
) -> tuple[list[dict[str, Any]], str]:
    """Validate only native, finite OSV ID exceptions, without package overrides."""
    validated, config, _ = _load_exceptions_policy(path, now)
    return validated, config


def _load_exceptions_policy(
    path: Path | str | None, now: dt.datetime
) -> tuple[list[dict[str, Any]], str, str | None]:
    if path is None:
        return [], "IgnoredVulns = []\n", None
    raw = _read(path, 65536)
    raw_sha = hashlib.sha256(raw).hexdigest()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise SecurityError("exceptions_invalid") from None
    if set(data) - {"IgnoredVulns"}:
        raise SecurityError("exceptions_invalid")
    entries = data.get("IgnoredVulns", [])
    if not isinstance(entries, list) or len(entries) > 100:
        raise SecurityError("exceptions_invalid")
    validated: list[dict[str, Any]] = []
    config: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"id", "reason", "ignoreUntil"}:
            raise SecurityError("exceptions_invalid")
        identifier, reason, expiry = entry["id"], entry["reason"], entry["ignoreUntil"]
        if not isinstance(identifier, str) or not re.fullmatch(
            r"(?:CVE-[0-9]{4}-[0-9]{4,}|GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}|PYSEC-[0-9]{4}-[0-9]+)",
            identifier,
        ):
            raise SecurityError("exceptions_invalid")
        if (
            identifier in seen
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 1024
        ):
            raise SecurityError("exceptions_invalid")
        seen.add(identifier)
        if isinstance(expiry, dt.datetime):
            if expiry.tzinfo is None:
                raise SecurityError("exceptions_invalid")
        elif isinstance(expiry, dt.date):
            expiry = dt.datetime.combine(expiry, dt.time(), tzinfo=dt.UTC)
        else:
            raise SecurityError("exceptions_invalid")
        expiry = expiry.astimezone(dt.UTC)
        active = expiry > now
        validated.append(
            {
                "id": identifier,
                "reason": reason,
                "expires_at": expiry.isoformat(),
                "active": active,
            }
        )
        if active:
            config.append(
                f"[[IgnoredVulns]]\nid = {json.dumps(identifier)}\nreason = {json.dumps(reason, ensure_ascii=False)}\nignoreUntil = {expiry.isoformat()}\n"
            )
    return validated, "\n".join(config) or "IgnoredVulns = []\n", raw_sha


def public_registry_policy(additional: Sequence[str] = ()) -> set[str]:
    """An exact disclosure policy; never guess whether a host is public."""
    if not isinstance(additional, (list, tuple)) or len(additional) > 10:
        raise SecurityError("public_index_config_invalid")
    accepted = {"https://pypi.org/simple"}
    for value in additional:
        if not isinstance(value, str) or len(value) > 2000:
            raise SecurityError("public_index_config_invalid")
        parsed = urllib.parse.urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise SecurityError("public_index_config_invalid")
        if not re.fullmatch(r"[a-z0-9.-]+", parsed.hostname) or not parsed.path.rstrip(
            "/"
        ).endswith("/simple"):
            raise SecurityError("public_index_config_invalid")
        accepted.add(value.rstrip("/"))
    return accepted


def git_policy(
    path: Path | str | None,
) -> tuple[dict[str, dict[str, str]], str | None]:
    """Approve exact HTTPS repository/commit identities, never package exclusions."""
    if path is None:
        return {}, None
    raw = _read(path, 65536)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
        if (
            set(data) != {"schema_version", "git_sources"}
            or type(data["schema_version"]) is not int
            or data["schema_version"] != 1
        ):
            raise ValueError
        entries = data["git_sources"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
            raise ValueError
        result: dict[str, dict[str, str]] = {}
        for item in entries:
            if not isinstance(item, dict) or set(item) != {
                "package",
                "repository",
                "commit",
            }:
                raise ValueError
            name = _name(item["package"])
            repository, commit = item["repository"], item["commit"]
            if (
                name in result
                or not isinstance(repository, str)
                or not re.fullmatch(
                    r"https://[a-z0-9.-]+/[A-Za-z0-9_./-]+\.git", repository
                )
            ):
                raise ValueError
            if (
                "/../" in repository
                or not isinstance(commit, str)
                or not _SHA40_RE.fullmatch(commit)
            ):
                raise ValueError
            result[name] = {"repository": repository, "commit": commit}
        return result, hashlib.sha256(raw).hexdigest()
    except (ValueError, KeyError, TypeError):
        raise SecurityError("git_policy_invalid") from None


def _validate_helper_identity(
    helper_ref: str | None, helper_commit: str | None
) -> tuple[str | None, str | None]:
    norm_ref: str | None = None
    norm_commit: str | None = None
    if helper_ref is not None:
        if (
            not isinstance(helper_ref, str)
            or not helper_ref.strip()
            or len(helper_ref) > 256
            or any(ch in helper_ref for ch in "\0\r\n")
        ):
            raise SecurityError("helper_identity_invalid")
        norm_ref = helper_ref.strip()
    if helper_commit is not None:
        if not isinstance(helper_commit, str) or not _SHA40_RE.fullmatch(
            helper_commit.strip().lower()
        ):
            raise SecurityError("helper_identity_invalid")
        norm_commit = helper_commit.strip().lower()
    return norm_ref, norm_commit


def _bind_disclosure_policy(
    project: Path | str,
    *,
    workspace_root: Path | str | None = None,
    public_indexes: Sequence[str] = (),
    git_policy_path: Path | str | None = None,
    exceptions_path: Path | str | None = None,
    now: dt.datetime | None = None,
    validate_exceptions: bool = True,
) -> tuple[Path, Path | None, DependencyDisclosurePolicy]:
    bound_at = now or dt.datetime.now(dt.UTC)
    accepted_indexes = tuple(sorted(public_registry_policy(public_indexes)))
    project_root = Path(project).resolve()
    workspace: Path | None = None
    resolved_exceptions = (
        Path(exceptions_path).resolve() if exceptions_path is not None else None
    )
    resolved_git_policy = (
        Path(git_policy_path).resolve() if git_policy_path is not None else None
    )
    if workspace_root is not None:
        workspace = Path(workspace_root).resolve()
        if not project_root.is_relative_to(workspace):
            raise SecurityError("project_outside_workspace")
        if resolved_exceptions is not None and not resolved_exceptions.is_relative_to(
            workspace
        ):
            raise SecurityError("exceptions_outside_workspace")
        if resolved_git_policy is not None and not resolved_git_policy.is_relative_to(
            workspace
        ):
            raise SecurityError("git_policy_outside_workspace")
    approved_git_map, git_policy_digest = git_policy(resolved_git_policy)
    if validate_exceptions:
        exc_list, native_exc_cfg, exc_sha = _load_exceptions_policy(
            resolved_exceptions, bound_at
        )
    else:
        exc_list, native_exc_cfg, exc_sha = [], "IgnoredVulns = []\n", None
    disclosure = DependencyDisclosurePolicy(
        public_indexes=accepted_indexes,
        git_sources=approved_git_map,
        git_policy_path=resolved_git_policy,
        git_policy_sha256=git_policy_digest,
        exceptions_path=resolved_exceptions,
        exceptions_sha256=exc_sha,
        exceptions=tuple(exc_list),
        native_exceptions_config=native_exc_cfg,
        native_exceptions_config_sha256=hashlib.sha256(
            native_exc_cfg.encode("utf-8")
        ).hexdigest(),
    )
    return project_root, workspace, disclosure


def bind_dependency_scan_input(
    project: Path | str,
    *,
    workspace_root: Path | str | None = None,
    public_indexes: Sequence[str] = (),
    git_policy_path: Path | str | None = None,
    exceptions_path: Path | str | None = None,
    now: dt.datetime | None = None,
    validate_exceptions: bool = True,
    helper_ref: str | None = None,
    helper_commit: str | None = None,
    disclosure: DependencyDisclosurePolicy | None = None,
) -> DependencyScanInput:
    """Bind exact project metadata, lockfile bytes and disclosure policy in one pass."""
    bound_at = now or dt.datetime.now(dt.UTC)
    norm_ref, norm_commit = _validate_helper_identity(helper_ref, helper_commit)
    if disclosure is None:
        project_root, workspace, bound_disclosure = _bind_disclosure_policy(
            project,
            workspace_root=workspace_root,
            public_indexes=public_indexes,
            git_policy_path=git_policy_path,
            exceptions_path=exceptions_path,
            now=bound_at,
            validate_exceptions=validate_exceptions,
        )
    else:
        project_root = Path(project).resolve()
        workspace = (
            Path(workspace_root).resolve() if workspace_root is not None else None
        )
        bound_disclosure = disclosure
    if not (project_root / "pyproject.toml").is_file():
        raise SecurityError("project_missing")
    if not (project_root / "uv.lock").is_file():
        raise SecurityError("lock_missing")
    pyproject_bytes = _read(project_root / "pyproject.toml", 1024 * 1024)
    lock_bytes = _read(project_root / "uv.lock", MAX_LOCK_BYTES)
    try:
        project_metadata = tomllib.loads(pyproject_bytes.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise SecurityError("project_format_invalid") from None
    try:
        lock_text = lock_bytes.decode("utf-8")
    except UnicodeError:
        raise SecurityError("lock_format_invalid") from None
    return DependencyScanInput(
        project_root=project_root,
        workspace_root=workspace,
        pyproject_bytes=pyproject_bytes,
        pyproject_sha256=hashlib.sha256(pyproject_bytes).hexdigest(),
        project_metadata=project_metadata,
        lock_bytes=lock_bytes,
        lock_sha256=hashlib.sha256(lock_bytes).hexdigest(),
        lock_text=lock_text,
        disclosure=bound_disclosure,
        bound_at=bound_at,
        helper_ref=norm_ref,
        helper_commit=norm_commit,
    )


def _root_git_declaration_matches(
    declared: object, repository: str, commit: str
) -> bool:
    """Accept one exact pin, including uv's marker-qualified exact rev."""
    if declared is None:
        return True
    if not isinstance(declared, dict):
        return False
    keys = set(declared)
    if keys == {"git", "rev", "marker"}:
        marker = declared.get("marker")
        if (
            not isinstance(marker, str)
            or not marker.strip()
            or len(marker) > 512
            or any(character in marker for character in "\0\r\n")
        ):
            return False
    elif keys != {"git", "rev"}:
        return False
    return declared.get("git") == repository and declared.get("rev") == commit


def approved_git(
    name: str,
    source: Mapping[str, Any],
    project: Mapping[str, Any],
    policy: Mapping[str, Mapping[str, str]],
) -> bool:
    """Match the actual lock identity and any root declaration to the explicit pin."""
    if (
        set(source) != {"git"}
        or name not in policy
        or not isinstance(source["git"], str)
    ):
        return False
    expected = policy[name]
    parsed = urllib.parse.urlsplit(source["git"])
    repository = urllib.parse.urlunsplit(parsed._replace(query="", fragment=""))
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if (
        repository != expected["repository"]
        or parsed.fragment != expected["commit"]
        or query not in ({}, {"rev": [expected["commit"]]})
    ):
        return False
    declared = project.get("tool", {}).get("uv", {}).get("sources", {}).get(name)
    return _root_git_declaration_matches(declared, repository, expected["commit"])


def _build_git_custom_lockfile(git_sources: Sequence[Mapping[str, str]]) -> bytes:
    native_git = {
        "results": [
            {
                "packages": [
                    {
                        "package": {
                            "name": repository,
                            "commit": commit,
                        }
                    }
                    for repository, commit in sorted(
                        {(item["repository"], item["commit"]) for item in git_sources}
                    )
                ]
            }
        ]
    }
    return json.dumps(native_git).encode("utf-8")


def inventory_locked_dependencies(
    project_or_input: DependencyScanInput | Mapping[str, Any],
    lock_text: str | None = None,
    *,
    disclosure: DependencyDisclosurePolicy | None = None,
    public_indexes: Sequence[str] = (),
    git_sources: Mapping[str, Mapping[str, str]] | None = None,
) -> LockedDependencyInventory:
    """Build source-aware inventory keyed by complete package/source identity."""
    if isinstance(project_or_input, DependencyScanInput):
        project = project_or_input.project_metadata
        effective_lock = project_or_input.lock_text if lock_text is None else lock_text
        effective_disclosure = disclosure or project_or_input.disclosure
        accepted_indexes = set(effective_disclosure.public_indexes)
        approved_git_map: Mapping[str, Mapping[str, str]] = (
            effective_disclosure.git_sources
        )
    else:
        if lock_text is None:
            raise SecurityError("lock_format_invalid")
        project = project_or_input
        effective_lock = lock_text
        if disclosure is not None:
            accepted_indexes = set(disclosure.public_indexes)
            approved_git_map = disclosure.git_sources
        else:
            accepted_indexes = public_registry_policy(public_indexes)
            approved_git_map = git_sources or {}

    try:
        parsed = tomllib.loads(effective_lock)
    except ValueError:
        raise SecurityError("lock_format_invalid") from None
    if type(parsed.get("version")) is not int or parsed["version"] != 1:
        raise SecurityError("lock_format_unsupported")
    packages = parsed.get("package")
    if not isinstance(packages, list) or len(packages) > MAX_PACKAGES:
        raise SecurityError("lock_format_invalid")
    project_table = project.get("project")
    if not isinstance(project_table, Mapping) or "name" not in project_table:
        raise SecurityError("project_format_invalid")
    project_name = _name(project_table["name"])

    expected: set[tuple[str, str]] = set()
    unsupported: list[dict[str, str]] = []
    selected_git: list[dict[str, str]] = []
    by_identity: dict[tuple[str, str, str], dict[str, Any]] = {}
    root_editable = False

    for package in packages:
        if not isinstance(package, dict):
            raise SecurityError("lock_format_invalid")
        name, version = _name(package.get("name")), package.get("version")
        source = package.get("source", {})
        if (
            not isinstance(version, str)
            or not version
            or len(version) > 200
            or not isinstance(source, dict)
        ):
            raise SecurityError("lock_format_invalid")
        if name == project_name and source in ({"virtual": "."}, {"editable": "."}):
            root_editable = source == {"editable": "."}
            continue
        if (
            isinstance(source.get("registry"), str)
            and source["registry"].rstrip("/") in accepted_indexes
            and set(source) == {"registry"}
        ):
            expected.add((name, version))
            by_identity[("PyPI", name, version)] = {
                "ecosystem": "PyPI",
                "package": name,
                "version": version,
                "registry": source["registry"].rstrip("/"),
            }
        elif approved_git(name, source, project, approved_git_map):
            pin = approved_git_map[name]
            entry = {
                "package": name,
                "version": version,
                "repository": pin["repository"],
                "commit": pin["commit"],
            }
            selected_git.append(entry)
            by_identity[("GIT", pin["repository"], pin["commit"])] = {
                "ecosystem": "GIT",
                **entry,
            }
        else:
            unsupported.append(
                {
                    "package": name,
                    "version": version,
                    "reason": "non_public_pypi_source",
                }
            )

    scanner_lock = effective_lock
    if root_editable:
        blocks = scanner_lock.split("[[package]]")
        for i, block in enumerate(blocks[1:], 1):
            entry = tomllib.loads("[[package]]" + block)["package"][0]
            if _name(entry["name"]) == project_name and entry.get("source") == {
                "editable": "."
            }:
                blocks[i], count = re.subn(
                    r'(?m)^source[ \t]*=[ \t]*\{[ \t]*editable[ \t]*=[ \t]*"\."[ \t]*\}[ \t]*\r?$',
                    'source = { virtual = "." }',
                    block,
                )
                if count != 1:
                    raise SecurityError("local_project_exclusion_unavailable")
        scanner_lock = "[[package]]".join(blocks)
        for package in parsed["package"]:
            if _name(package["name"]) == project_name and package.get("source") == {
                "editable": "."
            }:
                package["source"] = {"virtual": "."}
        if tomllib.loads(scanner_lock) != parsed:
            raise SecurityError("local_project_exclusion_unavailable")

    git_custom_bytes: bytes | None = None
    if selected_git:
        parsed = tomllib.loads(scanner_lock)

        def selected_entity(package: Mapping[str, Any]) -> bool:
            source = package.get("source")
            if not isinstance(source, dict):
                return False
            pkg_name = _name(package["name"])
            pkg_ver = package.get("version")
            return any(
                item["package"] == pkg_name and item["version"] == pkg_ver
                for item in selected_git
            ) and approved_git(pkg_name, source, project, approved_git_map)

        blocks = scanner_lock.split("[[package]]")
        scanner_lock = blocks[0] + "".join(
            "[[package]]" + block
            for block in blocks[1:]
            if not selected_entity(tomllib.loads("[[package]]" + block)["package"][0])
        )
        parsed["package"] = [
            item for item in parsed["package"] if not selected_entity(item)
        ]
        if tomllib.loads(scanner_lock) != parsed:
            raise SecurityError("git_scan_input_invalid")
        git_custom_bytes = _build_git_custom_lockfile(selected_git)

    return LockedDependencyInventory(
        expected_pypi=frozenset(expected),
        git_sources=tuple(selected_git),
        unsupported=tuple(unsupported),
        scanner_lock_text=scanner_lock,
        scanner_lock_sha256=hashlib.sha256(scanner_lock.encode("utf-8")).hexdigest(),
        git_custom_lock_bytes=git_custom_bytes,
        git_custom_lock_sha256=(
            hashlib.sha256(git_custom_bytes).hexdigest()
            if git_custom_bytes is not None
            else None
        ),
        root_editable_excluded=root_editable,
        by_identity=by_identity,
    )


def lock_inventory(
    project: Mapping[str, Any],
    lock_text: str,
    public_indexes: Sequence[str] = (),
    git_sources: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[set[tuple[str, str]], list[dict[str, str]], str, list[dict[str, str]]]:
    """Inventory public lock entries; never resolve dependencies or match advisories."""
    inv = inventory_locked_dependencies(
        project,
        lock_text,
        public_indexes=public_indexes,
        git_sources=git_sources,
    )
    return (
        set(inv.expected_pypi),
        list(inv.unsupported),
        inv.scanner_lock_text,
        list(inv.git_sources),
    )


def _strict_json(
    data: bytes | str, error_category: str = "scanner_response_invalid"
) -> Any:
    def invalid_constant(_value: str) -> Any:
        raise SecurityError(error_category)

    def finite_float(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise SecurityError(error_category)
        return value

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise SecurityError(error_category)
            result[key] = value
        return result

    try:
        return json.loads(
            data,
            object_pairs_hook=unique,
            parse_constant=invalid_constant,
            parse_float=finite_float,
        )
    except (ValueError, UnicodeError):
        raise SecurityError(error_category) from None


def _json(data: bytes | str) -> Any:
    return _strict_json(data, "scanner_response_invalid")


def _input_key(path: str | Path) -> str:
    """Identity of one scan input path, independent of the host OS.

    OSV 2.6.0 on Windows writes the same absolute path back with forward
    slashes. Drive and UNC paths are case-insensitive; POSIX paths stay
    case-sensitive. Matching uses the whole path, not the file name.
    """
    text = str(path).strip().replace("\\", "/")
    if re.fullmatch(r"[A-Za-z]:/.*", text) or text.startswith("//"):
        return text.casefold()
    return text


def _bound_scan_source(
    native: object, allowed: Mapping[str, str], seen: set[str]
) -> str:
    """Require this result group to be one of this invocation's lock inputs."""
    if not isinstance(native, dict):
        raise SecurityError("scanner_response_invalid")
    path, kind = native.get("path"), native.get("type")
    if (
        kind != "lockfile"
        or not isinstance(path, str)
        or not path.strip()
        or any(character in path for character in "\0\r\n")
    ):
        raise SecurityError("scanner_response_invalid")
    key = _input_key(path)
    if key not in allowed or key in seen:
        raise SecurityError("scan_source_mismatch")
    seen.add(key)
    return allowed[key]


def _extract_fixed_versions(
    vulnerability: Mapping[str, Any], *, ecosystem: str, package_name: str
) -> set[str]:
    fixed: set[str] = set()
    affected_entries = vulnerability.get("affected", [])
    if not isinstance(affected_entries, list):
        raise SecurityError("scanner_response_invalid")
    for affected in affected_entries:
        if not isinstance(affected, dict):
            raise SecurityError("scanner_response_invalid")
        affected_package = affected.get("package", {})
        if not isinstance(affected_package, dict):
            raise SecurityError("scanner_response_invalid")
        if affected_package.get("ecosystem") != ecosystem:
            continue
        raw_affected_name = affected_package.get("name")
        if ecosystem == "PyPI":
            if _name(raw_affected_name, "scanner_response_invalid") != package_name:
                continue
        elif raw_affected_name != package_name:
            continue
        ranges = affected.get("ranges", [])
        if not isinstance(ranges, list):
            raise SecurityError("scanner_response_invalid")
        for affected_range in ranges:
            if not isinstance(affected_range, dict):
                raise SecurityError("scanner_response_invalid")
            events = affected_range.get("events", [])
            if not isinstance(events, list):
                raise SecurityError("scanner_response_invalid")
            for event in events:
                if not isinstance(event, dict):
                    raise SecurityError("scanner_response_invalid")
                if isinstance(event.get("fixed"), str):
                    fixed.add(event["fixed"])
    return fixed


def parse_scanner_observation(
    raw: bytes | str,
    expected: set[tuple[str, str]] | frozenset[tuple[str, str]],
    exit_code: int,
    max_findings: int = 100,
    *,
    git_sources: Sequence[Mapping[str, str]] = (),
    source_inputs: Mapping[str, str] | None = None,
) -> ScannerObservation:
    """Validate native OSV all-packages output and project a sanitized view.

    Enforces:
    - native exit classification distinct from gate verdict,
    - no normalized path key collisions in ``source_inputs``,
    - exact one-to-one coverage of every bound native input group (``seen == set(allowed)``),
    - ecosystem-scoped finding identity ``(ecosystem, package, version, id)`` with
      deterministic union of ``aliases`` / ``fixed_versions`` (no last-write-wins),
    - exact raw native byte SHA-256 recorded prior to path-label sanitization.
    """
    if exit_code not in (0, 1):
        raise SecurityError(
            {
                129: "vulnerability_database_unavailable",
                128: "scanner_no_packages",
                130: "scanner_config_error",
            }.get(exit_code, "scanner_execution_error")
        )
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise SecurityError("scanner_response_invalid")
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    data = _strict_json(raw_bytes, "scanner_response_invalid")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("results"), list)
        or data.get("experimental_generic_findings")
    ):
        raise SecurityError("scanner_response_invalid")
    if not isinstance(source_inputs, Mapping) or not source_inputs:
        raise SecurityError("scanner_response_invalid")

    allowed: dict[str, str] = {}
    for path, kind in source_inputs.items():
        if kind not in {"pypi", "git"} or not isinstance(path, str) or not path.strip():
            raise SecurityError("scanner_response_invalid")
        key = _input_key(path)
        if key in allowed:
            raise SecurityError("scan_source_mismatch")
        allowed[key] = kind

    expected_set = set(expected)
    expected_git = {(item["repository"], item["commit"]) for item in git_sources}
    actual: set[tuple[str, str]] = set()
    actual_git: set[tuple[str, str]] = set()
    seen: set[str] = set()
    findings_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    group_summaries: list[dict[str, Any]] = []
    labels = {"pypi": "uv.lock", "git": "approved-git-native-input"}

    sanitized_data = copy.deepcopy(data)
    for source in sanitized_data["results"]:
        if not isinstance(source, dict) or not isinstance(source.get("packages"), list):
            raise SecurityError("scanner_response_invalid")
        group_kind = _bound_scan_source(source.get("source"), allowed, seen)
        label = labels[group_kind]
        # scanner.json is a sanitized projection: the label replaces the
        # temporary native path after the group has been bound to this input.
        source["source"] = {"path": label, "type": "lockfile"}
        group_pkg_count = 0
        group_finding_count = 0
        for item in source["packages"]:
            if not isinstance(item, dict) or not isinstance(item.get("package"), dict):
                raise SecurityError("scanner_response_invalid")
            package = item["package"]
            is_git = package.get("ecosystem") == "GIT"
            if is_git != (group_kind == "git"):
                raise SecurityError("scan_source_mismatch")
            if is_git:
                repo = package.get("name")
                commit = package.get("commit")
                if (
                    not isinstance(repo, str)
                    or not isinstance(commit, str)
                    or (repo, commit) not in expected_git
                    or package.get("version", "") != ""
                ):
                    raise SecurityError("scan_coverage_gap")
                actual_git.add((repo, commit))
                ecosystem, name, version = "GIT", repo, commit
            else:
                name = _name(package.get("name"), "scanner_response_invalid")
                version = package.get("version")
                if package.get("ecosystem") != "PyPI" or not isinstance(version, str):
                    raise SecurityError("scanner_response_invalid")
                actual.add((name, version))
                ecosystem = "PyPI"
            group_pkg_count += 1
            vulnerabilities = item.get("vulnerabilities", [])
            if not isinstance(vulnerabilities, list):
                raise SecurityError("scanner_response_invalid")
            for vulnerability in vulnerabilities:
                if not isinstance(vulnerability, dict):
                    raise SecurityError("scanner_response_invalid")
                identifier = vulnerability.get("id")
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or len(identifier) > 200
                ):
                    raise SecurityError("scanner_response_invalid")
                fixed = _extract_fixed_versions(
                    vulnerability, ecosystem=ecosystem, package_name=name
                )
                aliases = vulnerability.get("aliases", [])
                if not isinstance(aliases, list) or any(
                    not isinstance(alias, str) or len(alias) > 200 for alias in aliases
                ):
                    raise SecurityError("scanner_response_invalid")
                finding_key = (ecosystem, name, version, identifier)
                existing = findings_by_key.get(finding_key)
                if existing is not None:
                    if is_git and (
                        existing.get("repository") != name
                        or existing.get("commit") != version
                    ):
                        raise SecurityError("scanner_response_invalid")
                    existing["aliases"] = sorted(
                        set(existing["aliases"]) | set(aliases)
                    )
                    existing["fixed_versions"] = sorted(
                        set(existing["fixed_versions"]) | fixed
                    )
                else:
                    record: dict[str, Any] = {
                        "package": name,
                        "version": version,
                        "id": identifier,
                        "aliases": sorted(set(aliases)),
                        "fixed_versions": sorted(fixed),
                        "triggers_gate": True,
                    }
                    if is_git:
                        record.update(ecosystem="GIT", repository=name, commit=version)
                    findings_by_key[finding_key] = record
                group_finding_count += 1
        group_summaries.append(
            {
                "label": label,
                "kind": group_kind,
                "package_count": group_pkg_count,
                "finding_count": group_finding_count,
            }
        )

    if seen != set(allowed) or actual != expected_set or actual_git != expected_git:
        raise SecurityError("scan_coverage_gap")
    if bool(findings_by_key) != (exit_code == 1):
        raise SecurityError("scanner_exit_result_disagreement")

    ordered_findings = [findings_by_key[key] for key in sorted(findings_by_key)]
    package_identities = sorted(
        [("PyPI", pkg_name, pkg_ver) for pkg_name, pkg_ver in actual]
        + [("GIT", repo, commit) for repo, commit in actual_git]
    )
    sanitized_projection_sha = _canonical_json_sha256(sanitized_data)
    package_identities_sha = _canonical_json_sha256(package_identities)
    status: Literal["passed", "failed"] = "failed" if ordered_findings else "passed"
    summary_dict: dict[str, Any] = {
        "status": status,
        "dependencies_scanned": len(actual) + len(actual_git),
        "vulnerabilities": ordered_findings[:max_findings],
        "vulnerability_records": len(ordered_findings),
        "omitted_findings": max(0, len(ordered_findings) - max_findings),
    }
    return ScannerObservation(
        status=status,
        native_exit_code=exit_code,
        dependencies_scanned=len(actual) + len(actual_git),
        vulnerabilities=tuple(ordered_findings[:max_findings]),
        vulnerability_records=len(ordered_findings),
        omitted_findings=max(0, len(ordered_findings) - max_findings),
        raw_sha256=raw_sha256,
        sanitized_projection=sanitized_data,
        projection_rule_version=PROJECTION_RULE_VERSION,
        groups=tuple(group_summaries),
        summary_dict=summary_dict,
        sanitized_projection_sha256=sanitized_projection_sha,
        package_identities_sha256=package_identities_sha,
    )


def scanner_result(
    raw: bytes | str,
    expected: set[tuple[str, str]] | frozenset[tuple[str, str]],
    exit_code: int,
    max_findings: int,
    git_sources: Sequence[Mapping[str, str]] = (),
    source_inputs: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Interpret the pinned all-packages contract, not terminal output."""
    obs = parse_scanner_observation(
        raw,
        expected,
        exit_code,
        max_findings,
        git_sources=git_sources,
        source_inputs=source_inputs,
    )
    return dict(obs.summary_dict), obs.sanitized_projection


def derive_gate_decision(status: str, mode: str) -> dict[str, Any]:
    """Single pure gate reducer shared by scan producer and independent bundle reader."""
    valid_mode = isinstance(mode, str) and mode in {"off", "report", "enforce"}
    effective_mode = mode if valid_mode else "invalid"
    passed = status in {"passed", "not_applicable"}
    blocking = effective_mode == "enforce" or not valid_mode
    return {
        "mode": effective_mode,
        "passed": None if effective_mode == "off" else passed,
        "blocking": blocking,
        "exit_code": int(blocking and not passed),
    }


def scan_and_observe(
    project: Path | str,
    *,
    mode: str = "off",
    scanner: Path | str | PreparedScannerAsset | None = None,
    uv: str = "uv",
    exceptions: Path | str | None = None,
    cache: Path | str | None = None,
    max_findings: int = 100,
    timeout: int = 120,
    runner: Callable[..., Any] = _run,
    now: dt.datetime | None = None,
    workspace_root: Path | str | None = None,
    public_indexes: Sequence[str] = (),
    git_policy_path: Path | str | None = None,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
    helper_ref: str | None = None,
    helper_commit: str | None = None,
) -> tuple[dict[str, Any], ScannerObservation | None]:
    started = time.perf_counter()
    fixed_now = now
    now_utc = now or dt.datetime.now(dt.UTC)
    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "not_applicable",
        "scan_target": "uv.lock",
        "scan_scope": "public_pypi_locked_dependencies",
        "scope_note": "Potential lockfile findings across environments; not proof of installation or exploitability.",
        "database_mode": "online",
        "database": {
            "mode": "online",
            "authority": "unverified_online_service",
            "observed_at": now_utc.isoformat(),
            "freshness_verified": False,
        },
        "integrity": {
            "status": "not_applicable",
            "check": "uv lock --check",
            "exit_code": None,
        },
        "scanner": {
            "name": "osv-scanner",
            "version": SCANNER_VERSION,
            "status": "not_applicable",
            "exit_code": None,
        },
        "dependencies_scanned": None,
        "vulnerability_records": 0,
        "vulnerabilities": [],
        "omitted_findings": 0,
        "unsupported_dependencies": [],
        "exceptions": [],
        "diagnostics": [],
        "scanner_binary_cache_hit": None,
        "timings": {
            "lockfile_read_seconds": 0.0,
            "integrity_check_seconds": 0.0,
            "scanner_initialization_seconds": 0.0,
            "vulnerability_query_seconds": 0.0,
        },
    }
    observation: ScannerObservation | None = None
    phase = "configuration"
    stage = started
    valid_mode = isinstance(mode, str) and mode in {"off", "report", "enforce"}
    effective_mode = mode if valid_mode else "invalid"
    try:
        if not valid_mode:
            raise SecurityError("mode_invalid")
        if type(max_findings) is not int or not 1 <= max_findings <= 1000:
            raise SecurityError("finding_limit_invalid")
        if type(timeout) is not int or not 1 <= timeout <= 600:
            raise SecurityError("timeout_invalid")
        if effective_mode != "off":
            norm_ref, norm_commit = _validate_helper_identity(helper_ref, helper_commit)
            if norm_ref is not None or norm_commit is not None:
                report["helper_identity"] = {
                    "ref": norm_ref,
                    "commit_sha": norm_commit,
                }
            stage = time.perf_counter()
            phase = "configuration"
            project_path, _, disclosure = _bind_disclosure_policy(
                project,
                workspace_root=workspace_root,
                public_indexes=public_indexes,
                git_policy_path=git_policy_path,
                exceptions_path=exceptions,
                now=now_utc,
                validate_exceptions=False,
            )
            report["public_registry_policy"] = list(disclosure.public_indexes)
            policy_digest = disclosure.git_policy_sha256
            if disclosure.git_sources:
                report["git_policy_sha256"] = policy_digest

            phase = "lockfile"
            stage = time.perf_counter()
            bound_input = bind_dependency_scan_input(
                project_path,
                workspace_root=workspace_root,
                now=now_utc,
                validate_exceptions=False,
                helper_ref=norm_ref,
                helper_commit=norm_commit,
                disclosure=disclosure,
            )
            inventory = inventory_locked_dependencies(bound_input)
            expected = inventory.expected_pypi
            unsupported = list(inventory.unsupported)
            scanner_lock = inventory.scanner_lock_text
            git_sources = list(inventory.git_sources)
            if git_sources:
                report["scan_scope"] = "public_pypi_and_approved_git_commits"
                report["git_sources"] = [
                    {
                        **item,
                        "source_integrity": "passed",
                        "advisory_query": "not_executed",
                    }
                    for item in git_sources
                ]
                report["scope_note"] += (
                    " Git queries match known commit advisories; they are not source-code audits or proof of advisory availability for a private repository."
                )
            report["unsupported_dependencies"] = unsupported[:100]
            report["unsupported_dependency_count"] = len(unsupported)
            report["omitted_unsupported_dependencies"] = max(0, len(unsupported) - 100)
            report["lock_sha256"] = bound_input.lock_sha256
            report["input_digests"] = {
                "pyproject_sha256": bound_input.pyproject_sha256,
                "lock_sha256": bound_input.lock_sha256,
                "scanner_lock_sha256": inventory.scanner_lock_sha256,
                "git_custom_lock_sha256": inventory.git_custom_lock_sha256,
                "git_policy_sha256": bound_input.disclosure.git_policy_sha256,
                "exceptions_sha256": None,
                "native_exceptions_config_sha256": None,
            }
            report["timings"]["lockfile_read_seconds"] = time.perf_counter() - stage

            stage = time.perf_counter()
            phase = "integrity"
            uv_argv = (str(uv), "lock", "--check", "--project", str(project_path))
            _require_admitted(
                admission_fn,
                "uv",
                "uv/lock-check",
                "locked",
                launch_executable=str(uv) if Path(str(uv)).is_absolute() else None,
                launch_argv=uv_argv,
                record=report,
            )
            checked = runner(list(uv_argv), project_path, timeout)
            report["timings"]["integrity_check_seconds"] = time.perf_counter() - stage
            report["integrity"]["exit_code"] = checked.returncode
            if checked.returncode != 0:
                outdated = checked.returncode in (1, 2) and bool(
                    re.search(
                        r"lockfile(?: at .+)? needs to be updated",
                        checked.stderr.lower(),
                    )
                )
                report["integrity"]["status"] = "failed" if outdated else "error"
                raise SecurityError(
                    "lock_outdated" if outdated else "integrity_check_error"
                )
            report["integrity"]["status"] = "passed"
            if unsupported:
                raise SecurityError("scan_coverage_gap")
            if (
                _read(project_path / "uv.lock", MAX_LOCK_BYTES)
                != bound_input.lock_bytes
                or _read(project_path / "pyproject.toml", 1024 * 1024)
                != bound_input.pyproject_bytes
            ):
                raise SecurityError("project_changed_during_check")

            exc_list, native_config, exc_sha = _load_exceptions_policy(
                exceptions, now_utc
            )
            native_config_bytes = native_config.encode("utf-8")
            report["exceptions"] = exc_list
            report["input_digests"]["exceptions_sha256"] = exc_sha
            report["input_digests"]["native_exceptions_config_sha256"] = hashlib.sha256(
                native_config_bytes
            ).hexdigest()

            if not expected and not git_sources:
                report["dependencies_scanned"] = 0
                report["diagnostics"].append("no_third_party_dependencies")
            else:
                stage = time.perf_counter()
                phase = "scanner_initialization"
                if scanner is None:
                    cache_target = (
                        cache or project_path / ".cache/engineering-ci-security"
                    )
                    if install_scanner is _DEFAULT_INSTALL_SCANNER:
                        prepared_asset = prepare_scanner_asset(cache=cache_target)
                        report["scanner_binary_cache_hit"] = prepared_asset.cache_hit
                        scanner_path = prepared_asset.executable_path
                        scanner_exe_sha = prepared_asset.executable_sha256
                        asset_sha = prepared_asset.artifact_sha256
                    else:
                        scanner_path, report["scanner_binary_cache_hit"] = (
                            install_scanner(cache_target)
                        )
                        resolved_key = _resolve_platform_key()
                        asset_sha = (
                            SCANNER_ASSETS[resolved_key][1]
                            if resolved_key is not None
                            else None
                        )
                        if Path(scanner_path).is_file():
                            if asset_sha is None:
                                raise SecurityError("scanner_platform_unsupported")
                            scanner_exe_sha = _recheck_bound_scanner(
                                Path(scanner_path), asset_sha
                            )
                        else:
                            scanner_exe_sha = None
                elif isinstance(scanner, PreparedScannerAsset):
                    resolved_key = _resolve_platform_key()
                    if resolved_key is None:
                        raise SecurityError("scanner_platform_unsupported")
                    expected_asset_sha = SCANNER_ASSETS[resolved_key][1]
                    if (
                        scanner.tool_id != "osv-scanner"
                        or scanner.version != SCANNER_VERSION
                        or scanner.artifact_sha256 != expected_asset_sha
                        or scanner.executable_sha256 != expected_asset_sha
                    ):
                        raise SecurityError("scanner_integrity_error")
                    scanner_path = str(Path(scanner.executable_path).resolve())
                    scanner_exe_sha = _recheck_bound_scanner(
                        Path(scanner_path), scanner.executable_sha256
                    )
                    asset_sha = scanner.artifact_sha256
                else:
                    prepared_asset = prepare_scanner_asset(scanner=scanner)
                    scanner_path = prepared_asset.executable_path
                    scanner_exe_sha = prepared_asset.executable_sha256
                    asset_sha = prepared_asset.artifact_sha256
                report["scanner"]["artifact_sha256"] = asset_sha
                report["scanner"]["executable_sha256"] = scanner_exe_sha

                scanner_file = Path(scanner_path)
                version_argv = (str(scanner_path), "--version")
                _recheck_bound_scanner(scanner_file, scanner_exe_sha)
                _require_admitted(
                    admission_fn,
                    "osv-scanner",
                    "osv-scanner/scan",
                    SCANNER_VERSION,
                    launch_executable=str(scanner_path),
                    launch_executable_sha256=scanner_exe_sha,
                    launch_argv=version_argv,
                    record=report,
                )
                _recheck_bound_scanner(scanner_file, scanner_exe_sha)
                version = runner(list(version_argv), project_path, timeout)
                if version.returncode != 0 or not re.search(
                    r"(?m)^osv-scanner version: "
                    + re.escape(SCANNER_VERSION)
                    + r"\s*$",
                    version.stdout,
                ):
                    raise SecurityError("scanner_version_mismatch")
                report["timings"]["scanner_initialization_seconds"] = (
                    time.perf_counter() - stage
                )
                with tempfile.TemporaryDirectory(
                    prefix="engineering-ci-security-"
                ) as temp_dir:
                    temp = Path(temp_dir)
                    (temp / "uv.lock").write_bytes(scanner_lock.encode("utf-8"))
                    (temp / "osv-scanner.toml").write_bytes(native_config_bytes)
                    source_inputs: dict[str, str] = {}
                    lockfiles: list[str] = []
                    if expected:
                        pypi_input = temp / "uv.lock"
                        source_inputs[str(pypi_input)] = "pypi"
                        lockfiles.append("--lockfile=" + str(pypi_input))
                    if git_sources and inventory.git_custom_lock_bytes is not None:
                        git_input = temp / "osv-scanner.json"
                        git_input.write_bytes(inventory.git_custom_lock_bytes)
                        source_inputs[str(git_input)] = "git"
                        lockfiles.append("--lockfile=osv-scanner:" + str(git_input))
                    stage = time.perf_counter()
                    phase = "vulnerability_query"
                    for item in report.get("git_sources", []):
                        item["advisory_query"] = "unavailable"
                    scan_argv = (
                        str(scanner_path),
                        "scan",
                        "source",
                        *lockfiles,
                        "--config=" + str(temp / "osv-scanner.toml"),
                        "--format=json",
                        "--all-packages",
                        "--output-file=" + str(temp / "scanner.json"),
                    )
                    _recheck_bound_scanner(scanner_file, scanner_exe_sha)
                    _require_admitted(
                        admission_fn,
                        "osv-scanner",
                        "osv-scanner/scan",
                        SCANNER_VERSION,
                        launch_executable=str(scanner_path),
                        launch_executable_sha256=scanner_exe_sha,
                        launch_argv=scan_argv,
                        record=report,
                    )
                    _recheck_bound_scanner(scanner_file, scanner_exe_sha)
                    result = runner(list(scan_argv), project_path, timeout)
                    report["timings"]["vulnerability_query_seconds"] = (
                        time.perf_counter() - stage
                    )
                    report["scanner"]["exit_code"] = result.returncode
                    # Preserve error classification before considering any JSON.
                    if result.returncode not in (0, 1):
                        parse_scanner_observation(
                            b"",
                            expected,
                            result.returncode,
                            max_findings,
                            git_sources=git_sources,
                            source_inputs=source_inputs,
                        )
                    if not (temp / "scanner.json").is_file():
                        raise SecurityError("scanner_response_missing")
                    observation = parse_scanner_observation(
                        _read(temp / "scanner.json", MAX_RESULT_BYTES),
                        expected,
                        result.returncode,
                        max_findings,
                        git_sources=git_sources,
                        source_inputs=source_inputs,
                    )
                    report.update(observation.summary_dict)
                    report["scanner"]["status"] = "complete"
                    report["scanner"]["raw_output_sha256"] = observation.raw_sha256
                    report["scanner"]["sanitized_projection_sha256"] = (
                        observation.sanitized_projection_sha256
                    )
                    report["scanner"]["package_identities_sha256"] = (
                        observation.package_identities_sha256
                    )
                    report["scanner"]["sanitized_projection_rule_version"] = (
                        observation.projection_rule_version
                    )
                    report["scanner"]["groups"] = [dict(g) for g in observation.groups]
                    for item in report.get("git_sources", []):
                        item["advisory_query"] = "complete"
                current = fixed_now or dt.datetime.now(dt.UTC)
                if any(
                    item["active"]
                    and dt.datetime.fromisoformat(item["expires_at"]) <= current
                    for item in report["exceptions"]
                ):
                    raise SecurityError("exception_expired_during_scan")
                if (
                    _read(project_path / "uv.lock", MAX_LOCK_BYTES)
                    != bound_input.lock_bytes
                    or _read(project_path / "pyproject.toml", 1024 * 1024)
                    != bound_input.pyproject_bytes
                ):
                    raise SecurityError("project_changed_during_scan")
                if (
                    git_policy_path is not None
                    and hashlib.sha256(_read(git_policy_path, 65536)).hexdigest()
                    != policy_digest
                ):
                    raise SecurityError("git_policy_changed_during_scan")
    except SecurityError as error:
        report["status"] = "error"
        report["diagnostics"].append(error.category)
        observation = None
    except subprocess.TimeoutExpired:
        report["status"] = "error"
        report["diagnostics"].append("execution_timeout")
        observation = None
    except FileNotFoundError:
        report["status"] = "error"
        report["diagnostics"].append(
            "tool_missing" if phase != "lockfile" else "input_missing"
        )
        observation = None
    except (OSError, urllib.error.URLError):
        report["status"] = "error"
        report["diagnostics"].append("tool_or_network_unavailable")
        observation = None
    except (ValueError, KeyError, TypeError, AttributeError):
        report["status"] = "error"
        report["diagnostics"].append("input_or_scanner_response_invalid")
        observation = None
    if report["status"] == "error":
        observation = None
        had_complete_native_output = (
            report["scanner"].get("status") == "complete"
            and type(report["scanner"].get("exit_code")) is int
            and report["scanner"]["exit_code"] in (0, 1)
            and _is_hex64(report["scanner"].get("raw_output_sha256"))
        )
        report["scanner"]["status"] = (
            "error"
            if phase in {"scanner_initialization", "vulnerability_query"}
            else "not_applicable"
        )
        if had_complete_native_output and report["scanner"]["status"] == "error":
            # Native scanner output was obtained prior to a post-scan condition
            # failure (e.g. project_changed_during_scan, missing file on recheck,
            # exception_expired_during_scan, git_policy_changed_during_scan):
            # preserve authentic native exit_code and raw_output_sha256 for
            # attribution while invalidating projection fields so scanner.json
            # stays explicitly unavailable.
            report["scanner"]["native_output_status"] = "post_check_failed"
            report["scanner"].pop("sanitized_projection_sha256", None)
            report["scanner"].pop("package_identities_sha256", None)
            report["scanner"].pop("sanitized_projection_rule_version", None)
            report["scanner"].pop("groups", None)
        if report["integrity"]["status"] == "not_applicable":
            report["integrity"]["status"] = "error"
        timing_key = {
            "lockfile": "lockfile_read_seconds",
            "integrity": "integrity_check_seconds",
            "scanner_initialization": "scanner_initialization_seconds",
            "vulnerability_query": "vulnerability_query_seconds",
        }.get(phase)
        if timing_key and not report["timings"][timing_key]:
            report["timings"][timing_key] = time.perf_counter() - stage
    report["phase"] = phase
    report["gate"] = derive_gate_decision(report["status"], effective_mode)
    report["timings"]["total_seconds"] = time.perf_counter() - started
    return report, observation


def scan(
    project: Path | str,
    *,
    mode: str = "off",
    scanner: Path | str | PreparedScannerAsset | None = None,
    uv: str = "uv",
    exceptions: Path | str | None = None,
    cache: Path | str | None = None,
    max_findings: int = 100,
    timeout: int = 120,
    runner: Callable[..., Any] = _run,
    now: dt.datetime | None = None,
    workspace_root: Path | str | None = None,
    public_indexes: Sequence[str] = (),
    git_policy_path: Path | str | None = None,
    admission_fn: Callable[..., Mapping[str, Any]] | None = None,
    helper_ref: str | None = None,
    helper_commit: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    report, observation = scan_and_observe(
        project,
        mode=mode,
        scanner=scanner,
        uv=uv,
        exceptions=exceptions,
        cache=cache,
        max_findings=max_findings,
        timeout=timeout,
        runner=runner,
        now=now,
        workspace_root=workspace_root,
        public_indexes=public_indexes,
        git_policy_path=git_policy_path,
        admission_fn=admission_fn,
        helper_ref=helper_ref,
        helper_commit=helper_commit,
    )
    return report, (
        observation.sanitized_projection if observation is not None else None
    )


def summary(report: Mapping[str, Any]) -> str:
    def safe(value: object) -> str:
        return (
            str(value)
            .replace("|", "\\|")
            .replace("\n", " ")
            .replace("<", "&lt;")
            .replace(">", "&gt;")[:300]
        )

    rows = [
        ("Scan target", report["scan_target"]),
        ("Scope", report["scan_scope"]),
        ("Lock integrity", report["integrity"]["status"]),
        ("Scanner status", report["scanner"]["status"]),
        ("Database mode", report["database_mode"]),
        ("Dependencies scanned", report["dependencies_scanned"]),
        ("Known vulnerability records", report["vulnerability_records"]),
        (
            "Active exceptions configured",
            sum(item["active"] for item in report["exceptions"]),
        ),
        (
            "Expired exceptions",
            sum(not item["active"] for item in report["exceptions"]),
        ),
        ("Security policy", report["status"]),
        (
            "CI gate",
            "DISABLED"
            if report["gate"]["mode"] == "off"
            else "BLOCK"
            if report["gate"]["exit_code"]
            else "NON-BLOCKING"
            if report["gate"]["mode"] == "report"
            else "PASS",
        ),
    ]
    lines = ["## Dependency Security Summary", "", "| Metric | Result |", "|---|---|"]
    lines.extend(f"| {safe(key)} | {safe(value)} |" for key, value in rows)
    lines.extend(["", report["scope_note"], ""])
    for finding in report["vulnerabilities"][:20]:
        lines.append(
            f"- {safe(finding['package'])} {safe(finding['version'])}: {safe(finding['id'])}; fixed versions in OSV record: {safe(', '.join(finding['fixed_versions']) or 'not provided')}"
        )
    omitted = report["vulnerability_records"] - min(20, len(report["vulnerabilities"]))
    if omitted:
        lines.append(
            f"- {omitted} additional records omitted here; scanner.json is the sanitized projection of the result groups, not an unmodified scanner file."
        )
    for diagnostic in report["diagnostics"]:
        lines.append(f"- Diagnostic: {safe(diagnostic)}")
    for dependency in report["unsupported_dependencies"][:20]:
        lines.append(
            f"- Coverage gap: {safe(dependency['package'])} {safe(dependency['version'])}; {dependency['reason']}"
        )
    return "\n".join(lines) + "\n"


def _analyze_sanitized_projection(
    projection: Mapping[str, Any],
) -> dict[str, Any]:
    """Re-derive groups, package identities and findings from sanitized scanner.json."""
    if not isinstance(projection, Mapping):
        raise SecurityError("bundle_scanner_projection_invalid")
    results = projection.get("results")
    if (
        not isinstance(results, list)
        or not results
        or projection.get("experimental_generic_findings")
    ):
        raise SecurityError("bundle_scanner_projection_invalid")

    label_to_kind = {
        "uv.lock": "pypi",
        "approved-git-native-input": "git",
    }
    seen_labels: set[str] = set()
    pypi_packages: set[tuple[str, str]] = set()
    git_packages: set[tuple[str, str]] = set()
    findings_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    groups: list[dict[str, Any]] = []

    for group in results:
        if not isinstance(group, dict) or not isinstance(group.get("packages"), list):
            raise SecurityError("bundle_scanner_projection_invalid")
        source = group.get("source")
        if not isinstance(source, dict) or source.get("type") != "lockfile":
            raise SecurityError("bundle_scanner_projection_invalid")
        label = source.get("path")
        if (
            not isinstance(label, str)
            or label not in label_to_kind
            or label in seen_labels
        ):
            raise SecurityError("bundle_scanner_projection_invalid")
        seen_labels.add(label)
        group_kind = label_to_kind[label]
        group_pkg_count = 0
        group_finding_count = 0
        for item in group["packages"]:
            if not isinstance(item, dict) or not isinstance(item.get("package"), dict):
                raise SecurityError("bundle_scanner_projection_invalid")
            package = item["package"]
            is_git = package.get("ecosystem") == "GIT"
            if is_git != (group_kind == "git"):
                raise SecurityError("bundle_projection_mismatch")
            if is_git:
                repo = package.get("name")
                commit = package.get("commit")
                if (
                    not isinstance(repo, str)
                    or not repo
                    or not isinstance(commit, str)
                    or not _SHA40_RE.fullmatch(commit)
                    or package.get("version", "") != ""
                ):
                    raise SecurityError("bundle_scanner_projection_invalid")
                git_packages.add((repo, commit))
                ecosystem, name, version = "GIT", repo, commit
            else:
                if package.get("ecosystem") != "PyPI":
                    raise SecurityError("bundle_scanner_projection_invalid")
                try:
                    name = _name(
                        package.get("name"), "bundle_scanner_projection_invalid"
                    )
                except SecurityError:
                    raise SecurityError("bundle_scanner_projection_invalid") from None
                version = package.get("version")
                if not isinstance(version, str) or not version:
                    raise SecurityError("bundle_scanner_projection_invalid")
                pypi_packages.add((name, version))
                ecosystem = "PyPI"
            group_pkg_count += 1
            vulnerabilities = item.get("vulnerabilities", [])
            if not isinstance(vulnerabilities, list):
                raise SecurityError("bundle_scanner_projection_invalid")
            for vulnerability in vulnerabilities:
                if not isinstance(vulnerability, dict):
                    raise SecurityError("bundle_scanner_projection_invalid")
                identifier = vulnerability.get("id")
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or len(identifier) > 200
                ):
                    raise SecurityError("bundle_scanner_projection_invalid")
                try:
                    fixed = _extract_fixed_versions(
                        vulnerability, ecosystem=ecosystem, package_name=name
                    )
                except SecurityError:
                    raise SecurityError("bundle_scanner_projection_invalid") from None
                aliases = vulnerability.get("aliases", [])
                if not isinstance(aliases, list) or any(
                    not isinstance(alias, str) or len(alias) > 200 for alias in aliases
                ):
                    raise SecurityError("bundle_scanner_projection_invalid")
                finding_key = (ecosystem, name, version, identifier)
                existing = findings_by_key.get(finding_key)
                if existing is not None:
                    existing["aliases"] = sorted(
                        set(existing["aliases"]) | set(aliases)
                    )
                    existing["fixed_versions"] = sorted(
                        set(existing["fixed_versions"]) | fixed
                    )
                else:
                    record: dict[str, Any] = {
                        "package": name,
                        "version": version,
                        "id": identifier,
                        "aliases": sorted(set(aliases)),
                        "fixed_versions": sorted(fixed),
                        "triggers_gate": True,
                    }
                    if is_git:
                        record.update(ecosystem="GIT", repository=name, commit=version)
                    findings_by_key[finding_key] = record
                group_finding_count += 1
        groups.append(
            {
                "label": label,
                "kind": group_kind,
                "package_count": group_pkg_count,
                "finding_count": group_finding_count,
            }
        )

    ordered_findings = [findings_by_key[key] for key in sorted(findings_by_key)]
    package_identities = sorted(
        [("PyPI", pkg_name, pkg_ver) for pkg_name, pkg_ver in pypi_packages]
        + [("GIT", repo, commit) for repo, commit in git_packages]
    )
    return {
        "groups": groups,
        "pypi_packages": pypi_packages,
        "git_packages": git_packages,
        "dependencies_scanned": len(pypi_packages) + len(git_packages),
        "findings": ordered_findings,
        "package_identities_sha256": _canonical_json_sha256(package_identities),
        "sanitized_projection_sha256": _canonical_json_sha256(projection),
    }


def _validate_report_lock_binding(
    report: Mapping[str, Any],
    *,
    require_current_binding: bool,
    require_root_lock: bool = False,
    expected_lock_sha256: str | None = None,
) -> None:
    """Validate top-level lock_sha256 against input_digests.lock_sha256 and expected root lock.

    When ``require_root_lock`` is True (current-format reports whose execution
    progressed past lockfile reading, including completed passed/failed scans),
    both ``lock_sha256`` and ``input_digests.lock_sha256`` are mandatory and must
    match. Preserves independent semantics of ``input_digests.scanner_lock_sha256``.
    """
    top_lock = report.get("lock_sha256")
    if top_lock is not None and not _is_hex64(top_lock):
        raise SecurityError("bundle_report_invalid")

    input_digests = report.get("input_digests")
    inner_lock: Any = None
    if input_digests is not None:
        if not isinstance(input_digests, Mapping):
            raise SecurityError("bundle_report_invalid")
        inner_lock = input_digests.get("lock_sha256")
        if inner_lock is not None and not _is_hex64(inner_lock):
            raise SecurityError("bundle_report_invalid")
        scanner_lock = input_digests.get("scanner_lock_sha256")
        if scanner_lock is not None and not _is_hex64(scanner_lock):
            raise SecurityError("bundle_report_invalid")
        if inner_lock is not None and top_lock != inner_lock:
            raise SecurityError("bundle_lock_digest_mismatch")
        if top_lock is not None and inner_lock is None and require_current_binding:
            raise SecurityError("bundle_lock_digest_mismatch")
    elif require_current_binding and top_lock is not None:
        raise SecurityError("bundle_lock_digest_mismatch")

    if require_root_lock and (
        not _is_hex64(top_lock) or not _is_hex64(inner_lock) or top_lock != inner_lock
    ):
        raise SecurityError("bundle_lock_digest_mismatch")

    if expected_lock_sha256 is not None:
        if top_lock != expected_lock_sha256:
            raise SecurityError("bundle_lock_digest_mismatch")
        if (
            input_digests is not None or require_current_binding
        ) and inner_lock != expected_lock_sha256:
            raise SecurityError("bundle_lock_digest_mismatch")


def _validate_report_status_and_exits(
    report: Mapping[str, Any],
    *,
    require_current_binding: bool,
    expected_lock_sha256: str | None = None,
) -> None:
    """Shared strict validation of report schema, gate, lock binding and native exits.

    Enforces exact ``int`` (non-bool, non-float) native exit codes consistent with
    integrity and scanner statuses across both ``write_scan_bundle`` and
    ``read_scan_bundle``.
    """
    if (
        not isinstance(report, Mapping)
        or type(report.get("schema_version")) is not int
        or report.get("schema_version") != 1
        or not isinstance(report.get("status"), str)
        or report["status"] not in {"passed", "failed", "error", "not_applicable"}
        or not isinstance(report.get("gate"), Mapping)
        or not isinstance(report.get("integrity"), Mapping)
        or not isinstance(report.get("scanner"), Mapping)
        or not isinstance(report.get("diagnostics"), list)
        or not isinstance(report.get("vulnerabilities"), list)
        or not isinstance(report.get("timings"), Mapping)
        or type(report.get("vulnerability_records")) is not int
        or type(report.get("omitted_findings")) is not int
    ):
        raise SecurityError("bundle_report_invalid")

    deps_scanned = report.get("dependencies_scanned")
    if deps_scanned is not None and (type(deps_scanned) is not int or deps_scanned < 0):
        raise SecurityError("bundle_report_invalid")

    gate_block = report["gate"]
    if not isinstance(gate_block.get("mode"), str):
        raise SecurityError("bundle_gate_inconsistent")
    expected_gate = derive_gate_decision(report["status"], gate_block["mode"])
    if dict(gate_block) != expected_gate or any(
        type(gate_block.get(k)) is not type(v) for k, v in expected_gate.items()
    ):
        raise SecurityError("bundle_gate_inconsistent")

    vuln_records = report["vulnerability_records"]
    vuln_shown = len(report["vulnerabilities"])
    if vuln_records < 0 or report["omitted_findings"] != max(
        0, vuln_records - vuln_shown
    ):
        raise SecurityError("bundle_report_invalid")

    integrity_block = report["integrity"]
    int_status = integrity_block.get("status")
    int_exit = integrity_block.get("exit_code")
    if (
        not isinstance(int_status, str)
        or int_status not in {"passed", "failed", "error", "not_applicable"}
        or (int_exit is not None and type(int_exit) is not int)
    ):
        raise SecurityError("bundle_report_inconsistent")
    if int_status == "passed":
        if type(int_exit) is not int or int_exit != 0:
            raise SecurityError("bundle_report_inconsistent")
    elif int_status == "failed":
        if type(int_exit) is not int or int_exit == 0:
            raise SecurityError("bundle_report_inconsistent")
    elif int_status == "not_applicable":
        if int_exit is not None:
            raise SecurityError("bundle_report_inconsistent")
    elif int_status == "error" and int_exit is not None and int_exit == 0:
        raise SecurityError("bundle_report_inconsistent")

    scanner_block = report["scanner"]
    scan_status = scanner_block.get("status")
    scan_exit = scanner_block.get("exit_code")
    native_out_status = scanner_block.get("native_output_status")
    raw_out_sha = scanner_block.get("raw_output_sha256")
    if (
        not isinstance(scan_status, str)
        or scan_status not in {"complete", "error", "not_applicable"}
        or (scan_exit is not None and type(scan_exit) is not int)
    ):
        raise SecurityError("bundle_report_inconsistent")
    if scan_status == "complete":
        if (
            type(scan_exit) is not int
            or scan_exit not in (0, 1)
            or native_out_status is not None
        ):
            raise SecurityError("bundle_report_inconsistent")
    elif scan_status == "not_applicable":
        if (
            scan_exit is not None
            or native_out_status is not None
            or raw_out_sha is not None
        ):
            raise SecurityError("bundle_report_inconsistent")
    elif scan_status == "error":
        if native_out_status is None:
            if raw_out_sha is not None:
                raise SecurityError("bundle_raw_digest_mismatch")
        elif native_out_status == "post_check_failed":
            if (
                report["status"] != "error"
                or type(scan_exit) is not int
                or scan_exit not in (0, 1)
                or not _is_hex64(raw_out_sha)
                or any(
                    scanner_block.get(k) is not None
                    for k in (
                        "groups",
                        "sanitized_projection_sha256",
                        "package_identities_sha256",
                        "sanitized_projection_rule_version",
                    )
                )
            ):
                raise SecurityError("bundle_report_inconsistent")
        else:
            raise SecurityError("bundle_report_inconsistent")

    status = report["status"]
    if status == "passed":
        no_deps = (
            report.get("dependencies_scanned") == 0
            and "no_third_party_dependencies" in report["diagnostics"]
        )
        if int_status != "passed" or vuln_records != 0:
            raise SecurityError("bundle_report_inconsistent")
        if no_deps:
            if scan_status != "not_applicable" or scan_exit is not None:
                raise SecurityError("bundle_report_inconsistent")
        elif scan_status != "complete" or type(scan_exit) is not int or scan_exit != 0:
            raise SecurityError("bundle_report_inconsistent")
    elif status == "failed":
        if (
            int_status != "passed"
            or scan_status != "complete"
            or type(scan_exit) is not int
            or scan_exit != 1
            or vuln_records <= 0
        ):
            raise SecurityError("bundle_report_inconsistent")
    elif status == "not_applicable":
        mode = report["gate"].get("mode")
        if mode == "off":
            if (
                int_status != "not_applicable"
                or scan_status != "not_applicable"
                or vuln_records != 0
            ):
                raise SecurityError("bundle_report_inconsistent")
        elif mode in {"report", "enforce"} and (
            int_status != "passed"
            or scan_status != "not_applicable"
            or report.get("dependencies_scanned") != 0
            or "no_third_party_dependencies" not in report["diagnostics"]
            or vuln_records != 0
        ):
            raise SecurityError("bundle_report_inconsistent")
    elif status == "error" and not report["diagnostics"]:
        raise SecurityError("bundle_report_inconsistent")

    requires_root_lock = require_current_binding and (
        status in {"passed", "failed"}
        or int_status in {"passed", "failed"}
        or scan_status == "complete"
        or native_out_status == "post_check_failed"
        or report.get("phase")
        in {"integrity", "scanner_initialization", "vulnerability_query"}
    )
    _validate_report_lock_binding(
        report,
        require_current_binding=require_current_binding,
        require_root_lock=requires_root_lock,
        expected_lock_sha256=expected_lock_sha256,
    )


def _verify_report_projection_consistency(
    report: Mapping[str, Any],
    scanner_projection: Mapping[str, Any] | None,
    *,
    require_complete_binding: bool = True,
) -> tuple[Literal["sanitized_projection", "unavailable"], dict[str, Any] | None]:
    """Verify report and scanner projection belong to the same scan observation."""
    scanner_block = report.get("scanner")
    if not isinstance(scanner_block, Mapping):
        raise SecurityError("bundle_report_invalid")

    if scanner_block.get("status") == "complete":
        if not isinstance(scanner_projection, Mapping):
            raise SecurityError("bundle_projection_mismatch")
        analyzed = _analyze_sanitized_projection(scanner_projection)
        if analyzed["dependencies_scanned"] != report.get("dependencies_scanned"):
            raise SecurityError("bundle_projection_mismatch")
        findings = analyzed["findings"]
        vuln_records = report.get("vulnerability_records")
        shown_vulns = report.get("vulnerabilities")
        if (
            type(vuln_records) is not int
            or not isinstance(shown_vulns, list)
            or len(findings) != vuln_records
            or shown_vulns != findings[: len(shown_vulns)]
        ):
            raise SecurityError("bundle_projection_mismatch")
        if report.get("omitted_findings") != max(0, vuln_records - len(shown_vulns)):
            raise SecurityError("bundle_projection_mismatch")
        has_findings = bool(findings)
        scan_exit = scanner_block.get("exit_code")
        if type(scan_exit) is not int:
            raise SecurityError("bundle_report_inconsistent")
        if has_findings != (report.get("status") == "failed"):
            raise SecurityError("bundle_projection_mismatch")
        if (not has_findings) != (report.get("status") == "passed"):
            raise SecurityError("bundle_projection_mismatch")
        if has_findings != (scan_exit == 1):
            raise SecurityError("bundle_projection_mismatch")
        if (not has_findings) != (scan_exit == 0):
            raise SecurityError("bundle_projection_mismatch")
        recorded_groups = scanner_block.get("groups")
        if recorded_groups is None:
            if require_complete_binding:
                raise SecurityError("bundle_projection_binding_missing")
        elif recorded_groups != analyzed["groups"]:
            raise SecurityError("bundle_projection_mismatch")
        report_git_sources = report.get("git_sources", [])
        if not isinstance(report_git_sources, list):
            raise SecurityError("bundle_report_invalid")
        expected_git_set: set[tuple[str, str]] = set()
        for item in report_git_sources:
            if (
                not isinstance(item, Mapping)
                or not isinstance(item.get("repository"), str)
                or not isinstance(item.get("commit"), str)
            ):
                raise SecurityError("bundle_report_invalid")
            expected_git_set.add((item["repository"], item["commit"]))
        if expected_git_set != analyzed["git_packages"]:
            raise SecurityError("bundle_projection_mismatch")
        recorded_raw_sha = scanner_block.get("raw_output_sha256")
        if recorded_raw_sha is None:
            if require_complete_binding:
                raise SecurityError("bundle_projection_binding_missing")
        elif not _is_hex64(recorded_raw_sha):
            raise SecurityError("bundle_report_invalid")
        recorded_pkg_sha = scanner_block.get("package_identities_sha256")
        if recorded_pkg_sha is None:
            if require_complete_binding:
                raise SecurityError("bundle_projection_binding_missing")
        elif (
            not _is_hex64(recorded_pkg_sha)
            or recorded_pkg_sha != analyzed["package_identities_sha256"]
        ):
            raise SecurityError("bundle_projection_mismatch")
        recorded_proj_sha = scanner_block.get("sanitized_projection_sha256")
        if recorded_proj_sha is None:
            if require_complete_binding:
                raise SecurityError("bundle_projection_binding_missing")
        elif (
            not _is_hex64(recorded_proj_sha)
            or recorded_proj_sha != analyzed["sanitized_projection_sha256"]
        ):
            raise SecurityError("bundle_projection_mismatch")
        recorded_rule_ver = scanner_block.get("sanitized_projection_rule_version")
        if recorded_rule_ver is None:
            if require_complete_binding:
                raise SecurityError("bundle_projection_binding_missing")
        elif (
            type(recorded_rule_ver) is not int
            or recorded_rule_ver != PROJECTION_RULE_VERSION
        ):
            raise SecurityError("bundle_projection_rule_unsupported")
        return "sanitized_projection", analyzed

    if scanner_projection is None:
        return "unavailable", None
    if not isinstance(scanner_projection, Mapping):
        raise SecurityError("bundle_scanner_projection_invalid")
    if scanner_projection.get("available") is False:
        if scanner_projection.get("native_output_status") != scanner_block.get(
            "native_output_status"
        ):
            raise SecurityError("bundle_projection_mismatch")
        return "unavailable", None
    raise SecurityError("bundle_projection_mismatch")


def write_scan_bundle(
    output: Path | str,
    report: Mapping[str, Any],
    raw_result: Mapping[str, Any] | None = None,
    *,
    observation: ScannerObservation | None = None,
    invocation_id: str | None = None,
    write_manifest: bool | None = None,
    bundle_format: BundleFormat = "current",
) -> ScanBundleReceipt:
    """Write invocation-bound OSV scan bundle members with exact SHA-256 manifest.

    Derives ``scanner.json`` from ``observation`` when provided and verifies
    report-to-projection consistency before committing any bundle member.
    Current format requires complete group, package-identity, projection,
    root-lock and raw-output digest bindings for completed scans and defaults to
    writing ``bundle-manifest.json``. Explicit ``legacy_v1`` defaults to the
    4-file historical format (``write_manifest=False``) and rejects
    ``write_manifest=True`` before writing to disk.
    """
    if bundle_format not in _BUNDLE_FORMATS or (
        write_manifest is not None and type(write_manifest) is not bool
    ):
        raise SecurityError("bundle_format_invalid")
    effective_write_manifest = (
        (bundle_format == "current") if write_manifest is None else write_manifest
    )
    if bundle_format == "legacy_v1" and effective_write_manifest:
        raise SecurityError("bundle_format_invalid")
    require_binding = bundle_format == "current"
    _validate_report_status_and_exits(report, require_current_binding=require_binding)
    if observation is not None:
        if raw_result is not None and raw_result != observation.sanitized_projection:
            raise SecurityError("bundle_projection_mismatch")
        effective_projection: Mapping[str, Any] | None = (
            observation.sanitized_projection
        )
        scanner_block = report.get("scanner")
        if (
            not isinstance(scanner_block, Mapping)
            or scanner_block.get("status") != "complete"
            or scanner_block.get("raw_output_sha256") != observation.raw_sha256
            or type(scanner_block.get("exit_code")) is not int
            or scanner_block.get("exit_code") != observation.native_exit_code
            or report.get("status") != observation.status
            or type(report.get("dependencies_scanned")) is not int
            or report.get("dependencies_scanned") != observation.dependencies_scanned
            or type(report.get("vulnerability_records")) is not int
            or report.get("vulnerability_records") != observation.vulnerability_records
            or report.get("vulnerabilities") != list(observation.vulnerabilities)
        ):
            raise SecurityError("bundle_projection_mismatch")
    else:
        effective_projection = raw_result

    scanner_projection_kind, analyzed = _verify_report_projection_consistency(
        report, effective_projection, require_complete_binding=require_binding
    )
    if (
        scanner_projection_kind == "sanitized_projection"
        and effective_projection is not None
    ):
        scanner_payload: Mapping[str, Any] = effective_projection
    else:
        unavailable_payload: dict[str, Any] = {
            "available": False,
            "projection_kind": "unavailable",
            "reason": list(report["diagnostics"]),
        }
        native_out_status = (
            report["scanner"].get("native_output_status")
            if isinstance(report.get("scanner"), Mapping)
            else None
        )
        if isinstance(native_out_status, str):
            unavailable_payload["native_output_status"] = native_out_status
        scanner_payload = unavailable_payload

    output_dir = Path(output)
    output_dir.mkdir(parents=True, exist_ok=True)
    effective_invocation_id = invocation_id or f"osv-{uuid4().hex}"
    files = {
        "report.json": json.dumps(report, indent=2),
        "summary.md": summary(report),
        "diagnostics.json": json.dumps(
            {
                "categories": report["diagnostics"],
                "integrity": report["integrity"],
                "scanner": report["scanner"],
                "timings": report["timings"],
            },
            indent=2,
        ),
        "scanner.json": json.dumps(scanner_payload, indent=2),
    }
    members: dict[str, dict[str, Any]] = {}
    for name, content in files.items():
        raw = (content + "\n").replace("\n", os.linesep).encode("utf-8")
        commit_bytes(output_dir / name, raw)
        members[name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
        }

    raw_scanner_sha = (
        report["scanner"].get("raw_output_sha256")
        if isinstance(report.get("scanner"), Mapping)
        else None
    )
    manifest_path: Path | None = None
    if effective_write_manifest:
        manifest_doc = {
            "schema_version": BUNDLE_MANIFEST_SCHEMA_VERSION,
            "kind": BUNDLE_MANIFEST_KIND,
            "invocation_id": effective_invocation_id,
            "delivery_status": "complete",
            "scanner_projection_kind": scanner_projection_kind,
            "scanner_projection_sha256": _canonical_json_sha256(scanner_payload),
            "package_identities_sha256": (
                analyzed["package_identities_sha256"] if analyzed is not None else None
            ),
            "projection_rule_version": PROJECTION_RULE_VERSION,
            "raw_scanner_sha256": raw_scanner_sha,
            "members": members,
        }
        manifest_raw = (
            (json.dumps(manifest_doc, indent=2) + "\n")
            .replace("\n", os.linesep)
            .encode("utf-8")
        )
        manifest_path = output_dir / "bundle-manifest.json"
        commit_bytes(manifest_path, manifest_raw)

    return ScanBundleReceipt(
        output_dir=output_dir,
        invocation_id=effective_invocation_id,
        delivery_status="complete",
        manifest_path=manifest_path,
        members=members,
        scanner_projection_kind=scanner_projection_kind,
        raw_scanner_sha256=raw_scanner_sha
        if isinstance(raw_scanner_sha, str)
        else None,
    )


def write_bundle(
    output: Path | str,
    report: Mapping[str, Any],
    raw_result: Mapping[str, Any] | None,
) -> None:
    """Backward-compatible 4-file OSV scan bundle writer."""
    write_scan_bundle(
        output, report, raw_result, write_manifest=False, bundle_format="legacy_v1"
    )


def _read_bundle_member(path: Path, category: str) -> tuple[bytes, str]:
    if not path.is_file():
        raise SecurityError(category)
    observed = observe_bytes(
        path, ReadContract(max_bytes=MAX_BUNDLE_FILE_BYTES, follow_symlinks=False)
    )
    if observed.status == "oversized":
        raise SecurityError("bundle_member_too_large")
    if observed.status != "observed" or not observed.sha256:
        raise SecurityError(category)
    return observed.require_bytes(), observed.sha256


def read_scan_bundle(
    directory: Path | str,
    *,
    expected_lock_sha256: str | None = None,
    raw_native_bytes: bytes | None = None,
    source_inputs: Mapping[str, str] | None = None,
    expected_pypi: set[tuple[str, str]] | frozenset[tuple[str, str]] | None = None,
    git_sources: Sequence[Mapping[str, str]] = (),
    require_manifest: bool = False,
    bundle_format: BundleFormat = "current",
) -> VerifiedScanBundle:
    """Independently read and verify a delivered OSV scan bundle without rescanning.

    Never re-parses sanitized ``scanner.json`` path labels as authentic native
    source paths. Native coverage re-verification runs only when caller supplies
    authentic unmodified ``raw_native_bytes`` together with ``source_inputs``.
    """
    if (
        bundle_format not in _BUNDLE_FORMATS
        or type(require_manifest) is not bool
        or (bundle_format == "legacy_v1" and require_manifest)
    ):
        raise SecurityError("bundle_format_invalid")
    base = Path(directory)
    if not base.is_dir():
        raise SecurityError("bundle_directory_missing")

    member_bytes: dict[str, bytes] = {}
    member_digests: dict[str, str] = {}
    for name in sorted(_REQUIRED_BUNDLE_MEMBERS):
        raw, sha = _read_bundle_member(base / name, "bundle_member_missing")
        member_bytes[name] = raw
        member_digests[name] = sha

    manifest_doc: dict[str, Any] | None = None
    manifest_file = base / "bundle-manifest.json"
    if manifest_file.is_file():
        manifest_raw, _ = _read_bundle_member(manifest_file, "bundle_manifest_invalid")
        parsed_manifest = _strict_json(manifest_raw, "bundle_manifest_invalid")
        if (
            not isinstance(parsed_manifest, dict)
            or parsed_manifest.get("kind") != BUNDLE_MANIFEST_KIND
            or type(parsed_manifest.get("schema_version")) is not int
            or parsed_manifest.get("schema_version") != BUNDLE_MANIFEST_SCHEMA_VERSION
            or parsed_manifest.get("delivery_status") != "complete"
            or not isinstance(parsed_manifest.get("invocation_id"), str)
            or not parsed_manifest["invocation_id"].strip()
            or not isinstance(parsed_manifest.get("members"), dict)
            or set(parsed_manifest["members"]) != _REQUIRED_BUNDLE_MEMBERS
        ):
            raise SecurityError("bundle_manifest_invalid")
        manifest_rule_ver = parsed_manifest.get("projection_rule_version")
        if (
            type(manifest_rule_ver) is not int
            or manifest_rule_ver != PROJECTION_RULE_VERSION
        ):
            raise SecurityError("bundle_projection_rule_unsupported")
        for member_name in sorted(_REQUIRED_BUNDLE_MEMBERS):
            meta = parsed_manifest["members"][member_name]
            if (
                not isinstance(meta, dict)
                or meta.get("sha256") != member_digests[member_name]
                or type(meta.get("size")) is not int
                or meta["size"] != len(member_bytes[member_name])
            ):
                raise SecurityError("bundle_member_digest_mismatch")
        manifest_doc = parsed_manifest
    elif require_manifest:
        raise SecurityError("bundle_manifest_missing")

    report = _strict_json(member_bytes["report.json"], "bundle_report_invalid")
    diagnostics = _strict_json(
        member_bytes["diagnostics.json"], "bundle_diagnostics_invalid"
    )
    scanner_projection = _strict_json(
        member_bytes["scanner.json"], "bundle_scanner_projection_invalid"
    )
    try:
        summary_text = member_bytes["summary.md"].decode("utf-8")
    except UnicodeError:
        raise SecurityError("bundle_summary_invalid") from None
    if not summary_text.strip():
        raise SecurityError("bundle_summary_invalid")

    require_complete_binding = (
        bundle_format == "current" or require_manifest or manifest_doc is not None
    )
    _validate_report_status_and_exits(
        report,
        require_current_binding=require_complete_binding,
        expected_lock_sha256=expected_lock_sha256,
    )

    if (
        not isinstance(diagnostics, dict)
        or diagnostics.get("categories") != report["diagnostics"]
        or diagnostics.get("integrity") != report["integrity"]
        or diagnostics.get("scanner") != report["scanner"]
        or diagnostics.get("timings") != report["timings"]
    ):
        raise SecurityError("bundle_invocation_mismatch")

    vuln_records = report["vulnerability_records"]
    vuln_shown = len(report["vulnerabilities"])
    scanner_block = report["scanner"]

    projection_kind, analyzed = _verify_report_projection_consistency(
        report,
        scanner_projection,
        require_complete_binding=require_complete_binding,
    )

    if manifest_doc is not None:
        if manifest_doc.get("scanner_projection_kind") != projection_kind:
            raise SecurityError("bundle_manifest_invalid")
        actual_proj_sha = _canonical_json_sha256(scanner_projection)
        manifest_proj_sha = manifest_doc.get("scanner_projection_sha256")
        if not _is_hex64(manifest_proj_sha) or manifest_proj_sha != actual_proj_sha:
            raise SecurityError("bundle_projection_mismatch")
        if scanner_block.get("status") == "complete":
            assert analyzed is not None
            manifest_raw_sha = manifest_doc.get("raw_scanner_sha256")
            if not _is_hex64(manifest_raw_sha) or manifest_raw_sha != scanner_block.get(
                "raw_output_sha256"
            ):
                raise SecurityError("bundle_raw_digest_mismatch")
            if manifest_proj_sha != scanner_block.get("sanitized_projection_sha256"):
                raise SecurityError("bundle_projection_mismatch")
            manifest_pkg_sha = manifest_doc.get("package_identities_sha256")
            if manifest_pkg_sha is not None and (
                not _is_hex64(manifest_pkg_sha)
                or manifest_pkg_sha != analyzed["package_identities_sha256"]
                or manifest_pkg_sha != scanner_block.get("package_identities_sha256")
            ):
                raise SecurityError("bundle_projection_mismatch")
            if manifest_doc["projection_rule_version"] != scanner_block.get(
                "sanitized_projection_rule_version"
            ):
                raise SecurityError("bundle_projection_rule_unsupported")
        else:
            recorded_raw_sha = scanner_block.get("raw_output_sha256")
            manifest_raw_sha = manifest_doc.get("raw_scanner_sha256")
            if recorded_raw_sha is None:
                if manifest_raw_sha is not None:
                    raise SecurityError("bundle_raw_digest_mismatch")
            else:
                # A non-complete scan may preserve raw_output_sha256 ONLY when
                # native scanner output was obtained (exit 0/1) before a late
                # post-scan failure invalidated the scan verdict.
                if (
                    report["status"] != "error"
                    or scanner_block.get("status") != "error"
                    or scanner_block.get("native_output_status") != "post_check_failed"
                    or type(scanner_block.get("exit_code")) is not int
                    or scanner_block["exit_code"] not in (0, 1)
                    or not _is_hex64(recorded_raw_sha)
                    or manifest_raw_sha != recorded_raw_sha
                ):
                    raise SecurityError("bundle_raw_digest_mismatch")
            if manifest_doc.get("package_identities_sha256") is not None:
                raise SecurityError("bundle_projection_mismatch")

    raw_obs: ScannerObservation | None = None
    raw_verified = False
    limitations: list[str] = []
    if raw_native_bytes is not None:
        if source_inputs is None:
            raise SecurityError("bundle_raw_source_inputs_required")
        actual_raw_sha = hashlib.sha256(raw_native_bytes).hexdigest()
        recorded_raw_sha = scanner_block.get("raw_output_sha256")
        manifest_raw_sha = (
            manifest_doc.get("raw_scanner_sha256") if manifest_doc is not None else None
        )
        if not isinstance(recorded_raw_sha, str) or recorded_raw_sha != actual_raw_sha:
            raise SecurityError("bundle_raw_digest_mismatch")
        if manifest_raw_sha is not None and manifest_raw_sha != actual_raw_sha:
            raise SecurityError("bundle_raw_digest_mismatch")
        exit_code = scanner_block.get("exit_code")
        if type(exit_code) is not int:
            raise SecurityError("bundle_report_inconsistent")
        raw_obs = parse_scanner_observation(
            raw_native_bytes,
            expected_pypi or frozenset(),
            exit_code,
            max_findings=vuln_shown if vuln_shown > 0 else 100,
            git_sources=git_sources,
            source_inputs=source_inputs,
        )
        if projection_kind == "unavailable":
            if scanner_block.get("native_output_status") != "post_check_failed":
                raise SecurityError("bundle_raw_projection_mismatch")
            if (
                raw_obs.dependencies_scanned != report.get("dependencies_scanned")
                or raw_obs.vulnerability_records != vuln_records
                or raw_obs.omitted_findings != report["omitted_findings"]
                or list(raw_obs.vulnerabilities) != report["vulnerabilities"]
            ):
                raise SecurityError("bundle_raw_projection_mismatch")
            raw_verified = True
            limitations.append("post_check_failed")
        else:
            if (
                raw_obs.status != report["status"]
                or raw_obs.dependencies_scanned != report.get("dependencies_scanned")
                or raw_obs.vulnerability_records != vuln_records
                or raw_obs.omitted_findings != report["omitted_findings"]
                or list(raw_obs.vulnerabilities) != report["vulnerabilities"]
                or raw_obs.sanitized_projection != scanner_projection
                or raw_obs.sanitized_projection_sha256
                != _canonical_json_sha256(scanner_projection)
                or (
                    scanner_block.get("groups") is not None
                    and list(raw_obs.groups) != scanner_block.get("groups")
                )
            ):
                raise SecurityError("bundle_raw_projection_mismatch")
            raw_verified = True
    elif projection_kind == "sanitized_projection":
        limitations.append("sanitized_projection_only")
    else:
        limitations.append("scanner_output_unavailable")
        if scanner_block.get("native_output_status") == "post_check_failed":
            limitations.append("post_check_failed")

    return VerifiedScanBundle(
        directory=base,
        report=report,
        diagnostics=diagnostics,
        scanner_projection=scanner_projection,
        summary_text=summary_text,
        manifest=manifest_doc,
        member_digests=member_digests,
        invocation_id=(
            str(manifest_doc["invocation_id"]) if manifest_doc is not None else None
        ),
        scanner_projection_kind=projection_kind,
        raw_native_verified=raw_verified,
        raw_observation=raw_obs,
        limitations=tuple(limitations),
    )
