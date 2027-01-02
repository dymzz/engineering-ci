"""#61 R1 Required Assessment for one staged Action x Target x Phase scope.

This module is the #61 consumer of the complete Required Obligations universe
produced by the authorized Profile/Expected path (#66-B2), the #66-B Expected v2
Check projection, the #66-C structural reconciliation receipt, the #63 trusted
admission projection and genuine non-check evidence from domain verifiers.

It performs one immutable, phase-scoped judgement. It does **not**:

- enumerate policy obligations or re-derive a Profile (that is #66-B2);
- admit trusted evidence, authenticate issuers or prove historical reuse
  (that is #63);
- rebuild structural Binding/Reconciliation (that is #66-C);
- execute checks, publish a GitHub Check, read Rulesets or authorize a Release
  (those are #61 R2-R5).

Four facts are kept independent, because they have different owners:

``verification.authority``
    The current Profile/approval source is verified, effective at the
    assessment time and not revoked.
``verification.check_domain``
    The Expected v2 Check domain is complete and bound to the same scope.
``verification.obligations_universe``
    The authorized universe closes the current Action/Target/Phase/Ref scope and
    enumerates every current Required obligation.
``verification.evidence_satisfaction``
    Every current-due Required obligation has genuine satisfying evidence.

A gate passes only when all four facts hold. Missing, failed, skipped,
cancelled, conflicting, out-of-scope or unverifiable required evidence is never
promoted by a matched structural receipt, a local PASS or a partial coverage
entry.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re

from . import admission as evidence_admission
from . import expected_checks, reconciliation
from .authority import records as authority_records
from .identity import time as identity_time
from .identity import wire
from .planning import view as planning_view

UNIVERSE_KIND = "engineering-ci-required-obligations"
UNIVERSE_VERSION = 1
ADMISSION_KIND = evidence_admission.ADMISSION_KIND
ADMISSION_VERSION = 1
MIXED_ADMISSION_VERSION = evidence_admission.MIXED_GATE_PROJECTION_VERSION
SUPPORTED_ADMISSION_VERSIONS = frozenset({ADMISSION_VERSION, MIXED_ADMISSION_VERSION})
NON_CHECK_EVIDENCE_KIND = "engineering-ci-non-check-evidence"
NON_CHECK_EVIDENCE_VERSION = 1
ASSESSMENT_KIND = "engineering-ci-required-assessment"
ASSESSMENT_VERSION = 1
ADMISSION_PHASE = evidence_admission.GATE_PROJECTION_PHASE

OBLIGATION_KINDS = frozenset({"check", "non_check"})
APPLICABILITIES = frozenset({"required", "not_applicable", "not_yet_due"})
INSTANCE_STATUSES = frozenset(
    {"satisfied", "not_applicable", "not_yet_due", "unmet", "unverified"}
)
ADMISSION_STATUSES = frozenset({"admitted", "rejected", "unverified"})
SOURCE_KINDS = frozenset({"current_run", "historical_reuse"})
FAILURE_KINDS = frozenset({"native_failure", "conflict"})
ADJUDICATION_DISPOSITIONS = frozenset(
    {"failure_superseded", "conflict_resolved", "unresolved"}
)
AUTHORITY_STATUSES = frozenset({"verified", "unverified"})
CLOSURE_STATUSES = frozenset({"closed", "incomplete", "unverified"})
UNIVERSE_STATUSES = frozenset({"complete", "incomplete", "unknown"})
NON_CHECK_RESULTS = frozenset({"satisfied", "unmet", "unverified"})
GATE_STATUSES = frozenset({"passed", "blocked"})
FACT_STATUSES = frozenset({"verified", "unverified"})
EVIDENCE_FACT_STATUSES = frozenset({"satisfied", "unsatisfied"})
INAPPLICABLE_CHECK_STATES = frozenset({"not_applicable", "no_changes", "no_tests"})
CANDIDATE_IDENTITY_FIELDS = (
    "commit",
    "tree",
    "artifact_digest",
    "source_digest",
)
_EXPECTED_ENTRY_FIELDS = (
    "name",
    "check_id",
    "definition_version",
    "definition_status",
    "event_ref",
    "selection_rule_ref",
    "rule_ref",
    "rule_status",
    "profile_ref",
    "applicability",
    "policy_status",
    "source_ref",
    "input_refs",
    "baseline_ref",
)
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class RequiredAssessmentError(ValueError):
    """A malformed, mismatched or incoherent Required Assessment input.

    ``code`` is the stable public reason. ``native_code`` preserves an
    underlying Expected/Reconciliation rejection where one caused this error.
    """

    def __init__(self, code, *, native_code=None):
        self.code = code
        self.native_code = native_code
        super().__init__(code)


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _dedupe(values):
    seen = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _text(value, code):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or any(character in value for character in "\0\r\n")
    ):
        raise RequiredAssessmentError(code)
    return value


def _optional_text(value, code):
    if value is None:
        return None
    return _text(value, code)


def _flag(value, code):
    if type(value) is not bool:
        raise RequiredAssessmentError(code)
    return value


def _is_exact_version(value, expected):
    return type(value) is int and value == expected


def _internal_ref(value, code):
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise RequiredAssessmentError(code)
    return value


def _optional_internal_ref(value, code):
    if value is None:
        return None
    return _internal_ref(value, code)


def _evidence_ref(value, code, *, allow_prefix=False):
    kind = (
        wire.EvidenceReferenceKind.BOUNDED_OR_PREFIXED
        if allow_prefix
        else wire.EvidenceReferenceKind.BOUNDED
    )
    try:
        wire.parse_evidence_ref(value, kind)
    except wire.WireError as error:
        raise RequiredAssessmentError(code) from error
    return dict(value)


def _optional_evidence_ref(value, code, *, allow_prefix=False):
    if value is None:
        return None
    return _evidence_ref(value, code, allow_prefix=allow_prefix)


def _datetime(value, code):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise RequiredAssessmentError(code)
    try:
        return identity_time.parse_instant(value).utc
    except (TypeError, ValueError):
        raise RequiredAssessmentError(code) from None


def _optional_datetime(value, code):
    if value is None:
        return None
    return _datetime(value, code)


def _obligation_ref(value, code):
    if isinstance(value, str):
        return _text(value, code)
    if isinstance(value, dict) and value:
        return dict(value)
    raise RequiredAssessmentError(code)


def obligation_instance_ref(obligation):
    """Canonical identity for one Required Obligation instance.

    A Check obligation instance is identified by the #63 key
    ``(scope_id, expected_check_ref)``; this identity only distinguishes the
    policy obligation instance across Target/Ref, Action, Phase and Candidate
    identity. The same ``obligation_ref`` in another scope or phase is a
    different instance and must never be merged.
    """
    record = {
        "obligation_ref": obligation.get("obligation_ref"),
        "kind": obligation.get("kind"),
        "target_ref": obligation.get("target_ref"),
        "action": obligation.get("action"),
        "phase": obligation.get("phase"),
        "candidate_digest": obligation.get("candidate_digest"),
        "source_digest": obligation.get("source_digest"),
    }
    return _digest(record)


def _select_expected_scope(expected, ref_scope_id):
    """Return one single-Ref Expected v2 scope, never the aggregate container."""
    return planning_view.select_expected_scope(
        expected,
        ref_scope_id,
        require_v2=True,
        error_type=RequiredAssessmentError,
    )


def _verify_expected_scope(scope):
    """Recompute the Expected identities and refuse tampered projections."""

    def _validate_profile(profile):
        try:
            expected_checks.validate_effective_profile(profile)
        except expected_checks.ExpectedError as error:
            raise RequiredAssessmentError(
                "expected_profile_invalid", native_code=error.code
            ) from None

    return planning_view.verify_expected_scope(
        scope,
        require_v2=True,
        validate_profile_fn=_validate_profile,
        validate_rule_ref_fn=lambda rule_ref: _evidence_ref(
            rule_ref, "expected_rule_ref_invalid", allow_prefix=True
        ),
        error_type=RequiredAssessmentError,
    )


def _normalize_profile(universe):
    profile = universe.get("profile")
    if not isinstance(profile, dict):
        raise RequiredAssessmentError("universe_profile_invalid")
    profile_ref = profile.get("profile_ref")
    if (
        not isinstance(profile_ref, dict)
        or not isinstance(profile_ref.get("name"), str)
        or not profile_ref["name"]
        or not isinstance(profile_ref.get("version"), str)
        or not profile_ref["version"]
    ):
        raise RequiredAssessmentError("universe_profile_invalid")
    return {
        "profile_ref": dict(profile_ref),
        "profile_revision": _text(
            profile.get("profile_revision"), "universe_profile_invalid"
        ),
        "approval_source": _text(
            profile.get("approval_source"), "universe_profile_invalid"
        ),
        "profile_sha256": _internal_ref(
            profile.get("profile_sha256"), "universe_profile_invalid"
        ),
        "approval_digest": _internal_ref(
            profile.get("approval_digest"), "universe_profile_invalid"
        ),
    }


def _normalize_authority(authority):
    if not isinstance(authority, dict):
        raise RequiredAssessmentError("universe_authority_invalid")
    status = authority.get("status")
    if status not in AUTHORITY_STATUSES:
        raise RequiredAssessmentError("universe_authority_invalid")
    effective_at = _datetime(
        authority.get("effective_at"), "universe_authority_invalid"
    )
    valid_from = _optional_datetime(
        authority.get("valid_from"), "universe_authority_invalid"
    )
    valid_until = _optional_datetime(
        authority.get("valid_until"), "universe_authority_invalid"
    )
    if valid_from is not None and valid_from > effective_at:
        raise RequiredAssessmentError("universe_authority_invalid")
    if valid_until is not None and valid_until < (valid_from or effective_at):
        raise RequiredAssessmentError("universe_authority_invalid")
    evaluated_at = _datetime(
        authority.get("evaluated_at"), "universe_authority_invalid"
    )
    if evaluated_at < effective_at or (
        valid_from is not None and evaluated_at < valid_from
    ):
        raise RequiredAssessmentError("universe_authority_invalid")
    return {
        "status": status,
        "source_ref": _evidence_ref(
            authority.get("source_ref"), "universe_authority_invalid"
        ),
        "approved_at": _datetime(
            authority.get("approved_at"), "universe_authority_invalid"
        ),
        "effective_at": effective_at,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "revoked_at": _optional_datetime(
            authority.get("revoked_at"), "universe_authority_invalid"
        ),
        "evaluated_at": evaluated_at,
    }


def _normalize_governance(governance):
    if not isinstance(governance, dict):
        raise RequiredAssessmentError("universe_governance_invalid")
    closure_status = governance.get("closure_status")
    if closure_status not in CLOSURE_STATUSES:
        raise RequiredAssessmentError("universe_governance_invalid")
    domains = governance.get("delegation_domains", [])
    if not isinstance(domains, list):
        raise RequiredAssessmentError("universe_governance_invalid")
    normalized_domains = []
    for domain in domains:
        if not isinstance(domain, dict):
            raise RequiredAssessmentError("universe_governance_invalid")
        included = _flag(domain.get("included"), "universe_governance_invalid")
        domain_closure = domain.get("closure_status")
        if domain_closure not in CLOSURE_STATUSES:
            raise RequiredAssessmentError("universe_governance_invalid")
        normalized_domains.append(
            {
                "domain_ref": _evidence_ref(
                    domain.get("domain_ref"), "universe_governance_invalid"
                ),
                "authority_ref": _evidence_ref(
                    domain.get("authority_ref"), "universe_governance_invalid"
                ),
                "included": included,
                "closure_status": domain_closure,
            }
        )
    for key in ("inheritance", "exclusions"):
        values = governance.get(key, [])
        if not isinstance(values, list):
            raise RequiredAssessmentError("universe_governance_invalid")
        for value in values:
            _evidence_ref(value, "universe_governance_invalid")
    return {
        "closure_status": closure_status,
        "closure_ref": _evidence_ref(
            governance.get("closure_ref"), "universe_governance_invalid"
        ),
        "scope": _optional_text(governance.get("scope"), "universe_governance_invalid"),
        "delegation_domains": normalized_domains,
        "inheritance": list(governance.get("inheritance", [])),
        "exclusions": list(governance.get("exclusions", [])),
    }


def _normalize_candidate(candidate):
    if candidate is None:
        return None
    if not isinstance(candidate, dict):
        raise RequiredAssessmentError("universe_evaluation_invalid")
    normalized = {}
    for key in CANDIDATE_IDENTITY_FIELDS:
        value = candidate.get(key)
        if value is not None:
            normalized[key] = _text(value, "universe_evaluation_invalid")
    if not normalized:
        raise RequiredAssessmentError("universe_evaluation_invalid")
    return normalized


def _normalize_phase_order(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RequiredAssessmentError("universe_evaluation_invalid")
    phases = value.get("phases")
    if not isinstance(phases, list) or not phases:
        raise RequiredAssessmentError("universe_evaluation_invalid")
    normalized = []
    for phase in phases:
        item = _text(phase, "universe_evaluation_invalid")
        if item in normalized:
            raise RequiredAssessmentError("universe_evaluation_invalid")
        normalized.append(item)
    return {
        "ref": _evidence_ref(value.get("ref"), "universe_evaluation_invalid"),
        "phases": normalized,
    }


def _normalize_evaluation(evaluation):
    if not isinstance(evaluation, dict):
        raise RequiredAssessmentError("universe_evaluation_invalid")
    refs = evaluation.get("refs")
    if not isinstance(refs, list) or not refs:
        raise RequiredAssessmentError("universe_evaluation_invalid")
    normalized_refs = []
    for ref in refs:
        if not isinstance(ref, dict):
            raise RequiredAssessmentError("universe_evaluation_invalid")
        normalized_refs.append(
            {
                "target_ref": _text(
                    ref.get("target_ref"), "universe_evaluation_invalid"
                ),
                "ref_action": _text(
                    ref.get("ref_action"), "universe_evaluation_invalid"
                ),
            }
        )
    return {
        "context": _text(evaluation.get("context"), "universe_evaluation_invalid"),
        "action": _text(evaluation.get("action"), "universe_evaluation_invalid"),
        "target": _text(evaluation.get("target"), "universe_evaluation_invalid"),
        "phase": _text(evaluation.get("phase"), "universe_evaluation_invalid"),
        "phase_order": _normalize_phase_order(evaluation.get("phase_order")),
        "refs": normalized_refs,
        "candidate": _normalize_candidate(evaluation.get("candidate")),
        "evaluated_at": _datetime(
            evaluation.get("evaluated_at"), "universe_evaluation_invalid"
        ),
    }


def _normalize_check_domain(check_domain):
    if not isinstance(check_domain, dict):
        raise RequiredAssessmentError("universe_check_domain_invalid")
    status = check_domain.get("status")
    if status not in expected_checks.STATUSES:
        raise RequiredAssessmentError("universe_check_domain_invalid")
    return {
        "scope_id": _internal_ref(
            check_domain.get("scope_id"), "universe_check_domain_invalid"
        ),
        "expected_set_ref": _internal_ref(
            check_domain.get("expected_set_ref"), "universe_check_domain_invalid"
        ),
        "status": status,
        "consumer_completeness": _optional_text(
            check_domain.get("consumer_completeness"),
            "universe_check_domain_invalid",
        ),
    }


def _normalize_applicability_authorization(value):
    """Normalize a controlled Non-Check inapplicability authorization.

    Target/Action/Phase alone never authorize reuse across Obligation or
    Candidate instances. The fact must bind either the canonical
    ``obligation_instance_ref`` or an explicit ``obligation_ref`` (and, when
    the obligation declares Candidate/Source digests, those digests too).
    Missing instance identity is not a wildcard.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RequiredAssessmentError("universe_obligation_invalid")
    scope = value.get("scope")
    if not isinstance(scope, dict):
        raise RequiredAssessmentError("universe_obligation_invalid")
    obligation_ref = scope.get("obligation_ref")
    if obligation_ref is not None:
        obligation_ref = _obligation_ref(obligation_ref, "universe_obligation_invalid")
    record = {
        "authority_ref": _evidence_ref(
            value.get("authority_ref"), "universe_obligation_invalid"
        ),
        "rule_ref": _evidence_ref(value.get("rule_ref"), "universe_obligation_invalid"),
        "scope": {
            "target_ref": _text(scope.get("target_ref"), "universe_obligation_invalid"),
            "action": _text(scope.get("action"), "universe_obligation_invalid"),
            "phase": _optional_text(scope.get("phase"), "universe_obligation_invalid"),
            "obligation_ref": obligation_ref,
            "candidate_digest": _optional_internal_ref(
                scope.get("candidate_digest"), "universe_obligation_invalid"
            ),
            "source_digest": _optional_internal_ref(
                scope.get("source_digest"), "universe_obligation_invalid"
            ),
        },
        "obligation_instance_ref": _optional_internal_ref(
            value.get("obligation_instance_ref"), "universe_obligation_invalid"
        ),
        "valid_from": _optional_datetime(
            value.get("valid_from"), "universe_obligation_invalid"
        ),
        "valid_until": _optional_datetime(
            value.get("valid_until"), "universe_obligation_invalid"
        ),
        "revoked_at": _optional_datetime(
            value.get("revoked_at"), "universe_obligation_invalid"
        ),
    }
    if (
        record["valid_from"] is not None
        and record["valid_until"] is not None
        and record["valid_until"] < record["valid_from"]
    ):
        raise RequiredAssessmentError("universe_obligation_invalid")
    return record


def _normalize_obligation(obligation):
    if not isinstance(obligation, dict):
        raise RequiredAssessmentError("universe_obligation_invalid")
    kind = obligation.get("kind")
    if kind not in OBLIGATION_KINDS:
        raise RequiredAssessmentError("universe_obligation_invalid")
    applicability = obligation.get("applicability")
    if applicability not in APPLICABILITIES:
        raise RequiredAssessmentError("universe_obligation_invalid")
    record = {
        "obligation_ref": _obligation_ref(
            obligation.get("obligation_ref"), "universe_obligation_invalid"
        ),
        "kind": kind,
        "target_ref": _text(
            obligation.get("target_ref"), "universe_obligation_invalid"
        ),
        "action": _text(obligation.get("action"), "universe_obligation_invalid"),
        "phase": _optional_text(obligation.get("phase"), "universe_obligation_invalid"),
        "candidate_digest": _optional_internal_ref(
            obligation.get("candidate_digest"), "universe_obligation_invalid"
        ),
        "source_digest": _optional_internal_ref(
            obligation.get("source_digest"), "universe_obligation_invalid"
        ),
        "applicability": applicability,
        "reason": _optional_text(
            obligation.get("reason"), "universe_obligation_invalid"
        ),
        "basis_ref": _optional_evidence_ref(
            obligation.get("applicability_basis_ref"),
            "universe_obligation_invalid",
        ),
        "applicability_authorization": _normalize_applicability_authorization(
            obligation.get("applicability_authorization")
        ),
        "due_phase": _optional_text(
            obligation.get("due_phase"), "universe_obligation_invalid"
        ),
        "due_at": _optional_datetime(
            obligation.get("due_at"), "universe_obligation_invalid"
        ),
        "expected_check_refs": [],
        "check_names": [],
        "required_subject_fields": [],
        "verifier_ref": None,
        "verifier_authorization_ref": None,
        "verification_rule_ref": None,
    }
    subject_fields = obligation.get("required_subject_fields", [])
    if not isinstance(subject_fields, list):
        raise RequiredAssessmentError("universe_obligation_invalid")
    for field in subject_fields:
        value = _text(field, "universe_obligation_invalid")
        if (
            value not in CANDIDATE_IDENTITY_FIELDS
            or value in record["required_subject_fields"]
        ):
            raise RequiredAssessmentError("universe_obligation_invalid")
        record["required_subject_fields"].append(value)
    refs = obligation.get("expected_check_refs", [])
    if not isinstance(refs, list):
        raise RequiredAssessmentError("universe_obligation_invalid")
    seen = set()
    for ref in refs:
        value = _internal_ref(ref, "universe_obligation_invalid")
        if value not in seen:
            seen.add(value)
            record["expected_check_refs"].append(value)
    names = obligation.get("check_names", [])
    if not isinstance(names, list):
        raise RequiredAssessmentError("universe_obligation_invalid")
    record["check_names"] = [
        _text(name, "universe_obligation_invalid") for name in names
    ]
    if kind == "check":
        if not record["expected_check_refs"] or record["required_subject_fields"]:
            raise RequiredAssessmentError("universe_obligation_invalid")
    else:
        if record["expected_check_refs"]:
            raise RequiredAssessmentError("universe_obligation_invalid")
        record["verifier_ref"] = _optional_evidence_ref(
            obligation.get("verifier_ref"), "universe_obligation_invalid"
        )
        record["verifier_authorization_ref"] = _optional_evidence_ref(
            obligation.get("verifier_authorization_ref"),
            "universe_obligation_invalid",
        )
        record["verification_rule_ref"] = _optional_evidence_ref(
            obligation.get("verification_rule_ref"), "universe_obligation_invalid"
        )
    record["instance_ref"] = obligation_instance_ref(record)
    return record


