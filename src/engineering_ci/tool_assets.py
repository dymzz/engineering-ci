"""Prepared ToolAsset and ToolAccess binding contract (IP12.C2 / ``TOOL.assets``).

Binds Runtime #27 / ECI-pinned tool asset identities and invocation access
references while keeping tool-installation cache, computation cache and T2
evidence lifecycles strictly separate.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from . import check_contract

TOOL_CACHE_SCOPES: frozenset[str] = frozenset(
    {
        "tool_install_cache",
        "uv_cache",
        "dagger_tooling_cache",
        "runtime_asset_cache",
    }
)
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ToolAssetError(ValueError):
    """Invalid ToolAsset, ToolAccess or cache-scope binding."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ToolAssetRef:
    """Verified identity of a concrete tool asset (Runtime #27 or ECI-pinned)."""

    tool_id: str
    tool_id_source: str
    version: str
    platform: str
    source: str
    artifact_sha256: str


@dataclass(frozen=True)
class ToolAccessRef:
    """Invocation access identity (ECI-local entry or Runtime #27 ToolAccess)."""

    access_id: str
    authority: str = "eci_local_entry"
    group_id: str | None = None
    tool_id: str | None = None


@dataclass(frozen=True)
class PreparedToolAsset:
    """Bound prepared tool asset separated from computation cache and T2 evidence."""

    asset: ToolAssetRef
    access: ToolAccessRef
    tool_identity: check_contract.ToolIdentity
    cache_scope: str
    executable_path: str | None = None
    executable_sha256: str | None = None
    admission_ref: str | None = None
    admission_verified: bool = False
    computation_cache_key: None = None
    t2_evidence_eligible: bool = False

    def to_tool_identity(self) -> check_contract.ToolIdentity:
        return self.tool_identity

    def to_tool_ref(self) -> dict[str, object]:
        return check_contract.tool_ref(
            self.access.access_id,
            tool_id=self.asset.tool_id,
            tool_id_source=self.asset.tool_id_source,
            version=self.asset.version,
            artifact_sha256=self.asset.artifact_sha256,
            authority=self.access.authority,
            executable=self.executable_path,
        )


def _require_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolAssetError(code)
    return value


def _coerce_asset_ref(value: ToolAssetRef | Mapping[str, object]) -> ToolAssetRef:
    if isinstance(value, ToolAssetRef):
        return value
    if isinstance(value, Mapping):
        try:
            return ToolAssetRef(
                tool_id=value["tool_id"],  # type: ignore[arg-type]
                tool_id_source=value["tool_id_source"],  # type: ignore[arg-type]
                version=value["version"],  # type: ignore[arg-type]
                platform=value["platform"],  # type: ignore[arg-type]
                source=value["source"],  # type: ignore[arg-type]
                artifact_sha256=value["artifact_sha256"],  # type: ignore[arg-type]
            )
        except KeyError:
            raise ToolAssetError("tool_asset_ref_incomplete") from None
    raise ToolAssetError("tool_asset_ref_invalid")


def _coerce_access_ref(value: ToolAccessRef | Mapping[str, object]) -> ToolAccessRef:
    if isinstance(value, ToolAccessRef):
        return value
    if isinstance(value, Mapping):
        if "access_id" not in value:
            raise ToolAssetError("tool_access_ref_incomplete")
        return ToolAccessRef(
            access_id=value["access_id"],  # type: ignore[arg-type]
            authority=value.get("authority", "eci_local_entry"),  # type: ignore[arg-type]
            group_id=value.get("group_id"),  # type: ignore[arg-type]
            tool_id=value.get("tool_id"),  # type: ignore[arg-type]
        )
    raise ToolAssetError("tool_access_ref_invalid")


