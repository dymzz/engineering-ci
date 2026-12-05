"""Digest domains and the canonical JSON projection used by existing records."""

import hashlib
import json
from dataclasses import dataclass
from enum import Enum


class DigestDomain(Enum):
    WIRE_DOCUMENT = "wire_document"
    HYGIENE_CONFIG = "hygiene_config"
    SELECTION_CONFIG = "selection_config"
    SEMCONV_REGISTRY = "semconv_registry"
    SOURCES_CONFIG = "sources_config"
    WEAVER_ADVICE = "weaver_advice"
    WEAVER_CLOSURE = "weaver_closure"


@dataclass(frozen=True, slots=True)
class DigestRef:
    domain: DigestDomain
    codec_version: int
    sha256: str


def document_digest(raw: bytes) -> DigestRef:
    """Identify the exact bytes received at a wire boundary."""
    return DigestRef(DigestDomain.WIRE_DOCUMENT, 1, hashlib.sha256(raw).hexdigest())


def canonical_digest(
    payload: object, domain: DigestDomain, codec_version: int
) -> DigestRef:
    """Hash a validated payload with that domain's historical JSON encoding."""
    if not isinstance(domain, DigestDomain) or domain is DigestDomain.WIRE_DOCUMENT:
        raise ValueError("canonical digest domain is invalid")
    if type(codec_version) is not int or codec_version != 1:
        raise ValueError("canonical digest codec is unsupported")
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return DigestRef(domain, codec_version, hashlib.sha256(raw).hexdigest())
