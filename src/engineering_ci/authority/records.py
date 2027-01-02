"""Shared authority records, implementation approval index, and verifier binding.

This module owns the structural parsing, indexing, validity evaluation, and
callback request/decision contracts shared across Admission, Expected Checks,
Local→Actions Handoff, and Required Assessment. It does not mint production
trust roots or bypass independent domain verifiers.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

from ..identity import time as identity_time
from ..identity import wire

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

VERIFICATION_IMPLEMENTATION_KEYS = frozenset(
    {"implementation_id", "implementation_version", "implementation_sha256"}
)
IMPLEMENTATION_KEY_FIELDS = frozenset(
    {
        "check_id",
        "definition_version",
        "implementation_id",
        "implementation_version",
        "implementation_sha256",
    }
)
PUBLISHER_APPROVAL_STATUSES = frozenset({"active", "revoked", "expired"})


class AuthorityError(ValueError):
    """Invalid authority record, approval claim, or verifier configuration."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canonical_digest(value: object) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _text(value: object, code: str, *, strip_check: bool = False) -> str:
    if not isinstance(value, str) or not (value.strip() if strip_check else value):
        raise AuthorityError(code)
    return value


def _sha1(value: object, code: str) -> str:
    text = _text(value, code, strip_check=True).lower()
    if not _SHA1_HEX_RE.fullmatch(text):
        raise AuthorityError(code)
    return text


def _parse_datetime(value: object, code: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise AuthorityError(code)
        return value.astimezone(UTC)
    text = _text(value, code, strip_check=True)
    try:
        return identity_time.parse_instant(text).utc
    except ValueError as error:
        raise AuthorityError(code) from error


def _parse_optional_datetime(value: object, code: str) -> datetime | None:
    if value is None:
        return None
    return _parse_datetime(value, code)


@dataclass(frozen=True, slots=True)
class ImplementationKey:
    """Strict 5-field identity for an approved Check implementation."""

    check_id: str
    definition_version: int
    implementation_id: str
    implementation_version: int | str
    implementation_sha256: str

    def lookup_key(self) -> tuple[str, int, str, str, int | str, str]:
        """Distinguish ``int`` and ``str`` implementation versions strictly."""
        return (
            self.check_id,
            self.definition_version,
            self.implementation_id,
            type(self.implementation_version).__name__,
            self.implementation_version,
            self.implementation_sha256,
        )

    def as_dict(self) -> dict[str, int | str]:
        return {
            "check_id": self.check_id,
            "definition_version": self.definition_version,
            "implementation_id": self.implementation_id,
            "implementation_version": self.implementation_version,
            "implementation_sha256": self.implementation_sha256,
        }


def parse_verification_implementation(
    value: object,
    *,
    error_code: str = "verification_implementation_invalid",
    missing_code: str | None = None,
) -> dict[str, int | str]:
    """Validate the 3-field verification implementation block, rejecting bool/float."""
    if not isinstance(value, dict) or set(value) != VERIFICATION_IMPLEMENTATION_KEYS:
        raise AuthorityError(missing_code or error_code)
    implementation_id = _text(value.get("implementation_id"), error_code)
    try:
        version = wire.parse_version(value.get("implementation_version"), "evidence")
    except wire.WireError as error:
        raise AuthorityError(error_code) from error
    digest = value.get("implementation_sha256")
    if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest):
        raise AuthorityError(error_code)
    return {
        "implementation_id": implementation_id,
        "implementation_version": version,
        "implementation_sha256": digest,
    }


def parse_implementation_key(
    value: object,
    *,
    check_id: object = None,
    definition_version: object = None,
    allow_extra: bool = False,
    error_code: str = "implementation_key_invalid",
) -> ImplementationKey:
    """Parse a strict 5-field Check implementation key (X08/F04).

    ``definition_version`` must be a strict positive ``int``; ``implementation_version``
    retains valid ``int`` or non-empty ``str`` wire values while rejecting ``bool``
    and ``float`` so neither can alias an integer key.
    """
    if not isinstance(value, Mapping):
        raise AuthorityError(error_code)
    raw = dict(value)
    if check_id is not None:
        raw.setdefault("check_id", check_id)
    if definition_version is not None:
        raw.setdefault("definition_version", definition_version)
    keys = set(raw)
    if not IMPLEMENTATION_KEY_FIELDS.issubset(keys):
        raise AuthorityError(error_code)
    if not allow_extra and keys != IMPLEMENTATION_KEY_FIELDS:
        raise AuthorityError(error_code)
    parsed_check_id = _text(raw.get("check_id"), error_code)
    try:
        parsed_def_version = wire.parse_version(
            raw.get("definition_version"), "definition"
        )
        parsed_impl_version = wire.parse_version(
            raw.get("implementation_version"), "evidence"
        )
    except wire.WireError as error:
        raise AuthorityError(error_code) from error
    parsed_impl_id = _text(raw.get("implementation_id"), error_code)
    digest = raw.get("implementation_sha256")
    if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest):
        raise AuthorityError(error_code)
    assert type(parsed_def_version) is int
    return ImplementationKey(
        check_id=parsed_check_id,
        definition_version=parsed_def_version,
        implementation_id=parsed_impl_id,
        implementation_version=parsed_impl_version,
        implementation_sha256=digest,
    )


@dataclass(frozen=True, slots=True)
class ApprovalLookupResult:
    """Outcome of looking up an ``ImplementationKey`` in an approval index."""

    status: Literal["approved", "absent", "conflict"]
    key: ImplementationKey
    records: tuple[dict[str, Any], ...] = ()
    matched_record: dict[str, Any] | None = None


