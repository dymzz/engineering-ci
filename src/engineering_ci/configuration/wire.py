"""Restore declared configuration wire records without claiming live disk binding."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from .binding import DeclaredConfig

Model = TypeVar("Model")


@dataclass(frozen=True, slots=True)
class RestoredConfig(Generic[Model]):
    """Persisted configuration model restored strictly from wire claims."""

    model: Model
    declared: DeclaredConfig
    verified_on_disk: bool = False


def restore_declared_config_record(
    identity: object,
    *,
    verify_ref: Callable[[dict, dict], None],
    build_model: Callable[[dict], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict], bool] | None = None,
) -> RestoredConfig[Model]:
    """Validate and restore a declared wire identity without reading disk.

    Live on-disk observation and TOCTOU verification belong exclusively to
    :func:`engineering_ci.configuration.binding.bind_config`.
    """
    if not isinstance(identity, dict):
        raise error_type(invalid_code)
    normalized = identity.get("normalized")
    if not isinstance(normalized, dict):
        raise error_type(invalid_code)
    verify_ref(identity, normalized)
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
        declared=DeclaredConfig.from_input(identity),
        verified_on_disk=False,
    )


def restore_declared_config(
    identity: object,
    *,
    verify_ref: Callable[[dict, dict], None],
    build_model: Callable[[dict], Model],
    error_type: type[ValueError],
    invalid_code: str = "config_identity_invalid",
    verify_roundtrip: Callable[[Model, dict], bool] | None = None,
) -> Model:
    """Restore a domain configuration model from its declared wire identity."""
    return restore_declared_config_record(
        identity,
        verify_ref=verify_ref,
        build_model=build_model,
        error_type=error_type,
        invalid_code=invalid_code,
        verify_roundtrip=verify_roundtrip,
    ).model
