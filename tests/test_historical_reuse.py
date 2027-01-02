"""#63 T2 historical reuse admission contract tests."""

import copy

import pytest

from engineering_ci import admission, check_contract, expected_checks, reconciliation

EVENT_CURRENT = {
    "base_ref": "refs/heads/main",
    "head_ref": "refs/heads/topic-b",
    "base_commit": "b" * 40,
    "head_commit": "c" * 40,
    "references": [],
}
EVENT_HISTORICAL = {
    "base_ref": "refs/heads/main",
    "head_ref": "refs/heads/topic-a",
    "base_commit": "a" * 40,
    "head_commit": "1" * 40,
    "references": [],
}
STRONG_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="c" * 64,
    verified_scope=["src/pkg/module.py"],
    scope_kind="check_input_closure",
)
CHANGED_PATHS_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="c" * 64,
    verified_scope=["src/pkg/module.py"],
    scope_kind="changed_paths",
    binding_status="content_digest",
)
OTHER_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="e" * 64,
    verified_scope=["src/pkg/module.py"],
    scope_kind="check_input_closure",
)
SELECTION_RULE = {
    "name": "engineering-ci.selection",
    "version": "1",
    "sha256": "a" * 64,
}
RULE_TACH = check_contract.rule_ref("tach", 1, digest="b" * 64)
PROFILE_REF = {"name": "org/engineering", "version": "1"}
IMPLEMENTATION = {
    "implementation_id": "eci.test.tach-checker",
    "implementation_version": "1",
    "implementation_sha256": "d" * 64,
}
REPORT_REF = {
    "kind": reconciliation.EXECUTION_REPORT_KIND,
    "schema_version": 1,
    "sha256": "9" * 64,
}
AUTH = {
    "phase": "pre_publish",
    "action": "validate",
    "target_ref": "refs/heads/main",
}


def make_entry(*, source=STRONG_SOURCE, event=EVENT_CURRENT, **changes):
    definition = check_contract.definition_for("tach")
    entry = {
        "name": "tach",
        "check_id": definition.check_id,
        "definition_version": definition.definition_version,
        "definition_status": "resolved",
        "event_ref": copy.deepcopy(event),
        "selection_rule_ref": copy.deepcopy(SELECTION_RULE),
        "rule_ref": copy.deepcopy(RULE_TACH),
        "rule_status": "resolved",
        "profile_ref": copy.deepcopy(PROFILE_REF),
        "applicability": {"status": "selected", "reason": "selected-test"},
        "policy_status": "unknown",
        "source_ref": copy.deepcopy(source),
        "input_refs": [],
        "baseline_ref": None,
    }
    entry.update(changes)
    entry["expected_check_ref"] = expected_checks.entry_identity(entry)
    return entry


def make_projection(entry, *, source=STRONG_SOURCE, event=EVENT_CURRENT):
    entries = [entry] if isinstance(entry, dict) else list(entry)
    projection = {
        "kind": expected_checks.EXPECTED_KIND,
        "schema_version": 1,
        "projection_source": "check_scope",
        "status": "partial",
        "reason": "test",
        "selection_rule_ref": copy.deepcopy(SELECTION_RULE),
        "definitions_status": "requested_names_complete",
        "applicability_status": "requested_scope",
        "consumer": None,
        "profile_ref": copy.deepcopy(PROFILE_REF),
        "profile_source": "org-governance",
        "consumer_completeness": "not_claimed",
        "observed_input_closure_status": "not_observed",
        "event_ref": copy.deepcopy(event),
        "source_ref": copy.deepcopy(source),
        "checks": entries,
        "non_check_obligations": [],
        "missing": [],
        "conflicts": [],
    }
    projection["scope_id"] = expected_checks.scope_identity(
        projection["consumer"],
        projection["profile_ref"],
        projection["profile_source"],
        event,
        source,
        SELECTION_RULE,
    )
    projection["expected_set_ref"] = expected_checks.set_identity(
        entries, (), schema_version=1
    )
    return projection


def native(
    *, status="passed", source=STRONG_SOURCE, rule=RULE_TACH, profile_ref=PROFILE_REF
):
    definition = check_contract.definition_for("tach")
    exit_code = 0 if status == "passed" else 1 if status == "failed" else None
    return check_contract.native_result(
        definition,
        source=copy.deepcopy(source),
        status=status,
        result_origin="host",
        result_instance="historical-run-1",
        native_exit_code=exit_code,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(profile_ref),
        tool=check_contract.tool_ref("tach/check"),
    )


def pre_proof_for(
    entry,
    *,
    source=STRONG_SOURCE,
    status="verified_candidate_inputs",
    changed_paths_content_digest=None,
):
    definition = check_contract.definition_for(entry["name"])
    source_ref = copy.deepcopy(source)
    if status == "verified_candidate_inputs":
        check_contract.validate_source_ref(source_ref)
    if changed_paths_content_digest is None:
        expected_source = entry.get("source_ref") or {}
        if (
            expected_source.get("scope_kind") == "changed_paths"
            and isinstance(source_ref, dict)
            and source_ref.get("scope_kind")
            in {"check_input_closure", "full_input_closure"}
            and set(expected_source.get("verified_input_scope") or ())
            < set(source_ref.get("verified_input_scope") or ())
        ):
            changed_paths_content_digest = expected_source.get("content_digest")
    proof = {
        "phase": "pre_execution",
        "check_name": entry["name"],
        "check_id": definition.check_id,
        "definition_version": definition.definition_version,
        "scope_id": None,
        "expected_check_ref": entry["expected_check_ref"],
        "execution_context": "host",
        "execution_started": False,
        "trusted": False,
        "required": False,
        "status": status,
        "reason": None
        if status == "verified_candidate_inputs"
        else "fixture_unverified",
        "source_ref": source_ref if status == "verified_candidate_inputs" else None,
        "rule_ref": copy.deepcopy(entry.get("rule_ref")),
        "rule_source_ref": None,
        "profile_ref": copy.deepcopy(entry.get("profile_ref")),
        "baseline_ref": copy.deepcopy(entry.get("baseline_ref")),
        "baseline_source_ref": None,
        "environment_inputs": None,
        "tool_identities": None,
        "prerequisite_inputs": (),
        "changed_paths_content_digest": changed_paths_content_digest,
        "overlay_subset_paths": [],
    }
    proof["closure_digest"] = admission._recompute_closure_digest(proof)
    return proof


def result_origin_for(result, *, report_ref=REPORT_REF):
    return {
        "result_id": result["result_id"],
        "run_ref": "run/099",
        "attempt_ref": "attempt/1",
        "runner_ref": "execution:host",
        "result_origin": result["result_origin"],
        "report_ref": copy.deepcopy(report_ref),
        "job_receipt_ref": "sha256:" + ("e" * 64),
    }