def _validate_universe(universe):
    """Validate shape/digests and normalize the authorized universe projection."""
    if not isinstance(universe, dict):
        raise RequiredAssessmentError("universe_invalid")
    if universe.get("kind") != UNIVERSE_KIND:
        raise RequiredAssessmentError("universe_kind_invalid")
    if not _is_exact_version(universe.get("schema_version"), UNIVERSE_VERSION):
        raise RequiredAssessmentError("universe_schema_unsupported")
    normalized = {
        "profile": _normalize_profile(universe),
        "authority": _normalize_authority(universe.get("authority")),
        "governance_domain": _normalize_governance(universe.get("governance_domain")),
        "evaluation": _normalize_evaluation(universe.get("evaluation")),
        "check_domain": _normalize_check_domain(universe.get("check_domain")),
        "contract_sample": _flag(
            universe.get("contract_sample", False), "universe_invalid"
        ),
    }
    status = universe.get("universe_status")
    if status not in UNIVERSE_STATUSES:
        raise RequiredAssessmentError("universe_invalid")
    normalized["universe_status"] = status
    normalized["reason"] = _optional_text(universe.get("reason"), "universe_invalid")
    obligations = universe.get("obligations")
    if not isinstance(obligations, list):
        raise RequiredAssessmentError("universe_invalid")
    normalized_obligations = []
    seen = set()
    for obligation in obligations:
        record = _normalize_obligation(obligation)
        if record["instance_ref"] in seen:
            raise RequiredAssessmentError("universe_obligation_duplicate")
        seen.add(record["instance_ref"])
        normalized_obligations.append(record)
    normalized["obligations"] = normalized_obligations
    stored_ref = _internal_ref(universe.get("universe_ref"), "universe_ref_invalid")
    payload = {key: value for key, value in universe.items() if key != "universe_ref"}
    if _digest(payload) != stored_ref:
        raise RequiredAssessmentError("universe_ref_mismatch")
    normalized["universe_ref"] = stored_ref
    return normalized


def _phase_is_current(obligation, current_phase):
    return obligation["phase"] is None or obligation["phase"] == current_phase


def _phase_position(phase, current_phase, phase_order):
    """Classify a declared phase against the authorized phase order.

    A different phase is not automatically a future phase: without an
    authorized order proving the relative position, the result is ``unknown``
    and the caller must fail closed instead of deferring the obligation.
    """
    if phase is None or phase == current_phase:
        return "current"
    if phase_order is None:
        return "unknown"
    phases = phase_order["phases"]
    if current_phase not in phases or phase not in phases:
        return "unknown"
    if phases.index(phase) > phases.index(current_phase):
        return "future"
    return "past"


def _normalized_source_digest(value):
    if not isinstance(value, str) or not value:
        return None
    if _SHA256_REF_RE.fullmatch(value):
        return value
    if _SHA256_RE.fullmatch(value):
        return "sha256:" + value
    return None


def _expected_event_refs(event_ref):
    refs = set()
    for key in ("base_ref", "head_ref", "remote_ref", "local_ref"):
        value = event_ref.get(key)
        if isinstance(value, str) and value:
            refs.add(value)
    references = event_ref.get("references")
    if isinstance(references, list):
        for ref in references:
            if not isinstance(ref, dict):
                continue
            for key in ("remote_ref", "local_ref"):
                value = ref.get(key)
                if isinstance(value, str) and value:
                    refs.add(value)
    return refs


def _target_in_scope(target, patterns):
    for pattern in patterns:
        if pattern == target:
            return True
        if (
            isinstance(pattern, str)
            and pattern.endswith("/*")
            and target.startswith(pattern[:-1])
        ):
            return True
    return False


def _scope_ref_binding(scope):
    """The actual (target_ref, ref_action) scope of the selected Expected scope."""
    if scope.get("per_ref"):
        ref_meta = scope.get("ref") or {}
        return (
            ref_meta.get("remote_ref")
            or ref_meta.get("local_ref")
            or ref_meta.get("source_ref"),
            ref_meta.get("ref_action"),
        )
    event = scope["event_ref"]
    return event.get("base_ref") or event.get("head_ref"), event.get("ref_action")


def _authorized_check_waivers(scope):
    """Recompute the authorized (check_name, obligation_ref) waiver map.

    This reuses the existing #66-B2 EffectiveProfile waiver evaluation for the
    actual Target/Action/Phase scope; R1 does not invent a parallel policy.
    """
    target_ref, ref_action = _scope_ref_binding(scope)
    try:
        *_, waivers, _ = expected_checks._parse_profile_obligations(
            scope["effective_profile"],
            hygiene_rule=scope.get("hygiene_rule_ref"),
            sources_rule=scope.get("sources_rule_ref"),
            selection_rule=scope.get("selection_rule_ref"),
            weaver_rule=scope.get("selection_rule_ref"),
            target_ref=target_ref,
            ref_action=ref_action,
        )
    except expected_checks.ExpectedError as error:
        raise RequiredAssessmentError(
            "expected_profile_invalid", native_code=error.code
        ) from None
    return waivers


def _candidate_digest_matches(obligation, candidate):
    """Compare ``obligation['candidate_digest']`` against typed candidate identity domains.

    Never lets a ``source_digest``-only value impersonate a ``candidate_digest``.
    When the obligation explicitly declares ``artifact_digest`` in
    ``required_subject_fields`` and the candidate carries ``artifact_digest``,
    requires that exact domain to match.
    """
    digest = obligation.get("candidate_digest")
    if digest is None:
        return True
    if not candidate:
        return False
    req_fields = set(obligation.get("required_subject_fields") or ())
    if "artifact_digest" in req_fields and candidate.get("artifact_digest") is not None:
        return candidate.get("artifact_digest") == digest
    candidate_domain_values = [
        candidate.get(field)
        for field in ("artifact_digest", "commit", "tree")
        if candidate.get(field) is not None
    ]
    return digest in candidate_domain_values


def _cross_check_universe(universe, scope, checks):
    """Cross-check the universe against the Expected Check domain.

    Returns stable reason codes for semantic gaps in the supplied universe.
    These fail closed but never erase an independently proven per-Check fact.
    """
    reasons = []
    profile = scope["effective_profile"]
    profile_binding = {
        "profile_ref": profile.get("profile_ref"),
        "profile_revision": profile.get("profile_revision"),
        "approval_source": profile.get("approval_source"),
        "profile_sha256": profile.get("profile_sha256"),
        "approval_digest": (profile.get("approval_binding") or {}).get(
            "approval_digest"
        ),
    }
    if universe["profile"] != profile_binding:
        reasons.append("profile_binding_mismatch")
    check_domain = universe["check_domain"]
    if check_domain["scope_id"] != scope["scope_id"]:
        reasons.append("check_domain_scope_mismatch")
    if check_domain["expected_set_ref"] != scope["expected_set_ref"]:
        reasons.append("check_domain_expected_set_mismatch")
    if check_domain["status"] != scope["status"]:
        reasons.append("check_domain_status_mismatch")
    declared = check_domain.get("consumer_completeness")
    if (
        declared is not None
        and scope.get("consumer_completeness") is not None
        and declared != scope["consumer_completeness"]
    ):
        reasons.append("check_domain_completeness_mismatch")

    evaluation = universe["evaluation"]
    refs = {item["target_ref"] for item in evaluation["refs"]}
    candidate = evaluation.get("candidate") or {}
    candidate_values = set(candidate.values())
    expected_refs = {entry["expected_check_ref"]: entry for entry in checks}
    current_phase = evaluation["phase"]

    # Bind the evaluation input to the authorized Profile, Expected Event and
    # checked Source. A self-consistent hash over a different evaluation scope
    # is not the same evaluation.
    if evaluation["context"] != profile.get("context"):
        reasons.append("evaluation_context_mismatch")
    if evaluation["action"] != profile.get("action"):
        reasons.append("evaluation_action_mismatch")
    targets = profile.get("targets")
    if evaluation["target"] != profile.get("target") or (
        isinstance(targets, list)
        and targets
        and not _target_in_scope(evaluation["target"], targets)
    ):
        reasons.append("evaluation_target_mismatch")
    if profile.get("phase") is not None and evaluation["phase"] != profile["phase"]:
        reasons.append("evaluation_phase_mismatch")
    event_refs = _expected_event_refs(scope["event_ref"])
    if event_refs:
        for item in evaluation["refs"]:
            if item["target_ref"] not in event_refs:
                reasons.append("evaluation_ref_not_in_expected_event")
    event_action = scope["event_ref"].get("ref_action")
    if event_action is not None:
        for item in evaluation["refs"]:
            if item["ref_action"] != event_action:
                reasons.append("evaluation_ref_action_mismatch")
    scope_target_ref, scope_ref_action = _scope_ref_binding(scope)
    if scope.get("per_ref"):
        exact = [
            item
            for item in evaluation["refs"]
            if item["target_ref"] == scope_target_ref
            and item["ref_action"] == scope_ref_action
        ]
        target_matches = [
            item
            for item in evaluation["refs"]
            if item["target_ref"] == scope_target_ref
        ]
        if len(evaluation["refs"]) != 1 or len(exact) != 1:
            reasons.append(
                "evaluation_ref_action_mismatch"
                if target_matches and not exact
                else "evaluation_ref_scope_mismatch"
            )
    expected_source_digest = _normalized_source_digest(
        scope["source_ref"].get("content_digest")
    )

    # Membership/closure is reconciled against the authorized Profile's
    # Action x Target x Phase applicable scope (_obligation_matches_scope):
    # only obligations explicitly scoped by Profile to a provably future phase
    # may appear as future-only in the universe without a current-phase
    # instance. An obligation covering the current phase (including one with no
    # phases[] restriction) cannot be satisfied solely by a future instance.
    phase_order = evaluation.get("phase_order")
    profile_current_check_keys = set()
    profile_current_non_check_keys = set()
    profile_other_phase_check_keys = set()
    profile_other_phase_non_check_keys = set()
    for raw_ob in profile.get("required_obligations", ()):
        if not isinstance(raw_ob, dict) or raw_ob.get("obligation_ref") is None:
            continue
        ob_key = _canonical(raw_ob["obligation_ref"])
        ob_kind = raw_ob.get("kind", "check")
        if expected_checks._obligation_matches_scope(
            raw_ob,
            target_ref=scope_target_ref,
            ref_action=scope_ref_action,
            phase=current_phase,
        ):
            if ob_kind == "non_check":
                profile_current_non_check_keys.add(ob_key)
            else:
                profile_current_check_keys.add(ob_key)
        elif isinstance(raw_ob.get("phases"), list) and any(
            expected_checks._obligation_matches_scope(
                raw_ob,
                target_ref=scope_target_ref,
                ref_action=scope_ref_action,
                phase=declared_phase,
            )
            and _phase_position(declared_phase, current_phase, phase_order) == "future"
            for declared_phase in raw_ob["phases"]
        ):
            if ob_kind == "non_check":
                profile_other_phase_non_check_keys.add(ob_key)
            else:
                profile_other_phase_check_keys.add(ob_key)
    profile_future_only_check_keys = (
        profile_other_phase_check_keys - profile_current_check_keys
    )
    profile_future_only_non_check_keys = (
        profile_other_phase_non_check_keys - profile_current_non_check_keys
    )

    required_by_ref = {
        ref: {_canonical(value) for value in entry.get("required_by_obligations") or ()}
        for ref, entry in expected_refs.items()
    }
    universe_associations = {}
    current_universe_associations = {}
    universe_non_check_keys = set()
    current_universe_non_check_keys = set()
    non_check_expected_keys = {
        _canonical(item.get("obligation_ref"))
        for item in scope["non_check_obligations"]
        if isinstance(item, dict) and item.get("status") == "required"
    }
    for obligation in universe["obligations"]:
        if obligation["target_ref"] not in refs:
            reasons.append("obligation_target_out_of_scope")
        if obligation["action"] != evaluation["action"]:
            reasons.append("obligation_action_out_of_scope")
        if obligation["candidate_digest"] is not None:
            if not candidate_values:
                reasons.append("obligation_candidate_identity_missing")
            elif not _candidate_digest_matches(obligation, candidate):
                reasons.append("obligation_candidate_out_of_scope")
        if obligation["source_digest"] is not None:
            candidate_source = candidate.get("source_digest")
            if expected_source_digest is None or candidate_source is None:
                reasons.append("obligation_source_identity_missing")
            elif (
                obligation["source_digest"] != candidate_source
                or obligation["source_digest"] != expected_source_digest
            ):
                reasons.append("obligation_source_out_of_scope")
        current = _phase_is_current(obligation, current_phase)
        if obligation["kind"] == "check":
            key = _canonical(obligation["obligation_ref"])
            for ref in obligation["expected_check_refs"]:
                entry = expected_refs.get(ref)
                if entry is None:
                    # Only a current Required Check instance must exist in this
                    # Expected domain; a future/inapplicable instance may fall
                    # outside the current projection.
                    if current and obligation["applicability"] == "required":
                        reasons.append("universe_check_instance_unknown")
                    continue
                universe_associations.setdefault(ref, set()).add(key)
                if current:
                    current_universe_associations.setdefault(ref, set()).add(key)
                    if (
                        obligation["applicability"] == "required"
                        and key not in required_by_ref[ref]
                    ):
                        reasons.append("universe_obligation_mapping_mismatch")
        else:
            key = _canonical(obligation["obligation_ref"])
            universe_non_check_keys.add(key)
            if current:
                current_universe_non_check_keys.add(key)
            else:
                continue
            if (
                obligation["applicability"] == "required"
                and key not in non_check_expected_keys
            ):
                reasons.append("non_check_obligation_not_in_expected")
    for ref, expected_keys in required_by_ref.items():
        if not expected_keys:
            continue
        present = universe_associations.get(ref, set())
        if not present:
            reasons.append("required_check_omitted_by_universe")
            continue
        if expected_keys - present:
            reasons.append("required_check_association_unresolved")
            continue
        present_current = current_universe_associations.get(ref, set())
        missing_current = {
            key
            for key in expected_keys
            if key not in profile_future_only_check_keys and key not in present_current
        }
        if missing_current:
            reasons.append("required_check_omitted_by_universe")
    current_check_keys_in_universe = {
        key for keys in current_universe_associations.values() for key in keys
    }
    if profile_current_check_keys - current_check_keys_in_universe:
        reasons.append("required_check_omitted_by_universe")
    for _key in non_check_expected_keys - universe_non_check_keys:
        reasons.append("non_check_obligation_omitted_by_universe")
    missing_current_non_check = (
        {
            key
            for key in non_check_expected_keys
            if key not in profile_future_only_non_check_keys
        }
        | profile_current_non_check_keys
    ) - current_universe_non_check_keys
    if missing_current_non_check:
        reasons.append("non_check_obligation_omitted_by_universe")
    return _dedupe(reasons)


def _applicable_to(value, code):
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    return {
        "target_ref": _text(value.get("target_ref"), code),
        "phase": _text(value.get("phase"), code),
        "action": _text(value.get("action"), code),
        "candidate_digest": _optional_internal_ref(value.get("candidate_digest"), code),
        "rule_ref": _optional_evidence_ref(
            value.get("rule_ref"), code, allow_prefix=True
        ),
        "profile_sha256": _optional_internal_ref(value.get("profile_sha256"), code),
    }


def _applicable_to_matches(applicable_to, *, universe, entry, scope, current_phase):
    """Return a stable reason code when an admission fact is out of scope."""
    evaluation = universe["evaluation"]
    refs = {item["target_ref"] for item in evaluation["refs"]}
    if applicable_to["target_ref"] not in refs:
        return "admission_target_out_of_scope"
    if applicable_to["phase"] != current_phase:
        return "admission_phase_mismatch"
    if applicable_to["action"] != evaluation["action"]:
        return "admission_action_mismatch"
    candidate_values = set((evaluation.get("candidate") or {}).values())
    if (
        applicable_to["candidate_digest"] is not None
        and applicable_to["candidate_digest"] not in candidate_values
    ):
        return "admission_candidate_mismatch"
    if applicable_to["rule_ref"] is not None and (
        entry.get("rule_ref") is None
        or _canonical(applicable_to["rule_ref"]) != _canonical(entry["rule_ref"])
    ):
        return "admission_rule_mismatch"
    profile_sha256 = (scope["effective_profile"] or {}).get("profile_sha256")
    if (
        applicable_to["profile_sha256"] is not None
        and applicable_to["profile_sha256"] != profile_sha256
    ):
        return "admission_profile_mismatch"
    return None


def _origin_trace(value, code, *, required=True):
    try:
        return authority_records.parse_origin_ref(
            value, code=code, required=required, strip_check=True
        )
    except authority_records.AuthorityError as error:
        raise RequiredAssessmentError(error.code) from None


def _coverage_entry(key, value):
    code = "admission_coverage_invalid"
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    scope_id = _internal_ref(value.get("scope_id"), code)
    expected_check_ref = _internal_ref(value.get("expected_check_ref"), code)
    if key != f"{scope_id}/{expected_check_ref}":
        raise RequiredAssessmentError("admission_instance_key_invalid")
    admission_status = value.get("admission_status")
    if admission_status not in ADMISSION_STATUSES:
        raise RequiredAssessmentError(code)
    source_kind = value.get("source_kind")
    if source_kind is not None and source_kind not in SOURCE_KINDS:
        raise RequiredAssessmentError(code)
    primary_witness = _optional_internal_ref(value.get("witness_result_id"), code)
    witnesses = value.get("witness_result_ids")
    complete_witness_set = "witness_result_ids" in value
    if not complete_witness_set:
        witnesses = [primary_witness] if primary_witness is not None else []
    elif not isinstance(witnesses, list):
        raise RequiredAssessmentError(code)
    else:
        witnesses = [_internal_ref(item, code) for item in witnesses]
    if len(witnesses) != len(set(witnesses)) or (
        primary_witness is not None and primary_witness not in witnesses
    ):
        raise RequiredAssessmentError(code)
    record = {
        "scope_id": scope_id,
        "expected_check_ref": expected_check_ref,
        "check_name": _optional_text(value.get("check_name"), code),
        "admission_status": admission_status,
        "source_kind": source_kind,
        "witness_result_id": primary_witness,
        "witness_result_ids": witnesses,
        "complete_witness_set": complete_witness_set,
        "raw_result_verified": _flag(value.get("raw_result_verified", False), code),
        "issuer_verified": _flag(value.get("issuer_verified", False), code),
        "origin_trace": _origin_trace(value.get("origin_trace"), code, required=False),
        "applicable_to": _applicable_to(value.get("applicable_to"), code),
        "receipt_binding_status": _optional_text(
            value.get("receipt_binding_status"), code
        ),
        "equivalence_basis": value.get("equivalence_basis"),
        "reason": _optional_text(value.get("reason"), code),
        "source_admission_ref": _optional_internal_ref(
            value.get("source_admission_ref"), code
        ),
        "source_receipt_ref": _optional_internal_ref(
            value.get("source_receipt_ref"), code
        ),
    }
    if "contributing_source_refs" in value:
        raw_contributing = value["contributing_source_refs"]
        if not isinstance(raw_contributing, list) or not raw_contributing:
            raise RequiredAssessmentError(code)
        contributing = [_internal_ref(item, code) for item in raw_contributing]
        if len(contributing) != len(set(contributing)):
            raise RequiredAssessmentError(code)
        record["contributing_source_refs"] = contributing
    if "source_disposition" in value:
        disposition = value["source_disposition"]
        if (
            not isinstance(disposition, dict)
            or disposition.get("status") not in evidence_admission.ENTRY_STATUSES
            or disposition.get("obligation_status")
            not in evidence_admission.OBLIGATION_STATUSES
            or not isinstance(disposition.get("reasons"), list)
            or any(not isinstance(reason, str) for reason in disposition["reasons"])
        ):
            raise RequiredAssessmentError(code)
        record["source_disposition"] = copy.deepcopy(disposition)
        for field in ("witness_origins", "nonselected_origins"):
            origins = value.get(field)
            if not isinstance(origins, dict):
                raise RequiredAssessmentError(code)
            for result_id, origin in origins.items():
                _internal_ref(result_id, code)
                _origin_trace(origin, code)
                if origin.get("report_ref") is not None:
                    try:
                        reconciliation._report_ref(origin["report_ref"], code)
                    except reconciliation.ReconciliationError:
                        raise RequiredAssessmentError(code) from None
                _optional_internal_ref(origin.get("job_receipt_ref"), code)
            record[field] = copy.deepcopy(origins)
        if set(record["witness_origins"]) != set(witnesses) or set(
            record["nonselected_origins"]
        ).intersection(witnesses):
            raise RequiredAssessmentError(code)
    if admission_status == "admitted":
        if record["source_kind"] is None:
            raise RequiredAssessmentError(code)
        if record["witness_result_id"] is None:
            raise RequiredAssessmentError(code)
        if record["origin_trace"] is None:
            raise RequiredAssessmentError(code)
        if record["source_kind"] == "historical_reuse" and not (
            isinstance(record["equivalence_basis"], dict)
            and record["equivalence_basis"]
        ):
            raise RequiredAssessmentError("admission_equivalence_missing")
    if (
        record["receipt_binding_status"] is not None
        and record["receipt_binding_status"] not in reconciliation.ENTRY_STATUSES
    ):
        raise RequiredAssessmentError(code)
    return record


