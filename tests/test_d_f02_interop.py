"""D-F02: native #63 T1-a producer to #61 R1 consumer using the same raw evidence."""

import copy

import pytest
from test_historical_reuse import (
    admit as admit_historical,
)
from test_historical_reuse import (
    historical_candidate,
    pre_proof_for,
)
from test_required_assessment import (
    ATTEMPT_QUALIFICATION_REF,
    ATTEMPT_REF,
    EVALUATED_AT,
    JOB_ISSUER_REF,
    PROFILE_REF,
    RULE_SOURCE_REF,
    RULE_TACH,
    RUN_REF,
    RUNNER_REF,
    SOURCE,
    SOURCE_RECEIPT_REF,
    _df02_current_authorization,
    check_obligation,
    check_row,
    coverage,
    df02_source_authority,
    historical_coverage,
    make_admission,
    make_entry,
    make_profile,
    make_projection,
    make_universe,
    native_result,
    report_ref_for,
)

from engineering_ci import (
    admission,
    check_contract,
    execution,
    expected_checks,
    local_actions_handoff,
    reconciliation,
    required_assessment,
)

IMPLEMENTATION = {
    "implementation_id": "eci.test.tach",
    "implementation_version": "1",
    "implementation_sha256": "d" * 64,
}


def _real_t1_source(*, status="passed", multiple=False, issuer_approved=True):
    check = "docs" if multiple else "tach"
    obligation = f"o/{check}"
    profile = make_profile(
        declared_checks=[check],
        obligations=[{"obligation_ref": obligation, "check_names": [check]}],
    )
    rule = (
        check_contract.rule_ref("docs", 1, digest="a" * 64) if multiple else RULE_TACH
    )
    entry = make_entry(check, required_by=(obligation,), rule_ref=rule)
    expected = make_projection(profile, [entry])
    universe = make_universe(
        profile,
        expected,
        [check_obligation(obligation, [entry["expected_check_ref"]])],
    )
    definition = check_contract.definition_for(check)
    if multiple:
        common = {
            "source": SOURCE,
            "status": "passed",
            "result_origin": "host",
            "native_exit_code": 0,
            "rule_ref": rule,
            "runner_ref": RUNNER_REF,
            "profile_ref": PROFILE_REF,
        }
        inventory = check_contract.native_result(
            definition,
            **common,
            result_instance="inventory",
            evidence={"stdout": "docs/guide.md"},
            tool=check_contract.tool_ref("git/ls-files"),
        )
        links = check_contract.native_result(
            definition,
            **common,
            result_instance="links",
            evidence={"stdout": "ok"},
            tool=check_contract.tool_ref("lychee/docs"),
            input_refs=[
                {"kind": "check_result", "result_id": inventory["result_id"]},
                *entry["input_refs"],
            ],
        )
        results = [inventory, links]
    else:
        results = [native_result(entry, status=status)]
    report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "reconciled",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": results,
            }
        ],
    }
    report_ref = report_ref_for(report)
    job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    observation = {
        "job_ref": job_receipt["job_ref"],
        "run_ref": job_receipt["run_ref"],
        "attempt_ref": job_receipt["attempt_ref"],
        "runner_ref": job_receipt["runner_ref"],
        "report": report,
        "report_ref": copy.deepcopy(report_ref),
        "native_results": results,
        "job_receipt": copy.deepcopy(job_receipt),
    }
    route = {
        "expected_check_ref": entry["expected_check_ref"],
        "job_refs": ["job/release"],
        "job_instances": [
            {
                "job_ref": "job/release",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "attempt_eligibility": "eligible",
                "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                "report_ref": copy.deepcopy(report_ref),
            }
        ],
        "mapping_status": "routed",
        "scheduler_ref": {"name": "controlled", "version": "1"},
        "effective_config_ref": {"name": "fixture", "version": "1"},
        "reason": None,
    }
    resolution = {
        "expected_check_ref": entry["expected_check_ref"],
        "rule_ref": copy.deepcopy(rule),
        "source_ref": copy.deepcopy(SOURCE),
        "baseline_ref": None,
        "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
        "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
    }
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=[route],
        resolutions=[resolution],
        observations=[observation],
    )
    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": entry["check_id"],
                "definition_version": definition.definition_version,
                **IMPLEMENTATION,
            }
        ],
    }
    original = admission.admit_evidence(
        expected,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy,
        authority=lambda context: (
            issuer_approved
            and context["issuer_ref"] == JOB_ISSUER_REF
            and context["implementation"] == IMPLEMENTATION
        ),
        resolutions=[resolution],
        resolution_authority=lambda context: (
            context["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    return original, universe, expected, entry, receipt, results[0]["result_id"]


def _assess(source, universe, expected, receipt, *, authority, authorization=None):
    return required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=source,
        receipt=receipt,
        admission_source_authority=authority,
        admission_current_authorization=authorization or _df02_current_authorization(),
        admission_contract_sample=True,
    )


def test_native_t1_producer_pass_reaches_r1_without_forged_gate_fields():
    source, universe, expected, entry, receipt, result_id = _real_t1_source()
    assert source["status"] == "admitted"
    assert source.get("phase") is None
    outcome = _assess(
        source,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(source, universe),
    )
    assert outcome["status"] == "passed"
    row = check_row(outcome, entry)
    assert row["status"] == "satisfied"
    assert row["structural"]["selected_result_ids"] == [result_id]
    assert row["admission"]["source_kind"] == "current_run"
    assert outcome["inputs"]["contract_sample"] is True


def test_native_t1_producer_failure_still_blocks_r1():
    source, universe, expected, entry, receipt, _result_id = _real_t1_source(
        status="failed"
    )
    assert source["status"] != "admitted"
    outcome = _assess(
        source,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(source, universe),
    )
    assert outcome["status"] == "blocked"
    row = check_row(outcome, entry)
    assert row["status"] != "satisfied"
    assert row["admission"]["source_disposition"]["status"] == "unsatisfied"
    assert row["admission"]["source_disposition"]["native_outcome"] == "failed"


def test_native_t1_preserves_an_issuer_denial():
    source, universe, expected, entry, receipt, _ = _real_t1_source(
        issuer_approved=False
    )
    outcome = _assess(
        source,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(source, universe),
    )
    assert outcome["status"] == "blocked"
    disposition = check_row(outcome, entry)["admission"]["source_disposition"]
    assert disposition["status"] == "rejected"
    assert "authority_rejected" in disposition["reasons"]


def test_native_t1_source_requires_independent_authority():
    source, universe, expected, _entry, receipt, _ = _real_t1_source()
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _assess(source, universe, expected, receipt, authority=lambda _: False)


def test_native_t1_requires_every_selected_receipt_result():
    source, universe, expected, entry, receipt, _ = _real_t1_source(multiple=True)
    selected = receipt["entries"][0]["selected_result_ids"]
    assert len(selected) == 2
    outcome = _assess(
        source,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(source, universe),
    )
    assert outcome["status"] == "passed"
    assert set(check_row(outcome, entry)["evidence_refs"]) == set(selected)

    truncated = copy.deepcopy(source)
    original_entry = truncated["entries"][0]
    dropped = original_entry["result_ids"].pop()
    original_entry["facts"] = [
        fact for fact in original_entry["facts"] if fact["result_id"] != dropped
    ]
    record = next(iter(truncated["accepted_coverage_by_instance"].values()))
    record["result_ids"] = original_entry["result_ids"]
    outcome = _assess(
        truncated,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(truncated, universe),
    )
    assert outcome["status"] == "blocked"
    assert "receipt_witness_missing" in check_row(outcome, entry)["reasons"]

    legacy = make_admission(
        expected,
        coverage_entries=[
            (entry, coverage(expected, entry, selected[0], rule_ref=entry["rule_ref"])),
        ],
    )
    outcome = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=legacy,
        receipt=receipt,
    )
    assert outcome["status"] == "passed"


@pytest.mark.parametrize("changed", ["phase", "target_ref", "candidate_digest"])
def test_native_t1_verification_cannot_move_to_a_different_evaluation(changed):
    source, universe, expected, _entry, receipt, _ = _real_t1_source()
    authority = df02_source_authority(source, universe)
    alternate = copy.deepcopy(universe)
    authorization = _df02_current_authorization()
    if changed == "phase":
        authorization[changed] = "post_publish"
        alternate["evaluation"]["phase"] = authorization[changed]
    elif changed == "target_ref":
        authorization[changed] = "refs/heads/other"
        alternate["evaluation"]["refs"][0]["target_ref"] = authorization[changed]
    else:
        authorization[changed] = "sha256:" + "8" * 64
        alternate["evaluation"]["candidate"]["artifact_digest"] = authorization[changed]
    alternate.pop("universe_ref")
    alternate["universe_ref"] = required_assessment._digest(alternate)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _assess(
            source,
            alternate,
            expected,
            receipt,
            authority=authority,
            authorization=authorization,
        )


def test_native_t2_producer_reuse_reaches_r1_with_no_current_receipt():
    """Test the actual historical pre-execution comparator and current authority."""
    profile = make_profile()
    entry = make_entry()
    expected = make_projection(profile, [entry])
    universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    pre_proof = pre_proof_for(entry, source=SOURCE)
    pre_proof["scope_id"] = expected["scope_id"]
    old_results = [native_result(entry), native_result(entry, result_instance="run-2")]
    candidate = historical_candidate(entry, old_results)
    authorization = {
        "phase": "pre_publish",
        "action": "publish",
        "target_ref": "refs/heads/main",
        "candidate_digest": None,
        "profile_sha256": expected["effective_profile"]["profile_sha256"],
    }
    t2 = admit_historical(
        expected,
        pre_proof,
        candidate,
        current_authorization=authorization,
    )
    assert t2["kind"] == admission.HISTORICAL_REUSE_KIND
    assert t2["status"] == "admitted"
    assert t2["receipt_ref"] is None
    admitted = t2["entries"][0]
    selected = admitted["equivalence_basis"]["selected_result_ids"]
    assert len(selected) == 1
    observed = set(admitted["result_ids"])
    assert set(selected) < observed
    outcome = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=t2,
        admission_source_authority=df02_source_authority(t2, universe),
        admission_current_authorization={
            "phase": "pre_publish",
            "action": "publish",
            "target_ref": "refs/heads/main",
            "candidate_digest": None,
        },
        admission_contract_sample=True,
    )
    assert outcome["status"] == "passed"
    row = check_row(outcome, entry)
    assert row["admission"]["source_kind"] == "historical_reuse"
    assert row["evidence_refs"] == selected
    assert set(row["admission"]["witness_origins"]) == set(selected)
    assert set(row["admission"]["nonselected_origins"]) == observed - set(selected)
    assert row["structural"]["status"] == "not_supplied"
    assert outcome["inputs"]["admission_observations_reconciled"] is None
    required_assessment.validate_assessment(outcome)

    invalid = copy.deepcopy(t2)
    invalid["entries"][0]["equivalence_basis"]["selected_result_ids"] = [
        "sha256:" + "f" * 64
    ]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_projection_selected_results_invalid",
    ):
        _assess(
            invalid,
            universe,
            expected,
            None,
            authority=df02_source_authority(invalid, universe),
        )


def _issued_projection(source, universe, expected, receipt, authorization=None):
    authorization = authorization or _df02_current_authorization()
    normalized = required_assessment._validate_universe(universe)
    return admission.project_t1_t2_gate_admission(
        source,
        expected=expected,
        evaluation=required_assessment._projection_evaluation(normalized),
        current_authorization=authorization,
        source_authority=df02_source_authority(source, universe, authorization),
        receipt=receipt,
        contract_sample=True,
    )


def _issued_consumer(source, universe, issued_ref, authorization=None):
    """Confirm the exact projection the issuer recorded, not the request hash."""
    authorization = authorization or _df02_current_authorization()
    source_ref = admission._digest(source)

    def verify(request):
        if (
            request.get("issued_gate_projection_ref") != issued_ref
            or request.get("source_admission_ref") != source_ref
            or request.get("issuer_ref") != JOB_ISSUER_REF
            or request.get("verification_ref") != SOURCE_RECEIPT_REF
            or request["current_evaluation"]["universe_ref"] != universe["universe_ref"]
            or request["current_authorization"] != authorization
        ):
            return None
        return {
            "status": "verified",
            "issued_gate_projection_ref": issued_ref,
            "source_admission_ref": source_ref,
            "current_authorization_ref": request["current_authorization_ref"],
            "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
            "verification_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
        }

    return verify


def _consume(
    projection,
    universe,
    expected,
    receipt,
    *,
    authority,
    authorization=None,
    evaluated_at=EVALUATED_AT,
):
    return required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=evaluated_at,
        admission=projection,
        receipt=receipt,
        admission_source_authority=authority,
        admission_current_authorization=authorization or _df02_current_authorization(),
        admission_contract_sample=True,
    )


def test_issued_gate_projection_is_consumed_without_inline_reprojection():
    source, universe, expected, entry, receipt, result_id = _real_t1_source()
    projection = _issued_projection(source, universe, expected, receipt)
    assert projection["phase"] == admission.GATE_PROJECTION_PHASE
    assert projection["source_verification"][
        "source_admission_ref"
    ] == admission._digest(source)
    outcome = _consume(
        projection,
        universe,
        expected,
        receipt,
        authority=_issued_consumer(source, universe, projection["admission_ref"]),
    )
    assert outcome["status"] == "passed"
    proof = outcome["inputs"]["admission_source_verification"]
    assert proof["source_admission_ref"] == admission._digest(source)
    assert proof["issuer_ref"] == JOB_ISSUER_REF
    row = check_row(outcome, entry)
    assert row["status"] == "satisfied"
    assert row["structural"]["selected_result_ids"] == [result_id]
    required_assessment.validate_assessment(outcome)

    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _consume(
            projection, universe, expected, receipt, authority=lambda _request: True
        )

    def wrong_issuer(request):
        decision = _issued_consumer(source, universe, projection["admission_ref"])(
            request
        )
        if isinstance(decision, dict):
            decision["issuer_ref"] = {
                "name": "other-issuer",
                "version": "1",
                "sha256": "e" * 64,
            }
        return decision

    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _consume(projection, universe, expected, receipt, authority=wrong_issuer)

    forged = copy.deepcopy(projection)
    forged["source_verification"]["source_admission_ref"] = "sha256:" + "ab" * 32
    forged.pop("admission_ref")
    forged["admission_ref"] = admission._digest(forged)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _consume(
            forged,
            universe,
            expected,
            receipt,
            authority=_issued_consumer(source, universe, projection["admission_ref"]),
        )

    tampered = copy.deepcopy(projection)
    tampered["remaining_work"] = [
        *tampered["remaining_work"],
        {
            "scope_id": expected["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "reason": "tampered",
        },
    ]
    with pytest.raises(
        required_assessment.RequiredAssessmentError, match="admission_ref_mismatch"
    ):
        _consume(
            tampered,
            universe,
            expected,
            receipt,
            authority=_issued_consumer(source, universe, projection["admission_ref"]),
        )

    rehashed = copy.deepcopy(projection)
    rehashed["remaining_work"] = [
        *rehashed["remaining_work"],
        {
            "scope_id": expected["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "reason": "rehashed",
        },
    ]
    rehashed.pop("admission_ref")
    rehashed["admission_ref"] = admission._digest(rehashed)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _consume(
            rehashed,
            universe,
            expected,
            receipt,
            authority=_issued_consumer(source, universe, projection["admission_ref"]),
        )

    moved = copy.deepcopy(universe)
    moved["evaluation"]["refs"][0]["target_ref"] = "refs/heads/other"
    moved.pop("universe_ref")
    moved["universe_ref"] = required_assessment._digest(
        {key: value for key, value in moved.items() if key != "universe_ref"}
    )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_scope_mismatch",
    ):
        _consume(
            projection,
            moved,
            expected,
            receipt,
            authority=_issued_consumer(source, moved, projection["admission_ref"]),
            authorization={
                **_df02_current_authorization(),
                "target_ref": "refs/heads/other",
            },
        )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_authorization_mismatch",
    ):
        _consume(
            projection,
            universe,
            expected,
            receipt,
            authority=_issued_consumer(source, universe, projection["admission_ref"]),
            authorization={
                **_df02_current_authorization(),
                "candidate_digest": "sha256:" + "8" * 64,
            },
        )

    later = _consume(
        projection,
        universe,
        expected,
        receipt,
        authority=_issued_consumer(source, universe, projection["admission_ref"]),
        evaluated_at="2026-11-16T03:00:00Z",
    )
    assert later["status"] == "passed"
    assert later["evaluated_at"].startswith("2026-11-16T03:00:00")

    early = _consume(
        projection,
        universe,
        expected,
        receipt,
        authority=_issued_consumer(source, universe, projection["admission_ref"]),
        evaluated_at="2026-11-15T00:00:00Z",
    )
    assert early["status"] == "blocked"
    assert any(
        "admission_before_authorized_evaluation" in reason
        for reason in early["blocked_reasons"]
    )

    expired_universe = copy.deepcopy(universe)
    expired_universe["authority"]["valid_until"] = "2026-11-16T00:30:00Z"
    expired_universe.pop("universe_ref")
    expired_universe["universe_ref"] = required_assessment._digest(
        {key: value for key, value in expired_universe.items() if key != "universe_ref"}
    )
    expired_projection = _issued_projection(source, expired_universe, expected, receipt)
    expired = _consume(
        expired_projection,
        expired_universe,
        expected,
        receipt,
        authority=_issued_consumer(
            source, expired_universe, expired_projection["admission_ref"]
        ),
    )
    assert expired["status"] == "blocked"
    assert any("profile_expired" in reason for reason in expired["blocked_reasons"])


def _alternate_same_selection_receipt(receipt):
    """A second valid Receipt: same scope and selected results, different identity."""
    alternate = copy.deepcopy(receipt)
    alternate["limitations"] = [
        *alternate.get("limitations", []),
        "alternate_receipt_identity",
    ]
    alternate.pop("receipt_ref", None)
    alternate["receipt_ref"] = reconciliation._digest(alternate)
    reconciliation.validate_receipt(alternate)
    assert alternate["receipt_ref"] != receipt["receipt_ref"]
    assert alternate["scope_id"] == receipt["scope_id"]
    assert (
        alternate["entries"][0]["selected_result_ids"]
        == receipt["entries"][0]["selected_result_ids"]
    )
    return alternate


def test_missing_t1_receipt_stays_a_blocked_assessment():
    source, universe, expected, entry, receipt, _result_id = _real_t1_source()
    projection = _issued_projection(source, universe, expected, receipt)

    def absent(admission, authority):
        outcome = required_assessment.assess_required_obligations(
            universe=universe,
            expected=expected,
            evaluated_at=EVALUATED_AT,
            admission=admission,
            receipt=None,
            admission_source_authority=authority,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )
        assert outcome["status"] == "blocked"
        assert "receipt_missing_for_current_run" in check_row(outcome, entry)["reasons"]
        required_assessment.validate_assessment(outcome)
        return outcome

    absent(source, df02_source_authority(source, universe))
    absent(
        projection,
        _issued_consumer(source, universe, projection["admission_ref"]),
    )