def historical_candidate(
    entry,
    result,
    *,
    historical_scope_id="sha256:historical-scope",
    implementation=IMPLEMENTATION,
    applicability=None,
):
    results = [result] if isinstance(result, dict) else list(result)
    return {
        "historical_scope_id": historical_scope_id,
        "historical_expected_check_ref": entry["expected_check_ref"],
        "historical_event_ref": copy.deepcopy(EVENT_HISTORICAL),
        "result_origins": [result_origin_for(item) for item in results],
        "results": [copy.deepcopy(item) for item in results],
        "verification_implementation": copy.deepcopy(implementation),
        "check_name": entry["name"],
        "check_id": entry["check_id"],
        "definition_version": entry["definition_version"],
        "applicability": copy.deepcopy(
            applicability if applicability is not None else entry.get("applicability")
        ),
    }


def reuse_policy(**changes):
    definition = check_contract.definition_for("tach")
    policy = {
        "approved_implementations": [
            {
                "check_id": definition.check_id,
                "definition_version": definition.definition_version,
                "implementation_id": IMPLEMENTATION["implementation_id"],
                "implementation_version": IMPLEMENTATION["implementation_version"],
                "implementation_sha256": IMPLEMENTATION["implementation_sha256"],
            }
        ],
    }
    policy.update(changes)
    return policy


def accept_all(_context):
    return True


def reject_all(_context):
    return False


def admit(
    projection,
    proof,
    candidate,
    *,
    historical_origin_authority=accept_all,
    pre_execution_authority=accept_all,
    authorization_authority=accept_all,
    current_authorization=AUTH,
    reuse_policy_value=None,
):
    proofs = [proof] if proof is not None else []
    return admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=proofs,
        historical_candidates=[candidate],
        reuse_policy=reuse_policy_value or reuse_policy(),
        current_authorization=current_authorization,
        historical_origin_authority=historical_origin_authority,
        pre_execution_authority=pre_execution_authority,
        authorization_authority=authorization_authority,
    )


def setup_equivalent(*, historical_status="passed"):
    current_entry = make_entry(event=EVENT_CURRENT)
    historical_entry = make_entry(event=EVENT_HISTORICAL)
    projection = make_projection(current_entry, event=EVENT_CURRENT)
    result = native(status=historical_status, source=STRONG_SOURCE)
    proof = pre_proof_for(current_entry, source=STRONG_SOURCE)
    proof["scope_id"] = projection["scope_id"]
    candidate = historical_candidate(historical_entry, result)
    return projection, proof, candidate, current_entry, historical_entry, result


def test_equivalent_closed_source_historical_pass_is_admitted():
    projection, proof, candidate, current_entry, historical_entry, result = (
        setup_equivalent()
    )

    decision = admit(projection, proof, candidate)

    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"
    coverage = decision["accepted_coverage_by_instance"][key]
    assert decision["kind"] == admission.HISTORICAL_REUSE_KIND
    assert decision["receipt_ref"] is None
    assert decision["status"] == "admitted"
    assert decision["remaining_work"] == []
    assert coverage["admitted"] is True
    assert coverage["source_kind"] == "historical_reuse"
    assert coverage["historical_scope_id"] == candidate["historical_scope_id"]
    assert (
        coverage["historical_expected_check_ref"]
        == historical_entry["expected_check_ref"]
    )
    assert (
        coverage["historical_expected_check_ref"] != current_entry["expected_check_ref"]
    )
    assert coverage["result_origins"][0]["run_ref"] == "run/099"
    assert coverage["equivalence_basis"]["verified"] is True
    assert coverage["equivalence_basis"]["origin_authenticated"] is True
    assert coverage["equivalence_basis"]["current_phase"] == "pre_publish"
    assert coverage["result_ids"] == [result["result_id"]]
    assert (
        "fixture_authority_verifiers_are_not_production_trust"
        in decision["limitations"]
    )


def test_self_declared_flags_without_origin_authority_remain_unresolved():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    decision = admit(
        projection,
        proof,
        candidate,
        historical_origin_authority=None,
    )

    assert decision["status"] == "unknown"
    assert decision["remaining_work"][0]["reason"] == (
        "historical_origin_authority_missing"
    )


def test_origin_authority_rejection_blocks_matching_native_inputs():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    decision = admit(
        projection,
        proof,
        candidate,
        historical_origin_authority=reject_all,
    )

    assert decision["remaining_work"][0]["reason"] == "historical_origin_not_accepted"


def test_fake_pre_execution_proof_without_authority_is_rejected():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    decision = admit(
        projection,
        proof,
        candidate,
        pre_execution_authority=None,
    )

    assert decision["remaining_work"][0]["reason"] == "pre_execution_authority_missing"


def test_tampered_closure_digest_is_rejected():
    projection, proof, candidate, _, _, _ = setup_equivalent()
    proof["closure_digest"] = "sha256:" + ("0" * 64)

    decision = admit(projection, proof, candidate)

    assert decision["remaining_work"][0]["reason"] == (
        "pre_execution_closure_digest_mismatch"
    )


def test_phase_authorization_difference_yields_separate_outcomes():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    def only_pre_publish(context):
        return context["current_authorization"]["phase"] == "pre_publish"

    admitted = admit(
        projection,
        proof,
        candidate,
        authorization_authority=only_pre_publish,
        current_authorization={**AUTH, "phase": "pre_publish"},
    )
    blocked = admit(
        projection,
        proof,
        candidate,
        authorization_authority=only_pre_publish,
        current_authorization={**AUTH, "phase": "post_publish"},
    )

    assert admitted["status"] == "admitted"
    assert blocked["remaining_work"][0]["reason"] == "current_authorization_unverified"


def test_candidate_digest_authorization_difference():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    def only_candidate_a(context):
        return context["current_authorization"].get("candidate_digest") == "cand-a"

    admitted = admit(
        projection,
        proof,
        candidate,
        authorization_authority=only_candidate_a,
        current_authorization={**AUTH, "candidate_digest": "cand-a"},
    )
    blocked = admit(
        projection,
        proof,
        candidate,
        authorization_authority=only_candidate_a,
        current_authorization={**AUTH, "candidate_digest": "cand-b"},
    )

    assert admitted["status"] == "admitted"
    assert blocked["remaining_work"][0]["reason"] == "current_authorization_unverified"


def test_unapproved_implementation_blocks_reuse():
    projection, proof, candidate, _, _, _ = setup_equivalent()
    candidate["verification_implementation"] = {
        "implementation_id": "eci.pr.fixed-pass",
        "implementation_version": "1",
        "implementation_sha256": "f" * 64,
    }

    decision = admit(projection, proof, candidate)

    assert decision["remaining_work"][0]["reason"] == (
        "verification_implementation_unapproved"
    )


def test_result_origin_membership_mismatch_raises():
    projection, proof, candidate, _, _, result = setup_equivalent()
    candidate["result_origins"][0]["result_id"] = "missing-result"

    with pytest.raises(admission.AdmissionError) as error:
        admit(projection, proof, candidate)
    assert error.value.code == "historical_result_origin_membership_mismatch"
    assert result["result_id"] != "missing-result"