class ApprovedImplementationIndex:
    """Indexed collection of approved implementations without linear first-match."""

    def __init__(
        self,
        entries: Mapping[
            tuple[str, int, str, str, int | str, str], tuple[dict[str, Any], ...]
        ],
        records: tuple[dict[str, Any], ...],
    ) -> None:
        self._entries = MappingProxyType(dict(entries))
        self.records = records

    def match(self, key: ImplementationKey) -> ApprovalLookupResult:
        bucket = self._entries.get(key.lookup_key())
        if bucket is None or len(bucket) == 0:
            return ApprovalLookupResult(status="absent", key=key)
        if len(bucket) > 1:
            return ApprovalLookupResult(
                status="conflict",
                key=key,
                records=tuple(copy.deepcopy(item) for item in bucket),
            )
        record = copy.deepcopy(bucket[0])
        return ApprovalLookupResult(
            status="approved",
            key=key,
            records=(record,),
            matched_record=record,
        )

    def lookup(
        self,
        check_id: object,
        definition_version: object,
        implementation: object,
    ) -> ApprovalLookupResult | None:
        try:
            key = parse_implementation_key(
                implementation,
                check_id=check_id,
                definition_version=definition_version,
            )
        except AuthorityError:
            return None
        return self.match(key)


def index_approved_implementations(
    records: object,
    *,
    allow_extra: bool = False,
    error_code: str = "approved_implementations_invalid",
) -> ApprovedImplementationIndex:
    """Build an O(1) approval index, distinguishing exact duplicates from conflicts."""
    if not isinstance(records, (list, tuple)) or not records:
        raise AuthorityError(error_code)
    grouped: dict[
        tuple[str, int, str, str, int | str, str], list[tuple[str, dict[str, Any]]]
    ] = {}
    normalized_records: list[dict[str, Any]] = []
    for item in records:
        key = parse_implementation_key(
            item, allow_extra=allow_extra, error_code=error_code
        )
        assert isinstance(item, Mapping)
        record = copy.deepcopy(dict(item))
        try:
            fingerprint = _canonical_digest(record)
        except (TypeError, ValueError) as error:
            raise AuthorityError(error_code) from error
        normalized_records.append(record)
        bucket = grouped.setdefault(key.lookup_key(), [])
        if all(existing_fp != fingerprint for existing_fp, _ in bucket):
            bucket.append((fingerprint, record))
    return ApprovedImplementationIndex(
        {
            lookup_key: tuple(entry for _, entry in bucket)
            for lookup_key, bucket in grouped.items()
        },
        tuple(normalized_records),
    )


def index_effective_profile_approvals(
    approvals: Iterable[Mapping[str, Any]],
    *,
    duplicate_code: str = "effective_profile_policy_duplicate_approval",
) -> dict[tuple[str, str | None], dict[str, Any]]:
    """Index EffectiveProfile approvals by ``(approval_digest, phase)`` (F05).

    Preserves legacy ``approval_digest`` compatibility while allowing distinct
    phases to share the same base approval digest without colliding.
    """
    indexed: dict[tuple[str, str | None], dict[str, Any]] = {}
    for item in approvals:
        key = (item["approval_digest"], item.get("phase"))
        if key in indexed:
            raise AuthorityError(duplicate_code)
        indexed[key] = dict(item)
    return indexed


def lookup_effective_profile_approval(
    config_policy: object,
    approval_digest: object,
    *,
    phase: str | None = None,
    untrusted_code: str = "effective_profile_authority_untrusted",
) -> Any:
    """Resolve one EffectiveProfile approval by ``(approval_digest, phase)`` (F05).

    Prefers an exact ``(approval_digest, phase)`` match; when ``phase`` is set
    and no exact phase approval exists, falls back to a phase-agnostic
    ``(approval_digest, None)`` entry (leaving ``phase_proven`` false for the
    caller to enforce). When only a single mismatched-phase entry shares
    ``approval_digest``, returns it so the caller emits its phase-mismatch error.
    """
    if not isinstance(config_policy, list):
        return config_policy
    digest_matches = [
        approval
        for approval in config_policy
        if isinstance(approval, dict)
        and approval.get("approval_digest") == approval_digest
    ]
    if not digest_matches:
        raise AuthorityError(untrusted_code)
    exact = [approval for approval in digest_matches if approval.get("phase") == phase]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise AuthorityError(untrusted_code)
    if phase is not None:
        unscoped = [
            approval for approval in digest_matches if approval.get("phase") is None
        ]
        if len(unscoped) == 1:
            return unscoped[0]
        if len(unscoped) > 1:
            raise AuthorityError(untrusted_code)
    if len(digest_matches) == 1:
        return digest_matches[0]
    raise AuthorityError(untrusted_code)


def parse_origin_ref(
    value: object,
    *,
    code: str = "origin_ref_invalid",
    required: bool = True,
    strip_check: bool = False,
    allow_none_runner: bool = False,
) -> dict[str, str | None] | None:
    """Validate and project the shared 4-field execution origin trace."""
    if value is None and not required:
        return None
    if not isinstance(value, Mapping):
        raise AuthorityError(code)
    raw_runner = value.get("runner_ref")
    runner_ref = (
        None
        if allow_none_runner and raw_runner is None
        else _text(raw_runner, code, strip_check=strip_check)
    )
    return {
        "run_ref": _text(value.get("run_ref"), code, strip_check=strip_check),
        "attempt_ref": _text(value.get("attempt_ref"), code, strip_check=strip_check),
        "runner_ref": runner_ref,
        "result_origin": _text(
            value.get("result_origin"), code, strip_check=strip_check
        ),
    }


def _parse_normalized_evidence_ref(value: object, code: str) -> dict[str, int | str]:
    try:
        return wire.parse_evidence_ref(
            value, wire.EvidenceReferenceKind.NORMALIZED
        ).as_dict()
    except wire.WireError as error:
        raise AuthorityError(code) from error