def test_t1_assessment_rejects_a_different_valid_receipt():
    source, universe, expected, entry, receipt, result_id = _real_t1_source()
    alternate = _alternate_same_selection_receipt(receipt)
    projection = _issued_projection(source, universe, expected, receipt)
    issued = _consume(
        projection,
        universe,
        expected,
        receipt,
        authority=_issued_consumer(source, universe, projection["admission_ref"]),
    )
    assert issued["status"] == "passed"
    assert issued["inputs"]["receipt_ref"] == receipt["receipt_ref"]
    assert (
        issued["inputs"]["admission_source_verification"]["source_receipt_ref"]
        == receipt["receipt_ref"]
    )
    assert check_row(issued, entry)["structural"]["selected_result_ids"] == [result_id]
    required_assessment.validate_assessment(issued)

    with pytest.raises(
        required_assessment.RequiredAssessmentError, match="admission_receipt_mismatch"
    ):
        _consume(
            projection,
            universe,
            expected,
            alternate,
            authority=_issued_consumer(source, universe, projection["admission_ref"]),
        )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_receipt_scope_mismatch",
    ):
        _assess(
            source,
            universe,
            expected,
            alternate,
            authority=df02_source_authority(source, universe),
        )


def test_issued_t2_projection_keeps_unknown_receipt_closure():
    profile = make_profile()
    entry = make_entry()
    expected = make_projection(profile, [entry])
    universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    pre_proof = pre_proof_for(entry, source=SOURCE)
    pre_proof["scope_id"] = expected["scope_id"]
    old_results = [native_result(entry), native_result(entry, result_instance="run-2")]
    candidate = historical_candidate(entry, old_results)
    authorization = {
        "phase": "pre_publish",
        "action": "publish",
        "target_ref": "refs/heads/main",
        "candidate_digest": None,
        "profile_sha256": expected["effective_profile"]["profile_sha256"],
    }
    t2 = admit_historical(
        expected,
        pre_proof,
        candidate,
        current_authorization=authorization,
    )
    current = {
        "phase": "pre_publish",
        "action": "publish",
        "target_ref": "refs/heads/main",
        "candidate_digest": None,
    }
    projection = _issued_projection(t2, universe, expected, None, current)
    assert projection["all_observations_reconciled"] is None
    assert projection["source_verification"]["source_receipt_ref"] is None
    outcome = _consume(
        projection,
        universe,
        expected,
        None,
        authority=_issued_consumer(t2, universe, projection["admission_ref"], current),
        authorization=current,
    )
    assert outcome["status"] == "passed"
    assert outcome["inputs"]["admission_observations_reconciled"] is None
    assert outcome["inputs"]["receipt_ref"] is None
    row = check_row(outcome, entry)
    assert (
        row["evidence_refs"]
        == t2["entries"][0]["equivalence_basis"]["selected_result_ids"]
    )
    assert set(row["admission"]["nonselected_origins"])
    required_assessment.validate_assessment(outcome)

    altered = copy.deepcopy(projection)
    altered["remaining_work"] = [
        *altered["remaining_work"],
        {
            "scope_id": expected["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "reason": "altered-t2",
        },
    ]
    altered.pop("admission_ref")
    altered["admission_ref"] = admission._digest(altered)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        _consume(
            altered,
            universe,
            expected,
            None,
            authority=_issued_consumer(
                t2, universe, projection["admission_ref"], current
            ),
            authorization=current,
        )


def _real_t1_with_extra_failure(*, failed_attempt_ref, shared_report=False):
    """Build real T1-a evidence with a selected PASS plus a verified FAIL."""
    check = "tach"
    obligation = "o/tach"
    profile = make_profile(
        declared_checks=[check],
        obligations=[{"obligation_ref": obligation, "check_names": [check]}],
    )
    entry = make_entry(check, required_by=(obligation,), rule_ref=RULE_TACH)
    expected = make_projection(profile, [entry])
    universe = make_universe(
        profile,
        expected,
        [check_obligation(obligation, [entry["expected_check_ref"]])],
    )
    definition = check_contract.definition_for(check)
    passed_res = native_result(entry, status="passed")
    failed_res = native_result(entry, status="failed", result_instance="failed-inst")

    if shared_report:
        pass_report = {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": [
                {
                    "name": "reconciled",
                    "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                    "native_results": [passed_res, failed_res],
                }
            ],
        }
        fail_report = pass_report
    else:
        pass_report = {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": [
                {
                    "name": "reconciled",
                    "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                    "native_results": [passed_res],
                }
            ],
        }
        fail_report = {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": [
                {
                    "name": "reconciled",
                    "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                    "native_results": [failed_res],
                }
            ],
        }
    pass_report_ref = report_ref_for(pass_report)
    fail_report_ref = report_ref_for(fail_report)
    pass_job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(pass_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    fail_job_receipt = (
        pass_job_receipt
        if shared_report
        else {
            "kind": reconciliation.JOB_RECEIPT_KIND,
            "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
            "job_ref": "job/release",
            "run_ref": RUN_REF,
            "attempt_ref": failed_attempt_ref,
            "runner_ref": RUNNER_REF,
            "report_ref": copy.deepcopy(fail_report_ref),
            "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
            "verification_status": "upstream_verified",
        }
    )
    pass_obs = {
        "job_ref": pass_job_receipt["job_ref"],
        "run_ref": pass_job_receipt["run_ref"],
        "attempt_ref": pass_job_receipt["attempt_ref"],
        "runner_ref": pass_job_receipt["runner_ref"],
        "report": pass_report,
        "report_ref": copy.deepcopy(pass_report_ref),
        "native_results": [passed_res, failed_res] if shared_report else [passed_res],
        "job_receipt": copy.deepcopy(pass_job_receipt),
    }
    route = {
        "expected_check_ref": entry["expected_check_ref"],
        "job_refs": ["job/release"],
        "job_instances": [
            {
                "job_ref": "job/release",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "attempt_eligibility": "eligible",
                "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                "report_ref": copy.deepcopy(pass_report_ref),
            }
        ],
        "mapping_status": "routed",
        "scheduler_ref": {"name": "controlled", "version": "1"},
        "effective_config_ref": {"name": "fixture", "version": "1"},
        "reason": None,
    }
    resolution = {
        "expected_check_ref": entry["expected_check_ref"],
        "rule_ref": copy.deepcopy(RULE_TACH),
        "source_ref": copy.deepcopy(SOURCE),
        "baseline_ref": None,
        "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
        "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
    }
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=[route],
        resolutions=[resolution],
        observations=[pass_obs],
    )
    updated_receipt = copy.deepcopy(receipt)
    if not shared_report:
        fail_evidence = {
            "result_id": failed_res["result_id"],
            "status": failed_res["status"],
            "result_origin": failed_res["result_origin"],
            "native_exit_code": failed_res.get("native_exit_code"),
            "job_ref": fail_job_receipt["job_ref"],
            "run_ref": fail_job_receipt["run_ref"],
            "attempt_ref": fail_job_receipt["attempt_ref"],
            "runner_ref": fail_job_receipt["runner_ref"],
            "report_ref": copy.deepcopy(fail_report_ref),
            "job_receipt_ref": reconciliation._digest(fail_job_receipt),
            "report_status": None,
            "report_reason": None,
            "report_admissible": True,
        }
        updated_receipt["entries"][0]["observed_result_ids"].append(
            failed_res["result_id"]
        )
        updated_receipt["entries"][0]["observed_results"].append(fail_evidence)
        updated_receipt.pop("receipt_ref")
        updated_receipt["receipt_ref"] = reconciliation._digest(updated_receipt)

    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": entry["check_id"],
                "definition_version": definition.definition_version,
                **IMPLEMENTATION,
            }
        ],
    }
    reports = [pass_report] if shared_report else [pass_report, fail_report]
    job_receipts = (
        [pass_job_receipt] if shared_report else [pass_job_receipt, fail_job_receipt]
    )
    t1 = admission.admit_evidence(
        expected,
        updated_receipt,
        reports=reports,
        job_receipts=job_receipts,
        policy=policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=[resolution],
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    return t1, universe, expected, entry, updated_receipt, failed_res["result_id"]


def test_new014_same_attempt_independent_report_does_not_contaminate_witness_or_r1():
    t1, universe, expected, entry, receipt, failed_id = _real_t1_with_extra_failure(
        failed_attempt_ref=ATTEMPT_REF, shared_report=False
    )
    assert t1["entries"][0]["admitted"] is True
    assert t1["remaining_work"] == []

    outcome = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    assert outcome["status"] == "passed"
    row = check_row(outcome, entry)
    assert row["status"] == "satisfied"
    assert row["authenticated_failures"] == []
    assert failed_id in row["admission"]["nonselected_origins"]
    required_assessment.validate_assessment(outcome)


def test_new014_shared_report_verified_failure_blocks_t1_and_r1():
    t1, universe, expected, entry, receipt, failed_id = _real_t1_with_extra_failure(
        failed_attempt_ref=ATTEMPT_REF, shared_report=True
    )
    assert t1["entries"][0]["admitted"] is False
    assert "shared_report_authenticated_failure" in t1["entries"][0]["reasons"]
    assert len(t1["remaining_work"]) == 1

    outcome = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    assert outcome["status"] == "blocked"
    row = check_row(outcome, entry)
    assert row["status"] == "unmet"
    assert any(item["result_id"] == failed_id for item in row["authenticated_failures"])
    required_assessment.validate_assessment(outcome)


def test_new014_same_job_attempt_independent_checks_isolate_in_r1():
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="f" * 64)
    profile = make_profile(
        declared_checks=["tach", "vulture"],
        obligations=[
            {"obligation_ref": "o/tach", "check_names": ["tach"]},
            {"obligation_ref": "o/vulture", "check_names": ["vulture"]},
        ],
    )
    tach_entry = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    vulture_entry = make_entry(
        "vulture", required_by=("o/vulture",), rule_ref=rule_vulture
    )
    expected = make_projection(profile, [tach_entry, vulture_entry])
    universe = make_universe(
        profile,
        expected,
        [
            check_obligation("o/tach", [tach_entry["expected_check_ref"]]),
            {
                **check_obligation("o/vulture", [vulture_entry["expected_check_ref"]]),
                "check_names": ["vulture"],
            },
        ],
    )
    tach_pass = native_result(tach_entry, status="passed")
    vulture_def = check_contract.definition_for("vulture")
    vulture_fail = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="failed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=1,
        evidence={"stdout": "unused"},
        rule_ref=copy.deepcopy(rule_vulture),
        baseline_ref=None,
        input_refs=[dict(item) for item in vulture_entry.get("input_refs", ())],
        coverage=None,
        phase=None,
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "tach",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [tach_pass],
            },
            {
                "name": "vulture",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [vulture_fail],
            },
        ],
    }
    report_ref = report_ref_for(report)
    job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    routing = [
        {
            "expected_check_ref": item["expected_check_ref"],
            "job_refs": ["job/release"],
            "job_instances": [
                {
                    "job_ref": "job/release",
                    "run_ref": RUN_REF,
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "attempt_eligibility": "eligible",
                    "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                    "report_ref": copy.deepcopy(report_ref),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None,
        }
        for item in (tach_entry, vulture_entry)
    ]
    resolutions = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(RULE_TACH),
            "source_ref": copy.deepcopy(SOURCE),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
        },
        {
            "expected_check_ref": vulture_entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(rule_vulture),
            "source_ref": copy.deepcopy(SOURCE),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
        },
    ]
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=routing,
        resolutions=resolutions,
        observations=[
            {
                "job_ref": "job/release",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": report,
                "report_ref": copy.deepcopy(report_ref),
                "native_results": [tach_pass, vulture_fail],
                "job_receipt": copy.deepcopy(job_receipt),
            }
        ],
    )
    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": tach_entry["check_id"],
                "definition_version": tach_entry["definition_version"],
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_entry["check_id"],
                "definition_version": vulture_entry["definition_version"],
                **IMPLEMENTATION,
            },
        ],
    }
    t1 = admission.admit_evidence(
        expected,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=resolutions,
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    assert t1["status"] == "partial"
    outcome = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    assert outcome["status"] == "blocked"
    tach_row = check_row(outcome, tach_entry)
    vulture_row = check_row(outcome, vulture_entry)
    assert tach_row["status"] == "satisfied"
    assert tach_row["authenticated_failures"] == []
    assert vulture_row["status"] == "unmet"
    assert [f["result_id"] for f in vulture_row["authenticated_failures"]] == [
        vulture_fail["result_id"]
    ]
    required_assessment.validate_assessment(outcome)


def test_new014_cross_attempt_verified_failure_requires_adjudication_for_r1():
    t1, universe, expected, entry, receipt, failed_id = _real_t1_with_extra_failure(
        failed_attempt_ref="attempt/0"
    )
    assert t1["entries"][0]["admitted"] is True

    blocked = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    assert blocked["status"] == "blocked"
    row = check_row(blocked, entry)
    assert row["status"] == "unmet"
    assert any(item["result_id"] == failed_id for item in row["authenticated_failures"])
    required_assessment.validate_assessment(blocked)

    adjudication = {
        "scope_id": expected["scope_id"],
        "expected_check_ref": entry["expected_check_ref"],
        "applies_to_result_ids": [failed_id],
        "disposition": "failure_superseded",
        "authority_ref": {
            "name": "retry-adjudication-authority",
            "version": "1",
            "sha256": "a" * 64,
        },
        "policy_ref": {
            "name": "retry-policy",
            "version": "1",
            "sha256": "b" * 64,
        },
        "decided_at": "2026-11-16T00:50:00Z",
        "valid_until": "2026-11-16T05:00:00Z",
        "revoked_at": None,
        "reason": "superseded_by_attempt_1_pass",
    }

    # Unauthenticated adjudication (authority does not echo adjudications_ref) is rejected.
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        required_assessment.assess_required_obligations(
            universe=universe,
            expected=expected,
            evaluated_at=EVALUATED_AT,
            admission=t1,
            receipt=receipt,
            admission_source_authority=df02_source_authority(t1, universe),
            admission_current_authorization=_df02_current_authorization(),
            admission_adjudications=[adjudication],
            admission_contract_sample=True,
        )

    def authority_with_adjudication(context):
        base = df02_source_authority(t1, universe)(context)
        return {**base, "adjudications_ref": context["adjudications_ref"]}

    passed = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=t1,
        receipt=receipt,
        admission_source_authority=authority_with_adjudication,
        admission_current_authorization=_df02_current_authorization(),
        admission_adjudications=[adjudication],
        admission_contract_sample=True,
    )
    assert passed["status"] == "passed"
    assert check_row(passed, entry)["status"] == "satisfied"
    required_assessment.validate_assessment(passed)