def test_source_content_mismatch_keeps_remaining_work():
    projection, proof, candidate, current_entry, _, _ = setup_equivalent()
    other = native(status="passed", source=OTHER_SOURCE)
    candidate["results"] = [other]
    candidate["result_origins"] = [result_origin_for(other)]

    decision = admit(projection, proof, candidate)

    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"
    coverage = decision["accepted_coverage_by_instance"][key]
    assert decision["status"] == "rejected"
    assert coverage["admitted"] is False
    assert coverage["reasons"] == ["source_content_mismatch"]


def test_changed_paths_pre_proof_is_not_reused():
    current_entry = make_entry(source=CHANGED_PATHS_SOURCE)
    projection = make_projection(current_entry, source=CHANGED_PATHS_SOURCE)
    proof = pre_proof_for(current_entry, source=CHANGED_PATHS_SOURCE)
    proof["scope_id"] = projection["scope_id"]
    historical_entry = make_entry(event=EVENT_HISTORICAL)
    candidate = historical_candidate(
        historical_entry, native(status="passed", source=STRONG_SOURCE)
    )

    decision = admit(projection, proof, candidate)

    assert decision["status"] == "unknown"
    assert decision["remaining_work"][0]["reason"] == "pre_execution_source_unverified"


def test_verified_native_fail_is_not_successful_coverage():
    projection, proof, candidate, current_entry, _, result = setup_equivalent(
        historical_status="failed"
    )

    decision = admit(projection, proof, candidate)

    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"
    coverage = decision["accepted_coverage_by_instance"][key]
    assert coverage["admitted"] is False
    assert coverage["origin_status"] == "verified"
    assert coverage["obligation_status"] == "unsatisfied"
    assert coverage["reasons"] == ["verified_native_fail_not_reusable_as_coverage"]
    assert result["status"] == "failed"


def test_missing_pre_execution_proof_keeps_remaining_work():
    projection, _, candidate, _, _, _ = setup_equivalent()

    decision = admit(projection, None, candidate)

    assert decision["status"] == "unknown"
    assert decision["remaining_work"][0]["reason"] == "pre_execution_proof_missing"


def test_rule_mismatch_rejects_reuse():
    projection, proof, candidate, _, _, _ = setup_equivalent()
    other_rule = check_contract.rule_ref("tach", 1, digest="f" * 64)
    other = native(status="passed", source=STRONG_SOURCE, rule=other_rule)
    candidate["results"] = [other]
    candidate["result_origins"] = [result_origin_for(other)]

    decision = admit(projection, proof, candidate)

    assert decision["remaining_work"][0]["reason"] == "rule_mismatch"


def test_policy_can_forbid_check_reuse():
    projection, proof, candidate, _, _, _ = setup_equivalent()

    decision = admit(
        projection,
        proof,
        candidate,
        reuse_policy_value=reuse_policy(permitted_check_ids=["eci/other"]),
    )

    assert decision["remaining_work"][0]["reason"] == "reuse_policy_check_not_permitted"


def test_historical_not_applicable_execution_may_cover_current_required():
    """Historical obligation decision must not transfer; real PASS still reusable."""
    projection, proof, candidate, current_entry, _, result = setup_equivalent()
    candidate["applicability"] = {"status": "not_applicable", "reason": "old-phase"}

    decision = admit(projection, proof, candidate)

    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"
    coverage = decision["accepted_coverage_by_instance"][key]
    assert decision["status"] == "admitted"
    assert coverage["admitted"] is True
    assert coverage["source_kind"] == "historical_reuse"
    assert coverage["result_ids"] == [result["result_id"]]
    assert decision["remaining_work"] == []


SUBSET_CHANGED_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="a" * 64,
    verified_scope=["src/pkg/module.py"],
    scope_kind="changed_paths",
    binding_status="content_digest",
)
EXPANDED_CLOSED_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="b" * 64,
    verified_scope=["src/pkg/module.py", "src/pkg/extra.py"],
    scope_kind="check_input_closure",
)


def test_weak_expected_promoted_by_authenticated_closed_p0_is_admitted():
    """X≠Y changed_paths→closed expansion with bound subset digest is admitted."""
    current_entry = make_entry(source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT)
    historical_entry = make_entry(event=EVENT_HISTORICAL)
    projection = make_projection(
        current_entry, source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT
    )
    result = native(status="passed", source=EXPANDED_CLOSED_SOURCE)
    proof = pre_proof_for(
        current_entry,
        source=EXPANDED_CLOSED_SOURCE,
        changed_paths_content_digest="a" * 64,
    )
    proof["scope_id"] = projection["scope_id"]
    candidate = historical_candidate(historical_entry, result)

    decision = admit(projection, proof, candidate)

    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"
    coverage = decision["accepted_coverage_by_instance"][key]
    assert current_entry["source_ref"]["content_digest"] == "a" * 64
    assert proof["source_ref"]["content_digest"] == "b" * 64
    assert proof["changed_paths_content_digest"] == "a" * 64
    assert decision["status"] == "admitted"
    assert coverage["admitted"] is True
    assert coverage["equivalence_basis"]["closed_source_scope_kind"] == (
        "check_input_closure"
    )


def test_forged_changed_paths_digest_blocks_expansion_reuse():
    current_entry = make_entry(source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT)
    historical_entry = make_entry(event=EVENT_HISTORICAL)
    projection = make_projection(
        current_entry, source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT
    )
    result = native(status="passed", source=EXPANDED_CLOSED_SOURCE)
    proof = pre_proof_for(
        current_entry,
        source=EXPANDED_CLOSED_SOURCE,
        changed_paths_content_digest="a" * 64,
    )
    proof["scope_id"] = projection["scope_id"]
    # Forge the subset digest without rebinding closure_digest.
    proof["changed_paths_content_digest"] = "f" * 64
    candidate = historical_candidate(historical_entry, result)

    decision = admit(projection, proof, candidate)

    assert decision["remaining_work"][0]["reason"] == (
        "pre_execution_closure_digest_mismatch"
    )


def test_missing_changed_paths_digest_blocks_x_neq_y_expansion():
    current_entry = make_entry(source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT)
    historical_entry = make_entry(event=EVENT_HISTORICAL)
    projection = make_projection(
        current_entry, source=SUBSET_CHANGED_SOURCE, event=EVENT_CURRENT
    )
    result = native(status="passed", source=EXPANDED_CLOSED_SOURCE)
    proof = pre_proof_for(
        current_entry,
        source=EXPANDED_CLOSED_SOURCE,
        changed_paths_content_digest=None,
    )
    # Force absence even if helper would auto-fill.
    proof["changed_paths_content_digest"] = None
    proof["closure_digest"] = admission._recompute_closure_digest(proof)
    proof["scope_id"] = projection["scope_id"]
    candidate = historical_candidate(historical_entry, result)

    decision = admit(projection, proof, candidate)

    assert decision["remaining_work"][0]["reason"] == (
        "expected_source_content_digest_mismatch"
    )


