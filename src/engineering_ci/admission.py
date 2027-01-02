"""#63 evidence admission: T1-a same-execution and T2 historical reuse.

T1-a independently admits raw execution evidence for an already reconciled
#66-C Receipt. T2 admits historically authenticated evidence against the
current Expected instances using #66-P0 pre-execution Source proofs and
per-Result input equivalence. Neither path executes checks, rewrites a
Receipt, or decides #61 Required/Release status.

T1-a caller supplies:

- the immutable #66-B Expected projection and its #66-C Receipt;
- the actual raw Execution Report and Job/Attempt receipt objects;
- the verification implementation identity embedded in the Report check;
- an explicit admission policy naming trusted issuers and approved
  Check/definition implementation digests.

T2 caller supplies:

- the current immutable #66-B Expected projection (no current Receipt);
- independently obtained #66-P0 pre-execution Source proofs;
- historical candidates with per-Result origin envelopes and
  ``verification_implementation``;
- an explicit reuse policy (approved implementations);
- current Action×Target×Phase authorization;
- integration-supplied authority verifiers for historical origin, P0
  provenance and current authorization.

The output is per ``(scope_id, expected_check_ref)``. ``origin_status`` records
whether the raw native fact was authenticated; ``obligation_status`` records
whether the current Expected obligation is satisfied. ``admitted`` is true only
when both are established and the selected #52 witness is a successful native
result. A verified native FAIL is preserved as ``verified`` +
``unsatisfied`` and is never promoted to Accepted Coverage. T2 never rebinds
historical Run/Attempt/Result identities onto the current invocation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re

from . import admission_equivalence, check_contract, reconciliation, source_inventory
from .authority import records as authority_records
from .dependency import contract as dependency_contract
from .evidence import report as evidence_report
from .identity import wire

ADMISSION_KIND = "engineering-ci-evidence-admission"
ADMISSION_VERSION = 1
MIXED_GATE_PROJECTION_VERSION = 2
GATE_PROJECTION_VERSIONS = frozenset({ADMISSION_VERSION, MIXED_GATE_PROJECTION_VERSION})
GATE_PROJECTION_PHASE = reconciliation.EXECUTION_PHASE_ORDER[2]
HISTORICAL_REUSE_KIND = "engineering-ci-historical-reuse-admission"
HISTORICAL_REUSE_VERSION = 1
ORIGIN_STATUSES = frozenset({"verified", "rejected", "unverified"})
OBLIGATION_STATUSES = frozenset(
    {"satisfied", "unsatisfied", "unknown", "not_applicable"}
)
ENTRY_STATUSES = frozenset(
    {"admitted", "unsatisfied", "unverified", "rejected", "not_applicable"}
)
ADMISSION_STATUSES = frozenset({"admitted", "partial", "rejected", "unknown"})
_EXPECTED_SPECIFIC_REJECTION_REASONS = frozenset(
    {
        "rule_mismatch",
        "source_mismatch",
        "baseline_mismatch",
        "phase_mismatch",
        "profile_mismatch",
        "profile_binding_missing",
    }
)
IMPLEMENTATION_KEYS = frozenset(
    {"implementation_id", "implementation_version", "implementation_sha256"}
)
POLICY_KEYS = frozenset(
    {
        "trusted_issuers",
        "approved_implementations",
        "allowed_runner_refs",
        "allowed_result_origins",
    }
)
REUSE_POLICY_KEYS = frozenset(
    {
        "permitted_check_ids",
        "approved_implementations",
    }
)
CURRENT_AUTHORIZATION_KEYS = frozenset(
    {
        "phase",
        "action",
        "target_ref",
        "candidate_digest",
        "profile_sha256",
    }
)
CLOSED_SOURCE_SCOPES = frozenset({"check_input_closure", "full_input_closure"})
HISTORICAL_CANDIDATE_KEYS = frozenset(
    {
        "historical_scope_id",
        "historical_expected_check_ref",
        "historical_event_ref",
        "result_origins",
        "results",
        "verification_implementation",
        "check_name",
        "check_id",
        "definition_version",
        "applicability",
    }
)
RESULT_ORIGIN_KEYS = frozenset(
    {
        "result_id",
        "run_ref",
        "attempt_ref",
        "runner_ref",
        "result_origin",
        "report_ref",
        "job_receipt_ref",
    }
)
NOT_YET_DUE_APPLICABILITY = frozenset({"not_yet_due"})
IMPLEMENTATION_RECORD_KEYS = frozenset(
    {
        "check_id",
        "definition_version",
        "implementation_id",
        "implementation_version",
        "implementation_sha256",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_NOT_APPLICABLE_APPLICABILITY = frozenset({"not_applicable", "no_changes", "no_tests"})


class AdmissionError(ValueError):
    """A malformed or incoherent admission input."""

    def __init__(self, code, *, native_code=None):
        self.code = code
        self.native_code = native_code
        super().__init__(code)


def _text(value, code):
    if not isinstance(value, str) or not value:
        raise AdmissionError(code)
    return value


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _evidence_ref(value, code):
    try:
        wire.parse_evidence_ref(value, wire.EvidenceReferenceKind.BARE)
    except wire.WireError as error:
        raise AdmissionError(code) from error
    return value


def _authority(value):
    """Require an integration-supplied verifier, not a JSON trust claim."""
    if value is None:
        return None
    if not callable(value):
        raise AdmissionError("admission_authority_verifier_required")
    return value


def _resolution_authority(value):
    if value is None:
        return None
    if not callable(value):
        raise AdmissionError("admission_resolution_authority_verifier_required")
    return value


def _policy(value):
    if not isinstance(value, dict) or set(value) - POLICY_KEYS:
        raise AdmissionError("admission_policy_invalid")
    issuers = value.get("trusted_issuers")
    if not isinstance(issuers, (list, tuple)) or not issuers:
        raise AdmissionError("admission_policy_issuers_invalid")
    for issuer in issuers:
        _evidence_ref(issuer, "admission_policy_issuers_invalid")
    implementations = value.get("approved_implementations")
    try:
        approved_index = authority_records.index_approved_implementations(
            implementations, error_code="admission_policy_implementations_invalid"
        )
    except authority_records.AuthorityError as error:
        raise AdmissionError(error.code) from error
    allowed_runners = value.get("allowed_runner_refs")
    if allowed_runners is not None:
        if not isinstance(allowed_runners, (list, tuple)) or any(
            not isinstance(item, str) or not item for item in allowed_runners
        ):
            raise AdmissionError("admission_policy_runners_invalid")
        allowed_runners = tuple(allowed_runners)
    allowed_origins = value.get("allowed_result_origins")
    if allowed_origins is not None:
        if not isinstance(allowed_origins, (list, tuple)) or any(
            not isinstance(item, str) or not item for item in allowed_origins
        ):
            raise AdmissionError("admission_policy_origins_invalid")
        allowed_origins = tuple(allowed_origins)
    return {
        "trusted_issuers": tuple(issuers),
        "approved_implementations": approved_index.records,
        "approved_implementation_index": approved_index,
        "allowed_runner_refs": allowed_runners,
        "allowed_result_origins": allowed_origins,
    }


def _index_reports(reports):
    if not isinstance(reports, (list, tuple)):
        raise AdmissionError("admission_reports_invalid")
    indexed = {}
    for report in reports:
        if not isinstance(report, dict):
            raise AdmissionError("admission_reports_invalid")
        digest = _digest(report)
        if digest in indexed:
            raise AdmissionError("admission_report_duplicate")
        indexed[digest] = report
    return indexed


def index_job_receipts(receipts):
    """Index raw Job/Attempt receipt objects by canonical digest, rejecting duplicates."""
    if not isinstance(receipts, (list, tuple)):
        raise AdmissionError("admission_job_receipts_invalid")
    indexed = {}
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise AdmissionError("admission_job_receipts_invalid")
        digest = _digest(receipt)
        if digest in indexed:
            raise AdmissionError("admission_job_receipt_duplicate")
        indexed[digest] = receipt
    return indexed


_index_job_receipts = index_job_receipts


def _approved_implementation_index(policy):
    index = policy.get("approved_implementation_index")
    if isinstance(index, authority_records.ApprovedImplementationIndex):
        return index
    return authority_records.index_approved_implementations(
        policy.get("approved_implementations"),
        allow_extra=True,
        error_code="admission_policy_implementations_invalid",
    )


def _approved_implementation(policy, check, implementation):
    try:
        index = _approved_implementation_index(policy)
    except authority_records.AuthorityError:
        return None
    match = index.lookup(
        check.get("check_id"), check.get("definition_version"), implementation
    )
    if match is None or match.status != "approved":
        return None
    return match.matched_record


def _raw_report_result_ids(report):
    ids = set()
    if not isinstance(report, dict):
        return frozenset()
    raw_checks = report.get("checks")
    sections: list[object] = list(raw_checks) if isinstance(raw_checks, list) else []
    tests = report.get("tests")
    if isinstance(tests, dict):
        sections.append(tests)
    for check in sections:
        if not isinstance(check, dict):
            continue
        native = check.get("native_results")
        if native is None and isinstance(check.get("native_result"), dict):
            native = [check["native_result"]]
        if not isinstance(native, list):
            continue
        for item in native:
            if isinstance(item, dict) and isinstance(item.get("result_id"), str):
                ids.add(item["result_id"])
    return frozenset(ids)


def _index_report_members_cache(reports):
    """Build per-call B6 ``ReportMemberIndex`` and O(1) membership maps once."""
    report_indices = {}
    report_result_ids = {}
    for report_key, report in reports.items():
        sha = report_key.split(":", 1)[1]
        raw_ver = report.get("schema_version")
        if (
            report.get("kind") == reconciliation.EXECUTION_REPORT_KIND
            and type(raw_ver) is int
            and raw_ver >= 1
        ):
            try:
                idx = evidence_report.index_report_members(
                    report,
                    report_ref={
                        "kind": reconciliation.EXECUTION_REPORT_KIND,
                        "schema_version": raw_ver,
                        "sha256": sha,
                    },
                    expected_kind=reconciliation.EXECUTION_REPORT_KIND,
                )
            except evidence_report.ReportValidationError:
                report_result_ids[report_key] = _raw_report_result_ids(report)
            else:
                report_indices[(sha, raw_ver)] = idx
                report_result_ids[report_key] = idx.result_ids
        else:
            report_result_ids[report_key] = _raw_report_result_ids(report)
    return report_indices, report_result_ids


def _report_has_result(report_key, report, result_id, report_result_ids=None):
    if isinstance(report_result_ids, dict) and report_key in report_result_ids:
        return result_id in report_result_ids[report_key]
    return _contains_result(report, result_id)


def _report_member_index(report, report_ref, report_indices=None):
    cache_key = (report_ref["sha256"], report_ref["schema_version"])
    if isinstance(report_indices, dict) and cache_key in report_indices:
        return report_indices[cache_key]
    try:
        index = evidence_report.index_report_members(
            report,
            report_ref=report_ref,
            expected_kind=reconciliation.EXECUTION_REPORT_KIND,
        )
    except evidence_report.ReportValidationError as error:
        raise _EvidenceFailure("rejected", error.code) from None
    if isinstance(report_indices, dict):
        report_indices[cache_key] = index
    return index


def _parent_check(report, result_id):
    if not isinstance(report, dict):
        return None
    raw_checks = report.get("checks")
    sections: list[object] = list(raw_checks) if isinstance(raw_checks, list) else []
    tests = report.get("tests")
    if isinstance(tests, dict):
        sections.append(tests)
    for check in sections:
        if not isinstance(check, dict):
            continue
        native = check.get("native_results")
        if native is None and isinstance(check.get("native_result"), dict):
            native = [check["native_result"]]
        if not isinstance(native, list):
            continue
        if any(
            isinstance(item, dict) and item.get("result_id") == result_id
            for item in native
        ):
            return check
    return None


def _contains_result(report, result_id):
    return _parent_check(report, result_id) is not None


def _implementation(check):
    if not isinstance(check, dict):
        raise _EvidenceFailure("unverified", "verification_implementation_missing")
    implementation = check.get("verification_implementation")
    try:
        return authority_records.parse_verification_implementation(
            implementation,
            error_code="verification_implementation_invalid",
            missing_code="verification_implementation_missing",
        )
    except authority_records.AuthorityError as error:
        raise _EvidenceFailure("unverified", error.code) from None


class _EvidenceFailure(Exception):
    def __init__(self, origin_status, reason):
        self.origin_status = origin_status
        self.reason = reason


def _authenticate_evidence(
    evidence,
    *,
    reports,
    job_receipts,
    policy,
    authority,
    report_indices=None,
    report_result_ids=None,
    scope=None,
    routing_instance=None,
    invocation_ref=None,
    enforce_routing_identity=False,
):
    """Authenticate one raw Result without applying any-Result satisfaction."""
    if not isinstance(evidence, dict):
        raise _EvidenceFailure("unverified", "evidence_invalid")
    result_id = evidence.get("result_id")
    if not isinstance(result_id, str) or not result_id:
        raise _EvidenceFailure("unverified", "result_id_missing")
    try:
        report_ref = reconciliation._report_ref(
            evidence.get("report_ref"), "admission_report_ref_invalid"
        )
    except reconciliation.ReconciliationError:
        raise _EvidenceFailure("rejected", "report_ref_invalid") from None
    report = reports.get("sha256:" + report_ref["sha256"])
    if report is None:
        if any(
            _report_has_result(rkey, item, result_id, report_result_ids)
            for rkey, item in reports.items()
        ):
            raise _EvidenceFailure("rejected", "report_digest_mismatch")
        raise _EvidenceFailure("unverified", "report_missing")
    member_index = _report_member_index(report, report_ref, report_indices)
    result = member_index.get_result(result_id)
    report_rejection = member_index.rejections.get(result_id)
    if result is None:
        raise _EvidenceFailure("unverified", "native_result_missing")
    if report_rejection is not None:
        raise _EvidenceFailure("rejected", f"report_{report_rejection}")
    check = member_index.get_parent_check(result_id)
    implementation = _implementation(check)

    receipt_ref = evidence.get("job_receipt_ref")
    if not isinstance(receipt_ref, str) or not _SHA256_REF_RE.fullmatch(receipt_ref):
        raise _EvidenceFailure("unverified", "job_receipt_missing")
    job_receipt = job_receipts.get(receipt_ref)
    if job_receipt is None:
        if any(
            item.get("job_ref") == evidence.get("job_ref")
            and item.get("report_ref") == report_ref
            for item in job_receipts.values()
        ):
            raise _EvidenceFailure("rejected", "job_receipt_identity_mismatch")
        raise _EvidenceFailure("unverified", "job_receipt_missing")
    try:
        job_receipt = reconciliation._job_receipt(
            job_receipt,
            job_ref=evidence.get("job_ref"),
            run_ref=evidence.get("run_ref"),
            attempt_ref=evidence.get("attempt_ref"),
            runner_ref=evidence.get("runner_ref"),
            report_ref=report_ref,
        )
    except reconciliation.ReconciliationError:
        raise _EvidenceFailure("rejected", "job_receipt_invalid") from None
    if _digest(job_receipt) != receipt_ref:
        raise _EvidenceFailure("rejected", "job_receipt_digest_mismatch")
    if job_receipt.get("verification_status") != "upstream_verified":
        raise _EvidenceFailure("rejected", "job_receipt_not_verified")
    if not reconciliation.matches_job_runner(
        result, job_receipt.get("runner_ref"), report
    ):
        raise _EvidenceFailure("rejected", "observation_runner_mismatch")
    if scope is not None or routing_instance is not None or invocation_ref is not None:
        if enforce_routing_identity:
            attr_problem = reconciliation.routing_instance_observation_problem(
                routing_instance,
                runner_ref=job_receipt.get("runner_ref"),
                report_ref=report_ref,
                job_receipt=job_receipt,
                report_invocation_ref=member_index.invocation_ref,
                scope=scope,
                invocation_ref=invocation_ref,
            )
        else:
            attr_problem = reconciliation.job_attribution_problem(
                routing_instance,
                job_receipt=job_receipt,
                report_invocation_ref=member_index.invocation_ref,
                scope=scope,
                invocation_ref=invocation_ref,
            )
        if attr_problem is not None:
            origin = "unverified" if attr_problem.endswith("_unproven") else "rejected"
            raise _EvidenceFailure(origin, attr_problem)
    if (
        policy["allowed_runner_refs"] is not None
        and evidence.get("runner_ref") not in policy["allowed_runner_refs"]
    ):
        raise _EvidenceFailure("rejected", "runner_not_authorized")
    if (
        policy["allowed_result_origins"] is not None
        and result.get("result_origin") not in policy["allowed_result_origins"]
    ):
        raise _EvidenceFailure("rejected", "origin_not_authorized")

    issuer_ref = copy.deepcopy(job_receipt.get("issuer_ref"))
    report_ref_snapshot = copy.deepcopy(report_ref)
    if authority is None:
        issuer_status = "unverified"
        issuer_reason = "authority_verifier_missing"
    else:
        auth_request = authority_records.bind_authority_request(
            "admission_evidence_origin",
            subject_ref=result_id,
            scope_ref=receipt_ref,
            context={
                "issuer_ref": issuer_ref,
                "report_ref": report_ref_snapshot,
                "job_receipt_ref": receipt_ref,
                "job_ref": job_receipt["job_ref"],
                "run_ref": job_receipt["run_ref"],
                "attempt_ref": job_receipt["attempt_ref"],
                "runner_ref": job_receipt["runner_ref"],
                "result_id": result_id,
                "implementation": implementation,
            },
        )
        auth_decision = authority_records.validate_authority_decision(
            authority,
            auth_request,
            allow_bool=True,
            invalid_authority_code="admission_authority_verifier_required",
            rejected_reason="authority_rejected",
            error_reason="authority_verifier_error",
        )
        if auth_decision.status == "error":
            raise _EvidenceFailure("rejected", "authority_verifier_error")
        if auth_decision.status != "accepted":
            raise _EvidenceFailure("rejected", "authority_rejected")
        if issuer_ref not in policy["trusted_issuers"]:
            raise _EvidenceFailure("rejected", "issuer_untrusted")
        issuer_status = "verified"
        issuer_reason = None
    approved = _approved_implementation(policy, result["check"], implementation)
    implementation_status = "approved" if approved is not None else "unapproved"
    reasons = []
    if issuer_reason is not None:
        reasons.append(issuer_reason)
    if implementation_status == "unapproved":
        reasons.append("verification_implementation_unapproved")
    return {
        "result_id": result_id,
        "status": result.get("status"),
        "result_origin": result.get("result_origin"),
        "native_exit_code": result.get("native_exit_code"),
        "job_ref": job_receipt["job_ref"],
        "run_ref": job_receipt["run_ref"],
        "attempt_ref": job_receipt["attempt_ref"],
        "runner_ref": job_receipt["runner_ref"],
        "report_ref": report_ref_snapshot,
        "job_receipt_ref": receipt_ref,
        "implementation": implementation,
        "implementation_approved": approved is not None,
        "integrity_status": "verified",
        "issuer_status": issuer_status,
        "implementation_status": implementation_status,
        "origin_status": "verified" if issuer_status == "verified" else "unverified",
        "obligation_status": "unsatisfied"
        if implementation_status == "unapproved"
        else "unknown",
        "admitted": False,
        "selected": False,
        "reasons": reasons,
        "_raw_result": result,
    }


def _same_observed_scope(left, right):
    left_report = left.get("report_ref") or {}
    right_report = right.get("report_ref") or {}
    if left_report.get("sha256") and left_report.get("sha256") == right_report.get(
        "sha256"
    ):
        return True
    left_receipt = left.get("job_receipt_ref")
    return bool(left_receipt and left_receipt == right.get("job_receipt_ref"))


def _prerequisite_occurrence_rejected(
    prereq_id,
    fact,
    prereq_raw,
    rejected_occurrences,
    *,
    rejected_observation_records=(),
    disqualified_attempt_records=(),
    current_expected_ref=None,
    matched_selected_occurrences=frozenset(),
):
    """Return True when ``fact``'s specific occurrence is rejected or disqualified.

    Implements X10/E25 occurrence-scoped rejection and R1 attempt eligibility
    enforcement: a report/handoff/observation rejection or inactive/unqualified
    attempt (``superseded``, ``terminal``, ``unknown``, or disqualified group)
    on one ``(job_ref, run_ref, attempt_ref)`` never poisons an independent
    authenticated eligible occurrence of ``prereq_id``.
    """
    fact_run = fact.get("run_ref")
    fact_attempt = fact.get("attempt_ref")
    observed_jobs = fact.get("observed_job_refs")
    fact_occ = (fact.get("job_ref"), fact_run, fact_attempt)
    # A sibling's selection only resolves a rejection for those exact materials.
    selected = _evidence_key(fact) in matched_selected_occurrences
    prereq_check = (prereq_raw or {}).get("check") or {}
    prereq_check_key = (
        prereq_check.get("check_id"),
        prereq_check.get("definition_version"),
    )

    if disqualified_attempt_records:
        for rec in disqualified_attempt_records:
            disq_triple = reconciliation._valid_occurrence_triple(rec)
            if disq_triple is None:
                continue
            if isinstance(observed_jobs, list) and observed_jobs:
                occ_matches = all(
                    (job_ref, fact_run, fact_attempt) == disq_triple
                    for job_ref in observed_jobs
                )
            else:
                occ_matches = fact_occ == disq_triple
            if not occ_matches:
                continue
            if selected:
                continue
            rec_rids = rec.get("result_ids")
            if rec_rids is not None and prereq_id in rec_rids:
                return True
            if (
                current_expected_ref is not None
                and rec.get("expected_check_ref") == current_expected_ref
            ):
                return True
            rec_check_id = rec.get("check_id")
            if (
                rec_check_id is not None
                and (rec_check_id, rec.get("definition_version")) == prereq_check_key
            ):
                return True

    if rejected_observation_records:
        for rec in rejected_observation_records:
            rej_triple = reconciliation._valid_occurrence_triple(rec)
            if rej_triple is None:
                continue
            if isinstance(observed_jobs, list) and observed_jobs:
                occ_matches = all(
                    (job_ref, fact_run, fact_attempt) == rej_triple
                    for job_ref in observed_jobs
                )
            else:
                occ_matches = fact_occ == rej_triple
            if not occ_matches:
                continue
            if selected:
                continue
            reason = rec.get("reason")
            if type(reason) is str and reason in {
                "job_runner_mismatch",
                "job_report_mismatch",
            }:
                if (
                    current_expected_ref is not None
                    and rec.get("expected_check_ref") == current_expected_ref
                ):
                    return True
                rec_check_id = rec.get("check_id")
                if (
                    rec_check_id is not None
                    and (rec_check_id, rec.get("definition_version"))
                    == prereq_check_key
                ):
                    return True
                continue
            return True

    if not rejected_occurrences:
        return False
    records = rejected_occurrences.get(prereq_id)
    if not records:
        return False
    for rec in records:
        rej_triple = reconciliation._valid_occurrence_triple(rec)
        valid_attempts = rec.get("valid_observed_attempts")
        if rej_triple is None or (
            valid_attempts is not None and rej_triple not in valid_attempts
        ):
            occ_matches = True
        elif isinstance(observed_jobs, list) and observed_jobs:
            occ_matches = all(
                (job_ref, fact_run, fact_attempt) == rej_triple
                for job_ref in observed_jobs
            )
        else:
            occ_matches = fact_occ == rej_triple
        if not occ_matches:
            continue
        reason = rec.get("reason")
        if (
            type(reason) is not str
            or reason not in _EXPECTED_SPECIFIC_REJECTION_REASONS
        ):
            return True
        if (
            current_expected_ref is not None
            and rec.get("expected_check_ref") == current_expected_ref
        ):
            return True
        if selected:
            continue
        rec_check_id = rec.get("check_id")
        if (
            rec_check_id is not None
            and (
                rec_check_id,
                rec.get("definition_version"),
            )
            != prereq_check_key
        ):
            continue
        return True
    return False


def _prerequisite_routing_problem(
    fact,
    prereq_raw,
    declared_routing_by_attempt,
    *,
    job_receipt=None,
    report_invocation_ref=None,
    scope=None,
    invocation_ref=None,
    current_expected_ref=None,
):
    """Verify a prerequisite candidate against any applicable declared routing instance.

    When an Expected entry declared ``(job_ref, run_ref, attempt_ref)`` in its
    ``job_instances`` (even if ``observed=False`` at R1 time or if R1 returned
    early due to ``multiple_eligible_attempts``), a candidate supplied at T1
    must satisfy that routing instance's explicit ``runner_ref``,
    ``report_ref``, and invocation/event/scope attribution constraints. True
    external prerequisites not listed in any applicable entry's routing are
    unaffected.
    """
    if not declared_routing_by_attempt:
        return None
    fact_occ = (fact.get("job_ref"), fact.get("run_ref"), fact.get("attempt_ref"))
    records = declared_routing_by_attempt.get(fact_occ)
    if not records:
        return None
    prereq_check = (prereq_raw or {}).get("check") or {}
    prereq_check_key = (
        prereq_check.get("check_id"),
        prereq_check.get("definition_version"),
    )
    fact_key = _evidence_key(fact)
    exact_owners = [
        rec for rec in records if fact_key in rec.get("matched_selected_keys", ())
    ]
    for rec in records:
        is_owner = rec in exact_owners
        is_current = (
            current_expected_ref is not None
            and rec.get("expected_check_ref") == current_expected_ref
        )
        if exact_owners and not is_owner and not is_current:
            if rec.get("binding_status") == "matched" and not rec.get(
                "matched_on_attempt"
            ):
                # Sibling entry matched on a different Job/Attempt; its unused
                # candidate route on this attempt does not constrain an exact
                # matched selected prerequisite owned by another entry.
                continue
            # Shared-attempt co-tenant or unresolved claimant still enforces
            # job-level attribution consistency on this Job/Attempt.
            problem = reconciliation.job_attribution_problem(
                rec.get("instance"),
                job_receipt=job_receipt,
                report_invocation_ref=report_invocation_ref,
                scope=scope,
                invocation_ref=invocation_ref,
            )
            if problem is not None:
                return problem
            continue
        same_check = is_current or (
            rec.get("check_id") is not None
            and (rec.get("check_id"), rec.get("definition_version")) == prereq_check_key
        )
        if same_check:
            problem = reconciliation.routing_instance_observation_problem(
                rec.get("instance"),
                runner_ref=fact.get("runner_ref"),
                report_ref=fact.get("report_ref"),
                job_receipt=job_receipt,
                report_invocation_ref=report_invocation_ref,
                scope=scope,
                invocation_ref=invocation_ref,
            )
        else:
            # Match _prerequisite_occurrence_rejected: job-level attribution
            # (invocation/event/scope) applies across checks on the same Job.
            problem = reconciliation.job_attribution_problem(
                rec.get("instance"),
                job_receipt=job_receipt,
                report_invocation_ref=report_invocation_ref,
                scope=scope,
                invocation_ref=invocation_ref,
            )
        if problem is not None:
            return problem
        # Preserve the observed binding even if the route omitted report_ref.
        # Other results on the same Job can have independent diagnostics.
        bound = rec["observed_evidence"].get(fact["result_id"])
        if bound is not None:
            if fact.get("report_ref") != bound["report_ref"]:
                return "job_report_mismatch"
            if fact.get("job_receipt_ref") != bound["job_receipt_ref"]:
                return "job_receipt_identity_mismatch"
    return None


def _authenticate_prerequisite(
    prereq_id,
    *,
    reports,
    job_receipts,
    policy,
    authority,
    dependent_fact=None,
    dependent_raw=None,
    scope=None,
    scope_id=None,
    expected_set_ref=None,
    expected_entry=None,
    invocation_ref=None,
    report_indices=None,
    report_result_ids=None,
    rejected_occurrences=None,
    rejected_observation_records=(),
    disqualified_attempt_records=(),
    declared_routing_by_attempt=None,
    current_expected_ref=None,
    matched_selected_occurrences=frozenset(),
):
    """Authenticate one consumed prerequisite Result that was not observed.

    All candidate ``(Report, JobReceipt)`` bindings carrying ``prereq_id`` go
    through full ``_authenticate_evidence`` provenance verification BEFORE
    selecting against consumer scope compatibility:

    - A single authenticated in-scope candidate is selected deterministically
      regardless of caller input order or unrelated out-of-scope receipts.
    - Multiple distinct authenticated in-scope candidates are accepted **only**
      when they represent a #66-C-compatible duplicate observation of the
      single execution fact (same Report SHA256, Issuer, Run, Attempt, Runner,
      VerificationStatus, and attribution/scope fields across distinct
      ``job_ref`` observers), preserving full observed origin tracing;
      incompatible attribution/report/job-attempt identities are rejected as
      ``prerequisite_result_conflict`` rather than guessed lexicographically.
    - Only out-of-scope authenticated candidates produce
      ``prerequisite_result_scope_mismatch``.
    """
    matching_reports = [
        (report_key, report)
        for report_key, report in reports.items()
        if _report_has_result(report_key, report, prereq_id, report_result_ids)
    ]
    if not matching_reports:
        return None, "prerequisite_result_missing"
    candidates = []
    for report_key, _report in matching_reports:
        sha = report_key.split(":", 1)[1]
        for receipt_key, receipt in job_receipts.items():
            receipt_report = receipt.get("report_ref")
            if (
                not isinstance(receipt_report, dict)
                or receipt_report.get("sha256") != sha
            ):
                continue
            candidates.append((report_key, receipt_key, receipt, receipt_report))
    if not candidates:
        return None, "prerequisite_job_receipt_missing"
    candidates.sort(key=lambda item: (item[0], item[1]))
    in_scope = []
    out_of_scope = []
    failures = []
    dep_run = (dependent_fact or {}).get("run_ref")
    dep_attempt = (dependent_fact or {}).get("attempt_ref")
    for report_key, receipt_key, receipt, receipt_report in candidates:
        evidence = {
            "result_id": prereq_id,
            "report_ref": copy.deepcopy(receipt_report),
            "job_ref": receipt.get("job_ref"),
            "run_ref": receipt.get("run_ref"),
            "attempt_ref": receipt.get("attempt_ref"),
            "runner_ref": receipt.get("runner_ref"),
            "job_receipt_ref": receipt_key,
        }
        try:
            fact = _authenticate_evidence(
                evidence,
                reports=reports,
                job_receipts=job_receipts,
                policy=policy,
                authority=authority,
                report_indices=report_indices,
                report_result_ids=report_result_ids,
                scope=scope,
                invocation_ref=invocation_ref,
            )
        except _EvidenceFailure as failure:
            scope_rank = (
                0
                if (
                    dependent_fact is None
                    or (receipt.get("run_ref"), receipt.get("attempt_ref"))
                    == (dep_run, dep_attempt)
                )
                and (scope_id is None or receipt.get("scope_id") in (None, scope_id))
                else 1
            )
            rejected_rank = 0 if failure.origin_status == "rejected" else 1
            failures.append(
                (scope_rank, rejected_rank, report_key, receipt_key, failure.reason)
            )
            continue
        raw = fact.pop("_raw_result", None)
        fact["selected"] = False
        prereq_index = _cached_report_index_for_fact(fact, report_indices)
        routing_problem = _prerequisite_routing_problem(
            fact,
            raw,
            declared_routing_by_attempt,
            job_receipt=receipt,
            report_invocation_ref=(
                prereq_index.invocation_ref if prereq_index is not None else None
            ),
            scope=scope,
            invocation_ref=invocation_ref,
            current_expected_ref=current_expected_ref,
        )
        if routing_problem is not None:
            failures.append((0, 0, report_key, receipt_key, routing_problem))
            continue
        if _prerequisite_scope_mismatch(
            fact,
            raw,
            dependent_fact,
            dependent_raw,
            scope=scope,
            scope_id=scope_id,
            expected_set_ref=expected_set_ref,
            expected_entry=expected_entry,
            invocation_ref=invocation_ref,
            job_receipts=job_receipts,
            reports=reports,
            report_indices=report_indices,
        ):
            out_of_scope.append((fact, raw))
        elif _prerequisite_occurrence_rejected(
            prereq_id,
            fact,
            raw,
            rejected_occurrences,
            rejected_observation_records=rejected_observation_records,
            disqualified_attempt_records=disqualified_attempt_records,
            current_expected_ref=current_expected_ref,
            matched_selected_occurrences=matched_selected_occurrences,
        ):
            failures.append((0, 0, report_key, receipt_key, "result_rejected"))
        else:
            in_scope.append((fact, raw, report_key, receipt_key, receipt))
    if len(in_scope) == 1:
        return (in_scope[0][0], in_scope[0][1]), None
    if len(in_scope) > 1:
        report_keys = {item[2] for item in in_scope}
        receipt_attributions = {
            json.dumps(
                {
                    "issuer_ref": item[4].get("issuer_ref"),
                    "run_ref": item[4].get("run_ref"),
                    "attempt_ref": item[4].get("attempt_ref"),
                    "runner_ref": item[4].get("runner_ref"),
                    "verification_status": item[4].get("verification_status"),
                    "invocation_ref": item[4].get("invocation_ref"),
                    "event_ref": item[4].get("event_ref"),
                    "scope_id": item[4].get("scope_id"),
                    "expected_set_ref": item[4].get("expected_set_ref"),
                },
                sort_keys=True,
            )
            for item in in_scope
        }
        job_attempt_keys = {
            (
                item[4].get("job_ref"),
                item[4].get("run_ref"),
                item[4].get("attempt_ref"),
            )
            for item in in_scope
        }
        if (
            len(report_keys) == 1
            and len(receipt_attributions) == 1
            and len(job_attempt_keys) == len(in_scope)
        ):
            primary_fact = copy.deepcopy(in_scope[0][0])
            primary_fact["duplicate_observation"] = True
            primary_fact["observed_job_receipt_refs"] = sorted(
                item[3] for item in in_scope
            )
            primary_fact["observed_job_refs"] = sorted(
                item[4]["job_ref"] for item in in_scope
            )
            return (primary_fact, in_scope[0][1]), None
        return None, "prerequisite_result_conflict"
    if out_of_scope:
        return None, "prerequisite_result_scope_mismatch"
    failures.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return (
        None,
        f"prerequisite_{failures[0][4]}"
        if failures
        else "prerequisite_result_unverified",
    )


def _normalize_sha256_hex(value):
    if not isinstance(value, str):
        return None
    text = value.removeprefix("sha256:").lower()
    return text if _SHA256_RE.fullmatch(text) else None


def _normalize_rel_path(value):
    if not isinstance(value, str) or not value.strip():
        return None
    norm = value.strip("/")
    if not source_inventory.is_valid_logical_member_path(norm):
        return None
    return norm


def _generated_overlays(raw_result):
    overlays = []
    for ref in raw_result.get("input_refs") or ():
        if not isinstance(ref, dict) or ref.get("kind") != "generated_input":
            continue
        norm = _normalize_rel_path(ref.get("path"))
        sha_hex = _normalize_sha256_hex(ref.get("sha256"))
        kind = ref.get("input_kind") or "file"
        producer_ref = ref.get("producer_ref")
        if (
            norm is None
            or sha_hex is None
            or type(kind) is not str
            or kind not in {"file", "directory"}
            or (producer_ref is not None and not isinstance(producer_ref, dict))
        ):
            return None
        overlays.append(
            {
                "path": norm,
                "input_kind": kind,
                "sha256": sha_hex,
                "producer_ref": producer_ref,
            }
        )
    return overlays


def _dependent_consumer_refs(dependent_raw, dep_report):
    owners = []
    dep_id = dependent_raw.get("result_id") if isinstance(dependent_raw, dict) else None
    if isinstance(dep_report, dict) and dep_id:
        raw_checks = dep_report.get("checks")
        for item in raw_checks if isinstance(raw_checks, list) else ():
            if not isinstance(item, dict):
                continue
            candidates = []
            if isinstance(item.get("native_result"), dict):
                candidates.append(item["native_result"])
            candidates.extend(
                res
                for res in (item.get("native_results") or ())
                if isinstance(res, dict)
            )
            if any(res.get("result_id") == dep_id for res in candidates):
                name = item.get("name")
                if isinstance(name, str) and name:
                    ref = {"kind": "check", "name": name}
                    if ref not in owners:
                        owners.append(ref)
        tests_entry = dep_report.get("tests")
        if isinstance(tests_entry, dict):
            candidates = []
            if isinstance(tests_entry.get("native_result"), dict):
                candidates.append(tests_entry["native_result"])
            candidates.extend(
                res
                for res in (tests_entry.get("native_results") or ())
                if isinstance(res, dict)
            )
            if any(res.get("result_id") == dep_id for res in candidates):
                ref = {"kind": "tests"}
                if ref not in owners:
                    owners.append(ref)
    if owners:
        return owners
    check_id = (
        (dependent_raw.get("check") or {}).get("check_id")
        if isinstance(dependent_raw, dict)
        else None
    )
    if isinstance(check_id, str) and check_id:
        return [{"kind": "check", "name": check_id}]
    return []


def _validate_directory_closure_entry(closure, overlay, dep_paths):
    if closure.get("verified") is not True:
        return None
    output_ref = closure.get("output_ref") or {}
    if _normalize_sha256_hex(closure.get("sha256")) != overlay["sha256"]:
        return None
    out_sha = output_ref.get("sha256")
    if out_sha is not None and _normalize_sha256_hex(out_sha) != overlay["sha256"]:
        return None
    raw_files = closure.get("materialized_files")
    raw_digests = closure.get("materialized_file_digests")
    if not isinstance(raw_files, (list, tuple)) or not isinstance(raw_digests, dict):
        return None
    prefix = overlay["path"] + "/"
    norm_files = []
    for item in raw_files:
        norm = _normalize_rel_path(item)
        if norm is None or not norm.startswith(prefix):
            return None
        norm_files.append(norm)
    member_map = {}
    for raw_key, raw_digest in raw_digests.items():
        norm = _normalize_rel_path(raw_key)
        sha_hex = _normalize_sha256_hex(raw_digest)
        if norm is None or sha_hex is None or not norm.startswith(prefix):
            return None
        if norm in member_map and member_map[norm] != sha_hex:
            return None
        member_map[norm] = sha_hex
    if set(norm_files) != set(member_map.keys()):
        return None
    for path, sha_hex in member_map.items():
        if path in dep_paths and dep_paths[path] != sha_hex:
            return None
    return member_map


def _directory_overlay_members(overlays, dependent_raw, dep_report, dep_paths):
    dir_overlays = [ov for ov in overlays if ov["input_kind"] == "directory"]
    if not dir_overlays:
        return True, {}
    if dep_paths is None or not isinstance(dep_report, dict):
        return False, {}
    closures = dep_report.get("artifact_closure")
    if not isinstance(closures, (list, tuple)) or not closures:
        return False, {}
    consumer_refs = _dependent_consumer_refs(dependent_raw, dep_report)
    if not consumer_refs:
        return False, {}
    member_digests = {}
    for ov in dir_overlays:
        matches = []
        for closure in closures:
            if not isinstance(closure, dict):
                continue
            output_ref = closure.get("output_ref")
            if (
                not isinstance(output_ref, dict)
                or output_ref.get("kind") != "directory"
                or _normalize_rel_path(output_ref.get("path")) != ov["path"]
            ):
                continue
            if closure.get("consumer_ref") not in consumer_refs:
                continue
            if (
                ov["producer_ref"] is not None
                and closure.get("producer_ref") != ov["producer_ref"]
            ):
                continue
            matches.append(closure)
        if not matches:
            return False, {}
        for closure in matches:
            member_map = _validate_directory_closure_entry(closure, ov, dep_paths)
            if member_map is None:
                return False, {}
            for path, sha_hex in member_map.items():
                member_digests.setdefault(path, set()).add(sha_hex)
    return True, member_digests


def _covered_overlay_digests(rel_path, overlays, dir_member_digests):
    norm = _normalize_rel_path(rel_path)
    if norm is None:
        return set(), False
    digests = set()
    covered = False
    for item in overlays:
        if item["input_kind"] == "file" and item["path"] == norm:
            digests.add(item["sha256"])
            covered = True
    if norm in dir_member_digests:
        digests.update(dir_member_digests[norm])
        covered = True
    return digests, covered


def _verified_path_digests(raw_result, report=None, *, report_index=None):
    """Extract and digest-verify per-path SHA256 map when supplied.

    Returns ``("none", None)`` when no per-path binding exists,
    ``("ok", {path: sha256})`` when every path in ``verified_input_scope``
    hashes identically to ``source_ref["content_digest"]``, or
    ``("invalid", None)`` if a supplied binding fails integrity verification.
    """
    source = raw_result.get("source_ref") or {}
    evidence = raw_result.get("evidence")
    binding = (
        evidence.get("source_content_binding") if isinstance(evidence, dict) else None
    )
    rid = raw_result.get("result_id")
    if binding is None and isinstance(rid, str) and rid:
        parent = None
        if isinstance(report_index, evidence_report.ReportMemberIndex):
            parent = report_index.get_parent_check(rid)
        elif isinstance(report, dict):
            parent = _parent_check(report, rid)
        if isinstance(parent, dict):
            binding = parent.get("source_content_binding")
    if binding is None:
        return "none", None
    scope = sorted(source.get("verified_input_scope") or ())
    projected = source_inventory.project_member_binding(binding, scope)
    if projected is None:
        return "invalid", None
    recomputed = projected["digest"]
    if recomputed != _normalize_sha256_hex(source.get("content_digest")):
        return "invalid", None
    if binding.get("digest") is not None and (
        _normalize_sha256_hex(binding.get("digest")) != recomputed
    ):
        return "invalid", None
    return "ok", projected["paths"]


def _prerequisite_source_mismatch(
    prereq_raw,
    dependent_raw,
    *,
    prereq_report=None,
    dep_report=None,
    prereq_index=None,
    dep_index=None,
):
    """Compare prerequisite vs dependent source identity and overlapping byte proofs.

    Same-Check results must share identical ``source_ref`` objects (matching
    ``check_contract._validate_coherent_results``). Across distinct Checks:
    1. Repository base identity (``snapshot``, ``declared_target_tree``,
       ``head_commit``, ``index_tree``) and non-``unknown`` source strength
       must hold.
    2. Paths covered by validated ``generated_input`` entries in
       ``dependent_raw["input_refs"]`` are excluded from equal-byte requirement
       ONLY for the specific covered file members: exact ``file`` overlays
       must agree with verified consumer path digests when present (or re-hash
       to ``dep_src["content_digest"]`` when closing the full consumer scope);
       ``directory`` overlays NEVER waive arbitrary paths by directory prefix
       and instead exempt ONLY exact members proven via an authenticated
       verified ``artifact_closure`` entry (``verified is True``, matching
       directory ``sha256``, consumer/producer identity, ``materialized_files``,
       and ``materialized_file_digests`` agreeing with verified consumer
       ``source_content_binding`` digests). Unproven directory overlays or
       paths under a directory prefix omitted from ``materialized_files``
       fail closed or stay in ``uncovered_overlap``.
    3. Overlapping paths not covered by a valid ``generated_input`` overlay
       (``uncovered_overlap``) MUST agree on bytes: identical closures via
       ``content_digest``, full closures via matching ``content_digest`` and
       ``materialization_ref``, or differing/overlaid closures via shared
       immutable ``materialization_ref`` or cryptographically verified per-path
       content bindings matching each Check's ``source_ref["content_digest"]``.
       Unproven overlap fails closed.
    """
    prereq_src = prereq_raw.get("source_ref")
    dep_src = dependent_raw.get("source_ref")
    if not isinstance(prereq_src, dict) or not isinstance(dep_src, dict):
        return True
    prereq_check = prereq_raw.get("check") or {}
    dep_check = dependent_raw.get("check") or {}
    same_check_instance = (
        prereq_check.get("check_id") == dep_check.get("check_id")
        and prereq_check.get("definition_version")
        == dep_check.get("definition_version")
        and prereq_check.get("rule_ref") == dep_check.get("rule_ref")
        and prereq_check.get("profile_ref") == dep_check.get("profile_ref")
    )
    if same_check_instance and prereq_src != dep_src:
        return True
    for key in ("snapshot", "declared_target_tree", "head_commit", "index_tree"):
        if prereq_src.get(key) != dep_src.get(key):
            return True
    if (
        dep_src.get("binding_status") != "unknown"
        and prereq_src.get("binding_status") == "unknown"
    ):
        return True

    overlays = _generated_overlays(dependent_raw)
    if overlays is None:
        return True
    prereq_state, prereq_paths = _verified_path_digests(
        prereq_raw, prereq_report, report_index=prereq_index
    )
    dep_state, dep_paths = _verified_path_digests(
        dependent_raw, dep_report, report_index=dep_index
    )
    if prereq_state == "invalid" or dep_state == "invalid":
        return True
    dir_ok, dir_member_digests = _directory_overlay_members(
        overlays, dependent_raw, dep_report, dep_paths
    )
    if not dir_ok:
        return True

    prereq_scope = sorted(
        {str(p) for p in (prereq_src.get("verified_input_scope") or ())}
    )
    dep_scope = sorted({str(p) for p in (dep_src.get("verified_input_scope") or ())})
    overlap = sorted(set(prereq_scope) & set(dep_scope))
    overlaid_overlap = [
        p
        for p in overlap
        if _covered_overlay_digests(p, overlays, dir_member_digests)[1]
    ]
    uncovered_overlap = [
        p
        for p in overlap
        if not _covered_overlay_digests(p, overlays, dir_member_digests)[1]
    ]

    for path in overlaid_overlap:
        digests, _ = _covered_overlay_digests(path, overlays, dir_member_digests)
        if len(digests) != 1:
            return True
        expected_sha = next(iter(digests))
        if dep_paths is not None:
            if dep_paths.get(path) != expected_sha:
                return True
        elif not dir_member_digests and all(
            len(_covered_overlay_digests(item, overlays, dir_member_digests)[0]) == 1
            for item in dep_scope
        ):
            entries = {
                item: next(
                    iter(
                        _covered_overlay_digests(item, overlays, dir_member_digests)[0]
                    )
                )
                for item in dep_scope
            }
            expected_digest = source_inventory.canonical_path_map_digest(entries)
            if expected_digest != _normalize_sha256_hex(dep_src.get("content_digest")):
                return True
        else:
            return True

    def _shared_byte_tree_proof():
        if overlays:
            return False
        prereq_mat = prereq_src.get("materialization_ref")
        dep_mat = dep_src.get("materialization_ref")
        if (
            not isinstance(prereq_mat, str)
            or not _SHA256_REF_RE.fullmatch(prereq_mat)
            or prereq_mat != dep_mat
        ):
            return False
        if prereq_src.get("actual_execution_source") != dep_src.get(
            "actual_execution_source"
        ):
            return False
        prereq_binding = prereq_src.get("binding_status")
        dep_binding = dep_src.get("binding_status")
        if (
            type(prereq_binding) is not str
            or prereq_binding not in {"byte_tree", "content_digest"}
            or type(dep_binding) is not str
            or dep_binding not in {"byte_tree", "content_digest"}
        ):
            return False
        prereq_byte_tree = (
            prereq_src.get("binding_status") == "byte_tree"
            and prereq_src.get("scope_kind") == "full_input_closure"
        )
        dep_byte_tree = (
            dep_src.get("binding_status") == "byte_tree"
            and dep_src.get("scope_kind") == "full_input_closure"
        )
        return prereq_byte_tree or dep_byte_tree

    prereq_digest = _normalize_sha256_hex(prereq_src.get("content_digest"))
    dep_digest = _normalize_sha256_hex(dep_src.get("content_digest"))

    if uncovered_overlap:
        if prereq_paths is not None and dep_paths is not None:
            for path in uncovered_overlap:
                if prereq_paths.get(path) != dep_paths.get(path):
                    return True
            return False
        if prereq_scope == dep_scope and not overlaid_overlap:
            if prereq_digest is not None and dep_digest is not None:
                if prereq_digest != dep_digest:
                    return True
                for side in (prereq_src, dep_src):
                    if side.get("binding_status") == "byte_tree":
                        mat = side.get("materialization_ref")
                        if not isinstance(mat, str) or not _SHA256_REF_RE.fullmatch(
                            mat
                        ):
                            return True
                return bool(
                    prereq_src.get("scope_kind") == "full_input_closure"
                    and dep_src.get("scope_kind") == "full_input_closure"
                    and prereq_src.get("actual_execution_source")
                    == dep_src.get("actual_execution_source")
                    and prereq_src.get("materialization_ref")
                    != dep_src.get("materialization_ref")
                )
            return not _shared_byte_tree_proof()
        if (
            prereq_src.get("scope_kind") == "full_input_closure"
            and dep_src.get("scope_kind") == "full_input_closure"
            and not overlays
        ):
            if (prereq_digest is not None or dep_digest is not None) and (
                prereq_digest is None or prereq_digest != dep_digest
            ):
                return True
            if (
                prereq_src.get("binding_status") == "byte_tree"
                or dep_src.get("binding_status") == "byte_tree"
            ):
                return not _shared_byte_tree_proof()
            return prereq_digest is None or prereq_src.get(
                "materialization_ref"
            ) != dep_src.get("materialization_ref")
        return not _shared_byte_tree_proof()

    return False


def _cached_report_index_for_fact(fact, report_indices):
    if not isinstance(report_indices, dict) or not isinstance(fact, dict):
        return None
    report_ref = fact.get("report_ref")
    if not isinstance(report_ref, dict):
        return None
    sha = report_ref.get("sha256")
    ver = report_ref.get("schema_version")
    if type(sha) is not str or type(ver) is not int:
        return None
    return report_indices.get((sha, ver))


def _prerequisite_scope_mismatch(
    fact,
    prereq_raw,
    dependent_fact,
    dependent_raw,
    *,
    scope=None,
    scope_id,
    expected_set_ref,
    expected_entry,
    invocation_ref=None,
    job_receipts,
    reports=None,
    report_indices=None,
):
    if dependent_fact is None or prereq_raw is None:
        return True
    if (fact.get("run_ref"), fact.get("attempt_ref")) != (
        dependent_fact.get("run_ref"),
        dependent_fact.get("attempt_ref"),
    ):
        return True
    prereq_report = None
    dep_report = None
    if isinstance(reports, dict):
        p_sha = (fact.get("report_ref") or {}).get("sha256")
        d_sha = (dependent_fact.get("report_ref") or {}).get("sha256")
        prereq_report = reports.get("sha256:" + p_sha) if p_sha else None
        dep_report = reports.get("sha256:" + d_sha) if d_sha else None
    prereq_index = _cached_report_index_for_fact(fact, report_indices)
    dep_index = _cached_report_index_for_fact(dependent_fact, report_indices)
    if _prerequisite_source_mismatch(
        prereq_raw,
        dependent_raw,
        prereq_report=prereq_report,
        dep_report=dep_report,
        prereq_index=prereq_index,
        dep_index=dep_index,
    ):
        return True
    prereq_receipt = job_receipts.get(fact.get("job_receipt_ref")) or {}
    if (
        scope_id is not None
        and prereq_receipt.get("scope_id") is not None
        and prereq_receipt["scope_id"] != scope_id
    ):
        return True
    if (
        expected_set_ref is not None
        and prereq_receipt.get("expected_set_ref") is not None
        and prereq_receipt["expected_set_ref"] != expected_set_ref
    ):
        return True
    if (
        isinstance(scope, dict)
        and scope.get("event_ref") is not None
        and prereq_receipt.get("event_ref") is not None
        and prereq_receipt["event_ref"] != scope["event_ref"]
    ):
        return True
    if (
        invocation_ref is not None
        and prereq_receipt.get("invocation_ref") is not None
        and prereq_receipt["invocation_ref"] != invocation_ref
    ):
        return True
    dep_receipt = job_receipts.get(dependent_fact.get("job_receipt_ref")) or {}
    for key in ("invocation_ref", "event_ref"):
        if (
            dep_receipt.get(key) is not None
            and prereq_receipt.get(key) is not None
            and prereq_receipt[key] != dep_receipt[key]
        ):
            return True
    expected_profile = (expected_entry or {}).get("profile_ref")
    prereq_profile = (prereq_raw.get("check") or {}).get("profile_ref")
    return bool(
        expected_profile is not None
        and prereq_profile is not None
        and prereq_profile != expected_profile
    )


def _prerequisite_closure(
    selected_facts,
    selected_raw,
    facts_by_id,
    raw_by_id,
    *,
    scope=None,
    scope_id,
    expected_set_ref,
    expected_entry,
    invocation_ref=None,
    reports,
    job_receipts,
    policy,
    authority,
    report_indices=None,
    report_result_ids=None,
    rejected_result_ids=(),
    rejected_occurrences=None,
    rejected_observation_records=(),
    disqualified_attempt_records=(),
    declared_routing_by_attempt=None,
    current_expected_ref=None,
    matched_selected_occurrences=frozenset(),
    inapplicable_result_ids=(),
    inapplicable_check_identities=(),
    unresolved_sibling_selected_ids=(),
):
    """Resolve the full transitive dependency DAG consumed by selected witnesses.

    Dependency identity is the typed ``check_result`` input ref carried by
    ``input_refs`` (never Check names or a Report's ``blocked_by``). Each
    consumed prerequisite is authenticated via ``_authenticate_evidence`` and
    checked for current Run/Attempt/Source/Scope compatibility before it can
    satisfy the consumed edge.
    """
    selected_ids = {fact["result_id"] for fact in selected_facts}
    fact_by_selected = {fact["result_id"]: fact for fact in selected_facts}
    derived = []
    derived_seen = set()
    derived_by_scope = {}
    failed = False
    unverified = []
    visited = set(selected_ids)
    queue = [
        (raw, fact_by_selected.get(raw.get("result_id")))
        for raw in selected_raw
        if isinstance(raw, dict)
    ]
    while queue:
        cur_raw, cur_fact = queue.pop(0)
        for prereq_id in sorted(
            item
            for item in check_contract._consumed_result_ids(cur_raw)
            if isinstance(item, str) and item
        ):
            if prereq_id == cur_raw.get("result_id"):
                unverified.append("prerequisite_result_cycle")
                continue
            if prereq_id in selected_ids:
                continue
            if rejected_occurrences is None and prereq_id in rejected_result_ids:
                unverified.append("prerequisite_result_rejected")
                continue
            if prereq_id in inapplicable_result_ids:
                unverified.append("prerequisite_result_not_applicable")
                continue
            if prereq_id in unresolved_sibling_selected_ids:
                unverified.append("prerequisite_resolution_unverified")
                continue
            edge_key = (prereq_id, (cur_fact or {}).get("job_receipt_ref"))
            fact = facts_by_id.get(prereq_id)
            prereq_raw = raw_by_id.get(prereq_id) if fact is not None else None
            if fact is None and edge_key in derived_by_scope:
                fact, prereq_raw = derived_by_scope[edge_key]
            if fact is None:
                resolved, reason = _authenticate_prerequisite(
                    prereq_id,
                    reports=reports,
                    job_receipts=job_receipts,
                    policy=policy,
                    authority=authority,
                    dependent_fact=cur_fact,
                    dependent_raw=cur_raw,
                    scope=scope,
                    scope_id=scope_id,
                    expected_set_ref=expected_set_ref,
                    expected_entry=expected_entry,
                    invocation_ref=invocation_ref,
                    report_indices=report_indices,
                    report_result_ids=report_result_ids,
                    rejected_occurrences=rejected_occurrences,
                    rejected_observation_records=rejected_observation_records,
                    disqualified_attempt_records=disqualified_attempt_records,
                    declared_routing_by_attempt=declared_routing_by_attempt,
                    current_expected_ref=current_expected_ref,
                    matched_selected_occurrences=matched_selected_occurrences,
                )
                if resolved is None:
                    unverified.append(reason)
                    continue
                fact, prereq_raw = resolved
                derived_by_scope[edge_key] = (fact, prereq_raw)
                derived_id = (
                    fact["result_id"],
                    fact.get("job_receipt_ref"),
                    (fact.get("report_ref") or {}).get("sha256"),
                )
                if derived_id not in derived_seen:
                    derived_seen.add(derived_id)
                    derived.append(fact)
            elif _prerequisite_occurrence_rejected(
                prereq_id,
                fact,
                prereq_raw,
                rejected_occurrences,
                rejected_observation_records=rejected_observation_records,
                disqualified_attempt_records=disqualified_attempt_records,
                current_expected_ref=current_expected_ref,
                matched_selected_occurrences=matched_selected_occurrences,
            ):
                unverified.append("prerequisite_result_rejected")
                continue
            else:
                existing_index = _cached_report_index_for_fact(fact, report_indices)
                existing_routing_problem = _prerequisite_routing_problem(
                    fact,
                    prereq_raw,
                    declared_routing_by_attempt,
                    job_receipt=job_receipts.get(fact.get("job_receipt_ref")),
                    report_invocation_ref=(
                        existing_index.invocation_ref
                        if existing_index is not None
                        else None
                    ),
                    scope=scope,
                    invocation_ref=invocation_ref,
                    current_expected_ref=current_expected_ref,
                )
                if existing_routing_problem is not None:
                    unverified.append(f"prerequisite_{existing_routing_problem}")
                    continue
            if prereq_raw is not None:
                prereq_check = prereq_raw.get("check") or {}
                prereq_key = (
                    prereq_check.get("check_id"),
                    prereq_check.get("definition_version"),
                    json.dumps(prereq_check.get("rule_ref"), sort_keys=True),
                )
                if prereq_key in inapplicable_check_identities:
                    unverified.append("prerequisite_result_not_applicable")
                    continue
            if _prerequisite_scope_mismatch(
                fact,
                prereq_raw,
                cur_fact,
                cur_raw,
                scope=scope,
                scope_id=scope_id,
                expected_set_ref=expected_set_ref,
                expected_entry=expected_entry,
                invocation_ref=invocation_ref,
                job_receipts=job_receipts,
                reports=reports,
                report_indices=report_indices,
            ):
                unverified.append("prerequisite_result_scope_mismatch")
                continue
            fact_status = fact.get("status")
            if type(fact_status) is str and fact_status in {"failed", "not_executed"}:
                if fact.get("integrity_status") == "verified" and (
                    fact.get("issuer_status") == "verified"
                ):
                    failed = True
                else:
                    unverified.append("prerequisite_result_unverified")
                continue
            if fact.get("implementation_status") == "unapproved":
                unverified.append("prerequisite_implementation_unapproved")
                continue
            if (
                fact.get("integrity_status") != "verified"
                or fact.get("issuer_status") != "verified"
                or fact.get("origin_status") != "verified"
                or fact.get("status") != "passed"
            ):
                unverified.append("prerequisite_result_unverified")
                continue
            if prereq_id not in visited and isinstance(prereq_raw, dict):
                visited.add(prereq_id)
                queue.append((prereq_raw, fact))
    return derived, failed, list(dict.fromkeys(unverified))


def _resolve_entry_status(
    entry,
    *,
    scope_id,
    expected_entry,
    resolution,
    resolution_authority,
):
    if entry.get("binding_status") == "not_applicable":
        return "not_applicable", None
    if resolution is None:
        return "unverified", "resolution_missing"
    if resolution_authority is None:
        return "unverified", "resolution_authority_verifier_missing"
    resolution_snapshot = copy.deepcopy(resolution)
    res_request = authority_records.bind_authority_request(
        "admission_expected_resolution",
        subject_ref=entry["expected_check_ref"],
        scope_ref=scope_id,
        context={
            "scope_id": scope_id,
            "expected_check_ref": entry["expected_check_ref"],
            "resolution": resolution_snapshot,
        },
    )
    res_decision = authority_records.validate_authority_decision(
        resolution_authority,
        res_request,
        allow_bool=True,
        invalid_authority_code="admission_resolution_authority_verifier_required",
        rejected_reason="resolution_authority_unverified",
        error_reason="resolution_authority_verifier_error",
    )
    if res_decision.status == "error":
        return "rejected", "resolution_authority_verifier_error"
    if res_decision.status != "accepted":
        return "unverified", "resolution_authority_unverified"
    recomputed, status, reason, _evidence = reconciliation._resolve_expected(
        expected_entry, resolution_snapshot
    )
    if recomputed is None or status != "matched":
        return "unverified", reason or "resolution_unresolved"
    if _digest(recomputed) != entry.get("resolved_expected_ref"):
        return "rejected", "resolved_expected_derivation_mismatch"
    return "verified", None


def _evidence_key(item):
    """Identify a result occurrence including its report and Job receipt."""

    def _str_field(value):
        return value if type(value) is str else ""

    report_ref = item.get("report_ref")
    report_sha = (
        _str_field(report_ref.get("sha256")) if isinstance(report_ref, dict) else ""
    )
    return (
        _str_field(item.get("result_id")),
        _str_field(item.get("job_ref")),
        _str_field(item.get("run_ref")),
        _str_field(item.get("attempt_ref")),
        report_sha,
        _str_field(item.get("job_receipt_ref")),
    )


def _failure_fact_for(result_id, evidence, failure, *, selected):
    return {
        "result_id": result_id,
        "report_ref": copy.deepcopy(evidence.get("report_ref"))
        if isinstance(evidence.get("report_ref"), dict)
        else None,
        "job_ref": evidence.get("job_ref"),
        "run_ref": evidence.get("run_ref"),
        "attempt_ref": evidence.get("attempt_ref"),
        "runner_ref": evidence.get("runner_ref"),
        "job_receipt_ref": evidence.get("job_receipt_ref"),
        "integrity_status": failure.origin_status,
        "issuer_status": "unverified",
        "implementation_status": "unverified",
        "origin_status": failure.origin_status,
        "obligation_status": "unknown",
        "admitted": False,
        "selected": selected,
        "reasons": [failure.reason],
    }


def _collect_evidence_candidates_for_entry(entry):
    """Collect only R1-bound evidence rows (primary + qualified alternates).

    Global ``receipt["duplicate"]`` is never used to resurrect R1-excluded
    observations or pull unreferenced raw ``job_receipts`` / ``reports`` into
    the candidate set (R2-duplicate-qualification).
    """
    candidates_by_id = {}
    seen_keys = set()

    def _add(item):
        if not isinstance(item, dict) or type(item.get("result_id")) is not str:
            return
        rid = item["result_id"]
        key = _evidence_key(item)
        if key in seen_keys:
            return
        seen_keys.add(key)
        candidates_by_id.setdefault(rid, []).append(item)

    for item in list(entry.get("observed_results") or ()) + list(
        entry.get("selected_results") or ()
    ):
        _add(item)
    for item in entry.get("alternate_observations") or ():
        _add(item)

    for items in candidates_by_id.values():
        items.sort(key=_evidence_key)
    return candidates_by_id


def _resolve_parallel_result_candidates(
    result_id,
    candidates,
    *,
    selected,
    reports,
    job_receipts,
    policy,
    authority,
    report_indices=None,
    report_result_ids=None,
    scope=None,
    instances_by_triple=None,
    invocation_ref=None,
):
    """Authenticate every R1-eligible occurrence of ``result_id`` order-independently."""
    verified = []
    other_facts = []
    for evidence in candidates:
        occ_triple = reconciliation._valid_occurrence_triple(evidence)
        routing_instance = (
            instances_by_triple.get(occ_triple)
            if isinstance(instances_by_triple, dict) and occ_triple is not None
            else None
        )
        try:
            fact = _authenticate_evidence(
                evidence,
                reports=reports,
                job_receipts=job_receipts,
                policy=policy,
                authority=authority,
                report_indices=report_indices,
                report_result_ids=report_result_ids,
                scope=scope,
                routing_instance=routing_instance,
                invocation_ref=invocation_ref,
                enforce_routing_identity=selected,
            )
            raw = fact.pop("_raw_result", None)
        except _EvidenceFailure as failure:
            other_facts.append(
                _failure_fact_for(result_id, evidence, failure, selected=False)
            )
            continue
        fact["selected"] = False
        if fact.get("origin_status") == "verified":
            verified.append((fact, raw, evidence))
        else:
            other_facts.append(fact)

    if len(verified) == 1:
        primary_fact, primary_raw, _ = verified[0]
        primary_fact["selected"] = selected
        return primary_fact, primary_raw, other_facts

    if len(verified) > 1:
        report_keys = {
            (item[0].get("report_ref") or {}).get("sha256") for item in verified
        }
        receipt_attributions = {
            json.dumps(
                {
                    "issuer_ref": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("issuer_ref"),
                    "run_ref": item[0].get("run_ref"),
                    "attempt_ref": item[0].get("attempt_ref"),
                    "runner_ref": item[0].get("runner_ref"),
                    "verification_status": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("verification_status"),
                    "invocation_ref": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("invocation_ref"),
                    "event_ref": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("event_ref"),
                    "scope_id": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("scope_id"),
                    "expected_set_ref": (
                        job_receipts.get(item[0].get("job_receipt_ref")) or {}
                    ).get("expected_set_ref"),
                },
                sort_keys=True,
            )
            for item in verified
        }
        job_attempt_keys = {
            (
                item[0].get("job_ref"),
                item[0].get("run_ref"),
                item[0].get("attempt_ref"),
            )
            for item in verified
        }
        if (
            len(report_keys) == 1
            and len(receipt_attributions) == 1
            and len(job_attempt_keys) == len(verified)
        ):
            primary_fact = copy.deepcopy(verified[0][0])
            primary_fact["selected"] = selected
            primary_fact["duplicate_observation"] = True
            primary_fact["observed_job_receipt_refs"] = sorted(
                item[0]["job_receipt_ref"]
                for item in verified
                if isinstance(item[0].get("job_receipt_ref"), str)
            )
            primary_fact["observed_job_refs"] = sorted(
                item[0]["job_ref"]
                for item in verified
                if isinstance(item[0].get("job_ref"), str)
            )
            return primary_fact, verified[0][1], other_facts
        conflict_fact = copy.deepcopy(verified[0][0])
        conflict_fact["selected"] = selected
        conflict_fact["origin_status"] = "rejected"
        conflict_fact["obligation_status"] = "unknown"
        conflict_fact["admitted"] = False
        conflict_fact["reasons"] = ["selected_witness_conflict"]
        diagnostics = [item[0] for item in verified] + other_facts
        return conflict_fact, None, diagnostics

    other_facts.sort(
        key=lambda item: (
            0 if item.get("origin_status") == "rejected" else 1,
            _evidence_key(item),
        )
    )
    primary = copy.deepcopy(other_facts[0])
    primary["selected"] = selected
    return primary, None, other_facts[1:]


def _entry_admission_v2(
    entry,
    *,
    scope=None,
    scope_id,
    expected_set_ref=None,
    expected_entry,
    invocation_ref=None,
    reports,
    job_receipts,
    policy,
    authority,
    resolution,
    resolution_authority,
    resolution_override=None,
    report_indices=None,
    report_result_ids=None,
    rejected_result_ids=(),
    rejected_occurrences=None,
    rejected_observation_records=(),
    disqualified_attempt_records=(),
    declared_routing_by_attempt=None,
    matched_selected_occurrences=frozenset(),
    inapplicable_result_ids=(),
    inapplicable_check_identities=(),
    unresolved_sibling_selected_ids=(),
):
    if entry.get("binding_status") == "not_applicable":
        return {
            "scope_id": scope_id,
            "expected_check_ref": entry["expected_check_ref"],
            "name": entry.get("name"),
            "check_id": entry.get("check_id"),
            "status": "not_applicable",
            "origin_status": "unverified",
            "integrity_status": "unverified",
            "obligation_status": "not_applicable",
            "admitted": False,
            "native_outcome": None,
            "result_ids": [],
            "facts": [],
            "reasons": [],
        }
    if resolution_override is not None:
        resolution_status, resolution_reason = resolution_override
    else:
        resolution_status, resolution_reason = _resolve_entry_status(
            entry,
            scope_id=scope_id,
            expected_entry=expected_entry,
            resolution=resolution,
            resolution_authority=resolution_authority,
        )
    selected_ids = list(entry.get("selected_result_ids") or ())
    observed_ids = list(entry.get("observed_result_ids") or ())
    instances_by_triple = {}
    for inst in entry.get("job_instances") or ():
        if isinstance(inst, dict):
            triple = reconciliation._valid_occurrence_triple(inst)
            if triple is not None:
                instances_by_triple[triple] = inst
    candidates_by_id = _collect_evidence_candidates_for_entry(entry)
    ordered_ids = []
    for result_id in observed_ids + selected_ids:
        if result_id not in ordered_ids:
            ordered_ids.append(result_id)
    facts = []
    parallel_diagnostics = []
    raw_by_id = {}
    resolved_expected = entry.get("resolved_expected")
    for result_id in ordered_ids:
        candidates = candidates_by_id.get(result_id)
        if not candidates:
            facts.append(
                {
                    "result_id": result_id,
                    "integrity_status": "unverified",
                    "issuer_status": "unverified",
                    "implementation_status": "unverified",
                    "origin_status": "unverified",
                    "obligation_status": "unknown",
                    "admitted": False,
                    "selected": result_id in selected_ids,
                    "reasons": ["result_evidence_missing"],
                }
            )
            continue
        is_selected = result_id in selected_ids
        if len(candidates) == 1:
            evidence = candidates[0]
            occ_triple = reconciliation._valid_occurrence_triple(evidence)
            routing_instance = (
                instances_by_triple.get(occ_triple) if occ_triple is not None else None
            )
            try:
                fact = _authenticate_evidence(
                    evidence,
                    reports=reports,
                    job_receipts=job_receipts,
                    policy=policy,
                    authority=authority,
                    report_indices=report_indices,
                    report_result_ids=report_result_ids,
                    scope=scope,
                    routing_instance=routing_instance,
                    invocation_ref=invocation_ref,
                    enforce_routing_identity=is_selected,
                )
                raw_by_id[result_id] = fact.pop("_raw_result", None)
            except _EvidenceFailure as failure:
                fact = _failure_fact_for(
                    result_id, evidence, failure, selected=is_selected
                )
            fact["selected"] = is_selected
            facts.append(fact)
            continue
        fact, raw, extra_diag = _resolve_parallel_result_candidates(
            result_id,
            candidates,
            selected=is_selected,
            reports=reports,
            job_receipts=job_receipts,
            policy=policy,
            authority=authority,
            report_indices=report_indices,
            report_result_ids=report_result_ids,
            scope=scope,
            instances_by_triple=instances_by_triple,
            invocation_ref=invocation_ref,
        )
        if raw is not None:
            raw_by_id[result_id] = raw
        facts.append(fact)
        parallel_diagnostics.extend(extra_diag)

    selected_facts = [fact for fact in facts if fact["selected"]]
    selected_raw = [raw_by_id[item] for item in selected_ids if raw_by_id.get(item)]
    facts_by_id = {
        fact["result_id"]: fact
        for fact in facts
        if isinstance(fact.get("result_id"), str)
    }
    sibling_unresolved = set(unresolved_sibling_selected_ids) - set(selected_ids)
    prerequisite_facts, prerequisite_failed, prerequisite_unverified = (
        _prerequisite_closure(
            selected_facts,
            selected_raw,
            facts_by_id,
            raw_by_id,
            scope=scope,
            scope_id=scope_id,
            expected_set_ref=expected_set_ref,
            expected_entry=expected_entry,
            invocation_ref=invocation_ref,
            reports=reports,
            job_receipts=job_receipts,
            policy=policy,
            authority=authority,
            report_indices=report_indices,
            report_result_ids=report_result_ids,
            rejected_result_ids=set(rejected_result_ids),
            rejected_occurrences=rejected_occurrences,
            rejected_observation_records=rejected_observation_records,
            disqualified_attempt_records=disqualified_attempt_records,
            declared_routing_by_attempt=declared_routing_by_attempt,
            current_expected_ref=entry["expected_check_ref"],
            matched_selected_occurrences=matched_selected_occurrences,
            inapplicable_result_ids=set(inapplicable_result_ids),
            inapplicable_check_identities=set(inapplicable_check_identities),
            unresolved_sibling_selected_ids=sibling_unresolved,
        )
        if selected_facts
        else ([], False, [])
    )
    facts.extend(prerequisite_facts)
    producer_identity_reasons = []
    if resolution is not None and selected_facts:
        for fact in selected_facts:
            prod_problem = reconciliation.producer_execution_identity_problem(
                resolution,
                run_ref=fact.get("run_ref"),
                attempt_ref=fact.get("attempt_ref"),
            )
            if (
                prod_problem is not None
                and prod_problem not in producer_identity_reasons
            ):
                producer_identity_reasons.append(prod_problem)
    producer_identity_mismatch = (
        "producer_handoff_attempt_mismatch" in producer_identity_reasons
    )
    bad_facts = [fact for fact in facts if fact["origin_status"] != "verified"]
    contaminated = any(
        _same_observed_scope(selected, bad)
        for selected in selected_facts
        for bad in bad_facts
        if bad is not selected
    )
    authenticated_failed = [
        fact
        for fact in facts
        if fact.get("integrity_status") == "verified"
        and fact.get("issuer_status") == "verified"
        and fact.get("status") == "failed"
    ]
    shared_scope_failed = any(
        _same_observed_scope(selected, failed)
        for selected in selected_facts
        for failed in authenticated_failed
        if failed is not selected
    )
    decision = None
    decision_reason = None
    if selected_ids and len(selected_raw) == len(selected_ids):
        try:
            decision = check_contract.evaluate_expected_satisfaction(
                selected_raw, resolved_expected
            )
        except (check_contract.CheckContractError, ValueError, KeyError, TypeError):
            decision_reason = "native_satisfaction_invalid"
    selected_decision = set((decision or {}).get("selected_result_ids") or ())
    decision_ok = (
        decision is not None
        and decision.get("status") == "satisfied"
        and selected_decision == set(selected_ids)
    )
    selected_clean = (
        bool(selected_facts)
        and resolution_status == "verified"
        and not producer_identity_reasons
        and all(
            fact.get("integrity_status") == "verified"
            and fact.get("issuer_status") == "verified"
            and fact.get("implementation_status") == "approved"
            for fact in selected_facts
        )
    )
    admitted = (
        entry.get("binding_status") == "matched"
        and bool(selected_ids)
        and selected_clean
        and not contaminated
        and not shared_scope_failed
        and not prerequisite_failed
        and not prerequisite_unverified
        and decision_ok
        and all(fact.get("status") == "passed" for fact in selected_facts)
    )

    if (
        any(fact.get("origin_status") == "rejected" for fact in selected_facts)
        or contaminated
        or resolution_status == "rejected"
    ):
        origin_status = "rejected"
    elif selected_facts:
        origin_status = (
            "verified"
            if all(fact.get("origin_status") == "verified" for fact in selected_facts)
            else "unverified"
        )
    elif any(fact.get("origin_status") == "verified" for fact in facts):
        origin_status = "verified"
    else:
        origin_status = "unverified"
    integrity_status = (
        "verified"
        if any(fact.get("integrity_status") == "verified" for fact in facts)
        else "unverified"
    )
    if (
        any(
            fact.get("selected")
            and fact.get("integrity_status") == "verified"
            and fact.get("status") == "failed"
            for fact in facts
        )
        or shared_scope_failed
        or prerequisite_failed
        or producer_identity_mismatch
        or any(
            fact.get("implementation_status") == "unapproved" for fact in selected_facts
        )
        or (decision is not None and decision.get("status") == "unsatisfied")
        or entry.get("binding_status") == "insufficient"
    ):
        obligation_status = "unsatisfied"
    elif any(
        fact.get("origin_status") in {"unverified", "rejected"}
        for fact in selected_facts
    ):
        obligation_status = "unknown"
    elif admitted:
        obligation_status = "satisfied"
    else:
        obligation_status = "unknown"

    reasons = []
    if entry.get("binding_status") != "matched":
        reasons.append(f"receipt_status_{entry.get('binding_status')}")
    if not selected_ids:
        reasons.append("selected_witness_missing")
    if shared_scope_failed:
        reasons.append("shared_report_authenticated_failure")
    if prerequisite_failed:
        reasons.append("prerequisite_result_failed")
    reasons.extend(prerequisite_unverified)
    reasons.extend(producer_identity_reasons)
    if any(
        fact.get("integrity_status") == "verified" and fact.get("status") == "failed"
        for fact in facts
    ):
        reasons.append("native_failed")
    if contaminated:
        reasons.append("selected_witness_contaminated")
    if resolution_reason is not None:
        reasons.append(resolution_reason)
    if decision_reason is not None:
        reasons.append(decision_reason)
    if decision is not None and not decision_ok:
        reasons.append("selected_witness_mismatch")
    for fact in selected_facts:
        reasons.extend(fact.get("reasons") or ())
    if not selected_clean and selected_facts:
        if any(
            fact.get("implementation_status") == "unapproved" for fact in selected_facts
        ):
            reasons.append("verification_implementation_unapproved")
        if any(fact.get("issuer_status") == "unverified" for fact in selected_facts):
            reasons.append("authority_missing")
    reasons = list(dict.fromkeys(reasons))
    if admitted:
        status = "admitted"
    elif origin_status == "rejected":
        status = "rejected"
    elif obligation_status == "unsatisfied":
        status = "unsatisfied"
    else:
        status = "unverified"
    native_outcome = next(
        (fact.get("status") for fact in selected_facts if fact.get("status")),
        next(
            (
                fact.get("status")
                for fact in facts
                if fact.get("integrity_status") == "verified" and fact.get("status")
            ),
            None,
        ),
    )
    return {
        "scope_id": entry.get("scope_id"),
        "expected_check_ref": entry["expected_check_ref"],
        "name": entry.get("name"),
        "check_id": entry.get("check_id"),
        "status": status,
        "origin_status": origin_status,
        "integrity_status": integrity_status,
        "resolution_status": resolution_status,
        "obligation_status": obligation_status,
        "admitted": admitted,
        "native_outcome": native_outcome,
        "result_ids": selected_ids,
        "facts": facts,
        "observed_diagnostics": [fact for fact in facts if not fact.get("selected")]
        + parallel_diagnostics,
        "reasons": reasons,
    }


def _coverage_entry(entry):
    facts = [fact for fact in entry["facts"] if fact.get("selected")]
    return {
        "scope_id": entry["scope_id"],
        "expected_check_ref": entry["expected_check_ref"],
        "check_name": entry.get("name"),
        "admission_status": entry["status"],
        "admitted": entry.get("admitted") is True,
        "origin_status": entry.get("origin_status"),
        "integrity_status": entry.get("integrity_status"),
        "obligation_status": entry.get("obligation_status"),
        "native_outcome": entry.get("native_outcome"),
        "result_ids": list(entry.get("result_ids") or ()),
        "report_refs": [fact.get("report_ref") for fact in facts],
        "job_receipt_refs": [fact.get("job_receipt_ref") for fact in facts],
        "reasons": list(entry.get("reasons") or ()),
    }


def admit_evidence(
    expected,
    receipt,
    *,
    reports=(),
    job_receipts=(),
    policy,
    authority=None,
    resolutions=(),
    resolution_authority=None,
    ref_scope_id=None,
):
    """Admit raw evidence for one #66-C Receipt and emit T1-a coverage.

    ``reports`` and ``job_receipts`` are the independently obtained raw objects;
    receipt compact references alone are never accepted as raw evidence.
    ``policy`` is the explicit trust/approval input. ``authority`` is the
    separately established issuer/provenance verifier; ``resolutions`` are the
    independently sourced derivation inputs and ``resolution_authority`` is
    their verifier. Without these, no production coverage is admitted.
    """
    try:
        reconciliation.validate_receipt(receipt)
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_receipt_invalid", native_code=error.code
        ) from None
    try:
        scope = reconciliation._select_scope(expected, ref_scope_id)
        reconciliation._verify_scope(scope)
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_expected_invalid", native_code=error.code
        ) from None
    if (
        receipt.get("scope_id") != scope.get("scope_id")
        or receipt.get("expected_set_ref") != scope.get("expected_set_ref")
        or receipt.get("expected_event_ref") != scope.get("event_ref")
    ):
        raise AdmissionError("admission_receipt_scope_mismatch")
    policy = _policy(policy)
    authority = _authority(authority)
    reports = _index_reports(reports)
    report_indices, report_result_ids = _index_report_members_cache(reports)
    job_receipts = index_job_receipts(job_receipts)
    expected_by_ref = {item["expected_check_ref"]: item for item in scope["checks"]}
    try:
        resolutions_by_ref = reconciliation._normalize_resolutions(
            resolutions, set(expected_by_ref)
        )
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_resolution_invalid", native_code=error.code
        ) from None
    resolution_authority = _resolution_authority(resolution_authority)
    raw_entries = receipt.get("entries")
    if not isinstance(raw_entries, list):
        raise AdmissionError("admission_receipt_invalid")
    if {item.get("expected_check_ref") for item in raw_entries} != set(expected_by_ref):
        raise AdmissionError("admission_receipt_entries_mismatch")
    rejected_occurrences = {}
    rejected_observation_records = []
    disqualified_attempt_records = []
    declared_routing_by_attempt = {}
    matched_selected_occurrences = set()
    inapplicable_result_ids = set()
    inapplicable_check_identities = set()
    resolved_by_ref = {}
    unresolved_selected_ids = set()
    for raw_entry in raw_entries:
        exp_ref = raw_entry.get("expected_check_ref")
        expected_entry = expected_by_ref.get(exp_ref)
        if expected_entry is None:
            raise AdmissionError("admission_expected_entry_missing")
        entry_observed_eligible_attempts = frozenset(
            triple
            for inst in (raw_entry.get("job_instances") or ())
            if isinstance(inst, dict)
            and inst.get("attempt_eligibility") == "eligible"
            and inst.get("observed") is True
            and (triple := reconciliation._valid_occurrence_triple(inst)) is not None
        )
        for rej in raw_entry.get("rejected_results") or ():
            if isinstance(rej, dict) and isinstance(rej.get("result_id"), str):
                rejected_occurrences.setdefault(rej["result_id"], []).append(
                    {
                        "expected_check_ref": exp_ref,
                        "check_id": expected_entry.get("check_id"),
                        "definition_version": expected_entry.get("definition_version"),
                        "reason": rej.get("reason"),
                        "job_ref": rej.get("job_ref"),
                        "run_ref": rej.get("run_ref"),
                        "attempt_ref": rej.get("attempt_ref"),
                        "valid_observed_attempts": entry_observed_eligible_attempts,
                    }
                )
        for rej_obs in raw_entry.get("rejected_observations") or ():
            if isinstance(rej_obs, dict):
                rejected_observation_records.append(
                    {
                        "expected_check_ref": exp_ref,
                        "check_id": expected_entry.get("check_id"),
                        "definition_version": expected_entry.get("definition_version"),
                        "reason": rej_obs.get("reason"),
                        "job_ref": rej_obs.get("job_ref"),
                        "run_ref": rej_obs.get("run_ref"),
                        "attempt_ref": rej_obs.get("attempt_ref"),
                        "valid_observed_attempts": entry_observed_eligible_attempts,
                    }
                )
        raw_entry_instances = [
            inst
            for inst in (raw_entry.get("job_instances") or ())
            if isinstance(inst, dict)
        ]
        qual_problem, _eligible_insts, _inactive_insts = (
            reconciliation._evaluate_attempt_qualification(raw_entry_instances)
        )
        observed_by_attempt = {}
        for evidence in (
            *raw_entry["observed_results"],
            *raw_entry.get("alternate_observations", ()),
        ):
            triple = reconciliation._valid_occurrence_triple(evidence)
            if (
                triple
                and evidence.get("job_receipt_ref")
                and evidence.get("report_ref")
            ):
                observed_by_attempt.setdefault(triple, {})[evidence["result_id"]] = (
                    evidence
                )
        entry_matched_keys = frozenset()
        entry_matched_attempts = frozenset()
        if raw_entry.get("binding_status") == "matched":
            selected_ids_for_entry = set(raw_entry.get("selected_result_ids") or ())
            matched_items = [
                *raw_entry["selected_results"],
                *(
                    item
                    for item in (raw_entry.get("alternate_observations") or ())
                    if item.get("result_id") in selected_ids_for_entry
                ),
            ]
            entry_matched_keys = frozenset(
                _evidence_key(item) for item in matched_items
            )
            entry_matched_attempts = frozenset(
                triple
                for item in matched_items
                if (triple := reconciliation._valid_occurrence_triple(item)) is not None
            )
            matched_selected_occurrences.update(entry_matched_keys)
        eligible_counts_by_job = {}
        for inst in raw_entry_instances:
            if inst.get("attempt_eligibility") == "eligible":
                jref = inst.get("job_ref")
                if isinstance(jref, str):
                    eligible_counts_by_job[jref] = (
                        eligible_counts_by_job.get(jref, 0) + 1
                    )
        for inst in raw_entry_instances:
            inst_triple = reconciliation._valid_occurrence_triple(inst)
            if inst_triple is not None:
                declared_routing_by_attempt.setdefault(inst_triple, []).append(
                    {
                        "expected_check_ref": exp_ref,
                        "check_id": expected_entry.get("check_id"),
                        "definition_version": expected_entry.get("definition_version"),
                        "binding_status": raw_entry.get("binding_status"),
                        "matched_on_attempt": inst_triple in entry_matched_attempts,
                        "matched_selected_keys": entry_matched_keys,
                        "instance": inst,
                        "observed_evidence": observed_by_attempt.get(inst_triple, {}),
                    }
                )
            elig = inst.get("attempt_eligibility")
            inst_reason = None
            if elig != "eligible":
                inst_reason = f"attempt_{elig}"
            elif (
                qual_problem == "multiple_eligible_attempts"
                and eligible_counts_by_job.get(inst.get("job_ref"), 0) > 1
            ):
                inst_reason = "multiple_eligible_attempts"
            elif qual_problem == "effective_attempt_unqualified":
                inst_reason = "effective_attempt_unqualified"
            if inst_reason is not None:
                disqualified_attempt_records.append(
                    {
                        "expected_check_ref": exp_ref,
                        "check_id": expected_entry.get("check_id"),
                        "definition_version": expected_entry.get("definition_version"),
                        "reason": inst_reason,
                        "job_ref": inst.get("job_ref"),
                        "run_ref": inst.get("run_ref"),
                        "attempt_ref": inst.get("attempt_ref"),
                        "result_ids": None,
                    }
                )
        for inactive in raw_entry.get("inactive_attempts") or ():
            if isinstance(inactive, dict):
                inactive_rids = inactive.get("result_ids")
                rids_tuple = (
                    tuple(rid for rid in inactive_rids if isinstance(rid, str) and rid)
                    if isinstance(inactive_rids, list)
                    else ()
                )
                disqualified_attempt_records.append(
                    {
                        "expected_check_ref": exp_ref,
                        "check_id": expected_entry.get("check_id"),
                        "definition_version": expected_entry.get("definition_version"),
                        "reason": (
                            f"attempt_{inactive.get('attempt_eligibility') or 'inactive'}"
                        ),
                        "job_ref": inactive.get("job_ref"),
                        "run_ref": inactive.get("run_ref"),
                        "attempt_ref": inactive.get("attempt_ref"),
                        "result_ids": rids_tuple or None,
                    }
                )
        if raw_entry.get("binding_status") == "not_applicable":
            for rid in list(raw_entry.get("observed_result_ids") or ()) + list(
                raw_entry.get("selected_result_ids") or ()
            ):
                if isinstance(rid, str) and rid:
                    inapplicable_result_ids.add(rid)
            inapplicable_check_identities.add(
                (
                    expected_entry.get("check_id"),
                    expected_entry.get("definition_version"),
                    json.dumps(expected_entry.get("rule_ref"), sort_keys=True),
                )
            )
        entry_resolution = resolutions_by_ref.get(exp_ref)
        res_pair = _resolve_entry_status(
            raw_entry,
            scope_id=scope.get("scope_id"),
            expected_entry=expected_entry,
            resolution=entry_resolution,
            resolution_authority=resolution_authority,
        )
        resolved_by_ref[raw_entry["expected_check_ref"]] = res_pair
        prod_mismatch = entry_resolution is not None and any(
            reconciliation.producer_execution_identity_problem(
                entry_resolution,
                run_ref=sel_item.get("run_ref"),
                attempt_ref=sel_item.get("attempt_ref"),
            )
            is not None
            for sel_item in (raw_entry.get("selected_results") or ())
            if isinstance(sel_item, dict)
        )
        if (
            res_pair[0] != "verified" and res_pair[0] != "not_applicable"
        ) or prod_mismatch:
            unresolved_selected_ids.update(
                rid
                for rid in (raw_entry.get("selected_result_ids") or ())
                if isinstance(rid, str) and rid
            )

    entries = []
    receipt_invocation_ref = receipt.get("expected_invocation_ref")
    for raw_entry in raw_entries:
        ref = raw_entry["expected_check_ref"]
        expected_entry = expected_by_ref[ref]
        entry = _entry_admission_v2(
            raw_entry,
            scope=scope,
            scope_id=scope.get("scope_id"),
            expected_set_ref=scope.get("expected_set_ref"),
            expected_entry=expected_entry,
            invocation_ref=receipt_invocation_ref,
            reports=reports,
            job_receipts=job_receipts,
            policy=policy,
            authority=authority,
            resolution=resolutions_by_ref.get(ref),
            resolution_authority=resolution_authority,
            resolution_override=resolved_by_ref[ref],
            report_indices=report_indices,
            report_result_ids=report_result_ids,
            rejected_occurrences=rejected_occurrences,
            rejected_observation_records=tuple(rejected_observation_records),
            disqualified_attempt_records=tuple(disqualified_attempt_records),
            declared_routing_by_attempt=declared_routing_by_attempt,
            matched_selected_occurrences=frozenset(matched_selected_occurrences),
            inapplicable_result_ids=inapplicable_result_ids,
            inapplicable_check_identities=inapplicable_check_identities,
            unresolved_sibling_selected_ids=unresolved_selected_ids,
        )
        entry["scope_id"] = scope.get("scope_id")
        entry["resolved_expected_check_id"] = (
            raw_entry.get("resolved_expected") or {}
        ).get("check_id")
        entries.append(entry)

    applicable = [
        entry for entry in entries if entry["obligation_status"] != "not_applicable"
    ]
    admitted_entries = [entry for entry in entries if entry["admitted"]]
    if not applicable:
        status = "unknown"
    elif len(admitted_entries) == len(applicable):
        status = "admitted"
    elif admitted_entries:
        status = "partial"
    elif any(entry["origin_status"] == "rejected" for entry in entries):
        status = "rejected"
    else:
        status = "unknown"

    remaining_work = [
        {
            "scope_id": entry["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "reason": (entry["reasons"] or ["obligation_not_admitted"])[0],
            "reasons": list(entry["reasons"]),
        }
        for entry in applicable
        if not entry["admitted"]
    ]
    integrity_facts = [
        fact
        for entry in entries
        for fact in entry["facts"]
        if fact.get("integrity_status") == "verified"
    ]
    verified_facts = [
        fact
        for entry in entries
        for fact in entry["facts"]
        if fact.get("origin_status") == "verified"
    ]
    rejected_facts = [
        fact
        for entry in entries
        for fact in entry["facts"]
        if fact.get("origin_status") == "rejected"
    ]
    unverified_facts = [
        fact
        for entry in entries
        for fact in entry["facts"]
        if fact.get("origin_status") == "unverified"
    ]
    accepted = {
        f"{entry['scope_id']}/{entry['expected_check_ref']}": _coverage_entry(entry)
        for entry in entries
    }
    summary = {
        "expected": len(entries),
        "admitted": len(admitted_entries),
        "remaining": len(remaining_work),
        "verified_native_facts": len(verified_facts),
        "integrity_validated_native_facts": len(integrity_facts),
        "rejected_evidence": len(rejected_facts),
        "unverified_evidence": len(unverified_facts),
        "not_applicable": sum(
            entry["obligation_status"] == "not_applicable" for entry in entries
        ),
    }
    return {
        "kind": ADMISSION_KIND,
        "schema_version": ADMISSION_VERSION,
        "scope_id": scope.get("scope_id"),
        "expected_set_ref": scope.get("expected_set_ref"),
        "receipt_ref": receipt.get("receipt_ref"),
        "expected_status": scope.get("status"),
        "receipt_status": receipt.get("status"),
        "ref": scope.get("ref"),
        "status": status,
        "entries": entries,
        "accepted_coverage_by_instance": accepted,
        "remaining_work": remaining_work,
        "verified_native_facts": verified_facts,
        "integrity_validated_native_facts": integrity_facts,
        "rejected_evidence": rejected_facts,
        "unverified_evidence": unverified_facts,
        "summary": summary,
        "evidence_admission": "evaluated",
        "required_gate": "not_evaluated",
        "limitations": [
            "receipt_is_structural_not_self_authenticating",
            "issuer_authority_requires_external_authority_proof",
            "verification_implementation_from_report_check",
            "legally_empty_expected_is_not_trusted_complete",
            "cross_run_reuse_not_evaluated",
            "required_gate_not_evaluated",
        ],
    }


def _reuse_policy(value):
    if not isinstance(value, dict) or set(value) - REUSE_POLICY_KEYS:
        raise AdmissionError("reuse_policy_invalid")
    permitted = value.get("permitted_check_ids")
    if permitted is not None:
        if not isinstance(permitted, (list, tuple)) or not permitted:
            raise AdmissionError("reuse_policy_checks_invalid")
        if any(not isinstance(item, str) or not item for item in permitted):
            raise AdmissionError("reuse_policy_checks_invalid")
        permitted = tuple(permitted)
    implementations = value.get("approved_implementations")
    try:
        approved_index = authority_records.index_approved_implementations(
            implementations, error_code="reuse_policy_implementations_invalid"
        )
    except authority_records.AuthorityError as error:
        raise AdmissionError(error.code) from error
    return {
        "permitted_check_ids": permitted,
        "approved_implementations": approved_index.records,
        "approved_implementation_index": approved_index,
    }


def _current_authorization(value):
    if not isinstance(value, dict) or set(value) - CURRENT_AUTHORIZATION_KEYS:
        raise AdmissionError("current_authorization_invalid")
    for key in ("phase", "action", "target_ref"):
        _text(value.get(key), "current_authorization_invalid")
    for key in ("candidate_digest", "profile_sha256"):
        field = value.get(key)
        if field is not None and (not isinstance(field, str) or not field):
            raise AdmissionError("current_authorization_invalid")
    return {
        "phase": value["phase"],
        "action": value["action"],
        "target_ref": value["target_ref"],
        "candidate_digest": value.get("candidate_digest"),
        "profile_sha256": value.get("profile_sha256"),
    }


def _callable_authority(value, code):
    if value is None:
        return None
    if not callable(value):
        raise AdmissionError(code)
    return value


def _index_pre_execution_proofs(proofs):
    if not isinstance(proofs, (list, tuple)):
        raise AdmissionError("pre_execution_proofs_invalid")
    indexed = {}
    for proof in proofs:
        if not isinstance(proof, dict):
            raise AdmissionError("pre_execution_proofs_invalid")
        if proof.get("phase") != "pre_execution":
            raise AdmissionError("pre_execution_proof_phase_invalid")
        if proof.get("execution_started") is not False:
            raise AdmissionError("pre_execution_proof_execution_started")
        expected_ref = proof.get("expected_check_ref")
        if not isinstance(expected_ref, str) or not expected_ref:
            raise AdmissionError("pre_execution_proof_ref_missing")
        key = (proof.get("scope_id"), expected_ref)
        if key in indexed:
            raise AdmissionError("pre_execution_proof_duplicate")
        indexed[key] = proof
    return indexed


def _recompute_closure_digest(proof):
    source = proof.get("source_ref") or {}
    payload = {
        "check_id": proof.get("check_id"),
        "definition_version": proof.get("definition_version"),
        "execution_context": proof.get("execution_context"),
        "scope_kind": source.get("scope_kind"),
        "snapshot": source.get("snapshot"),
        "content_digest": source.get("content_digest"),
        "verified_input_scope": source.get("verified_input_scope"),
        "declared_target_tree": source.get("declared_target_tree"),
        "rule_ref": proof.get("rule_ref"),
        "profile_ref": proof.get("profile_ref"),
        "baseline_ref": proof.get("baseline_ref"),
        "baseline_source_ref": proof.get("baseline_source_ref"),
        "environment_inputs": proof.get("environment_inputs"),
        "tool_identities": proof.get("tool_identities"),
        "prerequisite_inputs": proof.get("prerequisite_inputs"),
        "changed_paths_content_digest": proof.get("changed_paths_content_digest"),
        "overlay_subset_paths": list(proof.get("overlay_subset_paths") or ()),
    }
    if "verified_deleted_scope" in proof:
        payload["verified_deleted_scope"] = list(
            proof.get("verified_deleted_scope") or ()
        )
    return _digest(payload)


def _result_origin(value):
    if not isinstance(value, dict) or set(value) - RESULT_ORIGIN_KEYS:
        raise AdmissionError("historical_result_origin_invalid")
    _text(value.get("result_id"), "historical_result_origin_invalid")
    try:
        origin = authority_records.parse_origin_ref(
            value,
            code="historical_result_origin_invalid",
            allow_none_runner=True,
        )
    except authority_records.AuthorityError as error:
        raise AdmissionError(error.code) from None
    report_ref = value.get("report_ref")
    if not isinstance(report_ref, dict):
        raise AdmissionError("historical_result_origin_invalid")
    try:
        report_ref = reconciliation._report_ref(
            report_ref, "historical_result_origin_invalid"
        )
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "historical_result_origin_invalid", native_code=error.code
        ) from None
    job_receipt_ref = value.get("job_receipt_ref")
    if job_receipt_ref is not None and (
        not isinstance(job_receipt_ref, str)
        or not _SHA256_REF_RE.fullmatch(job_receipt_ref)
    ):
        raise AdmissionError("historical_result_origin_invalid")
    assert origin is not None
    return {
        "result_id": value["result_id"],
        **origin,
        "report_ref": report_ref,
        "job_receipt_ref": job_receipt_ref,
    }


def _verification_implementation(value):
    try:
        return authority_records.parse_verification_implementation(
            value, error_code="historical_implementation_invalid"
        )
    except authority_records.AuthorityError as error:
        raise AdmissionError(error.code) from None


def _historical_candidate(value):
    if not isinstance(value, dict) or set(value) - HISTORICAL_CANDIDATE_KEYS:
        raise AdmissionError("historical_candidate_invalid")
    historical_scope = _text(
        value.get("historical_scope_id"), "historical_candidate_invalid"
    )
    historical_ref = _text(
        value.get("historical_expected_check_ref"), "historical_candidate_invalid"
    )
    results = value.get("results")
    if not isinstance(results, (list, tuple)) or not results:
        raise AdmissionError("historical_candidate_results_invalid")
    validated_results = []
    for item in results:
        try:
            check_contract.validate_result(item)
        except check_contract.CheckContractError as error:
            raise AdmissionError(
                "historical_candidate_results_invalid", native_code=error.code
            ) from None
        validated_results.append(item)
    raw_origins = value.get("result_origins")
    if not isinstance(raw_origins, (list, tuple)) or not raw_origins:
        raise AdmissionError("historical_result_origins_invalid")
    origins = [_result_origin(item) for item in raw_origins]
    result_ids = [item["result_id"] for item in validated_results]
    origin_ids = [item["result_id"] for item in origins]
    if sorted(origin_ids) != sorted(result_ids):
        raise AdmissionError("historical_result_origin_membership_mismatch")
    if len(set(origin_ids)) != len(origin_ids):
        raise AdmissionError("historical_result_origin_duplicate")
    for origin, result in zip(
        sorted(origins, key=lambda item: item["result_id"]),
        sorted(validated_results, key=lambda item: item["result_id"]),
        strict=True,
    ):
        if origin["result_id"] != result["result_id"]:
            raise AdmissionError("historical_result_origin_membership_mismatch")
        if origin["result_origin"] != result.get("result_origin"):
            raise AdmissionError("historical_result_origin_mismatch")
    check_id = _text(value.get("check_id"), "historical_candidate_invalid")
    definition_version = value.get("definition_version")
    if type(definition_version) is not int or definition_version < 1:
        raise AdmissionError("historical_candidate_invalid")
    check_name = value.get("check_name")
    if check_name is not None:
        _text(check_name, "historical_candidate_invalid")
    applicability = value.get("applicability")
    if applicability is not None and (
        not isinstance(applicability, dict) or not applicability.get("status")
    ):
        raise AdmissionError("historical_candidate_applicability_invalid")
    event_ref = value.get("historical_event_ref")
    if event_ref is not None and not isinstance(event_ref, dict):
        raise AdmissionError("historical_candidate_event_invalid")
    return {
        "historical_scope_id": historical_scope,
        "historical_expected_check_ref": historical_ref,
        "historical_event_ref": copy.deepcopy(event_ref),
        "result_origins": origins,
        "results": validated_results,
        "verification_implementation": _verification_implementation(
            value.get("verification_implementation")
        ),
        "check_name": check_name,
        "check_id": check_id,
        "definition_version": definition_version,
        "applicability": copy.deepcopy(applicability),
    }


def _policy_permits_reuse(policy, expected_entry):
    check_id = expected_entry.get("check_id")
    if (
        policy["permitted_check_ids"] is not None
        and check_id not in policy["permitted_check_ids"]
    ):
        return False, "reuse_policy_check_not_permitted"
    return True, None


def _implementation_approved(policy, candidate):
    return (
        _approved_implementation(
            policy, candidate, candidate["verification_implementation"]
        )
        is not None
    )


def _verify_callable(
    authority, context, *, missing_reason, rejected_reason, error_reason
):
    request = authority_records.bind_authority_request(
        "admission_callable", context=context
    )
    decision = authority_records.validate_authority_decision(
        authority,
        request,
        allow_bool=True,
        missing_reason=missing_reason,
        rejected_reason=rejected_reason,
        error_reason=error_reason,
    )
    if decision.status == "accepted":
        return True, None
    return False, decision.reason


def _authenticate_pre_execution_proof(
    proof,
    *,
    scope_id,
    expected_entry,
    current_authorization,
    pre_execution_authority,
):
    if proof.get("status") != "verified_candidate_inputs":
        return False, proof.get("reason") or "pre_execution_source_unverified", None
    source = proof.get("source_ref") or {}
    try:
        check_contract.validate_source_ref(source)
    except check_contract.CheckContractError:
        return False, "pre_execution_source_unverified", None
    scope_kind = source.get("scope_kind")
    if (
        type(scope_kind) is not str
        or scope_kind not in CLOSED_SOURCE_SCOPES
        or source.get("binding_status") != "content_digest"
    ):
        return False, "pre_execution_source_unverified", None
    if proof.get("expected_check_ref") != expected_entry.get("expected_check_ref"):
        return False, "pre_execution_proof_ref_mismatch", None
    proof_scope_id = proof.get("scope_id")
    if proof_scope_id is not None and proof_scope_id != scope_id:
        return False, "pre_execution_proof_scope_mismatch", None
    if proof.get("check_id") != expected_entry.get("check_id") or proof.get(
        "definition_version"
    ) != expected_entry.get("definition_version"):
        return False, "pre_execution_proof_check_mismatch", None
    if proof.get("rule_ref") != expected_entry.get("rule_ref"):
        return False, "pre_execution_proof_rule_mismatch", None
    recomputed = _recompute_closure_digest(proof)
    if proof.get("closure_digest") != recomputed:
        return False, "pre_execution_closure_digest_mismatch", recomputed
    ok, reason = _verify_callable(
        pre_execution_authority,
        {
            "scope_id": scope_id,
            "expected_check_ref": expected_entry.get("expected_check_ref"),
            "expected_entry": copy.deepcopy(expected_entry),
            "proof": copy.deepcopy(proof),
            "recomputed_closure_digest": recomputed,
            "current_authorization": copy.deepcopy(current_authorization),
        },
        missing_reason="pre_execution_authority_missing",
        rejected_reason="pre_execution_authority_unverified",
        error_reason="pre_execution_authority_error",
    )
    if not ok:
        return False, reason, recomputed
    return True, None, recomputed


def _equivalence_basis(pre_proof, comparisons, *, origin_authenticated):
    return admission_equivalence.project_equivalence_basis(
        pre_proof,
        comparisons,
        origin_authenticated=origin_authenticated,
    )


def _derive_strict_expected_from_pre_proof(expected_entry, pre_proof):
    """Build a temporary strict #52 Expected from immutable Expected + P0 proof.

    Reuses ``reconciliation.derive_strict_expected()`` without fabricating a
    current Receipt or dummy resolution evidence refs. The original Expected is
    not mutated. P0 ``prerequisite_inputs`` are not Expected ``input_refs``.
    """
    if not isinstance(pre_proof.get("source_ref"), dict):
        return None, "pre_execution_source_unverified"
    resolved = {
        "source_ref": copy.deepcopy(pre_proof.get("source_ref")),
        "rule_ref": copy.deepcopy(pre_proof.get("rule_ref")),
        "profile_ref": copy.deepcopy(pre_proof.get("profile_ref")),
        "baseline_ref": copy.deepcopy(pre_proof.get("baseline_ref")),
        "changed_paths_content_digest": pre_proof.get("changed_paths_content_digest"),
    }
    if "verified_deleted_scope" in pre_proof:
        resolved["verified_deleted_scope"] = copy.deepcopy(
            pre_proof.get("verified_deleted_scope")
        )
    strict, status, reason = reconciliation.derive_strict_expected(
        expected_entry, resolved
    )
    if status != "matched" or strict is None:
        return None, reason or "strict_expected_unresolved"
    return strict, None


def _collect_verified_equivalent_failed_ids(candidate, comparisons, strict_expected):
    """Return sorted result_ids of verified, input-equivalent, applicable Native FAILs."""
    failed_ids = []
    for result, comparison in zip(candidate["results"], comparisons, strict=True):
        if comparison.get("equivalent") is not True:
            continue
        if result.get("status") != "failed":
            continue
        if strict_expected is not None:
            try:
                single = check_contract.evaluate_expected_satisfaction(
                    [result], strict_expected
                )
            except check_contract.CheckContractError:
                continue
            if single.get("reason") == "native_result_mismatched":
                continue
        rid = result["result_id"]
        if rid not in failed_ids:
            failed_ids.append(rid)
    failed_ids.sort()
    return failed_ids


def _evaluate_historical_candidate(
    expected_entry,
    pre_proof,
    candidate,
    policy,
    *,
    historical_origin_authority,
    current_authorization,
):
    """Return coverage decision for one historical candidate against one Expected."""
    if candidate["check_id"] != expected_entry.get("check_id") or candidate[
        "definition_version"
    ] != expected_entry.get("definition_version"):
        return {
            "admitted": False,
            "status": "rejected",
            "origin_status": "unverified",
            "obligation_status": "unsatisfied",
            "reason": "check_identity_mismatch",
            "equivalence_basis": None,
            "comparisons": [],
            "native_fail": False,
            "failed_result_ids": [],
        }
    if not _implementation_approved(policy, candidate):
        return {
            "admitted": False,
            "status": "rejected",
            "origin_status": "unverified",
            "obligation_status": "unsatisfied",
            "reason": "verification_implementation_unapproved",
            "equivalence_basis": None,
            "comparisons": [],
            "native_fail": False,
            "failed_result_ids": [],
        }

    origin_ok, origin_reason = _verify_callable(
        historical_origin_authority,
        {
            "historical_scope_id": candidate["historical_scope_id"],
            "historical_expected_check_ref": candidate["historical_expected_check_ref"],
            "historical_event_ref": copy.deepcopy(
                candidate.get("historical_event_ref")
            ),
            "result_origins": copy.deepcopy(candidate["result_origins"]),
            "results": copy.deepcopy(candidate["results"]),
            "verification_implementation": copy.deepcopy(
                candidate["verification_implementation"]
            ),
            "check_id": candidate["check_id"],
            "definition_version": candidate["definition_version"],
            "historical_applicability": copy.deepcopy(candidate.get("applicability")),
            "current_authorization": copy.deepcopy(current_authorization),
        },
        missing_reason="historical_origin_authority_missing",
        rejected_reason="historical_origin_not_accepted",
        error_reason="historical_origin_authority_error",
    )
    if not origin_ok:
        return {
            "admitted": False,
            "status": "unverified",
            "origin_status": "unverified",
            "obligation_status": "unknown",
            "reason": origin_reason,
            "equivalence_basis": None,
            "comparisons": [],
            "native_fail": False,
            "failed_result_ids": [],
        }

    comparisons = [
        admission_equivalence.compare_pre_execution_to_historical_result(
            pre_proof, result
        )
        for result in candidate["results"]
    ]
    basis = _equivalence_basis(pre_proof, comparisons, origin_authenticated=True)
    strict_expected, strict_reason = _derive_strict_expected_from_pre_proof(
        expected_entry, pre_proof
    )
    verified_failed_ids = (
        _collect_verified_equivalent_failed_ids(candidate, comparisons, strict_expected)
        if strict_expected is not None
        else []
    )
    if any(item.get("equivalent") is not True for item in comparisons):
        reason = next(
            (
                item.get("reason")
                for item in comparisons
                if item.get("equivalent") is not True
            ),
            "input_not_equivalent",
        )
        return {
            "admitted": False,
            "status": "rejected",
            "origin_status": "verified",
            "obligation_status": "unsatisfied",
            "reason": reason or "input_not_equivalent",
            "equivalence_basis": basis,
            "comparisons": comparisons,
            "native_fail": bool(verified_failed_ids),
            "failed_result_ids": verified_failed_ids,
        }

    if strict_expected is None:
        return {
            "admitted": False,
            "status": "unverified",
            "origin_status": "verified",
            "obligation_status": "unknown",
            "reason": strict_reason or "strict_expected_unresolved",
            "equivalence_basis": basis,
            "comparisons": comparisons,
            "native_fail": False,
            "failed_result_ids": [],
        }

    try:
        satisfaction = check_contract.evaluate_expected_satisfaction(
            list(candidate["results"]), strict_expected
        )
    except check_contract.CheckContractError as error:
        return {
            "admitted": False,
            "status": "rejected",
            "origin_status": "verified",
            "obligation_status": "unsatisfied",
            "reason": error.code,
            "equivalence_basis": basis,
            "comparisons": comparisons,
            "native_fail": bool(verified_failed_ids),
            "failed_result_ids": verified_failed_ids,
        }
    if satisfaction.get("status") != "satisfied":
        native_fail = bool(verified_failed_ids)
        return {
            "admitted": False,
            "status": "unsatisfied",
            "origin_status": "verified",
            "obligation_status": "unsatisfied",
            "reason": (
                "verified_native_fail_not_reusable_as_coverage"
                if native_fail
                else satisfaction.get("reason") or "result_not_eligible"
            ),
            "equivalence_basis": basis,
            "comparisons": comparisons,
            "satisfaction": satisfaction,
            "native_fail": native_fail,
            "failed_result_ids": verified_failed_ids,
        }

    for comparison in comparisons:
        # Keep comparator trusted=False: equivalence alone is not T2 trust.
        comparison["whole_check_reuse_admitted"] = True
        comparison["check_satisfaction_evaluated"] = True
        comparison["admission_status"] = "admitted"

    return {
        "admitted": True,
        "status": "admitted",
        "origin_status": "verified",
        "obligation_status": "satisfied",
        "reason": None,
        "equivalence_basis": {
            **basis,
            "verified": True,
            "check_satisfaction_status": "satisfied",
            "selected_result_ids": list(satisfaction.get("selected_result_ids") or ()),
            "current_phase": current_authorization["phase"],
            "current_action": current_authorization["action"],
            "current_target_ref": current_authorization["target_ref"],
            "current_candidate_digest": current_authorization.get("candidate_digest"),
        },
        "comparisons": comparisons,
        "satisfaction": satisfaction,
        "native_fail": bool(verified_failed_ids),
        "failed_result_ids": verified_failed_ids,
    }


def _empty_entry(scope_id, expected_entry, *, status, obligation_status, reasons):
    return {
        "scope_id": scope_id,
        "expected_check_ref": expected_entry.get("expected_check_ref"),
        "check_name": expected_entry.get("name"),
        "check_id": expected_entry.get("check_id"),
        "status": status,
        "admitted": False,
        "origin_status": "unverified",
        "obligation_status": obligation_status,
        "historical_scope_id": None,
        "historical_expected_check_ref": None,
        "historical_event_ref": None,
        "result_origins": [],
        "equivalence_basis": None,
        "result_ids": [],
        "reasons": list(reasons),
    }


def _reuse_coverage_entry(entry):
    return {
        "scope_id": entry["scope_id"],
        "expected_check_ref": entry["expected_check_ref"],
        "check_name": entry.get("check_name"),
        "admission_status": entry["status"],
        "admitted": entry.get("admitted") is True,
        "source_kind": "historical_reuse" if entry.get("admitted") else None,
        "origin_status": entry.get("origin_status"),
        "obligation_status": entry.get("obligation_status"),
        "historical_scope_id": entry.get("historical_scope_id"),
        "historical_expected_check_ref": entry.get("historical_expected_check_ref"),
        "historical_event_ref": copy.deepcopy(entry.get("historical_event_ref")),
        "result_origins": copy.deepcopy(entry.get("result_origins") or []),
        "equivalence_basis": copy.deepcopy(entry.get("equivalence_basis")),
        "result_ids": list(entry.get("result_ids") or ()),
        "reasons": list(entry.get("reasons") or ()),
    }


def _historical_candidate_sort_key(candidate, decision):
    selected_ids = tuple(
        sorted(
            (decision.get("equivalence_basis") or {}).get("selected_result_ids") or ()
        )
    )
    result_ids = tuple(
        sorted(result["result_id"] for result in candidate.get("results") or ())
    )
    return (
        candidate["historical_scope_id"],
        candidate["historical_expected_check_ref"],
        selected_ids,
        result_ids,
        _digest(candidate),
    )


def _historical_failure_record(
    candidate,
    result_id,
    *,
    expected_entry,
    current_authorization,
    profile_sha256,
    reason="verified_native_fail_not_reusable_as_coverage",
):
    origin_by_id = {
        origin["result_id"]: origin for origin in candidate["result_origins"]
    }
    origin_trace = _gate_origin(
        origin_by_id[result_id], "historical_result_origin_invalid"
    )
    applicable_to = {
        "target_ref": current_authorization["target_ref"],
        "phase": current_authorization["phase"],
        "action": current_authorization["action"],
        "candidate_digest": current_authorization.get("candidate_digest"),
        "rule_ref": copy.deepcopy(expected_entry.get("rule_ref")),
        "profile_sha256": profile_sha256,
    }
    return {
        "result_id": result_id,
        "failure_kind": "native_failure",
        "native_status": "failed",
        "origin_trace": origin_trace,
        "applicable_to": applicable_to,
        "issued_at": None,
        "reason": reason,
        "historical_scope_id": candidate["historical_scope_id"],
        "historical_expected_check_ref": candidate["historical_expected_check_ref"],
    }


def resolve_historical_coverage(
    expected_entry,
    pre_proof,
    candidates,
    policy,
    *,
    scope_id,
    historical_origin_authority,
    current_authorization,
    profile_sha256=None,
    adjudications=(),
    as_of=None,
    adjudication_authority=None,
):
    """Resolve all historical candidates for one Expected entry (IP08.R3).

    Retains every candidate evaluation, surfaces verified input-equivalent
    historical Native FAILs, resolves optional adjudications via
    :func:`engineering_ci.authority.records.resolve_adjudication`, and blocks
    reuse whenever any unresolved or conflicting historical failure remains.
    """
    if not isinstance(adjudications, (list, tuple)) or any(
        not isinstance(item, dict) for item in adjudications
    ):
        raise AdmissionError("historical_adjudications_invalid")
    if adjudication_authority is not None and not callable(adjudication_authority):
        raise AdmissionError("adjudication_authority_invalid")

    normalized_candidates = [
        candidate
        if isinstance(candidate, dict)
        and "result_origins" in candidate
        and "results" in candidate
        and "verification_implementation" in candidate
        else _historical_candidate(candidate)
        for candidate in candidates
    ]
    matching = [
        candidate
        for candidate in normalized_candidates
        if candidate["check_id"] == expected_entry.get("check_id")
        and candidate["definition_version"] == expected_entry.get("definition_version")
    ]
    expected_ref = expected_entry.get("expected_check_ref")
    if not matching:
        return {
            "entry": _empty_entry(
                scope_id,
                expected_entry,
                status="unverified",
                obligation_status="unknown",
                reasons=["historical_candidate_missing"],
            ),
            "candidate_evaluations": [],
            "authenticated_failures": [],
            "superseded_failures": [],
            "applied_adjudications": [],
            "adjudication_resolutions": [],
        }

    decisions = [
        (
            candidate,
            _evaluate_historical_candidate(
                expected_entry,
                pre_proof,
                candidate,
                policy,
                historical_origin_authority=historical_origin_authority,
                current_authorization=current_authorization,
            ),
        )
        for candidate in matching
    ]

    candidate_evaluations = [
        {
            "historical_scope_id": candidate["historical_scope_id"],
            "historical_expected_check_ref": candidate["historical_expected_check_ref"],
            "status": decision["status"],
            "admitted": decision.get("admitted") is True,
            "origin_status": decision["origin_status"],
            "obligation_status": decision["obligation_status"],
            "reason": decision.get("reason"),
            "result_ids": [result["result_id"] for result in candidate["results"]],
            "equivalence_basis": copy.deepcopy(decision.get("equivalence_basis")),
        }
        for candidate, decision in decisions
    ]

    admitted = [
        (candidate, decision)
        for candidate, decision in decisions
        if decision.get("admitted") is True
    ]

    unresolved_failures = []
    superseded_failures = []
    applied_adjudications = []
    seen_applied_adj_digests = set()
    adjudication_resolutions = []
    equivalent_fail_candidates = []
    adjudication_conflict = False

    seen_failure_keys = set()
    for candidate, decision in sorted(
        decisions, key=lambda item: _historical_candidate_sort_key(item[0], item[1])
    ):
        if (
            decision.get("origin_status") == "verified"
            and decision.get("native_fail") is True
            and decision.get("failed_result_ids")
        ):
            equivalent_fail_candidates.append((candidate, decision))
            for failed_rid in sorted(decision.get("failed_result_ids") or ()):
                failure_rec = _historical_failure_record(
                    candidate,
                    failed_rid,
                    expected_entry=expected_entry,
                    current_authorization=current_authorization,
                    profile_sha256=profile_sha256,
                )
                fail_dedupe_key = (failed_rid, _digest(failure_rec["origin_trace"]))
                if fail_dedupe_key in seen_failure_keys:
                    continue
                seen_failure_keys.add(fail_dedupe_key)
                if adjudications:
                    if as_of is None:
                        adjudication_resolutions.append(
                            {
                                "result_id": failed_rid,
                                "status": "unresolved",
                                "reason": "adjudication_time_missing",
                            }
                        )
                        unresolved_failures.append(failure_rec)
                        continue
                    try:
                        resolution = authority_records.resolve_adjudication(
                            adjudications,
                            result_id=failed_rid,
                            as_of=as_of,
                            scope_id=scope_id,
                            expected_check_ref=expected_ref,
                            failure_origin=failure_rec["origin_trace"],
                            authority_verifier=adjudication_authority,
                            require_authority_verifier=True,
                            require_scope_binding=True,
                            require_evidence_refs=True,
                            require_origin_binding=True,
                        )
                    except authority_records.AuthorityError as error:
                        raise AdmissionError(error.code) from None
                    applied_adj = resolution.adjudication
                    adjudication_resolutions.append(
                        {
                            "result_id": failed_rid,
                            "status": resolution.status,
                            "reason": resolution.reason,
                            "disposition": (
                                applied_adj.get("disposition")
                                if applied_adj is not None
                                else None
                            ),
                            "valid_until": (
                                applied_adj.get("valid_until")
                                if applied_adj is not None
                                else None
                            ),
                            "revoked_at": (
                                applied_adj.get("revoked_at")
                                if applied_adj is not None
                                else None
                            ),
                            "conflicting_count": len(resolution.conflicting),
                        }
                    )
                    if resolution.status == "resolved" and applied_adj is not None:
                        superseded_failures.append(failure_rec)
                        resolved_items = resolution.adjudications or (applied_adj,)
                        for resolved_item in resolved_items:
                            adj_copy = copy.deepcopy(resolved_item)
                            adj_digest = _digest(adj_copy)
                            if adj_digest not in seen_applied_adj_digests:
                                seen_applied_adj_digests.add(adj_digest)
                                applied_adjudications.append(adj_copy)
                    elif resolution.status == "conflict":
                        adjudication_conflict = True
                        conflict_rec = dict(failure_rec)
                        conflict_rec["reason"] = "historical_adjudication_conflict"
                        unresolved_failures.append(conflict_rec)
                    else:
                        unresolved_failures.append(failure_rec)
                else:
                    unresolved_failures.append(failure_rec)

    if unresolved_failures:
        equivalent_fail_candidates.sort(
            key=lambda item: _historical_candidate_sort_key(item[0], item[1])
        )
        candidate, decision = equivalent_fail_candidates[0]
        if adjudication_conflict:
            reasons = [
                "historical_adjudication_conflict",
                "verified_native_fail_not_reusable_as_coverage",
            ]
        elif admitted:
            reasons = [
                "verified_native_fail_not_reusable_as_coverage",
                "historical_failure_conflict_unresolved",
            ]
        else:
            reasons = ["verified_native_fail_not_reusable_as_coverage"]
        entry = {
            "scope_id": scope_id,
            "expected_check_ref": expected_ref,
            "check_name": expected_entry.get("name"),
            "check_id": expected_entry.get("check_id"),
            "status": "unsatisfied",
            "admitted": False,
            "origin_status": "verified",
            "obligation_status": "unsatisfied",
            "historical_scope_id": candidate["historical_scope_id"],
            "historical_expected_check_ref": candidate["historical_expected_check_ref"],
            "historical_event_ref": copy.deepcopy(
                candidate.get("historical_event_ref")
            ),
            "result_origins": copy.deepcopy(candidate["result_origins"]),
            "equivalence_basis": copy.deepcopy(decision.get("equivalence_basis")),
            "result_ids": [result["result_id"] for result in candidate["results"]],
            "reasons": reasons,
        }
        return {
            "entry": entry,
            "candidate_evaluations": candidate_evaluations,
            "authenticated_failures": unresolved_failures,
            "superseded_failures": superseded_failures,
            "applied_adjudications": applied_adjudications,
            "adjudication_resolutions": adjudication_resolutions,
        }

    if admitted:
        admitted.sort(key=lambda item: _historical_candidate_sort_key(item[0], item[1]))
        candidate, decision = admitted[0]
        entry = {
            "scope_id": scope_id,
            "expected_check_ref": expected_ref,
            "check_name": expected_entry.get("name"),
            "check_id": expected_entry.get("check_id"),
            "status": "admitted",
            "admitted": True,
            "origin_status": "verified",
            "obligation_status": "satisfied",
            "historical_scope_id": candidate["historical_scope_id"],
            "historical_expected_check_ref": candidate["historical_expected_check_ref"],
            "historical_event_ref": copy.deepcopy(
                candidate.get("historical_event_ref")
            ),
            "result_origins": copy.deepcopy(candidate["result_origins"]),
            "equivalence_basis": copy.deepcopy(decision["equivalence_basis"]),
            "result_ids": [result["result_id"] for result in candidate["results"]],
            "reasons": [],
        }
        return {
            "entry": entry,
            "candidate_evaluations": candidate_evaluations,
            "authenticated_failures": [],
            "superseded_failures": superseded_failures,
            "applied_adjudications": applied_adjudications,
            "adjudication_resolutions": adjudication_resolutions,
        }

    ranked = sorted(
        decisions,
        key=lambda item: (
            0
            if item[1]["status"] == "unsatisfied"
            else 1
            if item[1]["status"] == "rejected"
            else 2,
            *_historical_candidate_sort_key(item[0], item[1]),
        ),
    )
    candidate, decision = ranked[0]
    entry = {
        "scope_id": scope_id,
        "expected_check_ref": expected_ref,
        "check_name": expected_entry.get("name"),
        "check_id": expected_entry.get("check_id"),
        "status": decision["status"],
        "admitted": False,
        "origin_status": decision["origin_status"],
        "obligation_status": decision["obligation_status"],
        "historical_scope_id": candidate["historical_scope_id"],
        "historical_expected_check_ref": candidate["historical_expected_check_ref"],
        "historical_event_ref": copy.deepcopy(candidate.get("historical_event_ref")),
        "result_origins": copy.deepcopy(candidate["result_origins"]),
        "equivalence_basis": copy.deepcopy(decision.get("equivalence_basis")),
        "result_ids": [result["result_id"] for result in candidate["results"]],
        "reasons": [decision["reason"]] if decision.get("reason") else [],
    }
    return {
        "entry": entry,
        "candidate_evaluations": candidate_evaluations,
        "authenticated_failures": [],
        "superseded_failures": superseded_failures,
        "applied_adjudications": applied_adjudications,
        "adjudication_resolutions": adjudication_resolutions,
    }


def _validate_obligation_associations_for_reuse(
    associations, *, scope_id, expected_set_ref, phase
):
    if not isinstance(associations, dict):
        raise AdmissionError("obligation_associations_invalid")
    if (
        associations.get("scope_id") != scope_id
        or associations.get("expected_set_ref") != expected_set_ref
    ):
        raise AdmissionError("admission_scope_mismatch")
    if associations.get("phase") != phase:
        raise AdmissionError("admission_authorization_mismatch")
    due_refs = associations.get("due_check_refs")
    omitted_refs = associations.get("omitted_required_check_refs", ())
    cross_reasons = associations.get("cross_check_reasons", ())
    unverified_obs = associations.get("unverified_obligation_refs", ())
    check_to_obs = associations.get("check_to_obligations", {})
    if (
        not isinstance(due_refs, (list, tuple))
        or not isinstance(omitted_refs, (list, tuple))
        or not isinstance(cross_reasons, (list, tuple))
        or not isinstance(unverified_obs, (list, tuple))
        or not isinstance(check_to_obs, dict)
    ):
        raise AdmissionError("obligation_associations_invalid")
    return {
        "due_check_refs": tuple(due_refs),
        "omitted_required_check_refs": tuple(omitted_refs),
        "cross_check_reasons": tuple(cross_reasons),
        "unverified_obligation_refs": frozenset(unverified_obs),
        "check_to_obligations": check_to_obs,
    }


def _expected_branch_for_target_ref(target_ref):
    if isinstance(target_ref, str) and target_ref.startswith("refs/heads/"):
        branch = target_ref.removeprefix("refs/heads/")
        if branch:
            return branch
    return None


def _validate_ruleset_observation_for_reuse(observation, *, target_ref):
    if not isinstance(observation, dict) or (
        observation.get("kind") != "github-ruleset-observation"
    ):
        raise AdmissionError("ruleset_observation_invalid")
    observed_branch = observation.get("branch")
    if not isinstance(observed_branch, str) or not observed_branch.strip():
        raise AdmissionError("ruleset_observation_invalid")
    completeness = observation.get("completeness")
    visibility = observation.get("visibility")
    native_contexts = observation.get("native_required_contexts")
    invalid_items = observation.get("invalid_items", ())
    unparsed_paths = observation.get("unparsed_paths", ())
    if (
        not isinstance(completeness, dict)
        or not isinstance(visibility, dict)
        or not isinstance(native_contexts, (list, tuple))
        or any(not isinstance(item, str) for item in native_contexts)
        or not isinstance(invalid_items, (list, tuple))
        or not isinstance(unparsed_paths, (list, tuple))
    ):
        raise AdmissionError("ruleset_observation_invalid")
    expected_branch = _expected_branch_for_target_ref(target_ref)
    branch_matches = expected_branch is not None and observed_branch == expected_branch
    authoritative_complete = (
        completeness.get("authoritative_complete") is True
        and not invalid_items
        and not unparsed_paths
    )
    complete = branch_matches and authoritative_complete
    if not branch_matches:
        status = "target_branch_mismatch"
    elif not authoritative_complete:
        status = "incomplete"
    else:
        status = "complete"
    return {
        "complete": complete,
        "branch_matches": branch_matches,
        "observed_branch": observed_branch,
        "expected_branch": expected_branch,
        "status": status,
        "completeness": copy.deepcopy(completeness),
        "visibility": copy.deepcopy(visibility),
        "native_required_contexts": tuple(native_contexts),
        "invalid_item_count": len(invalid_items),
        "unparsed_path_count": len(unparsed_paths),
    }


def _extract_edge_node_ids(endpoint, refs_by_name, valid_refs):
    """Map a native or synthetic dependency endpoint to canonical node IDs.

    Returns a deduplicated list of node IDs. When an endpoint identifies a check
    only by ``name`` and multiple distinct check instances share that name, ALL
    matching check instance refs are returned (never silently overwritten by
    Expected ordering).
    """
    if isinstance(endpoint, str):
        if endpoint in valid_refs:
            return [endpoint]
        if endpoint in refs_by_name:
            return list(refs_by_name[endpoint])
        if endpoint.startswith("prerequisite_action:") and len(endpoint) > len(
            "prerequisite_action:"
        ):
            return [endpoint]
        return []
    if isinstance(endpoint, dict):
        if (
            "expected_check_ref" in endpoint
            and endpoint["expected_check_ref"] is not None
        ):
            if endpoint["expected_check_ref"] in valid_refs:
                return [endpoint["expected_check_ref"]]
            return []
        kind = endpoint.get("kind")
        name = endpoint.get("name")
        if kind == "prerequisite_action":
            if isinstance(name, str) and name.strip():
                return [f"prerequisite_action:{name}"]
            return []
        if kind == "tests":
            return ["tests"]
        if kind == "execution_report":
            return []
        if isinstance(name, str) and name in refs_by_name:
            return list(refs_by_name[name])
        if isinstance(kind, str) and kind and isinstance(name, str) and name:
            return [f"{kind}:{name}"]
    return []


def _artifact_record_verified(item):
    """Fail closed if an artifact proof explicitly marks unverified, failed, or errored."""
    if not isinstance(item, dict):
        return True
    if "verified" in item and item["verified"] is not True:
        return False
    if "ok" in item and item["ok"] is not True:
        return False
    if "reason" in item and item["reason"] is not None:
        return False
    status = item.get("status")
    return status is None or status in {"verified", "passed", "ready", "ok"}


_ARTIFACT_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_valid_native_artifact_sha256(value):
    return isinstance(value, str) and bool(_ARTIFACT_SHA256_HEX_RE.fullmatch(value))


def _is_confined_rel_posix_path(value):
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("/")
        or value.endswith("/")
        or "\\" in value
        or "\0" in value
        or re.match(r"^[A-Za-z]:", value)
    ):
        return False
    return not any(part in {"", ".", ".."} for part in value.split("/"))


def _native_closure_materialization_valid(item, *, req_kind, req_path, actual_sha):
    """Verify actual materialization fields on a native ``evaluate_edge`` closure."""
    if not _is_valid_native_artifact_sha256(actual_sha):
        return False
    if req_kind not in dependency_contract.OUTPUT_REF_KINDS:
        return False
    if not _is_confined_rel_posix_path(req_path):
        return False
    raw_objects = item.get("materialized_objects")
    raw_files = item.get("materialized_files")
    raw_digests = item.get("materialized_file_digests")
    if (
        not isinstance(raw_objects, list)
        or not raw_objects
        or not isinstance(raw_files, list)
        or not isinstance(raw_digests, dict)
    ):
        return False
    if any(not _is_confined_rel_posix_path(path) for path in raw_files):
        return False
    if len(raw_files) != len(set(raw_files)):
        return False
    if set(raw_digests.keys()) != set(raw_files):
        return False
    if any(not _is_valid_native_artifact_sha256(val) for val in raw_digests.values()):
        return False

    matched_object = False
    for obj in raw_objects:
        if not isinstance(obj, dict):
            return False
        obj_kind = obj.get("kind")
        obj_path = obj.get("path")
        if obj_kind not in dependency_contract.OUTPUT_REF_KINDS or (
            not _is_confined_rel_posix_path(obj_path)
        ):
            return False
        if obj_kind == req_kind and obj_path == req_path:
            matched_object = True
    if not matched_object:
        return False

    if req_kind == "file":
        if raw_files != [req_path]:
            return False
        if raw_digests.get(req_path) != actual_sha:
            return False
    elif req_kind == "directory":
        req_parts = tuple(req_path.split("/"))
        for path in raw_files:
            parts = tuple(path.split("/"))
            if len(parts) <= len(req_parts) or parts[: len(req_parts)] != req_parts:
                return False
    return True


def _artifact_matches_data_edge(edge_spec, available_items):
    """Return True only when an available artifact genuinely proves the DATA edge."""
    if edge_spec.get("resolution") == "unresolved":
        return False
    if not available_items:
        return False
    output_ref = edge_spec.get("output_ref")
    expected_producer_ref = edge_spec.get("producer_ref")
    expected_consumer_ref = edge_spec.get("consumer_ref")
    expected_sha = edge_spec.get("sha256")
    expected_artifact_id = edge_spec.get("artifact_id")
    expected_artifact_ref = edge_spec.get("artifact_ref")

    for item in available_items:
        if isinstance(item, str):
            # Bare string tokens are only allowed for legacy synthetic edges
            # that declare solely an artifact_id (never output_ref or sha256).
            if (
                output_ref is None
                and expected_sha is None
                and expected_artifact_ref is None
                and expected_artifact_id is not None
                and item == expected_artifact_id
            ):
                return True
            continue
        if not isinstance(item, dict) or not _artifact_record_verified(item):
            continue
        if (
            isinstance(expected_producer_ref, dict)
            and isinstance(item.get("producer_ref"), dict)
            and item["producer_ref"] != expected_producer_ref
        ):
            continue
        if (
            isinstance(expected_consumer_ref, dict)
            and isinstance(item.get("consumer_ref"), dict)
            and item["consumer_ref"] != expected_consumer_ref
        ):
            continue
        if isinstance(output_ref, dict):
            # Native output_ref requires explicit verified=True, valid confined
            # output_ref, top-level measured 64-hex sha256 (never falling back
            # to declared output_ref.sha256), no failure reason, and consistent
            # confined materialization proof.
            if item.get("verified") is not True:
                continue
            if (
                isinstance(expected_producer_ref, dict)
                and item.get("producer_ref") != expected_producer_ref
            ):
                continue
            raw_item_out = item.get("output_ref")
            if not isinstance(raw_item_out, dict):
                continue
            try:
                dependency_contract.validate_output_ref(
                    output_ref, error_type=ValueError
                )
                dependency_contract.validate_output_ref(
                    raw_item_out, error_type=ValueError
                )
            except ValueError:
                continue
            req_kind = output_ref.get("kind")
            req_path = output_ref.get("path")
            req_sha = output_ref.get("sha256")
            if (
                raw_item_out.get("kind") != req_kind
                or raw_item_out.get("path") != req_path
            ):
                continue
            actual_sha = item.get("sha256")
            if not _is_valid_native_artifact_sha256(actual_sha):
                continue
            if (
                raw_item_out.get("sha256") is not None
                and actual_sha != raw_item_out["sha256"]
            ):
                continue
            if req_sha is not None and actual_sha != req_sha:
                continue
            if not _native_closure_materialization_valid(
                item, req_kind=req_kind, req_path=req_path, actual_sha=actual_sha
            ):
                continue
            return True

        # Synthetic / P0 generated_input edge: ALL declared fields must match.
        matched = True
        if expected_artifact_id is not None and (
            item.get("artifact_id") != expected_artifact_id
        ):
            matched = False
        if expected_artifact_ref is not None and (
            item.get("artifact_ref") != expected_artifact_ref
        ):
            matched = False
        if expected_sha is not None and item.get("sha256") != expected_sha:
            matched = False
        if edge_spec.get("path") is not None and item.get("path") != edge_spec["path"]:
            matched = False
        if matched and (
            expected_artifact_id is not None
            or expected_artifact_ref is not None
            or expected_sha is not None
            or edge_spec.get("path") is not None
        ):
            return True
    return False


def _compute_pre_dispatch_summary(
    *,
    entries,
    expected_by_ref,
    proofs_by_ref,
    assoc_info,
    ruleset_info,
    dependency_edges,
    available_prerequisite_artifacts,
):
    applicable_refs = [
        entry["expected_check_ref"]
        for entry in entries
        if entry["obligation_status"] != "not_applicable"
    ]
    valid_refs = set(applicable_refs)
    refs_by_name = {}
    for ref in applicable_refs:
        name = expected_by_ref[ref].get("name")
        if isinstance(name, str) and name:
            refs_by_name.setdefault(name, []).append(ref)
    for refs in refs_by_name.values():
        refs.sort()
    entry_by_ref = {entry["expected_check_ref"]: entry for entry in entries}

    must_execute = set()
    reasons_by_ref = {}
    native_context_rerun_refs = []
    producer_rerun_refs = []

    def require_exec(node_id, reason):
        must_execute.add(node_id)
        reasons_by_ref.setdefault(node_id, [])
        if reason not in reasons_by_ref[node_id]:
            reasons_by_ref[node_id].append(reason)

    for ref in applicable_refs:
        entry = entry_by_ref[ref]
        if not entry["admitted"]:
            require_exec(ref, (entry["reasons"] or ["obligation_not_admitted"])[0])

    if assoc_info is not None:
        if assoc_info["cross_check_reasons"]:
            for ref in applicable_refs:
                require_exec(ref, "obligation_associations_incomplete")
        for ref in assoc_info["omitted_required_check_refs"]:
            if ref in valid_refs:
                require_exec(ref, "required_check_omitted_by_universe")
        for ref in applicable_refs:
            linked_obs = assoc_info["check_to_obligations"].get(ref) or ()
            if any(
                ob_ref in assoc_info["unverified_obligation_refs"]
                for ob_ref in linked_obs
            ):
                require_exec(ref, "obligation_applicability_unverified")

    native_contexts = ()
    ruleset_status = "not_supplied"
    observed_branch = None
    ruleset_branch_matched = None
    if ruleset_info is not None:
        ruleset_status = ruleset_info["status"]
        native_contexts = ruleset_info["native_required_contexts"]
        observed_branch = ruleset_info["observed_branch"]
        ruleset_branch_matched = ruleset_info["branch_matches"]
        if not ruleset_info["branch_matches"]:
            for ref in applicable_refs:
                require_exec(ref, "ruleset_observation_target_mismatch")
        elif not ruleset_info["complete"]:
            for ref in applicable_refs:
                require_exec(ref, "ruleset_observation_incomplete")
        else:
            native_context_set = set(native_contexts)
            for ref in applicable_refs:
                exp = expected_by_ref[ref]
                candidates_names = {
                    value
                    for value in (exp.get("name"), exp.get("native_context"))
                    if isinstance(value, str) and value
                }
                if candidates_names & native_context_set:
                    if ref not in native_context_rerun_refs:
                        native_context_rerun_refs.append(ref)
                    require_exec(ref, "native_required_context_execution_required")

    available_items = []
    if available_prerequisite_artifacts is not None:
        if not isinstance(
            available_prerequisite_artifacts, (list, tuple, set, frozenset)
        ):
            raise AdmissionError("available_prerequisite_artifacts_invalid")
        for item in available_prerequisite_artifacts:
            if isinstance(item, (str, dict)):
                available_items.append(item)
            else:
                raise AdmissionError("available_prerequisite_artifacts_invalid")

    # Normalize dependency_edges (Plan dict, dependency_contract dict, or list/tuple of edges).
    raw_edges = ()
    if dependency_edges:
        if isinstance(dependency_edges, dict):
            contract_dict = dependency_edges.get(
                "dependency_contract", dependency_edges
            )
            if (
                not isinstance(contract_dict, dict)
                or "edges" not in contract_dict
                or not isinstance(contract_dict["edges"], (list, tuple))
            ):
                raise AdmissionError("dependency_edges_invalid")
            if contract_dict.get("schema_version") == 2:
                dependency_contract.index_pre_execution_edges(
                    contract_dict, error_type=AdmissionError
                )
            raw_edges = contract_dict["edges"]
        elif isinstance(dependency_edges, (list, tuple)):
            raw_edges = dependency_edges
        else:
            raise AdmissionError("dependency_edges_invalid")

    data_edges = []
    for edge in raw_edges:
        if not isinstance(edge, dict):
            raise AdmissionError("dependency_edges_invalid")
        raw_kind = (
            edge.get("dependency_kind") or edge.get("kind") or edge.get("semantic")
        )
        edge_kind = str(raw_kind or "").lower()
        if edge_kind == "policy_only":
            continue
        if edge_kind not in {"data", "data_dependency"}:
            continue
        phase = edge.get("execution_phase")
        if phase is not None and phase != "pre_execution":
            continue
        raw_producer = edge.get("producer_ref", edge.get("producer"))
        raw_consumer = edge.get("consumer_ref", edge.get("consumer"))
        consumer_ids = _extract_edge_node_ids(raw_consumer, refs_by_name, valid_refs)
        if not consumer_ids:
            continue
        producer_ids = _extract_edge_node_ids(raw_producer, refs_by_name, valid_refs)
        if not producer_ids:
            # Fail closed: unresolvable DATA producer for a known consumer cannot be skipped.
            producer_ids = [f"unresolved_producer:{_digest(raw_producer)}"]
            resolution = "unresolved"
        else:
            resolution = edge.get("resolution")
        raw_output = edge.get("output_ref")
        if raw_output is not None and not isinstance(raw_output, dict):
            raise AdmissionError("dependency_edges_invalid")
        if (
            isinstance(raw_producer, dict)
            and isinstance(raw_consumer, dict)
            and edge.get("dependency_kind") in dependency_contract.DEPENDENCY_KINDS
        ):
            try:
                dependency_contract.node_key(raw_producer)
                dependency_contract.node_key(raw_consumer)
            except ValueError as error:
                raise AdmissionError("dependency_edges_invalid") from error
        for consumer_id in consumer_ids:
            for producer_id in producer_ids:
                data_edges.append(
                    {
                        "producer_id": producer_id,
                        "consumer_id": consumer_id,
                        "producer_ref": (
                            copy.deepcopy(raw_producer)
                            if isinstance(raw_producer, dict)
                            else None
                        ),
                        "consumer_ref": (
                            copy.deepcopy(raw_consumer)
                            if isinstance(raw_consumer, dict)
                            else None
                        ),
                        "output_ref": copy.deepcopy(raw_output),
                        "artifact_id": edge.get("artifact_id"),
                        "artifact_ref": edge.get("artifact_ref"),
                        "sha256": edge.get("sha256"),
                        "path": edge.get("path"),
                        "resolution": resolution,
                    }
                )

    for consumer_ref, proof in proofs_by_ref.items():
        if consumer_ref not in valid_refs or not isinstance(proof, dict):
            continue
        for prereq in proof.get("prerequisite_inputs") or ():
            if not isinstance(prereq, dict):
                continue
            gen_refs = prereq.get("generated_input_refs") or ()
            if (
                not gen_refs
                and str(prereq.get("dependency_kind") or "").lower() != "data"
            ):
                continue
            raw_prod = (
                prereq.get("producer_ref")
                or prereq.get("producer_expected_check_ref")
                or prereq.get("expected_check_ref")
                or prereq.get("producer_check_name")
                or prereq.get("check_name")
            )
            producer_ids = _extract_edge_node_ids(raw_prod, refs_by_name, valid_refs)
            if not producer_ids:
                continue
            for producer_id in producer_ids:
                if gen_refs:
                    for gen_ref in gen_refs:
                        if isinstance(gen_ref, dict):
                            data_edges.append(
                                {
                                    "producer_id": producer_id,
                                    "consumer_id": consumer_ref,
                                    "producer_ref": (
                                        copy.deepcopy(raw_prod)
                                        if isinstance(raw_prod, dict)
                                        else None
                                    ),
                                    "output_ref": None,
                                    "artifact_id": gen_ref.get("artifact_id"),
                                    "artifact_ref": gen_ref.get("artifact_ref"),
                                    "sha256": gen_ref.get("sha256"),
                                    "path": gen_ref.get("path"),
                                    "resolution": "resolved",
                                }
                            )
                        elif isinstance(gen_ref, str) and gen_ref:
                            data_edges.append(
                                {
                                    "producer_id": producer_id,
                                    "consumer_id": consumer_ref,
                                    "producer_ref": None,
                                    "output_ref": None,
                                    "artifact_id": gen_ref,
                                    "artifact_ref": None,
                                    "sha256": None,
                                    "path": None,
                                    "resolution": "resolved",
                                }
                            )
                else:
                    data_edges.append(
                        {
                            "producer_id": producer_id,
                            "consumer_id": consumer_ref,
                            "producer_ref": (
                                copy.deepcopy(raw_prod)
                                if isinstance(raw_prod, dict)
                                else None
                            ),
                            "output_ref": None,
                            "artifact_id": producer_id,
                            "artifact_ref": None,
                            "sha256": None,
                            "path": None,
                            "resolution": "resolved",
                        }
                    )

    # Fixed-point transitive DATA producer closure across checks and prerequisite actions.
    changed = True
    while changed:
        changed = False
        for edge_spec in data_edges:
            consumer_id = edge_spec["consumer_id"]
            producer_id = edge_spec["producer_id"]
            if consumer_id not in must_execute:
                continue
            if _artifact_matches_data_edge(edge_spec, available_items):
                continue
            reason = (
                "prerequisite_data_producer_unresolved"
                if edge_spec.get("resolution") == "unresolved"
                else "prerequisite_data_artifact_missing"
            )
            if producer_id not in producer_rerun_refs:
                producer_rerun_refs.append(producer_id)
            if producer_id not in must_execute:
                require_exec(producer_id, reason)
                changed = True
            else:
                require_exec(producer_id, reason)

    execution_required_refs = [ref for ref in applicable_refs if ref in must_execute]
    skippable_check_refs = [ref for ref in applicable_refs if ref not in must_execute]
    due_refs = (
        list(assoc_info["due_check_refs"])
        if assoc_info is not None
        else list(applicable_refs)
    )
    return {
        "due_check_refs": due_refs,
        "native_required_contexts": list(native_contexts),
        "ruleset_observation_status": ruleset_status,
        "observed_branch": observed_branch,
        "ruleset_target_branch_matched": ruleset_branch_matched,
        "producer_rerun_refs": producer_rerun_refs,
        "native_context_rerun_refs": native_context_rerun_refs,
        "execution_required_refs": execution_required_refs,
        "skippable_check_refs": skippable_check_refs,
        "reasons_by_ref": reasons_by_ref,
    }


def admit_historical_reuse(
    expected,
    *,
    pre_execution_proofs,
    historical_candidates,
    reuse_policy,
    current_authorization,
    historical_origin_authority=None,
    pre_execution_authority=None,
    authorization_authority=None,
    adjudications=(),
    as_of=None,
    adjudication_authority=None,
    obligation_associations=None,
    ruleset_observation=None,
    available_prerequisite_artifacts=None,
    dependency_edges=(),
    ref_scope_id=None,
):
    """Admit historically authenticated Actions evidence for current Expected instances.

    This is the #63 T2 / IP08.R3 contract surface (Actions historical sources
    only; Local → Actions T1-b handoff is not evaluated). It evaluates
    ``OriginAccepted ∧ InputEquivalent ∧ ResultEligible ∧ ScopeCovered ∧
    PolicyPermitsReuse`` *before* the current expensive Check runs and without
    requiring a current #66-C Receipt, Job, or Native Result.

    OriginAccepted and current Action×Target×Phase authorization require
    integration-supplied verifier callables; self-declared candidate flags and
    fabricated pre-execution proofs cannot produce admitted coverage. Verified
    input-equivalent historical Native FAILs block reuse unless explicitly
    resolved by a non-conflicting, authorized adjudication at ``as_of``.
    """
    try:
        scope = reconciliation._select_scope(expected, ref_scope_id)
        reconciliation._verify_scope(scope)
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_expected_invalid", native_code=error.code
        ) from None
    policy = _reuse_policy(reuse_policy)
    authorization = _current_authorization(current_authorization)
    historical_origin_authority = _callable_authority(
        historical_origin_authority, "historical_origin_authority_verifier_required"
    )
    pre_execution_authority = _callable_authority(
        pre_execution_authority, "pre_execution_authority_verifier_required"
    )
    authorization_authority = _callable_authority(
        authorization_authority, "authorization_authority_verifier_required"
    )
    proofs = _index_pre_execution_proofs(pre_execution_proofs)
    if not isinstance(historical_candidates, (list, tuple)):
        raise AdmissionError("historical_candidates_invalid")
    candidates = [_historical_candidate(item) for item in historical_candidates]

    scope_id = scope.get("scope_id")
    expected_set_ref = scope.get("expected_set_ref")
    profile_sha256 = (scope.get("effective_profile") or {}).get("profile_sha256")
    assoc_info = (
        _validate_obligation_associations_for_reuse(
            obligation_associations,
            scope_id=scope_id,
            expected_set_ref=expected_set_ref,
            phase=authorization["phase"],
        )
        if obligation_associations is not None
        else None
    )
    ruleset_info = (
        _validate_ruleset_observation_for_reuse(
            ruleset_observation, target_ref=authorization["target_ref"]
        )
        if ruleset_observation is not None
        else None
    )

    adjudicated_at_iso = None
    if as_of is not None:
        try:
            adjudicated_at_iso = authority_records._parse_datetime(
                as_of, "adjudication_as_of_invalid"
            ).isoformat()
        except authority_records.AuthorityError as error:
            raise AdmissionError(error.code) from None

    entries = []
    expected_by_ref = {}
    proofs_by_ref = {}
    authenticated_failures_by_instance = {}
    superseded_failures_by_instance = {}
    applied_adjudications = []
    seen_applied_adj = set()
    candidate_evaluations_by_instance = {}
    for expected_entry in scope.get("checks") or ():
        expected_ref = expected_entry.get("expected_check_ref")
        expected_by_ref[expected_ref] = expected_entry
        key = f"{scope_id}/{expected_ref}"
        applicability = expected_entry.get("applicability") or {}
        app_status = applicability.get("status")
        if app_status in _NOT_APPLICABLE_APPLICABILITY:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="not_applicable",
                    obligation_status="not_applicable",
                    reasons=[],
                )
            )
            continue
        if app_status in NOT_YET_DUE_APPLICABILITY:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="unverified",
                    obligation_status="unknown",
                    reasons=["current_obligation_not_yet_due"],
                )
            )
            continue

        permitted, policy_reason = _policy_permits_reuse(policy, expected_entry)
        if not permitted:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="rejected",
                    obligation_status="unsatisfied",
                    reasons=[policy_reason],
                )
            )
            continue

        auth_ok, auth_reason = _verify_callable(
            authorization_authority,
            {
                "scope_id": scope_id,
                "expected_check_ref": expected_ref,
                "expected_entry": copy.deepcopy(expected_entry),
                "current_authorization": copy.deepcopy(authorization),
            },
            missing_reason="current_authorization_authority_missing",
            rejected_reason="current_authorization_unverified",
            error_reason="current_authorization_authority_error",
        )
        if not auth_ok:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="unverified",
                    obligation_status="unknown",
                    reasons=[auth_reason],
                )
            )
            continue

        proof = proofs.get((scope_id, expected_ref))
        if proof is None:
            proof = proofs.get((None, expected_ref))
        if proof is None:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="unverified",
                    obligation_status="unknown",
                    reasons=["pre_execution_proof_missing"],
                )
            )
            continue
        proof_ok, proof_reason, _ = _authenticate_pre_execution_proof(
            proof,
            scope_id=scope_id,
            expected_entry=expected_entry,
            current_authorization=authorization,
            pre_execution_authority=pre_execution_authority,
        )
        if not proof_ok:
            entries.append(
                _empty_entry(
                    scope_id,
                    expected_entry,
                    status="unverified",
                    obligation_status="unknown",
                    reasons=[proof_reason],
                )
            )
            continue
        proofs_by_ref[expected_ref] = proof

        resolved = resolve_historical_coverage(
            expected_entry,
            proof,
            candidates,
            policy,
            scope_id=scope_id,
            historical_origin_authority=historical_origin_authority,
            current_authorization=authorization,
            profile_sha256=profile_sha256,
            adjudications=adjudications,
            as_of=as_of,
            adjudication_authority=adjudication_authority,
        )
        entries.append(resolved["entry"])
        candidate_evaluations_by_instance[key] = resolved["candidate_evaluations"]
        all_instance_failures = [
            *resolved["authenticated_failures"],
            *resolved["superseded_failures"],
        ]
        if all_instance_failures:
            authenticated_failures_by_instance[key] = all_instance_failures
        if resolved["superseded_failures"]:
            superseded_failures_by_instance[key] = resolved["superseded_failures"]
        for adj in resolved["applied_adjudications"]:
            adj_digest = _digest(adj)
            if adj_digest not in seen_applied_adj:
                seen_applied_adj.add(adj_digest)
                applied_adjudications.append(adj)

    applicable = [
        entry for entry in entries if entry["obligation_status"] != "not_applicable"
    ]
    admitted_entries = [entry for entry in entries if entry["admitted"]]
    if not applicable:
        status = "unknown"
    elif len(admitted_entries) == len(applicable):
        status = "admitted"
    elif admitted_entries:
        status = "partial"
    elif any(entry["status"] == "rejected" for entry in entries):
        status = "rejected"
    else:
        status = "unknown"

    remaining_work = [
        {
            "scope_id": entry["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "check_name": entry.get("check_name"),
            "reason": (entry["reasons"] or ["obligation_not_admitted"])[0],
            "reasons": list(entry["reasons"]),
        }
        for entry in applicable
        if not entry["admitted"]
    ]
    accepted = {
        f"{entry['scope_id']}/{entry['expected_check_ref']}": _reuse_coverage_entry(
            entry
        )
        for entry in entries
    }
    pre_dispatch_summary = _compute_pre_dispatch_summary(
        entries=entries,
        expected_by_ref=expected_by_ref,
        proofs_by_ref=proofs_by_ref,
        assoc_info=assoc_info,
        ruleset_info=ruleset_info,
        dependency_edges=dependency_edges,
        available_prerequisite_artifacts=available_prerequisite_artifacts,
    )
    summary = {
        "expected": len(entries),
        "admitted": len(admitted_entries),
        "remaining": len(remaining_work),
        "historical_candidates": len(candidates),
        "not_applicable": sum(
            entry["obligation_status"] == "not_applicable" for entry in entries
        ),
        "skippable": len(pre_dispatch_summary["skippable_check_refs"]),
        "execution_required": len(pre_dispatch_summary["execution_required_refs"]),
    }
    return {
        "kind": HISTORICAL_REUSE_KIND,
        "schema_version": HISTORICAL_REUSE_VERSION,
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "receipt_ref": None,
        "expected_status": scope.get("status"),
        "ref": scope.get("ref"),
        "current_authorization": copy.deepcopy(authorization),
        "status": status,
        "entries": entries,
        "accepted_coverage_by_instance": accepted,
        "authenticated_failures_by_instance": authenticated_failures_by_instance,
        "superseded_failures_by_instance": superseded_failures_by_instance,
        "applied_adjudications": sorted(applied_adjudications, key=_digest),
        "adjudicated_at": adjudicated_at_iso,
        "candidate_evaluations_by_instance": candidate_evaluations_by_instance,
        "remaining_work": remaining_work,
        "pre_dispatch_summary": pre_dispatch_summary,
        "summary": summary,
        "evidence_admission": "evaluated",
        "required_gate": "not_evaluated",
        "limitations": [
            "current_receipt_not_required_for_pre_execution_reuse",
            "historical_origin_requires_external_authority_proof",
            "pre_execution_proof_requires_external_authority_proof",
            "current_authorization_requires_external_authority_proof",
            "fixture_authority_verifiers_are_not_production_trust",
            "t1b_local_to_actions_handoff_not_evaluated",
            "required_gate_not_evaluated",
        ],
    }


def _projection_ref(value, code):
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise AdmissionError(code)
    return value


def _projection_optional_ref(value, code):
    return _projection_ref(value, code) if value is not None else None


def _projection_flag(value, code):
    if type(value) is not bool:
        raise AdmissionError(code)
    return value


def _gate_origin(value, code):
    try:
        parsed_origin = authority_records.parse_origin_ref(value, code=code)
    except authority_records.AuthorityError as error:
        raise AdmissionError(error.code) from None
    assert parsed_origin is not None
    origin = {
        **parsed_origin,
        "report_ref": copy.deepcopy(value.get("report_ref")),
        "job_receipt_ref": value.get("job_receipt_ref"),
    }
    # Keep native observation facts for diagnosis. They do not by themselves
    # become a Required Gate failure; selected failures are recorded separately.
    status = value.get("status")
    if status is not None:
        origin["native_status"] = _text(status, code)
    reasons = value.get("reasons")
    if isinstance(reasons, list) and reasons:
        origin["reasons"] = [_text(item, code) for item in reasons]
    elif value.get("reason") is not None:
        origin["reason"] = _text(value.get("reason"), code)
    exit_code = value.get("native_exit_code", value.get("exit_code"))
    if exit_code is not None:
        if type(exit_code) is not int:
            raise AdmissionError(code)
        origin["native_exit_code"] = exit_code
    if value.get("duplicate_observation") is True:
        origin["duplicate_observation"] = True
        if isinstance(value.get("observed_job_receipt_refs"), list):
            origin["observed_job_receipt_refs"] = list(
                value["observed_job_receipt_refs"]
            )
        if isinstance(value.get("observed_job_refs"), list):
            origin["observed_job_refs"] = list(value["observed_job_refs"])
    return origin


def bind_projection_authorization(current_authorization, evaluation):
    """Bind a requested evaluation to the normalized authorization identity.

    The returned ref is the same value stored on an issued Gate Projection.
    Callers compare it with that stored ref instead of trusting a self-hash.
    """
    code = "admission_projection_context_invalid"
    if not isinstance(current_authorization, dict) or not isinstance(evaluation, dict):
        raise AdmissionError(code)
    authorization = {
        "target_ref": _text(current_authorization.get("target_ref"), code),
        "phase": _text(current_authorization.get("phase"), code),
        "action": _text(current_authorization.get("action"), code),
        "candidate_digest": _projection_optional_ref(
            current_authorization.get("candidate_digest"), code
        ),
    }
    refs = evaluation.get("refs")
    candidate = evaluation.get("candidate") or {}
    if (
        authorization["phase"] != evaluation.get("phase")
        or authorization["action"] != evaluation.get("action")
        or not isinstance(refs, list)
        or authorization["target_ref"] not in {item.get("target_ref") for item in refs}
        or (
            authorization["candidate_digest"] is not None
            and authorization["candidate_digest"] not in candidate.values()
        )
    ):
        raise AdmissionError("admission_authorization_mismatch")
    ref = _digest({"authorization": authorization, "evaluation": evaluation})
    return authorization, ref


def _is_exact_version(value, expected):
    return type(value) is int and value == expected


def _merge_adjudications(caller_adjudications, sources):
    if not isinstance(caller_adjudications, (list, tuple)) or any(
        not isinstance(item, dict) for item in caller_adjudications
    ):
        raise AdmissionError("admission_projection_adjudications_invalid")
    merged = []
    seen = set()

    def add_item(item):
        copied = copy.deepcopy(item)
        digest = _digest(copied)
        if digest not in seen:
            seen.add(digest)
            merged.append(copied)

    for item in caller_adjudications:
        add_item(item)
    for source in sources:
        if not isinstance(source, dict):
            continue
        applied = source.get("applied_adjudications")
        if applied is None:
            continue
        if not isinstance(applied, list) or any(
            not isinstance(item, dict) for item in applied
        ):
            raise AdmissionError("admission_projection_adjudications_invalid")
        for item in applied:
            add_item(item)
    return merged


def _gate_source_verification(
    source, authorization, evaluation, verify, *, adjudications=None, assessed_at=None
):
    if not callable(verify):
        raise AdmissionError("admission_source_authority_missing")
    source_ref = _digest(source)
    authorization_ref = _digest(
        {"authorization": authorization, "evaluation": evaluation}
    )
    adjudications_list = list(adjudications or ())
    adjudications_ref = _digest(adjudications_list) if adjudications_list else None
    context = {
        "source_admission": copy.deepcopy(source),
        "source_admission_ref": source_ref,
        "current_authorization": copy.deepcopy(authorization),
        "current_authorization_ref": authorization_ref,
        "current_evaluation": copy.deepcopy(evaluation),
        "scope_id": source["scope_id"],
        "expected_set_ref": source["expected_set_ref"],
    }
    if assessed_at is not None:
        context["assessed_at"] = assessed_at
    if adjudications_list:
        context["adjudications"] = copy.deepcopy(adjudications_list)
        context["adjudications_ref"] = adjudications_ref
    try:
        decision = verify(context)
    except (KeyError, TypeError, ValueError, RuntimeError):
        raise AdmissionError("admission_source_authority_error") from None
    if not isinstance(decision, dict) or (
        decision.get("status") != "verified"
        or decision.get("source_admission_ref") != source_ref
        or decision.get("current_authorization_ref") != authorization_ref
        or (
            adjudications_ref is not None
            and decision.get("adjudications_ref") != adjudications_ref
        )
    ):
        raise AdmissionError("admission_source_authority_unverified")
    code = "admission_source_authority_unverified"
    record = {
        "status": "verified",
        "source_kind": source["kind"],
        "source_admission_ref": source_ref,
        "source_receipt_ref": source.get("receipt_ref"),
        "current_authorization_ref": authorization_ref,
        "universe_ref": evaluation["universe_ref"],
        "scope_id": source["scope_id"],
        "expected_set_ref": source["expected_set_ref"],
        "issuer_ref": copy.deepcopy(_evidence_ref(decision.get("issuer_ref"), code)),
        "verification_ref": copy.deepcopy(
            _evidence_ref(decision.get("verification_ref"), code)
        ),
    }
    if adjudications_ref is not None:
        record["adjudications_ref"] = adjudications_ref
    return record


def project_coverage(
    source,
    *,
    authorization,
    expected=None,
    scope=None,
    checks=None,
    profile_sha256=None,
    receipt=None,
    ref_scope_id=None,
):
    """Project one Actions T1-a or Actions T2 admission into per-instance Gate coverage.

    Shared by :func:`project_t1_t2_gate_admission` (v1) and
    :func:`project_mixed_gate_admission` (v2). Explicitly rejects local T1-b
    handoff envelopes and any unapproved admission kind.
    """
    code = "admission_projection_invalid"
    if not isinstance(source, dict):
        raise AdmissionError(code)
    kind = source.get("kind")
    if kind not in {ADMISSION_KIND, HISTORICAL_REUSE_KIND} or not _is_exact_version(
        source.get("schema_version"), 1
    ):
        raise AdmissionError("admission_projection_kind_invalid")
    if source.get("evidence_admission") != "evaluated" or (
        source.get("required_gate") != "not_evaluated"
    ):
        raise AdmissionError(code)

    if scope is None or checks is None:
        try:
            scope = reconciliation._select_scope(expected, ref_scope_id)
            checks = reconciliation._verify_scope(scope)
        except reconciliation.ReconciliationError as error:
            raise AdmissionError(
                "admission_expected_invalid", native_code=error.code
            ) from None
    scope_id = scope["scope_id"]
    expected_set_ref = scope["expected_set_ref"]
    if profile_sha256 is None:
        profile_sha256 = (scope.get("effective_profile") or {}).get("profile_sha256")
    if (
        source.get("scope_id") != scope_id
        or source.get("expected_set_ref") != expected_set_ref
    ):
        raise AdmissionError("admission_scope_mismatch")

    historical = kind == HISTORICAL_REUSE_KIND
    receipt_entries = {}
    observations_reconciled = None
    if historical:
        declared = source.get("current_authorization")
        if not isinstance(declared, dict) or any(
            declared.get(k) != authorization[k] for k in authorization
        ):
            raise AdmissionError("admission_authorization_mismatch")
        if declared.get("profile_sha256") != profile_sha256:
            raise AdmissionError("admission_authorization_mismatch")
        if source.get("receipt_ref") is not None or receipt is not None:
            raise AdmissionError(
                "admission_receipt_scope_mismatch" if receipt is not None else code
            )
    else:
        _projection_ref(source.get("receipt_ref"), "admission_receipt_scope_mismatch")
        if receipt is not None:
            try:
                reconciliation.validate_receipt(receipt)
            except reconciliation.ReconciliationError as error:
                raise AdmissionError(
                    "admission_receipt_invalid", native_code=error.code
                ) from None
            if (
                source.get("receipt_ref") != receipt.get("receipt_ref")
                or receipt.get("scope_id") != scope_id
                or receipt.get("expected_set_ref") != expected_set_ref
            ):
                raise AdmissionError("admission_receipt_scope_mismatch")
            receipt_entries = {
                row["expected_check_ref"]: row for row in receipt["entries"]
            }
            observations_reconciled = receipt["all_observations_reconciled"]

    source_entries = source.get("entries")
    source_remaining = source.get("remaining_work")
    if not isinstance(source_remaining, list):
        raise AdmissionError("admission_projection_remaining_invalid")
    indexed_remaining = {}
    for item in source_remaining:
        if not isinstance(item, dict):
            raise AdmissionError("admission_projection_remaining_invalid")
        ref = item.get("expected_check_ref")
        if (
            item.get("scope_id") != scope_id
            or not isinstance(ref, str)
            or ref in indexed_remaining
        ):
            raise AdmissionError("admission_projection_remaining_invalid")
        indexed_remaining[ref] = item
    if not isinstance(source_entries, list):
        raise AdmissionError(code)
    check_by_ref = {check["expected_check_ref"]: check for check in checks}
    indexed = {}
    for entry in source_entries:
        if not isinstance(entry, dict):
            raise AdmissionError(code)
        ref = entry.get("expected_check_ref")
        if (
            ref not in check_by_ref
            or ref in indexed
            or entry.get("scope_id") != scope_id
        ):
            raise AdmissionError("admission_projection_entry_mismatch")
        indexed[ref] = entry
    if set(indexed) != set(check_by_ref):
        raise AdmissionError("admission_projection_entry_mismatch")

    raw_coverage = source.get("accepted_coverage_by_instance")
    if not isinstance(raw_coverage, dict) or set(raw_coverage) != {
        f"{scope_id}/{ref}" for ref in check_by_ref
    }:
        raise AdmissionError("admission_projection_coverage_mismatch")

    raw_hist_failures = source.get("authenticated_failures_by_instance")
    if raw_hist_failures is not None and not isinstance(raw_hist_failures, dict):
        raise AdmissionError("admission_projection_result_invalid")

    coverage = {}
    failures = {}
    remaining = []
    remaining_by_ref = {}
    for ref, check in check_by_ref.items():
        entry = indexed[ref]
        key = f"{scope_id}/{ref}"
        record = raw_coverage[key]
        if not isinstance(record, dict) or (
            record.get("admission_status") != entry.get("status")
        ):
            raise AdmissionError("admission_projection_coverage_mismatch")
        entry_status = entry.get("status")
        entry_obligation = entry.get("obligation_status")
        if (
            type(entry_status) is not str
            or entry_status not in ENTRY_STATUSES
            or type(entry_obligation) is not str
            or entry_obligation not in OBLIGATION_STATUSES
        ):
            raise AdmissionError("admission_projection_coverage_mismatch")
        admitted = entry.get("admitted") is True
        if admitted != (entry.get("status") == "admitted"):
            raise AdmissionError("admission_projection_coverage_mismatch")
        if admitted and (
            entry.get("origin_status") != "verified"
            or entry.get("obligation_status") != "satisfied"
        ):
            raise AdmissionError("admission_projection_coverage_mismatch")
        ids = entry.get("result_ids")
        if (
            not isinstance(ids, list)
            or any(not isinstance(value, str) for value in ids)
            or len(ids) != len(set(ids))
        ):
            raise AdmissionError("admission_projection_result_invalid")
        if record.get("result_ids") != ids:
            raise AdmissionError("admission_projection_coverage_mismatch")
        if admitted and ref in indexed_remaining:
            raise AdmissionError("admission_admitted_but_remaining")
        applicable_to = {
            **authorization,
            "rule_ref": copy.deepcopy(check.get("rule_ref")),
            "profile_sha256": profile_sha256,
        }
        witness = None
        trace = None
        basis = None
        witness_ids = []
        witness_origins = {}
        nonselected_origins = {}
        if historical:
            origins = entry.get("result_origins")
            if not isinstance(origins, list):
                raise AdmissionError("admission_projection_origin_invalid")
            by_id = {}
            for origin in origins:
                if not isinstance(origin, dict):
                    raise AdmissionError("admission_projection_origin_invalid")
                result_id = _projection_ref(
                    origin.get("result_id"),
                    "admission_projection_origin_invalid",
                )
                if result_id in by_id:
                    raise AdmissionError("admission_projection_origin_invalid")
                by_id[result_id] = origin
            basis = entry.get("equivalence_basis")
            if admitted and (
                not ids
                or set(ids) != set(by_id)
                or not isinstance(basis, dict)
                or basis.get("verified") is not True
                or basis.get("check_satisfaction_status") != "satisfied"
            ):
                raise AdmissionError("admission_equivalence_missing")
            if admitted:
                witness_ids = basis.get("selected_result_ids")
                if (
                    not isinstance(witness_ids, list)
                    or not witness_ids
                    or any(
                        not isinstance(item, str) or item not in by_id
                        for item in witness_ids
                    )
                    or len(witness_ids) != len(set(witness_ids))
                ):
                    raise AdmissionError(
                        "admission_projection_selected_results_invalid"
                    )
                witness_origins = {
                    item: _gate_origin(
                        by_id[item], "admission_projection_origin_invalid"
                    )
                    for item in witness_ids
                }
            nonselected_origins = {
                item: _gate_origin(origin, "admission_projection_origin_invalid")
                for item, origin in by_id.items()
                if item not in witness_origins
            }
            if raw_hist_failures and key in raw_hist_failures:
                hist_fail_items = raw_hist_failures[key]
                if not isinstance(hist_fail_items, list):
                    raise AdmissionError("admission_projection_result_invalid")
                for fail_item in hist_fail_items:
                    if not isinstance(fail_item, dict):
                        raise AdmissionError("admission_projection_result_invalid")
                    fail_rid = _projection_ref(
                        fail_item.get("result_id"),
                        "admission_projection_result_invalid",
                    )
                    fail_origin = fail_item.get("origin_trace")
                    if not isinstance(fail_origin, dict):
                        raise AdmissionError("admission_projection_origin_invalid")
                    failures.setdefault(key, []).append(
                        {
                            "result_id": fail_rid,
                            "failure_kind": _text(
                                fail_item.get("failure_kind", "native_failure"),
                                "admission_projection_result_invalid",
                            ),
                            "native_status": _text(
                                fail_item.get("native_status", "failed"),
                                "admission_projection_result_invalid",
                            ),
                            "origin_trace": _gate_origin(
                                fail_origin, "admission_projection_origin_invalid"
                            ),
                            "applicable_to": copy.deepcopy(applicable_to),
                            "issued_at": fail_item.get("issued_at"),
                            "reason": _text(
                                fail_item.get(
                                    "reason",
                                    "verified_native_fail_not_reusable_as_coverage",
                                ),
                                "admission_projection_result_invalid",
                            ),
                        }
                    )
        else:
            facts = entry.get("facts")
            if not isinstance(facts, list):
                raise AdmissionError("admission_projection_result_invalid")
            selected = {}
            parsed_facts = []
            for fact in facts:
                if not isinstance(fact, dict):
                    raise AdmissionError("admission_projection_result_invalid")
                result_id = _projection_ref(
                    fact.get("result_id"), "admission_projection_result_invalid"
                )
                parsed_facts.append((result_id, fact))
                if fact.get("selected") is True:
                    if result_id in selected:
                        raise AdmissionError("admission_projection_result_invalid")
                    selected[result_id] = fact
            for result_id, fact in parsed_facts:
                if (
                    fact.get("selected") is not True
                    and fact.get("integrity_status") == "verified"
                    and fact.get("issuer_status") == "verified"
                ):
                    nonselected_origins[result_id] = _gate_origin(
                        fact, "admission_projection_origin_invalid"
                    )
                if (
                    fact.get("status") == "failed"
                    and fact.get("integrity_status") == "verified"
                    and fact.get("issuer_status") == "verified"
                ):
                    shared_scope = fact.get("selected") is not True and any(
                        _same_observed_scope(sel, fact) for sel in selected.values()
                    )
                    cross_attempt = fact.get("selected") is not True and any(
                        (sel.get("run_ref"), sel.get("attempt_ref"))
                        != (fact.get("run_ref"), fact.get("attempt_ref"))
                        for sel in selected.values()
                    )
                    if (
                        fact.get("selected") is True
                        or not admitted
                        or shared_scope
                        or cross_attempt
                    ):
                        failures.setdefault(key, []).append(
                            {
                                "result_id": result_id,
                                "failure_kind": "native_failure",
                                "native_status": "failed",
                                "origin_trace": _gate_origin(
                                    fact, "admission_projection_origin_invalid"
                                ),
                                "applicable_to": copy.deepcopy(applicable_to),
                                "issued_at": None,
                                "reason": (
                                    "shared_report_authenticated_failure"
                                    if shared_scope
                                    else "authenticated_native_failure"
                                ),
                            }
                        )
            if admitted:
                if (
                    not ids
                    or set(ids) != set(selected)
                    or entry.get("integrity_status") != "verified"
                    or entry.get("resolution_status") != "verified"
                    or any(
                        fact.get("status") != "passed"
                        or fact.get("integrity_status") != "verified"
                        or fact.get("issuer_status") != "verified"
                        or fact.get("implementation_status") != "approved"
                        for fact in selected.values()
                    )
                ):
                    raise AdmissionError("admission_projection_result_invalid")
                witness_ids = ids
                witness_origins = {
                    item: _gate_origin(fact, "admission_projection_origin_invalid")
                    for item, fact in selected.items()
                }

        reasons = entry.get("reasons") or []
        if not isinstance(reasons, list) or any(
            not isinstance(reason, str) for reason in reasons
        ):
            raise AdmissionError(code)
        if witness_ids:
            witness = min(witness_ids)
            trace = witness_origins[witness]
        result = {
            "scope_id": scope_id,
            "expected_check_ref": ref,
            "check_name": check.get("name"),
            "admission_status": entry["status"]
            if entry["status"] in {"admitted", "rejected"}
            else "unverified",
            "source_kind": "historical_reuse"
            if historical and admitted
            else "current_run"
            if admitted
            else None,
            "witness_result_id": witness,
            "witness_result_ids": list(witness_ids),
            "witness_origins": witness_origins,
            "nonselected_origins": nonselected_origins,
            "source_disposition": {
                "status": entry["status"],
                "obligation_status": entry["obligation_status"],
                "native_outcome": entry.get("native_outcome"),
                "reasons": list(reasons),
            },
            "raw_result_verified": admitted,
            "issuer_verified": admitted,
            "origin_trace": trace,
            "applicable_to": applicable_to,
            "receipt_binding_status": receipt_entries.get(ref, {}).get(
                "binding_status"
            ),
            "equivalence_basis": copy.deepcopy(basis) if admitted else None,
            "reason": reasons[0] if reasons else None,
        }
        coverage[key] = result
        if not admitted and entry.get("obligation_status") != "not_applicable":
            native_remaining = indexed_remaining.get(ref) or {}
            native_reason = native_remaining.get("reason")
            if native_reason is not None and not isinstance(native_reason, str):
                raise AdmissionError("admission_projection_remaining_invalid")
            rem_item = {
                "scope_id": scope_id,
                "expected_check_ref": ref,
                "reason": (
                    native_reason
                    or (reasons[0] if reasons else "coverage_not_admitted")
                ),
            }
            remaining.append(rem_item)
            remaining_by_ref[ref] = rem_item
    if set(indexed_remaining) - set(check_by_ref):
        raise AdmissionError("admission_projection_remaining_invalid")

    return {
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "source_kind": kind,
        "historical": historical,
        "source_receipt_ref": source.get("receipt_ref"),
        "observations_reconciled": observations_reconciled,
        "coverage": coverage,
        "failures": failures,
        "remaining": remaining,
        "remaining_by_ref": remaining_by_ref,
        "contract_sample": _projection_flag(
            source.get("contract_sample", False),
            "admission_projection_sample_invalid",
        ),
    }


def project_t1_t2_gate_admission(
    source,
    *,
    expected,
    evaluation,
    current_authorization,
    source_authority,
    receipt=None,
    adjudications=(),
    assessed_at=None,
    contract_sample=False,
    ref_scope_id=None,
):
    """Issue the v1 #63 Gate Projection using an independent source and evaluation verifier."""
    code = "admission_projection_invalid"
    if not isinstance(source, dict):
        raise AdmissionError(code)
    kind = source.get("kind")
    if kind not in {
        ADMISSION_KIND,
        HISTORICAL_REUSE_KIND,
    } or not _is_exact_version(source.get("schema_version"), 1):
        raise AdmissionError("admission_projection_kind_invalid")
    if source.get("evidence_admission") != "evaluated" or (
        source.get("required_gate") != "not_evaluated"
    ):
        raise AdmissionError(code)

    try:
        scope = reconciliation._select_scope(expected, ref_scope_id)
        checks = reconciliation._verify_scope(scope)
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_expected_invalid", native_code=error.code
        ) from None
    scope_id = scope["scope_id"]
    expected_set_ref = scope["expected_set_ref"]
    if (
        source.get("scope_id") != scope_id
        or source.get("expected_set_ref") != expected_set_ref
    ):
        raise AdmissionError("admission_scope_mismatch")

    authorization, _authorization_ref = bind_projection_authorization(
        current_authorization, evaluation
    )
    profile_sha256 = (scope.get("effective_profile") or {}).get("profile_sha256")
    historical = kind == HISTORICAL_REUSE_KIND
    if historical:
        declared = source.get("current_authorization")
        if not isinstance(declared, dict) or any(
            declared.get(k) != authorization[k] for k in authorization
        ):
            raise AdmissionError("admission_authorization_mismatch")
        if declared.get("profile_sha256") != profile_sha256:
            raise AdmissionError("admission_authorization_mismatch")
        if source.get("receipt_ref") is not None:
            raise AdmissionError(code)
    else:
        _projection_ref(source.get("receipt_ref"), "admission_receipt_scope_mismatch")
        if receipt is not None:
            try:
                reconciliation.validate_receipt(receipt)
            except reconciliation.ReconciliationError as error:
                raise AdmissionError(
                    "admission_receipt_invalid", native_code=error.code
                ) from None
            if (
                source.get("receipt_ref") != receipt.get("receipt_ref")
                or receipt.get("scope_id") != scope_id
                or receipt.get("expected_set_ref") != expected_set_ref
            ):
                raise AdmissionError("admission_receipt_scope_mismatch")

    normalized_adjudications = _merge_adjudications(adjudications, (source,))

    verification = _gate_source_verification(
        source,
        authorization,
        evaluation,
        source_authority,
        adjudications=normalized_adjudications,
        assessed_at=assessed_at,
    )
    projected = project_coverage(
        source,
        authorization=authorization,
        scope=scope,
        checks=checks,
        profile_sha256=profile_sha256,
        receipt=None if historical else receipt,
    )
    projection = {
        "kind": ADMISSION_KIND,
        "schema_version": ADMISSION_VERSION,
        "phase": GATE_PROJECTION_PHASE,
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "source_verification": verification,
        "expected_completeness": scope.get("consumer_completeness"),
        "contract_sample": (
            _projection_flag(contract_sample, "admission_projection_sample_invalid")
            or projected["contract_sample"]
        ),
        "all_observations_reconciled": projected["observations_reconciled"],
        "accepted_coverage_by_instance": projected["coverage"],
        "authenticated_failures_by_instance": projected["failures"],
        "adjudications": normalized_adjudications,
        "remaining_work": projected["remaining"],
        "required_gate_ready": False,
        "required_gate_block_reason": "required_assessment_not_evaluated",
    }
    projection["admission_ref"] = _digest(projection)
    return projection