def test_t1b_to_t1a_to_r1_controlled_handoff_chain():
    profile = make_profile(
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    entry = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    expected = make_projection(profile, [entry])
    universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    definition = check_contract.definition_for("tach")
    passed_res = native_result(entry, status="passed")
    report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "reconciled",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [passed_res],
            }
        ],
    }
    report_ref = report_ref_for(report)
    job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/local",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "scope_id": expected["scope_id"],
        "expected_set_ref": expected["expected_set_ref"],
        "report_ref": copy.deepcopy(report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    package = local_actions_handoff.build_local_handoff_package(
        payload={
            "reports": [report],
            "job_receipts": [job_receipt],
            "result_ids": [passed_res["result_id"]],
            "source_digests": [SOURCE["content_digest"]],
            "invocation_ref": "inv/local-1",
            "event_payload_ref": "evt/local-1",
        },
        issuer_ref=JOB_ISSUER_REF,
        execution_boundary={
            "kind": "controlled_local_environment",
            "collector_ref": {"name": "collector", "version": "1", "sha256": "c" * 64},
            "controlled": True,
            "self_reported": False,
            "proof_ref": {"name": "attest", "version": "1", "sha256": "1" * 64},
        },
        producer_authorization={
            "authority_ref": {"name": "grant", "version": "1", "sha256": "e" * 64},
            "producer_ref": {"name": "local-cli", "version": "1", "sha256": "d" * 64},
            "scope": {
                "action": "publish",
                "target_ref": "refs/heads/main",
                "phase": "pre_publish",
                "check_ids": [entry["check_id"]],
                "scope_id": expected["scope_id"],
                "expected_set_ref": expected["expected_set_ref"],
            },
            "valid_from": "2026-11-01T00:00:00Z",
            "valid_until": "2026-12-01T00:00:00Z",
            "revoked_at": None,
        },
        produced_at="2026-11-16T00:30:00Z",
    )
    verified = local_actions_handoff.verify_local_handoff(
        package,
        handoff_policy={
            "allowed_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
            "allowed_execution_boundaries": ["controlled_local_environment"],
        },
        consumer_scope={
            "action": "publish",
            "target_ref": "refs/heads/main",
            "phase": "pre_publish",
            "check_ids": [entry["check_id"]],
            "scope_id": expected["scope_id"],
            "expected_set_ref": expected["expected_set_ref"],
        },
        issuer_authority=lambda _pkg: True,
        execution_authority=lambda pkg: {
            "accepted": True,
            "executed_at": pkg["produced_at"],
        },
        authorization_authority=lambda ctx: {
            "accepted": True,
            "handoff_ref": ctx["handoff_ref"],
            "consumer_scope_ref": ctx["consumer_scope_ref"],
        },
        evaluated_at=EVALUATED_AT,
    )
    assert verified["status"] == "verified"
    assert verified["admitted_for_t1a"] is True
    assert verified["remaining_work"] == []

    # Feed verified T1-b raw materials through #66-C -> T1-a -> #61 R1.
    handed_report = verified["materials"]["reports"][0]
    handed_job_receipt = verified["materials"]["job_receipts"][0]
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=[
            {
                "expected_check_ref": entry["expected_check_ref"],
                "job_refs": ["job/local"],
                "job_instances": [
                    {
                        "job_ref": "job/local",
                        "run_ref": RUN_REF,
                        "attempt_ref": ATTEMPT_REF,
                        "runner_ref": RUNNER_REF,
                        "attempt_eligibility": "eligible",
                        "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                        "report_ref": copy.deepcopy(report_ref),
                    }
                ],
                "mapping_status": "routed",
                "scheduler_ref": {"name": "controlled", "version": "1"},
                "effective_config_ref": {"name": "fixture", "version": "1"},
                "reason": None,
            }
        ],
        resolutions=[
            {
                "expected_check_ref": entry["expected_check_ref"],
                "rule_ref": copy.deepcopy(RULE_TACH),
                "source_ref": copy.deepcopy(SOURCE),
                "baseline_ref": None,
                "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
                "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            }
        ],
        observations=[
            {
                "job_ref": "job/local",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": handed_report,
                "report_ref": copy.deepcopy(report_ref),
                "native_results": [passed_res],
                "job_receipt": handed_job_receipt,
            }
        ],
    )
    t1 = admission.admit_evidence(
        expected,
        receipt,
        reports=verified["materials"]["reports"],
        job_receipts=verified["materials"]["job_receipts"],
        policy={
            "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
            "approved_implementations": [
                {
                    "check_id": entry["check_id"],
                    "definition_version": definition.definition_version,
                    **IMPLEMENTATION,
                }
            ],
        },
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=[
            {
                "expected_check_ref": entry["expected_check_ref"],
                "rule_ref": copy.deepcopy(RULE_TACH),
                "source_ref": copy.deepcopy(SOURCE),
                "baseline_ref": None,
                "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
                "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            }
        ],
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    outcome = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    assert outcome["status"] == "passed"
    assert check_row(outcome, entry)["status"] == "satisfied"
    required_assessment.validate_assessment(outcome)


def test_dg01_authenticated_phase_and_universe_issuer_reach_r1_pass():
    profile = make_profile(
        phase="pre_publish",
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    entry = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    raw_expected = make_projection(profile, [entry])
    # Simulate #66-B2 unverified phase projection (status=partial, reason=effective_profile_phase_unverified).
    raw_expected["status"] = "partial"
    raw_expected["reason"] = "effective_profile_phase_unverified"
    raw_expected["consumer_completeness"] = "incomplete_profile"
    raw_expected["definitions_status"] = "domain_complete"
    raw_expected["applicability_status"] = "domain_complete"

    # D-F01 invariant: incomplete domain must NOT be promoted to complete by phase authentication.
    incomplete_profile = make_profile(
        phase="pre_publish",
        domain_complete=False,
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    incomplete_expected = make_projection(incomplete_profile, [entry])
    incomplete_expected["status"] = "partial"
    incomplete_expected["reason"] = "effective_profile_phase_unverified"
    incomplete_expected["consumer_completeness"] = "incomplete_profile"

    def b2_phase_issuer(ctx):
        return {
            "status": "verified",
            "scope_id": ctx["scope_id"],
            "expected_set_ref": ctx["expected_set_ref"],
            "phase": ctx["phase"],
            "profile_sha256": ctx["profile_sha256"],
            "issuer_ref": {"name": "phase-issuer", "version": "1", "sha256": "a" * 64},
            "verification_ref": {
                "name": "phase-proof",
                "version": "1",
                "sha256": "b" * 64,
            },
        }

    still_partial = expected_checks.authenticate_phase_projection(
        incomplete_expected, phase_authority=b2_phase_issuer
    )
    assert still_partial["phase_status"] == "verified"
    assert still_partial["status"] == "partial"

    # Complete domain + authenticated phase promotes cleanly to complete.
    expected = expected_checks.authenticate_phase_projection(
        raw_expected, phase_authority=b2_phase_issuer
    )
    assert expected["phase_status"] == "verified"
    assert expected["status"] == "complete"
    assert expected["consumer_completeness"] == "expected_domain_complete"

    universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
        phase="pre_publish",
    )
    adm = make_admission(
        expected,
        coverage_entries=[(entry, historical_coverage(expected, entry))],
    )

    # Without phase_authority in R1, even a phase_proof-bearing projection fails closed.
    without_verifier = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
    )
    assert without_verifier["status"] == "blocked"
    assert (
        "expected_phase_proof_unverified"
        in without_verifier["verification"]["check_domain"]["reasons"]
    )

    def r1_phase_authority(ctx):
        return {
            "status": "verified",
            "scope_id": ctx["scope_id"],
            "expected_set_ref": ctx["expected_set_ref"],
            "phase": ctx["phase"],
            "profile_sha256": ctx["profile_sha256"],
            "universe_ref": ctx["universe_ref"],
            "proof_ref": ctx["proof_ref"],
            "issuer_ref": {"name": "phase-issuer", "version": "1", "sha256": "a" * 64},
            "verification_ref": {
                "name": "r1-phase-check",
                "version": "1",
                "sha256": "c" * 64,
            },
        }

    def r1_universe_authority(ctx):
        return {
            "status": "verified",
            "universe_ref": ctx["universe_ref"],
            "profile_sha256": ctx["profile_sha256"],
            "scope_id": ctx["scope_id"],
            "expected_set_ref": ctx["expected_set_ref"],
            "issuer_ref": {
                "name": "governance-issuer",
                "version": "1",
                "sha256": "d" * 64,
            },
            "verification_ref": {
                "name": "closure-attest",
                "version": "1",
                "sha256": "e" * 64,
            },
        }

    passed = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        phase_authority=r1_phase_authority,
        universe_authority=r1_universe_authority,
    )
    assert passed["status"] == "passed"
    assert passed["inputs"]["phase_verification"]["status"] == "verified"
    assert passed["inputs"]["universe_source_verification"]["status"] == "verified"
    required_assessment.validate_assessment(passed)

    # Rejected universe_authority blocks both authority and obligations_universe.
    rejected_universe = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        phase_authority=r1_phase_authority,
        universe_authority=lambda _ctx: {"status": "rejected"},
    )
    assert rejected_universe["status"] == "blocked"
    assert (
        "universe_issuer_unverified"
        in rejected_universe["verification"]["authority"]["reasons"]
    )
    assert (
        "universe_issuer_unverified"
        in rejected_universe["verification"]["obligations_universe"]["reasons"]
    )


def test_dg01_non_sample_requires_universe_authority_and_closed_governance():
    profile = make_profile(
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    entry = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    expected = make_projection(profile, [entry])
    obligation = check_obligation("o/tach", [entry["expected_check_ref"]])
    universe = make_universe(
        profile,
        expected,
        [obligation],
        contract_sample=False,
    )
    adm = make_admission(
        expected,
        coverage_entries=[(entry, historical_coverage(expected, entry))],
        contract_sample=False,
    )

    def r1_universe_authority(ctx):
        return {
            "status": "verified",
            "universe_ref": ctx["universe_ref"],
            "profile_ref": ctx["profile"]["profile_ref"],
            "profile_revision": ctx["profile"]["profile_revision"],
            "approval_source": ctx["profile"]["approval_source"],
            "profile_sha256": ctx["profile_sha256"],
            "approval_digest": ctx["profile"]["approval_digest"],
            "authority_source_ref": ctx["authority"]["source_ref"],
            "closure_ref": ctx["governance_domain"]["closure_ref"],
            "scope_id": ctx["scope_id"],
            "expected_set_ref": ctx["expected_set_ref"],
            "issuer_ref": {
                "name": "governance-issuer",
                "version": "1",
                "sha256": "d" * 64,
            },
            "verification_ref": {
                "name": "closure-attest",
                "version": "1",
                "sha256": "e" * 64,
            },
        }

    # 1. Non-sample self-reported complete/verified Universe WITHOUT universe_authority must block.
    missing_auth = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=None,
    )
    assert missing_auth["status"] == "blocked"
    assert missing_auth["inputs"]["contract_sample"] is False
    assert "universe_source_verification" not in missing_auth["inputs"]
    assert missing_auth["verification"]["authority"]["status"] == "unverified"
    assert (
        "universe_issuer_authority_missing"
        in missing_auth["verification"]["authority"]["reasons"]
    )
    assert (
        missing_auth["verification"]["obligations_universe"]["status"] == "unverified"
    )
    assert (
        "universe_issuer_authority_missing"
        in missing_auth["verification"]["obligations_universe"]["reasons"]
    )
    required_assessment.validate_assessment(missing_auth)

    # 2. Legitimate single closed Profile + controlled universe_authority passes non-sample R1.
    proof = required_assessment.authenticate_obligations_universe(
        universe,
        expected=expected,
        universe_authority=r1_universe_authority,
        evaluated_at=EVALUATED_AT,
    )
    assert proof["status"] == "verified"
    assert proof["profile_sha256"] == profile["profile_sha256"]
    assert proof["profile_revision"] == profile["profile_revision"]

    passed = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert passed["status"] == "passed"
    assert passed["inputs"]["contract_sample"] is False
    assert passed["inputs"]["universe_source_verification"] == proof
    required_assessment.validate_assessment(passed)

    # 3. Forged non-sample PASS without universe_source_verification is rejected by validate_assessment.
    forged_no_proof = copy.deepcopy(passed)
    forged_no_proof["inputs"].pop("universe_source_verification")
    forged_no_proof.pop("assessment_ref")
    forged_no_proof["assessment_ref"] = required_assessment._digest(forged_no_proof)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_universe_source_missing",
    ):
        required_assessment.validate_assessment(forged_no_proof)

    # 4. Unclosed governance domain, omitted delegation domain, revoked profile,
    #    profile revision drift, and out-of-scope obligation target must all block
    #    even when universe_authority is provided.
    unclosed = make_universe(
        profile,
        expected,
        [obligation],
        contract_sample=False,
        closure_status="incomplete",
    )
    unclosed_res = required_assessment.assess_required_obligations(
        universe=unclosed,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert unclosed_res["status"] == "blocked"
    assert (
        "governance_domain_not_closed"
        in unclosed_res["verification"]["obligations_universe"]["reasons"]
    )
    assert "universe_source_verification" not in unclosed_res["inputs"]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="governance_domain_not_closed",
    ):
        required_assessment.authenticate_obligations_universe(
            unclosed,
            expected=expected,
            universe_authority=r1_universe_authority,
            evaluated_at=EVALUATED_AT,
        )

    omitted_delegation = make_universe(
        profile,
        expected,
        [obligation],
        contract_sample=False,
        delegation_domains=[
            {
                "domain_ref": {
                    "name": "delegated-sec",
                    "version": "1",
                    "sha256": "7" * 64,
                },
                "authority_ref": {
                    "name": "sec-authority",
                    "version": "1",
                    "sha256": "8" * 64,
                },
                "included": False,
                "closure_status": "incomplete",
            }
        ],
    )
    delegation_res = required_assessment.assess_required_obligations(
        universe=omitted_delegation,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert delegation_res["status"] == "blocked"
    assert (
        "governance_domain_delegation_incomplete"
        in delegation_res["verification"]["obligations_universe"]["reasons"]
    )
    assert "universe_source_verification" not in delegation_res["inputs"]

    revoked = make_universe(
        profile,
        expected,
        [obligation],
        contract_sample=False,
        revoked_at="2026-11-16T00:20:00Z",
    )
    revoked_res = required_assessment.assess_required_obligations(
        universe=revoked,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert revoked_res["status"] == "blocked"
    assert "profile_revoked" in revoked_res["verification"]["authority"]["reasons"]
    assert "universe_source_verification" not in revoked_res["inputs"]

    drifted = copy.deepcopy(universe)
    drifted["profile"]["profile_revision"] = "99"
    drifted.pop("universe_ref")
    drifted["universe_ref"] = required_assessment._digest(drifted)
    drifted_res = required_assessment.assess_required_obligations(
        universe=drifted,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert drifted_res["status"] == "blocked"
    assert (
        "profile_binding_mismatch"
        in drifted_res["verification"]["obligations_universe"]["reasons"]
    )
    assert "universe_source_verification" not in drifted_res["inputs"]

    out_of_scope_ob = check_obligation(
        "o/tach",
        [entry["expected_check_ref"]],
        target_ref="refs/heads/unauthorized",
    )
    out_of_scope = make_universe(
        profile,
        expected,
        [out_of_scope_ob],
        contract_sample=False,
    )
    out_of_scope_res = required_assessment.assess_required_obligations(
        universe=out_of_scope,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
        universe_authority=r1_universe_authority,
    )
    assert out_of_scope_res["status"] == "blocked"
    assert (
        "obligation_target_out_of_scope"
        in out_of_scope_res["verification"]["obligations_universe"]["reasons"]
    )
    assert "universe_source_verification" not in out_of_scope_res["inputs"]


def test_new031_new032_new026_r1_temporal_causality_and_serialized_validation():
    profile = make_profile(
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    entry = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    expected = make_projection(profile, [entry])
    adm = make_admission(
        expected,
        coverage_entries=[(entry, historical_coverage(expected, entry))],
    )

    # NEW-031: Universe evaluated after assessment time blocks.
    future_eval_universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    future_eval_universe["evaluation"]["evaluated_at"] = "2026-11-16T02:00:00Z"
    future_eval_universe.pop("universe_ref")
    future_eval_universe["universe_ref"] = required_assessment._digest(
        future_eval_universe
    )
    new031 = required_assessment.assess_required_obligations(
        universe=future_eval_universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
    )
    assert new031["status"] == "blocked"
    assert (
        "universe_evaluated_after_assessment"
        in new031["verification"]["authority"]["reasons"]
    )

    # NEW-032: Profile approved_at after assessment time blocks.
    future_approved_universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    future_approved_universe["authority"]["approved_at"] = "2026-11-16T02:00:00Z"
    future_approved_universe.pop("universe_ref")
    future_approved_universe["universe_ref"] = required_assessment._digest(
        future_approved_universe
    )
    new032 = required_assessment.assess_required_obligations(
        universe=future_approved_universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
    )
    assert new032["status"] == "blocked"
    assert "profile_not_yet_approved" in new032["verification"]["authority"]["reasons"]

    # NEW-026: Serialized passed assessment with tampered future authority time fails validate_assessment.
    valid_universe = make_universe(
        profile,
        expected,
        [check_obligation("o/tach", [entry["expected_check_ref"]])],
    )
    passed = required_assessment.assess_required_obligations(
        universe=valid_universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=adm,
    )
    assert passed["status"] == "passed"
    for field in ("approved_at", "effective_at", "evaluated_at"):
        tampered = copy.deepcopy(passed)
        tampered["inputs"]["authority"][field] = "2026-11-16T09:00:00+00:00"
        tampered.pop("assessment_ref")
        tampered["assessment_ref"] = required_assessment._digest(tampered)
        with pytest.raises(
            required_assessment.RequiredAssessmentError,
            match="assessment_verification_inconsistent",
        ):
            required_assessment.validate_assessment(tampered)


def _prerequisite_e2e_chain(
    *,
    prereq_status="passed",
    with_prereq_receipt=True,
    prereq_issuer=JOB_ISSUER_REF,
    prereq_attempt=ATTEMPT_REF,
    consumed_id=None,
    sibling_required=False,
    sibling_routed=False,
):
    """Build real #66-B2 -> #66-C -> #63 T1-a -> Projection -> #61 R1 prerequisite chain."""
    checks_decl = ["tach", "docs"] if sibling_required else ["tach"]
    obs_decl = [{"obligation_ref": "o/tach", "check_names": ["tach"]}]
    if sibling_required:
        obs_decl.append({"obligation_ref": "o/docs", "check_names": ["docs"]})
    profile = make_profile(declared_checks=checks_decl, obligations=obs_decl)
    prereq_rule = check_contract.rule_ref("docs", 1, digest="a" * 64)
    prereq_res = check_contract.native_result(
        check_contract.definition_for("docs"),
        source=copy.deepcopy(SOURCE),
        status=prereq_status,
        result_origin="host",
        result_instance="prereq-inv",
        native_exit_code=0 if prereq_status == "passed" else 1,
        evidence={"stdout": "docs/guide.md"},
        rule_ref=copy.deepcopy(prereq_rule),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("git/ls-files"),
    )
    prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "docs-inventory",
                "status": prereq_status,
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [prereq_res],
            }
        ],
    }
    prereq_report_ref = report_ref_for(prereq_report)
    prereq_job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/prereq",
        "run_ref": RUN_REF,
        "attempt_ref": prereq_attempt,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(prereq_report_ref),
        "issuer_ref": copy.deepcopy(prereq_issuer),
        "verification_status": "upstream_verified",
    }
    prereq_input = [
        {
            "kind": "check_result",
            "result_id": consumed_id or prereq_res["result_id"],
        }
    ]
    tach_entry = make_entry(
        "tach",
        required_by=("o/tach",),
        rule_ref=RULE_TACH,
    )
    tach_entry["input_refs"] = prereq_input
    tach_entry["expected_check_ref"] = expected_checks.entry_identity(tach_entry)
    entries = [tach_entry]
    obligations = [check_obligation("o/tach", [tach_entry["expected_check_ref"]])]
    docs_entry = None
    if sibling_required:
        docs_entry = make_entry("docs", required_by=("o/docs",), rule_ref=prereq_rule)
        entries.append(docs_entry)
        obligations.append(
            {
                **check_obligation("o/docs", [docs_entry["expected_check_ref"]]),
                "check_names": ["docs"],
            }
        )
    expected = make_projection(profile, entries)
    universe = make_universe(profile, expected, obligations)
    tach_res = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    tach_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "tach",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [tach_res],
            }
        ],
    }
    tach_report_ref = report_ref_for(tach_report)
    tach_job_receipt = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(tach_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    routing = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "job_refs": ["job/release"],
            "job_instances": [
                {
                    "job_ref": "job/release",
                    "run_ref": RUN_REF,
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "attempt_eligibility": "eligible",
                    "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                    "report_ref": copy.deepcopy(tach_report_ref),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None,
        }
    ]
    resolutions = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(RULE_TACH),
            "source_ref": copy.deepcopy(SOURCE),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            "input_refs": copy.deepcopy(prereq_input),
        }
    ]
    observations = [
        {
            "job_ref": "job/release",
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": RUNNER_REF,
            "report": tach_report,
            "report_ref": copy.deepcopy(tach_report_ref),
            "native_results": [tach_res],
            "job_receipt": copy.deepcopy(tach_job_receipt),
        }
    ]
    if sibling_required and docs_entry is not None and sibling_routed:
        routing.append(
            {
                "expected_check_ref": docs_entry["expected_check_ref"],
                "job_refs": ["job/prereq"],
                "job_instances": [
                    {
                        "job_ref": "job/prereq",
                        "run_ref": RUN_REF,
                        "attempt_ref": prereq_attempt,
                        "runner_ref": RUNNER_REF,
                        "attempt_eligibility": "eligible",
                        "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                        "report_ref": copy.deepcopy(prereq_report_ref),
                    }
                ],
                "mapping_status": "routed",
                "scheduler_ref": {"name": "controlled", "version": "1"},
                "effective_config_ref": {"name": "fixture", "version": "1"},
                "reason": None,
            }
        )
        resolutions.append(
            {
                "expected_check_ref": docs_entry["expected_check_ref"],
                "rule_ref": copy.deepcopy(prereq_rule),
                "source_ref": copy.deepcopy(SOURCE),
                "baseline_ref": None,
                "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
                "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            }
        )
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=routing,
        resolutions=resolutions,
        observations=observations,
    )
    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": tach_entry["check_id"],
                "definition_version": tach_entry["definition_version"],
                **IMPLEMENTATION,
            },
            {
                "check_id": check_contract.definition_for("docs").check_id,
                "definition_version": check_contract.definition_for(
                    "docs"
                ).definition_version,
                **IMPLEMENTATION,
            },
        ],
    }
    job_receipts = [tach_job_receipt]
    if with_prereq_receipt:
        job_receipts.append(prereq_job_receipt)
    t1 = admission.admit_evidence(
        expected,
        receipt,
        reports=[tach_report, prereq_report],
        job_receipts=job_receipts,
        policy=policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=resolutions,
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    proj = admission.project_t1_t2_gate_admission(
        t1,
        expected=expected,
        evaluation=required_assessment._projection_evaluation(
            required_assessment._validate_universe(universe)
        ),
        current_authorization=_df02_current_authorization(),
        source_authority=df02_source_authority(t1, universe),
        receipt=receipt,
        contract_sample=True,
    )
    r1 = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    return t1, proj, r1, tach_entry, docs_entry, prereq_res["result_id"]


def test_new014_prerequisite_trust_closure_across_t1_projection_and_r1():
    # 1. Authenticated prerequisite PASS -> T1-a, Projection, and R1 all pass.
    t1, proj, r1, tach_entry, _, prereq_id = _prerequisite_e2e_chain(
        prereq_status="passed"
    )
    assert t1["status"] == "admitted"
    assert t1["remaining_work"] == []
    key = f"{proj['scope_id']}/{tach_entry['expected_check_ref']}"
    assert proj["accepted_coverage_by_instance"][key]["admission_status"] == "admitted"
    assert (
        prereq_id in proj["accepted_coverage_by_instance"][key]["nonselected_origins"]
    )
    assert proj["authenticated_failures_by_instance"] == {}
    assert r1["status"] == "passed"
    assert check_row(r1, tach_entry)["status"] == "satisfied"
    required_assessment.validate_assessment(r1)

    # 2. Unauthenticated prerequisite PASS (no job_receipt, or untrusted issuer)
    #    cannot satisfy dependency -> blocked across T1-a, Projection, R1.
    for scenario, expected_reason in (
        ({"with_prereq_receipt": False}, "prerequisite_job_receipt_missing"),
        (
            {
                "prereq_issuer": {
                    "name": "untrusted-observer",
                    "version": "1",
                    "sha256": "9" * 64,
                }
            },
            "prerequisite_authority_rejected",
        ),
    ):
        t1_u, proj_u, r1_u, tach_u, _, _ = _prerequisite_e2e_chain(
            prereq_status="passed", **scenario
        )
        key_u = f"{proj_u['scope_id']}/{tach_u['expected_check_ref']}"
        assert t1_u["entries"][0]["admitted"] is False
        assert expected_reason in t1_u["entries"][0]["reasons"]
        assert (
            proj_u["accepted_coverage_by_instance"][key_u]["admission_status"]
            == "unverified"
        )
        assert proj_u["remaining_work"][0]["reason"] == expected_reason
        assert r1_u["status"] == "blocked"
        assert check_row(r1_u, tach_u)["status"] == "unverified"
        required_assessment.validate_assessment(r1_u)

    # 3. Authenticated prerequisite FAIL -> T1-a unsatisfied, Projection emits failure, R1 unmet.
    t1_f, proj_f, r1_f, tach_f, _, failed_prereq_id = _prerequisite_e2e_chain(
        prereq_status="failed"
    )
    key_f = f"{proj_f['scope_id']}/{tach_f['expected_check_ref']}"
    assert t1_f["entries"][0]["admitted"] is False
    assert t1_f["entries"][0]["status"] == "unsatisfied"
    assert "prerequisite_result_failed" in t1_f["entries"][0]["reasons"]
    assert any(
        item["result_id"] == failed_prereq_id
        for item in proj_f["authenticated_failures_by_instance"].get(key_f, [])
    )
    assert r1_f["status"] == "blocked"
    f_row = check_row(r1_f, tach_f)
    assert f_row["status"] == "unmet"
    assert any(
        item["result_id"] == failed_prereq_id
        for item in f_row["authenticated_failures"]
    )
    required_assessment.validate_assessment(r1_f)

    # 4. Result ID / Attempt scope mismatch -> T1-a, Projection, R1 stay blocked.
    for scenario, expected_reason in (
        ({"consumed_id": "sha256:" + "0" * 64}, "prerequisite_result_missing"),
        ({"prereq_attempt": "attempt/0"}, "prerequisite_result_scope_mismatch"),
    ):
        t1_m, proj_m, r1_m, tach_m, _, _ = _prerequisite_e2e_chain(**scenario)
        key_m = f"{proj_m['scope_id']}/{tach_m['expected_check_ref']}"
        assert t1_m["entries"][0]["admitted"] is False
        assert expected_reason in t1_m["entries"][0]["reasons"]
        assert (
            proj_m["accepted_coverage_by_instance"][key_m]["admission_status"]
            == "unverified"
        )
        assert r1_m["status"] == "blocked"
        assert check_row(r1_m, tach_m)["status"] == "unverified"
        required_assessment.validate_assessment(r1_m)

    # 5. Independent Required sibling check (`docs`) without routing/reconciliation
    #    cannot be silently satisfied via attached Report: tach is satisfied while
    #    docs remains unverified / remaining_work and R1 blocks.
    t1_s, proj_s, r1_s, tach_s, docs_s, _ = _prerequisite_e2e_chain(
        sibling_required=True, sibling_routed=False
    )
    assert docs_s is not None
    by_name = {item["name"]: item for item in t1_s["entries"]}
    assert by_name["tach"]["admitted"] is True
    assert by_name["docs"]["admitted"] is False
    assert [r["expected_check_ref"] for r in t1_s["remaining_work"]] == [
        docs_s["expected_check_ref"]
    ]
    docs_key = f"{proj_s['scope_id']}/{docs_s['expected_check_ref']}"
    assert (
        proj_s["accepted_coverage_by_instance"][docs_key]["admission_status"]
        == "unverified"
    )
    assert r1_s["status"] == "blocked"
    assert check_row(r1_s, tach_s)["status"] == "satisfied"
    assert check_row(r1_s, docs_s)["status"] == "unverified"
    required_assessment.validate_assessment(r1_s)


def test_new014_p2a_p2b_multi_receipt_conflict_and_cross_source_across_r1():
    profile = make_profile(
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )
    prereq_rule = check_contract.rule_ref("docs", 1, digest="a" * 64)
    prereq_src = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="a" * 64,
        verified_scope=["docs/guide.md"],
        scope_kind="check_input_closure",
    )
    dep_src = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="dagger_directory",
        head_commit="2" * 40,
        content_digest="b" * 64,
        verified_scope=["src/app.py", "tach.toml"],
        scope_kind="check_input_closure",
    )
    prereq_res = check_contract.native_result(
        check_contract.definition_for("docs"),
        source=prereq_src,
        status="passed",
        result_origin="host",
        result_instance="prereq-inv",
        native_exit_code=0,
        evidence={"stdout": "docs/guide.md"},
        rule_ref=copy.deepcopy(prereq_rule),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("git/ls-files"),
    )
    prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "docs-inventory",
                "status": "passed",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [prereq_res],
            }
        ],
    }
    prereq_report_ref = report_ref_for(prereq_report)
    prereq_input = [{"kind": "check_result", "result_id": prereq_res["result_id"]}]
    tach_entry = make_entry(
        "tach", required_by=("o/tach",), rule_ref=RULE_TACH, source=dep_src
    )
    tach_entry["input_refs"] = prereq_input
    tach_entry["expected_check_ref"] = expected_checks.entry_identity(tach_entry)
    expected = make_projection(profile, [tach_entry], source=dep_src)
    obligations = [check_obligation("o/tach", [tach_entry["expected_check_ref"]])]
    universe = make_universe(profile, expected, obligations)
    tach_res = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(dep_src),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    tach_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "tach",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [tach_res],
            }
        ],
    }
    tach_report_ref = report_ref_for(tach_report)
    tach_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(tach_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    routing = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "job_refs": ["job/release"],
            "job_instances": [
                {
                    "job_ref": "job/release",
                    "run_ref": RUN_REF,
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "attempt_eligibility": "eligible",
                    "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                    "report_ref": copy.deepcopy(tach_report_ref),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None,
        }
    ]
    resolutions = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(RULE_TACH),
            "source_ref": copy.deepcopy(dep_src),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            "input_refs": copy.deepcopy(prereq_input),
        }
    ]
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=routing,
        resolutions=resolutions,
        observations=[
            {
                "job_ref": "job/release",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": tach_report,
                "report_ref": copy.deepcopy(tach_report_ref),
                "native_results": [tach_res],
                "job_receipt": copy.deepcopy(tach_jr),
            }
        ],
    )
    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": tach_entry["check_id"],
                "definition_version": tach_entry["definition_version"],
                **IMPLEMENTATION,
            },
            {
                "check_id": check_contract.definition_for("docs").check_id,
                "definition_version": check_contract.definition_for(
                    "docs"
                ).definition_version,
                **IMPLEMENTATION,
            },
        ],
    }

    def run_with(extra_receipts):
        t1 = admission.admit_evidence(
            expected,
            receipt,
            reports=[tach_report, prereq_report],
            job_receipts=[tach_jr, *extra_receipts],
            policy=policy,
            authority=lambda ctx: (
                ctx["issuer_ref"] == JOB_ISSUER_REF
                and ctx["implementation"] == IMPLEMENTATION
            ),
            resolutions=resolutions,
            resolution_authority=lambda ctx: (
                ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
            ),
        )
        proj = admission.project_t1_t2_gate_admission(
            t1,
            expected=expected,
            evaluation=required_assessment._projection_evaluation(
                required_assessment._validate_universe(universe)
            ),
            current_authorization=_df02_current_authorization(),
            source_authority=df02_source_authority(t1, universe),
            receipt=receipt,
            contract_sample=True,
        )
        r1 = _assess(
            t1,
            universe,
            expected,
            receipt,
            authority=df02_source_authority(t1, universe),
        )
        return t1, proj, r1

    base_prereq_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/prereq-match",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(prereq_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
        "scope_id": expected["scope_id"],
    }
    wrong_scope_jr = {
        **base_prereq_jr,
        "job_ref": "job/prereq-000",
        "scope_id": "sha256:" + "0" * 64,
    }
    # Swapped order with wrong-scope receipt + valid cross-Check source_ref -> PASSES end-to-end.
    key = f"{expected['scope_id']}/{tach_entry['expected_check_ref']}"
    for ordered in ([wrong_scope_jr, base_prereq_jr], [base_prereq_jr, wrong_scope_jr]):
        t1_ok, proj_ok, r1_ok = run_with(ordered)
        assert t1_ok["status"] == "admitted"
        assert (
            proj_ok["accepted_coverage_by_instance"][key]["admission_status"]
            == "admitted"
        )
        assert r1_ok["status"] == "passed"
        required_assessment.validate_assessment(r1_ok)

    # #66-C-compatible duplicate observation (two distinct job_refs observing
    # the exact same Report, Issuer, Run, Attempt, Runner, and attribution)
    # is allowed with preserved multi-job origin tracing regardless of order.
    dup_jr_a = {
        **base_prereq_jr,
        "job_ref": "job/prereq-alpha",
        "invocation_ref": "inv/1",
    }
    dup_jr_b = {
        **base_prereq_jr,
        "job_ref": "job/prereq-beta",
        "invocation_ref": "inv/1",
    }
    expected_dup_refs = sorted(
        reconciliation._digest(doc) for doc in (dup_jr_a, dup_jr_b)
    )
    for ordered in ([dup_jr_a, dup_jr_b], [dup_jr_b, dup_jr_a]):
        t1_d, proj_d, r1_d = run_with(ordered)
        assert t1_d["status"] == "admitted"
        assert (
            proj_d["accepted_coverage_by_instance"][key]["admission_status"]
            == "admitted"
        )
        origin = proj_d["accepted_coverage_by_instance"][key]["nonselected_origins"][
            prereq_res["result_id"]
        ]
        assert origin["duplicate_observation"] is True
        assert origin["observed_job_receipt_refs"] == expected_dup_refs
        assert origin["observed_job_refs"] == ["job/prereq-alpha", "job/prereq-beta"]
        assert r1_d["status"] == "passed"
        required_assessment.validate_assessment(r1_d)

    # Genuine attribution conflict (e.g. different invocation_ref) stays blocked
    # across T1-a / Projection / R1 regardless of input ordering.
    conflict_jr_a = {
        **base_prereq_jr,
        "job_ref": "job/prereq-one",
        "invocation_ref": "inv/1",
    }
    conflict_jr_b = {
        **base_prereq_jr,
        "job_ref": "job/prereq-two",
        "invocation_ref": "inv/2",
    }
    for ordered in ([conflict_jr_a, conflict_jr_b], [conflict_jr_b, conflict_jr_a]):
        t1_c, proj_c, r1_c = run_with(ordered)
        assert t1_c["entries"][0]["admitted"] is False
        assert "prerequisite_result_conflict" in t1_c["entries"][0]["reasons"]
        assert (
            proj_c["accepted_coverage_by_instance"][key]["admission_status"]
            == "unverified"
        )
        assert proj_c["remaining_work"][0]["reason"] == "prerequisite_result_conflict"
        assert r1_c["status"] == "blocked"
        assert check_row(r1_c, tach_entry)["status"] == "unverified"
        required_assessment.validate_assessment(r1_c)