def test_does_not_require_current_receipt_input():
    projection, proof, candidate, _, _, _ = setup_equivalent()
    decision = admit(projection, proof, candidate)
    assert decision["receipt_ref"] is None
    assert (
        "current_receipt_not_required_for_pre_execution_reuse"
        in decision["limitations"]
    )


def test_malformed_reuse_policy_raises():
    projection, proof, candidate, _, _, _ = setup_equivalent()
    with pytest.raises(admission.AdmissionError) as error:
        admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=[candidate],
            reuse_policy={"unknown": True},
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
        )
    assert error.value.code == "reuse_policy_invalid"


def test_new017_shared_historical_scope_and_expected_ref_selection_is_order_invariant():
    projection, proof, candidate_a, _, historical_entry, _ = setup_equivalent()
    result_b = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=STRONG_SOURCE,
        status="passed",
        result_origin="host",
        result_instance="historical-run-2",
        native_exit_code=0,
        evidence={"stdout": "alt"},
        rule_ref=copy.deepcopy(RULE_TACH),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("tach/check"),
    )
    candidate_b = historical_candidate(historical_entry, result_b)
    assert candidate_a["historical_scope_id"] == candidate_b["historical_scope_id"]
    assert (
        candidate_a["historical_expected_check_ref"]
        == candidate_b["historical_expected_check_ref"]
    )
    assert (
        candidate_a["results"][0]["result_id"] != candidate_b["results"][0]["result_id"]
    )

    first = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[candidate_a, candidate_b],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
    )
    second = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[candidate_b, candidate_a],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
    )

    assert first["status"] == "admitted"
    assert second["status"] == "admitted"
    assert first["entries"] == second["entries"]
    assert (
        first["accepted_coverage_by_instance"]
        == second["accepted_coverage_by_instance"]
    )


def test_r3_equivalence_dimensions_never_infer_unexamined_as_equal():
    """IP08.R3: unexamined dimensions never collapse to True in project_equivalence_basis."""
    from engineering_ci import admission_equivalence

    _projection, proof, _candidate, _entry, _hist, result = setup_equivalent()
    assert "execution" not in dir(admission)

    # Early exit when pre_proof is unverified leaves source/rule/profile unexamined.
    bad_proof = {**proof, "status": "unverified"}
    comp = admission_equivalence.compare_pre_execution_to_historical_result(
        bad_proof, result
    )
    assert comp["equivalent"] is False
    assert comp["trusted"] is False
    assert comp["dimensions"]["pre_execution_proof"] == "different"
    assert comp["dimensions"]["source_content"] == "unexamined"
    assert comp["dimensions"]["rule"] == "unexamined"
    assert comp["dimensions"]["profile"] == "unexamined"

    basis = admission_equivalence.project_equivalence_basis(
        bad_proof, [comp], origin_authenticated=True
    )
    assert basis["verified"] is False
    assert basis["raw_native_source_digest_equal"] is False
    assert basis["raw_native_rule_and_profile_equal"] is False
    assert basis["dimensions"]["source_content"] == "unexamined"

    # Multi-mismatch captures every differing dimension without dropping later checks.
    other_rule = check_contract.rule_ref("tach", 1, digest="f" * 64)
    multi_bad = native(status="passed", source=OTHER_SOURCE, rule=other_rule)
    comp_multi = admission_equivalence.compare_pre_execution_to_historical_result(
        proof, multi_bad
    )
    assert comp_multi["equivalent"] is False
    assert "source_content_mismatch" in comp_multi["mismatch_reasons"]
    assert "rule_mismatch" in comp_multi["mismatch_reasons"]
    assert comp_multi["dimensions"]["source_content"] == "different"
    assert comp_multi["dimensions"]["rule"] == "different"
    basis_multi = admission_equivalence.project_equivalence_basis(
        proof, [comp_multi], origin_authenticated=True
    )
    assert basis_multi["raw_native_source_digest_equal"] is False
    assert basis_multi["raw_native_rule_and_profile_equal"] is False


def test_r3_verified_historical_fail_blocks_pass_until_non_conflicting_adjudication():
    """IP08.R3: verified input-equivalent historical FAIL blocks passing sibling unless adjudicated."""
    projection, proof, cand_pass, current_entry, historical_entry, _res_pass = (
        setup_equivalent(historical_status="passed")
    )
    res_fail = native(status="failed", source=STRONG_SOURCE)
    cand_fail = historical_candidate(
        historical_entry, res_fail, historical_scope_id="sha256:historical-scope-fail"
    )
    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"

    # 1. Both input orders: verified historical FAIL blocks equivalent PASS without adjudication.
    for pair in ([cand_pass, cand_fail], [cand_fail, cand_pass]):
        blocked = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=pair,
            reuse_policy=reuse_policy(),
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
        )
        assert blocked["status"] == "unknown"
        assert blocked["accepted_coverage_by_instance"][key]["admitted"] is False
        assert (
            "verified_native_fail_not_reusable_as_coverage"
            in blocked["accepted_coverage_by_instance"][key]["reasons"]
        )
        assert (
            "historical_failure_conflict_unresolved"
            in blocked["accepted_coverage_by_instance"][key]["reasons"]
        )
        assert len(blocked["authenticated_failures_by_instance"][key]) == 1
        assert len(blocked["candidate_evaluations_by_instance"][key]) == 2

    def make_adj(
        *,
        disposition="failure_superseded",
        authority_name="org-qa",
        valid_until="2026-06-01T00:00:00Z",
        revoked_at=None,
    ):
        return {
            "scope_id": projection["scope_id"],
            "expected_check_ref": current_entry["expected_check_ref"],
            "disposition": disposition,
            "authority_ref": {
                "name": authority_name,
                "version": "1",
                "sha256": "a" * 64,
            },
            "policy_ref": {"name": "reuse-policy", "version": "1", "sha256": "b" * 64},
            "decided_at": "2026-01-01T00:00:00Z",
            "valid_until": valid_until,
            "revoked_at": revoked_at,
            "applies_to_result_ids": [res_fail["result_id"]],
            "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
            "reason": "flaky_infra_superseded",
        }

    # 2. Missing as_of fails closed even with an otherwise valid adjudication.
    no_time = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[cand_pass, cand_fail],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        adjudications=[make_adj()],
        as_of=None,
    )
    assert no_time["accepted_coverage_by_instance"][key]["admitted"] is False

    # 3. Authorized, active, non-conflicting adjudication at as_of admits the passing witness.
    admitted = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[cand_pass, cand_fail],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        adjudications=[make_adj()],
        as_of="2026-02-01T00:00:00Z",
        adjudication_authority=accept_all,
    )
    assert admitted["status"] == "admitted"
    assert admitted["accepted_coverage_by_instance"][key]["admitted"] is True
    assert admitted["remaining_work"] == []

    # 4. Conflicting active adjudications block reuse (historical_adjudication_conflict).
    conflicted = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[cand_pass, cand_fail],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        adjudications=[
            make_adj(disposition="failure_superseded", authority_name="org-qa"),
            make_adj(disposition="conflict_resolved", authority_name="org-sec"),
        ],
        as_of="2026-02-01T00:00:00Z",
        adjudication_authority=accept_all,
    )
    assert conflicted["accepted_coverage_by_instance"][key]["admitted"] is False
    assert (
        "historical_adjudication_conflict"
        in conflicted["accepted_coverage_by_instance"][key]["reasons"]
    )

    # 5. Revoked or authority-rejected adjudication stays blocked.
    for bad_adj, auth_fn in (
        (make_adj(revoked_at="2026-01-15T00:00:00Z"), accept_all),
        (make_adj(valid_until="2026-01-15T00:00:00Z"), accept_all),
        (make_adj(), reject_all),
    ):
        denied = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=[cand_pass, cand_fail],
            reuse_policy=reuse_policy(),
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            adjudications=[bad_adj],
            as_of="2026-02-01T00:00:00Z",
            adjudication_authority=auth_fn,
        )
        assert denied["accepted_coverage_by_instance"][key]["admitted"] is False