def _failure_entry(value):
    code = "admission_failure_invalid"
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    failure_kind = value.get("failure_kind")
    if failure_kind not in FAILURE_KINDS:
        raise RequiredAssessmentError(code)
    issued_at = value.get("issued_at")
    _optional_datetime(issued_at, code)
    raw_origin = value.get("origin_trace")
    origin_trace = _origin_trace(raw_origin, code, required=False)
    if origin_trace is not None and isinstance(raw_origin, dict):
        if raw_origin.get("job_receipt_ref") is not None:
            origin_trace["job_receipt_ref"] = _internal_ref(
                raw_origin["job_receipt_ref"], code
            )
        if raw_origin.get("report_ref") is not None:
            try:
                reconciliation._report_ref(raw_origin["report_ref"], code)
            except reconciliation.ReconciliationError:
                raise RequiredAssessmentError(code) from None
            origin_trace["report_ref"] = copy.deepcopy(raw_origin["report_ref"])
    return {
        "result_id": _internal_ref(value.get("result_id"), code),
        "failure_kind": failure_kind,
        "native_status": _optional_text(value.get("native_status"), code),
        "origin_trace": origin_trace,
        "applicable_to": _applicable_to(value.get("applicable_to"), code),
        "issued_at": _optional_text(issued_at, code),
        "reason": _optional_text(value.get("reason"), code),
    }


def _adjudication_entry(value, *, scope_id, expected_refs):
    code = "admission_adjudication_invalid"
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    entry_scope = _internal_ref(value.get("scope_id"), code)
    entry_ref = _internal_ref(value.get("expected_check_ref"), code)
    if entry_scope != scope_id or entry_ref not in expected_refs:
        raise RequiredAssessmentError(code)
    disposition = value.get("disposition")
    if disposition not in ADJUDICATION_DISPOSITIONS:
        raise RequiredAssessmentError(code)
    applies_to = value.get("applies_to_result_ids")
    if applies_to is None:
        applies_to = []
    if not isinstance(applies_to, list):
        raise RequiredAssessmentError(code)
    normalized_applies = [_internal_ref(result_id, code) for result_id in applies_to]
    decided_at = _datetime(value.get("decided_at"), code)
    valid_until = _optional_datetime(value.get("valid_until"), code)
    if valid_until is not None and valid_until < decided_at:
        raise RequiredAssessmentError(code)
    if disposition != "unresolved" and not normalized_applies:
        raise RequiredAssessmentError(code)
    raw_origin = value.get("applies_to_origin")
    applies_to_origin = None
    if raw_origin is not None:
        origin_ok, _ = authority_records._validate_origin_constraint(
            raw_origin, require_run_attempt=False
        )
        if not origin_ok:
            raise RequiredAssessmentError(code)
        applies_to_origin = copy.deepcopy(dict(raw_origin))
    record = {
        "scope_id": entry_scope,
        "expected_check_ref": entry_ref,
        "disposition": disposition,
        "authority_ref": _evidence_ref(value.get("authority_ref"), code),
        "policy_ref": _evidence_ref(value.get("policy_ref"), code),
        "decided_at": decided_at,
        "valid_until": valid_until,
        "revoked_at": _optional_datetime(value.get("revoked_at"), code),
        "applies_to_result_ids": normalized_applies,
        "reason": _optional_text(value.get("reason"), code),
    }
    if applies_to_origin is not None:
        record["applies_to_origin"] = applies_to_origin
    return record


def _projection_evaluation(universe):
    """Evaluation bytes shared by #63 issuance and #61 consumption."""
    evaluation = dict(universe["evaluation"])
    evaluated = evaluation["evaluated_at"]
    if hasattr(evaluated, "isoformat"):
        evaluation["evaluated_at"] = evaluated.isoformat()
    elif isinstance(evaluated, str):
        evaluation["evaluated_at"] = _datetime(
            evaluated, "universe_invalid"
        ).isoformat()
    evaluation["universe_ref"] = universe["universe_ref"]
    evaluation["authority_ref"] = universe["authority"]["source_ref"]
    return evaluation


def _verify_single_source_proof(
    proof,
    *,
    stored_ref,
    scope,
    universe,
    authorization,
    authorization_ref,
    evaluation,
    source_authority,
    assessed_at=None,
    adjudications=None,
    expected_adjudications_ref=None,
):
    if not isinstance(proof, dict) or proof.get("status") != "verified":
        raise RequiredAssessmentError("admission_source_authority_missing")
    source_kind = proof.get("source_kind")
    if source_kind not in {
        evidence_admission.ADMISSION_KIND,
        evidence_admission.HISTORICAL_REUSE_KIND,
    }:
        raise RequiredAssessmentError("admission_projection_kind_invalid")
    if (
        proof.get("scope_id") != scope["scope_id"]
        or proof.get("expected_set_ref") != scope["expected_set_ref"]
        or proof.get("universe_ref") != universe["universe_ref"]
    ):
        raise RequiredAssessmentError("admission_scope_mismatch")
    if proof.get("current_authorization_ref") != authorization_ref:
        raise RequiredAssessmentError("admission_authorization_mismatch")
    if expected_adjudications_ref is not None:
        if proof.get("adjudications_ref") != expected_adjudications_ref:
            raise RequiredAssessmentError("admission_source_authority_unverified")
    elif proof.get("adjudications_ref") is not None:
        raise RequiredAssessmentError("admission_source_authority_unverified")
    source_admission_ref = _internal_ref(
        proof.get("source_admission_ref"), "admission_source_authority_unverified"
    )
    _evidence_ref(proof.get("issuer_ref"), "admission_source_authority_unverified")
    _evidence_ref(
        proof.get("verification_ref"), "admission_source_authority_unverified"
    )
    source_receipt = proof.get("source_receipt_ref")
    if source_kind == evidence_admission.HISTORICAL_REUSE_KIND:
        if source_receipt is not None:
            raise RequiredAssessmentError("admission_receipt_mismatch")
    else:
        _internal_ref(source_receipt, "admission_receipt_mismatch")
    context = {
        "issued_gate_projection_ref": stored_ref,
        "source_admission_ref": source_admission_ref,
        "source_kind": source_kind,
        "source_receipt_ref": source_receipt,
        "current_authorization_ref": authorization_ref,
        "current_authorization": copy.deepcopy(authorization),
        "current_evaluation": copy.deepcopy(evaluation),
        "issuer_ref": copy.deepcopy(proof.get("issuer_ref")),
        "verification_ref": copy.deepcopy(proof.get("verification_ref")),
        "scope_id": scope["scope_id"],
        "expected_set_ref": scope["expected_set_ref"],
    }
    if assessed_at is not None:
        context["assessed_at"] = assessed_at
    if expected_adjudications_ref is not None:
        context["adjudications"] = copy.deepcopy(adjudications or [])
        context["adjudications_ref"] = expected_adjudications_ref
    try:
        decision = source_authority(context)
    except (KeyError, TypeError, ValueError, RuntimeError):
        raise RequiredAssessmentError("admission_source_authority_error") from None
    if (
        not isinstance(decision, dict)
        or decision.get("status") != "verified"
        or decision.get("issued_gate_projection_ref") != stored_ref
        or decision.get("source_admission_ref") != source_admission_ref
        or decision.get("current_authorization_ref") != authorization_ref
        or decision.get("issuer_ref") != proof.get("issuer_ref")
        or decision.get("verification_ref") != proof.get("verification_ref")
    ):
        raise RequiredAssessmentError("admission_source_authority_unverified")
    return source_admission_ref, source_kind, source_receipt


def verify_mixed_gate_projection(
    admission,
    *,
    scope,
    universe,
    current_authorization,
    source_authority,
    receipts=(),
    assessed_at=None,
):
    """Independently verify a v1 or Mixed Gate v2 issued Gate Projection (IP08.R4).

    Never rehashes v1 bytes and never caches authority decisions across
    distinct sources. Verifies every source proof independently through
    ``source_authority``, enforces strict version separation (v1 scalar
    ``source_verification`` vs v2 list ``source_verifications``), validates
    per-source coverage provenance on v2, and checks any supplied ``receipts``
    against the verified T1-a ``source_receipt_ref`` set.
    """
    if not isinstance(admission, dict):
        raise RequiredAssessmentError("admission_invalid")
    if admission.get("kind") != ADMISSION_KIND:
        raise RequiredAssessmentError("admission_kind_invalid")
    schema_version = admission.get("schema_version")
    if (
        type(schema_version) is not int
        or schema_version not in SUPPORTED_ADMISSION_VERSIONS
    ):
        raise RequiredAssessmentError("admission_schema_unsupported")
    if admission.get("phase") != ADMISSION_PHASE:
        raise RequiredAssessmentError("admission_phase_invalid")
    stored_ref = _internal_ref(admission.get("admission_ref"), "admission_ref_invalid")
    payload = {key: value for key, value in admission.items() if key != "admission_ref"}
    if _digest(payload) != stored_ref:
        raise RequiredAssessmentError("admission_ref_mismatch")
    if (
        admission.get("scope_id") != scope["scope_id"]
        or admission.get("expected_set_ref") != scope["expected_set_ref"]
    ):
        raise RequiredAssessmentError("admission_scope_mismatch")
    if not callable(source_authority):
        raise RequiredAssessmentError("admission_source_authority_missing")

    assessed_at_iso = None
    if assessed_at is not None:
        assessed_at_iso = (
            assessed_at.isoformat()
            if hasattr(assessed_at, "isoformat")
            else _datetime(assessed_at, "assessment_evaluated_at_invalid").isoformat()
        )
    raw_adjudications = admission.get("adjudications", [])
    if not isinstance(raw_adjudications, list) or any(
        not isinstance(item, dict) for item in raw_adjudications
    ):
        raise RequiredAssessmentError("admission_adjudication_invalid")
    expected_adjudications_ref = (
        _digest(raw_adjudications) if raw_adjudications else None
    )

    evaluation = _projection_evaluation(universe)
    try:
        authorization, authorization_ref = (
            evidence_admission.bind_projection_authorization(
                current_authorization, evaluation
            )
        )
    except evidence_admission.AdmissionError as error:
        raise RequiredAssessmentError(
            error.code, native_code=error.native_code
        ) from None

    if schema_version == ADMISSION_VERSION:
        if "source_verifications" in admission:
            raise RequiredAssessmentError("admission_source_authority_unverified")
        proof = admission.get("source_verification")
        if not isinstance(proof, dict) or proof.get("status") != "verified":
            raise RequiredAssessmentError("admission_source_authority_missing")
        proofs = [proof]
    else:
        if "source_verification" in admission:
            raise RequiredAssessmentError("admission_source_authority_unverified")
        proofs = admission.get("source_verifications")
        if not isinstance(proofs, list) or not proofs:
            raise RequiredAssessmentError("admission_source_authority_missing")

    proofs_by_source_ref = {}
    t1_receipt_refs = set()
    has_current = False
    has_historical = False
    for proof in proofs:
        src_ref, src_kind, src_receipt = _verify_single_source_proof(
            proof,
            stored_ref=stored_ref,
            scope=scope,
            universe=universe,
            authorization=authorization,
            authorization_ref=authorization_ref,
            evaluation=evaluation,
            source_authority=source_authority,
            assessed_at=assessed_at_iso,
            adjudications=raw_adjudications,
            expected_adjudications_ref=expected_adjudications_ref,
        )
        if src_ref in proofs_by_source_ref:
            raise RequiredAssessmentError("admission_source_duplicate")
        proofs_by_source_ref[src_ref] = proof
        if src_kind == evidence_admission.ADMISSION_KIND:
            has_current = True
            if src_receipt in t1_receipt_refs:
                raise RequiredAssessmentError("admission_source_conflict")
            t1_receipt_refs.add(src_receipt)
        else:
            has_historical = True

    if schema_version == MIXED_ADMISSION_VERSION:
        raw_coverage = admission.get("accepted_coverage_by_instance")
        if not isinstance(raw_coverage, dict):
            raise RequiredAssessmentError("admission_coverage_invalid")
        for key, raw_cov in raw_coverage.items():
            if not isinstance(key, str) or not isinstance(raw_cov, dict):
                raise RequiredAssessmentError("admission_coverage_invalid")
            cov_src_ref = raw_cov.get("source_admission_ref")
            cov_receipt_ref = raw_cov.get("source_receipt_ref")
            cov_status = raw_cov.get("admission_status")
            cov_source_kind = raw_cov.get("source_kind")
            if cov_src_ref is not None:
                if cov_src_ref not in proofs_by_source_ref:
                    raise RequiredAssessmentError(
                        "admission_source_authority_unverified"
                    )
                linked_proof = proofs_by_source_ref[cov_src_ref]
                if cov_source_kind == "current_run":
                    if (
                        linked_proof["source_kind"] != evidence_admission.ADMISSION_KIND
                        or cov_receipt_ref != linked_proof.get("source_receipt_ref")
                    ):
                        raise RequiredAssessmentError("admission_receipt_mismatch")
                elif cov_source_kind == "historical_reuse":
                    if (
                        linked_proof["source_kind"]
                        != evidence_admission.HISTORICAL_REUSE_KIND
                        or cov_receipt_ref is not None
                    ):
                        raise RequiredAssessmentError("admission_receipt_mismatch")
                elif cov_receipt_ref is not None and (
                    cov_receipt_ref != linked_proof.get("source_receipt_ref")
                ):
                    raise RequiredAssessmentError("admission_receipt_mismatch")
            elif cov_status == "admitted":
                raise RequiredAssessmentError("admission_source_authority_unverified")
            raw_contrib = raw_cov.get("contributing_source_refs")
            if raw_contrib is not None and (
                not isinstance(raw_contrib, list)
                or any(item not in proofs_by_source_ref for item in raw_contrib)
            ):
                raise RequiredAssessmentError("admission_source_authority_unverified")

    if receipts:
        if not isinstance(receipts, (list, tuple)):
            raise RequiredAssessmentError("receipt_invalid")
        for item in receipts:
            validated = _validate_receipt(item, scope)
            if validated["receipt_ref"] not in t1_receipt_refs:
                raise RequiredAssessmentError("admission_receipt_mismatch")

    return {
        "admission_ref": stored_ref,
        "schema_version": schema_version,
        "source_verifications": copy.deepcopy(proofs),
        "t1_receipt_refs": sorted(t1_receipt_refs),
        "has_current_run_source": has_current,
        "has_historical_source": has_historical,
    }


def _accept_issued_gate_projection(
    admission, scope, universe, current_authorization, source_authority
):
    """Consume a v1 or v2 Gate Projection that #63 already issued."""
    verify_mixed_gate_projection(
        admission,
        scope=scope,
        universe=universe,
        current_authorization=current_authorization,
        source_authority=source_authority,
    )


