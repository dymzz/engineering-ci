"""Trusted security-policy snapshots, publication records and per-asset decisions.

Engineering CI owns the publication and reception contract; Runtime consumes
the verified snapshot/decision documents without importing this package.

Trust requires authenticated acquisition through the read-only GitHub Release
evidence verifier (``REL.evidence:read_published_release``), exact policy and
publication assets from that same previously published Release, and a
separately provisioned publisher anchor. Local Manifest validation only checks
structure, and an unpublished or currently-being-published candidate policy
never authorizes itself.

The receiver keeps one accepted revision in a local state document. A policy can
only advance that revision; an older revision is a rollback, and the same
revision with different policy, publication, snapshot, or release identity is a
conflict. Missing or corrupt state is refused for protected operations; initial
provisioning requires an explicit bootstrap against the trusted anchor. Local
state and the system clock are ordinary files and cannot be protected from a
subject with the same host privileges.

The policy matcher uses Runtime #27's ``tool_id`` and ``access_id`` fields as
opaque values. Semantic validation of those identities belongs to Runtime #27;
a prepared ``ToolAsset`` / ``PreparedToolAsset`` never substitutes for
independent protected admission.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import tool_assets
from ._io import ReadContract, commit_bytes, observe_bytes
from .authority import records as authority_records
from .github_cli import ApiError, GitHub
from .identity import wire
from .identity.time import TimeInstant, parse_instant
from .release import evidence as release_evidence
from .release import manifest as release_manifest

POLICY_KIND = "engineering-ci-security-policy"
PUBLICATION_KIND = "engineering-ci-security-policy-publication"
ANCHOR_KIND = "engineering-ci-security-policy-anchor"
STATE_KIND = "engineering-ci-security-policy-state"
SNAPSHOT_KIND = "engineering-ci-security-policy-snapshot"
DECISION_KIND = "engineering-ci-security-policy-decision"
SCHEMA_VERSION = 1

MAX_POLICY_BYTES = 1024 * 1024
MAX_DOCUMENT_BYTES = 256 * 1024
MAX_RULES = 1000
MAX_TEXT = 512

REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WORKFLOW = re.compile(r"^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$")
VERSION_TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
RELEASE_URL = re.compile(r"^https://api\.github\.com/repos/.+/releases/[1-9][0-9]*$")
EFFECTS = {"allow", "deny"}
ASSET_FIELDS = ("tool_id", "access_id", "version", "platform", "source", "digest")
PLATFORM_FIELDS = ("os", "arch")
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_WIRE_KIND_ALIASES: dict[str, str] = {
    "policy": POLICY_KIND,
    POLICY_KIND: POLICY_KIND,
    "publication": PUBLICATION_KIND,
    PUBLICATION_KIND: PUBLICATION_KIND,
    "anchor": ANCHOR_KIND,
    ANCHOR_KIND: ANCHOR_KIND,
    "state": STATE_KIND,
    STATE_KIND: STATE_KIND,
    "snapshot": SNAPSHOT_KIND,
    SNAPSHOT_KIND: SNAPSHOT_KIND,
}
_PLATFORM_OS_ALIASES: dict[str, str] = {
    "win32": "windows",
    "windows": "windows",
    "linux": "linux",
    "darwin": "darwin",
    "macos": "darwin",
}
_PLATFORM_ARCH_ALIASES: dict[str, str] = {
    "amd64": "x86_64",
    "x86_64": "x86_64",
    "x64": "x86_64",
    "arm64": "arm64",
    "aarch64": "arm64",
}
_ARCHIVE_SOURCE_SUFFIXES: tuple[str, ...] = (
    ".tar.gz",
    ".tgz",
    ".zip",
    ".tar.xz",
    ".tar.bz2",
    ".tar",
    ".whl",
    ".7z",
)


def _is_archive_source(source: object) -> bool:
    if not isinstance(source, str) or not source:
        return False
    clean = source.strip().split("?", 1)[0].split("#", 1)[0].lower()
    return clean.endswith(_ARCHIVE_SOURCE_SUFFIXES)


class PolicyError(ValueError):
    """A policy document or trust decision was refused for a stable reason."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ParsedPolicyWire:
    """Validated policy wire document keeping raw and canonical digest domains distinct."""

    kind: str
    schema_version: int
    document: dict[str, Any]
    raw_sha256: str
    canonical_sha256: str
    raw_size: int


@dataclass(frozen=True, slots=True)
class PolicyAcceptanceEvaluation:
    """Pure state-transition evaluation shared by acceptance and decision verification."""

    action: Literal["bootstrap", "advance", "idempotent"]
    initialized: bool
    previous_revision: int | None
    snapshot: dict[str, Any]
    snapshot_sha256: str
    next_state: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class ToolAdmissionDecision:
    """Typed protected tool admission verdict bound to actual asset and policy state."""

    decision: Literal["allow", "deny", "unknown"]
    allowed: bool
    reason: str
    rule_id: str | None
    policy_revision: int | None
    policy_sha256: str | None
    policy_release: dict[str, Any] | None
    policy_validity: str
    selection_id: str
    selection_policy_revision: str | None
    protected_profile: str | None
    evaluated_at: str
    asset: dict[str, Any]
    executable_path: str | None
    executable_sha256: str | None
    tool_id_source: str | None
    access_authority: str | None
    payload: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.payload)


def _text(name: str, value: Any, limit: int = MAX_TEXT) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > limit
        or any(character in value for character in "\0\r\n")
    ):
        raise PolicyError(f"{name}_invalid")
    return value


def _optional_text(value: Any, limit: int = MAX_TEXT) -> str | None:
    return None if value is None else _text("policy_document", value, limit)