def test_r3_pre_dispatch_consumes_ruleset_observation_and_data_producer_closure():
    """IP08.R3 + #189 early read-only interfaces + DATA prerequisite producer rerun."""
    from engineering_ci import required_assessment_protection as rap

    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="1" * 64)

    entry_v = make_entry(
        name="vulture",
        check_id=vulture_def.check_id,
        definition_version=vulture_def.definition_version,
        rule_ref=copy.deepcopy(rule_vulture),
    )
    entry_t = make_entry()
    projection = make_projection([entry_v, entry_t])

    res_v = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="hist-v-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule_vulture),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    res_t_old = native(status="passed", source=OTHER_SOURCE)
    res_t_eq = native(status="passed", source=STRONG_SOURCE)

    proof_v = pre_proof_for(entry_v, source=STRONG_SOURCE)
    proof_v["scope_id"] = projection["scope_id"]
    proof_t = pre_proof_for(entry_t, source=STRONG_SOURCE)
    proof_t["scope_id"] = projection["scope_id"]

    cand_v = historical_candidate(entry_v, res_v)
    cand_t_changed = historical_candidate(entry_t, res_t_old)
    cand_t_eq = historical_candidate(entry_t, res_t_eq)

    policy = {
        "approved_implementations": [
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    data_edges = [
        {
            "kind": "data",
            "producer_ref": {"kind": "check", "name": "vulture"},
            "consumer_ref": {"kind": "check", "name": "tach"},
            "artifact_id": "vulture-index.json",
        }
    ]

    # 1. Tach changed (must execute) and vulture's DATA artifact is MISSING ->
    #    vulture MUST NOT be skipped (pulled into producer_rerun_refs).
    missing_data = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=data_edges,
        available_prerequisite_artifacts=[],
    )
    pre_miss = missing_data["pre_dispatch_summary"]
    assert entry_v["expected_check_ref"] in pre_miss["producer_rerun_refs"]
    assert entry_v["expected_check_ref"] in pre_miss["execution_required_refs"]
    assert entry_t["expected_check_ref"] in pre_miss["execution_required_refs"]
    assert pre_miss["skippable_check_refs"] == []

    # 2. Same scenario with vulture's DATA artifact verified available ->
    #    vulture stays skippable and ONLY tach must execute!
    ready_data = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=data_edges,
        available_prerequisite_artifacts=["vulture-index.json"],
    )
    pre_ready = ready_data["pre_dispatch_summary"]
    assert pre_ready["producer_rerun_refs"] == []
    assert pre_ready["skippable_check_refs"] == [entry_v["expected_check_ref"]]
    assert pre_ready["execution_required_refs"] == [entry_t["expected_check_ref"]]

    # 3. Both equivalent + complete ruleset_observation requiring native context "tach" ->
    #    tach stays in native_context_rerun_refs (cannot skip), vulture stays skippable.
    ruleset_obs = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "tach", "integration_id": 1}]
                },
            }
        ],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    native_ctx = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_eq],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        ruleset_observation=ruleset_obs,
        dependency_edges=data_edges,
        available_prerequisite_artifacts=["vulture-index.json"],
    )
    pre_ctx = native_ctx["pre_dispatch_summary"]
    assert pre_ctx["ruleset_observation_status"] == "complete"
    assert pre_ctx["native_context_rerun_refs"] == [entry_t["expected_check_ref"]]
    assert pre_ctx["skippable_check_refs"] == [entry_v["expected_check_ref"]]
    assert pre_ctx["execution_required_refs"] == [entry_t["expected_check_ref"]]

    # 4. Malformed / incomplete ruleset_observation fails closed -> ZERO checks skippable.
    malformed_obs = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=["malformed-entry"],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    incomplete_ctx = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_eq],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        ruleset_observation=malformed_obs,
    )
    assert (
        incomplete_ctx["pre_dispatch_summary"]["ruleset_observation_status"]
        == "incomplete"
    )
    assert incomplete_ctx["pre_dispatch_summary"]["skippable_check_refs"] == []
    assert len(incomplete_ctx["pre_dispatch_summary"]["execution_required_refs"]) == 2