def _overlap_e2e_chain(
    *, prereq_paths, dep_paths, dep_extra_inputs=(), dep_artifact_closures=None
):
    profile = make_profile(
        declared_checks=["tach"],
        obligations=[{"obligation_ref": "o/tach", "check_names": ["tach"]}],
    )

    def make_bound(paths_dict, *, actual):
        canonical = {k: v for k, v in sorted(paths_dict.items())}
        digest = reconciliation._digest(canonical).removeprefix("sha256:")
        src = check_contract.source_ref(
            "worktree",
            declared_target_tree="3" * 40,
            actual_execution_source=actual,
            head_commit="2" * 40,
            content_digest=digest,
            verified_scope=sorted(canonical),
            scope_kind="check_input_closure",
        )
        bind = {"algorithm": "sha256-paths", "digest": digest, "paths": canonical}
        return src, bind

    prereq_src, prereq_bind = make_bound(prereq_paths, actual="worktree")
    dep_src, dep_bind = make_bound(dep_paths, actual="dagger_directory")
    prereq_rule = check_contract.rule_ref("docs", 1, digest="a" * 64)
    prereq_res = check_contract.native_result(
        check_contract.definition_for("docs"),
        source=prereq_src,
        status="passed",
        result_origin="host",
        result_instance="prereq-inv",
        native_exit_code=0,
        evidence={"stdout": "docs/shared.md"},
        rule_ref=copy.deepcopy(prereq_rule),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("git/ls-files"),
    )
    prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "docs-inventory",
                "status": "passed",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "source_content_binding": prereq_bind,
                "native_results": [prereq_res],
            }
        ],
    }
    prereq_report_ref = report_ref_for(prereq_report)
    prereq_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/prereq",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(prereq_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    prereq_input = [
        {"kind": "check_result", "result_id": prereq_res["result_id"]},
        *[copy.deepcopy(item) for item in dep_extra_inputs],
    ]
    tach_entry = make_entry(
        "tach", required_by=("o/tach",), rule_ref=RULE_TACH, source=dep_src
    )
    tach_entry["input_refs"] = prereq_input
    tach_entry["expected_check_ref"] = expected_checks.entry_identity(tach_entry)
    expected = make_projection(profile, [tach_entry], source=dep_src)
    obligations = [check_obligation("o/tach", [tach_entry["expected_check_ref"]])]
    universe = make_universe(profile, expected, obligations)
    tach_res = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(dep_src),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    tach_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "tach",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "source_content_binding": dep_bind,
                "native_results": [tach_res],
            }
        ],
    }
    if dep_artifact_closures is not None:
        tach_report["artifact_closure"] = copy.deepcopy(dep_artifact_closures)
    tach_report_ref = report_ref_for(tach_report)
    tach_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/release",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(tach_report_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    resolutions = [
        {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(RULE_TACH),
            "source_ref": copy.deepcopy(dep_src),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            "input_refs": copy.deepcopy(prereq_input),
        }
    ]
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=[
            {
                "expected_check_ref": tach_entry["expected_check_ref"],
                "job_refs": ["job/release"],
                "job_instances": [
                    {
                        "job_ref": "job/release",
                        "run_ref": RUN_REF,
                        "attempt_ref": ATTEMPT_REF,
                        "runner_ref": RUNNER_REF,
                        "attempt_eligibility": "eligible",
                        "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                        "report_ref": copy.deepcopy(tach_report_ref),
                    }
                ],
                "mapping_status": "routed",
                "scheduler_ref": {"name": "controlled", "version": "1"},
                "effective_config_ref": {"name": "fixture", "version": "1"},
                "reason": None,
            }
        ],
        resolutions=resolutions,
        observations=[
            {
                "job_ref": "job/release",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": tach_report,
                "report_ref": copy.deepcopy(tach_report_ref),
                "native_results": [tach_res],
                "job_receipt": copy.deepcopy(tach_jr),
            }
        ],
    )
    policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": [
            {
                "check_id": tach_entry["check_id"],
                "definition_version": tach_entry["definition_version"],
                **IMPLEMENTATION,
            },
            {
                "check_id": check_contract.definition_for("docs").check_id,
                "definition_version": check_contract.definition_for(
                    "docs"
                ).definition_version,
                **IMPLEMENTATION,
            },
        ],
    }
    t1 = admission.admit_evidence(
        expected,
        receipt,
        reports=[tach_report, prereq_report],
        job_receipts=[tach_jr, prereq_jr],
        policy=policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=resolutions,
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    proj = admission.project_t1_t2_gate_admission(
        t1,
        expected=expected,
        evaluation=required_assessment._projection_evaluation(
            required_assessment._validate_universe(universe)
        ),
        current_authorization=_df02_current_authorization(),
        source_authority=df02_source_authority(t1, universe),
        receipt=receipt,
        contract_sample=True,
    )
    r1 = _assess(
        t1,
        universe,
        expected,
        receipt,
        authority=df02_source_authority(t1, universe),
    )
    return t1, proj, r1, expected["scope_id"], tach_entry


def test_new014_p1_overlapping_path_consistency_and_generated_overlay_across_r1():
    shared = "4" * 64
    drifted = "5" * 64
    gen_old = "6" * 64
    gen_new = "7" * 64

    # 1. Overlapping path matches + unrelated non-overlapping differs -> PASS across T1-a/Proj/R1.
    t1_ok, proj_ok, r1_ok, sid_ok, e_ok = _overlap_e2e_chain(
        prereq_paths={
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared,
            "docs/only.md": "a" * 64,
        },
        dep_paths={
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared,
            "src/app.py": "b" * 64,
        },
    )
    key_ok = f"{sid_ok}/{e_ok['expected_check_ref']}"
    assert t1_ok["status"] == "admitted"
    assert (
        proj_ok["accepted_coverage_by_instance"][key_ok]["admission_status"]
        == "admitted"
    )
    assert r1_ok["status"] == "passed"

    # 2. Overlapping `docs/shared.md` drifted (even with unrelated generated_input) -> BLOCKED across R1.
    for extra in (
        (),
        (
            {
                "kind": "generated_input",
                "input_kind": "file",
                "path": "docs/unrelated.md",
                "sha256": gen_new,
            },
        ),
    ):
        t1_b, proj_b, r1_b, sid_b, e_b = _overlap_e2e_chain(
            prereq_paths={
                "ci-hygiene.toml": "1" * 64,
                "docs/shared.md": shared,
                "docs/only.md": "a" * 64,
            },
            dep_paths={
                "ci-hygiene.toml": "1" * 64,
                "docs/shared.md": drifted,
                "src/app.py": "b" * 64,
            },
            dep_extra_inputs=extra,
        )
        key_b = f"{sid_b}/{e_b['expected_check_ref']}"
        assert t1_b["entries"][0]["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in t1_b["entries"][0]["reasons"]
        assert (
            proj_b["accepted_coverage_by_instance"][key_b]["admission_status"]
            == "unverified"
        )
        assert (
            proj_b["remaining_work"][0]["reason"]
            == "prerequisite_result_scope_mismatch"
        )
        assert r1_b["status"] == "blocked"
        assert check_row(r1_b, e_b)["status"] == "unverified"

    # 3. Genuine Generated Overlay covering exact divergent overlapping file -> PASS across R1.
    t1_g, proj_g, r1_g, sid_g, e_g = _overlap_e2e_chain(
        prereq_paths={
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared,
            "docs/gen.md": gen_old,
        },
        dep_paths={
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared,
            "docs/gen.md": gen_new,
            "src/app.py": "b" * 64,
        },
        dep_extra_inputs=(
            {
                "kind": "generated_input",
                "input_kind": "file",
                "path": "docs/gen.md",
                "sha256": gen_new,
            },
        ),
    )
    key_g = f"{sid_g}/{e_g['expected_check_ref']}"
    assert t1_g["status"] == "admitted"
    assert (
        proj_g["accepted_coverage_by_instance"][key_g]["admission_status"] == "admitted"
    )
    assert r1_g["status"] == "passed"
    required_assessment.validate_assessment(r1_g)


def test_new014_p1_directory_overlay_member_proof_across_r1(tmp_path):
    # Real execution.build_consumer_view + evaluate_edge + generated_input_refs for
    # a Directory artifact `docs/` containing only `docs/generated.md`.
    base_repo = tmp_path / "repo"
    (base_repo / "docs").mkdir(parents=True)
    (base_repo / "src").mkdir(parents=True)
    shared_path = base_repo / "docs" / "shared.md"
    only_path = base_repo / "docs" / "only.md"
    cfg_path = base_repo / "ci-hygiene.toml"
    app_path = base_repo / "src" / "app.py"
    shared_path.write_text("shared v1\n", encoding="utf-8")
    only_path.write_text("only docs\n", encoding="utf-8")
    cfg_path.write_text("strict = true\n", encoding="utf-8")
    app_path.write_text("X = 1\n", encoding="utf-8")

    shared_digest = check_contract.file_digest(shared_path)
    only_digest = check_contract.file_digest(only_path)
    cfg_digest = check_contract.file_digest(cfg_path)
    app_digest = check_contract.file_digest(app_path)

    art_dir_only = tmp_path / "art-gen-only"
    (art_dir_only / "docs").mkdir(parents=True)
    gen_file = art_dir_only / "docs" / "generated.md"
    gen_file.write_text("# generated guide\n", encoding="utf-8")
    dir_only_sha = execution.artifact_directory_id(art_dir_only / "docs")
    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "dependency_kind": "data",
        "requires_pass": True,
        "output_ref": {"kind": "directory", "path": "docs", "sha256": dir_only_sha},
    }
    ok_edge, reason_edge, closure_only = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_dir_only
    )
    assert ok_edge is True and reason_edge is None
    temp_only, consumer_only = execution.build_consumer_view(
        base_repo, [(art_dir_only, "docs", "directory")]
    )
    try:
        gen_digest = check_contract.file_digest(consumer_only / "docs" / "generated.md")
        consumer_only_shared_digest = check_contract.file_digest(
            consumer_only / "docs" / "shared.md"
        )
    finally:
        temp_only.cleanup()
    assert closure_only["materialized_file_digests"] == {
        "docs/generated.md": gen_digest
    }
    dir_refs_only = execution.generated_input_refs(
        [closure_only], {"kind": "check", "name": "tach"}
    )

    prereq_base = {
        "ci-hygiene.toml": cfg_digest,
        "docs/shared.md": shared_digest,
        "docs/only.md": only_digest,
    }

    # 1. Consumer docs/shared.md drifted while Producer docs/ ONLY materialized
    #    docs/generated.md -> docs/shared.md stays uncovered and BLOCKS R1.
    drifted_shared = tmp_path / "drifted.md"
    drifted_shared.write_text("shared drifted!\n", encoding="utf-8")
    drifted_digest = check_contract.file_digest(drifted_shared)
    t1_d, proj_d, r1_d, sid_d, e_d = _overlap_e2e_chain(
        prereq_paths=prereq_base,
        dep_paths={
            "ci-hygiene.toml": cfg_digest,
            "docs/shared.md": drifted_digest,
            "docs/generated.md": gen_digest,
            "src/app.py": app_digest,
        },
        dep_extra_inputs=dir_refs_only,
        dep_artifact_closures=[closure_only],
    )
    key_d = f"{sid_d}/{e_d['expected_check_ref']}"
    assert t1_d["entries"][0]["admitted"] is False
    assert "prerequisite_result_scope_mismatch" in t1_d["entries"][0]["reasons"]
    assert (
        proj_d["accepted_coverage_by_instance"][key_d]["admission_status"]
        == "unverified"
    )
    assert proj_d["remaining_work"][0]["reason"] == "prerequisite_result_scope_mismatch"
    assert r1_d["status"] == "blocked"
    assert check_row(r1_d, e_d)["status"] == "unverified"

    # 2. Same real consumer_view where docs/shared.md is unchanged -> PASSES across R1.
    t1_ok, proj_ok, r1_ok, sid_ok, e_ok = _overlap_e2e_chain(
        prereq_paths=prereq_base,
        dep_paths={
            "ci-hygiene.toml": cfg_digest,
            "docs/shared.md": consumer_only_shared_digest,
            "docs/generated.md": gen_digest,
            "src/app.py": app_digest,
        },
        dep_extra_inputs=dir_refs_only,
        dep_artifact_closures=[closure_only],
    )
    key_ok = f"{sid_ok}/{e_ok['expected_check_ref']}"
    assert t1_ok["status"] == "admitted"
    assert (
        proj_ok["accepted_coverage_by_instance"][key_ok]["admission_status"]
        == "admitted"
    )
    assert r1_ok["status"] == "passed"
    required_assessment.validate_assessment(r1_ok)

    # 3. Producer directory docs/ genuinely overwrites docs/shared.md -> real
    #    evaluate_edge() + build_consumer_view() emits member digests -> PASSES R1.
    art_dir_over = tmp_path / "art-over"
    (art_dir_over / "docs").mkdir(parents=True)
    (art_dir_over / "docs" / "generated.md").write_text(
        "# generated guide\n", encoding="utf-8"
    )
    (art_dir_over / "docs" / "shared.md").write_text(
        "generated shared replacement\n", encoding="utf-8"
    )
    dir_over_sha = execution.artifact_directory_id(art_dir_over / "docs")
    ok_over, _, closure_over = execution.evaluate_edge(
        {
            **edge,
            "output_ref": {"kind": "directory", "path": "docs", "sha256": dir_over_sha},
        },
        {"status": "passed"},
        artifact_root=art_dir_over,
    )
    assert ok_over is True
    temp_over, consumer_over = execution.build_consumer_view(
        base_repo, [(art_dir_over, "docs", "directory")]
    )
    try:
        new_shared_digest = check_contract.file_digest(
            consumer_over / "docs" / "shared.md"
        )
    finally:
        temp_over.cleanup()
    assert new_shared_digest != shared_digest
    dir_refs_over = execution.generated_input_refs(
        [closure_over], {"kind": "check", "name": "tach"}
    )
    t1_ov, proj_ov, r1_ov, sid_ov, e_ov = _overlap_e2e_chain(
        prereq_paths=prereq_base,
        dep_paths={
            "ci-hygiene.toml": cfg_digest,
            "docs/shared.md": new_shared_digest,
            "docs/generated.md": gen_digest,
            "src/app.py": app_digest,
        },
        dep_extra_inputs=dir_refs_over,
        dep_artifact_closures=[closure_over],
    )
    key_ov = f"{sid_ov}/{e_ov['expected_check_ref']}"
    assert t1_ov["status"] == "admitted"
    assert (
        proj_ov["accepted_coverage_by_instance"][key_ov]["admission_status"]
        == "admitted"
    )
    assert r1_ov["status"] == "passed"
    required_assessment.validate_assessment(r1_ov)

    # 4. Valid directory sha256 WITHOUT verified member proof or with verified=False /
    #    wrong member digest MUST still fail closed across R1.
    unproven_closures = [
        None,
        [{**closure_over, "verified": False}],
        [
            {
                **closure_over,
                "materialized_file_digests": {"docs/generated.md": gen_digest},
            }
        ],
        [
            {
                **closure_over,
                "materialized_file_digests": {
                    "docs/generated.md": gen_digest,
                    "docs/shared.md": "0" * 64,
                },
            }
        ],
    ]
    for bad_closures in unproven_closures:
        t1_b, proj_b, r1_b, sid_b, e_b = _overlap_e2e_chain(
            prereq_paths=prereq_base,
            dep_paths={
                "ci-hygiene.toml": cfg_digest,
                "docs/shared.md": new_shared_digest,
                "docs/generated.md": gen_digest,
                "src/app.py": app_digest,
            },
            dep_extra_inputs=dir_refs_over,
            dep_artifact_closures=bad_closures,
        )
        key_b = f"{sid_b}/{e_b['expected_check_ref']}"
        assert t1_b["entries"][0]["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in t1_b["entries"][0]["reasons"]
        assert (
            proj_b["accepted_coverage_by_instance"][key_b]["admission_status"]
            == "unverified"
        )
        assert r1_b["status"] == "blocked"
        required_assessment.validate_assessment(r1_b)


def _two_check_actions_world(
    *,
    tach_run2_status="passed",
    vulture_run2_executed=False,
    vulture_run2_status="passed",
    tach_hist_source=None,
):
    """Build a realistic two-Actions-Run fixture (Run 1 historical + Run 2 current)."""
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="e" * 64)
    profile = make_profile(
        declared_checks=["tach", "vulture"],
        obligations=[
            {"obligation_ref": "o/tach", "check_names": ["tach"]},
            {"obligation_ref": "o/vulture", "check_names": ["vulture"]},
        ],
    )
    e_tach = make_entry("tach", required_by=("o/tach",), rule_ref=RULE_TACH)
    e_vult = make_entry("vulture", required_by=("o/vulture",), rule_ref=rule_vulture)
    expected = make_projection(profile, [e_tach, e_vult])
    universe = make_universe(
        profile,
        expected,
        [
            check_obligation("o/tach", [e_tach["expected_check_ref"]]),
            check_obligation("o/vulture", [e_vult["expected_check_ref"]]),
        ],
    )
    profile_sha = expected["effective_profile"]["profile_sha256"]
    auth = {**_df02_current_authorization(), "profile_sha256": profile_sha}

    # Run 1 (historical Actions Run) produced verified native results for both checks.
    hist_tach_src = tach_hist_source or check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        content_digest="f" * 64,
        verified_scope=["src/engineering_ci/x.py"],
        scope_kind="check_input_closure",
    )
    r1_tach = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(hist_tach_src),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-tach",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(e_tach["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_vult = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vulture",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(rule_vulture),
        input_refs=copy.deepcopy(e_vult["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    proof_t = pre_proof_for(e_tach, source=SOURCE)
    proof_t["scope_id"] = expected["scope_id"]
    proof_v = pre_proof_for(e_vult, source=SOURCE)
    proof_v["scope_id"] = expected["scope_id"]
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    t2_adm = admission.admit_historical_reuse(
        expected,
        pre_execution_proofs=[proof_t, proof_v],
        historical_candidates=[
            historical_candidate(
                e_tach,
                r1_tach,
                historical_scope_id="sha256:run-1",
                implementation=IMPLEMENTATION,
            ),
            historical_candidate(
                e_vult,
                r1_vult,
                historical_scope_id="sha256:run-1",
                implementation=IMPLEMENTATION,
            ),
        ],
        reuse_policy=reuse_pol,
        current_authorization=auth,
        historical_origin_authority=lambda _ctx: True,
        pre_execution_authority=lambda _ctx: True,
        authorization_authority=lambda _ctx: True,
    )

    # Run 2 (current Actions Run) executes tach (and optionally vulture).
    r2_tach = native_result(e_tach, status=tach_run2_status)
    r2_results = [r2_tach]
    if vulture_run2_executed:
        r2_vult = check_contract.native_result(
            vulture_def,
            source=copy.deepcopy(SOURCE),
            status=vulture_run2_status,
            result_origin="host",
            result_instance="actions-run-2-vulture",
            native_exit_code=0 if vulture_run2_status == "passed" else 1,
            evidence={"stdout": "ok" if vulture_run2_status == "passed" else "fail"},
            rule_ref=copy.deepcopy(rule_vulture),
            input_refs=copy.deepcopy(e_vult["input_refs"]),
            runner_ref=RUNNER_REF,
            profile_ref=copy.deepcopy(PROFILE_REF),
            tool=check_contract.tool_ref("vulture/dead-code"),
        )
        r2_results.append(r2_vult)
    r2_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "actions-run-2",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": r2_results,
            }
        ],
    }
    r2_rep_ref = report_ref_for(r2_report)
    r2_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/actions-run-2",
        "run_ref": "run/actions-2",
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(r2_rep_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    r2_obs = {
        "job_ref": r2_jr["job_ref"],
        "run_ref": r2_jr["run_ref"],
        "attempt_ref": r2_jr["attempt_ref"],
        "runner_ref": r2_jr["runner_ref"],
        "report": r2_report,
        "report_ref": copy.deepcopy(r2_rep_ref),
        "native_results": r2_results,
        "job_receipt": copy.deepcopy(r2_jr),
    }
    r2_routes = [
        {
            "expected_check_ref": e_tach["expected_check_ref"],
            "job_refs": ["job/actions-run-2"],
            "job_instances": [
                {
                    "job_ref": "job/actions-run-2",
                    "run_ref": "run/actions-2",
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "attempt_eligibility": "eligible",
                    "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                    "report_ref": copy.deepcopy(r2_rep_ref),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None,
        },
        {
            "expected_check_ref": e_vult["expected_check_ref"],
            "job_refs": ["job/actions-run-2"] if vulture_run2_executed else [],
            "job_instances": (
                [
                    {
                        "job_ref": "job/actions-run-2",
                        "run_ref": "run/actions-2",
                        "attempt_ref": ATTEMPT_REF,
                        "runner_ref": RUNNER_REF,
                        "attempt_eligibility": "eligible",
                        "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                        "report_ref": copy.deepcopy(r2_rep_ref),
                    }
                ]
                if vulture_run2_executed
                else []
            ),
            "mapping_status": "routed" if vulture_run2_executed else "unrouted",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None if vulture_run2_executed else "skipped_by_t2_reuse",
        },
    ]
    r2_resolutions = [
        {
            "expected_check_ref": e_tach["expected_check_ref"],
            "rule_ref": copy.deepcopy(RULE_TACH),
            "source_ref": copy.deepcopy(SOURCE),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
        },
    ]
    if vulture_run2_executed:
        r2_resolutions.append(
            {
                "expected_check_ref": e_vult["expected_check_ref"],
                "rule_ref": copy.deepcopy(rule_vulture),
                "source_ref": copy.deepcopy(SOURCE),
                "baseline_ref": None,
                "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
                "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
            }
        )
    r2_receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=r2_routes,
        resolutions=r2_resolutions,
        observations=[r2_obs],
    )
    t1_policy = {
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
        "approved_implementations": reuse_pol["approved_implementations"],
    }
    t1_adm = admission.admit_evidence(
        expected,
        r2_receipt,
        reports=[r2_report],
        job_receipts=[r2_jr],
        policy=t1_policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=r2_resolutions,
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )
    return {
        "profile": profile,
        "expected": expected,
        "universe": universe,
        "e_tach": e_tach,
        "e_vult": e_vult,
        "auth": auth,
        "t1_adm": t1_adm,
        "t2_adm": t2_adm,
        "r2_receipt": r2_receipt,
    }


def _multi_source_authority(
    sources, universe, *, revoked_source_refs=frozenset(), issuer_name="actions-issuer"
):
    allowed = {admission._digest(src) for src in sources}
    expected_eval = required_assessment._projection_evaluation(universe)
    issued_refs = {}

    def verify(context):
        src_ref = context.get("source_admission_ref")
        if src_ref not in allowed or src_ref in revoked_source_refs:
            return {"status": "rejected"}
        if context.get("current_evaluation") != expected_eval:
            return {"status": "rejected"}
        issuer_ref = {"name": issuer_name, "version": "1", "sha256": "1" * 64}
        ver_ref = {"name": f"verify-{src_ref[:16]}", "version": "1", "sha256": "2" * 64}
        if "issued_gate_projection_ref" in context:
            if (
                context.get("issuer_ref") != issuer_ref
                or context.get("verification_ref") != ver_ref
            ):
                return {"status": "rejected"}
            return {
                "status": "verified",
                "issued_gate_projection_ref": context["issued_gate_projection_ref"],
                "source_admission_ref": src_ref,
                "current_authorization_ref": context["current_authorization_ref"],
                "issuer_ref": issuer_ref,
                "verification_ref": ver_ref,
            }
        issued_refs[src_ref] = ver_ref
        decision = {
            "status": "verified",
            "source_admission_ref": src_ref,
            "current_authorization_ref": context["current_authorization_ref"],
            "issuer_ref": issuer_ref,
            "verification_ref": ver_ref,
        }
        if "adjudications_ref" in context:
            decision["adjudications_ref"] = context["adjudications_ref"]
        return decision

    return verify


def test_r4_mixed_gate_v2_two_actions_runs_compose_and_verify():
    """IP08.R4 two-Actions-Run E2E: Run 2 T1-a (tach) + Run 1 T2 (vulture) pass Mixed Gate v2."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    # Pre-dispatch T2 skipped vulture and required tach execution.
    assert w["t2_adm"]["pre_dispatch_summary"]["skippable_check_refs"] == [
        w["e_vult"]["expected_check_ref"]
    ]
    assert w["t2_adm"]["pre_dispatch_summary"]["execution_required_refs"] == [
        w["e_tach"]["expected_check_ref"]
    ]
    assert w["t1_adm"]["status"] == "partial"

    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    proj = gate_inputs["admission"]
    assert proj["schema_version"] == 2
    assert len(proj["source_verifications"]) == 2
    assert "source_verification" not in proj
    assert gate_inputs["all_historical"] is False
    assert gate_inputs["revalidated_against_final_context"] is True

    # Independent R1 consumption of issued Mixed Gate v2 projection passes.
    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=proj,
        receipts=gate_inputs["receipts"],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "passed"
    assert assessed["inputs"]["admission_schema_version"] == 2
    assert len(assessed["inputs"]["admission_source_verifications"]) == 2
    assert assessed["inputs"]["receipt_refs"] == [w["r2_receipt"]["receipt_ref"]]
    required_assessment.validate_assessment(assessed)

    row_t = check_row(assessed, w["e_tach"])
    row_v = check_row(assessed, w["e_vult"])
    assert row_t["status"] == "satisfied"
    assert row_t["admission"]["source_kind"] == "current_run"
    assert row_t["structural"]["receipt_ref"] == w["r2_receipt"]["receipt_ref"]
    assert row_v["status"] == "satisfied"
    assert row_v["admission"]["source_kind"] == "historical_reuse"
    assert row_v["structural"]["status"] == "not_supplied"

    # Also verify raw sequence input directly into assess_required_obligations works identically.
    assessed_direct = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=[w["t2_adm"], w["t1_adm"]],
        receipts=[w["r2_receipt"]],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed_direct["status"] == "passed"
    assert assessed_direct["inputs"]["admission_ref"] == proj["admission_ref"]


def test_r4_all_t2_without_fabricated_receipt_and_rejects_extraneous_receipt():
    """IP08.R4: all-T2 run passes with zero Receipts and rejects any attached Receipt."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(tach_hist_source=SOURCE, vulture_run2_executed=False)
    assert w["t2_adm"]["status"] == "admitted"
    assert len(w["t2_adm"]["pre_dispatch_summary"]["skippable_check_refs"]) == 2

    src_auth = _multi_source_authority([w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    assert gate_inputs["all_historical"] is True
    assert gate_inputs["receipts"] == []
    assert gate_inputs["receipt"] is None
    assert gate_inputs["admission"]["all_observations_reconciled"] is None

    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=(),
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "passed"
    assert assessed["inputs"]["receipt_refs"] == []
    assert assessed["inputs"]["receipt_ref"] is None
    required_assessment.validate_assessment(assessed)

    # Supplying a current Receipt on an all-T2 run is rejected in both compose & R1.
    with pytest.raises(dispatch.DispatchError, match="admission_receipt_mismatch"):
        dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at=EVALUATED_AT,
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            historical_admission=w["t2_adm"],
            current_receipt=w["r2_receipt"],
        )
    with pytest.raises(
        required_assessment.RequiredAssessmentError, match="admission_receipt_mismatch"
    ):
        required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at=EVALUATED_AT,
            admission=gate_inputs["admission"],
            receipts=[w["r2_receipt"]],
            admission_source_authority=src_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )


def test_r4_adversarial_local_t1b_current_fail_masking_conflicts_and_revocation():
    """IP08.R4 adversarial: T1-b rejected, T2 cannot mask T1-a FAIL, conflict/revocation/drift blocked."""
    from engineering_ci.cli import dispatch

    # 1. Local -> Actions T1-b handoff is rejected across R4 producer, R1, and dispatch.
    w = _two_check_actions_world(vulture_run2_executed=False)
    local_pkg = local_actions_handoff.build_local_handoff_package(
        payload={
            "reports": [{"id": "rep-local-1"}],
            "job_receipts": [{"id": "jr-local-1"}],
            "result_ids": ["sha256:" + "1" * 64],
            "source_digests": ["1" * 64],
        },
        issuer_ref=JOB_ISSUER_REF,
        execution_boundary={
            "kind": "controlled_local_environment",
            "controlled": True,
            "self_reported": False,
            "collector_ref": JOB_ISSUER_REF,
        },
        producer_authorization={
            "authority_ref": JOB_ISSUER_REF,
            "producer_ref": JOB_ISSUER_REF,
            "scope": {
                "action": "publish",
                "target_ref": "refs/heads/main",
                "phase": "pre_publish",
                "check_ids": ["eci/tach"],
            },
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-01-01T00:00:00Z",
        },
        produced_at=EVALUATED_AT,
    )
    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    with pytest.raises(
        dispatch.DispatchError, match="gate_inputs_local_handoff_not_permitted"
    ):
        dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at=EVALUATED_AT,
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            current_admission=local_pkg,
        )
    with pytest.raises(
        admission.AdmissionError, match="admission_projection_kind_invalid"
    ):
        admission.project_mixed_gate_admission(
            [w["t1_adm"], local_pkg],
            expected=w["expected"],
            evaluation=required_assessment._projection_evaluation(w["universe"]),
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            receipts=[w["r2_receipt"]],
        )

    # 2. Current T1-a FAIL on vulture MUST NOT be masked by historical T2 PASS!
    w_fail = _two_check_actions_world(
        vulture_run2_executed=True, vulture_run2_status="failed"
    )
    auth_fail = _multi_source_authority(
        [w_fail["t1_adm"], w_fail["t2_adm"]], w_fail["universe"]
    )
    proj_fail = admission.project_mixed_gate_admission(
        [w_fail["t1_adm"], w_fail["t2_adm"]],
        expected=w_fail["expected"],
        evaluation=required_assessment._projection_evaluation(w_fail["universe"]),
        current_authorization=_df02_current_authorization(),
        source_authority=auth_fail,
        receipts=[w_fail["r2_receipt"]],
        contract_sample=True,
    )
    key_v = f"{w_fail['expected']['scope_id']}/{w_fail['e_vult']['expected_check_ref']}"
    assert (
        proj_fail["accepted_coverage_by_instance"][key_v]["admission_status"]
        != "admitted"
    )
    assert key_v in proj_fail["authenticated_failures_by_instance"]
    assessed_fail = required_assessment.assess_required_obligations(
        universe=w_fail["universe"],
        expected=w_fail["expected"],
        evaluated_at=EVALUATED_AT,
        admission=proj_fail,
        receipts=[w_fail["r2_receipt"]],
        admission_source_authority=auth_fail,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed_fail["status"] == "blocked"
    assert check_row(assessed_fail, w_fail["e_vult"])["status"] == "unmet"

    # 3. Duplicate identical sources deduplicate cleanly; same-source contradiction raises.
    proj_dedup = admission.project_mixed_gate_admission(
        [w["t1_adm"], w["t1_adm"], w["t2_adm"], w["t2_adm"]],
        expected=w["expected"],
        evaluation=required_assessment._projection_evaluation(w["universe"]),
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        receipts=[w["r2_receipt"], w["r2_receipt"]],
        contract_sample=True,
    )
    assert len(proj_dedup["source_verifications"]) == 2
    t1_altered = copy.deepcopy(w["t1_adm"])
    t1_altered["limitations"] = [*t1_altered["limitations"], "tampered"]
    with pytest.raises(admission.AdmissionError, match="admission_source_conflict"):
        admission.project_mixed_gate_admission(
            [w["t1_adm"], t1_altered],
            expected=w["expected"],
            evaluation=required_assessment._projection_evaluation(w["universe"]),
            current_authorization=w["auth"],
            source_authority=src_auth,
            receipts=[w["r2_receipt"]],
        )

    # 4. Per-source authority revocation blocks verify_mixed_gate_projection even if source #1 passes.
    t2_ref = admission._digest(w["t2_adm"])
    revoked_auth = _multi_source_authority(
        [w["t1_adm"], w["t2_adm"]], w["universe"], revoked_source_refs={t2_ref}
    )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_unverified",
    ):
        required_assessment.verify_mixed_gate_projection(
            proj_dedup,
            scope=w["expected"],
            universe=w["universe"],
            current_authorization=_df02_current_authorization(),
            source_authority=revoked_auth,
            receipts=[w["r2_receipt"]],
        )

    # 5. Unverified v2 projection without source_verifications is rejected (zero bypass).
    forged_v2 = copy.deepcopy(proj_dedup)
    forged_v2.pop("source_verifications")
    forged_v2["admission_ref"] = admission._digest(
        {k: v for k, v in forged_v2.items() if k != "admission_ref"}
    )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="admission_source_authority_missing",
    ):
        required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at=EVALUATED_AT,
            admission=forged_v2,
            receipts=[w["r2_receipt"]],
            admission_contract_sample=True,
        )

    # 6. compose_current_gate_inputs re-validates final authority window (expired/revoked blocked)
    #    and refuses unproven empty obligations domain.
    expired_universe = copy.deepcopy(w["universe"])
    expired_universe["authority"]["valid_until"] = "2026-11-16T00:30:00Z"
    expired_universe["universe_ref"] = required_assessment._digest(
        {k: v for k, v in expired_universe.items() if k != "universe_ref"}
    )
    with pytest.raises(dispatch.DispatchError, match="profile_expired"):
        dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=expired_universe,
            evaluated_at=EVALUATED_AT,
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            current_admission=w["t1_adm"],
            current_receipt=w["r2_receipt"],
            historical_admission=w["t2_adm"],
        )

    empty_profile = make_profile(declared_checks=[], obligations=[])
    empty_expected = make_projection(empty_profile, [])
    empty_universe_closed = make_universe(empty_profile, empty_expected, [])
    empty_inputs = dispatch.compose_current_gate_inputs(
        expected=empty_expected,
        universe=empty_universe_closed,
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=lambda _ctx: {"status": "rejected"},
    )
    assert empty_inputs["admission"] is None
    assert empty_inputs["due_check_refs"] == []
    assert empty_inputs["receipts"] == []

    incomplete_empty = copy.deepcopy(empty_universe_closed)
    incomplete_empty["universe_status"] = "incomplete"
    incomplete_empty["universe_ref"] = required_assessment._digest(
        {k: v for k, v in incomplete_empty.items() if k != "universe_ref"}
    )
    with pytest.raises(
        dispatch.DispatchError, match="empty_obligations_domain_unproven"
    ):
        dispatch.compose_current_gate_inputs(
            expected=empty_expected,
            universe=incomplete_empty,
            evaluated_at=EVALUATED_AT,
            current_authorization=_df02_current_authorization(),
            source_authority=lambda _ctx: {"status": "rejected"},
        )

    # 7. Substituted structurally valid Receipt for the same scope is rejected.
    alt_receipt = copy.deepcopy(w["r2_receipt"])
    alt_receipt["limitations"] = [*alt_receipt.get("limitations", []), "other-doc"]
    alt_receipt["receipt_ref"] = reconciliation._digest(
        {k: v for k, v in alt_receipt.items() if k != "receipt_ref"}
    )
    with pytest.raises(
        required_assessment.RequiredAssessmentError, match="admission_receipt_mismatch"
    ):
        required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at=EVALUATED_AT,
            admission=proj_dedup,
            receipts=[alt_receipt],
            admission_source_authority=src_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )


def test_r4_mixed_gate_v2_refuses_stitching_two_non_admitted_half_witnesses():
    """IP08.R4: two non-admitted sources each holding half a multi-result check NEVER stitch."""
    source_full, universe, expected, entry, receipt, _rid = _real_t1_source(
        multiple=True
    )
    # Build two non-admitted partial sources (each missing one half of the 2-result docs check).
    half_t1 = copy.deepcopy(source_full)
    half_t1["status"] = "unknown"
    half_t1["entries"][0]["admitted"] = False
    half_t1["entries"][0]["status"] = "unverified"
    half_t1["entries"][0]["obligation_status"] = "unknown"
    half_t1["entries"][0]["result_ids"] = half_t1["entries"][0]["result_ids"][:1]
    half_t1["entries"][0]["reasons"] = ["second_witness_missing"]
    key = f"{expected['scope_id']}/{entry['expected_check_ref']}"
    half_t1["accepted_coverage_by_instance"][key]["admission_status"] = "unverified"
    half_t1["accepted_coverage_by_instance"][key]["admitted"] = False
    half_t1["accepted_coverage_by_instance"][key]["result_ids"] = half_t1["entries"][0][
        "result_ids"
    ]
    half_t1["remaining_work"] = [
        {
            "scope_id": expected["scope_id"],
            "expected_check_ref": entry["expected_check_ref"],
            "reason": "second_witness_missing",
        }
    ]

    profile_sha = expected["effective_profile"]["profile_sha256"]
    half_t2 = {
        "kind": admission.HISTORICAL_REUSE_KIND,
        "schema_version": 1,
        "scope_id": expected["scope_id"],
        "expected_set_ref": expected["expected_set_ref"],
        "receipt_ref": None,
        "current_authorization": {
            **_df02_current_authorization(),
            "profile_sha256": profile_sha,
        },
        "evidence_admission": "evaluated",
        "required_gate": "not_evaluated",
        "entries": [
            {
                "scope_id": expected["scope_id"],
                "expected_check_ref": entry["expected_check_ref"],
                "check_name": entry["name"],
                "check_id": entry["check_id"],
                "status": "unverified",
                "admitted": False,
                "origin_status": "verified",
                "obligation_status": "unknown",
                "result_origins": [],
                "equivalence_basis": None,
                "result_ids": [],
                "reasons": ["first_witness_missing"],
            }
        ],
        "accepted_coverage_by_instance": {
            key: {
                "admission_status": "unverified",
                "admitted": False,
                "result_ids": [],
            }
        },
        "remaining_work": [
            {
                "scope_id": expected["scope_id"],
                "expected_check_ref": entry["expected_check_ref"],
                "reason": "first_witness_missing",
            }
        ],
    }

    src_auth = _multi_source_authority([half_t1, half_t2], universe)
    proj = admission.project_mixed_gate_admission(
        [half_t1, half_t2],
        expected=expected,
        evaluation=required_assessment._projection_evaluation(universe),
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        receipts=[receipt],
        contract_sample=True,
    )
    assert proj["accepted_coverage_by_instance"][key]["admission_status"] != "admitted"
    assert len(proj["remaining_work"]) == 1
    assessed = required_assessment.assess_required_obligations(
        universe=universe,
        expected=expected,
        evaluated_at=EVALUATED_AT,
        admission=proj,
        receipts=[receipt],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "blocked"
    assert check_row(assessed, entry)["status"] == "unverified"


def test_r4_mixed_gate_v2_multi_receipt_binding_conflict_and_pre_dispatch_drift():
    """IP08.R4: distinct T1-a receipts bind per-instance; conflicting T1-a blocks; drift re-verified."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    # Build a second independent T1-a run/receipt that ran ONLY vulture (leaving tach unrouted).
    vulture_def = check_contract.definition_for("vulture")
    rule_vulture = w["e_vult"]["rule_ref"]
    r3_vult = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-3-vulture",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(rule_vulture),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    r3_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "actions-run-3",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [r3_vult],
            }
        ],
    }
    r3_rep_ref = report_ref_for(r3_report)
    r3_jr = {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job/actions-run-3",
        "run_ref": "run/actions-3",
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(r3_rep_ref),
        "issuer_ref": copy.deepcopy(JOB_ISSUER_REF),
        "verification_status": "upstream_verified",
    }
    r3_obs = {
        "job_ref": r3_jr["job_ref"],
        "run_ref": r3_jr["run_ref"],
        "attempt_ref": r3_jr["attempt_ref"],
        "runner_ref": r3_jr["runner_ref"],
        "report": r3_report,
        "report_ref": copy.deepcopy(r3_rep_ref),
        "native_results": [r3_vult],
        "job_receipt": copy.deepcopy(r3_jr),
    }
    r3_routes = [
        {
            "expected_check_ref": w["e_tach"]["expected_check_ref"],
            "job_refs": [],
            "job_instances": [],
            "mapping_status": "unrouted",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": "run_in_other_job",
        },
        {
            "expected_check_ref": w["e_vult"]["expected_check_ref"],
            "job_refs": ["job/actions-run-3"],
            "job_instances": [
                {
                    "job_ref": "job/actions-run-3",
                    "run_ref": "run/actions-3",
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "attempt_eligibility": "eligible",
                    "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
                    "report_ref": copy.deepcopy(r3_rep_ref),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "controlled", "version": "1"},
            "effective_config_ref": {"name": "fixture", "version": "1"},
            "reason": None,
        },
    ]
    r3_resolutions = [
        {
            "expected_check_ref": w["e_vult"]["expected_check_ref"],
            "rule_ref": copy.deepcopy(rule_vulture),
            "source_ref": copy.deepcopy(SOURCE),
            "baseline_ref": None,
            "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
            "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
        },
    ]
    r3_receipt = reconciliation.reconcile_expected_results(
        w["expected"],
        routing=r3_routes,
        resolutions=r3_resolutions,
        observations=[r3_obs],
    )
    tach_def = check_contract.definition_for("tach")
    t1_vult_adm = admission.admit_evidence(
        w["expected"],
        r3_receipt,
        reports=[r3_report],
        job_receipts=[r3_jr],
        policy={
            "trusted_issuers": [copy.deepcopy(JOB_ISSUER_REF)],
            "approved_implementations": [
                {
                    "check_id": tach_def.check_id,
                    "definition_version": tach_def.definition_version,
                    **IMPLEMENTATION,
                },
                {
                    "check_id": vulture_def.check_id,
                    "definition_version": vulture_def.definition_version,
                    **IMPLEMENTATION,
                },
            ],
        },
        authority=lambda ctx: (
            ctx["issuer_ref"] == JOB_ISSUER_REF
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=r3_resolutions,
        resolution_authority=lambda ctx: (
            ctx["resolution"]["source_receipt_ref"] == SOURCE_RECEIPT_REF
        ),
    )

    # 1. Dual T1-a sources + dual Receipts pass R1 and record both receipt_refs.
    dual_auth = _multi_source_authority([w["t1_adm"], t1_vult_adm], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=dual_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        additional_admissions=[t1_vult_adm],
        additional_receipts=[r3_receipt],
        contract_sample=True,
        pre_dispatch_authorization={
            **_df02_current_authorization(),
            "target_ref": "refs/heads/old-branch",
        },
        pre_dispatch_evaluation={"stale": True},
    )
    assert gate_inputs["authorization_changed_since_pre_dispatch"] is True
    assert gate_inputs["evaluation_changed_since_pre_dispatch"] is True
    assessed_dual = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=gate_inputs["receipts"],
        admission_source_authority=dual_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed_dual["status"] == "passed"
    assert assessed_dual["inputs"]["receipt_ref"] is None
    assert set(assessed_dual["inputs"]["receipt_refs"]) == {
        w["r2_receipt"]["receipt_ref"],
        r3_receipt["receipt_ref"],
    }
    required_assessment.validate_assessment(assessed_dual)

    # 2. Omitting r3_receipt MUST block vulture with receipt_missing_for_current_run
    #    (r2_receipt cannot substitute for vulture's exact source_receipt_ref).
    assessed_missing_r3 = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=[w["r2_receipt"]],
        admission_source_authority=dual_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed_missing_r3["status"] == "blocked"
    assert check_row(assessed_missing_r3, w["e_tach"])["status"] == "satisfied"
    v_row = check_row(assessed_missing_r3, w["e_vult"])
    assert v_row["status"] == "unverified"
    assert "receipt_missing_for_current_run" in v_row["reasons"]

    # 3. Two distinct T1-a sources claiming different admitted receipts for the SAME check
    #    produce mixed_gate_current_source_conflict + conflict failure and block R1.
    w_both = _two_check_actions_world(vulture_run2_executed=True)
    conflict_auth = _multi_source_authority(
        [w_both["t1_adm"], t1_vult_adm], w_both["universe"]
    )
    proj_conflict = admission.project_mixed_gate_admission(
        [w_both["t1_adm"], t1_vult_adm],
        expected=w_both["expected"],
        evaluation=required_assessment._projection_evaluation(w_both["universe"]),
        current_authorization=_df02_current_authorization(),
        source_authority=conflict_auth,
        receipts=[w_both["r2_receipt"], r3_receipt],
        contract_sample=True,
    )
    key_v = f"{w_both['expected']['scope_id']}/{w_both['e_vult']['expected_check_ref']}"
    assert (
        proj_conflict["accepted_coverage_by_instance"][key_v]["admission_status"]
        == "rejected"
    )
    assert (
        proj_conflict["accepted_coverage_by_instance"][key_v]["reason"]
        == "mixed_gate_current_source_conflict"
    )
    assert any(
        item["failure_kind"] == "conflict"
        for item in proj_conflict["authenticated_failures_by_instance"][key_v]
    )
    assessed_conflict = required_assessment.assess_required_obligations(
        universe=w_both["universe"],
        expected=w_both["expected"],
        evaluated_at=EVALUATED_AT,
        admission=proj_conflict,
        receipts=[w_both["r2_receipt"], r3_receipt],
        admission_source_authority=conflict_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed_conflict["status"] == "blocked"
    assert check_row(assessed_conflict, w_both["e_vult"])["status"] == "unmet"


def test_f02_r4_pre_dispatch_adjudication_revalidated_at_final_assessed_at():
    """F02: pre-dispatch adjudication validity is exported, bound in T2 digest, and re-evaluated at final assessed_at."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(tach_hist_source=SOURCE, vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    rule_vulture = copy.deepcopy(w["e_vult"]["rule_ref"])
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    r1_tach_pass = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-tach-pass",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_tach_fail = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="failed",
        result_origin="host",
        result_instance="actions-run-1-tach-fail",
        native_exit_code=1,
        evidence={"stderr": "transient"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_vult_pass = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-pass",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=rule_vulture,
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]

    candidates = [
        historical_candidate(
            w["e_tach"],
            r1_tach_pass,
            historical_scope_id="sha256:run-1",
            implementation=IMPLEMENTATION,
        ),
        historical_candidate(
            w["e_tach"],
            r1_tach_fail,
            historical_scope_id="sha256:run-1-fail",
            implementation=IMPLEMENTATION,
        ),
        historical_candidate(
            w["e_vult"],
            r1_vult_pass,
            historical_scope_id="sha256:run-1",
            implementation=IMPLEMENTATION,
        ),
    ]

    def make_adj(*, valid_until, revoked_at=None):
        return {
            "scope_id": w["expected"]["scope_id"],
            "expected_check_ref": w["e_tach"]["expected_check_ref"],
            "disposition": "failure_superseded",
            "authority_ref": {"name": "qa-auth", "version": "1", "sha256": "a" * 64},
            "policy_ref": {"name": "reuse-pol", "version": "1", "sha256": "b" * 64},
            "decided_at": "2026-11-16T00:11:00Z",
            "valid_until": valid_until,
            "revoked_at": revoked_at,
            "applies_to_result_ids": [r1_tach_fail["result_id"]],
            "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
            "reason": "superseded_at_predispatch",
        }

    # Pre-dispatch at 00:12 with adjudication expiring at 00:30 vs next day.
    adj_0030 = make_adj(valid_until="2026-11-16T00:30:00Z")
    adj_next_day = make_adj(valid_until="2026-11-17T00:30:00Z")
    t2_expiring = admission.admit_historical_reuse(
        w["expected"],
        pre_execution_proofs=[proof_t, proof_v],
        historical_candidates=candidates,
        reuse_policy=reuse_pol,
        current_authorization=w["auth"],
        historical_origin_authority=lambda _ctx: True,
        pre_execution_authority=lambda _ctx: True,
        authorization_authority=lambda _ctx: True,
        adjudications=[adj_0030],
        as_of="2026-11-16T00:12:00Z",
        adjudication_authority=lambda _ctx: True,
    )
    t2_next_day = admission.admit_historical_reuse(
        w["expected"],
        pre_execution_proofs=[proof_t, proof_v],
        historical_candidates=candidates,
        reuse_policy=reuse_pol,
        current_authorization=w["auth"],
        historical_origin_authority=lambda _ctx: True,
        pre_execution_authority=lambda _ctx: True,
        authorization_authority=lambda _ctx: True,
        adjudications=[adj_next_day],
        as_of="2026-11-16T00:12:00Z",
        adjudication_authority=lambda _ctx: True,
    )
    assert t2_expiring["status"] == "admitted"
    assert len(t2_expiring["pre_dispatch_summary"]["skippable_check_refs"]) == 2
    assert admission._digest(t2_expiring) != admission._digest(t2_next_day)

    def run_final(t2_source, *, extra_adjudications=()):
        observed_times = []
        base_auth = _multi_source_authority([t2_source], w["universe"])

        def tracking_auth(context):
            observed_times.append(context.get("assessed_at"))
            return base_auth(context)

        gate_inputs = dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at="2026-11-16T01:00:00Z",
            current_authorization=_df02_current_authorization(),
            source_authority=tracking_auth,
            historical_admission=t2_source,
            adjudications=extra_adjudications,
            contract_sample=True,
        )
        assessed = required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at="2026-11-16T01:00:00Z",
            admission=gate_inputs["admission"],
            receipts=gate_inputs["receipts"],
            admission_source_authority=tracking_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )
        required_assessment.validate_assessment(assessed)
        assert observed_times == [
            "2026-11-16T01:00:00+00:00",
            "2026-11-16T01:00:00+00:00",
        ]
        return assessed

    # Control 1 (Expired): valid at 00:12, expired at 00:30, final assessment at 01:00 -> BLOCKED.
    expired_assessed = run_final(t2_expiring)
    assert expired_assessed["status"] == "blocked"
    tach_exp = check_row(expired_assessed, w["e_tach"])
    assert tach_exp["status"] == "unmet"
    assert "authenticated_native_failure" in tach_exp["reasons"]

    # Control 2 (Revoked): valid_until next day, revoked at 00:40 -> BLOCKED at 01:00.
    revoked_adj = make_adj(
        valid_until="2026-11-17T00:30:00Z", revoked_at="2026-11-16T00:40:00Z"
    )
    revoked_assessed = run_final(t2_next_day, extra_adjudications=[revoked_adj])
    assert revoked_assessed["status"] == "blocked"
    tach_rev = check_row(revoked_assessed, w["e_tach"])
    assert tach_rev["status"] == "unmet"
    assert "authenticated_native_failure" in tach_rev["reasons"]

    # Control 3 (Still valid): valid_until next day, unrevoked -> PASSED at 01:00.
    valid_assessed = run_final(t2_next_day)
    assert valid_assessed["status"] == "passed"
    assert check_row(valid_assessed, w["e_tach"])["status"] == "satisfied"
    assert check_row(valid_assessed, w["e_vult"])["status"] == "satisfied"


