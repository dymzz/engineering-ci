"""Decode exact observed bytes and validate versioned wire contracts."""

from __future__ import annotations

import functools
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from importlib import resources
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar
from urllib.parse import urlsplit

from .digest import document_digest

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from referencing import Resource

PayloadT = TypeVar("PayloadT", bound=Mapping[str, Any])

_REFERENCE_FIELDS = frozenset({"name", "version", "path", "sha256"})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_ALLOWED_LOCAL_SCHEMES = frozenset({"urn", "eci-schema"})

_BUNDLED_RESOURCES: tuple[str, ...] = ("common.v1.schema.json",)
_BUNDLED_SCHEMAS: dict[tuple[str, int], str] = {
    ("config.hygiene", 1): "config.hygiene.v1.schema.json",
    ("config.sources", 1): "config.sources.v1.schema.json",
    ("config.selection", 1): "config.selection.v1.schema.json",
    ("declared_config", 1): "declared_config.v1.schema.json",
    ("declared_config.hygiene", 1): "declared_config.hygiene.v1.schema.json",
    ("declared_config.sources", 1): "declared_config.sources.v1.schema.json",
    ("declared_config.selection", 1): "declared_config.selection.v1.schema.json",
}


@functools.lru_cache(maxsize=1)
def _schema_runtime():
    """Load standard jsonschema + referencing lazily so bare-venv CLI stays stdlib-only."""
    from jsonschema import Draft202012Validator
    from jsonschema import exceptions as jsonschema_exceptions
    from referencing import Registry
    from referencing import exceptions as referencing_exceptions
    from referencing.jsonschema import DRAFT202012

    return (
        Draft202012Validator,
        jsonschema_exceptions,
        Registry,
        referencing_exceptions,
        DRAFT202012,
    )