def _integer(name: str, value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise PolicyError(f"{name}_invalid")
    return value


def _instant(value: Any, code: str = "policy_document_invalid") -> TimeInstant:
    if not isinstance(value, str) or len(value) > 64:
        raise PolicyError(code)
    try:
        return parse_instant(value)
    except (OverflowError, ValueError):
        raise PolicyError(code) from None


def _timestamp(value: Any, code: str = "policy_document_invalid") -> dt.datetime:
    return _instant(value, code).utc


def _datetime_unix_ns(value: dt.datetime) -> int:
    utc = value.astimezone(dt.UTC)
    delta = utc - _EPOCH
    return (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1000


def _format(value: dt.datetime | TimeInstant) -> str:
    """Lossless UTC ISO-8601 formatter preserving fractional precision when present."""
    if isinstance(value, TimeInstant):
        utc = value.utc
        base_ns = _datetime_unix_ns(utc)
        extra_ns = value.unix_ns - base_ns
        total_ns = utc.microsecond * 1000 + extra_ns
        if total_ns:
            frac = f"{total_ns:09d}".rstrip("0")
            return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    utc = value.astimezone(dt.UTC)
    if utc.microsecond:
        frac = f"{utc.microsecond:06d}".rstrip("0")
        return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now(value: dt.datetime | None = None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.UTC)
    if (
        not isinstance(value, dt.datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise PolicyError("clock_invalid")
    return value.astimezone(dt.UTC)


def _object(name: str, value: Any, keys: tuple[str, ...] | set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise PolicyError(f"{name}_invalid")
    return value


def _decode_wire_input(
    raw: Any, code: str, limit: int = MAX_DOCUMENT_BYTES
) -> tuple[dict[str, Any], str, int]:
    if isinstance(raw, Mapping):
        plain = dict(raw)
        encoded = encode(plain).encode("utf-8")
        if len(encoded) > limit:
            raise PolicyError("policy_size_exceeded")
        return plain, digest(encoded), len(encoded)
    if isinstance(raw, str):
        try:
            raw_bytes = raw.encode("utf-8")
        except UnicodeEncodeError as error:
            raise PolicyError(code) from error
    elif isinstance(raw, bytes):
        raw_bytes = raw
    else:
        raise PolicyError(code)
    try:
        decoded = wire.decode_document(raw_bytes, max_bytes=limit)
    except wire.WireError as error:
        domain_code = {
            "document_duplicate_key": code,
            "document_size_exceeded": "policy_size_exceeded",
        }.get(error.code, code)
        raise PolicyError(domain_code) from error
    return decoded.payload, decoded.raw_sha256, len(raw_bytes)


def _load_json(raw: Any, code: str, limit: int = MAX_DOCUMENT_BYTES) -> dict[str, Any]:
    payload, _, _ = _decode_wire_input(raw, code, limit)
    return payload


def encode(value: Any) -> str:
    """Canonical JSON used for digests and local records."""
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def digest(raw: bytes | str) -> str:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, bytes):
        raise TypeError("digest requires text or bytes")
    return hashlib.sha256(raw).hexdigest()


def _bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, Mapping):
        return encode(dict(value)).encode("utf-8")
    raise PolicyError("policy_document_invalid")


def _platform(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    obj = _object("policy_document", value, PLATFORM_FIELDS)
    return {
        "os": _text("policy_document", obj["os"], 32),
        "arch": _text("policy_document", obj["arch"], 32),
    }


def _canonical_platform(value: Mapping[str, str] | None) -> dict[str, str] | None:
    if value is None:
        return None
    raw_os = value["os"]
    raw_arch = value["arch"]
    return {
        "os": _PLATFORM_OS_ALIASES.get(raw_os.casefold(), raw_os),
        "arch": _PLATFORM_ARCH_ALIASES.get(raw_arch.casefold(), raw_arch),
    }


def _coerce_platform(
    value: Any, *, code: str = "asset_invalid"
) -> dict[str, str] | None:
    """Accept exact ``{"os", "arch"}`` mappings or ``ToolAssetRef.platform`` strings."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        try:
            return _platform(dict(value))
        except PolicyError as error:
            raise PolicyError(code) from error
    if isinstance(value, str):
        text = value.strip()
        if "/" in text:
            parts = text.split("/")
        elif "-" in text:
            parts = text.split("-")
        else:
            raise PolicyError(code)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise PolicyError(code)
        raw_os, raw_arch = parts[0].strip(), parts[1].strip()
        if not raw_os or not raw_arch or len(raw_os) > 32 or len(raw_arch) > 32:
            raise PolicyError(code)
        if any(ch in raw_os or ch in raw_arch for ch in "\0\r\n"):
            raise PolicyError(code)
        norm_os = _PLATFORM_OS_ALIASES.get(raw_os.casefold(), raw_os)
        norm_arch = _PLATFORM_ARCH_ALIASES.get(raw_arch.casefold(), raw_arch)
        return {"os": norm_os, "arch": norm_arch}
    raise PolicyError(code)


def _asset(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value) <= set(ASSET_FIELDS):
        raise PolicyError("policy_document_invalid")
    if set(value) != set(ASSET_FIELDS):
        # The canonical form always carries every selector field.
        value = {**{key: None for key in ASSET_FIELDS}, **value}
    if "tool_id" not in value or value["tool_id"] is None:
        raise PolicyError("policy_document_invalid")
    return {
        "tool_id": _text("policy_document", value["tool_id"], 128),
        "access_id": _optional_text(value["access_id"], 128),
        "version": _optional_text(value["version"], 128),
        "platform": _platform(value["platform"]),
        "source": _optional_text(value["source"], 2048),
        "digest": _optional_text(value["digest"], 128),
    }


def _rule(value: Any) -> dict[str, Any]:
    obj = _object("policy_document", value, ("rule_id", "effect", "reason", "asset"))
    if obj["effect"] not in EFFECTS:
        raise PolicyError("policy_document_invalid")
    return {
        "rule_id": _text("policy_document", obj["rule_id"], 128),
        "effect": obj["effect"],
        "reason": _text("policy_document", obj["reason"], MAX_TEXT),
        "asset": _asset(obj["asset"]),
    }


def _validate_policy_payload(value: dict[str, Any]) -> dict[str, Any]:
    _object(
        "policy_document",
        value,
        (
            "schema_version",
            "kind",
            "revision",
            "minimum_revision",
            "issued_at",
            "not_before",
            "expires_at",
            "publisher",
            "protected_profiles",
            "rules",
        ),
    )
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
    ):
        raise PolicyError("policy_schema_unsupported")
    if value["kind"] != POLICY_KIND:
        raise PolicyError("policy_document_invalid")
    revision = _integer("policy_revision", value["revision"], 1, 2_147_483_647)
    minimum = _integer(
        "policy_minimum_revision", value["minimum_revision"], 1, revision
    )
    issued_at = _instant(value["issued_at"])
    not_before = _instant(value["not_before"])
    expires_at = _instant(value["expires_at"])
    if (
        not_before.unix_ns >= expires_at.unix_ns
        or issued_at.unix_ns > expires_at.unix_ns
    ):
        raise PolicyError("policy_window_invalid")
    publisher = _object(
        "policy_document", value["publisher"], ("repository", "workflow")
    )
    if not isinstance(publisher["repository"], str) or not REPOSITORY.fullmatch(
        publisher["repository"]
    ):
        raise PolicyError("policy_document_invalid")
    if not isinstance(publisher["workflow"], str) or not WORKFLOW.fullmatch(
        publisher["workflow"]
    ):
        raise PolicyError("policy_document_invalid")
    profiles = value["protected_profiles"]
    if (
        not isinstance(profiles, list)
        or not 1 <= len(profiles) <= 32
        or any(not isinstance(item, str) for item in profiles)
        or len(set(profiles)) != len(profiles)
    ):
        raise PolicyError("policy_document_invalid")
    profiles = [_text("policy_document", item, 128) for item in profiles]
    rules = value["rules"]
    if not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RULES:
        raise PolicyError("policy_document_invalid")
    rules = [_rule(item) for item in rules]
    if len({item["rule_id"] for item in rules}) != len(rules):
        raise PolicyError("policy_document_invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": POLICY_KIND,
        "revision": revision,
        "minimum_revision": minimum,
        "issued_at": _format(issued_at),
        "not_before": _format(not_before),
        "expires_at": _format(expires_at),
        "publisher": {
            "repository": publisher["repository"],
            "workflow": publisher["workflow"],
        },
        "protected_profiles": profiles,
        "rules": rules,
    }


def _validate_release_ref(value: Any, code: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "repository",
        "tag",
        "commit_sha",
        "release_url",
        "run_id",
        "run_attempt",
    }:
        raise PolicyError(code)
    if (
        not isinstance(value["repository"], str)
        or not REPOSITORY.fullmatch(value["repository"])
        or not isinstance(value["tag"], str)
        or not VERSION_TAG.fullmatch(value["tag"])
        or not isinstance(value["commit_sha"], str)
        or not SHA.fullmatch(value["commit_sha"])
        or not isinstance(value["release_url"], str)
        or not RELEASE_URL.fullmatch(value["release_url"])
        or type(value["run_id"]) is not int
        or value["run_id"] < 1
        or type(value["run_attempt"]) is not int
        or value["run_attempt"] < 1
    ):
        raise PolicyError(code)
    return {
        "repository": value["repository"],
        "tag": value["tag"],
        "commit_sha": value["commit_sha"],
        "release_url": value["release_url"],
        "run_id": value["run_id"],
        "run_attempt": value["run_attempt"],
    }


def _validate_publication_payload(value: dict[str, Any]) -> dict[str, Any]:
    _object(
        "publication",
        value,
        (
            "schema_version",
            "kind",
            "published_at",
            "policy",
            "release",
            "release_manifest_sha256",
        ),
    )
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or value["kind"] != PUBLICATION_KIND
    ):
        raise PolicyError("publication_invalid")
    policy_ref = _object(
        "publication", value["policy"], ("name", "sha256", "size", "revision")
    )
    release = _validate_release_ref(value["release"], "publication_invalid")
    if (
        policy_ref["name"] != "security-policy.json"
        or not isinstance(policy_ref["sha256"], str)
        or not HEX64.fullmatch(policy_ref["sha256"])
        or type(policy_ref["size"]) is not int
        or not 0 < policy_ref["size"] <= MAX_POLICY_BYTES
        or type(policy_ref["revision"]) is not int
        or policy_ref["revision"] < 1
        or not isinstance(value["release_manifest_sha256"], str)
        or not HEX64.fullmatch(value["release_manifest_sha256"])
    ):
        raise PolicyError("publication_invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": PUBLICATION_KIND,
        "published_at": _format(_instant(value["published_at"], "publication_invalid")),
        "policy": {
            "name": policy_ref["name"],
            "sha256": policy_ref["sha256"],
            "size": policy_ref["size"],
            "revision": policy_ref["revision"],
        },
        "release": release,
        "release_manifest_sha256": value["release_manifest_sha256"],
    }


def _validate_anchor_payload(value: dict[str, Any]) -> dict[str, Any]:
    _object(
        "anchor",
        value,
        (
            "schema_version",
            "kind",
            "repository",
            "release_workflow",
            "minimum_policy_revision",
        ),
    )
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or value["kind"] != ANCHOR_KIND
        or not isinstance(value["repository"], str)
        or not REPOSITORY.fullmatch(value["repository"])
        or not isinstance(value["release_workflow"], str)
        or not WORKFLOW.fullmatch(value["release_workflow"])
        or type(value["minimum_policy_revision"]) is not int
        or value["minimum_policy_revision"] < 1
    ):
        raise PolicyError("trust_anchor_invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": ANCHOR_KIND,
        "repository": value["repository"],
        "release_workflow": value["release_workflow"],
        "minimum_policy_revision": value["minimum_policy_revision"],
    }


def _validate_state_payload(value: dict[str, Any]) -> dict[str, Any]:
    if set(value) != {
        "schema_version",
        "kind",
        "revision",
        "policy_sha256",
        "publication_sha256",
        "snapshot_sha256",
        "accepted_at",
        "release",
    }:
        raise PolicyError("policy_state_corrupt")
    release = _validate_release_ref(value["release"], "policy_state_corrupt")
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or value["kind"] != STATE_KIND
        or type(value["revision"]) is not int
        or value["revision"] < 1
        or not isinstance(value["policy_sha256"], str)
        or not HEX64.fullmatch(value["policy_sha256"])
        or not isinstance(value["publication_sha256"], str)
        or not HEX64.fullmatch(value["publication_sha256"])
        or not isinstance(value["snapshot_sha256"], str)
        or not HEX64.fullmatch(value["snapshot_sha256"])
    ):
        raise PolicyError("policy_state_corrupt")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": STATE_KIND,
        "revision": value["revision"],
        "policy_sha256": value["policy_sha256"],
        "publication_sha256": value["publication_sha256"],
        "snapshot_sha256": value["snapshot_sha256"],
        "accepted_at": _format(_instant(value["accepted_at"], "policy_state_corrupt")),
        "release": release,
    }


def _validate_snapshot_payload(value: dict[str, Any]) -> dict[str, Any]:
    if (
        set(value)
        != {
            "schema_version",
            "kind",
            "policy",
            "publication",
            "release",
            "verified_at",
            "state",
        }
        or type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or value["kind"] != SNAPSHOT_KIND
        or not isinstance(value["policy"], dict)
        or not isinstance(value["publication"], dict)
        or not isinstance(value["state"], dict)
    ):
        raise PolicyError("policy_snapshot_invalid")
    policy_block = value["policy"]
    if set(policy_block) != {
        "revision",
        "minimum_revision",
        "issued_at",
        "not_before",
        "expires_at",
        "publisher",
        "protected_profiles",
        "rules",
        "sha256",
        "size",
    }:
        raise PolicyError("policy_snapshot_invalid")
    try:
        validated_policy = _validate_policy_payload(
            {
                "schema_version": SCHEMA_VERSION,
                "kind": POLICY_KIND,
                "revision": policy_block["revision"],
                "minimum_revision": policy_block["minimum_revision"],
                "issued_at": policy_block["issued_at"],
                "not_before": policy_block["not_before"],
                "expires_at": policy_block["expires_at"],
                "publisher": policy_block["publisher"],
                "protected_profiles": policy_block["protected_profiles"],
                "rules": policy_block["rules"],
            }
        )
    except PolicyError as error:
        raise PolicyError("policy_snapshot_invalid") from error
    if (
        not isinstance(policy_block["sha256"], str)
        or not HEX64.fullmatch(policy_block["sha256"])
        or type(policy_block["size"]) is not int
        or not 0 < policy_block["size"] <= MAX_POLICY_BYTES
    ):
        raise PolicyError("policy_snapshot_invalid")
    pub_block = value["publication"]
    if (
        set(pub_block) != {"sha256", "published_at"}
        or not isinstance(pub_block["sha256"], str)
        or not HEX64.fullmatch(pub_block["sha256"])
    ):
        raise PolicyError("policy_snapshot_invalid")
    published_at = _format(
        _instant(pub_block["published_at"], "policy_snapshot_invalid")
    )
    release = _validate_release_ref(value["release"], "policy_snapshot_invalid")
    verified_at = _format(_instant(value["verified_at"], "policy_snapshot_invalid"))
    state_block = value["state"]
    prev = state_block.get("previous_revision")
    if (
        set(state_block) != {"initialized", "previous_revision"}
        or type(state_block["initialized"]) is not bool
        or (prev is not None and (type(prev) is not int or prev < 1))
    ):
        raise PolicyError("policy_snapshot_invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SNAPSHOT_KIND,
        "policy": {
            "revision": validated_policy["revision"],
            "minimum_revision": validated_policy["minimum_revision"],
            "issued_at": validated_policy["issued_at"],
            "not_before": validated_policy["not_before"],
            "expires_at": validated_policy["expires_at"],
            "publisher": validated_policy["publisher"],
            "protected_profiles": validated_policy["protected_profiles"],
            "rules": validated_policy["rules"],
            "sha256": policy_block["sha256"],
            "size": policy_block["size"],
        },
        "publication": {
            "sha256": pub_block["sha256"],
            "published_at": published_at,
        },
        "release": release,
        "verified_at": verified_at,
        "state": {
            "initialized": state_block["initialized"],
            "previous_revision": prev,
        },
    }


def parse_policy_wire(
    raw: bytes | str | Mapping[str, Any],
    *,
    expected_kind: str | None = None,
) -> ParsedPolicyWire:
    """Strict versioned policy/publication/anchor/state/snapshot wire parser.

    Canonical ``SEC.policy:parse_policy_wire`` entry. Enforces bounded strict
    JSON decoding, lossless UTC timestamps, and distinct raw vs canonical
    SHA-256 digest domains.
    """
    resolved_kind: str | None = None
    if expected_kind is not None:
        resolved_kind = _WIRE_KIND_ALIASES.get(expected_kind)
        if resolved_kind is None:
            raise PolicyError("policy_document_invalid")

    if resolved_kind == POLICY_KIND:
        code, limit = "policy_document_invalid", MAX_POLICY_BYTES
    elif resolved_kind == PUBLICATION_KIND:
        code, limit = "publication_invalid", MAX_DOCUMENT_BYTES
    elif resolved_kind == ANCHOR_KIND:
        code, limit = "trust_anchor_invalid", MAX_DOCUMENT_BYTES
    elif resolved_kind == STATE_KIND:
        code, limit = "policy_state_corrupt", MAX_DOCUMENT_BYTES
    elif resolved_kind == SNAPSHOT_KIND:
        code, limit = "policy_snapshot_invalid", MAX_POLICY_BYTES + MAX_DOCUMENT_BYTES
    else:
        code, limit = "policy_document_invalid", MAX_POLICY_BYTES + MAX_DOCUMENT_BYTES

    try:
        payload, raw_sha256, raw_size = _decode_wire_input(raw, code, limit)
    except PolicyError as error:
        if resolved_kind == STATE_KIND and error.code != "policy_state_corrupt":
            raise PolicyError("policy_state_corrupt") from None
        raise

    if resolved_kind is None:
        inferred = payload.get("kind")
        if not isinstance(inferred, str) or inferred not in _WIRE_KIND_ALIASES:
            raise PolicyError("policy_document_invalid")
        resolved_kind = _WIRE_KIND_ALIASES[inferred]
        if (
            resolved_kind in {PUBLICATION_KIND, ANCHOR_KIND, STATE_KIND}
            and raw_size > MAX_DOCUMENT_BYTES
        ):
            raise PolicyError(
                "policy_state_corrupt"
                if resolved_kind == STATE_KIND
                else "policy_size_exceeded"
            )
        if resolved_kind == POLICY_KIND and raw_size > MAX_POLICY_BYTES:
            raise PolicyError("policy_size_exceeded")

    if resolved_kind == POLICY_KIND:
        validated = _validate_policy_payload(payload)
    elif resolved_kind == PUBLICATION_KIND:
        validated = _validate_publication_payload(payload)
    elif resolved_kind == ANCHOR_KIND:
        validated = _validate_anchor_payload(payload)
    elif resolved_kind == STATE_KIND:
        validated = _validate_state_payload(payload)
    else:
        validated = _validate_snapshot_payload(payload)

    return ParsedPolicyWire(
        kind=resolved_kind,
        schema_version=SCHEMA_VERSION,
        document=validated,
        raw_sha256=raw_sha256,
        canonical_sha256=digest(encode(validated)),
        raw_size=raw_size,
    )


def load_policy(raw: bytes | str | Mapping[str, Any]) -> dict[str, Any]:
    """Validate one policy document; it is data, not a trust anchor."""
    return parse_policy_wire(raw, expected_kind=POLICY_KIND).document


def load_publication(raw: bytes | str | Mapping[str, Any]) -> dict[str, Any]:
    return parse_policy_wire(raw, expected_kind=PUBLICATION_KIND).document


def load_anchor(raw: bytes | str | Mapping[str, Any]) -> dict[str, Any]:
    return parse_policy_wire(raw, expected_kind=ANCHOR_KIND).document


def load_state(raw: bytes | str | Mapping[str, Any]) -> dict[str, Any]:
    try:
        return parse_policy_wire(raw, expected_kind=STATE_KIND).document
    except PolicyError as error:
        if error.code == "policy_state_corrupt":
            raise
        raise PolicyError("policy_state_corrupt") from None


def _verify_release(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Validate structure only; authenticated acquisition is a separate check."""
    try:
        validated = release_manifest.validate_manifest_versioned(
            manifest,
            manifest["repository"],
            manifest["release"]["tag"],
            manifest["release"]["commit_sha"],
            published=True,
        )
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise PolicyError("release_manifest_invalid") from error
    if validated.manifest["result"] != "passed":
        raise PolicyError("release_manifest_invalid")
    return validated.manifest


def _release_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "repository": manifest["repository"],
        "tag": manifest["release"]["tag"],
        "commit_sha": manifest["release"]["commit_sha"],
        "release_url": manifest["release"]["release_url"],
        "run_id": manifest["workflow"]["run_id"],
        "run_attempt": manifest["workflow"]["run_attempt"],
    }


def publish(
    policy_raw: bytes | str | Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build a record; this does not authenticate or publish its input files."""
    raw = _bytes(policy_raw)
    document = load_policy(raw)
    validated_manifest = _verify_release(manifest)
    if document["publisher"]["repository"] != validated_manifest["repository"]:
        raise PolicyError("policy_publisher_mismatch")
    if document["publisher"]["workflow"] != validated_manifest["workflow"]["path"]:
        raise PolicyError("policy_publisher_mismatch")
    value = {
        "schema_version": SCHEMA_VERSION,
        "kind": PUBLICATION_KIND,
        "published_at": _format(_now(now)),
        "policy": {
            "name": "security-policy.json",
            "sha256": digest(raw),
            "size": len(raw),
            "revision": document["revision"],
        },
        "release": _release_identity(validated_manifest),
        "release_manifest_sha256": digest(encode(validated_manifest)),
    }
    load_publication(encode(value))
    return value


@contextmanager
def _state_lock(path: str | Path) -> Iterator[None]:
    """Serialize this receiver's state transaction; contention fails closed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_name(target.name + ".lock").open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt

            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            lock: Callable[[], Any] = lambda: msvcrt.locking(
                stream.fileno(), msvcrt.LK_NBLCK, 1
            )
            unlock: Callable[[], Any] = lambda: msvcrt.locking(
                stream.fileno(), msvcrt.LK_UNLCK, 1
            )
        else:
            import fcntl

            lock = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
        try:
            lock()
        except OSError:
            raise PolicyError("policy_state_busy") from None
        try:
            yield
        finally:
            unlock()


def _read_state(path: str | Path, *, missing_ok: bool = False) -> dict[str, Any] | None:
    observed = observe_bytes(Path(path), ReadContract(max_bytes=MAX_DOCUMENT_BYTES))
    if observed.status == "missing" and missing_ok:
        return None
    if observed.status == "oversized":
        raise PolicyError("policy_state_corrupt")
    return load_state(observed.require_bytes())


def _write_state(path: str | Path, state: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = encode(dict(state)).replace("\n", os.linesep).encode("utf-8")
    commit_bytes(target, raw, durability="fsync_file", mode=0o600)


def _snapshot(
    document: Mapping[str, Any],
    publication: Mapping[str, Any],
    publication_sha256: str,
    now: dt.datetime,
    initialized: bool,
    previous: int | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SNAPSHOT_KIND,
        "policy": {
            "revision": document["revision"],
            "minimum_revision": document["minimum_revision"],
            "issued_at": document["issued_at"],
            "not_before": document["not_before"],
            "expires_at": document["expires_at"],
            "publisher": copy.deepcopy(document["publisher"]),
            "protected_profiles": list(document["protected_profiles"]),
            "rules": copy.deepcopy(document["rules"]),
            "sha256": publication["policy"]["sha256"],
            "size": publication["policy"]["size"],
        },
        "publication": {
            "sha256": publication_sha256,
            "published_at": publication["published_at"],
        },
        "release": copy.deepcopy(publication["release"]),
        "verified_at": _format(now),
        "state": {"initialized": initialized, "previous_revision": previous},
    }


def _snapshot_digest(snapshot: Any) -> str:
    if (
        not isinstance(snapshot, Mapping)
        or set(snapshot)
        != {
            "schema_version",
            "kind",
            "policy",
            "publication",
            "release",
            "verified_at",
            "state",
        }
        or type(snapshot["schema_version"]) is not int
        or snapshot["schema_version"] != SCHEMA_VERSION
        or snapshot["kind"] != SNAPSHOT_KIND
    ):
        raise PolicyError("policy_snapshot_invalid")
    return digest(
        encode(
            {
                key: snapshot[key]
                for key in (
                    "schema_version",
                    "kind",
                    "policy",
                    "publication",
                    "release",
                )
            }
        )
    )


def _snapshot_matches_state(
    snapshot: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    snapshot_sha256: str | None = None,
) -> tuple[bool, str | None]:
    """Single shared stored-identity predicate used by acceptance and admission."""
    policy_block = snapshot.get("policy")
    publication_block = snapshot.get("publication")
    if not isinstance(policy_block, Mapping) or not isinstance(
        publication_block, Mapping
    ):
        raise PolicyError("policy_snapshot_invalid")
    if policy_block.get("revision") != state["revision"]:
        return False, "policy_superseded"
    if policy_block.get("sha256") != state["policy_sha256"]:
        return False, "policy_digest_conflict"
    if publication_block.get("sha256") != state["publication_sha256"]:
        return False, "policy_publication_conflict"
    if snapshot.get("release") != state["release"]:
        return False, "policy_release_conflict"
    computed = snapshot_sha256 or _snapshot_digest(snapshot)
    if computed != state["snapshot_sha256"]:
        return False, "policy_snapshot_conflict"
    return True, None


def _evaluate_policy_window(
    now: dt.datetime,
    not_before_text: Any,
    expires_at_text: Any,
    *,
    invalid_code: str,
) -> authority_records.ValidityEvaluation:
    start_instant = _instant(not_before_text, invalid_code)
    end_instant = _instant(expires_at_text, invalid_code)
    evaluation = authority_records.evaluate_validity(
        as_of=now,
        valid_from=start_instant.utc,
        valid_until=end_instant.utc,
        include_end=True,
        not_yet_code="policy_not_yet_valid",
        expired_code="policy_expired",
    )
    if not evaluation.active:
        return evaluation
    # Preserve exact nanosecond tie-breaks when timestamps carry >6 fractional digits.
    now_ns = _datetime_unix_ns(now)
    if now_ns < start_instant.unix_ns:
        return authority_records.ValidityEvaluation(
            False, "not_yet_valid", "policy_not_yet_valid"
        )
    if now_ns > end_instant.unix_ns:
        return authority_records.ValidityEvaluation(False, "expired", "policy_expired")
    return evaluation


def evaluate_acceptance(
    document: Mapping[str, Any],
    publication: Mapping[str, Any],
    publication_sha256: str,
    current_state: Mapping[str, Any] | None,
    *,
    now: dt.datetime,
    bootstrap: bool = False,
) -> PolicyAcceptanceEvaluation:
    """Evaluate accepted-state transition using complete stored identity.

    Canonical ``SEC.policy:evaluate_acceptance`` entry:
    - Enforces bootstrap requirement when local baseline state is absent.
    - Refuses revision rollback.
    - On same-revision re-receipt, verifies complete stored identity
      (``revision``, ``policy_sha256``, ``publication_sha256``,
      ``snapshot_sha256``, and ``release``) and returns ``next_state=None`` so
      ``accepted_at`` and state bytes are preserved unchanged.
    """
    now_utc = _now(now)
    if not isinstance(publication_sha256, str) or not HEX64.fullmatch(
        publication_sha256
    ):
        raise PolicyError("publication_invalid")

    if current_state is None:
        if not bootstrap:
            raise PolicyError("policy_state_missing")
        snapshot = _snapshot(
            document, publication, publication_sha256, now_utc, True, None
        )
        snap_sha = _snapshot_digest(snapshot)
        next_state = {
            "schema_version": SCHEMA_VERSION,
            "kind": STATE_KIND,
            "revision": document["revision"],
            "policy_sha256": publication["policy"]["sha256"],
            "publication_sha256": publication_sha256,
            "snapshot_sha256": snap_sha,
            "accepted_at": _format(now_utc),
            "release": copy.deepcopy(publication["release"]),
        }
        return PolicyAcceptanceEvaluation(
            action="bootstrap",
            initialized=True,
            previous_revision=None,
            snapshot=snapshot,
            snapshot_sha256=snap_sha,
            next_state=next_state,
        )

    state = load_state(current_state)
    if document["revision"] < state["revision"]:
        raise PolicyError("policy_rollback")

    if document["revision"] == state["revision"]:
        snapshot = _snapshot(
            document,
            publication,
            publication_sha256,
            now_utc,
            initialized=False,
            previous=state["revision"],
        )
        snap_sha = _snapshot_digest(snapshot)
        matched, conflict_code = _snapshot_matches_state(
            snapshot, state, snapshot_sha256=snap_sha
        )
        if not matched:
            raise PolicyError(conflict_code or "policy_snapshot_conflict")
        return PolicyAcceptanceEvaluation(
            action="idempotent",
            initialized=False,
            previous_revision=state["revision"],
            snapshot=snapshot,
            snapshot_sha256=snap_sha,
            next_state=None,
        )

    snapshot = _snapshot(
        document,
        publication,
        publication_sha256,
        now_utc,
        initialized=False,
        previous=state["revision"],
    )
    snap_sha = _snapshot_digest(snapshot)
    next_state = {
        "schema_version": SCHEMA_VERSION,
        "kind": STATE_KIND,
        "revision": document["revision"],
        "policy_sha256": publication["policy"]["sha256"],
        "publication_sha256": publication_sha256,
        "snapshot_sha256": snap_sha,
        "accepted_at": _format(now_utc),
        "release": copy.deepcopy(publication["release"]),
    }
    return PolicyAcceptanceEvaluation(
        action="advance",
        initialized=False,
        previous_revision=state["revision"],
        snapshot=snapshot,
        snapshot_sha256=snap_sha,
        next_state=next_state,
    )


def _validate_candidate_sha(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not SHA.fullmatch(value.lower()):
        raise PolicyError("policy_candidate_invalid")
    return value.lower()


def _validate_receive_inputs(
    policy_raw: bytes | str | Mapping[str, Any],
    publication_raw: bytes | str | Mapping[str, Any],
    manifest: Mapping[str, Any],
    anchor_raw: bytes | str | Mapping[str, Any],
    *,
    now: dt.datetime,
    current_candidate_sha: str | None = None,
) -> tuple[
    bytes, bytes, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]
]:
    raw = _bytes(policy_raw)
    publication_bytes = _bytes(publication_raw)
    parsed_policy = parse_policy_wire(raw, expected_kind=POLICY_KIND)
    parsed_publication = parse_policy_wire(
        publication_bytes, expected_kind=PUBLICATION_KIND
    )
    parsed_anchor = parse_policy_wire(anchor_raw, expected_kind=ANCHOR_KIND)
    document = parsed_policy.document
    publication = parsed_publication.document
    trust = parsed_anchor.document
    validated_manifest = _verify_release(manifest)
    candidate_sha = _validate_candidate_sha(current_candidate_sha)
    if (
        candidate_sha is not None
        and validated_manifest["release"]["commit_sha"].lower() == candidate_sha
    ):
        raise PolicyError("policy_self_authorization_forbidden")
    if (
        trust["repository"] != validated_manifest["repository"]
        or trust["release_workflow"] != validated_manifest["workflow"]["path"]
    ):
        raise PolicyError("publication_publisher_untrusted")
    if (
        document["publisher"]["repository"] != validated_manifest["repository"]
        or document["publisher"]["workflow"] != validated_manifest["workflow"]["path"]
    ):
        raise PolicyError("policy_publisher_mismatch")
    if publication["release"] != _release_identity(validated_manifest):
        raise PolicyError("publication_manifest_mismatch")
    if publication["release_manifest_sha256"] != digest(encode(validated_manifest)):
        raise PolicyError("publication_manifest_mismatch")
    if publication["policy"]["sha256"] != parsed_policy.raw_sha256:
        raise PolicyError("policy_digest_mismatch")
    if publication["policy"]["size"] != parsed_policy.raw_size:
        raise PolicyError("policy_size_mismatch")
    if publication["policy"]["revision"] != document["revision"]:
        raise PolicyError("policy_revision_mismatch")
    validity = _evaluate_policy_window(
        now,
        document["not_before"],
        document["expires_at"],
        invalid_code="policy_document_invalid",
    )
    if not validity.active:
        raise PolicyError(validity.reason or "policy_expired")
    if document["revision"] < trust["minimum_policy_revision"]:
        raise PolicyError("policy_below_minimum")
    return raw, publication_bytes, document, publication, trust, validated_manifest


def _verify_published_release_proof(
    published_release: Any,
    expected_manifest: Mapping[str, Any],
    raw: bytes,
    publication_bytes: bytes,
    *,
    current_candidate_sha: str | None = None,
) -> None:
    if not isinstance(published_release, release_evidence.PublishedReleaseEvidence):
        raise PolicyError("publication_untrusted")
    if (
        published_release.status != "published"
        or published_release.manifest is None
        or published_release.original_evidence is None
    ):
        raise PolicyError("publication_untrusted")
    expected_repo = expected_manifest["repository"]
    expected_release = expected_manifest["release"]
    expected_workflow = expected_manifest["workflow"]
    expected_tag = expected_release["tag"]
    expected_version = expected_release["version"]
    expected_sha = expected_release["commit_sha"]
    expected_url = expected_release["release_url"]
    expected_run_id = expected_workflow["run_id"]
    expected_attempt = expected_workflow["run_attempt"]
    try:
        revalidated = release_manifest.validate_manifest_versioned(
            expected_manifest,
            expected_repo,
            expected_tag,
            expected_sha,
            published=True,
        )
    except (ValueError, TypeError):
        raise PolicyError("publication_untrusted") from None
    expected_canonical_sha = revalidated.canonical_sha256

    candidate_sha = _validate_candidate_sha(current_candidate_sha)
    if candidate_sha is not None and (
        published_release.commit_sha.lower() == candidate_sha
        or expected_sha.lower() == candidate_sha
    ):
        raise PolicyError("policy_self_authorization_forbidden")

    if (
        published_release.repository != expected_repo
        or published_release.tag != expected_tag
        or published_release.commit_sha != expected_sha
        or type(published_release.release_id) is not int
        or published_release.release_id <= 0
        or published_release.release_url != expected_url
        or published_release.release_url
        != f"https://api.github.com/repos/{expected_repo}/releases/{published_release.release_id}"
        or published_release.manifest != expected_manifest
        or published_release.manifest_canonical_sha256 != expected_canonical_sha
    ):
        raise PolicyError("publication_untrusted")

    version_meta = published_release.version_metadata
    if not isinstance(
        version_meta, release_evidence.release_version.VersionMetadataSnapshot
    ):
        raise PolicyError("publication_untrusted")
    if (
        type(version_meta.consistent) is not bool
        or version_meta.consistent is not True
        or version_meta.version != expected_version
        or version_meta.root_project_name != "engineering-ci"
    ):
        raise PolicyError("publication_untrusted")
    if version_meta.layout == "current_split_module":
        if version_meta.module_project_name != "engineering-ci-module":
            raise PolicyError("publication_untrusted")
        expected_entry_keys = {
            "./pyproject.toml",
            "./uv.lock",
            ".dagger/pyproject.toml",
            ".dagger/uv.lock",
            ".dagger/uv.lock:engineering-ci",
        }
    elif version_meta.layout == "historical_same_name_module":
        if version_meta.module_project_name != "engineering-ci":
            raise PolicyError("publication_untrusted")
        expected_entry_keys = {
            "./pyproject.toml",
            "./uv.lock",
            ".dagger/pyproject.toml",
            ".dagger/uv.lock",
        }
    else:
        raise PolicyError("publication_untrusted")
    if (
        not isinstance(version_meta.entries, Mapping)
        or set(version_meta.entries) != expected_entry_keys
        or any(
            not isinstance(val, str) or val != expected_version
            for val in version_meta.entries.values()
        )
    ):
        raise PolicyError("publication_untrusted")

    original = published_release.original_evidence
    if (
        not isinstance(original, release_evidence.OriginalReleaseEvidence)
        or type(original.schema_version) is not int
        or original.schema_version != revalidated.schema_version
        or original.verification_mode != "publication"
        or original.mode != "publication"
        or original.repository != expected_repo
        or original.tag != expected_tag
        or original.head_sha != expected_sha
        or type(original.run_id) is not int
        or original.run_id != expected_run_id
        or type(original.run_attempt) is not int
        or original.run_attempt != expected_attempt
        or original.manifest != expected_manifest
        or original.canonical_sha256 != expected_canonical_sha
    ):
        raise PolicyError("publication_untrusted")

    if published_release.manifest_raw_sha256 != original.raw_sha256:
        raise PolicyError("publication_untrusted")
    if published_release.manifest_raw_sha256 is not None and (
        not isinstance(published_release.manifest_raw_sha256, str)
        or not HEX64.fullmatch(published_release.manifest_raw_sha256)
    ):
        raise PolicyError("publication_untrusted")

    if not isinstance(original.jobs, tuple) or not original.jobs:
        raise PolicyError("publication_untrusted")
    seen_job_ids: set[int] = set()
    for job in original.jobs:
        if not isinstance(job, Mapping):
            raise PolicyError("publication_untrusted")
        job_id = job.get("id")
        if (
            type(job_id) is not int
            or job_id <= 0
            or job_id in seen_job_ids
            or type(job.get("run_id")) is not int
            or job.get("run_id") != expected_run_id
            or type(job.get("run_attempt")) is not int
            or job.get("run_attempt") != expected_attempt
            or job.get("head_sha") != expected_sha
        ):
            raise PolicyError("publication_untrusted")
        seen_job_ids.add(job_id)
    for check_key, source in release_manifest.CHECKS.items():
        if (
            release_manifest.check_record(original.jobs, *source)
            != expected_manifest["checks"][check_key]
        ):
            raise PolicyError("publication_untrusted")

    expected_manifest_artifacts = expected_manifest["artifacts"]
    if not isinstance(original.artifacts, tuple) or len(original.artifacts) != len(
        expected_manifest_artifacts
    ):
        raise PolicyError("publication_untrusted")
    expected_art_by_name = {item["name"]: item for item in expected_manifest_artifacts}
    seen_orig_art_names: set[str] = set()
    seen_orig_art_ids: set[int] = set()
    for art in original.artifacts:
        if not isinstance(art, Mapping):
            raise PolicyError("publication_untrusted")
        art_name = art.get("name")
        art_id = art.get("id")
        if (
            not isinstance(art_name, str)
            or art_name in seen_orig_art_names
            or art_name not in expected_art_by_name
            or type(art_id) is not int
            or art_id <= 0
            or art_id in seen_orig_art_ids
        ):
            raise PolicyError("publication_untrusted")
        exp_art = expected_art_by_name[art_name]
        if art_id != exp_art["id"] or art.get("url") != exp_art["url"]:
            raise PolicyError("publication_untrusted")
        if exp_art.get("digest") is not None and art.get("digest") != exp_art["digest"]:
            raise PolicyError("publication_untrusted")
        seen_orig_art_names.add(art_name)
        seen_orig_art_ids.add(art_id)

    if (
        type(original.artifact_digests_complete) is not bool
        or original.artifact_digests_complete
        is not revalidated.artifact_digests_complete
        or not isinstance(original.missing_artifact_digests, tuple)
        or any(not isinstance(name, str) for name in original.missing_artifact_digests)
        or original.missing_artifact_digests != revalidated.missing_artifact_digests
    ):
        raise PolicyError("publication_untrusted")

    if not isinstance(published_release.assets, Mapping):
        raise PolicyError("publication_untrusted")
    seen_asset_ids: set[int] = set()
    for key, item in published_release.assets.items():
        if (
            not isinstance(item, release_evidence.PublishedReleaseAsset)
            or item.name != key
            or type(item.asset_id) is not int
            or item.asset_id <= 0
            or item.asset_id in seen_asset_ids
        ):
            raise PolicyError("publication_untrusted")
        seen_asset_ids.add(item.asset_id)

    expected_assets = {
        "security-policy.json": raw,
        "security-policy.publication.json": publication_bytes,
    }
    for name, expected_bytes in expected_assets.items():
        asset = published_release.assets.get(name)
        if not isinstance(asset, release_evidence.PublishedReleaseAsset):
            raise PolicyError("publication_untrusted")
        expected_sha_bytes = digest(expected_bytes)
        if (
            asset.name != name
            or type(asset.asset_id) is not int
            or asset.asset_id <= 0
            or asset.state != "uploaded"
            or asset.size != len(expected_bytes)
            or asset.raw_bytes != expected_bytes
            or asset.sha256 != expected_sha_bytes
        ):
            raise PolicyError("publication_untrusted")
        if asset.digest is not None and asset.digest != "sha256:" + expected_sha_bytes:
            raise PolicyError("publication_untrusted")


def _authenticate_publication(
    api: Any,
    manifest: Mapping[str, Any],
    raw: bytes,
    publication_bytes: bytes,
    *,
    published_reader: Callable[..., release_evidence.PublishedReleaseEvidence | None]
    | None = None,
) -> release_evidence.PublishedReleaseEvidence:
    """Bind local bytes to actual assets on an authenticated, verified Release."""
    reader = published_reader or release_evidence.read_published_release
    try:
        proof = reader(
            api,
            manifest["repository"],
            manifest["release"]["tag"],
            head=manifest["release"]["commit_sha"],
            required_assets=(
                "security-policy.json",
                "security-policy.publication.json",
            ),
            allow_draft=True,
        )
    except PolicyError:
        raise
    except release_evidence.ReleaseAssetTrustError:
        raise PolicyError("publication_untrusted") from None
    except (
        ApiError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ):
        raise PolicyError("publication_unavailable") from None
    if proof is None:
        raise PolicyError("publication_untrusted")
    _verify_published_release_proof(proof, manifest, raw, publication_bytes)
    return proof


def receive_verified_policy(
    policy_raw: bytes | str | Mapping[str, Any],
    publication_raw: bytes | str | Mapping[str, Any],
    published_release: release_evidence.PublishedReleaseEvidence,
    anchor_raw: bytes | str | Mapping[str, Any],
    state_path: str | Path,
    *,
    manifest: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
    bootstrap: bool = False,
    current_candidate_sha: str | None = None,
) -> dict[str, Any]:
    """Accept a policy only from an independently verified ``PublishedReleaseEvidence``.

    Canonical ``SEC.policy:receive_verified_policy`` entry. Rejects raw caller
    dictionaries as publication authority, rejects self-authorization against
    ``current_candidate_sha``, verifies exact policy and publication asset
    bytes, and applies ``evaluate_acceptance`` under the state lock.
    """
    now_utc = _now(now)
    if not isinstance(published_release, release_evidence.PublishedReleaseEvidence):
        raise PolicyError("publication_untrusted")
    if (
        published_release.status != "published"
        or published_release.manifest is None
        or published_release.original_evidence is None
    ):
        raise PolicyError("publication_untrusted")
    target_manifest: Mapping[str, Any] = (
        published_release.manifest if manifest is None else manifest
    )
    raw, publication_bytes, document, publication, _, validated_manifest = (
        _validate_receive_inputs(
            policy_raw,
            publication_raw,
            target_manifest,
            anchor_raw,
            now=now_utc,
            current_candidate_sha=current_candidate_sha,
        )
    )
    _verify_published_release_proof(
        published_release,
        validated_manifest,
        raw,
        publication_bytes,
        current_candidate_sha=current_candidate_sha,
    )
    with _state_lock(state_path):
        return _accept(
            document,
            publication,
            publication_bytes,
            Path(state_path),
            now_utc,
            bootstrap,
        )


def receive(
    policy_raw: bytes | str | Mapping[str, Any],
    publication_raw: bytes | str | Mapping[str, Any],
    manifest: Mapping[str, Any],
    anchor_raw: bytes | str | Mapping[str, Any],
    state_path: str | Path,
    *,
    now: dt.datetime | None = None,
    bootstrap: bool = False,
    api: Any = None,
    published_reader: Callable[..., release_evidence.PublishedReleaseEvidence | None]
    | None = None,
    current_candidate_sha: str | None = None,
) -> dict[str, Any]:
    """Verify a publication and atomically advance the accepted policy revision."""
    now_utc = _now(now)
    raw, publication_bytes, _, _, trust, validated_manifest = _validate_receive_inputs(
        policy_raw,
        publication_raw,
        manifest,
        anchor_raw,
        now=now_utc,
        current_candidate_sha=current_candidate_sha,
    )
    proof = _authenticate_publication(
        api or GitHub(trust["repository"]),
        validated_manifest,
        raw,
        publication_bytes,
        published_reader=published_reader,
    )
    return receive_verified_policy(
        raw,
        publication_bytes,
        proof,
        anchor_raw,
        state_path,
        manifest=validated_manifest,
        now=now_utc,
        bootstrap=bootstrap,
        current_candidate_sha=current_candidate_sha,
    )


def _accept(
    document: Mapping[str, Any],
    publication: Mapping[str, Any],
    publication_bytes: bytes,
    state_file: Path,
    now: dt.datetime,
    bootstrap: bool,
) -> dict[str, Any]:
    """Read, compare and replace only while the concrete state lock is held."""
    state = _read_state(state_file, missing_ok=True)
    evaluation = evaluate_acceptance(
        document,
        publication,
        digest(publication_bytes),
        state,
        now=now,
        bootstrap=bootstrap,
    )
    if evaluation.next_state is not None:
        _write_state(state_file, evaluation.next_state)
    return evaluation.snapshot


def _asset_input(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= set(ASSET_FIELDS):
        raise PolicyError("asset_invalid")
    for key in ("tool_id", "version", "platform"):
        if key not in value:
            raise PolicyError("asset_invalid")
    return {
        "tool_id": _text("asset", value["tool_id"], 128),
        "access_id": _optional_text(value.get("access_id"), 128),
        "version": _text("asset", value["version"], 128),
        "platform": _coerce_platform(value["platform"], code="asset_invalid"),
        "source": _optional_text(value.get("source"), 2048),
        "digest": _optional_text(value.get("digest"), 128),
    }


def _resolve_admission_asset(
    asset: tool_assets.PreparedToolAsset | Mapping[str, Any],
) -> tuple[
    dict[str, Any], dict[str, Any], str | None, str | None, str | None, str | None
]:
    """Bind a ``PreparedToolAsset`` or wire asset dict without trusting preparation flags."""
    if isinstance(asset, tool_assets.PreparedToolAsset):
        if (
            asset.access.tool_id is not None
            and asset.access.tool_id != asset.asset.tool_id
        ):
            raise PolicyError("asset_invalid")
        if asset.executable_sha256 is not None and not HEX64.fullmatch(
            asset.executable_sha256
        ):
            raise PolicyError("asset_invalid")
        normalized = _asset_input(
            {
                "tool_id": asset.asset.tool_id,
                "access_id": asset.access.access_id,
                "version": asset.asset.version,
                "platform": asset.asset.platform,
                "source": asset.asset.source,
                "digest": asset.asset.artifact_sha256,
            }
        )
        return (
            normalized,
            copy.deepcopy(normalized),
            asset.executable_path,
            asset.executable_sha256,
            asset.asset.tool_id_source,
            asset.access.authority,
        )
    if isinstance(asset, Mapping):
        raw_copy = copy.deepcopy(dict(asset))
        normalized = _asset_input(raw_copy)
        return normalized, raw_copy, None, None, None, None
    raise PolicyError("asset_invalid")


def _matches(selector: Mapping[str, Any], asset: Mapping[str, Any]) -> bool:
    for field in ("tool_id", "access_id", "version", "source", "digest"):
        if selector[field] is not None and selector[field] != asset[field]:
            return False
    return not (
        selector["platform"] is not None
        and _canonical_platform(selector["platform"])
        != _canonical_platform(asset["platform"])
    )


def _matches_ignoring_digest(
    selector: Mapping[str, Any], asset: Mapping[str, Any]
) -> bool:
    for field in ("tool_id", "access_id", "version", "source"):
        if selector[field] is not None and selector[field] != asset[field]:
            return False
    return not (
        selector["platform"] is not None
        and _canonical_platform(selector["platform"])
        != _canonical_platform(asset["platform"])
    )


def _has_applicable_digest_deny(
    rules: list[dict[str, Any]], selected: Mapping[str, Any]
) -> bool:
    return any(
        rule["effect"] == "deny"
        and rule["asset"]["digest"] is not None
        and _matches_ignoring_digest(rule["asset"], selected)
        for rule in rules
    )


def _evaluate_rules_single_pass(
    rules: list[dict[str, Any]], selected: Mapping[str, Any]
) -> tuple[Literal["allow", "deny", "unknown"], str, str | None]:
    """Deterministic single-pass rule reducer with strict deny precedence."""
    first_allow: str | None = None
    for rule in rules:
        if not _matches(rule["asset"], selected):
            continue
        if rule["effect"] == "deny":
            return "deny", "matched_deny", str(rule["rule_id"])
        if first_allow is None:
            first_allow = str(rule["rule_id"])
    if first_allow is not None:
        return "allow", "matched_allow", first_allow
    return "unknown", "no_matching_rule", None


def _resolve_trusted_executable_path(
    raw_path: str | Path, *, base_dir: str | Path | None = None
) -> tuple[str | None, str | None]:
    """Resolve an executable path once to a single absolute path without trusting cwd."""
    text = str(raw_path)
    if not text or any(ch in text for ch in "\0\r\n"):
        return None, "executable_path_invalid"
    candidate = Path(text)
    if candidate.is_absolute():
        return os.path.abspath(text), None
    if base_dir is None:
        return None, "executable_path_not_absolute"
    base_text = str(base_dir)
    if not base_text or any(ch in base_text for ch in "\0\r\n"):
        return None, "executable_base_dir_invalid"
    base_path = Path(base_text)
    if not base_path.is_absolute():
        return None, "executable_base_dir_not_absolute"
    abs_base = os.path.abspath(base_text)
    abs_target = os.path.abspath(os.path.join(abs_base, text))
    try:
        common = os.path.commonpath([abs_base, abs_target])
    except ValueError:
        return None, "executable_path_outside_base"
    if common != abs_base or abs_target == abs_base:
        return None, "executable_path_outside_base"
    return abs_target, None


def evaluate_tool_admission(
    snapshot: Mapping[str, Any],
    asset: tool_assets.PreparedToolAsset | Mapping[str, Any],
    *,
    state_path: str | Path,
    selection_id: str,
    selection_policy_revision: str | None = None,
    protected_profile: str | None = None,
    now: dt.datetime | None = None,
    observed_executable_path: str | Path | None = None,
    observed_executable_sha256: str | None = None,
    observed_platform: Mapping[str, str] | str | None = None,
    verify_executable: bool = False,
    current_candidate_sha: str | None = None,
    executable_base_dir: str | Path | None = None,
    derive_digest_from_executable: bool = False,
    require_digest_deny_exclusion: bool = False,
) -> ToolAdmissionDecision:
    """Evaluate protected tool admission bound to persistent state and actual asset.

    Canonical ``SEC.policy:evaluate_tool_admission`` entry:
    - Never treats ``PreparedToolAsset`` (or ``admission_verified``) as permission.
    - Verifies complete stored accepted state identity via ``_snapshot_matches_state``.
    - Enforces lossless policy validity window via ``AUTH.records:evaluate_validity``.
    - Verifies actual runtime platform and executable digest when observed or requested.
    - Uses a single-pass deterministic deny-precedence rule reducer.
    """
    identity = _snapshot_digest(snapshot)
    selection_id_text = _text("selection", selection_id, 256)
    selection_rev_text = _optional_text(selection_policy_revision, 256)
    now_utc = _now(now)
    candidate_sha = _validate_candidate_sha(current_candidate_sha)
    state_file = Path(state_path)

    with _state_lock(state_file):
        state = _read_state(state_file, missing_ok=True)
        if state is None:
            raise PolicyError("policy_state_missing")
        if not isinstance(snapshot.get("policy"), Mapping):
            raise PolicyError("policy_snapshot_invalid")
        matched, conflict_code = _snapshot_matches_state(
            snapshot, state, snapshot_sha256=identity
        )
        superseded = not matched and conflict_code == "policy_superseded"
        if not matched and not superseded:
            raise PolicyError("policy_snapshot_invalid")

    policy_document = snapshot.get("policy")
    if (
        not isinstance(policy_document, Mapping)
        or not isinstance(policy_document.get("rules"), list)
        or not isinstance(policy_document.get("protected_profiles"), list)
    ):
        raise PolicyError("policy_snapshot_invalid")

    release_block = snapshot.get("release")
    release_copy = (
        copy.deepcopy(dict(release_block))
        if isinstance(release_block, Mapping)
        else None
    )

    # Validate asset identity only when the policy itself is usable, except when
    # a PreparedToolAsset is passed directly (bind its fields upfront for trace).
    selected: dict[str, Any] | None = None
    asset_payload: Any = asset
    exe_path: str | None = None
    expected_exe_sha: str | None = None
    tool_id_source: str | None = None
    access_authority: str | None = None
    if isinstance(asset, tool_assets.PreparedToolAsset):
        (
            selected,
            asset_payload,
            exe_path,
            expected_exe_sha,
            tool_id_source,
            access_authority,
        ) = _resolve_admission_asset(asset)

    decision: Literal["allow", "deny", "unknown"] = "unknown"
    reason = "no_matching_rule"
    rule_id: str | None = None
    policy_validity = "active"
    verified_exe_sha: str | None = expected_exe_sha

    if superseded:
        decision, reason, policy_validity = (
            "unknown",
            "policy_superseded",
            "superseded",
        )
    elif (
        candidate_sha is not None
        and isinstance(release_copy, Mapping)
        and isinstance(release_copy.get("commit_sha"), str)
        and str(release_copy["commit_sha"]).lower() == candidate_sha
    ):
        decision, reason, policy_validity = (
            "unknown",
            "policy_self_authorization_forbidden",
            "self_authorization_forbidden",
        )
    else:
        validity = _evaluate_policy_window(
            now_utc,
            policy_document.get("not_before"),
            policy_document.get("expires_at"),
            invalid_code="policy_snapshot_invalid",
        )
        if not validity.active:
            decision = "unknown"
            reason = validity.reason or "policy_expired"
            policy_validity = validity.status
        elif (
            protected_profile is not None
            and protected_profile not in policy_document["protected_profiles"]
        ):
            decision = "unknown"
            reason = "protected_profile_not_covered"
            policy_validity = "profile_not_covered"
        else:
            if selected is None:
                (
                    selected,
                    asset_payload,
                    exe_path,
                    expected_exe_sha,
                    tool_id_source,
                    access_authority,
                ) = _resolve_admission_asset(asset)
                verified_exe_sha = expected_exe_sha

            platform_failed = False
            if observed_platform is not None:
                actual_platform = _coerce_platform(
                    observed_platform, code="asset_invalid"
                )
                if selected["platform"] is None or _canonical_platform(
                    actual_platform
                ) != _canonical_platform(selected["platform"]):
                    decision, reason = "deny", "asset_platform_mismatch"
                    platform_failed = True

            executable_failed = False
            if not platform_failed:
                observed_sha: str | None = None
                if observed_executable_sha256 is not None:
                    if not isinstance(
                        observed_executable_sha256, str
                    ) or not HEX64.fullmatch(observed_executable_sha256):
                        raise PolicyError("asset_invalid")
                    observed_sha = observed_executable_sha256

                resolved_exe_path: str | None = None
                if exe_path is not None:
                    resolved_exe_path, path_err = _resolve_trusted_executable_path(
                        exe_path, base_dir=executable_base_dir
                    )
                    if path_err is not None:
                        decision, reason = "deny", path_err
                        executable_failed = True
                        exe_path = None
                    else:
                        exe_path = resolved_exe_path

                resolved_obs_path: str | None = None
                if not executable_failed and observed_executable_path is not None:
                    resolved_obs_path, obs_err = _resolve_trusted_executable_path(
                        observed_executable_path, base_dir=executable_base_dir
                    )
                    if obs_err is not None:
                        decision, reason = "deny", obs_err
                        executable_failed = True

                if (
                    not executable_failed
                    and resolved_obs_path is not None
                    and resolved_exe_path is not None
                    and resolved_obs_path != resolved_exe_path
                ):
                    decision, reason = "deny", "executable_path_mismatch"
                    executable_failed = True

                has_bound_executable = (
                    resolved_exe_path is not None
                    or expected_exe_sha is not None
                    or resolved_obs_path is not None
                    or verify_executable
                )
                if not executable_failed and has_bound_executable:
                    final_exe_path = (
                        resolved_obs_path
                        if resolved_obs_path is not None
                        else resolved_exe_path
                    )
                    if final_exe_path is None:
                        decision, reason = "unknown", "executable_path_missing"
                        executable_failed = True
                    else:
                        exe_path = final_exe_path
                        observed_file = observe_bytes(
                            Path(final_exe_path),
                            ReadContract(follow_symlinks=False, include_bytes=False),
                        )
                        if (
                            observed_file.status != "observed"
                            or not observed_file.sha256
                        ):
                            decision, reason = "unknown", "executable_unreadable"
                            executable_failed = True
                        elif (
                            observed_sha is not None
                            and observed_file.sha256 != observed_sha
                        ):
                            decision, reason = "deny", "executable_digest_mismatch"
                            executable_failed = True
                        else:
                            observed_sha = observed_file.sha256

                if not executable_failed and observed_sha is not None:
                    if expected_exe_sha is not None:
                        pinned_sha: str | None = expected_exe_sha
                    elif _is_archive_source(selected.get("source")):
                        pinned_sha = None
                    else:
                        pinned_sha = selected.get("digest")
                    if pinned_sha is None:
                        if (
                            derive_digest_from_executable
                            and not verify_executable
                            and not _is_archive_source(selected.get("source"))
                        ):
                            selected["digest"] = observed_sha
                            if isinstance(asset_payload, dict) and (
                                asset_payload.get("digest") is None
                            ):
                                asset_payload = {
                                    **asset_payload,
                                    "digest": observed_sha,
                                }
                            verified_exe_sha = observed_sha
                        else:
                            decision, reason = "unknown", "executable_digest_unpinned"
                            executable_failed = True
                    elif observed_sha != pinned_sha:
                        decision, reason = "deny", "executable_digest_mismatch"
                        executable_failed = True
                    else:
                        verified_exe_sha = observed_sha

            if not platform_failed and not executable_failed:
                decision, reason, rule_id = _evaluate_rules_single_pass(
                    policy_document["rules"], selected
                )
                if (
                    decision == "allow"
                    and verified_exe_sha is not None
                    and selected.get("digest") != verified_exe_sha
                ):
                    exe_decision, exe_reason, exe_rule_id = _evaluate_rules_single_pass(
                        policy_document["rules"],
                        {**selected, "digest": verified_exe_sha},
                    )
                    if exe_decision == "deny":
                        decision, reason, rule_id = (
                            exe_decision,
                            exe_reason,
                            exe_rule_id,
                        )
                if (
                    decision == "allow"
                    and require_digest_deny_exclusion
                    and selected.get("digest") is None
                    and verified_exe_sha is None
                    and _has_applicable_digest_deny(policy_document["rules"], selected)
                ):
                    decision, reason, rule_id = (
                        "unknown",
                        (
                            "executable_digest_unpinned"
                            if _is_archive_source(selected.get("source"))
                            else "wrapper_executable_unverifiable"
                        ),
                        None,
                    )

    evaluated_at_text = _format(now_utc)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": DECISION_KIND,
        "decision": decision,
        "allowed": decision == "allow",
        "reason": reason,
        "rule_id": rule_id,
        "policy": {
            "revision": policy_document.get("revision"),
            "sha256": policy_document.get("sha256"),
            "release": release_copy,
        },
        "selection": {
            "selection_id": selection_id_text,
            "policy_revision": selection_rev_text,
        },
        "asset": asset_payload,
        "protected_profile": protected_profile,
        "evaluated_at": evaluated_at_text,
    }
    revision_val = policy_document.get("revision")
    sha_val = policy_document.get("sha256")
    return ToolAdmissionDecision(
        decision=decision,
        allowed=decision == "allow",
        reason=reason,
        rule_id=rule_id,
        policy_revision=revision_val if type(revision_val) is int else None,
        policy_sha256=sha_val if isinstance(sha_val, str) else None,
        policy_release=release_copy,
        policy_validity=policy_validity,
        selection_id=selection_id_text,
        selection_policy_revision=selection_rev_text,
        protected_profile=protected_profile,
        evaluated_at=evaluated_at_text,
        asset=copy.deepcopy(selected if selected is not None else asset_payload)
        if isinstance(selected if selected is not None else asset_payload, Mapping)
        else {},
        executable_path=exe_path,
        executable_sha256=verified_exe_sha,
        tool_id_source=tool_id_source,
        access_authority=access_authority,
        payload=payload,
    )


def decide(
    snapshot: Mapping[str, Any],
    asset: tool_assets.PreparedToolAsset | Mapping[str, Any],
    *,
    state_path: str | Path,
    selection_id: str,
    selection_policy_revision: str | None = None,
    protected_profile: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Evaluate only a snapshot bound to the persistent accepted state."""
    return evaluate_tool_admission(
        snapshot,
        asset,
        state_path=state_path,
        selection_id=selection_id,
        selection_policy_revision=selection_policy_revision,
        protected_profile=protected_profile,
        now=now,
    ).payload


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="engineering-ci policy",
        description="Publish, receive and evaluate trusted security-policy snapshots.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    digest_parser = commands.add_parser("digest")
    digest_parser.add_argument("--policy", type=Path, required=True)
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--policy", type=Path, required=True)
    publish_parser.add_argument("--release-manifest", type=Path, required=True)
    publish_parser.add_argument("--out", type=Path, required=True)
    receive_parser = commands.add_parser("receive")
    receive_parser.add_argument("--policy", type=Path, required=True)
    receive_parser.add_argument("--publication", type=Path, required=True)
    receive_parser.add_argument("--release-manifest", type=Path, required=True)
    receive_parser.add_argument("--anchor", type=Path, required=True)
    receive_parser.add_argument("--state", type=Path, required=True)
    receive_parser.add_argument("--bootstrap", action="store_true")
    decide_parser = commands.add_parser("decide")
    decide_parser.add_argument("--snapshot", type=Path, required=True)
    decide_parser.add_argument(
        "--state",
        type=Path,
        required=True,
        help="Persistent protected receiver state, outside clearable caches",
    )
    decide_parser.add_argument("--asset", type=Path, required=True)
    decide_parser.add_argument("--selection-id", required=True)
    decide_parser.add_argument("--selection-policy-revision")
    decide_parser.add_argument("--protected-profile")
    state_parser = commands.add_parser("state")
    state_parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "digest":
            sys.stdout.write(digest(args.policy.read_bytes()) + "\n")
            return 0
        if args.command == "publish":
            value = publish(
                args.policy.read_bytes(),
                _load_json(
                    args.release_manifest.read_bytes(), "release_manifest_invalid"
                ),
            )
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(encode(value), encoding="utf-8")
            _print(value)
            return 0
        if args.command == "receive":
            snapshot = receive(
                args.policy.read_bytes(),
                args.publication.read_bytes(),
                _load_json(
                    args.release_manifest.read_bytes(), "release_manifest_invalid"
                ),
                args.anchor.read_bytes(),
                args.state,
                bootstrap=args.bootstrap,
            )
            _print(snapshot)
            return 0
        if args.command == "decide":
            snapshot = _load_json(
                args.snapshot.read_bytes(),
                "policy_snapshot_invalid",
                MAX_POLICY_BYTES + MAX_DOCUMENT_BYTES,
            )
            asset = _load_json(args.asset.read_bytes(), "asset_invalid")
            _print(
                decide(
                    snapshot,
                    asset,
                    state_path=args.state,
                    selection_id=args.selection_id,
                    selection_policy_revision=args.selection_policy_revision,
                    protected_profile=args.protected_profile,
                )
            )
            return 0
        _print(_read_state(args.state))
        return 0
    except PolicyError as error:
        parser.exit(1, f"policy rejected: {error.code}\n")
    except OSError:
        parser.exit(1, "policy rejected: policy_input_unavailable\n")


if __name__ == "__main__":
    raise SystemExit(main())
