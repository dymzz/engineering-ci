"""Bind one configuration model and its identity to the same file observation."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from typing import Any, Generic, TypeVar

from .._io import ByteObservation, ReadContract, observe_bytes
from .._paths import stat_source_file

Model = TypeVar("Model")
NormalizedT = TypeVar("NormalizedT", bound=Mapping[str, Any])
IdentityT = TypeVar("IdentityT", bound=Mapping[str, Any])


@dataclass(frozen=True, slots=True)
class DeclaredConfig:
    """The existing Plan input claims about a configuration."""

    path: str | None = None
    policy_scope: str | None = None
    sha256: str | None = None
    schema_version: int | None = None
    normalized: dict | None = None
    effective_config_ref: dict | None = None
    effective_check_config_ref: dict | None = None

    @classmethod
    def from_input(cls, value):
        if not isinstance(value, dict):
            return cls()
        return cls(
            value.get("path"),
            value.get("policy_scope"),
            value.get("sha256"),
            value.get("schema_version"),
            value.get("normalized"),
            value.get("effective_config_ref"),
            value.get("effective_check_config_ref"),
        )

    def matches_model(self, identity, *, include_scope: bool = True):
        fields = [
            ("schema_version", self.schema_version),
            ("normalized", self.normalized),
            ("effective_config_ref", self.effective_config_ref),
        ]
        if include_scope:
            fields.extend(
                (
                    ("policy_scope", self.policy_scope),
                    ("effective_check_config_ref", self.effective_check_config_ref),
                )
            )
        claims = {key: expected for key, expected in fields if expected is not None}
        observed = {key: identity.get(key) for key in claims}
        try:
            return json.dumps(claims, sort_keys=True, allow_nan=False) == json.dumps(
                observed, sort_keys=True, allow_nan=False
            )
        except (TypeError, ValueError):
            return False


@dataclass(frozen=True, slots=True)
class ConfigLocation:
    declared: Path
    requested: Path
    path: Path
    root: Path | None

    @classmethod
    def resolve(cls, path, *, root=None):
        declared = Path(path)
        base = Path(root).resolve() if root is not None else None
        requested = base / declared if base is not None else declared.absolute()
        return cls(declared, requested, requested.resolve(), base)

    @property
    def policy_scope(self) -> str:
        if self.root is None or self.path.is_relative_to(self.root):
            return "repo_target_tree"
        return "event_external"

    @property
    def stored_path(self) -> str:
        if self.root is not None and self.path.is_relative_to(self.root):
            return self.path.relative_to(self.root).as_posix()
        return str(self.path)

    def stat(self) -> stat_result:
        if self.root is not None and self.path.is_relative_to(self.root):
            return stat_source_file(self.root, self.path.relative_to(self.root))
        return self.path.lstat()


@dataclass(frozen=True, slots=True)
class ConfigCodec(Generic[Model, NormalizedT, IdentityT]):
    parse: Callable[[bytes], Model]
    normalize: Callable[[Model], NormalizedT]
    identify: Callable[[ConfigLocation, Model, NormalizedT, str], IdentityT]
    error: type[ValueError]
    max_bytes: int


@dataclass(frozen=True, slots=True)
class BoundConfig(Generic[Model, IdentityT]):
    location: ConfigLocation
    model: Model
    identity: IdentityT
    observation: ByteObservation

    def is_current(self) -> bool:
        """Recheck the locator and physical file state without rereading its bytes."""
        try:
            return self.location.requested.resolve() == self.location.path and (
                self.observation.matches_stat(self.location.stat())
            )
        except (OSError, RuntimeError):
            return False


def read_config_bytes(path, *, limit, error_type):
    """Read bounded TOML input without assigning it a Source or rule identity."""
    return _require_observation(
        observe_bytes(Path(path), ReadContract(max_bytes=limit)), error_type
    ).require_bytes()


def config_source_text(raw: bytes) -> str:
    """Compare Git and checkout config text while retaining each raw digest."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _require_observation(observed, error_type):
    if observed.status == "oversized":
        raise error_type("config_too_large")
    if observed.status == "changed":
        raise error_type("config_changed_during_read")
    if observed.status != "observed":
        raise error_type("config_missing")
    return observed


def bind_config(
    location: ConfigLocation,
    codec: ConfigCodec[Model, NormalizedT, IdentityT],
    *,
    expected: Model | None = None,
) -> BoundConfig[Model, IdentityT]:
    """Bind an already selected locator to its parsed model and identity."""
    observed = _require_observation(
        observe_bytes(
            location.path,
            ReadContract(max_bytes=codec.max_bytes, follow_symlinks=False),
            inspect=location.stat,
        ),
        codec.error,
    )
    model = codec.parse(observed.require_bytes())
    normalized = codec.normalize(model)
    if expected is not None and codec.normalize(expected) != normalized:
        raise codec.error("config_identity_file_mismatch")
    sha256 = observed.sha256
    if sha256 is None:
        raise codec.error("config_missing")
    identity = codec.identify(location, model, normalized, sha256)
    bound = BoundConfig(location, model, identity, observed)
    if not bound.is_current():
        raise codec.error("config_changed_during_read")
    return bound