def _validate_admission(admission, scope, checks, *, projected=False, issued=False):
    """Validate the #63 trusted admission projection (v1 or Mixed Gate v2)."""
    if not isinstance(admission, dict):
        raise RequiredAssessmentError("admission_invalid")
    if admission.get("kind") != ADMISSION_KIND:
        raise RequiredAssessmentError("admission_kind_invalid")
    schema_version = admission.get("schema_version")
    if (
        type(schema_version) is not int
        or schema_version not in SUPPORTED_ADMISSION_VERSIONS
    ):
        raise RequiredAssessmentError("admission_schema_unsupported")
    if admission.get("phase") != ADMISSION_PHASE:
        raise RequiredAssessmentError("admission_phase_invalid")
    if (
        _internal_ref(admission.get("scope_id"), "admission_scope_invalid")
        != scope["scope_id"]
    ):
        raise RequiredAssessmentError("admission_scope_mismatch")
    if (
        _internal_ref(admission.get("expected_set_ref"), "admission_scope_invalid")
        != scope["expected_set_ref"]
    ):
        raise RequiredAssessmentError("admission_scope_mismatch")
    stored_ref = _internal_ref(admission.get("admission_ref"), "admission_ref_invalid")
    payload = {key: value for key, value in admission.items() if key != "admission_ref"}
    if _digest(payload) != stored_ref:
        raise RequiredAssessmentError("admission_ref_mismatch")

    source_verification = admission.get("source_verification")
    source_verifications = admission.get("source_verifications")
    proofs_by_source_ref = {}
    if schema_version == MIXED_ADMISSION_VERSION:
        if source_verification is not None:
            raise RequiredAssessmentError("admission_source_authority_unverified")
        if not projected and not issued:
            raise RequiredAssessmentError("admission_source_authority_missing")
        if not isinstance(source_verifications, list) or not source_verifications:
            raise RequiredAssessmentError("admission_source_authority_missing")
        seen_t1_receipts = set()
        seen_auth_refs = set()
        seen_adj_refs = set()
        for proof in source_verifications:
            if not isinstance(proof, dict) or proof.get("status") != "verified":
                raise RequiredAssessmentError("admission_source_authority_unverified")
            src_kind = proof.get("source_kind")
            if src_kind not in {
                evidence_admission.ADMISSION_KIND,
                evidence_admission.HISTORICAL_REUSE_KIND,
            }:
                raise RequiredAssessmentError("admission_projection_kind_invalid")
            if (
                proof.get("scope_id") != scope["scope_id"]
                or proof.get("expected_set_ref") != scope["expected_set_ref"]
            ):
                raise RequiredAssessmentError("admission_scope_mismatch")
            src_ref = _internal_ref(
                proof.get("source_admission_ref"),
                "admission_source_authority_unverified",
            )
            if src_ref in proofs_by_source_ref:
                raise RequiredAssessmentError("admission_source_duplicate")
            proofs_by_source_ref[src_ref] = proof
            seen_auth_refs.add(
                _internal_ref(
                    proof.get("current_authorization_ref"),
                    "admission_authorization_mismatch",
                )
            )
            seen_adj_refs.add(
                _optional_internal_ref(
                    proof.get("adjudications_ref"),
                    "admission_source_authority_unverified",
                )
            )
            src_receipt = proof.get("source_receipt_ref")
            if src_kind == evidence_admission.ADMISSION_KIND:
                _internal_ref(src_receipt, "admission_receipt_mismatch")
                if src_receipt in seen_t1_receipts:
                    raise RequiredAssessmentError("admission_source_conflict")
                seen_t1_receipts.add(src_receipt)
            elif src_receipt is not None:
                raise RequiredAssessmentError("admission_receipt_mismatch")
        if len(seen_auth_refs) != 1:
            raise RequiredAssessmentError("admission_authorization_mismatch")
        if len(seen_adj_refs) != 1:
            raise RequiredAssessmentError("admission_source_authority_unverified")
    else:
        if source_verifications is not None:
            raise RequiredAssessmentError("admission_source_authority_unverified")
        if (
            not projected
            and not issued
            and (source_verification is not None or "source_admission_ref" in admission)
        ):
            raise RequiredAssessmentError("admission_source_authority_missing")

    expected_refs = {entry["expected_check_ref"] for entry in checks}
    coverage = {}
    raw_coverage = admission.get("accepted_coverage_by_instance", {})
    if not isinstance(raw_coverage, dict):
        raise RequiredAssessmentError("admission_coverage_invalid")
    for key, value in raw_coverage.items():
        if not isinstance(key, str):
            raise RequiredAssessmentError("admission_coverage_invalid")
        record = _coverage_entry(key, value)
        if record["scope_id"] != scope["scope_id"]:
            raise RequiredAssessmentError("admission_scope_mismatch")
        if record["expected_check_ref"] not in expected_refs:
            raise RequiredAssessmentError("admission_check_instance_unknown")
        if schema_version == MIXED_ADMISSION_VERSION:
            cov_src_ref = record.get("source_admission_ref")
            cov_receipt_ref = record.get("source_receipt_ref")
            if cov_src_ref is not None:
                if cov_src_ref not in proofs_by_source_ref:
                    raise RequiredAssessmentError(
                        "admission_source_authority_unverified"
                    )
                linked = proofs_by_source_ref[cov_src_ref]
                if record["source_kind"] == "current_run":
                    if (
                        linked["source_kind"] != evidence_admission.ADMISSION_KIND
                        or cov_receipt_ref != linked.get("source_receipt_ref")
                    ):
                        raise RequiredAssessmentError("admission_receipt_mismatch")
                elif record["source_kind"] == "historical_reuse":
                    if (
                        linked["source_kind"]
                        != evidence_admission.HISTORICAL_REUSE_KIND
                        or cov_receipt_ref is not None
                    ):
                        raise RequiredAssessmentError("admission_receipt_mismatch")
                elif cov_receipt_ref is not None and (
                    cov_receipt_ref != linked.get("source_receipt_ref")
                ):
                    raise RequiredAssessmentError("admission_receipt_mismatch")
            elif record["admission_status"] == "admitted":
                raise RequiredAssessmentError("admission_source_authority_unverified")
            if "contributing_source_refs" in record and any(
                item not in proofs_by_source_ref
                for item in record["contributing_source_refs"]
            ):
                raise RequiredAssessmentError("admission_source_authority_unverified")
        coverage[record["expected_check_ref"]] = record

    failures = {}
    raw_failures = admission.get("authenticated_failures_by_instance", {})
    if not isinstance(raw_failures, dict):
        raise RequiredAssessmentError("admission_failure_invalid")
    for key, values in raw_failures.items():
        if not isinstance(key, str) or not isinstance(values, list):
            raise RequiredAssessmentError("admission_failure_invalid")
        entry_scope, _, entry_ref = key.partition("/")
        entry_scope = _internal_ref(entry_scope, "admission_instance_key_invalid")
        entry_ref = _internal_ref(entry_ref, "admission_instance_key_invalid")
        if entry_scope != scope["scope_id"] or entry_ref not in expected_refs:
            raise RequiredAssessmentError("admission_scope_mismatch")
        failures.setdefault(entry_ref, []).extend(
            _failure_entry(value) for value in values
        )

    adjudications = {}
    raw_adjudications = admission.get("adjudications", [])
    if not isinstance(raw_adjudications, list):
        raise RequiredAssessmentError("admission_adjudication_invalid")
    for value in raw_adjudications:
        record = _adjudication_entry(
            value, scope_id=scope["scope_id"], expected_refs=expected_refs
        )
        adjudications.setdefault(record["expected_check_ref"], []).append(record)

    remaining = {}
    raw_remaining = admission.get("remaining_work", [])
    if not isinstance(raw_remaining, list):
        raise RequiredAssessmentError("admission_remaining_invalid")
    for value in raw_remaining:
        if not isinstance(value, dict):
            raise RequiredAssessmentError("admission_remaining_invalid")
        entry_scope = _internal_ref(
            value.get("scope_id"), "admission_remaining_invalid"
        )
        entry_ref = _internal_ref(
            value.get("expected_check_ref"), "admission_remaining_invalid"
        )
        if entry_scope != scope["scope_id"] or entry_ref not in expected_refs:
            raise RequiredAssessmentError("admission_scope_mismatch")
        remaining[entry_ref] = _optional_text(
            value.get("reason"), "admission_remaining_invalid"
        )

    if "all_observations_reconciled" in admission:
        reconciled = admission.get("all_observations_reconciled")
    else:
        reconciled = None if projected or issued else False
    if schema_version == MIXED_ADMISSION_VERSION:
        assert isinstance(source_verifications, list)
        has_t1 = any(
            proof["source_kind"] == evidence_admission.ADMISSION_KIND
            for proof in source_verifications
        )
        if not has_t1:
            if reconciled is not None:
                raise RequiredAssessmentError("admission_observations_invalid")
        elif reconciled is not None:
            _flag(reconciled, "admission_observations_invalid")
    else:
        source_kind = (
            source_verification.get("source_kind")
            if isinstance(source_verification, dict)
            else None
        )
        if source_kind == evidence_admission.HISTORICAL_REUSE_KIND:
            # T2 has no current-run Receipt. None means unknown, not a false closure.
            if reconciled is not None:
                raise RequiredAssessmentError("admission_observations_invalid")
        elif source_kind == evidence_admission.ADMISSION_KIND:
            if reconciled is not None:
                _flag(reconciled, "admission_observations_invalid")
        elif not projected or reconciled is not None:
            if reconciled is None:
                reconciled = False
            _flag(reconciled, "admission_invalid")
    return {
        "schema_version": schema_version,
        "admission_ref": stored_ref,
        "source_verification": copy.deepcopy(source_verification),
        "source_verifications": (
            copy.deepcopy(source_verifications)
            if schema_version == MIXED_ADMISSION_VERSION
            else None
        ),
        "contract_sample": _flag(
            admission.get("contract_sample", False), "admission_invalid"
        ),
        "expected_completeness": _optional_text(
            admission.get("expected_completeness"), "admission_invalid"
        ),
        "all_observations_reconciled": reconciled,
        "coverage": coverage,
        "failures": failures,
        "adjudications": adjudications,
        "remaining": remaining,
    }


def _collect_receipt_facts(receipt, receipts, scope):
    """Validate single ``receipt`` and/or ``receipts`` sequence into a ref map."""
    raw_items = []
    if receipt is not None:
        raw_items.append(receipt)
    if receipts:
        if not isinstance(receipts, (list, tuple)):
            raise RequiredAssessmentError("receipt_invalid")
        raw_items.extend(receipts)
    receipt_map = {}
    digests = {}
    raw_deduped = []
    for item in raw_items:
        validated = _validate_receipt(item, scope)
        rref = validated["receipt_ref"]
        rdigest = _digest(item)
        if rref in digests:
            if digests[rref] != rdigest:
                raise RequiredAssessmentError("receipt_conflict")
            continue
        digests[rref] = rdigest
        receipt_map[rref] = validated
        raw_deduped.append(item)
    if receipt is not None:
        primary = receipt_map[_validate_receipt(receipt, scope)["receipt_ref"]]
    elif len(receipt_map) == 1:
        primary = next(iter(receipt_map.values()))
    else:
        primary = None
    return primary, receipt_map, raw_deduped


def _require_source_receipt_identity(admission_facts, receipt_facts, receipt_map=None):
    """Every consumed Receipt must match an exact verified T1-a source.

    A second structurally valid Receipt for the same Expected scope and the
    same selected results is still a different document. T2 historical reuse
    has no current-run Receipt and must stay that way.
    """
    if not admission_facts:
        return
    consumed_refs = (
        set(receipt_map.keys())
        if receipt_map is not None
        else ({receipt_facts["receipt_ref"]} if receipt_facts is not None else set())
    )
    if admission_facts.get("schema_version") == MIXED_ADMISSION_VERSION:
        proofs = admission_facts.get("source_verifications") or []
        t1_receipt_refs = {
            proof.get("source_receipt_ref")
            for proof in proofs
            if proof.get("source_kind") == evidence_admission.ADMISSION_KIND
        }
        if not t1_receipt_refs:
            if consumed_refs:
                raise RequiredAssessmentError("admission_receipt_mismatch")
            return
        if not consumed_refs.issubset(t1_receipt_refs):
            raise RequiredAssessmentError("admission_receipt_mismatch")
        return

    if not isinstance(admission_facts.get("source_verification"), dict):
        return
    proof = admission_facts["source_verification"]
    source_receipt = proof.get("source_receipt_ref")
    if proof.get("source_kind") == evidence_admission.HISTORICAL_REUSE_KIND:
        if source_receipt is not None or consumed_refs:
            raise RequiredAssessmentError("admission_receipt_mismatch")
        return
    if proof.get("source_kind") != evidence_admission.ADMISSION_KIND:
        return
    # Absence is not a different document. R1 reports receipt_missing_for_current_run.
    if not consumed_refs:
        return
    if consumed_refs != {source_receipt}:
        raise RequiredAssessmentError("admission_receipt_mismatch")


def _validate_receipt(receipt, scope):
    """Validate the #66-C structural receipt and index its entries by instance."""
    try:
        reconciliation.validate_receipt(receipt)
    except reconciliation.ReconciliationError as error:
        raise RequiredAssessmentError(
            "receipt_invalid", native_code=error.code
        ) from None
    if receipt.get("scope_id") != scope["scope_id"]:
        raise RequiredAssessmentError("receipt_scope_mismatch")
    if receipt.get("expected_set_ref") != scope["expected_set_ref"]:
        raise RequiredAssessmentError("receipt_scope_mismatch")
    entries = {}
    for entry in receipt.get("entries") or []:
        if not isinstance(entry, dict):
            raise RequiredAssessmentError("receipt_entry_invalid")
        ref = _internal_ref(entry.get("expected_check_ref"), "receipt_entry_invalid")
        if ref in entries:
            raise RequiredAssessmentError("receipt_entry_duplicate")
        entries[ref] = entry
    return {
        "receipt_ref": _internal_ref(receipt.get("receipt_ref"), "receipt_ref_invalid"),
        "status": receipt.get("status"),
        "expected_completeness": receipt.get("expected_completeness"),
        "all_observations_reconciled": bool(receipt.get("all_observations_reconciled")),
        "entries": entries,
    }


def _subject_ref(value, code):
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    record = {}
    for key in CANDIDATE_IDENTITY_FIELDS:
        field = value.get(key)
        if field is not None:
            record[key] = _text(field, code)
    if not record:
        raise RequiredAssessmentError(code)
    return record


def _validate_non_check_entry(value):
    code = "non_check_evidence_invalid"
    if not isinstance(value, dict):
        raise RequiredAssessmentError(code)
    record = {
        "obligation_ref": _obligation_ref(value.get("obligation_ref"), code),
        "kind": "non_check",
        "target_ref": _text(value.get("target_ref"), code),
        "action": _text(value.get("action"), code),
        "phase": _optional_text(value.get("phase"), code),
        "candidate_digest": _optional_internal_ref(value.get("candidate_digest"), code),
        "source_digest": _optional_internal_ref(value.get("source_digest"), code),
        "verifier_ref": _evidence_ref(value.get("verifier_ref"), code),
        "verifier_authorization_ref": _evidence_ref(
            value.get("verifier_authorization_ref"), code
        ),
        "verification_rule_ref": _evidence_ref(
            value.get("verification_rule_ref"), code
        ),
        "result": value.get("result"),
        "reason": _optional_text(value.get("reason"), code),
        "evaluated_at": _datetime(value.get("evaluated_at"), code),
        "valid_until": _optional_datetime(value.get("valid_until"), code),
        "revoked_at": _optional_datetime(value.get("revoked_at"), code),
        "subject_ref": _subject_ref(value.get("subject_ref"), code),
        "evidence_ref": _evidence_ref(value.get("evidence_ref"), code),
    }
    if record["result"] not in NON_CHECK_RESULTS:
        raise RequiredAssessmentError(code)
    record["instance_ref"] = obligation_instance_ref(record)
    declared_ref = _optional_internal_ref(value.get("instance_ref"), code)
    if declared_ref is not None and declared_ref != record["instance_ref"]:
        raise RequiredAssessmentError("non_check_instance_ref_mismatch")
    return record


def _validate_non_check_evidence(document):
    if not isinstance(document, dict):
        raise RequiredAssessmentError("non_check_evidence_invalid")
    if document.get("kind") != NON_CHECK_EVIDENCE_KIND:
        raise RequiredAssessmentError("non_check_evidence_kind_invalid")
    if not _is_exact_version(
        document.get("schema_version"), NON_CHECK_EVIDENCE_VERSION
    ):
        raise RequiredAssessmentError("non_check_evidence_schema_unsupported")
    entries = document.get("entries")
    if not isinstance(entries, list):
        raise RequiredAssessmentError("non_check_evidence_invalid")
    return {
        "entries": [_validate_non_check_entry(value) for value in entries],
        "contract_sample": _flag(
            document.get("contract_sample", False), "non_check_evidence_invalid"
        ),
    }


def _authority_fact(universe, evaluated_at):
    """Return (verified, reason codes) for the Profile authority fact."""
    authority = universe["authority"]
    reasons = []
    if authority["status"] != "verified":
        reasons.append("profile_authority_unverified")
    if evaluated_at < authority["approved_at"]:
        reasons.append("profile_not_yet_approved")
    if evaluated_at < authority["evaluated_at"]:
        reasons.append("authority_evaluated_after_assessment")
    if evaluated_at < universe["evaluation"]["evaluated_at"]:
        reasons.append("universe_evaluated_after_assessment")
    if evaluated_at < authority["effective_at"]:
        reasons.append("profile_not_yet_effective")
    if authority["valid_from"] is not None and evaluated_at < authority["valid_from"]:
        reasons.append("profile_not_yet_effective")
    if authority["valid_until"] is not None and evaluated_at > authority["valid_until"]:
        reasons.append("profile_expired")
    if authority["revoked_at"] is not None:
        reasons.append("profile_revoked")
    if (
        universe["profile"]["approval_source"]
        not in expected_checks.AUTHORITATIVE_APPROVAL_SOURCES
    ):
        reasons.append("profile_approval_source_untrusted")
    reasons = _dedupe(reasons)
    return not reasons, reasons


def _verify_phase_authority(scope, universe, phase_authority):
    """Verify a phase-bearing Expected scope via an independent Phase Authority."""
    try:
        return authority_records._verify_phase_authority(
            scope,
            universe,
            phase_authority,
            validate_phase_proof=expected_checks.validate_phase_proof,
            projection_evaluation=_projection_evaluation(universe),
        )
    except authority_records.AuthorityError as error:
        raise RequiredAssessmentError(error.code) from None


def _verify_universe_authority(
    universe,
    scope,
    universe_authority,
    *,
    contract_sample=False,
    authority_verified=True,
    universe_verified=True,
):
    """Verify the Obligations Universe issuer and governance closure authority."""
    try:
        return authority_records._verify_universe_authority(
            universe,
            scope,
            universe_authority,
            projection_evaluation=_projection_evaluation(universe),
            contract_sample=contract_sample,
            authority_verified=authority_verified,
            universe_verified=universe_verified,
        )
    except authority_records.AuthorityError as error:
        raise RequiredAssessmentError(error.code) from None


def authenticate_obligations_universe(
    universe,
    *,
    expected,
    universe_authority,
    evaluated_at,
    ref_scope_id=None,
):
    """Authenticate a #66-B2 -> #61 R1 Obligations Universe against its Expected scope.

    Verifies single-Profile identity/digest/revision, authority validity window,
    governance-domain closure, delegation-domain closure, and Expected check-domain
    binding before issuing a ``universe_source_verification`` record.
    """
    assessed_at = _datetime(evaluated_at, "assessment_evaluated_at_invalid")
    scope = _select_expected_scope(expected, ref_scope_id)
    checks = _verify_expected_scope(scope)
    normalized_universe = _validate_universe(universe)
    cross_check_reasons = _cross_check_universe(normalized_universe, scope, checks)
    authority_verified, authority_reasons = _authority_fact(
        normalized_universe, assessed_at
    )
    universe_verified, universe_reasons = _universe_fact(
        normalized_universe, cross_check_reasons
    )
    if not authority_verified:
        raise RequiredAssessmentError(authority_reasons[0])
    if not universe_verified:
        raise RequiredAssessmentError(universe_reasons[0])
    proof, reason = _verify_universe_authority(
        normalized_universe,
        scope,
        universe_authority,
        contract_sample=False,
        authority_verified=authority_verified,
        universe_verified=universe_verified,
    )
    if reason is not None or proof is None:
        raise RequiredAssessmentError(reason or "universe_issuer_unverified")
    return proof


def _authorized_terminal_closures(
    scope,
    checks,
    *,
    terminal_by_ref,
    phase_verification,
    receipt_facts,
    receipt_map=None,
    admission_facts,
    raw_admission,
):
    """Return weaver_terminal refs whose pre-execution unknowns are verified downstream."""
    if not terminal_by_ref:
        return {}
    if scope.get("phase") is not None and (
        phase_verification is None and scope.get("phase_status") != "unverified"
    ):
        return {}
    raw_entries = {}
    raw_sources = (
        raw_admission
        if isinstance(raw_admission, (list, tuple))
        else ([raw_admission] if isinstance(raw_admission, dict) else [])
    )
    for raw_src in raw_sources:
        if (
            isinstance(raw_src, dict)
            and raw_src.get("kind") == evidence_admission.ADMISSION_KIND
            and isinstance(raw_src.get("entries"), list)
        ):
            for item in raw_src["entries"]:
                if isinstance(item, dict) and item.get("expected_check_ref"):
                    raw_entries[item["expected_check_ref"]] = item
    cleared = {}
    for entry in checks:
        ref = entry["expected_check_ref"]
        binding = terminal_by_ref.get(ref)
        if not reconciliation.terminal_applicability_authorized(entry, binding):
            continue
        if binding.get("phase") != scope.get("phase"):
            continue
        if entry.get("rule_status") != "resolved":
            cov = (
                admission_facts["coverage"].get(ref)
                if admission_facts is not None
                else None
            )
            effective_receipt = _resolve_receipt_for_check(
                receipt_facts, receipt_map, cov
            )
            receipt_entry = (
                effective_receipt["entries"].get(ref)
                if effective_receipt is not None
                else None
            )
            if not isinstance(receipt_entry, dict) or (
                receipt_entry.get("binding_status") != "matched"
            ):
                continue
            resolved_expected = receipt_entry.get("resolved_expected")
            if not isinstance(resolved_expected, dict) or not isinstance(
                resolved_expected.get("rule_ref"), dict
            ):
                continue
            if admission_facts is None:
                continue
            raw_entry = raw_entries.get(ref)
            if raw_entry is not None:
                if raw_entry.get("resolution_status") != "verified":
                    continue
            elif (
                ref not in admission_facts["coverage"]
                and ref not in admission_facts["failures"]
            ):
                continue
        cleared[ref] = binding["binding_ref"]
    return cleared


def _terminal_scope_domain_cleared(scope, checks, cleared_terminal_refs):
    """True only when scope=='unknown' solely for authorized weaver_terminal refs."""
    if not cleared_terminal_refs:
        return False
    if scope.get("status") != "unknown":
        return False
    if scope.get("reason") != "applicability_or_changeset_incomplete":
        return False
    if scope.get("conflicts") or scope.get("authority_status") != "verified":
        return False
    saw_terminal = False
    for entry in checks:
        ref = entry["expected_check_ref"]
        app_status = (entry.get("applicability") or {}).get("status")
        if entry.get("name") == "weaver_terminal":
            if app_status == "unknown" or entry.get("rule_status") != "resolved":
                if ref not in cleared_terminal_refs:
                    return False
                saw_terminal = True
            continue
        if app_status not in INAPPLICABLE_CHECK_STATES | {
            "selected",
            "targeted",
            "full",
            "escalated",
        }:
            return False
        if entry.get("definition_status") != "resolved":
            return False
        if (
            entry.get("required_by_obligations")
            and entry.get("rule_status") != "resolved"
        ):
            return False
    return saw_terminal