def test_f01_r3_minimal_or_unverified_adjudication_cannot_clear_historical_fail():
    """F01: R3 requires verified authority, evidence refs, scope, and origin binding on adjudications."""
    projection, proof, cand_pass, current_entry, historical_entry, _res_pass = (
        setup_equivalent(historical_status="passed")
    )
    res_fail = native(status="failed", source=STRONG_SOURCE)
    cand_fail = historical_candidate(
        historical_entry, res_fail, historical_scope_id="sha256:historical-scope-fail"
    )
    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"

    # Reviewer counterexample: minimal adjudication omitting authority/policy/origin and verifier.
    minimal_adj = {
        "scope_id": projection["scope_id"],
        "expected_check_ref": current_entry["expected_check_ref"],
        "applies_to_result_ids": [res_fail["result_id"]],
        "decided_at": "2026-01-01T00:00:00Z",
        "disposition": "failure_superseded",
    }
    for pair in ([cand_pass, cand_fail], [cand_fail, cand_pass]):
        blocked_min = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=pair,
            reuse_policy=reuse_policy(),
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            adjudications=[minimal_adj],
            as_of="2026-02-01T00:00:00Z",
            adjudication_authority=None,
        )
        assert blocked_min["summary"]["remaining"] == 1
        assert blocked_min["summary"]["skippable"] == 0
        assert blocked_min["accepted_coverage_by_instance"][key]["admitted"] is False

    full_adj = {
        "scope_id": projection["scope_id"],
        "expected_check_ref": current_entry["expected_check_ref"],
        "disposition": "failure_superseded",
        "authority_ref": {"name": "org-qa", "version": "1", "sha256": "a" * 64},
        "policy_ref": {"name": "reuse-policy", "version": "1", "sha256": "b" * 64},
        "decided_at": "2026-01-01T00:00:00Z",
        "valid_until": "2026-06-01T00:00:00Z",
        "revoked_at": None,
        "applies_to_result_ids": [res_fail["result_id"]],
        "applies_to_origin": {"run_ref": "run/099", "attempt_ref": "attempt/1"},
        "reason": "flaky_infra_superseded",
    }

    # Each individual missing/wrong-type proof keeps the failure blocking.
    invalid_variants = [
        (full_adj, None),
        ({**full_adj, "authority_ref": None}, accept_all),
        ({**full_adj, "policy_ref": None}, accept_all),
        ({k: v for k, v in full_adj.items() if k != "applies_to_origin"}, accept_all),
        ({**full_adj, "applies_to_origin": "run/099"}, accept_all),
        ({**full_adj, "applies_to_origin": {}}, accept_all),
        (
            {
                **full_adj,
                "applies_to_origin": {
                    "run_ref": "run/OTHER",
                    "attempt_ref": "attempt/1",
                },
            },
            accept_all,
        ),
    ]
    for bad_adj, verifier in invalid_variants:
        blocked = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=[cand_pass, cand_fail],
            reuse_policy=reuse_policy(),
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            adjudications=[bad_adj],
            as_of="2026-02-01T00:00:00Z",
            adjudication_authority=verifier,
        )
        assert blocked["summary"]["remaining"] == 1
        assert blocked["summary"]["skippable"] == 0

    # Positive control: full verified adjudication clears pre-dispatch skip while preserving failure & adjudication.
    passed = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[cand_pass, cand_fail],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        adjudications=[full_adj],
        as_of="2026-02-01T00:00:00Z",
        adjudication_authority=accept_all,
    )
    assert passed["summary"]["remaining"] == 0
    assert passed["summary"]["skippable"] == 1
    assert len(passed["superseded_failures_by_instance"][key]) == 1
    assert len(passed["authenticated_failures_by_instance"][key]) == 1
    assert len(passed["applied_adjudications"]) == 1


def test_f03_r3_native_data_edges_transitive_closure_and_strict_artifact_binding():
    """F03: native dependency_contract edges, transitive DATA chain, strict sha256/verified binding, policy_only control."""
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="1" * 64)

    entry_v = make_entry(
        name="vulture",
        check_id=vulture_def.check_id,
        definition_version=vulture_def.definition_version,
        rule_ref=copy.deepcopy(rule_vulture),
    )
    entry_t = make_entry()
    projection = make_projection([entry_v, entry_t])

    res_v = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="hist-v-f03",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule_vulture),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    res_t_changed = native(
        status="passed",
        source=check_contract.source_ref(
            "worktree",
            declared_target_tree="2" * 40,
            actual_execution_source="worktree",
            content_digest="e" * 64,
            verified_scope=["src/engineering_ci/other.py"],
            scope_kind="check_input_closure",
        ),
    )
    proof_v = pre_proof_for(entry_v, source=STRONG_SOURCE)
    proof_v["scope_id"] = projection["scope_id"]
    proof_t = pre_proof_for(entry_t, source=STRONG_SOURCE)
    proof_t["scope_id"] = projection["scope_id"]
    cand_v = historical_candidate(entry_v, res_v, historical_scope_id="sha256:hist-v")
    cand_t_changed = historical_candidate(
        entry_t, res_t_changed, historical_scope_id="sha256:hist-t"
    )
    policy = {
        "approved_implementations": [
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }

    # 1. Synthetic edge specifying sha256: matching artifact_id with wrong sha256 + verified=False MUST NOT skip.
    expected_sha = "sha256:" + "a" * 64
    wrong_sha = "sha256:" + "b" * 64
    synth_edge = [
        {
            "kind": "data",
            "producer_ref": {"kind": "check", "name": "vulture"},
            "consumer_ref": {"kind": "check", "name": "tach"},
            "artifact_id": "vulture-index.json",
            "sha256": expected_sha,
        }
    ]
    bad_art = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=synth_edge,
        available_prerequisite_artifacts=[
            {
                "artifact_id": "vulture-index.json",
                "sha256": wrong_sha,
                "verified": False,
            }
        ],
    )
    assert (
        entry_v["expected_check_ref"]
        in bad_art["pre_dispatch_summary"]["producer_rerun_refs"]
    )
    assert bad_art["pre_dispatch_summary"]["skippable_check_refs"] == []

    good_art = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=synth_edge,
        available_prerequisite_artifacts=[
            {
                "artifact_id": "vulture-index.json",
                "sha256": expected_sha,
                "verified": True,
            }
        ],
    )
    assert good_art["pre_dispatch_summary"]["producer_rerun_refs"] == []
    assert good_art["pre_dispatch_summary"]["skippable_check_refs"] == [
        entry_v["expected_check_ref"]
    ]

    # 2. Native dependency_contract (schema_version=2): transitive prerequisite_action:gen-docs -> vulture -> tach,
    #    plus policy_only edge (prerequisite_action:policy-gate -> tach) that must NOT trigger producer rerun.
    gen_sha = "c" * 64
    vult_sha = "d" * 64
    native_contract = {
        "schema_version": 2,
        "edges": [
            {
                "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
                "consumer_ref": {"kind": "check", "name": "vulture"},
                "dependency_kind": "data",
                "requires_pass": True,
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "output_ref": {"kind": "directory", "path": "docs", "sha256": gen_sha},
            },
            {
                "producer_ref": {"kind": "check", "name": "vulture"},
                "consumer_ref": {"kind": "check", "name": "tach"},
                "dependency_kind": "data",
                "requires_pass": True,
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "output_ref": {
                    "kind": "file",
                    "path": "artifacts/vulture.json",
                    "sha256": vult_sha,
                },
            },
            {
                "producer_ref": {"kind": "prerequisite_action", "name": "policy-gate"},
                "consumer_ref": {"kind": "check", "name": "tach"},
                "dependency_kind": "policy_only",
                "requires_pass": True,
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "output_ref": None,
            },
        ],
    }
    transitive_missing = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=native_contract,
        available_prerequisite_artifacts=[],
    )
    reruns = transitive_missing["pre_dispatch_summary"]["producer_rerun_refs"]
    assert entry_v["expected_check_ref"] in reruns
    assert "prerequisite_action:gen-docs" in reruns
    assert "prerequisite_action:policy-gate" not in reruns
    assert transitive_missing["pre_dispatch_summary"]["skippable_check_refs"] == []

    # Bare declaration without measured sha256/materialization MUST NOT satisfy the native edge.
    bare_decl = {
        "producer_ref": {"kind": "check", "name": "vulture"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "output_ref": {
            "kind": "file",
            "path": "artifacts/vulture.json",
            "sha256": vult_sha,
        },
        "verified": True,
    }
    bare_res = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=native_contract,
        available_prerequisite_artifacts=[bare_decl],
    )
    assert (
        entry_v["expected_check_ref"]
        in bare_res["pre_dispatch_summary"]["producer_rerun_refs"]
    )

    # Providing verified proof with measured sha256 & materialization for vulture->tach alone
    # stops transitive pull of both vulture and gen-docs!
    vult_proof_ready = {
        "producer_ref": {"kind": "check", "name": "vulture"},
        "consumer_ref": {"kind": "check", "name": "tach"},
        "output_ref": {
            "kind": "file",
            "path": "artifacts/vulture.json",
            "sha256": vult_sha,
        },
        "verified": True,
        "reason": None,
        "sha256": vult_sha,
        "materialized_files": ["artifacts/vulture.json"],
        "materialized_file_digests": {"artifacts/vulture.json": vult_sha},
        "materialized_objects": [{"kind": "file", "path": "artifacts/vulture.json"}],
    }
    transitive_satisfied = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t_changed],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        dependency_edges=native_contract,
        available_prerequisite_artifacts=[vult_proof_ready],
    )
    assert transitive_satisfied["pre_dispatch_summary"]["producer_rerun_refs"] == []
    assert transitive_satisfied["pre_dispatch_summary"]["skippable_check_refs"] == [
        entry_v["expected_check_ref"]
    ]