def test_f03_r3_real_evaluate_edge_directory_closure_binding(tmp_path):
    """F03: real execution.evaluate_edge directory closure drives prerequisite_action producer reruns."""
    from engineering_ci import execution

    w = _two_check_actions_world(vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]

    r1_vult = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-dir",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(w["e_vult"]["rule_ref"]),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    cand_v = historical_candidate(
        w["e_vult"],
        r1_vult,
        historical_scope_id="sha256:run-1",
        implementation=IMPLEMENTATION,
    )

    art_ok = tmp_path / "art-ok"
    (art_ok / "docs").mkdir(parents=True)
    (art_ok / "docs" / "generated.md").write_text("# v1\n", encoding="utf-8")
    expected_dir_sha = execution.artifact_directory_id(art_ok / "docs")

    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "dependency_kind": "data",
        "requires_pass": True,
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "output_ref": {
            "kind": "directory",
            "path": "docs",
            "sha256": expected_dir_sha,
        },
    }
    ok_valid, reason_valid, closure_valid = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_ok
    )
    assert ok_valid is True and reason_valid is None

    art_drifted = tmp_path / "art-drifted"
    (art_drifted / "docs").mkdir(parents=True)
    (art_drifted / "docs" / "generated.md").write_text("# drifted\n", encoding="utf-8")
    ok_drift, reason_drift, closure_drift = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_drifted
    )
    assert ok_drift is False and reason_drift == "data_artifact_digest_mismatch"

    art_missing = tmp_path / "art-missing"
    art_missing.mkdir(parents=True)
    ok_miss, reason_miss, closure_miss = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_missing
    )
    assert ok_miss is False and reason_miss == "data_artifact_missing"

    def run_reuse(artifacts):
        return admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=[proof_t, proof_v],
            historical_candidates=[cand_v],
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=lambda _ctx: True,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            dependency_edges={"schema_version": 2, "edges": [edge]},
            available_prerequisite_artifacts=artifacts,
        )["pre_dispatch_summary"]

    # 1. Valid verified closure -> producer rerun NOT needed.
    assert run_reuse([closure_valid])["producer_rerun_refs"] == []
    # 2. Drifted directory closure -> gen-docs MUST rerun.
    assert (
        "prerequisite_action:gen-docs"
        in run_reuse([closure_drift])["producer_rerun_refs"]
    )
    # 3. Missing directory closure -> gen-docs MUST rerun.
    assert (
        "prerequisite_action:gen-docs"
        in run_reuse([closure_miss])["producer_rerun_refs"]
    )
    # 4. Tampered closure claiming verified=True with copied output_ref.sha256 but drifted top-level sha256 -> MUST rerun.
    tampered_closure = {**closure_drift, "verified": True}
    assert (
        "prerequisite_action:gen-docs"
        in run_reuse([tampered_closure])["producer_rerun_refs"]
    )