def _check_domain_fact(
    scope,
    checks,
    *,
    phase_verification_reason=None,
    cleared_terminal_refs=(),
):
    reasons = []
    terminal_cleared = _terminal_scope_domain_cleared(
        scope, checks, cleared_terminal_refs
    )
    if scope["status"] != "complete" and not terminal_cleared:
        reasons.append("expected_check_domain_incomplete")
    if scope.get("conflicts"):
        reasons.append("expected_check_conflicts")
    if scope.get("authority_status") != "verified":
        reasons.append("expected_authority_unverified")
    if (
        scope.get("phase") is not None
        and phase_verification_reason is not None
        and not (
            terminal_cleared
            and phase_verification_reason == "expected_phase_unverified"
        )
    ):
        reasons.append(phase_verification_reason)
    if scope["status"] == "complete":
        expected_label = (
            "per_ref" if scope.get("per_ref") else "expected_domain_complete"
        )
        if scope.get("consumer_completeness") != expected_label:
            reasons.append("expected_consumer_completeness_unproven")
    for entry in checks:
        if not entry.get("required_by_obligations"):
            continue
        if entry.get("definition_status") != "resolved":
            reasons.append("expected_check_definition_unresolved")
        if (
            entry.get("rule_status") != "resolved"
            and entry["expected_check_ref"] not in cleared_terminal_refs
        ):
            reasons.append("expected_check_rule_unresolved")
    reasons = _dedupe(reasons)
    return not reasons, reasons, terminal_cleared


def _universe_fact(universe, cross_check_reasons):
    reasons = list(cross_check_reasons)
    if universe["universe_status"] != "complete":
        reasons.append(f"universe_{universe['universe_status']}")
    governance = universe["governance_domain"]
    if governance["closure_status"] != "closed":
        reasons.append("governance_domain_not_closed")
    if any(
        not domain["included"] or domain["closure_status"] != "closed"
        for domain in governance["delegation_domains"]
    ):
        reasons.append("governance_domain_delegation_incomplete")
    phase_order = universe["evaluation"].get("phase_order")
    if phase_order is not None and (
        universe["evaluation"]["phase"] not in phase_order["phases"]
    ):
        reasons.append("phase_order_incomplete")
    reasons = _dedupe(reasons)
    return not reasons, reasons


def _check_inapplicability_status(obligation, *, check_waivers, expected_checks_by_ref):
    """A Check waiver is authorized only by the EffectiveProfile evaluation."""
    if check_waivers is None or expected_checks_by_ref is None:
        return "unverified", ["applicability_authorization_unproven"]
    ob_key = _canonical(obligation["obligation_ref"])
    for ref in obligation["expected_check_refs"]:
        entry = expected_checks_by_ref.get(ref)
        if entry is None:
            return "unverified", ["applicability_check_instance_unresolved"]
        if ob_key not in check_waivers.get(entry.get("name"), set()):
            return "unverified", ["applicability_unauthorized"]
    return "not_applicable", []


def _non_check_inapplicability_status(obligation, evaluated_at):
    """A Non-Check waiver requires a controlled, instance-bound authorization.

    Shared Rule/Authority/Target/Action/Phase never authorize a different
    ``obligation_ref`` or Candidate/Source. Bind either
    ``obligation_instance_ref`` or an explicit ``obligation_ref`` (plus any
    Candidate/Source digests the obligation declares).
    """
    authorization = obligation["applicability_authorization"]
    if authorization is None:
        return "unverified", ["applicability_authorization_missing"]
    if _canonical(authorization["authority_ref"]) != _canonical(
        obligation["basis_ref"]
    ):
        return "unverified", ["applicability_authorization_mismatch"]
    if obligation["verification_rule_ref"] is None or (
        _canonical(authorization["rule_ref"])
        != _canonical(obligation["verification_rule_ref"])
    ):
        return "unverified", ["applicability_rule_mismatch"]
    scope = authorization["scope"]
    if (
        scope["target_ref"] != obligation["target_ref"]
        or scope["action"] != obligation["action"]
        or scope["phase"] != obligation["phase"]
    ):
        return "unverified", ["applicability_scope_mismatch"]
    auth_instance_ref = authorization.get("obligation_instance_ref")
    auth_obligation_ref = scope.get("obligation_ref")
    if auth_instance_ref is None and auth_obligation_ref is None:
        return "unverified", ["applicability_authorization_instance_unbound"]
    expected_instance_ref = obligation_instance_ref(obligation)
    if auth_instance_ref is not None and auth_instance_ref != expected_instance_ref:
        return "unverified", ["applicability_authorization_instance_mismatch"]
    if auth_obligation_ref is not None and (
        _canonical(auth_obligation_ref) != _canonical(obligation["obligation_ref"])
    ):
        return "unverified", ["applicability_authorization_obligation_mismatch"]
    auth_candidate = scope.get("candidate_digest")
    auth_source = scope.get("source_digest")
    if auth_instance_ref is None:
        # obligation_ref coverage still must bind Candidate/Source when the
        # obligation instance declares them; omission is not a wildcard.
        if obligation["candidate_digest"] is not None:
            if auth_candidate is None:
                return "unverified", ["applicability_authorization_candidate_unbound"]
            if auth_candidate != obligation["candidate_digest"]:
                return "unverified", ["applicability_authorization_candidate_mismatch"]
        elif auth_candidate is not None:
            return "unverified", ["applicability_authorization_candidate_mismatch"]
        if obligation["source_digest"] is not None:
            if auth_source is None:
                return "unverified", ["applicability_authorization_source_unbound"]
            if auth_source != obligation["source_digest"]:
                return "unverified", ["applicability_authorization_source_mismatch"]
        elif auth_source is not None:
            return "unverified", ["applicability_authorization_source_mismatch"]
    else:
        if (
            auth_candidate is not None
            and auth_candidate != obligation["candidate_digest"]
        ):
            return "unverified", ["applicability_authorization_candidate_mismatch"]
        if auth_source is not None and auth_source != obligation["source_digest"]:
            return "unverified", ["applicability_authorization_source_mismatch"]
    if authorization["revoked_at"] is not None:
        return "unverified", ["applicability_authorization_revoked"]
    if (
        authorization["valid_from"] is not None
        and evaluated_at < authorization["valid_from"]
    ):
        return "unverified", ["applicability_authorization_not_yet_valid"]
    if (
        authorization["valid_until"] is not None
        and evaluated_at > authorization["valid_until"]
    ):
        return "unverified", ["applicability_authorization_expired"]
    return "not_applicable", []


def _applicability_status(
    obligation,
    *,
    current_phase,
    phase_order,
    evaluated_at,
    check_waivers=None,
    expected_checks_by_ref=None,
):
    """Evaluate the declared applicability; never defer a current Required.

    A phase different from the current phase is only "future" when the
    authorized phase order proves it. A past, unknown or unavailable order
    keeps the obligation ``unverified`` instead of silently deferring it. An
    inapplicability is only accepted when the authorized Profile/domain
    authorization covers this exact instance; a basis reference alone is not
    authorization.
    """
    if obligation["applicability"] == "not_applicable":
        if obligation["basis_ref"] is None:
            return "unverified", ["applicability_basis_missing"]
        if obligation["kind"] == "check":
            return _check_inapplicability_status(
                obligation,
                check_waivers=check_waivers,
                expected_checks_by_ref=expected_checks_by_ref,
            )
        return _non_check_inapplicability_status(obligation, evaluated_at)
    due_at = obligation["due_at"]
    if obligation["applicability"] == "not_yet_due":
        if obligation["basis_ref"] is None:
            return "unverified", ["applicability_basis_missing"]
        if due_at is not None and due_at <= evaluated_at:
            return "unverified", ["not_yet_due_time_elapsed"]
        phase_values = [
            value
            for value in (obligation["phase"], obligation["due_phase"])
            if value is not None
        ]
        if phase_values:
            positions = [
                _phase_position(value, current_phase, phase_order)
                for value in phase_values
            ]
            if "past" in positions:
                return "unverified", ["not_yet_due_phase_already_passed"]
            if "current" in positions:
                return "unverified", ["not_yet_due_phase_not_future"]
            if "unknown" in positions:
                return "unverified", ["not_yet_due_phase_unproven"]
            return "not_yet_due", ["not_yet_due_future_phase"]
        if due_at is None:
            return "unverified", ["not_yet_due_due_point_missing"]
        return "not_yet_due", ["not_yet_due_future_due_point"]
    position = _phase_position(obligation["phase"], current_phase, phase_order)
    if position == "current":
        return "required", []
    if position == "future":
        return "not_yet_due", ["phase_after_current"]
    if position == "past":
        return "unverified", ["phase_already_passed"]
    return "unverified", ["phase_position_unproven"]


def _effective_adjudication(
    adjudications,
    result_id,
    evaluated_at,
    *,
    scope_id=None,
    expected_check_ref=None,
    failure_origin=None,
    authority_verifier=None,
):
    resolution = authority_records.resolve_adjudication(
        adjudications,
        result_id=result_id,
        as_of=evaluated_at,
        scope_id=scope_id,
        expected_check_ref=expected_check_ref,
        failure_origin=failure_origin,
        authority_verifier=authority_verifier,
    )
    return resolution.adjudication if resolution.status == "resolved" else None


def _in_scope_failures(
    failures,
    adjudications,
    *,
    universe,
    entry,
    scope,
    phase,
    evaluated_at,
):
    """Mark each failure in/out of scope and apply authorized adjudication resolution."""
    annotated = []
    reasons = []
    for failure in failures:
        record = dict(failure)
        record["in_scope"] = (
            _applicable_to_matches(
                failure["applicable_to"],
                universe=universe,
                entry=entry,
                scope=scope,
                current_phase=phase,
            )
            is None
        )
        if not record["in_scope"]:
            annotated.append(record)
            continue
        resolution = authority_records.resolve_adjudication(
            adjudications,
            result_id=failure["result_id"],
            as_of=evaluated_at,
            scope_id=scope["scope_id"],
            expected_check_ref=entry["expected_check_ref"],
            failure_origin=failure.get("origin_trace"),
        )
        if resolution.status == "conflict":
            record["adjudication_conflict"] = list(resolution.conflicting)
            reasons.append("adjudication_conflict")
            reasons.append("authenticated_conflict_unresolved")
        elif resolution.status != "resolved" or resolution.adjudication is None:
            reasons.append(
                "authenticated_native_failure"
                if failure["failure_kind"] == "native_failure"
                else "authenticated_conflict_unresolved"
            )
        else:
            adjudication = resolution.adjudication
            record["adjudication"] = {
                "disposition": adjudication["disposition"],
                "authority_ref": adjudication["authority_ref"],
                "policy_ref": adjudication["policy_ref"],
            }
        annotated.append(record)
    return annotated, _dedupe(reasons)


def build_obligation_associations(
    universe,
    expected,
    *,
    evaluated_at,
    ref_scope_id=None,
    check_waivers=None,
    _normalized=None,
):
    """Evaluate applicability once per authorized instance and build bidirectional relations.

    Early read-only interface (#189 R5, consumed by #187 R3/R4 and R1
    assessment): derives ``obligation_applicability``, bidirectional
    ``check_to_obligations`` / ``obligation_to_checks``, current ``due_check_refs``
    and ``due_non_check_refs``, and ``cross_check_reasons`` from the authorized
    Universe and Expected scope without mutating inputs or inferring Required
    obligations from executed Checks.
    """
    if _normalized is not None:
        normalized_universe, scope, checks, assessed_at, resolved_waivers = _normalized
    else:
        assessed_at = _datetime(evaluated_at, "assessment_evaluated_at_invalid")
        scope = _select_expected_scope(expected, ref_scope_id)
        checks = _verify_expected_scope(scope)
        normalized_universe = _validate_universe(universe)
        resolved_waivers = (
            _authorized_check_waivers(scope) if check_waivers is None else check_waivers
        )

    phase = normalized_universe["evaluation"]["phase"]
    phase_order = normalized_universe["evaluation"].get("phase_order")
    checks_by_ref = {entry["expected_check_ref"]: entry for entry in checks}
    cross_check_reasons = _cross_check_universe(normalized_universe, scope, checks)

    applicability_by_instance = {}
    obligation_to_checks = {}
    referencing_by_ref = {ref: [] for ref in checks_by_ref}
    check_to_obligations = {ref: [] for ref in checks_by_ref}
    due_check_refs = []
    due_non_check_refs = []
    not_yet_due_obligation_refs = []
    not_applicable_obligation_refs = []
    unverified_obligation_refs = []

    for obligation in normalized_universe["obligations"]:
        inst_ref = obligation["instance_ref"]
        status, reasons = _applicability_status(
            obligation,
            current_phase=phase,
            phase_order=phase_order,
            evaluated_at=assessed_at,
            check_waivers=resolved_waivers,
            expected_checks_by_ref=checks_by_ref,
        )
        applicability_by_instance[inst_ref] = {
            "status": status,
            "reasons": list(reasons),
        }
        if status == "not_yet_due":
            not_yet_due_obligation_refs.append(inst_ref)
        elif status == "not_applicable":
            not_applicable_obligation_refs.append(inst_ref)
        elif status == "unverified":
            unverified_obligation_refs.append(inst_ref)

        if obligation["kind"] == "check":
            unique_refs = tuple(dict.fromkeys(obligation["expected_check_refs"]))
            obligation_to_checks[inst_ref] = unique_refs
            for check_ref in unique_refs:
                if check_ref in referencing_by_ref:
                    referencing_by_ref[check_ref].append(obligation)
                    if inst_ref not in check_to_obligations[check_ref]:
                        check_to_obligations[check_ref].append(inst_ref)
                    if status == "required" and check_ref not in due_check_refs:
                        due_check_refs.append(check_ref)
        elif status == "required":
            due_non_check_refs.append(inst_ref)

    omitted_required_check_refs = tuple(
        sorted(
            entry["expected_check_ref"]
            for entry in checks
            if entry.get("required_by_obligations")
            and not referencing_by_ref.get(entry["expected_check_ref"])
        )
    )
    due_check_names = tuple(
        checks_by_ref[ref].get("name")
        for ref in due_check_refs
        if isinstance(checks_by_ref[ref].get("name"), str)
    )
    return {
        "scope_id": scope["scope_id"],
        "expected_set_ref": scope["expected_set_ref"],
        "universe_ref": normalized_universe["universe_ref"],
        "phase": phase,
        "evaluated_at": assessed_at.isoformat(),
        "obligation_applicability": applicability_by_instance,
        "obligation_to_checks": obligation_to_checks,
        "check_to_obligations": {
            ref: tuple(refs) for ref, refs in check_to_obligations.items()
        },
        "referencing_by_ref": referencing_by_ref,
        "due_check_refs": tuple(due_check_refs),
        "due_check_names": due_check_names,
        "due_non_check_refs": tuple(due_non_check_refs),
        "not_yet_due_obligation_refs": tuple(not_yet_due_obligation_refs),
        "not_applicable_obligation_refs": tuple(not_applicable_obligation_refs),
        "unverified_obligation_refs": tuple(unverified_obligation_refs),
        "omitted_required_check_refs": omitted_required_check_refs,
        "cross_check_reasons": cross_check_reasons,
    }


def _resolve_receipt_for_check(receipt, receipt_map, coverage):
    if coverage is not None:
        bound_ref = coverage.get("source_receipt_ref")
        if bound_ref is not None:
            if receipt_map is not None:
                return receipt_map.get(bound_ref)
            if receipt is not None and receipt.get("receipt_ref") == bound_ref:
                return receipt
            return None
        if coverage.get("source_kind") == "historical_reuse":
            return None
    if receipt is not None:
        return receipt
    if receipt_map and len(receipt_map) == 1:
        return next(iter(receipt_map.values()))
    return None


def _structural_fact(receipt, ref, *, receipt_map=None, coverage=None):
    effective = _resolve_receipt_for_check(receipt, receipt_map, coverage)
    if effective is None:
        return {"status": "not_supplied", "receipt_ref": None}
    entry = effective["entries"].get(ref)
    if entry is None:
        return {"status": "entry_missing", "receipt_ref": effective["receipt_ref"]}
    return {
        "status": "recorded",
        "receipt_ref": effective["receipt_ref"],
        "receipt_status": effective["status"],
        "binding_status": entry.get("binding_status"),
        "native_status": entry.get("native_status"),
        "selected_result_ids": list(entry.get("selected_result_ids") or []),
    }


def _receipt_problems(receipt, ref, coverage, *, receipt_map=None):
    if coverage["admission_status"] != "admitted":
        return []
    if coverage["source_kind"] != "current_run":
        return []
    effective = _resolve_receipt_for_check(receipt, receipt_map, coverage)
    if effective is None:
        return ["receipt_missing_for_current_run"]
    entry = effective["entries"].get(ref)
    if entry is None:
        return ["receipt_entry_missing"]
    reasons = []
    if entry.get("binding_status") != "matched":
        reasons.append("receipt_entry_not_matched")
    selected = set(entry.get("selected_result_ids") or [])
    witnesses = set(coverage["witness_result_ids"])
    if (
        witnesses != selected
        if coverage["complete_witness_set"]
        else coverage["witness_result_id"] not in selected
    ):
        reasons.append("receipt_witness_missing")
    declared = coverage.get("receipt_binding_status")
    if declared is not None and declared != entry.get("binding_status"):
        reasons.append("receipt_binding_status_mismatch")
    return reasons


def _coverage_problems(coverage):
    if coverage["admission_status"] == "rejected":
        return ["admission_coverage_rejected"]
    if coverage["admission_status"] == "unverified":
        return ["admission_coverage_unverified"]
    reasons = []
    if not coverage["issuer_verified"]:
        reasons.append("admission_issuer_unverified")
    if not coverage["raw_result_verified"]:
        reasons.append("admission_raw_result_unverified")
    return reasons


def _required_check_status(reasons, coverage):
    if coverage is not None and coverage["admission_status"] == "rejected":
        return "unmet"
    if "authenticated_native_failure" in reasons:
        return "unmet"
    if reasons:
        return "unverified"
    if coverage is not None and coverage["admission_status"] == "admitted":
        return "satisfied"
    return "unverified"