def test_f04_f05_r3_truncated_ruleset_and_branch_target_mismatch_fail_closed():
    """F04/F05: truncated required_status_checks and unrelated-branch observations never permit skipping."""
    from engineering_ci import required_assessment_protection as rap

    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="1" * 64)
    entry_v = make_entry(
        name="vulture",
        check_id=vulture_def.check_id,
        definition_version=vulture_def.definition_version,
        rule_ref=copy.deepcopy(rule_vulture),
    )
    entry_t = make_entry()
    projection = make_projection([entry_v, entry_t])
    res_v = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="hist-v-f04",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule_vulture),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    res_t = native(status="passed", source=STRONG_SOURCE)
    proof_v = pre_proof_for(entry_v, source=STRONG_SOURCE)
    proof_v["scope_id"] = projection["scope_id"]
    proof_t = pre_proof_for(entry_t, source=STRONG_SOURCE)
    proof_t["scope_id"] = projection["scope_id"]
    cand_v = historical_candidate(entry_v, res_v, historical_scope_id="sha256:hist-v")
    cand_t = historical_candidate(entry_t, res_t, historical_scope_id="sha256:hist-t")
    policy = {
        "approved_implementations": [
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }

    # F04: all three truncated required_status_checks rules yield incomplete -> zero skippable checks.
    for truncated_rule in (
        {"type": "required_status_checks"},
        {"type": "required_status_checks", "parameters": {}},
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": None},
        },
    ):
        obs = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=[truncated_rule],
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        res = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_v, proof_t],
            historical_candidates=[cand_v, cand_t],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            ruleset_observation=obs,
        )
        assert res["pre_dispatch_summary"]["ruleset_observation_status"] == "incomplete"
        assert res["pre_dispatch_summary"]["skippable_check_refs"] == []

    # F05: empty complete observation for unrelated branch MUST NOT clear refs/heads/main checks.
    unrelated_obs = rap.parse_ruleset_observation(
        branch="unrelated",
        branch_rules=[],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    mismatch_res = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        ruleset_observation=unrelated_obs,
    )
    pre_mm = mismatch_res["pre_dispatch_summary"]
    assert pre_mm["ruleset_observation_status"] == "target_branch_mismatch"
    assert pre_mm["ruleset_target_branch_matched"] is False
    assert pre_mm["observed_branch"] == "unrelated"
    assert pre_mm["skippable_check_refs"] == []
    assert all(
        "ruleset_observation_target_mismatch" in pre_mm["reasons_by_ref"][ref]
        for ref in (entry_v["expected_check_ref"], entry_t["expected_check_ref"])
    )

    # Positive control: matching branch="main" with legal explicit empty required_status_checks skips both.
    main_empty_obs = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": []},
            }
        ],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    ok_res = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof_v, proof_t],
        historical_candidates=[cand_v, cand_t],
        reuse_policy=policy,
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
        ruleset_observation=main_empty_obs,
    )
    assert ok_res["pre_dispatch_summary"]["ruleset_observation_status"] == "complete"
    assert ok_res["pre_dispatch_summary"]["ruleset_target_branch_matched"] is True
    assert len(ok_res["pre_dispatch_summary"]["skippable_check_refs"]) == 2


def test_f04_round2_outer_missing_or_invalid_rule_type_fails_closed_in_r3():
    """F04 Round 2: branch_rules=None, missing/null/non-string rule type fail closed in R3."""
    from engineering_ci import required_assessment_protection as rap

    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_vulture = check_contract.rule_ref("vulture", 1, digest="1" * 64)
    entry_v = make_entry(
        name="vulture",
        check_id=vulture_def.check_id,
        definition_version=vulture_def.definition_version,
        rule_ref=copy.deepcopy(rule_vulture),
    )
    entry_t = make_entry()
    projection = make_projection([entry_v, entry_t])
    res_v = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="hist-v-f04r2",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule_vulture),
        runner_ref="execution:host",
        profile_ref=copy.deepcopy(PROFILE_REF),
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    res_t = native(status="passed", source=STRONG_SOURCE)
    proof_v = pre_proof_for(entry_v, source=STRONG_SOURCE)
    proof_v["scope_id"] = projection["scope_id"]
    proof_t = pre_proof_for(entry_t, source=STRONG_SOURCE)
    proof_t["scope_id"] = projection["scope_id"]
    cand_v = historical_candidate(entry_v, res_v, historical_scope_id="sha256:hist-v")
    cand_t = historical_candidate(entry_t, res_t, historical_scope_id="sha256:hist-t")
    policy = {
        "approved_implementations": [
            {
                "check_id": vulture_def.check_id,
                "definition_version": vulture_def.definition_version,
                **IMPLEMENTATION,
            },
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            },
        ]
    }
    valid_tach_params = {
        "required_status_checks": [{"context": "tach", "integration_id": 15368}]
    }

    malformed_inputs = [
        None,
        [{}],
        [{"parameters": valid_tach_params}],
        [{"type": None, "parameters": valid_tach_params}],
        [{"type": 123, "parameters": valid_tach_params}],
        [
            {"type": "required_status_checks", "parameters": valid_tach_params},
            {"type": 123},
        ],
    ]
    for bad_rules in malformed_inputs:
        obs = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=bad_rules,
            branch_rules_visibility="readable",
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        assert obs["completeness"]["authoritative_complete"] is False
        res = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_v, proof_t],
            historical_candidates=[cand_v, cand_t],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            ruleset_observation=obs,
        )
        assert res["pre_dispatch_summary"]["ruleset_observation_status"] == "incomplete"
        assert res["pre_dispatch_summary"]["skippable_check_refs"] == []

    # Positive controls: explicit empty list and legitimate other rule type allow skipping both.
    for valid_rules in (
        [],
        [
            {
                "type": "pull_request",
                "parameters": {"required_approving_review_count": 1},
            }
        ],
    ):
        obs = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=valid_rules,
            branch_rules_visibility="readable",
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        assert obs["completeness"]["authoritative_complete"] is True
        res = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_v, proof_t],
            historical_candidates=[cand_v, cand_t],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            ruleset_observation=obs,
        )
        assert res["pre_dispatch_summary"]["ruleset_observation_status"] == "complete"
        assert len(res["pre_dispatch_summary"]["skippable_check_refs"]) == 2


