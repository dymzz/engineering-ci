"""Validate config wire structures and restore declared configs without disk binding."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar, cast

from ..identity import wire as identity_wire
from .binding import DeclaredConfig

Model = TypeVar("Model")
WireT = TypeVar("WireT", bound=Mapping[str, Any])

DEFAULT_MAX_DECLARED_CONFIG_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class RestoredConfig(Generic[Model]):
    """Persisted configuration model restored strictly from wire claims."""

    model: Model
    declared: DeclaredConfig
    verified_on_disk: bool = False
    raw_sha256: str | None = None
    schema_id: str | None = None


def require_strict_int(
    value: object, *, error_type: type[ValueError], code: str
) -> int:
    """Enforce Python ``int`` (rejecting ``bool`` and ``float``) on domain integer fields."""
    if type(value) is not int:
        raise error_type(code)
    return value


def declared_config_fields(
    document_kind: str,
    schema_version: int = 1,
    *,
    registry: identity_wire.SchemaRegistry | None = None,
) -> frozenset[str]:
    """Return authoritative field keys from one versioned config or declared-config schema."""
    schema = (
        identity_wire.bundled_schema_document(document_kind, schema_version)
        if registry is None
        else registry.schema_for(document_kind, schema_version)
    )
    props = schema.get("properties")
    if not isinstance(props, dict):
        raise identity_wire.WireError("document_schema_invalid")
    if document_kind.startswith("config."):
        return frozenset(props)
    normalized = props.get("normalized")
    if not isinstance(normalized, dict):
        raise identity_wire.WireError("document_schema_invalid")
    if isinstance(normalized.get("$ref"), str) and document_kind.startswith(
        "declared_config."
    ):
        domain = document_kind.removeprefix("declared_config.")
        return declared_config_fields(
            f"config.{domain}", schema_version, registry=registry
        )
    fields = normalized.get("properties")
    if not isinstance(fields, dict):
        raise identity_wire.WireError("document_schema_invalid")
    return frozenset(fields)


def validate_config_values(
    raw: object,
    *,
    document_kind: str,
    schema_version: int = 1,
    error_type: type[ValueError],
    error_for_path: Callable[[tuple[str | int, ...]], str] | None = None,
    invalid_code: str = "config_invalid",
    unsupported_version_code: str = "config_schema_unsupported",
    registry: identity_wire.SchemaRegistry | None = None,
) -> dict[str, Any]:
    """Validate raw config values (e.g. decoded TOML) against one versioned JSON Schema."""
    if not isinstance(raw, dict):
        raise error_type(invalid_code)
    try:
        validated = identity_wire.validate_document(
            raw,
            document_kind,
            schema_version,
            registry=registry,
            require_envelope_kind=False,
            require_envelope_version=True,
        )
    except identity_wire.WireError as error:
        if error.code in {"wire_version_invalid", "document_version_unsupported"}:
            raise error_type(unsupported_version_code) from error
        if error_for_path is not None and error.path:
            raise error_type(error_for_path(error.path)) from error
        raise error_type(invalid_code) from error
    return validated.payload


def restore_declared_config_record(
    identity: object,
    *,
    verify_ref: Callable[[dict[str, Any], dict[str, Any]], None],
    build_model: Callable[[WireT], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict[str, Any]], bool] | None = None,
    document_kind: str = "declared_config",
    schema_version: int = 1,
    max_bytes: int = DEFAULT_MAX_DECLARED_CONFIG_BYTES,
    registry: identity_wire.SchemaRegistry | None = None,
) -> RestoredConfig[Model]:
    """Validate and restore a declared wire identity without reading disk.

    Raw wire bytes are decoded through :func:`engineering_ci.identity.wire.decode_document`
    and embedded mappings through :func:`engineering_ci.identity.wire.validate_document`
    using the versioned Draft 2020-12 schema for ``document_kind``. Live on-disk
    observation and TOCTOU verification belong exclusively to
    :func:`engineering_ci.configuration.binding.bind_config`.
    """
    raw_sha256: str | None = None
    try:
        if isinstance(identity, bytes):
            decoded = identity_wire.decode_document(
                identity,
                document_kind,
                schema_version,
                max_bytes=max_bytes,
                registry=registry,
                require_envelope_kind=False,
                require_envelope_version=False,
            )
            payload = decoded.payload
            raw_sha256 = decoded.raw_sha256
            schema_id = decoded.schema_id
        elif isinstance(identity, dict):
            validated = identity_wire.validate_document(
                identity,
                document_kind,
                schema_version,
                registry=registry,
                require_envelope_kind=False,
                require_envelope_version=False,
            )
            payload = validated.payload
            schema_id = validated.schema_id
        else:
            raise error_type(invalid_code)
    except identity_wire.WireError as error:
        raise error_type(invalid_code) from error

    normalized = payload.get("normalized")
    if not isinstance(normalized, dict):
        raise error_type(invalid_code)
    try:
        norm_version = identity_wire.parse_version(
            normalized.get("schema_version"), "schema"
        )
    except identity_wire.WireError as error:
        raise error_type(invalid_code) from error
    if norm_version != schema_version:
        raise error_type(invalid_code)
    for ref_key in ("effective_config_ref", "effective_check_config_ref"):
        ref = payload.get(ref_key)
        if ref is None:
            continue
        if not isinstance(ref, dict):
            raise error_type(invalid_code)
        try:
            ref_version = identity_wire.parse_version(ref.get("version"), "evidence")
        except identity_wire.WireError as error:
            raise error_type(invalid_code) from error
        if type(ref_version) is int and ref_version < 1:
            raise error_type(invalid_code)
    verify_ref(payload, normalized)
    try:
        model = build_model(cast(WireT, normalized))
    except error_type:
        raise
    except (TypeError, ValueError) as error:
        raise error_type(invalid_code) from error
    if verify_roundtrip is not None and not verify_roundtrip(model, normalized):
        raise error_type(invalid_code)
    return RestoredConfig(
        model=model,
        declared=DeclaredConfig.from_input(payload),
        verified_on_disk=False,
        raw_sha256=raw_sha256,
        schema_id=schema_id,
    )


def restore_declared_config(
    identity: object,
    *,
    verify_ref: Callable[[dict[str, Any], dict[str, Any]], None],
    build_model: Callable[[WireT], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict[str, Any]], bool] | None = None,
    document_kind: str = "declared_config",
    schema_version: int = 1,
    max_bytes: int = DEFAULT_MAX_DECLARED_CONFIG_BYTES,
    registry: identity_wire.SchemaRegistry | None = None,
) -> Model:
    """Restore a domain configuration model from its declared wire identity."""
    return restore_declared_config_record(
        identity,
        verify_ref=verify_ref,
        build_model=build_model,
        error_type=error_type,
        invalid_code=invalid_code,
        verify_roundtrip=verify_roundtrip,
        document_kind=document_kind,
        schema_version=schema_version,
        max_bytes=max_bytes,
        registry=registry,
    ).model