def _check_instance_row(
    *,
    entry,
    referencing,
    scope,
    universe,
    admission,
    receipt,
    receipt_map=None,
    evaluated_at,
    check_waivers=None,
    expected_checks_by_ref=None,
    cleared_terminal_refs=(),
    applicability_by_instance=None,
):
    ref = entry["expected_check_ref"]
    phase = universe["evaluation"]["phase"]
    phase_order = universe["evaluation"].get("phase_order")
    if applicability_by_instance is not None:
        evaluations = [
            (
                item,
                applicability_by_instance[item["instance_ref"]]["status"],
                applicability_by_instance[item["instance_ref"]]["reasons"],
            )
            for item in referencing
        ]
    else:
        evaluations = [
            (
                item,
                *_applicability_status(
                    item,
                    current_phase=phase,
                    phase_order=phase_order,
                    evaluated_at=evaluated_at,
                    check_waivers=check_waivers,
                    expected_checks_by_ref=expected_checks_by_ref,
                ),
            )
            for item in referencing
        ]
    required_now = [item for item, status, _ in evaluations if status == "required"]
    future_reasons = [
        reasons for _item, status, reasons in evaluations if status == "not_yet_due"
    ]
    problematic = [
        reasons for _item, status, reasons in evaluations if status == "unverified"
    ]
    inapplicable_reasons = [
        reasons for _item, status, reasons in evaluations if status == "not_applicable"
    ]
    structural = _structural_fact(receipt, ref, receipt_map=receipt_map)
    if not required_now:
        if problematic:
            status = "unverified"
            reasons = _dedupe(
                [reason for item_reasons in problematic for reason in item_reasons]
            )
        elif future_reasons:
            status = "not_yet_due"
            reasons = _dedupe(
                [reason for item_reasons in future_reasons for reason in item_reasons]
            )
        elif inapplicable_reasons:
            status = "not_applicable"
            reasons = _dedupe(
                [
                    reason
                    for item_reasons in inapplicable_reasons
                    for reason in item_reasons
                ]
            )
        else:
            status = "unverified"
            reasons = ["obligation_applicability_unresolved"]
        return _instance_row(
            entry,
            scope_id=scope["scope_id"],
            status=status,
            reasons=reasons,
            referencing=referencing,
            structural=structural,
            coverage=None,
            failures=[],
        )

    reasons = []
    if entry.get("applicability", {}).get("status") in INAPPLICABLE_CHECK_STATES:
        reasons.append("check_inapplicable_for_required_obligation")
    if entry.get("definition_status") != "resolved":
        reasons.append("check_definition_unresolved")
    if entry.get("rule_status") != "resolved" and ref not in cleared_terminal_refs:
        reasons.append("check_rule_unresolved")
    coverage = None
    failures = []
    if admission is None:
        reasons.append("trusted_admission_missing")
    else:
        coverage = admission["coverage"].get(ref)
        if coverage is None:
            failures, failure_reasons = _in_scope_failures(
                admission["failures"].get(ref) or [],
                admission["adjudications"].get(ref) or [],
                universe=universe,
                entry=entry,
                scope=scope,
                phase=phase,
                evaluated_at=evaluated_at,
            )
            reasons.extend(failure_reasons)
            if not failure_reasons:
                reasons.append(
                    "admission_remaining_work"
                    if ref in admission["remaining"]
                    else "admission_coverage_missing"
                )
        else:
            structural = _structural_fact(
                receipt, ref, receipt_map=receipt_map, coverage=coverage
            )
            scope_problem = _applicable_to_matches(
                coverage["applicable_to"],
                universe=universe,
                entry=entry,
                scope=scope,
                current_phase=phase,
            )
            if scope_problem is not None:
                reasons.append(scope_problem)
            reasons.extend(_coverage_problems(coverage))
            if (
                coverage["admission_status"] == "admitted"
                and ref in admission["remaining"]
            ):
                reasons.append("admission_admitted_but_remaining")
            reasons.extend(
                _receipt_problems(receipt, ref, coverage, receipt_map=receipt_map)
            )
            failures, failure_reasons = _in_scope_failures(
                admission["failures"].get(ref) or [],
                admission["adjudications"].get(ref) or [],
                universe=universe,
                entry=entry,
                scope=scope,
                phase=phase,
                evaluated_at=evaluated_at,
            )
            reasons.extend(failure_reasons)
    reasons = _dedupe(reasons)
    return _instance_row(
        entry,
        scope_id=scope["scope_id"],
        status=_required_check_status(reasons, coverage),
        reasons=reasons,
        referencing=referencing,
        structural=structural,
        coverage=coverage,
        failures=failures,
    )


def _instance_row(
    entry,
    *,
    scope_id,
    status,
    reasons,
    referencing,
    structural,
    coverage,
    failures,
):
    if status not in INSTANCE_STATUSES:
        raise RequiredAssessmentError("assessment_instance_status_invalid")
    admission_view = None
    if coverage is not None:
        admission_view = {
            "status": coverage["admission_status"],
            "source_kind": coverage["source_kind"],
            "witness_result_id": coverage["witness_result_id"],
            "witness_result_ids": list(coverage["witness_result_ids"]),
            "origin_trace": coverage["origin_trace"],
            "receipt_binding_status": coverage["receipt_binding_status"],
            "reason": coverage["reason"],
        }
        if coverage.get("source_admission_ref") is not None:
            admission_view["source_admission_ref"] = coverage["source_admission_ref"]
            admission_view["source_receipt_ref"] = coverage["source_receipt_ref"]
        for field in ("source_disposition", "witness_origins", "nonselected_origins"):
            if field in coverage:
                admission_view[field] = coverage[field]
    evidence_refs = []
    if coverage is not None:
        evidence_refs.extend(coverage["witness_result_ids"])
    return {
        "scope_id": scope_id,
        "expected_check_ref": entry["expected_check_ref"],
        "check_name": entry.get("name"),
        "status": status,
        "reasons": _dedupe(reasons),
        "applicability": dict(entry.get("applicability") or {}),
        "definition_status": entry.get("definition_status"),
        "rule_status": entry.get("rule_status"),
        "obligation_instance_refs": [item["instance_ref"] for item in referencing],
        "admission": admission_view,
        "structural": structural,
        "authenticated_failures": failures,
        "evidence_refs": evidence_refs,
    }


def _non_check_evidence_usable(evidence, obligation, universe, evaluated_at):
    """Return a reason code when one evidence record cannot support the instance.

    The authorized obligation declares which candidate subject fields the
    verifier must have actually checked. A source/commit-level obligation may
    require only the commit identity; an artifact-level obligation must bind the
    actual artifact digest. Matching any single field is never enough.
    """
    if (
        evidence["verifier_ref"] != obligation["verifier_ref"]
        or evidence["verifier_authorization_ref"]
        != obligation["verifier_authorization_ref"]
        or evidence["verification_rule_ref"] != obligation["verification_rule_ref"]
    ):
        return "non_check_verifier_mismatch"
    if evidence["evaluated_at"] > evaluated_at:
        return "non_check_evidence_not_yet_valid"
    if evidence["valid_until"] is not None and evidence["valid_until"] < evaluated_at:
        return "non_check_evidence_expired"
    if evidence["revoked_at"] is not None:
        return "non_check_evidence_revoked"
    candidate = universe["evaluation"].get("candidate") or {}
    for field in obligation["required_subject_fields"]:
        if candidate.get(field) is None:
            return "non_check_subject_identity_missing"
        if evidence["subject_ref"].get(field) is None:
            return "non_check_subject_incomplete"
        if evidence["subject_ref"][field] != candidate[field]:
            return "non_check_subject_mismatch"
    for key, value in evidence["subject_ref"].items():
        if key in candidate and candidate[key] != value:
            return "non_check_subject_mismatch"
    return None


def _obligation_row(
    obligation,
    *,
    status,
    reasons,
    check_instance_refs=None,
    evidence_refs=None,
):
    if status not in INSTANCE_STATUSES:
        raise RequiredAssessmentError("assessment_instance_status_invalid")
    return {
        "instance_ref": obligation["instance_ref"],
        "obligation_ref": obligation["obligation_ref"],
        "kind": obligation["kind"],
        "target_ref": obligation["target_ref"],
        "action": obligation["action"],
        "phase": obligation["phase"],
        "candidate_digest": obligation["candidate_digest"],
        "source_digest": obligation["source_digest"],
        "applicability": obligation["applicability"],
        "required_subject_fields": list(obligation["required_subject_fields"]),
        "status": status,
        "reasons": _dedupe(reasons),
        "check_instances": list(check_instance_refs or ()),
        "evidence_refs": list(evidence_refs or ()),
    }


def _non_check_obligation_row(
    obligation,
    *,
    universe,
    evaluated_at,
    evidence_by_instance,
    applicability_by_instance=None,
):
    phase = universe["evaluation"]["phase"]
    phase_order = universe["evaluation"].get("phase_order")
    if applicability_by_instance is not None:
        precomputed = applicability_by_instance[obligation["instance_ref"]]
        status, reasons = precomputed["status"], list(precomputed["reasons"])
    else:
        status, reasons = _applicability_status(
            obligation,
            current_phase=phase,
            phase_order=phase_order,
            evaluated_at=evaluated_at,
        )
    if status != "required":
        return _obligation_row(obligation, status=status, reasons=reasons)
    if (
        obligation["verifier_ref"] is None
        or obligation["verifier_authorization_ref"] is None
        or obligation["verification_rule_ref"] is None
    ):
        return _obligation_row(
            obligation, status="unverified", reasons=["non_check_verifier_unbound"]
        )
    if not obligation["required_subject_fields"]:
        return _obligation_row(
            obligation,
            status="unverified",
            reasons=["non_check_subject_requirement_missing"],
        )
    entries = evidence_by_instance.get(obligation["instance_ref"], [])
    if not entries:
        return _obligation_row(
            obligation, status="unverified", reasons=["non_check_evidence_missing"]
        )
    usable = []
    unusable_reasons = []
    for evidence in entries:
        problem = _non_check_evidence_usable(
            evidence, obligation, universe, evaluated_at
        )
        if problem is None:
            usable.append(evidence)
        else:
            unusable_reasons.append(problem)
    if not usable:
        return _obligation_row(
            obligation,
            status="unverified",
            reasons=_dedupe(unusable_reasons) or ["non_check_evidence_unusable"],
        )
    results = {evidence["result"] for evidence in usable}
    evidence_refs = [evidence["evidence_ref"] for evidence in usable]
    if results == {"satisfied"}:
        return _obligation_row(
            obligation,
            status="satisfied",
            reasons=[],
            evidence_refs=evidence_refs,
        )
    if results == {"unmet"}:
        return _obligation_row(
            obligation,
            status="unmet",
            reasons=["non_check_verified_unmet"],
            evidence_refs=evidence_refs,
        )
    if "unverified" in results:
        reasons = _dedupe(
            [
                evidence.get("reason") or "non_check_evidence_unverified"
                for evidence in usable
                if evidence["result"] == "unverified"
            ]
        )
        return _obligation_row(
            obligation,
            status="unverified",
            reasons=reasons,
            evidence_refs=evidence_refs,
        )
    return _obligation_row(
        obligation,
        status="unverified",
        reasons=["non_check_evidence_conflict"],
        evidence_refs=evidence_refs,
    )


def _check_obligation_row(
    obligation,
    *,
    check_rows_by_ref,
    evaluated_at,
    phase,
    phase_order,
    check_waivers=None,
    expected_checks_by_ref=None,
    applicability_by_instance=None,
):
    if applicability_by_instance is not None:
        precomputed = applicability_by_instance[obligation["instance_ref"]]
        status, reasons = precomputed["status"], list(precomputed["reasons"])
    else:
        status, reasons = _applicability_status(
            obligation,
            current_phase=phase,
            phase_order=phase_order,
            evaluated_at=evaluated_at,
            check_waivers=check_waivers,
            expected_checks_by_ref=expected_checks_by_ref,
        )
    if status != "required":
        return _obligation_row(
            obligation,
            status=status,
            reasons=reasons,
            check_instance_refs=[
                ref
                for ref in obligation["expected_check_refs"]
                if ref in check_rows_by_ref
            ],
        )
    rows = [
        check_rows_by_ref[ref]
        for ref in obligation["expected_check_refs"]
        if ref in check_rows_by_ref
    ]
    if len(rows) != len(obligation["expected_check_refs"]):
        return _obligation_row(
            obligation,
            status="unverified",
            reasons=["obligation_check_instance_unresolved"],
            check_instance_refs=[row["expected_check_ref"] for row in rows],
        )
    statuses = {row["status"] for row in rows}
    if statuses == {"satisfied"}:
        status = "satisfied"
    elif "unmet" in statuses:
        status = "unmet"
    else:
        status = "unverified"
    evidence_refs = [ref for row in rows for ref in row.get("evidence_refs", [])]
    return _obligation_row(
        obligation,
        status=status,
        reasons=_dedupe([reason for row in rows for reason in row["reasons"]]),
        check_instance_refs=list(obligation["expected_check_refs"]),
        evidence_refs=evidence_refs,
    )


def _summary(obligations, check_instances):
    def counts(rows):
        result = {"total": len(rows)}
        for status in sorted(INSTANCE_STATUSES):
            result[status] = sum(row["status"] == status for row in rows)
        return result

    return {
        "obligations": counts(obligations),
        "check_instances": counts(check_instances),
    }


def _assemble(
    *,
    scope,
    universe,
    admission,
    receipt,
    receipt_map=None,
    obligations,
    check_instances,
    evaluated_at,
    verification,
    cross_check_reasons,
    contract_sample,
    ignored_evidence,
    authority_verified,
    check_domain_verified,
    universe_verified,
    evidence_satisfied,
    phase_verification=None,
    universe_source_verification=None,
    terminal_expected_verification=None,
):
    blocked_reasons = []
    if not authority_verified:
        blocked_reasons.extend(
            f"authority:{reason}" for reason in verification["authority"]["reasons"]
        )
    if not check_domain_verified:
        blocked_reasons.extend(
            f"check_domain:{reason}"
            for reason in verification["check_domain"]["reasons"]
        )
    if not universe_verified:
        blocked_reasons.extend(
            f"obligations_universe:{reason}"
            for reason in verification["obligations_universe"]["reasons"]
        )
    if not evidence_satisfied:
        for row in obligations:
            if row["status"] in {"unmet", "unverified"}:
                blocked_reasons.extend(
                    f"obligation:{row['instance_ref']}:{reason}"
                    for reason in row["reasons"]
                )
        for row in check_instances:
            if row["status"] in {"unmet", "unverified"}:
                blocked_reasons.extend(
                    f"check_instance:{row['expected_check_ref']}:{reason}"
                    for reason in row["reasons"]
                )
    blocked_reasons = _dedupe(blocked_reasons)
    status = (
        "passed"
        if authority_verified
        and check_domain_verified
        and universe_verified
        and evidence_satisfied
        else "blocked"
    )
    if status == "passed" and blocked_reasons:
        raise RequiredAssessmentError("assessment_gate_inconsistent")
    if status == "blocked" and not blocked_reasons:
        raise RequiredAssessmentError("assessment_gate_inconsistent")
    limitations = [
        "assessment_does_not_publish_github_check",
        "assessment_does_not_read_server_rulesets",
        "assessment_does_not_authorize_release_publication",
        "trusted_admission_consumed_from_upstream_contract",
    ]
    if contract_sample:
        limitations.append("contract_sample_inputs_not_production_admission")
    if admission is None:
        limitations.append("trusted_admission_not_supplied")
    if not evidence_satisfied:
        limitations.append("evidence_satisfaction_incomplete")
    authority = universe["authority"]
    assessment = {
        "kind": ASSESSMENT_KIND,
        "schema_version": ASSESSMENT_VERSION,
        "status": status,
        "consumer": scope.get("consumer"),
        "context": universe["evaluation"]["context"],
        "action": universe["evaluation"]["action"],
        "target": universe["evaluation"]["target"],
        "phase": universe["evaluation"]["phase"],
        "refs": universe["evaluation"]["refs"],
        "candidate": universe["evaluation"].get("candidate"),
        "evaluated_at": evaluated_at.isoformat(),
        "inputs": {
            "profile": dict(universe["profile"]),
            "authority": {
                "status": authority["status"],
                "source_ref": authority["source_ref"],
                "approved_at": authority["approved_at"].isoformat(),
                "effective_at": authority["effective_at"].isoformat(),
                "valid_from": (
                    authority["valid_from"].isoformat()
                    if authority["valid_from"] is not None
                    else None
                ),
                "valid_until": (
                    authority["valid_until"].isoformat()
                    if authority["valid_until"] is not None
                    else None
                ),
                "revoked_at": (
                    authority["revoked_at"].isoformat()
                    if authority["revoked_at"] is not None
                    else None
                ),
                "evaluated_at": authority["evaluated_at"].isoformat(),
            },
            "governance_domain": {
                "closure_status": universe["governance_domain"]["closure_status"],
                "closure_ref": universe["governance_domain"]["closure_ref"],
                "scope": universe["governance_domain"]["scope"],
            },
            "check_domain": dict(universe["check_domain"]),
            "universe_status": universe["universe_status"],
            "universe_reason": universe["reason"],
            "universe_ref": universe["universe_ref"],
            "admission_ref": (
                admission["admission_ref"] if admission is not None else None
            ),
            **(
                {
                    "admission_schema_version": admission["schema_version"],
                    "admission_source_verifications": admission["source_verifications"],
                    "admission_observations_reconciled": admission[
                        "all_observations_reconciled"
                    ],
                    "receipt_refs": sorted((receipt_map or {}).keys()),
                }
                if admission is not None
                and admission.get("source_verifications") is not None
                else {
                    "admission_source_verification": admission["source_verification"],
                    "admission_observations_reconciled": admission[
                        "all_observations_reconciled"
                    ],
                }
                if admission is not None
                and admission["source_verification"] is not None
                else {}
            ),
            **(
                {"phase_verification": phase_verification}
                if phase_verification is not None
                else {}
            ),
            **(
                {"universe_source_verification": universe_source_verification}
                if universe_source_verification is not None
                else {}
            ),
            **(
                {"terminal_expected_verification": terminal_expected_verification}
                if terminal_expected_verification is not None
                else {}
            ),
            "receipt_ref": (
                receipt["receipt_ref"]
                if receipt is not None
                and (receipt_map is None or len(receipt_map) <= 1)
                else None
            ),
            "contract_sample": contract_sample,
        },
        "verification": verification,
        "cross_check_reasons": cross_check_reasons,
        "obligations": obligations,
        "check_instances": check_instances,
        "summary": _summary(obligations, check_instances),
        "non_check_evidence_ignored": ignored_evidence,
        "blocked_reasons": blocked_reasons,
        "limitations": limitations,
        "assessment_ref": None,
    }
    assessment["assessment_ref"] = _digest(
        {key: value for key, value in assessment.items() if key != "assessment_ref"}
    )
    return assessment


