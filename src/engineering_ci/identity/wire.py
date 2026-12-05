"""Decode exact observed bytes and validate shared wire fields."""

import json
import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from .digest import document_digest

_REFERENCE_FIELDS = frozenset({"name", "version", "path", "sha256"})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class WireError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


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
class DecodedDocument:
    payload: dict[str, object]
    raw_sha256: str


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


def decode_document(
    raw: bytes,
    document_kind: str | None = None,
    version: int | None = None,
    *,
    max_bytes: int,
) -> DecodedDocument:
    """Parse one bounded UTF-8 object and hash the same input bytes."""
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
    if document_kind is not None and payload.get("kind") != document_kind:
        raise WireError("document_kind_unknown")
    if version is not None:
        expected = parse_version(version, "schema")
        actual = parse_version(payload.get("schema_version"), "schema")
        if actual != expected:
            raise WireError("document_version_unsupported")
    return DecodedDocument(payload, document_digest(raw).sha256)