class WireError(ValueError):
    def __init__(self, code: str, *, path: tuple[str | int, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.path = path


class EvidenceReferenceKind(Enum):
    """Existing reference grammars used by the version-one readers."""

    BARE = "bare"
    BOUNDED = "bounded"
    BOUNDED_OR_PREFIXED = "bounded_or_prefixed"
    NORMALIZED = "normalized"


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    name: str
    version: int | str
    sha256: str
    path: str | None

    def as_dict(self) -> dict[str, int | str]:
        value = {"name": self.name, "version": self.version, "sha256": self.sha256}
        if self.path is not None:
            value["path"] = self.path
        return value


@dataclass(frozen=True, slots=True)
class ValidatedDocument(Generic[PayloadT]):
    payload: PayloadT
    document_kind: str
    schema_version: int
    schema_id: str


@dataclass(frozen=True, slots=True)
class DecodedDocument(Generic[PayloadT]):
    payload: PayloadT
    raw_sha256: str
    document_kind: str | None = None
    schema_version: int | None = None
    schema_id: str | None = None


def parse_version(
    value: object, domain: Literal["schema", "definition", "evidence"]
) -> int | str:
    """Keep positive schema/definition versions distinct from legacy references."""
    if domain in {"schema", "definition"}:
        if type(value) is int and value >= 1:
            return value
    elif domain == "evidence":
        if type(value) is int or (isinstance(value, str) and value):
            return value
    else:
        raise WireError("wire_version_domain_invalid")
    raise WireError("wire_version_invalid")


def _enforce_strict_schema_versions(
    node: object, path: tuple[str | int, ...] = ()
) -> None:
    """Enforce strict Python ``int`` on every ``schema_version`` wire field.

    Standard JSON Schema Draft 2020-12 treats mathematical integers such as
    ``1.0`` as ``integer``; strict Python version checking is an explicit wire
    invariant enforced via :func:`parse_version` independently of ``$ref``
    resource boundaries.
    """
    if isinstance(node, Mapping):
        if "schema_version" in node and node["schema_version"] is not None:
            try:
                parse_version(node["schema_version"], "schema")
            except WireError as error:
                raise WireError(error.code, path=(*path, "schema_version")) from error
        for key, value in node.items():
            if isinstance(key, str):
                _enforce_strict_schema_versions(value, (*path, key))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _enforce_strict_schema_versions(item, (*path, index))


def _reference_text(value: object, kind: EvidenceReferenceKind) -> str:
    if not isinstance(value, str) or not value:
        raise WireError("evidence_ref_invalid")
    if kind is EvidenceReferenceKind.NORMALIZED and not value.strip():
        raise WireError("evidence_ref_invalid")
    if kind in {
        EvidenceReferenceKind.BOUNDED,
        EvidenceReferenceKind.BOUNDED_OR_PREFIXED,
    } and (len(value) > 512 or any(char in value for char in "\0\r\n")):
        raise WireError("evidence_ref_invalid")
    return value


def parse_evidence_ref(
    value: object,
    reference_kind: EvidenceReferenceKind,
    legacy_version: int = 1,
) -> EvidenceRef:
    """Parse a reference without treating its path as an authority."""
    if parse_version(legacy_version, "schema") != 1:
        raise WireError("evidence_ref_version_unsupported")
    if not isinstance(reference_kind, EvidenceReferenceKind):
        raise WireError("evidence_ref_kind_invalid")
    if not isinstance(value, dict) or value.keys() - _REFERENCE_FIELDS:
        raise WireError("evidence_ref_invalid")
    name = _reference_text(value.get("name"), reference_kind)
    version = parse_version(value.get("version"), "evidence")
    digest = value.get("sha256")
    if not isinstance(digest, str):
        raise WireError("evidence_ref_invalid")
    if reference_kind is EvidenceReferenceKind.NORMALIZED:
        version = _reference_text(version, reference_kind)
        digest = digest.lower()
    hex_digest = (
        digest.removeprefix("sha256:")
        if reference_kind is EvidenceReferenceKind.BOUNDED_OR_PREFIXED
        else digest
    )
    if not _SHA256_HEX.fullmatch(hex_digest):
        raise WireError("evidence_ref_invalid")
    path = value.get("path")
    if path is not None:
        path = _reference_text(path, reference_kind)
    return EvidenceRef(name, version, digest, path)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise WireError("document_duplicate_key")
        value[key] = item
    return value


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise WireError("document_nonfinite_number")
    return value


def _refuse_external_ref(uri: str) -> Resource[object]:
    del uri
    raise WireError("document_schema_ref_disallowed")


def _require_local_id(uri: object) -> str:
    if not isinstance(uri, str) or not uri or "#" in uri:
        raise WireError("document_schema_ref_disallowed")
    parsed = urlsplit(uri)
    if parsed.scheme not in _ALLOWED_LOCAL_SCHEMES or not parsed.path:
        raise WireError("document_schema_ref_disallowed")
    if parsed.netloc:
        raise WireError("document_schema_ref_disallowed")
    return uri


def _resolve_sibling_uri(base_id: str, sibling: str) -> str | None:
    parsed = urlsplit(base_id)
    if parsed.scheme != "eci-schema" or not parsed.path.startswith("/"):
        return None
    directory = parsed.path.rsplit("/", 1)[0]
    return f"{parsed.scheme}://{parsed.netloc}{directory}/{sibling}"


def _normalize_local_refs(
    node: object, base_id: str, local_ids: frozenset[str]
) -> None:
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref:
                raise WireError("document_schema_ref_disallowed")
            if not ref.startswith("#"):
                base_ref, sep, fragment = ref.partition("#")
                parsed = urlsplit(base_ref)
                if parsed.scheme:
                    if (
                        parsed.scheme not in _ALLOWED_LOCAL_SCHEMES
                        or base_ref not in local_ids
                    ):
                        raise WireError("document_schema_ref_disallowed")
                else:
                    # Only single-segment sibling filenames resolving to a registered local resource are allowed.
                    if "/" in base_ref or "\\" in base_ref or ".." in base_ref:
                        raise WireError("document_schema_ref_disallowed")
                    resolved = _resolve_sibling_uri(base_id, base_ref)
                    if resolved is None or resolved not in local_ids:
                        raise WireError("document_schema_ref_disallowed")
                    node["$ref"] = f"{resolved}{sep}{fragment}"
        for value in node.values():
            _normalize_local_refs(value, base_id, local_ids)
    elif isinstance(node, list):
        for item in node:
            _normalize_local_refs(item, base_id, local_ids)


def _clone_schema(schema: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(schema, Mapping):
        raise WireError("document_schema_invalid")
    try:
        cloned = json.loads(json.dumps(dict(schema), allow_nan=False))
    except (TypeError, ValueError) as error:
        raise WireError("document_schema_invalid") from error
    if not isinstance(cloned, dict):
        raise WireError("document_schema_invalid")
    return cloned


class SchemaRegistry:
    """Versioned Draft 2020-12 schema registry with controlled local $ref resolution."""

    def __init__(
        self,
        *,
        resources_by_uri: Mapping[str, Mapping[str, object]] | None = None,
        schemas: Mapping[tuple[str, int], Mapping[str, object]] | None = None,
    ) -> None:
        (
            draft_validator,
            jsonschema_exceptions,
            registry_cls,
            _referencing_exceptions,
            draft202012,
        ) = _schema_runtime()
        raw_resources: dict[str, dict[str, object]] = {}
        for uri, doc in (resources_by_uri or {}).items():
            checked_uri = _require_local_id(uri)
            cloned = _clone_schema(doc)
            if "$id" in cloned and cloned["$id"] != checked_uri:
                raise WireError("document_schema_ref_disallowed")
            cloned.setdefault("$id", checked_uri)
            try:
                draft_validator.check_schema(cloned)
            except jsonschema_exceptions.SchemaError as error:
                raise WireError("document_schema_invalid") from error
            raw_resources[checked_uri] = cloned

        raw_schemas: dict[tuple[str, int], dict[str, object]] = {}
        schema_ids: dict[tuple[str, int], str] = {}
        for key, doc in (schemas or {}).items():
            if not isinstance(key, tuple) or len(key) != 2:
                raise WireError("document_schema_invalid")
            kind, version = key
            if not isinstance(kind, str) or not kind:
                raise WireError("document_kind_unknown")
            parsed_version = parse_version(version, "schema")
            assert isinstance(parsed_version, int)
            cloned = _clone_schema(doc)
            schema_uri = _require_local_id(cloned.get("$id"))
            try:
                draft_validator.check_schema(cloned)
            except jsonschema_exceptions.SchemaError as error:
                raise WireError("document_schema_invalid") from error
            raw_schemas[(kind, parsed_version)] = cloned
            schema_ids[(kind, parsed_version)] = schema_uri
            raw_resources[schema_uri] = cloned

        local_ids = frozenset(raw_resources)
        for uri, doc in raw_resources.items():
            _normalize_local_refs(doc, uri, local_ids)

        registry: Any = registry_cls(retrieve=_refuse_external_ref)
        for uri, doc in raw_resources.items():
            registry = registry.with_resource(uri, draft202012.create_resource(doc))

        self._schemas = raw_schemas
        self._schema_ids = schema_ids
        self._ref_registry = registry
        self._validators: dict[tuple[str, int], Draft202012Validator] = {}
        self._kinds = frozenset(kind for kind, _version in raw_schemas)

    def has_kind(self, document_kind: str) -> bool:
        return document_kind in self._kinds

    def supported_versions(self, document_kind: str) -> tuple[int, ...]:
        return tuple(
            sorted(version for kind, version in self._schemas if kind == document_kind)
        )

    def schema_for(self, document_kind: str, version: int) -> Mapping[str, object]:
        if not self.has_kind(document_kind):
            raise WireError("document_kind_unknown")
        parsed_version = parse_version(version, "schema")
        assert isinstance(parsed_version, int)
        schema = self._schemas.get((document_kind, parsed_version))
        if schema is None:
            raise WireError("document_version_unsupported")
        return schema

    def schema_id(self, document_kind: str, version: int) -> str:
        self.schema_for(document_kind, version)
        return self._schema_ids[(document_kind, version)]

    def validator_for(self, document_kind: str, version: int) -> Draft202012Validator:
        schema = self.schema_for(document_kind, version)
        key = (document_kind, version)
        validator = self._validators.get(key)
        if validator is None:
            draft_validator, *_ = _schema_runtime()
            validator = draft_validator(schema, registry=self._ref_registry)
            self._validators[key] = validator
        return validator

    def validate(
        self, payload: Mapping[str, Any], document_kind: str, version: int
    ) -> str:
        (
            _draft_validator,
            _jsonschema_exceptions,
            _registry_cls,
            referencing_exceptions,
            _draft202012,
        ) = _schema_runtime()
        _enforce_strict_schema_versions(payload)
        validator = self.validator_for(document_kind, version)
        try:
            errors = list(validator.iter_errors(payload))
        except WireError:
            raise
        except (
            referencing_exceptions.Unresolvable,
            referencing_exceptions.PointerToNowhere,
            referencing_exceptions.InvalidAnchor,
        ) as error:
            raise WireError("document_schema_ref_disallowed") from error
        if errors:
            for err in errors:
                err_path = tuple(err.path)
                if err_path and err_path[-1] == "schema_version":
                    if err.validator in {"type", "minimum"}:
                        raise WireError("wire_version_invalid", path=err_path)
                    if err.validator == "const":
                        raise WireError("document_version_unsupported", path=err_path)
            first_path = tuple(errors[0].path)
            if (
                not first_path
                and errors[0].validator == "required"
                and isinstance(errors[0].validator_value, list)
                and isinstance(payload, Mapping)
            ):
                missing = [
                    key for key in errors[0].validator_value if key not in payload
                ]
                if missing:
                    first_path = (missing[0],)
            raise WireError("document_shape_invalid", path=first_path)
        return self._schema_ids[(document_kind, version)]


@functools.cache
def _load_bundled_schema(filename: str) -> dict[str, object]:
    raw = resources.files(__package__).joinpath("schemas", filename).read_bytes()
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )
    if not isinstance(parsed, dict):
        raise WireError("document_schema_invalid")
    return parsed


def bundled_schema_document(document_kind: str, version: int) -> Mapping[str, object]:
    """Read one bundled versioned JSON Schema document without requiring validator deps."""
    parsed_version = parse_version(version, "schema")
    assert isinstance(parsed_version, int)
    if not any(kind == document_kind for kind, _ver in _BUNDLED_SCHEMAS):
        raise WireError("document_kind_unknown")
    filename = _BUNDLED_SCHEMAS.get((document_kind, parsed_version))
    if filename is None:
        raise WireError("document_version_unsupported")
    return _load_bundled_schema(filename)


@functools.lru_cache(maxsize=1)
def default_schema_registry() -> SchemaRegistry:
    """Load and compile the bundled versioned Draft 2020-12 schemas once."""
    shared_resources: dict[str, dict[str, object]] = {}
    for filename in _BUNDLED_RESOURCES:
        doc = _load_bundled_schema(filename)
        uri = _require_local_id(doc.get("$id"))
        shared_resources[uri] = doc
    schemas: dict[tuple[str, int], dict[str, object]] = {
        key: _load_bundled_schema(filename)
        for key, filename in _BUNDLED_SCHEMAS.items()
    }
    return SchemaRegistry(resources_by_uri=shared_resources, schemas=schemas)


def validate_document(
    payload: object,
    document_kind: str,
    version: int | None = None,
    *,
    registry: SchemaRegistry | None = None,
    require_envelope_kind: bool = True,
    require_envelope_version: bool = True,
) -> ValidatedDocument[dict[str, Any]]:
    """Validate one decoded object against a versioned local Draft 2020-12 schema."""
    if not isinstance(payload, dict):
        raise WireError("document_shape_invalid")
    if not isinstance(document_kind, str) or not document_kind:
        raise WireError("document_kind_unknown")
    if require_envelope_kind:
        if payload.get("kind") != document_kind:
            raise WireError("document_kind_unknown")
    elif payload.get("kind") is not None and payload.get("kind") != document_kind:
        raise WireError("document_kind_unknown")

    if version is not None:
        expected = parse_version(version, "schema")
        assert isinstance(expected, int)
        if require_envelope_version or payload.get("schema_version") is not None:
            actual = parse_version(payload.get("schema_version"), "schema")
            if actual != expected:
                raise WireError("document_version_unsupported")
        target_version = expected
    else:
        parsed_actual = parse_version(payload.get("schema_version"), "schema")
        assert isinstance(parsed_actual, int)
        target_version = parsed_actual

    reg = default_schema_registry() if registry is None else registry
    schema_id = reg.validate(payload, document_kind, target_version)
    return ValidatedDocument(
        payload=payload,
        document_kind=document_kind,
        schema_version=target_version,
        schema_id=schema_id,
    )


def decode_document(
    raw: bytes,
    document_kind: str | None = None,
    version: int | None = None,
    *,
    max_bytes: int,
    registry: SchemaRegistry | None = None,
    require_envelope_kind: bool = True,
    require_envelope_version: bool = True,
) -> DecodedDocument[dict[str, Any]]:
    """Parse one bounded UTF-8 object, hash the exact bytes, and validate its schema."""
    if not isinstance(raw, bytes):
        raise WireError("document_bytes_invalid")
    if len(raw) > max_bytes:
        raise WireError("document_size_exceeded")
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    except WireError:
        raise
    except (ValueError, RecursionError) as error:
        raise WireError("document_json_invalid") from error
    if not isinstance(payload, dict):
        raise WireError("document_shape_invalid")
    raw_sha256 = document_digest(raw).sha256
    if document_kind is None:
        if version is not None:
            expected = parse_version(version, "schema")
            actual = parse_version(payload.get("schema_version"), "schema")
            if actual != expected:
                raise WireError("document_version_unsupported")
        return DecodedDocument(payload, raw_sha256)

    validated = validate_document(
        payload,
        document_kind,
        version,
        registry=registry,
        require_envelope_kind=require_envelope_kind,
        require_envelope_version=require_envelope_version,
    )
    return DecodedDocument(
        payload=validated.payload,
        raw_sha256=raw_sha256,
        document_kind=validated.document_kind,
        schema_version=validated.schema_version,
        schema_id=validated.schema_id,
    )