def assess_required_obligations(
    *,
    universe,
    expected,
    evaluated_at,
    admission=None,
    receipt=None,
    receipts=(),
    non_check_evidence=None,
    ref_scope_id=None,
    admission_source_authority=None,
    admission_current_authorization=None,
    admission_adjudications=(),
    admission_contract_sample=False,
    phase_authority=None,
    universe_authority=None,
    terminal_bindings=(),
):
    """Assess the complete current Required Obligations for one staged scope.

    ``universe`` is the authorized #66-B2 obligations projection (Profile
    identity, authority window, governance-domain closure, evaluation input,
    Check domain identity and the obligation instances). ``expected`` is the
    #66-B v2 Check projection; pass ``ref_scope_id`` for one child of a multi-ref
    container. ``admission`` accepts a #63 v1/v2 Gate Projection, a single raw
    Actions T1-a/T2 source, or a sequence of Actions T1-a/T2 sources (projected
    into Mixed Gate v2). ``receipt`` and ``receipts`` carry the #66-C structural
    receipts bound to T1-a sources. ``non_check_evidence`` is the normalized
    domain evidence document, and optional ``terminal_bindings`` carries
    verified #52-D4 bindings for post-completion ``weaver_terminal``.

    The returned Assessment is additive and versioned. Contract samples may be
    passed to verify the aggregation logic, but they are labeled and never claim
    a production trusted chain, a GitHub Check, a server Rule or a Release
    authorization.
    """
    assessed_at = _datetime(evaluated_at, "assessment_evaluated_at_invalid")
    scope = _select_expected_scope(expected, ref_scope_id)
    checks = _verify_expected_scope(scope)
    normalized_universe = _validate_universe(universe)
    try:
        terminal_by_ref = reconciliation.normalize_terminal_bindings(
            terminal_bindings, {entry["expected_check_ref"] for entry in checks}, scope
        )
    except reconciliation.ReconciliationError as error:
        raise RequiredAssessmentError(error.code) from None
    raw_admission = admission
    if receipts is not None and not isinstance(receipts, (list, tuple)):
        raise RequiredAssessmentError("receipt_invalid")
    raw_receipt_inputs = []
    if receipt is not None:
        raw_receipt_inputs.append(receipt)
    if receipts:
        raw_receipt_inputs.extend(receipts)

    projected_mixed = isinstance(admission, (list, tuple))
    projected = (
        isinstance(admission, dict)
        and admission.get("phase") is None
        and admission.get("kind")
        in {
            evidence_admission.ADMISSION_KIND,
            evidence_admission.HISTORICAL_REUSE_KIND,
        }
    )
    issued = (
        isinstance(admission, dict)
        and admission.get("phase") == ADMISSION_PHASE
        and (
            isinstance(admission.get("source_verification"), dict)
            or isinstance(admission.get("source_verifications"), list)
        )
    )
    if projected_mixed:
        evaluation = _projection_evaluation(normalized_universe)
        try:
            admission = evidence_admission.project_mixed_gate_admission(
                admission,
                expected=expected,
                evaluation=evaluation,
                current_authorization=admission_current_authorization,
                source_authority=admission_source_authority,
                receipts=raw_receipt_inputs,
                adjudications=admission_adjudications,
                assessed_at=assessed_at.isoformat(),
                contract_sample=admission_contract_sample,
                ref_scope_id=ref_scope_id,
            )
        except evidence_admission.AdmissionError as error:
            raise RequiredAssessmentError(
                error.code, native_code=error.native_code
            ) from None
        projected = True
        issued = False
    elif projected:
        evaluation = _projection_evaluation(normalized_universe)
        single_receipt = receipt
        if single_receipt is None and len(raw_receipt_inputs) == 1:
            single_receipt = raw_receipt_inputs[0]
        try:
            admission = evidence_admission.project_t1_t2_gate_admission(
                admission,
                expected=expected,
                evaluation=evaluation,
                current_authorization=admission_current_authorization,
                source_authority=admission_source_authority,
                receipt=single_receipt,
                adjudications=admission_adjudications,
                assessed_at=assessed_at.isoformat(),
                contract_sample=admission_contract_sample,
                ref_scope_id=ref_scope_id,
            )
        except evidence_admission.AdmissionError as error:
            raise RequiredAssessmentError(
                error.code, native_code=error.native_code
            ) from None
        issued = False
    elif issued:
        verify_mixed_gate_projection(
            admission,
            scope=scope,
            universe=normalized_universe,
            current_authorization=admission_current_authorization,
            source_authority=admission_source_authority,
            assessed_at=assessed_at.isoformat(),
        )
    admission_facts = (
        _validate_admission(
            admission, scope, checks, projected=projected, issued=issued
        )
        if admission is not None
        else None
    )
    receipt_facts, receipt_map, _ = _collect_receipt_facts(receipt, receipts, scope)
    _require_source_receipt_identity(admission_facts, receipt_facts, receipt_map)
    evidence_facts = (
        _validate_non_check_evidence(non_check_evidence)
        if non_check_evidence is not None
        else None
    )

    contract_sample = bool(
        normalized_universe["contract_sample"]
        or (admission_facts is not None and admission_facts["contract_sample"])
        or (evidence_facts is not None and evidence_facts["contract_sample"])
    )
    checks_by_ref = {entry["expected_check_ref"]: entry for entry in checks}
    check_waivers = _authorized_check_waivers(scope)
    associations = build_obligation_associations(
        normalized_universe,
        expected,
        evaluated_at=assessed_at,
        ref_scope_id=ref_scope_id,
        check_waivers=check_waivers,
        _normalized=(normalized_universe, scope, checks, assessed_at, check_waivers),
    )
    cross_check_reasons = associations["cross_check_reasons"]
    applicability_by_instance = associations["obligation_applicability"]
    authority_verified, authority_reasons = _authority_fact(
        normalized_universe, assessed_at
    )
    if admission_facts is not None and (
        admission_facts["source_verification"]
        or admission_facts.get("source_verifications")
    ):
        authorized_at = normalized_universe["evaluation"]["evaluated_at"]
        if assessed_at < authorized_at:
            authority_reasons = _dedupe(
                [
                    *authority_reasons,
                    "admission_before_authorized_evaluation",
                ]
            )
            authority_verified = False
    phase_verification, phase_reason = _verify_phase_authority(
        scope, normalized_universe, phase_authority
    )
    cleared_terminal_refs = _authorized_terminal_closures(
        scope,
        checks,
        terminal_by_ref=terminal_by_ref,
        phase_verification=phase_verification,
        receipt_facts=receipt_facts,
        receipt_map=receipt_map,
        admission_facts=admission_facts,
        raw_admission=raw_admission,
    )
    check_domain_verified, check_domain_reasons, terminal_domain_cleared = (
        _check_domain_fact(
            scope,
            checks,
            phase_verification_reason=phase_reason,
            cleared_terminal_refs=cleared_terminal_refs,
        )
    )
    terminal_expected_verification = (
        {
            "status": "verified",
            "reason": "applicability_or_changeset_incomplete",
            "phase_witness_verified": True,
            "binding_refs": dict(sorted(cleared_terminal_refs.items())),
        }
        if terminal_domain_cleared
        else None
    )
    universe_verified, universe_reasons = _universe_fact(
        normalized_universe, cross_check_reasons
    )
    universe_source_verification, universe_issuer_reason = _verify_universe_authority(
        normalized_universe,
        scope,
        universe_authority,
        contract_sample=contract_sample,
        authority_verified=authority_verified,
        universe_verified=universe_verified,
    )
    if universe_issuer_reason is not None:
        authority_reasons = _dedupe([*authority_reasons, universe_issuer_reason])
        authority_verified = False
        universe_reasons = _dedupe([*universe_reasons, universe_issuer_reason])
        universe_verified = False
    elif not contract_sample and universe_source_verification is None:
        if authority_verified:
            authority_reasons = _dedupe(
                [*authority_reasons, "universe_source_unverified"]
            )
            authority_verified = False
        if universe_verified:
            universe_reasons = _dedupe(
                [*universe_reasons, "universe_source_unverified"]
            )
            universe_verified = False

    phase = normalized_universe["evaluation"]["phase"]
    referencing_by_ref = associations["referencing_by_ref"]

    check_rows = []
    check_rows_by_ref = {}
    for ref, entry in checks_by_ref.items():
        referencing = referencing_by_ref.get(ref, [])
        if not referencing:
            continue
        row = _check_instance_row(
            entry=entry,
            referencing=referencing,
            scope=scope,
            universe=normalized_universe,
            admission=admission_facts,
            receipt=receipt_facts,
            receipt_map=receipt_map,
            evaluated_at=assessed_at,
            check_waivers=check_waivers,
            expected_checks_by_ref=checks_by_ref,
            cleared_terminal_refs=cleared_terminal_refs,
            applicability_by_instance=applicability_by_instance,
        )
        check_rows.append(row)
        check_rows_by_ref[ref] = row

    for ref in associations["omitted_required_check_refs"]:
        row = _instance_row(
            checks_by_ref[ref],
            scope_id=scope["scope_id"],
            status="unverified",
            reasons=["required_check_omitted_by_universe"],
            referencing=[],
            structural=_structural_fact(receipt_facts, ref, receipt_map=receipt_map),
            coverage=None,
            failures=[],
        )
        check_rows.append(row)
        check_rows_by_ref[ref] = row

    evidence_by_instance = {}
    ignored_evidence = 0
    if evidence_facts is not None:
        universe_instances = {
            obligation["instance_ref"]
            for obligation in normalized_universe["obligations"]
            if obligation["kind"] == "non_check"
        }
        for evidence in evidence_facts["entries"]:
            if evidence["instance_ref"] in universe_instances:
                evidence_by_instance.setdefault(evidence["instance_ref"], []).append(
                    evidence
                )
            else:
                ignored_evidence += 1

    obligation_rows = []
    phase_order = normalized_universe["evaluation"].get("phase_order")
    for obligation in normalized_universe["obligations"]:
        if obligation["kind"] == "check":
            row = _check_obligation_row(
                obligation,
                check_rows_by_ref=check_rows_by_ref,
                evaluated_at=assessed_at,
                phase=phase,
                phase_order=phase_order,
                check_waivers=check_waivers,
                expected_checks_by_ref=checks_by_ref,
                applicability_by_instance=applicability_by_instance,
            )
        else:
            row = _non_check_obligation_row(
                obligation,
                universe=normalized_universe,
                evaluated_at=assessed_at,
                evidence_by_instance=evidence_by_instance,
                applicability_by_instance=applicability_by_instance,
            )
        obligation_rows.append(row)

    evidence_reasons = []
    for row in obligation_rows:
        if row["status"] == "unmet":
            evidence_reasons.append("obligation_unmet")
        elif row["status"] == "unverified":
            evidence_reasons.append("obligation_unverified")
    for row in check_rows:
        if row["status"] in {"unmet", "unverified"}:
            evidence_reasons.append("check_instance_unsatisfied")
    evidence_reasons = _dedupe(evidence_reasons)
    evidence_satisfied = not evidence_reasons
    verification = {
        "authority": {
            "status": "verified" if authority_verified else "unverified",
            "reasons": authority_reasons,
        },
        "check_domain": {
            "status": "verified" if check_domain_verified else "unverified",
            "reasons": check_domain_reasons,
        },
        "obligations_universe": {
            "status": "verified" if universe_verified else "unverified",
            "reasons": universe_reasons,
        },
        "evidence_satisfaction": {
            "status": "satisfied" if evidence_satisfied else "unsatisfied",
            "reasons": evidence_reasons,
        },
    }
    return _assemble(
        scope=scope,
        universe=normalized_universe,
        admission=admission_facts,
        receipt=receipt_facts,
        receipt_map=receipt_map,
        obligations=obligation_rows,
        check_instances=check_rows,
        evaluated_at=assessed_at,
        verification=verification,
        cross_check_reasons=cross_check_reasons,
        contract_sample=contract_sample,
        ignored_evidence=ignored_evidence,
        authority_verified=authority_verified,
        check_domain_verified=check_domain_verified,
        universe_verified=universe_verified,
        evidence_satisfied=evidence_satisfied,
        phase_verification=phase_verification,
        universe_source_verification=universe_source_verification,
        terminal_expected_verification=terminal_expected_verification,
    )


def _validate_saved_origin_record(
    origin,
    code,
    *,
    require_receipt_fields=False,
    require_passed=False,
    allow_missing_native_status=False,
):
    """Validate one witness/nonselected origin record on a saved Assessment."""
    parsed = _origin_trace(origin, code)
    report_ref = origin.get("report_ref")
    if report_ref is not None:
        try:
            reconciliation._report_ref(report_ref, code)
        except reconciliation.ReconciliationError:
            raise RequiredAssessmentError(code) from None
    elif require_receipt_fields:
        raise RequiredAssessmentError(code)

    job_receipt_ref = origin.get("job_receipt_ref")
    if job_receipt_ref is not None:
        _internal_ref(job_receipt_ref, code)
    elif require_receipt_fields:
        raise RequiredAssessmentError(code)

    native_status = origin.get("native_status")
    if native_status is not None:
        _text(native_status, code)
    if require_passed:
        if native_status is None:
            if not allow_missing_native_status:
                raise RequiredAssessmentError(code)
        elif native_status != "passed":
            raise RequiredAssessmentError(code)

    native_exit_code = origin.get("native_exit_code")
    if native_exit_code is not None:
        if type(native_exit_code) is not int:
            raise RequiredAssessmentError(code)
        if require_passed and native_exit_code != 0:
            raise RequiredAssessmentError(code)
    return parsed