def _merge_origin_maps(*maps, exclude_keys=()):
    merged = {}
    excluded = set(exclude_keys)
    for mapping in maps:
        if not isinstance(mapping, dict):
            continue
        for rid, origin in sorted(mapping.items()):
            if rid in excluded:
                continue
            merged.setdefault(rid, copy.deepcopy(origin))
    return merged


def _non_admitted_rank(item):
    is_t1 = item["source_kind"] == ADMISSION_KIND
    cov = item["cov"]
    status = cov["admission_status"]
    disp = cov.get("source_disposition") or {}
    native_failed = disp.get("native_outcome") == "failed" or bool(item["failures"])
    if is_t1 and status == "rejected":
        tier = 0
    elif is_t1 and native_failed:
        tier = 1
    elif is_t1 and disp.get("obligation_status") != "not_applicable":
        tier = 2
    elif not is_t1 and status == "rejected":
        tier = 3
    elif not is_t1 and native_failed:
        tier = 4
    elif not is_t1 and disp.get("obligation_status") != "not_applicable":
        tier = 5
    else:
        tier = 6
    return (tier, item["source_admission_ref"])


def project_mixed_gate_admission(
    sources,
    *,
    expected,
    evaluation,
    current_authorization,
    source_authority,
    receipts=(),
    adjudications=(),
    assessed_at=None,
    contract_sample=False,
    ref_scope_id=None,
):
    """Issue a Mixed Gate v2 Projection combining Actions T1-a and Actions T2 sources.

    Enforces IP08.R4 and the Actions-only boundary:

    - Accepts only Actions current T1-a (``ADMISSION_KIND``) and Actions
      historical T2 (``HISTORICAL_REUSE_KIND``) sources; rejects Local → Actions
      T1-b handoff envelopes and unknown kinds.
    - Independently verifies every distinct source via ``source_authority``
      (never collapsing multiple sources into one scalar ``source_kind`` or
      ``receipt_ref``).
    - Deduplicates byte-identical source references without double-counting and
      rejects same-source contradictions.
    - Preserves per-source ``source_admission_ref`` and ``source_receipt_ref``
      on every coverage entry without fabricating a current Receipt on all-T2
      runs.
    - Never stitches two non-admitted half-witnesses into admitted coverage, and
      never lets a historical T2 PASS mask a current T1-a failure or rejection.
    """
    code = "admission_projection_invalid"
    if not isinstance(sources, (list, tuple)):
        raise AdmissionError(code)
    if not sources:
        raise AdmissionError("admission_projection_sources_empty")

    try:
        scope = reconciliation._select_scope(expected, ref_scope_id)
        checks = reconciliation._verify_scope(scope)
    except reconciliation.ReconciliationError as error:
        raise AdmissionError(
            "admission_expected_invalid", native_code=error.code
        ) from None
    scope_id = scope["scope_id"]
    expected_set_ref = scope["expected_set_ref"]
    profile_sha256 = (scope.get("effective_profile") or {}).get("profile_sha256")
    authorization, _authorization_ref = bind_projection_authorization(
        current_authorization, evaluation
    )

    if not isinstance(adjudications, (list, tuple)) or any(
        not isinstance(item, dict) for item in adjudications
    ):
        raise AdmissionError("admission_projection_adjudications_invalid")

    raw_receipts = () if receipts is None else receipts
    if not isinstance(raw_receipts, (list, tuple)):
        raise AdmissionError("admission_receipt_invalid")
    receipts_by_ref = {}
    receipt_digests_by_ref = {}
    for item in raw_receipts:
        if not isinstance(item, dict):
            raise AdmissionError("admission_receipt_invalid")
        try:
            reconciliation.validate_receipt(item)
        except reconciliation.ReconciliationError as error:
            raise AdmissionError(
                "admission_receipt_invalid", native_code=error.code
            ) from None
        if (
            item.get("scope_id") != scope_id
            or item.get("expected_set_ref") != expected_set_ref
        ):
            raise AdmissionError("admission_receipt_scope_mismatch")
        rref = item["receipt_ref"]
        rdigest = _digest(item)
        if rref in receipt_digests_by_ref:
            if receipt_digests_by_ref[rref] != rdigest:
                raise AdmissionError("admission_receipt_conflict")
            continue
        receipt_digests_by_ref[rref] = rdigest
        receipts_by_ref[rref] = item

    # Validate source kinds, deduplicate identical source refs, and reject
    # contradictory versions of the same underlying source.
    distinct_sources = []
    seen_source_refs = set()
    t1_source_by_receipt_ref = {}
    hist_signature_by_origin = {}
    for source in sources:
        if not isinstance(source, dict):
            raise AdmissionError(code)
        kind = source.get("kind")
        if kind not in {ADMISSION_KIND, HISTORICAL_REUSE_KIND} or not _is_exact_version(
            source.get("schema_version"), 1
        ):
            raise AdmissionError("admission_projection_kind_invalid")
        if source.get("evidence_admission") != "evaluated" or (
            source.get("required_gate") != "not_evaluated"
        ):
            raise AdmissionError(code)
        if (
            source.get("scope_id") != scope_id
            or source.get("expected_set_ref") != expected_set_ref
        ):
            raise AdmissionError("admission_scope_mismatch")
        source_ref = _digest(source)
        if source_ref in seen_source_refs:
            continue
        seen_source_refs.add(source_ref)
        if kind == ADMISSION_KIND:
            src_rref = _projection_ref(
                source.get("receipt_ref"), "admission_receipt_scope_mismatch"
            )
            if src_rref in t1_source_by_receipt_ref:
                raise AdmissionError("admission_source_conflict")
            t1_source_by_receipt_ref[src_rref] = source_ref
        else:
            if source.get("receipt_ref") is not None:
                raise AdmissionError(code)
            raw_entries = source.get("entries")
            if isinstance(raw_entries, list):
                for entry in raw_entries:
                    if not isinstance(entry, dict):
                        continue
                    h_scope = entry.get("historical_scope_id")
                    h_ref = entry.get("historical_expected_check_ref")
                    exp_ref = entry.get("expected_check_ref")
                    if (
                        h_scope is not None
                        and h_ref is not None
                        and exp_ref is not None
                    ):
                        origin_key = (exp_ref, h_scope, h_ref)
                        sig = (
                            entry.get("status"),
                            entry.get("admitted"),
                            tuple(sorted(entry.get("result_ids") or ())),
                        )
                        prev = hist_signature_by_origin.get(origin_key)
                        if prev is not None and prev != sig:
                            raise AdmissionError("admission_source_conflict")
                        hist_signature_by_origin[origin_key] = sig
        distinct_sources.append((source_ref, source))

    # Every supplied receipt must bind an actual T1-a source; all-T2 rejects any receipt.
    for rref in receipts_by_ref:
        if rref not in t1_source_by_receipt_ref:
            raise AdmissionError("admission_receipt_mismatch")

    distinct_sources.sort(key=lambda item: (item[1]["kind"], item[0]))
    normalized_adjudications = _merge_adjudications(
        adjudications, [source for _ref, source in distinct_sources]
    )

    source_verifications = []
    projected_sources = []
    sample_flag = _projection_flag(
        contract_sample, "admission_projection_sample_invalid"
    )
    for source_ref, source in distinct_sources:
        kind = source["kind"]
        matched_receipt = (
            receipts_by_ref.get(source.get("receipt_ref"))
            if kind == ADMISSION_KIND
            else None
        )
        verification = _gate_source_verification(
            source,
            authorization,
            evaluation,
            source_authority,
            adjudications=normalized_adjudications,
            assessed_at=assessed_at,
        )
        projected = project_coverage(
            source,
            authorization=authorization,
            scope=scope,
            checks=checks,
            profile_sha256=profile_sha256,
            receipt=matched_receipt,
        )
        sample_flag = sample_flag or projected["contract_sample"]
        source_verifications.append(verification)
        projected_sources.append(
            {
                "source_admission_ref": source_ref,
                "source_kind": kind,
                "source_receipt_ref": source.get("receipt_ref"),
                "projected": projected,
            }
        )

    t1_sources = [
        item for item in projected_sources if item["source_kind"] == ADMISSION_KIND
    ]
    if not t1_sources:
        combined_reconciled = None
    else:
        t1_obs_values = [
            item["projected"]["observations_reconciled"] for item in t1_sources
        ]
        if any(val is None for val in t1_obs_values):
            combined_reconciled = None
        else:
            combined_reconciled = all(val is True for val in t1_obs_values)

    check_by_ref = {check["expected_check_ref"]: check for check in checks}
    combined_coverage = {}
    combined_failures = {}
    combined_remaining = []

    for ref in check_by_ref:
        key = f"{scope_id}/{ref}"
        per_source = [
            {
                "source_admission_ref": item["source_admission_ref"],
                "source_kind": item["source_kind"],
                "source_receipt_ref": item["source_receipt_ref"],
                "cov": item["projected"]["coverage"][key],
                "failures": item["projected"]["failures"].get(key) or [],
                "remaining": item["projected"]["remaining_by_ref"].get(ref),
            }
            for item in projected_sources
        ]
        contributing_refs = [item["source_admission_ref"] for item in per_source]

        # Collect deduplicated authenticated failures from ALL sources.
        seen_fail_digests = set()
        merged_failures = []
        for item in per_source:
            for fail in item["failures"]:
                fdigest = _digest(fail)
                if fdigest not in seen_fail_digests:
                    seen_fail_digests.add(fdigest)
                    merged_failures.append(copy.deepcopy(fail))

        t1_items = [
            item for item in per_source if item["source_kind"] == ADMISSION_KIND
        ]
        t2_items = [
            item for item in per_source if item["source_kind"] == HISTORICAL_REUSE_KIND
        ]
        t1_admitted = [
            item for item in t1_items if item["cov"]["admission_status"] == "admitted"
        ]
        t2_admitted = [
            item for item in t2_items if item["cov"]["admission_status"] == "admitted"
        ]
        t1_blocking = [
            item
            for item in t1_items
            if item["cov"]["admission_status"] == "rejected"
            or (item["cov"].get("source_disposition") or {}).get("native_outcome")
            == "failed"
            or bool(item["failures"])
        ]

        selected_cov = None
        selected_source_ref = None
        selected_receipt_ref = None
        add_remaining_reason = None

        if t1_admitted:
            t1_signatures = {
                (
                    item["source_receipt_ref"],
                    tuple(sorted(item["cov"]["witness_result_ids"])),
                )
                for item in t1_admitted
            }
            if len(t1_signatures) > 1 or t1_blocking:
                # Conflicting current T1-a claims: never pick an arbitrary winner.
                base_cov = copy.deepcopy(t1_admitted[0]["cov"])
                all_origins = _merge_origin_maps(
                    *(item["cov"]["witness_origins"] for item in per_source),
                    *(item["cov"]["nonselected_origins"] for item in per_source),
                )
                for item in t1_admitted:
                    for rid, origin in sorted(item["cov"]["witness_origins"].items()):
                        conflict_fail = {
                            "result_id": rid,
                            "failure_kind": "conflict",
                            "native_status": "passed",
                            "origin_trace": copy.deepcopy(origin),
                            "applicable_to": copy.deepcopy(base_cov["applicable_to"]),
                            "issued_at": None,
                            "reason": "mixed_gate_current_source_conflict",
                        }
                        cdigest = _digest(conflict_fail)
                        if cdigest not in seen_fail_digests:
                            seen_fail_digests.add(cdigest)
                            merged_failures.append(conflict_fail)
                selected_cov = {
                    **base_cov,
                    "admission_status": "rejected",
                    "source_kind": None,
                    "witness_result_id": None,
                    "witness_result_ids": [],
                    "witness_origins": {},
                    "nonselected_origins": all_origins,
                    "source_disposition": {
                        "status": "rejected",
                        "obligation_status": "unsatisfied",
                        "native_outcome": None,
                        "reasons": ["mixed_gate_current_source_conflict"],
                    },
                    "raw_result_verified": False,
                    "issuer_verified": False,
                    "origin_trace": None,
                    "receipt_binding_status": None,
                    "equivalence_basis": None,
                    "reason": "mixed_gate_current_source_conflict",
                }
                add_remaining_reason = "mixed_gate_current_source_conflict"
            else:
                winner = min(t1_admitted, key=lambda item: item["source_admission_ref"])
                selected_cov = copy.deepcopy(winner["cov"])
                selected_source_ref = winner["source_admission_ref"]
                selected_receipt_ref = winner["source_receipt_ref"]
                selected_cov["nonselected_origins"] = _merge_origin_maps(
                    *(item["cov"]["nonselected_origins"] for item in per_source),
                    *(
                        item["cov"]["witness_origins"]
                        for item in per_source
                        if item["source_admission_ref"] != selected_source_ref
                    ),
                    exclude_keys=selected_cov["witness_origins"].keys(),
                )
        elif t1_blocking:
            # Current T1-a explicitly failed or rejected: historical T2 must not mask it.
            winner = min(t1_blocking, key=_non_admitted_rank)
            selected_cov = copy.deepcopy(winner["cov"])
            selected_source_ref = winner["source_admission_ref"]
            selected_receipt_ref = winner["source_receipt_ref"]
            selected_cov["nonselected_origins"] = _merge_origin_maps(
                *(item["cov"]["nonselected_origins"] for item in per_source),
                *(item["cov"]["witness_origins"] for item in t2_items),
                exclude_keys=selected_cov["witness_origins"].keys(),
            )
            add_remaining_reason = (
                (winner["remaining"] or {}).get("reason")
                or selected_cov.get("reason")
                or "coverage_not_admitted"
            )
        elif t2_admitted:
            winner = min(
                t2_admitted,
                key=lambda item: (
                    item["cov"]["witness_result_id"] or "",
                    tuple(sorted(item["cov"]["witness_result_ids"])),
                    item["source_admission_ref"],
                ),
            )
            selected_cov = copy.deepcopy(winner["cov"])
            selected_source_ref = winner["source_admission_ref"]
            selected_receipt_ref = None
            selected_cov["receipt_binding_status"] = None
            selected_cov["nonselected_origins"] = _merge_origin_maps(
                *(item["cov"]["nonselected_origins"] for item in per_source),
                *(
                    item["cov"]["witness_origins"]
                    for item in per_source
                    if item["source_admission_ref"] != selected_source_ref
                ),
                exclude_keys=selected_cov["witness_origins"].keys(),
            )
        else:
            winner = min(per_source, key=_non_admitted_rank)
            selected_cov = copy.deepcopy(winner["cov"])
            selected_source_ref = winner["source_admission_ref"]
            selected_receipt_ref = winner["source_receipt_ref"]
            selected_cov["nonselected_origins"] = _merge_origin_maps(
                *(item["cov"]["nonselected_origins"] for item in per_source),
                exclude_keys=selected_cov["witness_origins"].keys(),
            )
            all_not_applicable = all(
                (item["cov"].get("source_disposition") or {}).get("obligation_status")
                == "not_applicable"
                for item in per_source
            )
            if not all_not_applicable:
                add_remaining_reason = (
                    (winner["remaining"] or {}).get("reason")
                    or selected_cov.get("reason")
                    or "coverage_not_admitted"
                )

        selected_cov["source_admission_ref"] = selected_source_ref
        selected_cov["source_receipt_ref"] = selected_receipt_ref
        selected_cov["contributing_source_refs"] = contributing_refs
        combined_coverage[key] = selected_cov

        if merged_failures:
            merged_failures.sort(
                key=lambda item: (
                    item.get("result_id") or "",
                    item.get("failure_kind") or "",
                    item.get("reason") or "",
                    _digest(item),
                )
            )
            combined_failures[key] = merged_failures

        if add_remaining_reason is not None:
            combined_remaining.append(
                {
                    "scope_id": scope_id,
                    "expected_check_ref": ref,
                    "reason": add_remaining_reason,
                }
            )

    projection = {
        "kind": ADMISSION_KIND,
        "schema_version": MIXED_GATE_PROJECTION_VERSION,
        "phase": GATE_PROJECTION_PHASE,
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "source_verifications": source_verifications,
        "expected_completeness": scope.get("consumer_completeness"),
        "contract_sample": sample_flag,
        "all_observations_reconciled": combined_reconciled,
        "accepted_coverage_by_instance": combined_coverage,
        "authenticated_failures_by_instance": combined_failures,
        "adjudications": normalized_adjudications,
        "remaining_work": combined_remaining,
        "required_gate_ready": False,
        "required_gate_block_reason": "required_assessment_not_evaluated",
    }
    projection["admission_ref"] = _digest(projection)
    return projection