def parse_grant(
    value: object,
    *,
    scope_required: frozenset[str],
    scope_optional: frozenset[str],
) -> dict[str, Any]:
    """Validate and normalize a producer authorization grant record."""
    if not isinstance(value, Mapping):
        raise AuthorityError("handoff_producer_authorization_invalid")
    raw_scope = value.get("scope")
    if not isinstance(raw_scope, Mapping):
        raise AuthorityError("handoff_authorization_scope_invalid")
    if set(raw_scope) - scope_required - scope_optional:
        raise AuthorityError("handoff_authorization_scope_invalid")
    raw_check_ids = raw_scope.get("check_ids")
    if not isinstance(raw_check_ids, (list, tuple)) or not raw_check_ids:
        raise AuthorityError("handoff_authorization_scope_invalid")
    normalized_check_ids: list[str] = []
    for item in raw_check_ids:
        check_id = _text(item, "handoff_authorization_scope_invalid", strip_check=True)
        if check_id not in normalized_check_ids:
            normalized_check_ids.append(check_id)
    phase = raw_scope.get("phase")
    if phase is not None:
        phase = _text(phase, "handoff_authorization_scope_invalid", strip_check=True)
    scope: dict[str, Any] = {
        "action": _text(
            raw_scope.get("action"),
            "handoff_authorization_scope_invalid",
            strip_check=True,
        ),
        "target_ref": _text(
            raw_scope.get("target_ref"),
            "handoff_authorization_scope_invalid",
            strip_check=True,
        ),
        "phase": phase,
        "check_ids": normalized_check_ids,
    }
    for key in scope_optional:
        if raw_scope.get(key) is not None:
            scope[key] = _text(
                raw_scope.get(key),
                "handoff_authorization_scope_invalid",
                strip_check=True,
            )
    valid_from = _parse_optional_datetime(
        value.get("valid_from"), "handoff_authorization_valid_from_invalid"
    )
    valid_until = _parse_optional_datetime(
        value.get("valid_until"), "handoff_authorization_valid_until_invalid"
    )
    revoked_at = _parse_optional_datetime(
        value.get("revoked_at"), "handoff_authorization_revoked_at_invalid"
    )
    if valid_from is not None and valid_until is not None and valid_until < valid_from:
        raise AuthorityError("handoff_authorization_window_invalid")
    return {
        "authority_ref": _parse_normalized_evidence_ref(
            value.get("authority_ref"), "handoff_authority_ref_invalid"
        ),
        "producer_ref": _parse_normalized_evidence_ref(
            value.get("producer_ref"), "handoff_producer_ref_invalid"
        ),
        "scope": scope,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "revoked_at": revoked_at,
    }