def bind_prepared_asset(
    asset: ToolAssetRef | Mapping[str, object],
    access: ToolAccessRef | Mapping[str, object],
    *,
    cache_scope: str = "tool_install_cache",
    executable_path: str | None = None,
    executable_sha256: str | None = None,
    admission_ref: str | None = None,
) -> PreparedToolAsset:
    """Bind one verified prepared tool asset to an invocation access entry.

    Enforces separation between:
    - Check IDs vs ToolAsset ``tool_id`` / ``access_id``
    - ``eci_pinned_asset`` / ``eci_local_entry`` vs Runtime #27 ``runtime_tool_asset`` / ``runtime_tool_access``
    - Authoritative Runtime ``ToolAccess.tool_id`` == ``ToolAsset.tool_id`` correlation
    - Archive/package ``artifact_sha256`` vs extracted ``executable_sha256``
    - Tool-installation cache (``cache_scope``) vs computation cache and T2 evidence
    - Preparation vs independent #57 protected admission (``admission_verified`` stays ``False``)
    """
    asset_ref = _coerce_asset_ref(asset)
    access_ref = _coerce_access_ref(access)

    tool_id = _require_text(asset_ref.tool_id, "tool_id_invalid")
    if check_contract.CHECK_ID_PATTERN.fullmatch(tool_id) or "/" in tool_id:
        raise ToolAssetError("tool_id_cannot_be_check_id")
    tool_id_source = _require_text(
        asset_ref.tool_id_source, "tool_asset_source_invalid"
    )
    if tool_id_source not in check_contract.TOOL_ASSET_SOURCES:
        raise ToolAssetError("tool_asset_source_invalid")
    version = _require_text(asset_ref.version, "tool_version_invalid")
    platform = _require_text(asset_ref.platform, "tool_platform_invalid")
    source = _require_text(asset_ref.source, "tool_source_invalid")
    digest = _require_text(asset_ref.artifact_sha256, "tool_artifact_sha256_invalid")
    if not _HEX_SHA256.fullmatch(digest):
        raise ToolAssetError("tool_artifact_sha256_invalid")

    access_id = _require_text(access_ref.access_id, "tool_access_id_invalid")
    authority = _require_text(access_ref.authority, "tool_authority_invalid")
    if authority not in check_contract.TOOL_AUTHORITIES:
        raise ToolAssetError("tool_authority_invalid")
    group_id = (
        _require_text(access_ref.group_id, "tool_group_id_invalid")
        if access_ref.group_id is not None
        else None
    )
    access_tool_id = (
        _require_text(access_ref.tool_id, "tool_access_tool_id_invalid")
        if access_ref.tool_id is not None
        else None
    )
    if authority == "runtime_tool_access":
        if access_tool_id is None:
            raise ToolAssetError("runtime_access_tool_id_missing")
        if access_tool_id != tool_id:
            raise ToolAssetError("runtime_access_tool_id_mismatch")
    elif access_tool_id is not None and access_tool_id != tool_id:
        raise ToolAssetError("tool_access_tool_id_mismatch")

    if not isinstance(cache_scope, str) or cache_scope not in TOOL_CACHE_SCOPES:
        raise ToolAssetError("tool_cache_scope_invalid")

    resolved_exe = (
        _require_text(executable_path, "tool_executable_invalid")
        if executable_path is not None
        else None
    )
    resolved_exe_sha = None
    if executable_sha256 is not None:
        resolved_exe_sha = _require_text(
            executable_sha256, "tool_executable_sha256_invalid"
        )
        if not _HEX_SHA256.fullmatch(resolved_exe_sha):
            raise ToolAssetError("tool_executable_sha256_invalid")
    resolved_admission_ref = (
        _require_text(admission_ref, "tool_admission_ref_invalid")
        if admission_ref is not None
        else None
    )

    try:
        identity = check_contract.validate_tool_identity(
            check_contract.ToolIdentity(
                access_id=access_id,
                tool_id=tool_id,
                tool_id_source=tool_id_source,
                version=version,
                artifact_sha256=digest,
                authority=authority,
            )
        )
    except check_contract.CheckContractError as exc:
        raise ToolAssetError(exc.code) from exc

    normalized_asset = ToolAssetRef(
        tool_id=tool_id,
        tool_id_source=tool_id_source,
        version=version,
        platform=platform,
        source=source,
        artifact_sha256=digest,
    )
    normalized_access = ToolAccessRef(
        access_id=access_id,
        authority=authority,
        group_id=group_id,
        tool_id=access_tool_id,
    )
    return PreparedToolAsset(
        asset=normalized_asset,
        access=normalized_access,
        tool_identity=identity,
        cache_scope=cache_scope,
        executable_path=resolved_exe,
        executable_sha256=resolved_exe_sha,
        admission_ref=resolved_admission_ref,
        admission_verified=False,
        computation_cache_key=None,
        t2_evidence_eligible=False,
    )


def project_observed_tool_ref(
    access_id: str,
    *,
    pinned_asset: ToolAssetRef | Mapping[str, object] | None = None,
    observed_artifact_sha256: str | None = None,
    observed_version: str | None = None,
    executable: str | None = None,
    executable_sha256: str | None = None,
    runtime_asset: ToolAssetRef | Mapping[str, object] | None = None,
    runtime_access: ToolAccessRef | Mapping[str, object] | None = None,
    cache_scope: str = "tool_install_cache",
) -> tuple[dict[str, object], PreparedToolAsset | None]:
    """Project an observed tool invocation onto ``check_contract.tool_ref``.

    - When Runtime #27 ``runtime_asset`` / ``runtime_access`` records are provided,
      enforces strict ``ToolAccess.tool_id == ToolAsset.tool_id`` correlation and
      fail-closed mismatch rejection.
    - When an ECI ``pinned_asset`` is provided, binds the verified asset only when
      the observed archive digest (and observed version, if recorded) match the pin;
      otherwise preserves degraded unverified ``eci_local_entry`` semantics without
      claiming a verified ``tool_id``.
    """
    if runtime_asset is not None or runtime_access is not None:
        if runtime_asset is None or runtime_access is None:
            raise ToolAssetError("runtime_tool_binding_incomplete")
        bound = bind_prepared_asset(
            runtime_asset,
            runtime_access,
            cache_scope=cache_scope,
            executable_path=executable,
            executable_sha256=executable_sha256,
        )
        if bound.access.authority != "runtime_tool_access":
            raise ToolAssetError("runtime_access_authority_required")
        if (
            observed_artifact_sha256 is not None
            and observed_artifact_sha256 != bound.asset.artifact_sha256
        ):
            raise ToolAssetError("runtime_asset_digest_mismatch")
        if observed_version is not None and observed_version != bound.asset.version:
            raise ToolAssetError("runtime_asset_version_mismatch")
        return bound.to_tool_ref(), bound

    if pinned_asset is not None:
        pinned = _coerce_asset_ref(pinned_asset)
        version_ok = observed_version is None or observed_version == pinned.version
        if observed_artifact_sha256 == pinned.artifact_sha256 and version_ok:
            bound = bind_prepared_asset(
                pinned,
                ToolAccessRef(
                    access_id=access_id,
                    authority="eci_local_entry",
                    tool_id=pinned.tool_id,
                ),
                cache_scope=cache_scope,
                executable_path=executable,
                executable_sha256=executable_sha256,
            )
            return bound.to_tool_ref(), bound

    return (
        check_contract.tool_ref(
            access_id,
            executable=executable,
            version=observed_version,
            artifact_sha256=observed_artifact_sha256,
        ),
        None,
    )