def validate_assessment(assessment):
    """Validate an Assessment, recompute its ref and enforce gate consistency."""
    if not isinstance(assessment, dict):
        raise RequiredAssessmentError("assessment_invalid")
    if assessment.get("kind") != ASSESSMENT_KIND:
        raise RequiredAssessmentError("assessment_kind_invalid")
    if not _is_exact_version(assessment.get("schema_version"), ASSESSMENT_VERSION):
        raise RequiredAssessmentError("assessment_schema_unsupported")
    stored_ref = _internal_ref(
        assessment.get("assessment_ref"), "assessment_ref_invalid"
    )
    payload = {
        key: value for key, value in assessment.items() if key != "assessment_ref"
    }
    if _digest(payload) != stored_ref:
        raise RequiredAssessmentError("assessment_ref_mismatch")
    status = assessment.get("status")
    if status not in GATE_STATUSES:
        raise RequiredAssessmentError("assessment_status_invalid")
    evaluated_at = _datetime(assessment.get("evaluated_at"), "assessment_invalid")
    inputs = assessment.get("inputs")
    if not isinstance(inputs, dict):
        raise RequiredAssessmentError("assessment_inputs_invalid")
    check_domain_inputs = inputs.get("check_domain")
    authority_inputs = inputs.get("authority")
    if not isinstance(check_domain_inputs, dict) or not isinstance(
        authority_inputs, dict
    ):
        raise RequiredAssessmentError("assessment_inputs_invalid")
    scope_id = _internal_ref(
        check_domain_inputs.get("scope_id"), "assessment_inputs_invalid"
    )
    _internal_ref(
        check_domain_inputs.get("expected_set_ref"), "assessment_inputs_invalid"
    )
    _internal_ref(inputs.get("universe_ref"), "assessment_inputs_invalid")
    for key in ("admission_ref", "receipt_ref"):
        if inputs.get(key) is not None:
            _internal_ref(inputs[key], "assessment_inputs_invalid")

    has_v1_proof = "admission_source_verification" in inputs
    has_v2_proofs = "admission_source_verifications" in inputs
    has_adm_ver = "admission_schema_version" in inputs
    has_receipt_refs = "receipt_refs" in inputs
    if has_adm_ver:
        raw_adm_ver = inputs["admission_schema_version"]
        if (
            type(raw_adm_ver) is not int
            or raw_adm_ver not in SUPPORTED_ADMISSION_VERSIONS
        ):
            raise RequiredAssessmentError("assessment_admission_source_invalid")
    if has_v1_proof and (has_v2_proofs or has_adm_ver or has_receipt_refs):
        raise RequiredAssessmentError("assessment_admission_source_invalid")
    v2_grouped_present = (
        has_v2_proofs
        or has_receipt_refs
        or (
            has_adm_ver
            and _is_exact_version(
                inputs["admission_schema_version"], MIXED_ADMISSION_VERSION
            )
        )
    )
    if v2_grouped_present and not (
        has_v2_proofs
        and has_adm_ver
        and _is_exact_version(
            inputs["admission_schema_version"], MIXED_ADMISSION_VERSION
        )
        and has_receipt_refs
        and "admission_observations_reconciled" in inputs
    ):
        raise RequiredAssessmentError("assessment_admission_source_invalid")
    if has_v1_proof and "admission_observations_reconciled" not in inputs:
        raise RequiredAssessmentError("assessment_admission_source_invalid")

    v1_proof = None
    if has_v1_proof:
        code = "assessment_admission_source_invalid"
        proof = inputs["admission_source_verification"]
        if (
            not isinstance(proof, dict)
            or proof.get("status") != "verified"
            or proof.get("source_kind")
            not in {
                evidence_admission.ADMISSION_KIND,
                evidence_admission.HISTORICAL_REUSE_KIND,
            }
            or proof.get("universe_ref") != inputs["universe_ref"]
            or proof.get("scope_id") != scope_id
            or proof.get("expected_set_ref") != check_domain_inputs["expected_set_ref"]
        ):
            raise RequiredAssessmentError(code)
        _internal_ref(inputs.get("admission_ref"), code)
        _internal_ref(proof.get("source_admission_ref"), code)
        _internal_ref(proof.get("current_authorization_ref"), code)
        _evidence_ref(proof.get("issuer_ref"), code)
        _evidence_ref(proof.get("verification_ref"), code)
        _optional_internal_ref(proof.get("adjudications_ref"), code)
        reconciled = inputs.get("admission_observations_reconciled")
        source_receipt = proof.get("source_receipt_ref")
        if proof["source_kind"] == evidence_admission.ADMISSION_KIND:
            _internal_ref(source_receipt, code)
            if inputs.get("receipt_ref") is not None:
                if inputs["receipt_ref"] != source_receipt:
                    raise RequiredAssessmentError(code)
                _flag(reconciled, code)
            elif status == "passed" and reconciled is not None:
                raise RequiredAssessmentError(code)
        elif source_receipt is not None or reconciled is not None:
            raise RequiredAssessmentError(code)
        v1_proof = proof

    v2_proofs_by_source_ref = None
    v2_t1_receipt_refs = set()
    v2_receipt_refs_set = set()
    if has_v2_proofs:
        code = "assessment_admission_source_invalid"
        if not _is_exact_version(
            inputs.get("admission_schema_version"), MIXED_ADMISSION_VERSION
        ):
            raise RequiredAssessmentError(code)
        proofs = inputs["admission_source_verifications"]
        if not isinstance(proofs, list) or not proofs:
            raise RequiredAssessmentError(code)
        _internal_ref(inputs.get("admission_ref"), code)
        v2_proofs_by_source_ref = {}
        v2_auth_refs = set()
        v2_adj_refs = set()
        for proof in proofs:
            if (
                not isinstance(proof, dict)
                or proof.get("status") != "verified"
                or proof.get("source_kind")
                not in {
                    evidence_admission.ADMISSION_KIND,
                    evidence_admission.HISTORICAL_REUSE_KIND,
                }
                or proof.get("universe_ref") != inputs["universe_ref"]
                or proof.get("scope_id") != scope_id
                or proof.get("expected_set_ref")
                != check_domain_inputs["expected_set_ref"]
            ):
                raise RequiredAssessmentError(code)
            src_ref = _internal_ref(proof.get("source_admission_ref"), code)
            if src_ref in v2_proofs_by_source_ref:
                raise RequiredAssessmentError(code)
            v2_proofs_by_source_ref[src_ref] = proof
            auth_ref = _internal_ref(proof.get("current_authorization_ref"), code)
            v2_auth_refs.add(auth_ref)
            _evidence_ref(proof.get("issuer_ref"), code)
            _evidence_ref(proof.get("verification_ref"), code)
            adj_ref = _optional_internal_ref(proof.get("adjudications_ref"), code)
            v2_adj_refs.add(adj_ref)
            src_receipt = proof.get("source_receipt_ref")
            if proof["source_kind"] == evidence_admission.ADMISSION_KIND:
                _internal_ref(src_receipt, code)
                if src_receipt in v2_t1_receipt_refs:
                    raise RequiredAssessmentError(code)
                v2_t1_receipt_refs.add(src_receipt)
            elif src_receipt is not None:
                raise RequiredAssessmentError(code)
        if len(v2_auth_refs) != 1 or len(v2_adj_refs) != 1:
            raise RequiredAssessmentError(code)
        raw_receipt_refs = inputs.get("receipt_refs")
        if not isinstance(raw_receipt_refs, list):
            raise RequiredAssessmentError(code)
        receipt_refs = [_internal_ref(item, code) for item in raw_receipt_refs]
        if len(receipt_refs) != len(set(receipt_refs)):
            raise RequiredAssessmentError(code)
        v2_receipt_refs_set = set(receipt_refs)
        if not v2_receipt_refs_set.issubset(v2_t1_receipt_refs):
            raise RequiredAssessmentError(code)
        reconciled = inputs.get("admission_observations_reconciled")
        if not v2_t1_receipt_refs:
            if (
                receipt_refs
                or inputs.get("receipt_ref") is not None
                or reconciled is not None
            ):
                raise RequiredAssessmentError(code)
        else:
            if len(receipt_refs) == 1:
                if inputs.get("receipt_ref") != receipt_refs[0]:
                    raise RequiredAssessmentError(code)
            elif inputs.get("receipt_ref") is not None:
                raise RequiredAssessmentError(code)
            if reconciled is not None:
                _flag(reconciled, code)
    if "phase_verification" in inputs:
        code = "assessment_phase_verification_invalid"
        proof = inputs["phase_verification"]
        profile_inputs = inputs.get("profile")
        if (
            not isinstance(proof, dict)
            or not isinstance(profile_inputs, dict)
            or proof.get("status") != "verified"
            or proof.get("scope_id") != scope_id
            or proof.get("expected_set_ref") != check_domain_inputs["expected_set_ref"]
            or proof.get("phase") != assessment.get("phase")
            or proof.get("profile_sha256") != profile_inputs.get("profile_sha256")
            or proof.get("universe_ref") != inputs["universe_ref"]
        ):
            raise RequiredAssessmentError(code)
        _internal_ref(proof.get("proof_ref"), code)
        _evidence_ref(proof.get("issuer_ref"), code)
        _evidence_ref(proof.get("verification_ref"), code)
    if "universe_source_verification" in inputs:
        code = "assessment_universe_source_invalid"
        proof = inputs["universe_source_verification"]
        profile_inputs = inputs.get("profile")
        governance_inputs = inputs.get("governance_domain")
        if (
            not isinstance(proof, dict)
            or not isinstance(profile_inputs, dict)
            or not isinstance(governance_inputs, dict)
            or proof.get("status") != "verified"
            or proof.get("universe_ref") != inputs["universe_ref"]
            or proof.get("profile_sha256") != profile_inputs.get("profile_sha256")
            or proof.get("scope_id") != scope_id
            or proof.get("expected_set_ref") != check_domain_inputs["expected_set_ref"]
            or (
                proof.get("profile_ref") is not None
                and proof.get("profile_ref") != profile_inputs.get("profile_ref")
            )
            or (
                proof.get("profile_revision") is not None
                and proof.get("profile_revision")
                != profile_inputs.get("profile_revision")
            )
            or (
                proof.get("approval_source") is not None
                and proof.get("approval_source")
                != profile_inputs.get("approval_source")
            )
            or (
                proof.get("approval_digest") is not None
                and proof.get("approval_digest")
                != profile_inputs.get("approval_digest")
            )
            or (
                proof.get("authority_source_ref") is not None
                and proof.get("authority_source_ref")
                != authority_inputs.get("source_ref")
            )
            or (
                proof.get("closure_ref") is not None
                and proof.get("closure_ref") != governance_inputs.get("closure_ref")
            )
        ):
            raise RequiredAssessmentError(code)
        _evidence_ref(proof.get("issuer_ref"), code)
        _evidence_ref(proof.get("verification_ref"), code)
    if inputs.get("universe_status") not in UNIVERSE_STATUSES:
        raise RequiredAssessmentError("assessment_inputs_invalid")
    _flag(inputs.get("contract_sample"), "assessment_inputs_invalid")
    if not isinstance(assessment.get("limitations"), list):
        raise RequiredAssessmentError("assessment_invalid")
    verification = assessment.get("verification")
    if not isinstance(verification, dict) or set(verification) != {
        "authority",
        "check_domain",
        "obligations_universe",
        "evidence_satisfaction",
    }:
        raise RequiredAssessmentError("assessment_verification_invalid")
    for key in ("authority", "check_domain", "obligations_universe"):
        fact = verification[key]
        if not isinstance(fact, dict) or fact.get("status") not in FACT_STATUSES:
            raise RequiredAssessmentError("assessment_verification_invalid")
        if not isinstance(fact.get("reasons"), list):
            raise RequiredAssessmentError("assessment_verification_invalid")
        if fact["status"] == "verified" and fact["reasons"]:
            raise RequiredAssessmentError("assessment_verification_invalid")
    evidence_fact = verification["evidence_satisfaction"]
    if (
        not isinstance(evidence_fact, dict)
        or evidence_fact.get("status") not in EVIDENCE_FACT_STATUSES
    ):
        raise RequiredAssessmentError("assessment_verification_invalid")
    if evidence_fact["status"] == "satisfied" and evidence_fact.get("reasons"):
        raise RequiredAssessmentError("assessment_verification_invalid")
    obligations = assessment.get("obligations")
    check_instances = assessment.get("check_instances")
    if not isinstance(obligations, list) or not isinstance(check_instances, list):
        raise RequiredAssessmentError("assessment_invalid")
    seen_instances = set()
    obligations_by_ref = {}
    for row in obligations:
        if not isinstance(row, dict):
            raise RequiredAssessmentError("assessment_invalid")
        instance_ref = _internal_ref(
            row.get("instance_ref"), "assessment_obligation_invalid"
        )
        if instance_ref in seen_instances:
            raise RequiredAssessmentError("assessment_instance_duplicate")
        if obligation_instance_ref(row) != instance_ref:
            raise RequiredAssessmentError("assessment_instance_ref_mismatch")
        seen_instances.add(instance_ref)
        obligations_by_ref[instance_ref] = row
        row_status = row.get("status")
        applicability = row.get("applicability")
        if row_status not in INSTANCE_STATUSES or applicability not in APPLICABILITIES:
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if row.get("kind") not in OBLIGATION_KINDS:
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if not isinstance(row.get("reasons"), list):
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if applicability == "not_applicable" and row_status not in {
            "not_applicable",
            "unverified",
        }:
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if applicability == "not_yet_due" and row_status not in {
            "not_yet_due",
            "unverified",
        }:
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if (
            row_status == "not_yet_due"
            and applicability == "required"
            and row.get("phase") == assessment.get("phase")
        ):
            raise RequiredAssessmentError("assessment_not_yet_due_unproven")
    check_refs = set()
    check_to_ob_pairs = set()
    observed_source_kinds = set()
    observed_struct_receipts = set()
    has_projected_row_metadata = False
    for row in check_instances:
        if not isinstance(row, dict):
            raise RequiredAssessmentError("assessment_invalid")
        ref = _internal_ref(
            row.get("expected_check_ref"), "assessment_check_instance_invalid"
        )
        if ref in check_refs:
            raise RequiredAssessmentError("assessment_check_instance_duplicate")
        check_refs.add(ref)
        if row.get("status") not in INSTANCE_STATUSES:
            raise RequiredAssessmentError("assessment_check_instance_invalid")
        if not isinstance(row.get("reasons"), list):
            raise RequiredAssessmentError("assessment_check_instance_invalid")
        if row.get("scope_id") != scope_id:
            raise RequiredAssessmentError("assessment_check_instance_scope_mismatch")
        obligation_refs = row.get("obligation_instance_refs")
        if not isinstance(obligation_refs, list):
            raise RequiredAssessmentError("assessment_check_instance_invalid")
        if len(obligation_refs) != len(set(obligation_refs)):
            raise RequiredAssessmentError("assessment_check_instance_invalid")
        for instance_ref in obligation_refs:
            if instance_ref not in seen_instances:
                raise RequiredAssessmentError(
                    "assessment_check_instance_obligation_unknown"
                )
            if obligations_by_ref[instance_ref]["kind"] != "check":
                raise RequiredAssessmentError("assessment_obligation_relation_mismatch")
            check_to_ob_pairs.add((instance_ref, ref))

        row_adm = row.get("admission")
        structural = row.get("structural")
        if row_adm is not None and not isinstance(row_adm, dict):
            raise RequiredAssessmentError("assessment_check_instance_invalid")
        if structural is not None and not isinstance(structural, dict):
            raise RequiredAssessmentError("assessment_check_instance_invalid")

        src_code = "assessment_admission_source_invalid"
        if isinstance(structural, dict) and structural.get("receipt_ref") is not None:
            observed_struct_receipts.add(
                _internal_ref(structural["receipt_ref"], src_code)
            )
        if isinstance(row_adm, dict):
            if row_adm.get("source_kind") is not None:
                if row_adm["source_kind"] not in SOURCE_KINDS:
                    raise RequiredAssessmentError(src_code)
                observed_source_kinds.add(row_adm["source_kind"])
            if any(
                field in row_adm
                for field in (
                    "source_disposition",
                    "witness_origins",
                    "nonselected_origins",
                )
            ):
                has_projected_row_metadata = True

            # Validate witness IDs, evidence_refs, witness_origins, nonselected_origins,
            # and source_disposition coherence across ALL saved assessments.
            raw_witnesses = row_adm.get("witness_result_ids")
            if not isinstance(raw_witnesses, list):
                raise RequiredAssessmentError(src_code)
            row_witnesses = [_internal_ref(item, src_code) for item in raw_witnesses]
            if len(row_witnesses) != len(set(row_witnesses)):
                raise RequiredAssessmentError(src_code)
            primary_witness = _optional_internal_ref(
                row_adm.get("witness_result_id"), src_code
            )
            if primary_witness is not None and primary_witness not in row_witnesses:
                raise RequiredAssessmentError(src_code)
            if row.get("evidence_refs") != row_witnesses:
                raise RequiredAssessmentError(src_code)
            if "witness_origins" in row_adm:
                witness_origins = row_adm["witness_origins"]
                if not isinstance(witness_origins, dict):
                    raise RequiredAssessmentError(src_code)
                row_source_kind = row_adm.get("source_kind")
                require_passed_witness = row["status"] == "satisfied"
                require_receipt_fields = (
                    v2_proofs_by_source_ref is not None
                    and require_passed_witness
                    and row_source_kind == "current_run"
                )
                allow_missing_status = row_source_kind == "historical_reuse"
                for wid, origin in witness_origins.items():
                    _internal_ref(wid, src_code)
                    _validate_saved_origin_record(
                        origin,
                        src_code,
                        require_receipt_fields=require_receipt_fields,
                        require_passed=require_passed_witness,
                        allow_missing_native_status=allow_missing_status,
                    )
                if set(witness_origins.keys()) != set(row_witnesses):
                    raise RequiredAssessmentError(src_code)
                if primary_witness is not None:
                    origin_trace = _origin_trace(row_adm.get("origin_trace"), src_code)
                    expected_origin = _origin_trace(
                        witness_origins[primary_witness], src_code
                    )
                    if origin_trace != expected_origin:
                        raise RequiredAssessmentError(src_code)
            if "nonselected_origins" in row_adm:
                nonselected_origins = row_adm["nonselected_origins"]
                if not isinstance(nonselected_origins, dict):
                    raise RequiredAssessmentError(src_code)
                for wid, origin in nonselected_origins.items():
                    _internal_ref(wid, src_code)
                    _validate_saved_origin_record(origin, src_code)
                if set(nonselected_origins.keys()).intersection(row_witnesses):
                    raise RequiredAssessmentError(src_code)
            if "source_disposition" in row_adm:
                disposition = row_adm["source_disposition"]
                if not isinstance(disposition, dict):
                    raise RequiredAssessmentError(src_code)
                if row["status"] == "satisfied" and (
                    disposition.get("status") != "admitted"
                    or disposition.get("obligation_status") != "satisfied"
                    or disposition.get("native_outcome") not in {None, "passed"}
                ):
                    raise RequiredAssessmentError(src_code)

        if (
            v2_proofs_by_source_ref is None
            and isinstance(row_adm, dict)
            and row_adm.get("source_admission_ref") is not None
        ):
            raise RequiredAssessmentError(src_code)
        if v2_proofs_by_source_ref is not None:
            struct_rref = (
                structural.get("receipt_ref") if isinstance(structural, dict) else None
            )
            if struct_rref is not None:
                _internal_ref(struct_rref, src_code)
                if (
                    struct_rref not in v2_receipt_refs_set
                    or struct_rref not in v2_t1_receipt_refs
                ):
                    raise RequiredAssessmentError(src_code)
            if (
                isinstance(row_adm, dict)
                and row_adm.get("source_admission_ref") is not None
            ):
                row_src_ref = _internal_ref(row_adm["source_admission_ref"], src_code)
                if row_src_ref not in v2_proofs_by_source_ref:
                    raise RequiredAssessmentError(src_code)
                linked_proof = v2_proofs_by_source_ref[row_src_ref]
                row_src_receipt = row_adm.get("source_receipt_ref")
                if linked_proof["source_kind"] == evidence_admission.ADMISSION_KIND:
                    if row_src_receipt != linked_proof.get("source_receipt_ref"):
                        raise RequiredAssessmentError(src_code)
                elif row_src_receipt is not None:
                    raise RequiredAssessmentError(src_code)
            if row["status"] == "satisfied":
                if not isinstance(row_adm, dict) or row_adm.get("status") != "admitted":
                    raise RequiredAssessmentError(src_code)
                if (
                    "witness_origins" not in row_adm
                    or "nonselected_origins" not in row_adm
                    or "source_disposition" not in row_adm
                ):
                    raise RequiredAssessmentError(src_code)
                witnesses = row_adm["witness_result_ids"]
                if not witnesses or row_adm.get("witness_result_id") not in witnesses:
                    raise RequiredAssessmentError(src_code)
                row_src_ref = _internal_ref(
                    row_adm.get("source_admission_ref"), src_code
                )
                if row_src_ref not in v2_proofs_by_source_ref:
                    raise RequiredAssessmentError(src_code)
                linked_proof = v2_proofs_by_source_ref[row_src_ref]
                row_source_kind = row_adm.get("source_kind")
                row_src_receipt = row_adm.get("source_receipt_ref")
                if row_source_kind == "current_run":
                    if (
                        linked_proof["source_kind"] != evidence_admission.ADMISSION_KIND
                        or row_src_receipt != linked_proof.get("source_receipt_ref")
                        or row_src_receipt not in v2_receipt_refs_set
                        or row_adm.get("receipt_binding_status") != "matched"
                        or row_adm["source_disposition"].get("native_outcome")
                        != "passed"
                        or not isinstance(structural, dict)
                        or structural.get("status") != "recorded"
                        or structural.get("receipt_ref") != row_src_receipt
                        or structural.get("binding_status") != "matched"
                        or structural.get("native_status") != "passed"
                    ):
                        raise RequiredAssessmentError(src_code)
                    selected_ids = structural.get("selected_result_ids")
                    if not isinstance(selected_ids, list) or set(witnesses) != set(
                        selected_ids
                    ):
                        raise RequiredAssessmentError(src_code)
                elif row_source_kind == "historical_reuse":
                    if (
                        linked_proof["source_kind"]
                        != evidence_admission.HISTORICAL_REUSE_KIND
                        or row_src_receipt is not None
                        or row_adm.get("receipt_binding_status") is not None
                        or not isinstance(structural, dict)
                        or structural.get("status") != "not_supplied"
                        or structural.get("receipt_ref") is not None
                    ):
                        raise RequiredAssessmentError(src_code)
                else:
                    raise RequiredAssessmentError(src_code)
        elif row["status"] == "satisfied":
            if not isinstance(row_adm, dict) or row_adm.get("status") != "admitted":
                raise RequiredAssessmentError(src_code)
            witnesses = row_adm["witness_result_ids"]
            if not witnesses or row_adm.get("witness_result_id") not in witnesses:
                raise RequiredAssessmentError(src_code)
            row_source_kind = row_adm.get("source_kind")
            if v1_proof is not None:
                if v1_proof["source_kind"] == evidence_admission.ADMISSION_KIND:
                    expected_rref = v1_proof["source_receipt_ref"]
                    if (
                        row_source_kind != "current_run"
                        or inputs.get("receipt_ref") != expected_rref
                        or not isinstance(structural, dict)
                        or structural.get("status") != "recorded"
                        or structural.get("receipt_ref") != expected_rref
                        or structural.get("binding_status") != "matched"
                        or structural.get("native_status") != "passed"
                    ):
                        raise RequiredAssessmentError(src_code)
                    selected_ids = structural.get("selected_result_ids")
                    if not isinstance(selected_ids, list) or not set(
                        witnesses
                    ).issubset(set(selected_ids)):
                        raise RequiredAssessmentError(src_code)
                elif (
                    row_source_kind != "historical_reuse"
                    or not isinstance(structural, dict)
                    or structural.get("status") != "not_supplied"
                    or structural.get("receipt_ref") is not None
                ):
                    raise RequiredAssessmentError(src_code)
            elif row_source_kind == "current_run":
                if (
                    not isinstance(structural, dict)
                    or structural.get("status") != "recorded"
                    or structural.get("binding_status") != "matched"
                    or structural.get("native_status") != "passed"
                    or inputs.get("receipt_ref") is None
                    or structural.get("receipt_ref") != inputs.get("receipt_ref")
                ):
                    raise RequiredAssessmentError(src_code)
                selected_ids = structural.get("selected_result_ids")
                if not isinstance(selected_ids, list) or not set(witnesses).issubset(
                    set(selected_ids)
                ):
                    raise RequiredAssessmentError(src_code)
            elif row_source_kind == "historical_reuse":
                if (
                    not isinstance(structural, dict)
                    or structural.get("status") != "not_supplied"
                    or structural.get("receipt_ref") is not None
                ):
                    raise RequiredAssessmentError(src_code)
            else:
                raise RequiredAssessmentError(src_code)

    # Reject mixed/projected assessments stripped of their source verification group.
    if (
        len(observed_source_kinds) > 1 or len(observed_struct_receipts) > 1
    ) and v2_proofs_by_source_ref is None:
        raise RequiredAssessmentError("assessment_admission_source_invalid")
    if (
        has_projected_row_metadata
        and v1_proof is None
        and v2_proofs_by_source_ref is None
    ):
        raise RequiredAssessmentError("assessment_admission_source_invalid")

    ob_to_check_pairs = set()
    for row in obligations:
        check_ref_values = row.get("check_instances")
        if not isinstance(check_ref_values, list):
            raise RequiredAssessmentError("assessment_obligation_invalid")
        if row["kind"] != "check":
            if check_ref_values:
                raise RequiredAssessmentError("assessment_obligation_relation_mismatch")
            continue
        if len(check_ref_values) != len(set(check_ref_values)):
            raise RequiredAssessmentError("assessment_obligation_invalid")
        ob_inst_ref = row["instance_ref"]
        for check_ref in check_ref_values:
            if check_ref not in check_refs:
                raise RequiredAssessmentError(
                    "assessment_obligation_check_instance_unknown"
                )
            ob_to_check_pairs.add((ob_inst_ref, check_ref))
    if ob_to_check_pairs != check_to_ob_pairs:
        raise RequiredAssessmentError("assessment_obligation_relation_mismatch")
    summary = assessment.get("summary")
    if not isinstance(summary, dict):
        raise RequiredAssessmentError("assessment_summary_invalid")
    if summary != _summary(obligations, check_instances):
        raise RequiredAssessmentError("assessment_summary_mismatch")
    current_due_bad = any(
        row["status"] in {"unmet", "unverified"}
        for row in obligations
        if row["status"] not in {"not_applicable", "not_yet_due"}
    ) or any(row["status"] in {"unmet", "unverified"} for row in check_instances)
    expected_evidence = "unsatisfied" if current_due_bad else "satisfied"
    if evidence_fact["status"] != expected_evidence:
        raise RequiredAssessmentError("assessment_verification_inconsistent")
    term_ver = inputs.get("terminal_expected_verification")
    terminal_domain_verified = (
        isinstance(term_ver, dict)
        and term_ver.get("status") == "verified"
        and term_ver.get("reason") == "applicability_or_changeset_incomplete"
        and check_domain_inputs.get("status") == "unknown"
        and (
            "phase_verification" in inputs
            or term_ver.get("phase_witness_verified") is True
        )
        and isinstance(term_ver.get("binding_refs"), dict)
        and bool(term_ver["binding_refs"])
        and all(
            isinstance(ref, str)
            and bool(_SHA256_REF_RE.fullmatch(ref))
            and isinstance(bref, str)
            and bool(_SHA256_REF_RE.fullmatch(bref))
            for ref, bref in term_ver["binding_refs"].items()
        )
    )
    if verification["check_domain"]["status"] == "verified" and (
        check_domain_inputs.get("status") != "complete" and not terminal_domain_verified
    ):
        raise RequiredAssessmentError("assessment_verification_inconsistent")
    if verification["obligations_universe"]["status"] == "verified" and (
        inputs.get("universe_status") != "complete"
        or (inputs.get("governance_domain") or {}).get("closure_status") != "closed"
    ):
        raise RequiredAssessmentError("assessment_verification_inconsistent")
    if (
        not inputs.get("contract_sample")
        and (
            verification["authority"]["status"] == "verified"
            or verification["obligations_universe"]["status"] == "verified"
            or status == "passed"
        )
        and "universe_source_verification" not in inputs
    ):
        raise RequiredAssessmentError("assessment_universe_source_missing")
    if verification["authority"]["status"] == "verified":
        if authority_inputs.get("status") != "verified":
            raise RequiredAssessmentError("assessment_verification_inconsistent")
        if authority_inputs.get("revoked_at") is not None:
            raise RequiredAssessmentError("assessment_verification_inconsistent")
        approved_at = _datetime(
            authority_inputs.get("approved_at"), "assessment_inputs_invalid"
        )
        effective_at = _datetime(
            authority_inputs.get("effective_at"), "assessment_inputs_invalid"
        )
        authority_evaluated_at = _datetime(
            authority_inputs.get("evaluated_at"), "assessment_inputs_invalid"
        )
        valid_from = _optional_datetime(
            authority_inputs.get("valid_from"), "assessment_inputs_invalid"
        )
        valid_until = _optional_datetime(
            authority_inputs.get("valid_until"), "assessment_inputs_invalid"
        )
        if (
            evaluated_at < approved_at
            or evaluated_at < effective_at
            or evaluated_at < authority_evaluated_at
            or (valid_from is not None and evaluated_at < valid_from)
            or (valid_until is not None and evaluated_at > valid_until)
        ):
            raise RequiredAssessmentError("assessment_verification_inconsistent")
    facts_good = (
        verification["authority"]["status"] == "verified"
        and verification["check_domain"]["status"] == "verified"
        and verification["obligations_universe"]["status"] == "verified"
        and verification["evidence_satisfaction"]["status"] == "satisfied"
    )
    if status == "passed" and (not facts_good or current_due_bad):
        raise RequiredAssessmentError("assessment_gate_inconsistent")
    blocked_reasons = assessment.get("blocked_reasons")
    if not isinstance(blocked_reasons, list):
        raise RequiredAssessmentError("assessment_invalid")
    if status == "passed" and blocked_reasons:
        raise RequiredAssessmentError("assessment_gate_inconsistent")
    if status == "blocked" and not blocked_reasons:
        raise RequiredAssessmentError("assessment_gate_inconsistent")
    return assessment