def serialize_grant(grant: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize a normalized grant into wire ISO-8601 form (single source for E40)."""
    return {
        "authority_ref": copy.deepcopy(grant["authority_ref"]),
        "producer_ref": copy.deepcopy(grant["producer_ref"]),
        "scope": copy.deepcopy(grant["scope"]),
        "valid_from": (
            grant["valid_from"].isoformat()
            if grant.get("valid_from") is not None
            else None
        ),
        "valid_until": (
            grant["valid_until"].isoformat()
            if grant.get("valid_until") is not None
            else None
        ),
        "revoked_at": (
            grant["revoked_at"].isoformat()
            if grant.get("revoked_at") is not None
            else None
        ),
    }


def parse_consumer_scope(
    value: object,
    *,
    scope_required: frozenset[str],
    scope_optional: frozenset[str],
    scope_meta: frozenset[str],
    formal_contexts: frozenset[str],
    formal_targets: frozenset[str],
    event_head_targets: frozenset[str],
) -> dict[str, Any]:
    """Validate and normalize an independently established consumer scope."""
    if not isinstance(value, Mapping):
        raise AuthorityError("handoff_consumer_scope_invalid")
    allowed = scope_required | scope_optional | scope_meta
    if set(value) - allowed:
        raise AuthorityError("handoff_consumer_scope_invalid")
    if scope_required - set(value):
        raise AuthorityError("handoff_consumer_scope_incomplete")
    check_ids = value.get("check_ids")
    if not isinstance(check_ids, (list, tuple)) or not check_ids:
        raise AuthorityError("handoff_consumer_check_set_missing")
    normalized_checks: list[str] = []
    for item in check_ids:
        text = _text(item, "handoff_consumer_check_id_invalid", strip_check=True)
        if text not in normalized_checks:
            normalized_checks.append(text)
    record: dict[str, Any] = {
        "action": _text(
            value.get("action"), "handoff_consumer_scope_invalid", strip_check=True
        ),
        "target_ref": _text(
            value.get("target_ref"), "handoff_consumer_scope_invalid", strip_check=True
        ),
        "phase": _text(
            value.get("phase"), "handoff_consumer_scope_invalid", strip_check=True
        ),
        "check_ids": normalized_checks,
    }
    for key in scope_optional | {"context", "target"}:
        if value.get(key) is not None:
            record[key] = _text(
                value.get(key), "handoff_consumer_scope_invalid", strip_check=True
            )
    has_context = "context" in record
    has_target = "target" in record
    if has_context != has_target:
        raise AuthorityError("handoff_consumer_context_incomplete")
    if has_context:
        if record["context"] not in formal_contexts:
            raise AuthorityError("handoff_consumer_scope_invalid")
        if record["target"] not in formal_targets:
            raise AuthorityError("handoff_consumer_scope_invalid")
        if (record["context"] == "release" or record["action"] == "release") and record[
            "target"
        ] in event_head_targets:
            raise AuthorityError("handoff_release_requires_candidate_target")
    raw_required = value.get("required_subjects")
    if raw_required is not None:
        if not isinstance(raw_required, (list, tuple)):
            raise AuthorityError("handoff_consumer_scope_invalid")
        required_subjects: list[str] = []
        for field in raw_required:
            text = _text(field, "handoff_consumer_scope_invalid", strip_check=True)
            if text not in scope_optional:
                raise AuthorityError("handoff_consumer_scope_invalid")
            if text not in required_subjects:
                required_subjects.append(text)
        record["required_subjects"] = required_subjects
    return record


@dataclass(frozen=True, slots=True)
class ValidityEvaluation:
    """Temporal and revocation decision for one explicit ``as_of`` instant."""

    active: bool
    status: Literal["active", "not_yet_valid", "expired", "revoked"]
    reason: str | None = None


def evaluate_validity(
    *,
    as_of: datetime | str,
    valid_from: datetime | str | None = None,
    valid_until: datetime | str | None = None,
    revoked_at: datetime | str | None = None,
    status: str | None = None,
    include_end: bool = True,
    not_yet_code: str = "not_yet_valid",
    expired_code: str = "expired",
    revoked_code: str = "revoked",
) -> ValidityEvaluation:
    """Evaluate grant/approval validity at ``as_of`` using ``identity.time``."""
    instant = _parse_datetime(as_of, "validity_as_of_invalid")
    start = _parse_optional_datetime(valid_from, "validity_start_invalid")
    end = _parse_optional_datetime(valid_until, "validity_end_invalid")
    revoked = _parse_optional_datetime(revoked_at, "validity_revoked_invalid")
    if status == "revoked":
        return ValidityEvaluation(False, "revoked", revoked_code)
    if status == "expired":
        return ValidityEvaluation(False, "expired", expired_code)
    if start is not None and end is not None:
        position = identity_time.evaluate_time_window(
            instant, start, end, include_end=include_end
        )
        if position == "before":
            return ValidityEvaluation(False, "not_yet_valid", not_yet_code)
        if position == "after":
            return ValidityEvaluation(False, "expired", expired_code)
    else:
        if start is not None and instant < start:
            return ValidityEvaluation(False, "not_yet_valid", not_yet_code)
        if end is not None and (instant > end or (instant == end and not include_end)):
            return ValidityEvaluation(False, "expired", expired_code)
    if revoked is not None and instant >= revoked:
        return ValidityEvaluation(False, "revoked", revoked_code)
    return ValidityEvaluation(True, "active", None)


@dataclass(frozen=True, slots=True)
class AuthorityRequest:
    """Frozen proposition request passed to an independent authority verifier."""

    proposition_kind: str
    context_snapshot: dict[str, Any]
    request_digest: str
    subject_ref: str | None = None
    scope_ref: str | None = None
    evaluated_at: str | None = None
    expected_bindings: Mapping[str, Any] = MappingProxyType({})
    optional_bindings: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    """Validated outcome returned from an independent authority verifier."""

    status: Literal["accepted", "rejected", "missing", "error"]
    reason: str | None = None
    payload: dict[str, Any] | None = None
    issuer_ref: dict[str, int | str] | None = None
    verification_ref: dict[str, int | str] | None = None
    request_digest: str | None = None


def _snapshot_context_value(value: Any) -> Any:
    """Copy structured data recursively while keeping opaque transport handles intact."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {key: _snapshot_context_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_snapshot_context_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_snapshot_context_value(item) for item in value)
    if isinstance(value, set):
        return {_snapshot_context_value(item) for item in value}
    if isinstance(value, frozenset):
        return frozenset(_snapshot_context_value(item) for item in value)
    return value


def _digest_safe_projection(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(key): _digest_safe_projection(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_digest_safe_projection(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_digest_safe_projection(item) for item in value)
    if isinstance(value, datetime):
        return value.isoformat()
    return {
        "__object__": f"{type(value).__module__}.{type(value).__qualname__}",
    }


def bind_authority_request(
    proposition_kind: str,
    *,
    context: Mapping[str, Any],
    subject_ref: str | None = None,
    scope_ref: str | None = None,
    evaluated_at: str | None = None,
    expected_bindings: Mapping[str, Any] | None = None,
    optional_bindings: Mapping[str, Any] | None = None,
) -> AuthorityRequest:
    """Bind a snapshot of proposition data so callbacks cannot mutate caller state."""
    kind = _text(proposition_kind, "authority_proposition_kind_invalid")
    if not isinstance(context, Mapping):
        raise AuthorityError("authority_request_context_invalid")
    snapshot = _snapshot_context_value(dict(context))
    digest = _canonical_digest(
        {
            "proposition_kind": kind,
            "subject_ref": subject_ref,
            "scope_ref": scope_ref,
            "evaluated_at": evaluated_at,
            "context": _digest_safe_projection(snapshot),
        }
    )
    return AuthorityRequest(
        proposition_kind=kind,
        context_snapshot=snapshot,
        request_digest=digest,
        subject_ref=subject_ref,
        scope_ref=scope_ref,
        evaluated_at=evaluated_at,
        expected_bindings=MappingProxyType(
            copy.deepcopy(dict(expected_bindings or {}))
        ),
        optional_bindings=MappingProxyType(
            copy.deepcopy(dict(optional_bindings or {}))
        ),
    )


def validate_authority_decision(
    authority: Callable[[dict[str, Any]], Any] | None,
    request: AuthorityRequest,
    *,
    allow_bool: bool = False,
    expected_status: str = "verified",
    require_evidence_refs: bool = False,
    evidence_ref_kind: wire.EvidenceReferenceKind = wire.EvidenceReferenceKind.BOUNDED,
    invalid_authority_code: str = "authority_verifier_invalid",
    missing_reason: str = "authority_missing",
    rejected_reason: str = "authority_rejected",
    error_reason: str = "authority_error",
    catch_exceptions: tuple[type[BaseException], ...] = (
        KeyError,
        RuntimeError,
        TimeoutError,
        TypeError,
        ValueError,
    ),
    passthrough_errors: tuple[type[BaseException], ...] = (),
) -> AuthorityDecision:
    """Invoke ``authority`` on an isolated copy and verify bound subject fields."""
    if authority is None:
        return AuthorityDecision(
            status="missing",
            reason=missing_reason,
            request_digest=request.request_digest,
        )
    if not callable(authority):
        raise AuthorityError(invalid_authority_code)
    try:
        raw = authority(_snapshot_context_value(request.context_snapshot))
    except passthrough_errors:
        raise
    except catch_exceptions:
        return AuthorityDecision(
            status="error",
            reason=error_reason,
            request_digest=request.request_digest,
        )
    if allow_bool:
        if raw is True:
            return AuthorityDecision(
                status="accepted",
                request_digest=request.request_digest,
            )
        return AuthorityDecision(
            status="rejected",
            reason=rejected_reason,
            request_digest=request.request_digest,
        )
    if not isinstance(raw, dict) or raw.get("status") != expected_status:
        return AuthorityDecision(
            status="rejected",
            reason=rejected_reason,
            request_digest=request.request_digest,
        )
    for field, expected in request.expected_bindings.items():
        if raw.get(field) != expected:
            return AuthorityDecision(
                status="rejected",
                reason=rejected_reason,
                request_digest=request.request_digest,
            )
    for field, expected in request.optional_bindings.items():
        if raw.get(field) is not None and raw.get(field) != expected:
            return AuthorityDecision(
                status="rejected",
                reason=rejected_reason,
                request_digest=request.request_digest,
            )
    issuer_ref = None
    verification_ref = None
    if require_evidence_refs:
        try:
            issuer_ref = wire.parse_evidence_ref(
                raw.get("issuer_ref"), evidence_ref_kind
            ).as_dict()
            verification_ref = wire.parse_evidence_ref(
                raw.get("verification_ref"), evidence_ref_kind
            ).as_dict()
        except wire.WireError:
            return AuthorityDecision(
                status="rejected",
                reason=rejected_reason,
                request_digest=request.request_digest,
            )
    return AuthorityDecision(
        status="accepted",
        payload=copy.deepcopy(raw),
        issuer_ref=issuer_ref,
        verification_ref=verification_ref,
        request_digest=request.request_digest,
    )


def normalize_publisher_approval(
    value: object,
    *,
    allowed_events: frozenset[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Normalize and validate a publisher-approval claim (structural/temporal)."""
    if not isinstance(value, Mapping):
        raise AuthorityError("publisher_approval_invalid")
    status = _text(
        value.get("status"), "publisher_approval_status_invalid", strip_check=True
    )
    if status not in PUBLISHER_APPROVAL_STATUSES:
        raise AuthorityError("publisher_approval_status_invalid")
    repository = _text(
        value.get("repository"),
        "publisher_approval_repository_invalid",
        strip_check=True,
    )
    if not _REPO_RE.fullmatch(repository):
        raise AuthorityError("publisher_approval_repository_invalid")
    workflow_repository = _text(
        value.get("workflow_repository"),
        "publisher_approval_workflow_repository_invalid",
        strip_check=True,
    )
    if not _REPO_RE.fullmatch(workflow_repository):
        raise AuthorityError("publisher_approval_workflow_repository_invalid")
    workflow_path = _text(
        value.get("workflow_path"),
        "publisher_approval_workflow_path_invalid",
        strip_check=True,
    )
    if not workflow_path.startswith(".github/workflows/") or not workflow_path.endswith(
        (".yml", ".yaml")
    ):
        raise AuthorityError("publisher_approval_workflow_path_invalid")
    workflow_sha = _sha1(
        value.get("workflow_sha"), "publisher_approval_workflow_sha_invalid"
    )
    raw_events = value.get("allowed_events")
    if not isinstance(raw_events, (list, tuple)) or not raw_events:
        raise AuthorityError("publisher_approval_events_invalid")
    events: list[str] = []
    for event in raw_events:
        text = _text(event, "publisher_approval_events_invalid", strip_check=True)
        if text not in allowed_events:
            raise AuthorityError("publisher_approval_events_invalid")
        events.append(text)
    evaluators = value.get("approved_evaluator_refs")
    if not isinstance(evaluators, (list, tuple)) or not evaluators:
        raise AuthorityError("publisher_approval_evaluators_invalid")
    approved_evaluators = [
        _parse_normalized_evidence_ref(item, "publisher_approval_evaluator_invalid")
        for item in evaluators
    ]
    policies = value.get("approved_policy_refs")
    if policies is None:
        approved_policies: list[dict[str, int | str]] = []
    else:
        if not isinstance(policies, (list, tuple)):
            raise AuthorityError("publisher_approval_policies_invalid")
        approved_policies = [
            _parse_normalized_evidence_ref(item, "publisher_approval_policy_invalid")
            for item in policies
        ]
    authority_ref = _parse_normalized_evidence_ref(
        value.get("authority_ref"), "publisher_approval_authority_invalid"
    )
    valid_from = _parse_optional_datetime(
        value.get("valid_from"), "publisher_approval_valid_from_invalid"
    )
    valid_to = _parse_optional_datetime(
        value.get("valid_to"), "publisher_approval_valid_to_invalid"
    )
    if valid_from is not None and valid_to is not None and valid_to <= valid_from:
        raise AuthorityError("publisher_approval_validity_window_invalid")
    record: dict[str, Any] = {
        "kind": "engineering-ci-required-assessment-publisher-approval",
        "schema_version": 1,
        "status": status,
        "repository": repository,
        "workflow_repository": workflow_repository,
        "workflow_path": workflow_path,
        "workflow_sha": workflow_sha,
        "allowed_events": sorted(set(events)),
        "approved_evaluator_refs": approved_evaluators,
        "approved_policy_refs": approved_policies,
        "authority_ref": authority_ref,
        "valid_from": None if valid_from is None else valid_from.isoformat(),
        "valid_to": None if valid_to is None else valid_to.isoformat(),
        "approval_ref": None,
    }
    if "source_app_id" in value:
        source_app_id = value["source_app_id"]
        if type(source_app_id) is not int or source_app_id <= 0:
            raise AuthorityError("publisher_approval_source_app_invalid")
        record["source_app_id"] = source_app_id
    clock = now or datetime.now(UTC)
    validity = evaluate_validity(
        as_of=clock,
        valid_from=valid_from,
        valid_until=valid_to,
        status=status,
        include_end=False,
        not_yet_code="publisher_approval_not_yet_valid",
        expired_code="publisher_approval_expired",
        revoked_code="publisher_approval_revoked",
    )
    if not validity.active:
        raise AuthorityError(validity.reason or "publisher_approval_invalid")
    record["approval_ref"] = _canonical_digest(
        {key: item for key, item in record.items() if key != "approval_ref"}
    )
    return record


def _verify_phase_authority(
    scope: Mapping[str, Any],
    universe: Mapping[str, Any],
    phase_authority: Callable[[dict[str, Any]], Any] | None,
    *,
    validate_phase_proof: Callable[..., dict[str, Any]],
    projection_evaluation: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify a phase-bearing Expected scope via an independent Phase Authority."""
    phase = scope.get("phase")
    if phase is None:
        return None, None
    if phase_authority is None:
        return (
            None,
            "expected_phase_unverified"
            if scope.get("phase_status") == "unverified"
            else "expected_phase_proof_unverified",
        )
    if not callable(phase_authority):
        raise AuthorityError("phase_authority_invalid")
    if scope.get("phase_status") != "verified":
        return None, "expected_phase_unverified"
    profile_sha256 = scope["effective_profile"]["profile_sha256"]
    raw_proof = scope.get("phase_proof")
    if raw_proof is None:
        return None, "expected_phase_proof_unverified"
    try:
        proof = validate_phase_proof(
            raw_proof,
            scope_id=scope["scope_id"],
            expected_set_ref=scope["expected_set_ref"],
            phase=phase,
            profile_sha256=profile_sha256,
        )
    except ValueError:
        return None, "expected_phase_proof_invalid"
    expected_bindings = {
        "scope_id": scope["scope_id"],
        "expected_set_ref": scope["expected_set_ref"],
        "phase": phase,
        "profile_sha256": profile_sha256,
        "universe_ref": universe["universe_ref"],
        "proof_ref": proof["proof_ref"],
    }
    request = bind_authority_request(
        "phase_authority",
        subject_ref=proof["proof_ref"],
        scope_ref=scope["scope_id"],
        context={
            **expected_bindings,
            "phase_proof": copy.deepcopy(proof),
            "evaluation": copy.deepcopy(dict(projection_evaluation)),
        },
        expected_bindings=expected_bindings,
    )
    decision = validate_authority_decision(
        phase_authority,
        request,
        allow_bool=False,
        expected_status="verified",
        require_evidence_refs=True,
        evidence_ref_kind=wire.EvidenceReferenceKind.BOUNDED,
        invalid_authority_code="phase_authority_invalid",
        rejected_reason="expected_phase_authority_rejected",
        error_reason="expected_phase_authority_error",
    )
    if decision.status != "accepted":
        return None, decision.reason
    assert decision.issuer_ref is not None and decision.verification_ref is not None
    return (
        {
            "status": "verified",
            **expected_bindings,
            "issuer_ref": copy.deepcopy(decision.issuer_ref),
            "verification_ref": copy.deepcopy(decision.verification_ref),
        },
        None,
    )


def _verify_universe_authority(
    universe: Mapping[str, Any],
    scope: Mapping[str, Any],
    universe_authority: Callable[[dict[str, Any]], Any] | None,
    *,
    projection_evaluation: Mapping[str, Any],
    contract_sample: bool = False,
    authority_verified: bool = True,
    universe_verified: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify the Obligations Universe issuer and governance closure authority."""
    if universe_authority is None:
        if contract_sample:
            return None, None
        return None, "universe_issuer_authority_missing"
    if not callable(universe_authority):
        raise AuthorityError("universe_authority_invalid")
    profile = universe["profile"]
    profile_sha256 = profile["profile_sha256"]
    governance = universe["governance_domain"]
    expected_bindings = {
        "universe_ref": universe["universe_ref"],
        "profile_sha256": profile_sha256,
        "scope_id": scope["scope_id"],
        "expected_set_ref": scope["expected_set_ref"],
    }
    optional_bindings = {
        "profile_ref": profile["profile_ref"],
        "profile_revision": profile["profile_revision"],
        "approval_source": profile["approval_source"],
        "approval_digest": profile["approval_digest"],
        "authority_source_ref": universe["authority"]["source_ref"],
        "closure_ref": governance["closure_ref"],
    }
    request = bind_authority_request(
        "universe_authority",
        subject_ref=universe["universe_ref"],
        scope_ref=scope["scope_id"],
        evaluated_at=universe["authority"]["evaluated_at"].isoformat(),
        context={
            **expected_bindings,
            "profile": copy.deepcopy(profile),
            "authority": {
                "status": universe["authority"]["status"],
                "source_ref": copy.deepcopy(universe["authority"]["source_ref"]),
                "approved_at": universe["authority"]["approved_at"].isoformat(),
                "effective_at": universe["authority"]["effective_at"].isoformat(),
                "evaluated_at": universe["authority"]["evaluated_at"].isoformat(),
            },
            "governance_domain": copy.deepcopy(governance),
            "evaluation": copy.deepcopy(dict(projection_evaluation)),
        },
        expected_bindings=expected_bindings,
        optional_bindings=optional_bindings,
    )
    decision = validate_authority_decision(
        universe_authority,
        request,
        allow_bool=False,
        expected_status="verified",
        require_evidence_refs=True,
        evidence_ref_kind=wire.EvidenceReferenceKind.BOUNDED,
        invalid_authority_code="universe_authority_invalid",
        rejected_reason="universe_issuer_unverified",
        error_reason="universe_issuer_error",
    )
    if decision.status != "accepted":
        return None, decision.reason
    if not authority_verified or not universe_verified:
        return None, None
    assert decision.issuer_ref is not None and decision.verification_ref is not None
    return (
        {
            "status": "verified",
            "universe_ref": universe["universe_ref"],
            "profile_ref": copy.deepcopy(profile["profile_ref"]),
            "profile_revision": profile["profile_revision"],
            "approval_source": profile["approval_source"],
            "profile_sha256": profile_sha256,
            "approval_digest": profile["approval_digest"],
            "authority_source_ref": copy.deepcopy(universe["authority"]["source_ref"]),
            "closure_ref": copy.deepcopy(governance["closure_ref"]),
            "scope_id": scope["scope_id"],
            "expected_set_ref": scope["expected_set_ref"],
            "issuer_ref": copy.deepcopy(decision.issuer_ref),
            "verification_ref": copy.deepcopy(decision.verification_ref),
        },
        None,
    )


ADJUDICATION_DISPOSITIONS = frozenset(
    {"failure_superseded", "conflict_resolved", "unresolved"}
)


@dataclass(frozen=True, slots=True)
class AdjudicationResolution:
    """Resolved outcome for failure/conflict adjudications at an explicit ``as_of``."""

    status: Literal["resolved", "unresolved", "conflict"]
    adjudication: dict[str, Any] | None = None
    adjudications: tuple[dict[str, Any], ...] = ()
    conflicting: tuple[dict[str, Any], ...] = ()
    ignored: tuple[dict[str, Any], ...] = ()
    reason: str | None = None


def _adjudication_snapshot(entry: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in entry.items():
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        else:
            out[key] = _snapshot_context_value(value)
    return out


_ADJUDICATION_ORIGIN_KEYS = frozenset(
    {
        "run_ref",
        "attempt_ref",
        "runner_ref",
        "result_origin",
        "job_receipt_ref",
        "report_ref",
    }
)


def _validate_origin_constraint(
    constraint: Any, *, require_run_attempt: bool = False
) -> tuple[bool, str | None]:
    if not isinstance(constraint, Mapping) or not constraint:
        return False, "adjudication_origin_invalid"
    if set(constraint) - _ADJUDICATION_ORIGIN_KEYS:
        return False, "adjudication_origin_invalid"
    non_null = 0
    for key, expected in constraint.items():
        if expected is None:
            continue
        non_null += 1
        if key == "report_ref":
            if not isinstance(expected, Mapping) or not expected:
                return False, "adjudication_origin_invalid"
        elif not isinstance(expected, str) or not expected.strip():
            return False, "adjudication_origin_invalid"
    if non_null == 0:
        return False, "adjudication_origin_invalid"
    if require_run_attempt and (
        not isinstance(constraint.get("run_ref"), str)
        or not constraint["run_ref"].strip()
        or not isinstance(constraint.get("attempt_ref"), str)
        or not constraint["attempt_ref"].strip()
    ):
        return False, "adjudication_origin_unbound"
    return True, None


def _origin_matches_constraint(
    constraint: Mapping[str, Any], failure_origin: Mapping[str, Any] | None
) -> bool:
    if not isinstance(failure_origin, Mapping):
        return False
    for key, expected in constraint.items():
        if expected is None:
            continue
        if failure_origin.get(key) != expected:
            return False
    return True


def _adjudication_revocation_signature(
    raw: Mapping[str, Any], decided_at: datetime
) -> tuple[Any, ...]:
    return (
        raw.get("scope_id"),
        raw.get("expected_check_ref"),
        raw.get("disposition"),
        _canonical_digest(raw.get("authority_ref")),
        _canonical_digest(raw.get("policy_ref")),
        decided_at.isoformat(),
    )


def _revocation_matches_active(
    revoked_entries: Sequence[tuple[tuple[Any, ...], datetime | None]],
    sig: tuple[Any, ...],
    valid_until: datetime | None,
) -> bool:
    for rev_sig, rev_valid_until in revoked_entries:
        if rev_sig != sig:
            continue
        if rev_valid_until is None or rev_valid_until == valid_until:
            return True
    return False


def _adjudication_validity_sort_key(
    item: dict[str, Any], valid_until: datetime | None
) -> tuple[int, float, str]:
    # Prefer unbounded validity first, then longest remaining valid_until, then canonical digest.
    if valid_until is None:
        return (0, 0.0, _canonical_digest(_adjudication_snapshot(item)))
    return (
        1,
        -valid_until.timestamp(),
        _canonical_digest(_adjudication_snapshot(item)),
    )


def resolve_adjudication(
    adjudications: Sequence[Mapping[str, Any]],
    *,
    result_id: str,
    as_of: datetime | str,
    scope_id: str | None = None,
    expected_check_ref: str | None = None,
    failure_origin: Mapping[str, Any] | None = None,
    authority_verifier: Callable[[Mapping[str, Any]], Any] | None = None,
    require_authority_verifier: bool = False,
    require_scope_binding: bool = False,
    require_evidence_refs: bool = False,
    require_origin_binding: bool = False,
) -> AdjudicationResolution:
    """Resolve all applicable adjudications for one failure/conflict at ``as_of``.

    Never returns on the first valid entry: every matching, effective,
    authorized adjudication is evaluated. Conflicting active dispositions,
    authorities, or policies produce ``status="conflict"`` rather than silently
    unblocking with an arbitrary winner.
    """
    if not isinstance(result_id, str) or not result_id:
        raise AuthorityError("adjudication_result_id_invalid")
    evaluated_at = _parse_datetime(as_of, "adjudication_as_of_invalid")
    if authority_verifier is not None and not callable(authority_verifier):
        raise AuthorityError("adjudication_authority_invalid")
    if require_authority_verifier and authority_verifier is None:
        return AdjudicationResolution(
            status="unresolved",
            adjudication=None,
            conflicting=(),
            ignored=(),
            reason="adjudication_authority_missing",
        )

    effective: list[tuple[dict[str, Any], tuple[Any, ...], datetime | None]] = []
    ignored: list[dict[str, Any]] = []
    revoked_entries: list[tuple[tuple[Any, ...], datetime | None]] = []

    for raw in adjudications:
        if not isinstance(raw, Mapping):
            continue
        if require_scope_binding:
            if (
                not isinstance(scope_id, str)
                or not scope_id
                or raw.get("scope_id") != scope_id
                or not isinstance(expected_check_ref, str)
                or not expected_check_ref
                or raw.get("expected_check_ref") != expected_check_ref
            ):
                continue
        else:
            if scope_id is not None and raw.get("scope_id") != scope_id:
                continue
            if (
                expected_check_ref is not None
                and raw.get("expected_check_ref") != expected_check_ref
            ):
                continue
        applies_to = raw.get("applies_to_result_ids")
        if not isinstance(applies_to, (list, tuple)) or result_id not in applies_to:
            continue

        snap = _adjudication_snapshot(raw)
        if require_evidence_refs:
            try:
                wire.parse_evidence_ref(
                    raw.get("authority_ref"), wire.EvidenceReferenceKind.BOUNDED
                )
            except wire.WireError:
                ignored.append(
                    {
                        "adjudication": snap,
                        "reason": "adjudication_authority_ref_invalid",
                    }
                )
                continue
            try:
                wire.parse_evidence_ref(
                    raw.get("policy_ref"), wire.EvidenceReferenceKind.BOUNDED
                )
            except wire.WireError:
                ignored.append(
                    {"adjudication": snap, "reason": "adjudication_policy_ref_invalid"}
                )
                continue

        has_origin_field = "applies_to_origin" in raw and (
            raw.get("applies_to_origin") is not None
        )
        if require_origin_binding and not has_origin_field:
            ignored.append(
                {"adjudication": snap, "reason": "adjudication_origin_unbound"}
            )
            continue
        if has_origin_field:
            origin_constraint = raw.get("applies_to_origin")
            origin_ok, origin_reason = _validate_origin_constraint(
                origin_constraint, require_run_attempt=require_origin_binding
            )
            if not origin_ok:
                ignored.append(
                    {
                        "adjudication": snap,
                        "reason": origin_reason or "adjudication_origin_invalid",
                    }
                )
                continue
            assert isinstance(origin_constraint, Mapping)
            if not _origin_matches_constraint(origin_constraint, failure_origin):
                ignored.append(
                    {"adjudication": snap, "reason": "adjudication_origin_mismatch"}
                )
                continue

        disposition = raw.get("disposition")
        if type(disposition) is not str or disposition not in ADJUDICATION_DISPOSITIONS:
            ignored.append(
                {"adjudication": snap, "reason": "adjudication_disposition_invalid"}
            )
            continue

        try:
            decided_at = _parse_datetime(
                raw.get("decided_at"), "adjudication_decided_at_invalid"
            )
            valid_until = _parse_optional_datetime(
                raw.get("valid_until"), "adjudication_valid_until_invalid"
            )
            revoked_at = _parse_optional_datetime(
                raw.get("revoked_at"), "adjudication_revoked_at_invalid"
            )
        except AuthorityError as error:
            ignored.append({"adjudication": snap, "reason": error.code})
            continue

        sig = _adjudication_revocation_signature(raw, decided_at)
        if valid_until is not None and valid_until < decided_at:
            ignored.append(
                {"adjudication": snap, "reason": "adjudication_window_invalid"}
            )
            continue
        if decided_at > evaluated_at:
            ignored.append(
                {"adjudication": snap, "reason": "adjudication_not_yet_effective"}
            )
            continue
        if revoked_at is not None:
            if revoked_at < decided_at:
                ignored.append(
                    {
                        "adjudication": snap,
                        "reason": "adjudication_revocation_window_invalid",
                    }
                )
                continue
            if revoked_at > evaluated_at:
                ignored.append(
                    {
                        "adjudication": snap,
                        "reason": "adjudication_revocation_not_yet_effective",
                    }
                )
                continue
        elif valid_until is not None and valid_until < evaluated_at:
            ignored.append({"adjudication": snap, "reason": "adjudication_expired"})
            continue

        if authority_verifier is not None:
            request = bind_authority_request(
                "adjudication_authority",
                subject_ref=result_id,
                scope_ref=scope_id,
                evaluated_at=evaluated_at.isoformat(),
                context={
                    "scope_id": scope_id,
                    "expected_check_ref": expected_check_ref,
                    "result_id": result_id,
                    "as_of": evaluated_at.isoformat(),
                    "failure_origin": (
                        _snapshot_context_value(dict(failure_origin))
                        if isinstance(failure_origin, Mapping)
                        else None
                    ),
                    "adjudication": snap,
                },
            )
            decision = validate_authority_decision(
                authority_verifier,
                request,
                allow_bool=True,
                invalid_authority_code="adjudication_authority_invalid",
                rejected_reason="adjudication_authority_rejected",
                error_reason="adjudication_authority_error",
            )
            if decision.status != "accepted":
                ignored.append(
                    {
                        "adjudication": snap,
                        "reason": decision.reason or "adjudication_authority_rejected",
                    }
                )
                continue

        if revoked_at is not None:
            revoked_entries.append((sig, valid_until))
            ignored.append({"adjudication": snap, "reason": "adjudication_revoked"})
            continue

        effective.append((dict(raw), sig, valid_until))

    active_effective: list[tuple[dict[str, Any], datetime | None]] = []
    for item, sig, valid_until in effective:
        if _revocation_matches_active(revoked_entries, sig, valid_until):
            ignored.append(
                {
                    "adjudication": _adjudication_snapshot(item),
                    "reason": "adjudication_revoked",
                }
            )
            continue
        active_effective.append((item, valid_until))

    if not active_effective:
        return AdjudicationResolution(
            status="unresolved",
            adjudication=None,
            adjudications=(),
            conflicting=(),
            ignored=tuple(ignored),
            reason=(ignored[0]["reason"] if ignored else "no_applicable_adjudication"),
        )

    resolving = [
        (item, valid_until)
        for item, valid_until in active_effective
        if item["disposition"] != "unresolved"
    ]
    if not resolving:
        return AdjudicationResolution(
            status="unresolved",
            adjudication=None,
            adjudications=(),
            conflicting=(),
            ignored=(
                *ignored,
                *(
                    {
                        "adjudication": _adjudication_snapshot(item),
                        "reason": "adjudication_unresolved",
                    }
                    for item, _ in active_effective
                ),
            ),
            reason="adjudication_unresolved",
        )

    distinct_decisions = {
        (
            item["disposition"],
            _canonical_digest(item.get("authority_ref")),
            _canonical_digest(item.get("policy_ref")),
        )
        for item, _ in active_effective
    }
    if len(distinct_decisions) > 1:
        ordered_conflicts = sorted(
            (_adjudication_snapshot(item) for item, _ in active_effective),
            key=_canonical_digest,
        )
        return AdjudicationResolution(
            status="conflict",
            adjudication=None,
            adjudications=(),
            conflicting=tuple(ordered_conflicts),
            ignored=tuple(ignored),
            reason="adjudication_conflict",
        )

    ordered_resolving = sorted(
        resolving,
        key=lambda pair: _adjudication_validity_sort_key(pair[0], pair[1]),
    )
    return AdjudicationResolution(
        status="resolved",
        adjudication=dict(ordered_resolving[0][0]),
        adjudications=tuple(dict(item) for item, _ in ordered_resolving),
        conflicting=(),
        ignored=tuple(ignored),
        reason=None,
    )