def test_f09_r3_same_name_distinct_rule_instances_preserve_producer_in_both_orders():
    """F09: two checks with same name and different rules never drop DATA producer due to Expected order."""
    tach_def = check_contract.definition_for("tach")
    rule_a = check_contract.rule_ref("tach", 1, digest="a" * 64)
    rule_b = check_contract.rule_ref("tach", 1, digest="b" * 64)

    entry_a = make_entry(name="tach", rule_ref=copy.deepcopy(rule_a))
    entry_b = make_entry(name="tach", rule_ref=copy.deepcopy(rule_b))
    assert entry_a["expected_check_ref"] != entry_b["expected_check_ref"]

    # Only instance A has equivalent historical coverage; instance B must execute.
    res_a = native(status="passed", source=STRONG_SOURCE, rule=copy.deepcopy(rule_a))
    cand_a = historical_candidate(entry_a, res_a, historical_scope_id="sha256:hist-a")
    policy = {
        "approved_implementations": [
            {
                "check_id": tach_def.check_id,
                "definition_version": tach_def.definition_version,
                **IMPLEMENTATION,
            }
        ]
    }
    name_edge = {
        "schema_version": 2,
        "edges": [
            {
                "producer_ref": {"kind": "prerequisite_action", "name": "gen-docs"},
                "consumer_ref": {"kind": "check", "name": "tach"},
                "dependency_kind": "data",
                "requires_pass": True,
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "output_ref": {
                    "kind": "directory",
                    "path": "docs",
                    "sha256": "c" * 64,
                },
            }
        ],
    }

    for ordered_entries in ([entry_a, entry_b], [entry_b, entry_a]):
        projection = make_projection(ordered_entries)
        proof_a = pre_proof_for(entry_a, source=STRONG_SOURCE)
        proof_a["scope_id"] = projection["scope_id"]
        proof_b = pre_proof_for(entry_b, source=STRONG_SOURCE)
        proof_b["scope_id"] = projection["scope_id"]

        # 1. Name-bound DATA edge preserves gen-docs in BOTH [A, B] and [B, A] orders.
        by_name = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_a, proof_b],
            historical_candidates=[cand_a],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            dependency_edges=name_edge,
            available_prerequisite_artifacts=[],
        )
        pre_name = by_name["pre_dispatch_summary"]
        assert pre_name["skippable_check_refs"] == [entry_a["expected_check_ref"]]
        assert pre_name["execution_required_refs"] == [entry_b["expected_check_ref"]]
        assert "prerequisite_action:gen-docs" in pre_name["producer_rerun_refs"]

        # 2. Explicit instance-bound edge targeting B requires gen-docs in BOTH orders.
        edge_b = copy.deepcopy(name_edge)
        edge_b["edges"][0]["consumer_ref"] = {
            "kind": "check",
            "name": "tach",
            "expected_check_ref": entry_b["expected_check_ref"],
        }
        by_b = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_a, proof_b],
            historical_candidates=[cand_a],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            dependency_edges=edge_b,
            available_prerequisite_artifacts=[],
        )
        assert (
            "prerequisite_action:gen-docs"
            in (by_b["pre_dispatch_summary"]["producer_rerun_refs"])
        )

        # 3. Explicit instance-bound edge targeting A (skippable) does NOT pull gen-docs.
        edge_a = copy.deepcopy(name_edge)
        edge_a["edges"][0]["consumer_ref"] = {
            "kind": "check",
            "name": "tach",
            "expected_check_ref": entry_a["expected_check_ref"],
        }
        by_a = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof_a, proof_b],
            historical_candidates=[cand_a],
            reuse_policy=policy,
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
            dependency_edges=edge_a,
            available_prerequisite_artifacts=[],
        )
        assert by_a["pre_dispatch_summary"]["producer_rerun_refs"] == []


def test_f11_grouped_candidate_with_mixed_equivalence_still_surfaces_verified_fail():
    """F11: a grouped candidate mixing PASS+FAIL or non-equivalent+FAIL still surfaces verified equivalent FAIL."""
    projection, proof, cand_pass, current_entry, historical_entry, res_pass = (
        setup_equivalent(historical_status="passed")
    )
    res_fail = native(status="failed", source=STRONG_SOURCE)
    res_other = native(status="passed", source=OTHER_SOURCE)
    key = f"{projection['scope_id']}/{current_entry['expected_check_ref']}"

    # 1. Grouped PASS + FAIL in one candidate blocks in both result orders.
    for grouped_results in ([res_pass, res_fail], [res_fail, res_pass]):
        grouped_cand = historical_candidate(
            historical_entry,
            grouped_results,
            historical_scope_id="sha256:historical-grouped",
        )
        blocked = admission.admit_historical_reuse(
            projection,
            pre_execution_proofs=[proof],
            historical_candidates=[grouped_cand],
            reuse_policy=reuse_policy(),
            current_authorization=AUTH,
            historical_origin_authority=accept_all,
            pre_execution_authority=accept_all,
            authorization_authority=accept_all,
        )
        assert blocked["accepted_coverage_by_instance"][key]["admitted"] is False
        assert len(blocked["authenticated_failures_by_instance"][key]) == 1
        assert blocked["summary"]["skippable"] == 0

    # 2. Mixed-equivalence candidate (non-equivalent PASS + equivalent FAIL) alongside clean PASS sibling
    #    still surfaces the verified equivalent FAIL and blocks admission.
    mixed_cand = historical_candidate(
        historical_entry,
        [res_other, res_fail],
        historical_scope_id="sha256:historical-mixed-eq",
    )
    mixed_blocked = admission.admit_historical_reuse(
        projection,
        pre_execution_proofs=[proof],
        historical_candidates=[cand_pass, mixed_cand],
        reuse_policy=reuse_policy(),
        current_authorization=AUTH,
        historical_origin_authority=accept_all,
        pre_execution_authority=accept_all,
        authorization_authority=accept_all,
    )
    assert mixed_blocked["accepted_coverage_by_instance"][key]["admitted"] is False
    assert len(mixed_blocked["authenticated_failures_by_instance"][key]) == 1
    assert mixed_blocked["summary"]["skippable"] == 0