def test_f05_compose_current_gate_inputs_rejects_mismatched_ruleset_branch():
    """F05: compose_current_gate_inputs fails closed if ruleset_observation targets another branch."""
    from engineering_ci import required_assessment_protection as rap
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    unrelated_obs = rap.parse_ruleset_observation(
        branch="unrelated",
        branch_rules=[],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    with pytest.raises(
        dispatch.DispatchError, match="ruleset_observation_target_mismatch"
    ):
        dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at=EVALUATED_AT,
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            current_admission=w["t1_adm"],
            current_receipt=w["r2_receipt"],
            historical_admission=w["t2_adm"],
            ruleset_observation=unrelated_obs,
            contract_sample=True,
        )

    main_obs = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    ok_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        ruleset_observation=main_obs,
        contract_sample=True,
    )
    assert ok_inputs["ruleset_observation"]["branch"] == "main"


def test_f06_validate_assessment_rejects_mixed_v2_source_and_receipt_tampering():
    """F06: saved passed Mixed Gate v2 Assessment rejects all 4 source/receipt stripping mutations."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=gate_inputs["receipts"],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "passed"
    required_assessment.validate_assessment(assessed)

    def rehash(doc):
        doc["assessment_ref"] = required_assessment._digest(
            {k: v for k, v in doc.items() if k != "assessment_ref"}
        )
        return doc

    # Mutation 1: delete all admission_source_verifications while keeping admission_schema_version=2.
    m1 = copy.deepcopy(assessed)
    del m1["inputs"]["admission_source_verifications"]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m1))

    # Mutation 2: delete only the T2 proof from admission_source_verifications.
    m2 = copy.deepcopy(assessed)
    m2["inputs"]["admission_source_verifications"] = [
        p
        for p in m2["inputs"]["admission_source_verifications"]
        if p["source_kind"] != admission.HISTORICAL_REUSE_KIND
    ]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m2))

    # Mutation 3: empty receipt_refs and null receipt_ref on a passed assessment with a current_run row.
    m3 = copy.deepcopy(assessed)
    m3["inputs"]["receipt_refs"] = []
    m3["inputs"]["receipt_ref"] = None
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m3))

    # Mutation 4: swap the current_run row's structural.receipt_ref.
    m4 = copy.deepcopy(assessed)
    for row in m4["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "current_run":
            row["structural"]["receipt_ref"] = "sha256:" + "9" * 64
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m4))

    # Mutation 5: strip ALL v2 input fields while leaving row source_admission_ref.
    m5 = copy.deepcopy(assessed)
    for key in (
        "admission_schema_version",
        "admission_source_verifications",
        "receipt_refs",
        "admission_observations_reconciled",
    ):
        m5["inputs"].pop(key, None)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m5))

    # Positive control: legitimate all-T2 Mixed Gate v2 Assessment (zero receipts) still passes readback.
    w_all_t2 = _two_check_actions_world(tach_hist_source=SOURCE)
    t2_auth = _multi_source_authority([w_all_t2["t2_adm"]], w_all_t2["universe"])
    all_t2_inputs = dispatch.compose_current_gate_inputs(
        expected=w_all_t2["expected"],
        universe=w_all_t2["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=t2_auth,
        historical_admission=w_all_t2["t2_adm"],
        contract_sample=True,
    )
    all_t2_assessed = required_assessment.assess_required_obligations(
        universe=w_all_t2["universe"],
        expected=w_all_t2["expected"],
        evaluated_at=EVALUATED_AT,
        admission=all_t2_inputs["admission"],
        receipts=[],
        admission_source_authority=t2_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert all_t2_assessed["status"] == "passed"
    assert all_t2_assessed["inputs"]["receipt_refs"] == []
    assert all_t2_assessed["inputs"]["receipt_ref"] is None
    required_assessment.validate_assessment(all_t2_assessed)


def test_f08_strict_integer_schema_version_in_projection_and_assessment():
    """F08: bool/float schema_version on sources or saved v2 Assessments are rejected."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    evaluation = required_assessment._projection_evaluation(w["universe"])

    for bad_ver in (True, 1.0):
        bad_t1 = {**copy.deepcopy(w["t1_adm"]), "schema_version": bad_ver}
        bad_t2 = {**copy.deepcopy(w["t2_adm"]), "schema_version": bad_ver}
        src_auth = _multi_source_authority([bad_t1, bad_t2], w["universe"])
        with pytest.raises(
            admission.AdmissionError, match="admission_projection_kind_invalid"
        ):
            admission.project_mixed_gate_admission(
                [bad_t1, bad_t2],
                expected=w["expected"],
                evaluation=evaluation,
                current_authorization=_df02_current_authorization(),
                source_authority=src_auth,
                receipts=[w["r2_receipt"]],
                contract_sample=True,
            )
        with pytest.raises(
            admission.AdmissionError, match="admission_projection_kind_invalid"
        ):
            admission.project_t1_t2_gate_admission(
                bad_t1,
                expected=w["expected"],
                evaluation=evaluation,
                current_authorization=_df02_current_authorization(),
                source_authority=src_auth,
                receipt=w["r2_receipt"],
                contract_sample=True,
            )

    # Saved v2 Assessment with float admission_schema_version=2.0 or bool is rejected.
    good_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=good_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=gate_inputs["receipts"],
        admission_source_authority=good_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    for bad_adm_ver in (2.0, True):
        tampered = copy.deepcopy(assessed)
        tampered["inputs"]["admission_schema_version"] = bad_adm_ver
        tampered["assessment_ref"] = required_assessment._digest(
            {k: v for k, v in tampered.items() if k != "assessment_ref"}
        )
        with pytest.raises(
            required_assessment.RequiredAssessmentError,
            match="assessment_admission_source_invalid",
        ):
            required_assessment.validate_assessment(tampered)


def _f01_f10_two_check_fail_world():
    """Build two-check Actions world where tach has equivalent historical PASS + FAIL."""
    w = _two_check_actions_world(tach_hist_source=SOURCE, vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    r1_tach_pass = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-tach-pass-r2",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_tach_fail = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="failed",
        result_origin="host",
        result_instance="actions-run-1-tach-fail-r2",
        native_exit_code=1,
        evidence={"stderr": "transient"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_vult_pass = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-pass-r2",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(w["e_vult"]["rule_ref"]),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]
    candidates = [
        historical_candidate(
            w["e_tach"],
            r1_tach_pass,
            historical_scope_id="sha256:run-1",
            implementation=IMPLEMENTATION,
        ),
        historical_candidate(
            w["e_tach"],
            r1_tach_fail,
            historical_scope_id="sha256:run-1-fail",
            implementation=IMPLEMENTATION,
        ),
        historical_candidate(
            w["e_vult"],
            r1_vult_pass,
            historical_scope_id="sha256:run-1",
            implementation=IMPLEMENTATION,
        ),
    ]
    return w, reuse_pol, [proof_t, proof_v], candidates, r1_tach_fail["result_id"]


def test_f01_round2_unverified_revocation_cannot_clear_conflict_across_gate():
    """F01 Round 2: unverified revocation cannot clear conflict; authorized revocation clears in both orders."""
    from engineering_ci.cli import dispatch

    w, reuse_pol, proofs, candidates, fail_rid = _f01_f10_two_check_fail_world()
    superseded = {
        "scope_id": w["expected"]["scope_id"],
        "expected_check_ref": w["e_tach"]["expected_check_ref"],
        "disposition": "failure_superseded",
        "authority_ref": {"name": "qa-auth", "version": "1", "sha256": "a" * 64},
        "policy_ref": {"name": "reuse-pol", "version": "1", "sha256": "b" * 64},
        "decided_at": "2026-11-16T00:11:00Z",
        "valid_until": "2026-11-17T00:30:00Z",
        "revoked_at": None,
        "applies_to_result_ids": [fail_rid],
        "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
    }
    unresolved = {
        **superseded,
        "disposition": "unresolved",
        "authority_ref": {"name": "sec-review", "version": "1", "sha256": "c" * 64},
    }
    revoked_unresolved = {**unresolved, "revoked_at": "2026-11-16T00:11:30Z"}

    def eval_all(adj_list, *, allowed_digests):
        seen_count = 0

        def verifier(ctx):
            nonlocal seen_count
            seen_count += 1
            return admission._digest(ctx["adjudication"]) in allowed_digests

        t2 = admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=proofs,
            historical_candidates=candidates,
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=lambda _ctx: True,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            adjudications=adj_list,
            as_of="2026-11-16T00:12:00Z",
            adjudication_authority=verifier,
        )
        src_auth = _multi_source_authority([t2], w["universe"])
        gi = dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at="2026-11-16T01:00:00Z",
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            historical_admission=t2,
            contract_sample=True,
        )
        assessed = required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at="2026-11-16T01:00:00Z",
            admission=gi["admission"],
            receipts=gi["receipts"],
            admission_source_authority=src_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )
        required_assessment.validate_assessment(assessed)
        return seen_count, t2["summary"]["skippable"], assessed["status"]

    active_allow = {admission._digest(superseded), admission._digest(unresolved)}
    # 1. Baseline conflict (2 decisions) -> verifier sees 2, skippable=1, blocked.
    assert eval_all([superseded, unresolved], allowed_digests=active_allow) == (
        2,
        1,
        "blocked",
    )
    # 2. Adding unauthorized revoked copy -> verifier sees ALL 3, rejects it, skippable=1, blocked (both orders).
    for triple in (
        [superseded, unresolved, revoked_unresolved],
        [revoked_unresolved, unresolved, superseded],
    ):
        assert eval_all(triple, allowed_digests=active_allow) == (3, 1, "blocked")
    # 3. Genuine authorized revocation -> verifier sees 3, accepts revocation, skippable=2, passed (both orders).
    all_allow = active_allow | {admission._digest(revoked_unresolved)}
    for triple in (
        [superseded, unresolved, revoked_unresolved],
        [revoked_unresolved, unresolved, superseded],
    ):
        assert eval_all(triple, allowed_digests=all_allow) == (3, 2, "passed")


def test_f10_r4_equivalent_adjudications_different_expiry_order_independent():
    """F10: two equivalent adjudications with different valid_until pass at 01:00 in both orders."""
    from engineering_ci.cli import dispatch

    w, reuse_pol, proofs, candidates, fail_rid = _f01_f10_two_check_fail_world()
    short_adj = {
        "scope_id": w["expected"]["scope_id"],
        "expected_check_ref": w["e_tach"]["expected_check_ref"],
        "disposition": "failure_superseded",
        "authority_ref": {"name": "qa-auth", "version": "1", "sha256": "a" * 64},
        "policy_ref": {"name": "reuse-pol", "version": "1", "sha256": "b" * 64},
        "decided_at": "2026-11-16T00:11:00Z",
        "valid_until": "2026-11-16T00:30:00Z",
        "revoked_at": None,
        "applies_to_result_ids": [fail_rid],
        "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
    }
    long_adj = {**short_adj, "valid_until": "2026-11-17T00:30:00Z"}

    digests = []
    for pair in ([short_adj, long_adj], [long_adj, short_adj]):
        t2 = admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=proofs,
            historical_candidates=candidates,
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=lambda _ctx: True,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            adjudications=pair,
            as_of="2026-11-16T00:12:00Z",
            adjudication_authority=lambda _ctx: True,
        )
        assert len(t2["applied_adjudications"]) == 2
        digests.append(admission._digest(t2))
        src_auth = _multi_source_authority([t2], w["universe"])
        gi = dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at="2026-11-16T01:00:00Z",
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            historical_admission=t2,
            contract_sample=True,
        )
        assessed = required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at="2026-11-16T01:00:00Z",
            admission=gi["admission"],
            receipts=gi["receipts"],
            admission_source_authority=src_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )
        required_assessment.validate_assessment(assessed)
        assert assessed["status"] == "passed"
    assert digests[0] == digests[1]


