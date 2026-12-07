"""Restore declared configuration wire records without claiming live disk binding."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from ..identity import wire as identity_wire
from .binding import DeclaredConfig

Model = TypeVar("Model")

DEFAULT_MAX_DECLARED_CONFIG_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class RestoredConfig(Generic[Model]):
    """Persisted configuration model restored strictly from wire claims."""

    model: Model
    declared: DeclaredConfig
    verified_on_disk: bool = False
    raw_sha256: str | None = None
    schema_id: str | None = None


def declared_config_fields(
    document_kind: str,
    schema_version: int = 1,
    *,
    registry: identity_wire.SchemaRegistry | None = None,
) -> frozenset[str]:
    """Return authoritative ``normalized`` field keys from the versioned JSON Schema."""
    schema = (
        identity_wire.bundled_schema_document(document_kind, schema_version)
        if registry is None
        else registry.schema_for(document_kind, schema_version)
    )
    props = schema.get("properties")
    if not isinstance(props, dict):
        raise identity_wire.WireError("document_schema_invalid")
    normalized = props.get("normalized")
    if not isinstance(normalized, dict):
        raise identity_wire.WireError("document_schema_invalid")
    fields = normalized.get("properties")
    if not isinstance(fields, dict):
        raise identity_wire.WireError("document_schema_invalid")
    return frozenset(fields)


def restore_declared_config_record(
    identity: object,
    *,
    verify_ref: Callable[[dict, dict], None],
    build_model: Callable[[dict], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict], bool] | None = None,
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
    verify_ref(payload, normalized)
    try:
        model = build_model(normalized)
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
    verify_ref: Callable[[dict, dict], None],
    build_model: Callable[[dict], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict], bool] | None = None,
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
