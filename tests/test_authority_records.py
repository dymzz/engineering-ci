"""Authority records, implementation approval index, and verdict matrix (V3 / F04 / F05)."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engineering_ci import (
    admission,
    expected_checks,
    local_actions_handoff,
    required_assessment,
    required_assessment_publish,
    selection,
)
from engineering_ci.authority import records as authority_records

_DIGEST = "a" * 64
_DIGEST_B = "b" * 64
_SHA1 = "c" * 40
_EVIDENCE_REF = {"name": "gov-issuer", "version": "1", "sha256": _DIGEST}


def _impl_record(
    *,
    check_id: str = "eci/hygiene/whitespace",
    definition_version: object = 1,
    implementation_id: str = "engineering-ci/host/hygiene",
    implementation_version: object = "1",
    implementation_sha256: str = _DIGEST,
    **extra: object,
) -> dict[str, object]:
    return {
        "check_id": check_id,
        "definition_version": definition_version,
        "implementation_id": implementation_id,
        "implementation_version": implementation_version,
        "implementation_sha256": implementation_sha256,
        **extra,
    }


@pytest.mark.parametrize("bad_version", [True, False, 1.0, 2.5, "", None])
def test_implementation_key_and_admission_reject_bool_and_float_versions(bad_version):
    with pytest.raises(authority_records.AuthorityError):
        authority_records.parse_implementation_key(
            _impl_record(implementation_version=bad_version)
        )
    with pytest.raises(
        admission._EvidenceFailure, match="verification_implementation_invalid"
    ):
        admission._implementation(
            {
                "verification_implementation": {
                    "implementation_id": "engineering-ci/host/tests",
                    "implementation_version": bad_version,
                    "implementation_sha256": _DIGEST,
                }
            }
        )
    with pytest.raises(
        admission.AdmissionError, match="historical_implementation_invalid"
    ):
        admission._verification_implementation(
            {
                "implementation_id": "engineering-ci/host/tests",
                "implementation_version": bad_version,
                "implementation_sha256": _DIGEST,
            }
        )


@pytest.mark.parametrize("bad_def_version", [True, False, 1.0, 0, -1, "1"])
def test_definition_version_rejects_non_positive_or_non_int(bad_def_version):
    with pytest.raises(authority_records.AuthorityError):
        authority_records.parse_implementation_key(
            _impl_record(definition_version=bad_def_version)
        )


def test_approved_implementation_index_keeps_str_vs_int_distinct_and_flags_conflicts():
    int_record = _impl_record(implementation_version=1)
    str_record = _impl_record(implementation_version="1")
    index = authority_records.index_approved_implementations(
        [int_record, str_record, dict(int_record)]
    )
    assert (
        index.match(authority_records.parse_implementation_key(int_record)).status
        == "approved"
    )
    assert (
        index.match(authority_records.parse_implementation_key(str_record)).status
        == "approved"
    )
    assert (
        index.match(
            authority_records.parse_implementation_key(
                _impl_record(implementation_version=2)
            )
        ).status
        == "absent"
    )

    # Non-identical metadata for the same ImplementationKey must surface as a conflict,
    # never silently pick the first item.
    conflicting_a = _impl_record(scope="pr", status="active")
    conflicting_b = _impl_record(scope="release", status="revoked")
    conflict_index = authority_records.index_approved_implementations(
        [conflicting_a, conflicting_b], allow_extra=True
    )
    key = authority_records.parse_implementation_key(conflicting_a, allow_extra=True)
    result = conflict_index.match(key)
    assert result.status == "conflict"
    assert len(result.records) == 2
    assert (
        admission._approved_implementation(
            {"approved_implementations": [conflicting_a, conflicting_b]},
            {"check_id": conflicting_a["check_id"], "definition_version": 1},
            {
                "implementation_id": conflicting_a["implementation_id"],
                "implementation_version": conflicting_a["implementation_version"],
                "implementation_sha256": conflicting_a["implementation_sha256"],
            },
        )
        is None
    )


@settings(max_examples=100, database=None)
@given(
    version=st.integers(min_value=-5, max_value=50) | st.text(min_size=1, max_size=20),
)
def test_approved_index_roundtrips_valid_str_and_int_versions(version):
    record = _impl_record(implementation_version=version)
    index = authority_records.index_approved_implementations([record])
    key = authority_records.parse_implementation_key(record)
    match = index.match(key)
    assert match.status == "approved"
    assert match.matched_record == record
    assert type(match.matched_record["implementation_version"]) is type(version)


def test_f05_multi_phase_effective_profile_approvals_share_legacy_digest():
    """F05: Distinct phases sharing the same legacy approval_digest stay distinct."""
    base_kwargs = {
        "profile_ref": {"name": "repo-default", "version": "1.0.0"},
        "profile_revision": "rev-1",
        "approval_source": "org-governance",
        "effective_at": "2026-01-01T00:00:00Z",
        "evaluated_at": "2026-01-02T00:00:00Z",
        "context": "pull_request",
        "action": "check",
        "target": "pr_head",
        "required_obligations": [],
        "authority_verified": True,
    }
    exec_profile = expected_checks.build_effective_profile(
        **base_kwargs, phase="execution"
    )
    post_profile = expected_checks.build_effective_profile(
        **base_kwargs, phase="post_completion"
    )
    legacy_digest = exec_profile["approval_binding"]["approval_digest"]
    # Legacy digest bytes are preserved unchanged (omits phase).
    assert post_profile["approval_binding"]["approval_digest"] == legacy_digest

    approval_exec = {
        "profile_ref": {"name": "repo-default", "version": "1.0.0"},
        "profile_revision": "rev-1",
        "approval_source": "org-governance",
        "approval_digest": legacy_digest,
        "phase": "execution",
    }
    approval_post = {**approval_exec, "phase": "post_completion"}
    approval_unscoped = {
        key: value for key, value in approval_exec.items() if key != "phase"
    }

    # Distinct phases with same legacy digest are accepted by selection policy parser.
    parsed = selection._parse_effective_profile_approvals(
        [approval_exec, approval_post]
    )
    assert len(parsed) == 2

    # Exact duplicate (approval_digest, phase) is still rejected.
    with pytest.raises(
        selection.SelectionError, match="effective_profile_policy_duplicate_approval"
    ):
        selection._parse_effective_profile_approvals(
            [approval_exec, dict(approval_exec)]
        )

    # Phase-aware resolution proves each phase independently.
    assert (
        expected_checks._verify_profile_authority(exec_profile, config_policy=parsed)
        is True
    )
    assert (
        expected_checks._verify_profile_authority(post_profile, config_policy=parsed)
        is True
    )

    # Phase-agnostic fallback matches legacy approval while keeping phase_proven=False.
    assert (
        expected_checks._verify_profile_authority(
            exec_profile, config_policy=[approval_unscoped]
        )
        is False
    )

    # A profile for an unapproved third phase fails closed.
    other_profile = expected_checks.build_effective_profile(
        **base_kwargs, phase="release"
    )
    with pytest.raises(
        expected_checks.ExpectedError, match="effective_profile_authority_untrusted"
    ):
        expected_checks._verify_profile_authority(other_profile, config_policy=parsed)


@pytest.mark.parametrize(
    ("authority", "allow_bool", "expected_status", "expected_reason"),
    [
        (None, True, "missing", "authority_missing"),
        (lambda _ctx: True, True, "accepted", None),
        (lambda _ctx: False, True, "rejected", "authority_rejected"),
        (lambda _ctx: 1, True, "rejected", "authority_rejected"),
        (lambda _ctx: "true", True, "rejected", "authority_rejected"),
        (
            lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom")),
            True,
            "error",
            "authority_error",
        ),
        (
            lambda ctx: {
                "status": "verified",
                "scope_id": ctx["scope_id"],
                "issuer_ref": _EVIDENCE_REF,
                "verification_ref": _EVIDENCE_REF,
            },
            False,
            "accepted",
            None,
        ),
        (
            lambda _ctx: {
                "status": "verified",
                "scope_id": "wrong-scope",
                "issuer_ref": _EVIDENCE_REF,
                "verification_ref": _EVIDENCE_REF,
            },
            False,
            "rejected",
            "authority_rejected",
        ),
        (
            lambda ctx: {
                "status": "verified",
                "scope_id": ctx["scope_id"],
                "issuer_ref": {"name": "bad", "version": True, "sha256": _DIGEST},
                "verification_ref": _EVIDENCE_REF,
            },
            False,
            "rejected",
            "authority_rejected",
        ),
    ],
)
def test_authority_verdict_matrix(
    authority, allow_bool, expected_status, expected_reason
):
    caller_context = {"scope_id": "scope-1", "nested": {"items": ["original"]}}
    request = authority_records.bind_authority_request(
        "matrix_check",
        context=caller_context,
        subject_ref="sha256:" + _DIGEST,
        scope_ref="scope-1",
        expected_bindings={"scope_id": "scope-1"},
    )
    decision = authority_records.validate_authority_decision(
        authority,
        request,
        allow_bool=allow_bool,
        require_evidence_refs=not allow_bool,
    )
    assert decision.status == expected_status
    assert decision.reason == expected_reason


def test_authority_callback_mutation_cannot_corrupt_request_or_handoff_materials():
    original_context = {"scope_id": "scope-1", "materials": ["trusted"]}
    request = authority_records.bind_authority_request(
        "mutation_guard", context=original_context
    )

    def mutating_callback(ctx):
        ctx["materials"].append("injected")
        ctx["scope_id"] = "tampered"
        return True

    decision = authority_records.validate_authority_decision(
        mutating_callback, request, allow_bool=True
    )
    assert decision.status == "accepted"
    assert original_context["materials"] == ["trusted"]
    assert request.context_snapshot["materials"] == ["trusted"]
    assert request.context_snapshot["scope_id"] == "scope-1"

    # Also verify local_actions_handoff isolates package materials from callback mutation.
    payload = {
        "reports": [{"id": "rep-1"}],
        "job_receipts": [{"id": "rec-1"}],
        "result_ids": ["sha256:" + _DIGEST],
        "source_digests": [_DIGEST],
    }
    grant = {
        "authority_ref": _EVIDENCE_REF,
        "producer_ref": _EVIDENCE_REF,
        "scope": {
            "action": "check",
            "target_ref": "refs/heads/main",
            "phase": "execution",
            "check_ids": ["eci/hygiene/whitespace"],
        },
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2026-01-10T00:00:00Z",
    }
    package = local_actions_handoff.build_local_handoff_package(
        payload=payload,
        issuer_ref=_EVIDENCE_REF,
        execution_boundary={
            "kind": "controlled_local_environment",
            "controlled": True,
            "self_reported": False,
            "collector_ref": _EVIDENCE_REF,
        },
        producer_authorization=grant,
        produced_at="2026-01-02T00:00:00Z",
    )

    def tampering_issuer(pkg):
        pkg["payload"]["reports"].append({"id": "injected"})
        return True

    def exec_auth(pkg):
        pkg["payload"]["result_ids"].append("injected")
        return {"accepted": True, "executed_at": "2026-01-02T00:00:00Z"}

    def auth_auth(ctx):
        ctx["package"]["payload"]["reports"].append({"id": "injected-2"})
        return {
            "accepted": True,
            "handoff_ref": ctx["handoff_ref"],
            "consumer_scope_ref": ctx["consumer_scope_ref"],
        }

    verified = local_actions_handoff.verify_local_handoff(
        package,
        handoff_policy={
            "allowed_issuers": [_EVIDENCE_REF],
            "allowed_execution_boundaries": ["controlled_local_environment"],
        },
        consumer_scope={
            "action": "check",
            "target_ref": "refs/heads/main",
            "phase": "execution",
            "check_ids": ["eci/hygiene/whitespace"],
        },
        issuer_authority=tampering_issuer,
        execution_authority=exec_auth,
        authorization_authority=auth_auth,
        evaluated_at="2026-01-03T00:00:00Z",
    )
    assert verified["status"] == "verified"
    assert verified["materials"]["reports"] == [{"id": "rep-1"}]
    assert verified["materials"]["result_ids"] == ["sha256:" + _DIGEST]


def test_evaluate_validity_and_publisher_approval_delegation():
    active = authority_records.evaluate_validity(
        as_of="2026-01-05T00:00:00Z",
        valid_from="2026-01-01T00:00:00Z",
        valid_until="2026-01-10T00:00:00Z",
        revoked_at="2026-01-08T00:00:00Z",
    )
    assert active.active is True
    assert active.status == "active"

    revoked = authority_records.evaluate_validity(
        as_of="2026-01-08T00:00:00Z",
        valid_from="2026-01-01T00:00:00Z",
        valid_until="2026-01-10T00:00:00Z",
        revoked_at="2026-01-08T00:00:00Z",
    )
    assert revoked.active is False
    assert revoked.status == "revoked"

    raw_approval = {
        "status": "active",
        "repository": "owner/repo",
        "workflow_repository": "owner/repo",
        "workflow_path": ".github/workflows/ci.yml",
        "workflow_sha": _SHA1,
        "allowed_events": ["pull_request"],
        "approved_evaluator_refs": [_EVIDENCE_REF],
        "authority_ref": _EVIDENCE_REF,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_to": "2026-01-10T00:00:00Z",
    }
    normalized = required_assessment_publish.normalize_publisher_approval(
        raw_approval,
        now=authority_records._parse_datetime("2026-01-05T00:00:00Z", "clock"),
    )
    assert normalized["approval_ref"].startswith("sha256:")
    with pytest.raises(
        required_assessment_publish.RequiredAssessmentPublishError,
        match="publisher_approval_expired",
    ):
        required_assessment_publish.normalize_publisher_approval(
            raw_approval,
            now=authority_records._parse_datetime("2026-01-10T00:00:00Z", "clock"),
        )


def test_origin_trace_and_phase_universe_authority_delegation():
    trace = required_assessment._origin_trace(
        {
            "run_ref": "run:1",
            "attempt_ref": "attempt:1",
            "runner_ref": "runner:1",
            "result_origin": "actions",
        },
        "origin_bad",
    )
    assert trace["run_ref"] == "run:1"
    with pytest.raises(required_assessment.RequiredAssessmentError, match="origin_bad"):
        required_assessment._origin_trace({"run_ref": ""}, "origin_bad")

    universe = {
        "universe_ref": "sha256:" + _DIGEST,
        "profile": {
            "profile_ref": {"name": "repo", "version": "1"},
            "profile_revision": "r1",
            "approval_source": "org-governance",
            "profile_sha256": _DIGEST,
            "approval_digest": "sha256:" + _DIGEST_B,
        },
        "authority": {
            "status": "verified",
            "source_ref": _EVIDENCE_REF,
            "approved_at": authority_records._parse_datetime(
                "2026-01-01T00:00:00Z", "t"
            ),
            "effective_at": authority_records._parse_datetime(
                "2026-01-01T00:00:00Z", "t"
            ),
            "evaluated_at": authority_records._parse_datetime(
                "2026-01-02T00:00:00Z", "t"
            ),
        },
        "governance_domain": {"closure_ref": "sha256:" + _DIGEST_B},
        "evaluation": {
            "context": "pull_request",
            "action": "check",
            "target": "pr_head",
            "phase": "execution",
            "refs": ["refs/heads/main"],
            "candidate": _SHA1,
            "evaluated_at": authority_records._parse_datetime(
                "2026-01-02T00:00:00Z", "t"
            ),
        },
    }
    scope = {
        "scope_id": "scope-1",
        "expected_set_ref": "sha256:" + _DIGEST,
        "phase": "execution",
        "phase_status": "unverified",
        "effective_profile": {"profile_sha256": _DIGEST},
    }
    verified, reason = required_assessment._verify_universe_authority(
        universe,
        scope,
        lambda ctx: {
            "status": "verified",
            "universe_ref": ctx["universe_ref"],
            "profile_sha256": ctx["profile_sha256"],
            "scope_id": ctx["scope_id"],
            "expected_set_ref": ctx["expected_set_ref"],
            "issuer_ref": _EVIDENCE_REF,
            "verification_ref": _EVIDENCE_REF,
        },
    )
    assert reason is None
    assert verified is not None
    assert verified["status"] == "verified"

    phase_result, phase_reason = required_assessment._verify_phase_authority(
        scope, universe, None
    )
    assert phase_result is None
    assert phase_reason == "expected_phase_unverified"


def test_resolve_adjudication_evaluates_all_candidates_and_surfaces_conflicts():
    rid = "sha256:" + _DIGEST
    scope_id = "sha256:" + _DIGEST_B
    check_ref = "sha256:" + ("3" * 64)
    policy_a = {"name": "policy-a", "version": "1", "sha256": _DIGEST}
    policy_b = {"name": "policy-b", "version": "1", "sha256": _DIGEST_B}
    auth_a = {"name": "auth-a", "version": "1", "sha256": _DIGEST}
    auth_b = {"name": "auth-b", "version": "1", "sha256": _DIGEST_B}

    def adj(
        *,
        disposition="failure_superseded",
        authority_ref=auth_a,
        policy_ref=policy_a,
        decided_at="2026-01-02T00:00:00Z",
        valid_until="2026-01-10T00:00:00Z",
        revoked_at=None,
        applies_to_origin=None,
    ):
        item = {
            "scope_id": scope_id,
            "expected_check_ref": check_ref,
            "disposition": disposition,
            "authority_ref": authority_ref,
            "policy_ref": policy_ref,
            "decided_at": decided_at,
            "valid_until": valid_until,
            "revoked_at": revoked_at,
            "applies_to_result_ids": [rid],
            "reason": "adjudicated",
        }
        if applies_to_origin is not None:
            item["applies_to_origin"] = applies_to_origin
        return item

    # Single active authorized adjudication resolves cleanly.
    resolved = authority_records.resolve_adjudication(
        [adj()],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
    )
    assert resolved.status == "resolved"
    assert resolved.adjudication is not None
    assert resolved.adjudication["disposition"] == "failure_superseded"

    # Identical duplicates do not create spurious conflict.
    dup = authority_records.resolve_adjudication(
        [adj(), adj()],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
    )
    assert dup.status == "resolved"

    # Conflicting active dispositions/authorities/policies never take first match.
    for pair in (
        [adj(disposition="failure_superseded"), adj(disposition="conflict_resolved")],
        [adj(disposition="failure_superseded"), adj(disposition="unresolved")],
        [adj(authority_ref=auth_a), adj(authority_ref=auth_b)],
        [adj(policy_ref=policy_a), adj(policy_ref=policy_b)],
    ):
        conflict = authority_records.resolve_adjudication(
            pair,
            result_id=rid,
            as_of="2026-01-05T00:00:00Z",
            scope_id=scope_id,
            expected_check_ref=check_ref,
        )
        assert conflict.status == "conflict"
        assert conflict.adjudication is None
        assert len(conflict.conflicting) == 2
        assert conflict.reason == "adjudication_conflict"

    # Temporal, revocation, origin, and authority verifier failures stay unresolved.
    expired = authority_records.resolve_adjudication(
        [adj(valid_until="2026-01-04T00:00:00Z")],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
    )
    assert expired.status == "unresolved"
    assert expired.reason == "adjudication_expired"

    future = authority_records.resolve_adjudication(
        [adj(decided_at="2026-01-06T00:00:00Z")],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
    )
    assert future.status == "unresolved"
    assert future.reason == "adjudication_not_yet_effective"

    revoked = authority_records.resolve_adjudication(
        [adj(revoked_at="2026-01-03T00:00:00Z")],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
    )
    assert revoked.status == "unresolved"
    assert revoked.reason == "adjudication_revoked"

    origin_mismatch = authority_records.resolve_adjudication(
        [adj(applies_to_origin={"run_ref": "run/100"})],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
        failure_origin={"run_ref": "run/099"},
    )
    assert origin_mismatch.status == "unresolved"
    assert origin_mismatch.reason == "adjudication_origin_mismatch"

    origin_match = authority_records.resolve_adjudication(
        [adj(applies_to_origin={"run_ref": "run/099"})],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
        failure_origin={"run_ref": "run/099", "attempt_ref": "attempt/1"},
    )
    assert origin_match.status == "resolved"

    rejected = authority_records.resolve_adjudication(
        [adj()],
        result_id=rid,
        as_of="2026-01-05T00:00:00Z",
        scope_id=scope_id,
        expected_check_ref=check_ref,
        authority_verifier=lambda _ctx: False,
    )
    assert rejected.status == "unresolved"
    assert rejected.reason == "adjudication_authority_rejected"


def test_resolve_adjudication_strict_requirements_and_revocation_override():
    """F01/F02: strict R3 verifier/evidence/origin/scope bindings and revocation propagation."""
    rid = "sha256:" + "5" * 64
    scope_id = "sha256:" + "1" * 64
    check_ref = "sha256:" + "2" * 64
    origin = {"run_ref": "run/099", "attempt_ref": "attempt/1"}

    def full_adj(**overrides):
        base = {
            "scope_id": scope_id,
            "expected_check_ref": check_ref,
            "disposition": "failure_superseded",
            "authority_ref": {"name": "qa-auth", "version": "1", "sha256": "a" * 64},
            "policy_ref": {"name": "reuse-pol", "version": "1", "sha256": "b" * 64},
            "decided_at": "2026-01-01T00:00:00Z",
            "valid_until": "2026-02-01T00:00:00Z",
            "revoked_at": None,
            "applies_to_result_ids": [rid],
            "applies_to_origin": dict(origin),
        }
        base.update(overrides)
        return base

    strict_kwargs = {
        "result_id": rid,
        "as_of": "2026-01-05T00:00:00Z",
        "scope_id": scope_id,
        "expected_check_ref": check_ref,
        "failure_origin": origin,
        "require_authority_verifier": True,
        "require_scope_binding": True,
        "require_evidence_refs": True,
        "require_origin_binding": True,
    }

    # Missing authority_verifier fails closed.
    no_verifier = authority_records.resolve_adjudication(
        [full_adj()], authority_verifier=None, **strict_kwargs
    )
    assert no_verifier.status == "unresolved"
    assert no_verifier.reason == "adjudication_authority_missing"

    # Missing/invalid evidence refs or origin constraints fail closed.
    for bad in (
        full_adj(authority_ref=None),
        full_adj(policy_ref={"name": "missing-sha"}),
        full_adj(applies_to_origin=None),
        full_adj(applies_to_origin="run/099"),
        full_adj(applies_to_origin={}),
        full_adj(applies_to_origin={"run_ref": "run/099"}),
        full_adj(applies_to_origin={**origin, "unknown_key": "x"}),
    ):
        res = authority_records.resolve_adjudication(
            [bad], authority_verifier=lambda _ctx: True, **strict_kwargs
        )
        assert res.status == "unresolved"

    # Positive control resolves cleanly.
    ok = authority_records.resolve_adjudication(
        [full_adj()], authority_verifier=lambda _ctx: True, **strict_kwargs
    )
    assert ok.status == "resolved"

    # Revocation update invalidates an unrevoked snapshot of the same adjudication in both orders.
    active_snap = full_adj()
    revoked_update = full_adj(revoked_at="2026-01-04T00:00:00Z")
    for pair in ([active_snap, revoked_update], [revoked_update, active_snap]):
        rev = authority_records.resolve_adjudication(
            pair, authority_verifier=lambda _ctx: True, **strict_kwargs
        )
        assert rev.status == "unresolved"
        assert rev.reason == "adjudication_revoked"


def test_f01_f10_revocation_requires_authority_and_equivalent_decisions_order_independent():
    """F01/F10: unauthorized revocations cannot clear conflicts; equivalent decisions stay order-independent."""
    rid = "sha256:" + "5" * 64
    scope_id = "sha256:" + "1" * 64
    check_ref = "sha256:" + "2" * 64
    origin = {"run_ref": "run/099", "attempt_ref": "attempt/1"}

    def make_adj(
        *,
        disposition="failure_superseded",
        authority_name="qa-auth",
        policy_name="reuse-pol",
        decided_at="2026-11-16T00:11:00Z",
        valid_until="2026-11-17T00:30:00Z",
        revoked_at=None,
    ):
        return {
            "scope_id": scope_id,
            "expected_check_ref": check_ref,
            "disposition": disposition,
            "authority_ref": {
                "name": authority_name,
                "version": "1",
                "sha256": "a" * 64,
            },
            "policy_ref": {"name": policy_name, "version": "1", "sha256": "b" * 64},
            "decided_at": decided_at,
            "valid_until": valid_until,
            "revoked_at": revoked_at,
            "applies_to_result_ids": [rid],
            "applies_to_origin": dict(origin),
        }

    strict_kwargs = {
        "result_id": rid,
        "as_of": "2026-11-16T00:12:00Z",
        "scope_id": scope_id,
        "expected_check_ref": check_ref,
        "failure_origin": origin,
        "require_authority_verifier": True,
        "require_scope_binding": True,
        "require_evidence_refs": True,
        "require_origin_binding": True,
    }

    superseded = make_adj(disposition="failure_superseded")
    unresolved = make_adj(disposition="unresolved", authority_name="sec-review")
    revoked_unresolved = {**unresolved, "revoked_at": "2026-11-16T00:11:30Z"}

    # F01: unauthorized revocation MUST be passed to verifier and MUST NOT clear conflict.
    for triple in (
        [superseded, unresolved, revoked_unresolved],
        [revoked_unresolved, unresolved, superseded],
    ):
        seen = []

        def allow_only_active(ctx, *, bucket=seen):
            adj = ctx["adjudication"]
            bucket.append(adj)
            return adj.get("revoked_at") is None

        res = authority_records.resolve_adjudication(
            triple, authority_verifier=allow_only_active, **strict_kwargs
        )
        assert len(seen) == 3
        assert res.status == "conflict"

    # F01 positive control: authorized revocation with revoked_at <= as_of clears conflict in both orders.
    for triple in (
        [superseded, unresolved, revoked_unresolved],
        [revoked_unresolved, unresolved, superseded],
    ):
        res_ok = authority_records.resolve_adjudication(
            triple, authority_verifier=lambda _req: True, **strict_kwargs
        )
        assert res_ok.status == "resolved"
        assert res_ok.adjudication is not None
        assert res_ok.adjudication["disposition"] == "failure_superseded"

    # Future-dated revocation cannot clear conflict before revoked_at.
    future_revoked = {**unresolved, "revoked_at": "2026-11-16T00:20:00Z"}
    res_future = authority_records.resolve_adjudication(
        [superseded, unresolved, future_revoked],
        authority_verifier=lambda _req: True,
        **strict_kwargs,
    )
    assert res_future.status == "conflict"

    # F10: equivalent same-authority/same-policy decisions with different valid_until return BOTH
    # and pick the longer-lived decision regardless of input order.
    short_adj = make_adj(valid_until="2026-11-16T00:30:00Z")
    long_adj = make_adj(valid_until="2026-11-17T00:30:00Z")
    r_sl = authority_records.resolve_adjudication(
        [short_adj, long_adj], authority_verifier=lambda _req: True, **strict_kwargs
    )
    r_ls = authority_records.resolve_adjudication(
        [long_adj, short_adj], authority_verifier=lambda _req: True, **strict_kwargs
    )
    assert r_sl.status == "resolved" and r_ls.status == "resolved"
    assert r_sl.adjudication == r_ls.adjudication == long_adj
    assert len(r_sl.adjudications) == 2
    assert r_sl.adjudications == r_ls.adjudications