def test_f03_round2_missing_top_sha_or_error_reason_or_empty_materialization_blocked(
    tmp_path,
):
    """F03 Round 2: deleting top-level sha256, keeping failure reason, or bare output_ref never skips producer."""
    from engineering_ci import execution

    w = _two_check_actions_world(vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]
    r1_vult = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-dir-r2",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(w["e_vult"]["rule_ref"]),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    cand_v = historical_candidate(
        w["e_vult"],
        r1_vult,
        historical_scope_id="sha256:run-1",
        implementation=IMPLEMENTATION,
    )

    art_ok = tmp_path / "art-ok"
    (art_ok / "docs").mkdir(parents=True)
    (art_ok / "docs" / "generated.md").write_text("# v1\n", encoding="utf-8")
    expected_dir_sha = execution.artifact_directory_id(art_ok / "docs")
    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "dependency_kind": "data",
        "requires_pass": True,
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "output_ref": {
            "kind": "directory",
            "path": "docs",
            "sha256": expected_dir_sha,
        },
    }
    ok_valid, _, closure_valid = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_ok
    )
    assert ok_valid is True

    art_drifted = tmp_path / "art-drifted"
    (art_drifted / "docs").mkdir(parents=True)
    (art_drifted / "docs" / "generated.md").write_text("# drifted\n", encoding="utf-8")
    _, _, closure_drift = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_drifted
    )

    art_missing = tmp_path / "art-missing"
    art_missing.mkdir(parents=True)
    _, _, closure_miss = execution.evaluate_edge(
        edge, {"status": "passed"}, artifact_root=art_missing
    )

    def run_reuse(artifacts):
        return admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=[proof_t, proof_v],
            historical_candidates=[cand_v],
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=lambda _ctx: True,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            dependency_edges={"schema_version": 2, "edges": [edge]},
            available_prerequisite_artifacts=artifacts,
        )["pre_dispatch_summary"]["producer_rerun_refs"]

    # Positive control: genuine evaluate_edge closure skips producer rerun.
    assert run_reuse([closure_valid]) == []

    # Forged / contradictory closures MUST keep prerequisite_action:gen-docs in producer_rerun_refs.
    drift_no_sha = {k: v for k, v in closure_drift.items() if k != "sha256"}
    drift_no_sha["verified"] = True
    miss_no_sha = {k: v for k, v in closure_miss.items() if k != "sha256"}
    miss_no_sha["verified"] = True
    drift_no_sha_no_reason = {**drift_no_sha, "reason": None}
    bare_declared_only = {
        "output_ref": copy.deepcopy(edge["output_ref"]),
        "verified": True,
    }
    valid_with_error_reason = {
        **closure_valid,
        "reason": "data_artifact_digest_mismatch",
    }
    valid_no_objects = {**closure_valid, "materialized_objects": []}
    valid_no_top_sha = {k: v for k, v in closure_valid.items() if k != "sha256"}

    for forged in (
        drift_no_sha,
        miss_no_sha,
        drift_no_sha_no_reason,
        bare_declared_only,
        valid_with_error_reason,
        valid_no_objects,
        valid_no_top_sha,
    ):
        assert "prerequisite_action:gen-docs" in run_reuse([forged])


def test_f06_round2_validate_assessment_rejects_stripped_mixed_auth_witness_and_native_fail():
    """F06 Round 2: validate_assessment rejects all 4 adjacent mixed-assessment tampering mutations."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=gate_inputs["receipts"],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "passed"
    required_assessment.validate_assessment(assessed)

    def rehash(doc):
        doc["assessment_ref"] = required_assessment._digest(
            {k: v for k, v in doc.items() if k != "assessment_ref"}
        )
        return doc

    # 1a. Delete v2 input group AND delete row source_admission_ref/source_receipt_ref.
    m1a = copy.deepcopy(assessed)
    for key in (
        "admission_schema_version",
        "admission_source_verifications",
        "receipt_refs",
        "admission_observations_reconciled",
    ):
        m1a["inputs"].pop(key, None)
    for row in m1a["check_instances"]:
        if isinstance(row.get("admission"), dict):
            row["admission"].pop("source_admission_ref", None)
            row["admission"].pop("source_receipt_ref", None)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m1a))

    # 1b. Also strip source_disposition/witness_origins/nonselected_origins on mixed rows -> STILL rejected.
    m1b = copy.deepcopy(m1a)
    for row in m1b["check_instances"]:
        if isinstance(row.get("admission"), dict):
            row["admission"].pop("source_disposition", None)
            row["admission"].pop("witness_origins", None)
            row["admission"].pop("nonselected_origins", None)
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m1b))

    # 2. Diverge current_authorization_ref on ONLY ONE source proof.
    m2 = copy.deepcopy(assessed)
    m2["inputs"]["admission_source_verifications"][0]["current_authorization_ref"] = (
        "sha256:" + "f" * 64
    )
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m2))

    # 3. Replace historical row's witness IDs and evidence_refs while keeping original witness_origins.
    m3 = copy.deepcopy(assessed)
    for row in m3["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "historical_reuse":
            forged_id = "sha256:" + "e" * 64
            row["admission"]["witness_result_id"] = forged_id
            row["admission"]["witness_result_ids"] = [forged_id]
            row["evidence_refs"] = [forged_id]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m3))

    # 4. Change satisfied current_run row's structural.native_status to failed.
    m4 = copy.deepcopy(assessed)
    for row in m4["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "current_run":
            row["structural"]["native_status"] = "failed"
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m4))

    # Positive control: legitimate v1 single-source T1-a Assessment passes readback.
    w_v1 = _two_check_actions_world(vulture_run2_executed=True)
    v1_auth = _multi_source_authority([w_v1["t1_adm"]], w_v1["universe"])
    v1_assessed = required_assessment.assess_required_obligations(
        universe=w_v1["universe"],
        expected=w_v1["expected"],
        evaluated_at=EVALUATED_AT,
        admission=w_v1["t1_adm"],
        receipt=w_v1["r2_receipt"],
        admission_source_authority=v1_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert v1_assessed["status"] == "passed"
    assert "admission_source_verification" in v1_assessed["inputs"]
    required_assessment.validate_assessment(v1_assessed)


def test_f11_r3_grouped_candidate_pass_cannot_mask_equivalent_fail():
    """F11: grouped PASS+FAIL in one candidate blocks without adjudication and resolves cleanly with adjudication."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(tach_hist_source=SOURCE, vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    r1_tach_pass = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-tach-grouped-pass",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_tach_fail = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="failed",
        result_origin="host",
        result_instance="actions-run-1-tach-grouped-fail",
        native_exit_code=1,
        evidence={"stderr": "fail"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_tach_unauth = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-tach-unauth",
        native_exit_code=0,
        evidence={"stdout": "rogue"},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(w["e_tach"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    r1_vult_pass = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-grouped",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(w["e_vult"]["rule_ref"]),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]

    def make_cand(entry, results, *, scope_id="sha256:run-1"):
        return historical_candidate(
            entry,
            results,
            historical_scope_id=scope_id,
            implementation=IMPLEMENTATION,
        )

    def origin_for(entry, res):
        return make_cand(entry, [res])["result_origins"][0]

    allowed_pairs = {
        (
            admission._digest(r1_tach_pass),
            admission._digest(origin_for(w["e_tach"], r1_tach_pass)),
        ),
        (
            admission._digest(r1_tach_fail),
            admission._digest(origin_for(w["e_tach"], r1_tach_fail)),
        ),
        (
            admission._digest(r1_vult_pass),
            admission._digest(origin_for(w["e_vult"], r1_vult_pass)),
        ),
    }

    def paired_origin_authority(ctx):
        orig_by_id = {o["result_id"]: o for o in ctx["result_origins"]}
        if len(orig_by_id) != len(ctx["results"]):
            return False
        return all(
            (admission._digest(res), admission._digest(orig_by_id[res["result_id"]]))
            in allowed_pairs
            for res in ctx["results"]
        )

    cand_vult = make_cand(w["e_vult"], [r1_vult_pass])
    key_t = f"{w['expected']['scope_id']}/{w['e_tach']['expected_check_ref']}"

    def eval_scenario(tach_cands, *, adjudications=(), as_of=None, adj_auth=None):
        t2 = admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=[proof_t, proof_v],
            historical_candidates=[cand_vult, *tach_cands],
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=paired_origin_authority,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            adjudications=adjudications,
            as_of=as_of,
            adjudication_authority=adj_auth,
        )
        src_auth = _multi_source_authority([t2], w["universe"])
        gi = dispatch.compose_current_gate_inputs(
            expected=w["expected"],
            universe=w["universe"],
            evaluated_at="2026-11-16T01:00:00Z",
            current_authorization=_df02_current_authorization(),
            source_authority=src_auth,
            historical_admission=t2,
            contract_sample=True,
        )
        assessed = required_assessment.assess_required_obligations(
            universe=w["universe"],
            expected=w["expected"],
            evaluated_at="2026-11-16T01:00:00Z",
            admission=gi["admission"],
            receipts=gi["receipts"],
            admission_source_authority=src_auth,
            admission_current_authorization=_df02_current_authorization(),
            admission_contract_sample=True,
        )
        required_assessment.validate_assessment(assessed)
        fail_count = len(t2["authenticated_failures_by_instance"].get(key_t, ()))
        return fail_count, t2["summary"]["skippable"], assessed["status"]

    # 1. PASS only -> 0 failures, 2 skippable, passed.
    assert eval_scenario([make_cand(w["e_tach"], [r1_tach_pass])]) == (0, 2, "passed")

    # 2. FAIL only -> 1 failure, 1 skippable, blocked.
    assert eval_scenario([make_cand(w["e_tach"], [r1_tach_fail])]) == (1, 1, "blocked")

    # 3. Split PASS & FAIL in both orders -> 1 failure, 1 skippable, blocked.
    c_pass = make_cand(w["e_tach"], [r1_tach_pass])
    c_fail = make_cand(w["e_tach"], [r1_tach_fail])
    for split_pair in ([c_pass, c_fail], [c_fail, c_pass]):
        assert eval_scenario(split_pair) == (1, 1, "blocked")

    # 4. Grouped PASS & FAIL in ONE candidate in both orders -> 1 failure, 1 skippable, blocked!
    for grouped_results in (
        [r1_tach_pass, r1_tach_fail],
        [r1_tach_fail, r1_tach_pass],
    ):
        assert eval_scenario([make_cand(w["e_tach"], grouped_results)]) == (
            1,
            1,
            "blocked",
        )

    # 5. Grouped candidate containing an unauthorized member -> 0 failures, 1 skippable, blocked.
    assert eval_scenario([make_cand(w["e_tach"], [r1_tach_pass, r1_tach_unauth])]) == (
        0,
        1,
        "blocked",
    )

    # 6. Positive control: valid verified adjudication clears grouped PASS+FAIL in both orders;
    #    expired adjudication blocks at final 01:00.
    valid_adj = {
        "scope_id": w["expected"]["scope_id"],
        "expected_check_ref": w["e_tach"]["expected_check_ref"],
        "disposition": "failure_superseded",
        "authority_ref": {"name": "qa-auth", "version": "1", "sha256": "a" * 64},
        "policy_ref": {"name": "reuse-pol", "version": "1", "sha256": "b" * 64},
        "decided_at": "2026-11-16T00:11:00Z",
        "valid_until": "2026-11-17T00:30:00Z",
        "revoked_at": None,
        "applies_to_result_ids": [r1_tach_fail["result_id"]],
        "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
    }
    expired_adj = {**valid_adj, "valid_until": "2026-11-16T00:30:00Z"}
    for grouped_results in (
        [r1_tach_pass, r1_tach_fail],
        [r1_tach_fail, r1_tach_pass],
    ):
        assert eval_scenario(
            [make_cand(w["e_tach"], grouped_results)],
            adjudications=[valid_adj],
            as_of="2026-11-16T00:12:00Z",
            adj_auth=lambda _ctx: True,
        ) == (1, 2, "passed")
        assert eval_scenario(
            [make_cand(w["e_tach"], grouped_results)],
            adjudications=[expired_adj],
            as_of="2026-11-16T00:12:00Z",
            adj_auth=lambda _ctx: True,
        ) == (1, 2, "blocked")


def test_f03_round3_omitted_expected_sha_enforces_digest_format_and_confined_paths(
    tmp_path,
):
    """F03 Round 3: omitted expected sha256 still rejects bad digest formats and path traversal; preserves empty dir & file."""
    from engineering_ci import execution

    w = _two_check_actions_world(vulture_run2_executed=False)
    tach_def = check_contract.definition_for("tach")
    vulture_def = check_contract.definition_for("vulture")
    reuse_pol = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    proof_t = pre_proof_for(w["e_tach"], source=SOURCE)
    proof_t["scope_id"] = w["expected"]["scope_id"]
    proof_v = pre_proof_for(w["e_vult"], source=SOURCE)
    proof_v["scope_id"] = w["expected"]["scope_id"]
    r1_vult = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(SOURCE),
        status="passed",
        result_origin="host",
        result_instance="actions-run-1-vult-f03r3",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(w["e_vult"]["rule_ref"]),
        input_refs=copy.deepcopy(w["e_vult"]["input_refs"]),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    cand_v = historical_candidate(
        w["e_vult"],
        r1_vult,
        historical_scope_id="sha256:run-1",
        implementation=IMPLEMENTATION,
    )

    art_dir = tmp_path / "art-dir"
    (art_dir / "docs").mkdir(parents=True)
    (art_dir / "docs" / "generated.md").write_text("# generated\n", encoding="utf-8")
    dir_edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "dependency_kind": "data",
        "requires_pass": True,
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "output_ref": {"kind": "directory", "path": "docs"},
    }
    ok_dir, _, closure_dir = execution.evaluate_edge(
        dir_edge, {"status": "passed"}, artifact_root=art_dir
    )
    assert ok_dir is True

    def run_for(edge, artifacts):
        return admission.admit_historical_reuse(
            w["expected"],
            pre_execution_proofs=[proof_t, proof_v],
            historical_candidates=[cand_v],
            reuse_policy=reuse_pol,
            current_authorization=w["auth"],
            historical_origin_authority=lambda _ctx: True,
            pre_execution_authority=lambda _ctx: True,
            authorization_authority=lambda _ctx: True,
            dependency_edges={"schema_version": 2, "edges": [edge]},
            available_prerequisite_artifacts=artifacts,
        )["pre_dispatch_summary"]["producer_rerun_refs"]

    # 1. Genuine measured closure without pre-declared sha256 allows reuse.
    assert run_for(dir_edge, [closure_dir]) == []

    # 2. Deleting top-level sha256 -> reruns gen-docs.
    no_sha = {k: v for k, v in closure_dir.items() if k != "sha256"}
    assert "prerequisite_action:gen-docs" in run_for(dir_edge, [no_sha])

    # 3. Invalid top-level sha256 ("x") -> reruns gen-docs.
    bad_top_sha = {**copy.deepcopy(closure_dir), "sha256": "x"}
    assert "prerequisite_action:gen-docs" in run_for(dir_edge, [bad_top_sha])

    # 4. Invalid member digest ("not-a-digest") -> reruns gen-docs.
    bad_member_sha = copy.deepcopy(closure_dir)
    bad_member_sha["materialized_file_digests"]["docs/generated.md"] = "not-a-digest"
    assert "prerequisite_action:gen-docs" in run_for(dir_edge, [bad_member_sha])

    # 5. Traversal path ("docs/../outside.txt") -> reruns gen-docs.
    traversal = copy.deepcopy(closure_dir)
    real_digest = traversal["materialized_file_digests"]["docs/generated.md"]
    traversal["materialized_files"] = ["docs/../outside.txt"]
    traversal["materialized_file_digests"] = {"docs/../outside.txt": real_digest}
    assert "prerequisite_action:gen-docs" in run_for(dir_edge, [traversal])

    # 6. Positive control: real empty directory closure allows reuse.
    art_empty = tmp_path / "art-empty"
    (art_empty / "docs").mkdir(parents=True)
    ok_empty, _, closure_empty = execution.evaluate_edge(
        dir_edge, {"status": "passed"}, artifact_root=art_empty
    )
    assert ok_empty is True and closure_empty["materialized_files"] == []
    assert run_for(dir_edge, [closure_empty]) == []

    # 7. Positive control: real file output without expected sha256 allows reuse.
    file_edge = {
        **dir_edge,
        "output_ref": {"kind": "file", "path": "docs/generated.md"},
    }
    ok_file, _, closure_file = execution.evaluate_edge(
        file_edge, {"status": "passed"}, artifact_root=art_dir
    )
    assert ok_file is True
    assert run_for(file_edge, [closure_file]) == []


def test_f06_round3_validate_assessment_rejects_failed_witness_bad_job_receipt_and_missing_witness_origins():
    """F06 Round 3: validate_assessment rejects failed witness_origins, malformed job_receipt_ref, and deleted witness_origins."""
    from engineering_ci.cli import dispatch

    w = _two_check_actions_world(vulture_run2_executed=False)
    src_auth = _multi_source_authority([w["t1_adm"], w["t2_adm"]], w["universe"])
    gate_inputs = dispatch.compose_current_gate_inputs(
        expected=w["expected"],
        universe=w["universe"],
        evaluated_at=EVALUATED_AT,
        current_authorization=_df02_current_authorization(),
        source_authority=src_auth,
        current_admission=w["t1_adm"],
        current_receipt=w["r2_receipt"],
        historical_admission=w["t2_adm"],
        contract_sample=True,
    )
    assessed = required_assessment.assess_required_obligations(
        universe=w["universe"],
        expected=w["expected"],
        evaluated_at=EVALUATED_AT,
        admission=gate_inputs["admission"],
        receipts=gate_inputs["receipts"],
        admission_source_authority=src_auth,
        admission_current_authorization=_df02_current_authorization(),
        admission_contract_sample=True,
    )
    assert assessed["status"] == "passed"
    required_assessment.validate_assessment(assessed)

    def rehash(doc):
        doc["assessment_ref"] = required_assessment._digest(
            {k: v for k, v in doc.items() if k != "assessment_ref"}
        )
        return doc

    # 1. Keep structural passed, flip current_run witness_origins native_status/native_exit_code to failed/1.
    m1 = copy.deepcopy(assessed)
    for row in m1["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "current_run":
            wid = row["admission"]["witness_result_id"]
            row["admission"]["witness_origins"][wid]["native_status"] = "failed"
            row["admission"]["witness_origins"][wid]["native_exit_code"] = 1
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m1))

    # 1b. Only native_exit_code=1 on current_run witness_origins is also rejected.
    m1b = copy.deepcopy(assessed)
    for row in m1b["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "current_run":
            wid = row["admission"]["witness_result_id"]
            row["admission"]["witness_origins"][wid]["native_exit_code"] = 1
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m1b))

    # 2. Mutate witness job_receipt_ref to an empty list.
    m2 = copy.deepcopy(assessed)
    for row in m2["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "current_run":
            wid = row["admission"]["witness_result_id"]
            row["admission"]["witness_origins"][wid]["job_receipt_ref"] = []
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m2))

    # 3. Delete historical row witness_origins while swapping witness_result_id/witness_result_ids/evidence_refs.
    m3 = copy.deepcopy(assessed)
    for row in m3["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "historical_reuse":
            forged = "sha256:" + "8" * 64
            del row["admission"]["witness_origins"]
            row["admission"]["witness_result_id"] = forged
            row["admission"]["witness_result_ids"] = [forged]
            row["evidence_refs"] = [forged]
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m3))

    # 4. Historical witness_origins carrying native_status=failed or native_exit_code=1 is rejected,
    #    while historical witness_origins omitting native_status/native_exit_code passes.
    m4 = copy.deepcopy(assessed)
    for row in m4["check_instances"]:
        if (row.get("admission") or {}).get("source_kind") == "historical_reuse":
            wid = row["admission"]["witness_result_id"]
            assert "native_exit_code" not in row["admission"]["witness_origins"][wid]
            row["admission"]["witness_origins"][wid]["native_status"] = "failed"
    with pytest.raises(
        required_assessment.RequiredAssessmentError,
        match="assessment_admission_source_invalid",
    ):
        required_assessment.validate_assessment(rehash(m4))
