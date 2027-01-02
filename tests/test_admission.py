"""T1-a same-execution admission tests."""

import copy
import json

import pytest

from engineering_ci import admission, check_contract, expected_checks, reconciliation

EVENT = {
    "base_ref": "refs/heads/main",
    "head_ref": "refs/heads/topic",
    "base_commit": "1" * 40,
    "head_commit": "2" * 40,
    "references": [],
}
WEAK_SOURCE = {
    "snapshot": "worktree",
    "declared_target_tree": None,
    "actual_execution_source": "unknown",
    "verified_input_scope": ["docs/guide.md"],
    "scope_kind": "changed_paths",
    "binding_status": "unknown",
}
STRONG_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="c" * 64,
    verified_scope=["docs/guide.md"],
    scope_kind="check_input_closure",
)
OTHER_SOURCE = check_contract.source_ref(
    "worktree",
    declared_target_tree="3" * 40,
    actual_execution_source="worktree",
    content_digest="e" * 64,
    verified_scope=["docs/guide.md"],
    scope_kind="check_input_closure",
)
SELECTION_RULE = {
    "name": "engineering-ci.selection",
    "version": "1",
    "sha256": "a" * 64,
}
RULE_TACH = check_contract.rule_ref("tach", 1, digest="b" * 64)
RULE_VULTURE = check_contract.rule_ref("vulture", 1, digest="f" * 64)
RULE_SOURCE_REF = {"name": "hygiene-rule", "version": "1", "sha256": "4" * 64}
SOURCE_RECEIPT_REF = {
    "name": "p0-source-receipt",
    "version": "1",
    "sha256": "5" * 64,
}
PROFILE_REF = {"name": "org/engineering", "version": "1"}
PROFILE_SOURCE = "org-governance"
RUN_REF = "run/123"
ATTEMPT_REF = "attempt/1"
RUNNER_REF = "execution:host"
ATTEMPT_QUALIFICATION_REF = {
    "name": "scheduler-attempt",
    "version": "1",
    "sha256": "b" * 64,
}
JOB_ISSUER = {"name": "controlled-host", "version": "1", "sha256": "c" * 64}
IMPLEMENTATION = {
    "implementation_id": "eci.test.tach-checker",
    "implementation_version": "1",
    "implementation_sha256": "d" * 64,
}


def make_entry(name="tach", *, rule_ref=RULE_TACH, source=WEAK_SOURCE, **changes):
    definition = check_contract.definition_for(name)
    entry = {
        "name": name,
        "check_id": definition.check_id,
        "definition_version": definition.definition_version,
        "definition_status": "resolved",
        "event_ref": copy.deepcopy(EVENT),
        "selection_rule_ref": copy.deepcopy(SELECTION_RULE),
        "rule_ref": copy.deepcopy(rule_ref),
        "rule_status": "resolved" if rule_ref is not None else "unknown",
        "profile_ref": None,
        "applicability": {"status": "selected", "reason": "selected-test"},
        "policy_status": "unknown",
        "source_ref": copy.deepcopy(source),
        "input_refs": [],
        "baseline_ref": None,
    }
    entry.update(changes)
    entry["expected_check_ref"] = expected_checks.entry_identity(entry)
    return entry


def make_projection(entry, *, source=WEAK_SOURCE):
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
        "profile_ref": None,
        "profile_source": None,
        "consumer_completeness": "not_claimed",
        "observed_input_closure_status": "not_observed",
        "event_ref": copy.deepcopy(EVENT),
        "source_ref": copy.deepcopy(source),
        "checks": entries,
        "non_check_obligations": [],
        "missing": [],
        "conflicts": [],
    }
    projection["scope_id"] = expected_checks.scope_identity(
        None,
        None,
        None,
        EVENT,
        source,
        SELECTION_RULE,
    )
    projection["expected_set_ref"] = expected_checks.set_identity(
        entries, (), schema_version=1
    )
    return projection


def native(*, status="passed", source=STRONG_SOURCE, rule=RULE_TACH, profile_ref=None):
    definition = check_contract.definition_for("tach")
    exit_code = 0 if status == "passed" else 1 if status == "failed" else None
    return check_contract.native_result(
        definition,
        source=copy.deepcopy(source),
        status=status,
        result_origin="host",
        result_instance="run-1",
        native_exit_code=exit_code,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(rule),
        runner_ref=RUNNER_REF,
        profile_ref=copy.deepcopy(profile_ref),
        tool=check_contract.tool_ref("tach/check"),
    )


def report_for(result, implementation=IMPLEMENTATION):
    return {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "reconciled",
                "verification_implementation": copy.deepcopy(implementation),
                "native_results": [result],
            }
        ],
    }


def report_ref_for(report):
    return {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": report["schema_version"],
        "sha256": reconciliation._digest(report).split(":", 1)[1],
    }


def job_receipt_for(report_ref, *, issuer=JOB_ISSUER, verification="upstream_verified"):
    return {
        "kind": reconciliation.JOB_RECEIPT_KIND,
        "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
        "job_ref": "job-1",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report_ref": copy.deepcopy(report_ref),
        "issuer_ref": copy.deepcopy(issuer),
        "verification_status": verification,
    }


def routing_for(entry):
    return {
        "expected_check_ref": entry["expected_check_ref"],
        "job_refs": ["job-1"],
        "job_instances": [
            {
                "job_ref": "job-1",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "attempt_eligibility": "eligible",
                "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
            }
        ],
        "mapping_status": "routed",
        "scheduler_ref": {"name": "test", "version": "1"},
        "effective_config_ref": {"name": "test-config", "version": "1"},
        "reason": None,
    }


def resolution_for(entry):
    return {
        "expected_check_ref": entry["expected_check_ref"],
        "rule_ref": copy.deepcopy(RULE_TACH),
        "source_ref": copy.deepcopy(STRONG_SOURCE),
        "baseline_ref": None,
        "rule_source_ref": copy.deepcopy(RULE_SOURCE_REF),
        "source_receipt_ref": copy.deepcopy(SOURCE_RECEIPT_REF),
    }


def observation_for(report, report_ref, job_receipt):
    result = report["checks"][0]["native_results"][0]
    return {
        "job_ref": "job-1",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": RUNNER_REF,
        "report": report,
        "report_ref": copy.deepcopy(report_ref),
        "native_results": [result],
        "job_receipt": copy.deepcopy(job_receipt),
    }


def setup(
    *,
    status="passed",
    implementation=IMPLEMENTATION,
    issuer=JOB_ISSUER,
    result_source=STRONG_SOURCE,
):
    entry = make_entry()
    projection = make_projection(entry)
    result = native(status=status, source=result_source)
    report = report_for(result, implementation=implementation)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref, issuer=issuer)
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution_for(entry)],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    return projection, receipt, report, job_receipt


def policy_for_check(
    check_id,
    definition_version,
    *,
    issuer=JOB_ISSUER,
    implementation=IMPLEMENTATION,
    allowed_runner_refs=None,
):
    policy = {
        "trusted_issuers": [copy.deepcopy(issuer)],
        "approved_implementations": [
            {
                "check_id": check_id,
                "definition_version": definition_version,
                "implementation_id": implementation["implementation_id"],
                "implementation_version": implementation["implementation_version"],
                "implementation_sha256": implementation["implementation_sha256"],
            }
        ],
    }
    if allowed_runner_refs is not None:
        policy["allowed_runner_refs"] = list(allowed_runner_refs)
    return policy


def policy_for(
    *, issuer=JOB_ISSUER, implementation=IMPLEMENTATION, allowed_runner_refs=None
):
    return policy_for_check(
        "eci/hygiene/tach",
        check_contract.definition_for("tach").definition_version,
        issuer=issuer,
        implementation=implementation,
        allowed_runner_refs=allowed_runner_refs,
    )


def authority_for(issuer=JOB_ISSUER, implementation=IMPLEMENTATION):
    def verify(context):
        return (
            context["issuer_ref"] == issuer
            and context["implementation"] == implementation
        )

    return verify


def resolution_authority_for():
    return lambda context: context["resolution"].get("source_receipt_ref") is not None


def resolutions_for(receipt):
    resolutions = []
    for entry in receipt["entries"]:
        resolved = entry.get("resolved_expected") or {}
        resolution = {
            "expected_check_ref": entry["expected_check_ref"],
            "rule_ref": copy.deepcopy(resolved.get("rule_ref")),
            "source_ref": copy.deepcopy(resolved.get("source_ref")),
            "baseline_ref": copy.deepcopy(resolved.get("baseline_ref")),
            "rule_source_ref": {
                "name": "test-rule-source",
                "version": "1",
                "sha256": "7" * 64,
            },
            "source_receipt_ref": {
                "name": "test-source-receipt",
                "version": "1",
                "sha256": "8" * 64,
            },
        }
        if resolved.get("input_refs"):
            resolution["input_refs"] = copy.deepcopy(resolved["input_refs"])
        if resolved.get("baseline_ref"):
            resolution["baseline_source_ref"] = {
                "name": "test-baseline-source",
                "version": "1",
                "sha256": "6" * 64,
            }
        resolutions.append(resolution)
    return resolutions


def admit_evidence(projection, receipt, **kwargs):
    kwargs.setdefault("authority", authority_for())
    kwargs.setdefault("resolutions", resolutions_for(receipt))
    kwargs.setdefault("resolution_authority", resolution_authority_for())
    return admission.admit_evidence(projection, receipt, **kwargs)


def compact_evidence(result, report_ref, job_receipt):
    return {
        "result_id": result["result_id"],
        "status": result["status"],
        "result_origin": result["result_origin"],
        "native_exit_code": result.get("native_exit_code"),
        "job_ref": job_receipt["job_ref"],
        "run_ref": job_receipt["run_ref"],
        "attempt_ref": job_receipt["attempt_ref"],
        "runner_ref": job_receipt["runner_ref"],
        "report_ref": copy.deepcopy(report_ref),
        "job_receipt_ref": reconciliation._digest(job_receipt),
    }


def with_observed(receipt, evidence):
    updated = copy.deepcopy(receipt)
    entry = updated["entries"][0]
    entry["observed_result_ids"].append(evidence["result_id"])
    entry["observed_results"].append(copy.deepcopy(evidence))
    updated["receipt_ref"] = reconciliation._digest(
        {key: value for key, value in updated.items() if key != "receipt_ref"}
    )
    return updated


def admit(projection, receipt, report, job_receipt, policy):
    return admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy,
    )


def test_t1a_admits_real_verified_native_pass():
    projection, receipt, report, job_receipt = setup()
    assert receipt["entries"][0]["binding_status"] == "matched"
    result = admit(projection, receipt, report, job_receipt, policy_for())
    assert result["status"] == "admitted"
    entry = result["entries"][0]
    assert entry["origin_status"] == "verified"
    assert entry["obligation_status"] == "satisfied"
    assert entry["admitted"] is True
    key = f"{receipt['scope_id']}/{receipt['entries'][0]['expected_check_ref']}"
    coverage = result["accepted_coverage_by_instance"][key]
    assert coverage["expected_check_ref"] == receipt["entries"][0]["expected_check_ref"]
    assert coverage["admission_status"] == "admitted"
    assert result["remaining_work"] == []
    assert result["verified_native_facts"][0]["native_exit_code"] == 0


def test_t1a_verified_native_fail_is_unsatisfied_not_accepted():
    projection, receipt, report, job_receipt = setup(status="failed")
    result = admit(projection, receipt, report, job_receipt, policy_for())
    entry = result["entries"][0]
    assert entry["origin_status"] == "verified"
    assert entry["obligation_status"] == "unsatisfied"
    assert entry["admitted"] is False
    assert result["summary"]["admitted"] == 0
    assert "native_failed" in entry["reasons"]
    assert result["status"] in {"partial", "rejected", "unknown"}


def test_t1a_missing_raw_report_is_unverified_and_remaining():
    projection, receipt, _report, job_receipt = setup()
    result = admit_evidence(
        projection, receipt, reports=[], job_receipts=[job_receipt], policy=policy_for()
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "unverified"
    assert entry["obligation_status"] == "unknown"
    assert entry["admitted"] is False
    assert result["remaining_work"]


def test_t1a_tampered_report_is_rejected():
    projection, receipt, report, job_receipt = setup()
    tampered = copy.deepcopy(report)
    tampered["checks"][0]["native_results"][0]["status"] = "passed"
    tampered["checks"][0]["native_results"][0]["native_exit_code"] = 0
    tampered["checks"][0]["native_results"][0]["evidence"] = {"stdout": "changed"}
    result = admit_evidence(
        projection,
        receipt,
        reports=[tampered],
        job_receipts=[job_receipt],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert entry["admitted"] is False


def test_t1a_untrusted_issuer_is_rejected():
    projection, receipt, report, job_receipt = setup()
    other_issuer = {"name": "untrusted", "version": "1", "sha256": "e" * 64}
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(issuer=other_issuer),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert "issuer_untrusted" in entry["reasons"]
    assert entry["admitted"] is False


def test_t1a_unapproved_implementation_rejects_coverage_not_execution_fact():
    projection, receipt, report, job_receipt = setup()
    other = {
        "implementation_id": "eci.test.fixed-pass",
        "implementation_version": "1",
        "implementation_sha256": "f" * 64,
    }
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(implementation=other),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "verified"
    assert entry["obligation_status"] == "unsatisfied"
    assert entry["admitted"] is False
    assert "verification_implementation_unapproved" in entry["reasons"]


def test_t1a_receipt_scope_mismatch_is_refused():
    projection, receipt, report, job_receipt = setup()
    other_receipt = copy.deepcopy(receipt)
    other_receipt["scope_id"] = "sha256:" + "0" * 64
    other_receipt["receipt_ref"] = reconciliation._digest(
        {key: value for key, value in other_receipt.items() if key != "receipt_ref"}
    )
    with pytest.raises(
        admission.AdmissionError, match="admission_receipt_scope_mismatch"
    ):
        admit_evidence(
            projection,
            other_receipt,
            reports=[report],
            job_receipts=[job_receipt],
            policy=policy_for(),
        )


def test_t1a_policy_requires_trusted_issuer_and_approved_implementation():
    projection, receipt, report, job_receipt = setup()
    with pytest.raises(admission.AdmissionError, match="admission_policy"):
        admit_evidence(
            projection,
            receipt,
            reports=[report],
            job_receipts=[job_receipt],
            policy={"trusted_issuers": [], "approved_implementations": []},
        )
    assert json.dumps(policy_for()) == json.dumps(policy_for())


def test_t1a_wrong_source_is_verified_but_unsatisfied():
    projection, receipt, report, job_receipt = setup(result_source=OTHER_SOURCE)
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "verified"
    assert entry["obligation_status"] == "unsatisfied"
    assert entry["admitted"] is False
    assert result["summary"]["admitted"] == 0


def test_t1a_job_receipt_tamper_or_wrong_attempt_is_rejected():
    projection, receipt, report, job_receipt = setup()
    tampered = copy.deepcopy(job_receipt)
    tampered["attempt_ref"] = "attempt/2"
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[tampered],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert entry["admitted"] is False


def test_t1a_runner_outside_policy_is_rejected():
    projection, receipt, report, job_receipt = setup()
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(allowed_runner_refs=["execution:other"]),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert "runner_not_authorized" in entry["reasons"]


def test_t1a_partial_admission_keeps_unrouted_remaining_work():
    tach = make_entry()
    vulture = make_entry("vulture", rule_ref=RULE_VULTURE)
    projection = make_projection([tach, vulture])
    result = native()
    report = report_for(result)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(tach)],
        resolutions=[resolution_for(tach)],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    admitted = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
    )
    assert admitted["status"] == "partial"
    assert admitted["summary"]["admitted"] == 1
    assert len(admitted["accepted_coverage_by_instance"]) == 2
    assert (
        sum(
            item["admitted"]
            for item in admitted["accepted_coverage_by_instance"].values()
        )
        == 1
    )
    assert len(admitted["remaining_work"]) == 1
    assert (
        admitted["remaining_work"][0]["expected_check_ref"]
        == (vulture["expected_check_ref"])
    )


def test_t1a_without_authority_does_not_admit_production_coverage():
    projection, receipt, report, job_receipt = setup()
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        authority=None,
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "unverified"
    assert entry["admitted"] is False
    assert result["summary"]["admitted"] == 0
    assert result["verified_native_facts"] == []
    assert result["integrity_validated_native_facts"]
    assert result["remaining_work"]


def test_t1a_arbitrary_authority_json_is_not_a_trust_boundary():
    projection, receipt, report, job_receipt = setup()
    with pytest.raises(
        admission.AdmissionError, match="admission_authority_verifier_required"
    ):
        admission.admit_evidence(
            projection,
            receipt,
            reports=[report],
            job_receipts=[job_receipt],
            policy=policy_for(),
            authority={"verification_status": "verified"},
        )


def test_t1a_authority_verifier_can_reject_a_matching_fixture():
    projection, receipt, report, job_receipt = setup()
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        authority=lambda context: False,
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert entry["admitted"] is False
    assert result["summary"]["admitted"] == 0


def test_t1a_multi_requirement_witness_is_evaluated_collectively():
    definition = check_contract.definition_for("docs")
    rule = check_contract.rule_ref("docs", 1, digest="a" * 64)
    required_input = {
        "kind": "data",
        "path": "docs/guide.md",
        "sha256": "b" * 64,
    }
    inventory = check_contract.native_result(
        definition,
        source=STRONG_SOURCE,
        status="passed",
        result_origin="host",
        result_instance="inventory",
        native_exit_code=0,
        rule_ref=rule,
        tool=check_contract.tool_ref("git/ls-files"),
        evidence={"stdout": "docs/guide.md"},
        runner_ref=RUNNER_REF,
    )
    links = check_contract.native_result(
        definition,
        source=STRONG_SOURCE,
        status="passed",
        result_origin="host",
        result_instance="links",
        native_exit_code=0,
        rule_ref=rule,
        tool=check_contract.tool_ref("lychee/docs"),
        input_refs=[
            {"kind": "check_result", "result_id": inventory["result_id"]},
            required_input,
        ],
        evidence={"stdout": "ok"},
        runner_ref=RUNNER_REF,
    )
    entry = make_entry("docs", rule_ref=rule, input_refs=[required_input])
    projection = make_projection(entry)
    routing = routing_for(entry)
    resolution = {
        "expected_check_ref": entry["expected_check_ref"],
        "rule_ref": copy.deepcopy(rule),
        "source_ref": copy.deepcopy(STRONG_SOURCE),
        "baseline_ref": None,
        "rule_source_ref": {"name": "docs-rule", "version": "1", "sha256": "7" * 64},
        "source_receipt_ref": {
            "name": "docs-source",
            "version": "1",
            "sha256": "8" * 64,
        },
    }
    report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "reconciled",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [inventory, links],
            }
        ],
    }
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing],
        resolutions=[resolution],
        observations=[
            {
                "job_ref": "job-1",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": report,
                "report_ref": report_ref,
                "native_results": [inventory, links],
                "job_receipt": job_receipt,
            }
        ],
    )
    assert set(receipt["entries"][0]["selected_result_ids"]) == {
        inventory["result_id"],
        links["result_id"],
    }
    admitted = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for_check(definition.check_id, definition.definition_version),
    )
    assert admitted["status"] == "admitted"
    assert admitted["entries"][0]["admitted"] is True
    assert set(admitted["entries"][0]["result_ids"]) == {
        inventory["result_id"],
        links["result_id"],
    }


def test_t1a_unrelated_bad_observation_does_not_contaminate_selected_witness():
    projection, receipt, report, job_receipt = setup()
    bad_result = native(status="failed")
    bad_report = report_for(bad_result)
    bad_report_ref = report_ref_for(bad_report)
    bad_job_receipt = job_receipt_for(bad_report_ref)
    evidence = compact_evidence(bad_result, bad_report_ref, bad_job_receipt)
    updated = with_observed(receipt, evidence)
    result = admit_evidence(
        projection,
        updated,
        reports=[report, bad_report],
        job_receipts=[job_receipt, bad_job_receipt],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["admitted"] is True
    assert entry["origin_status"] == "verified"
    assert entry["observed_diagnostics"]
    assert result["summary"]["admitted"] == 1


def test_t1a_new014_shared_report_verified_failure_blocks_selected_witness():
    entry = make_entry()
    projection = make_projection(entry)
    passed_result = native(status="passed", source=STRONG_SOURCE)
    failed_result = native(status="failed", source=STRONG_SOURCE)
    shared_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "reconciled",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [passed_result, failed_result],
            }
        ],
    }
    shared_report_ref = report_ref_for(shared_report)
    shared_job_receipt = job_receipt_for(shared_report_ref)
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution_for(entry)],
        observations=[
            {
                "job_ref": "job-1",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": shared_report,
                "report_ref": copy.deepcopy(shared_report_ref),
                "native_results": [passed_result, failed_result],
                "job_receipt": copy.deepcopy(shared_job_receipt),
            }
        ],
    )
    result = admit_evidence(
        projection,
        receipt,
        reports=[shared_report],
        job_receipts=[shared_job_receipt],
        policy=policy_for(),
    )
    entry_result = result["entries"][0]
    assert entry_result["admitted"] is False
    assert entry_result["status"] == "unsatisfied"
    assert entry_result["obligation_status"] == "unsatisfied"
    assert "shared_report_authenticated_failure" in entry_result["reasons"]
    assert "native_failed" in entry_result["reasons"]
    assert result["summary"]["admitted"] == 0
    assert len(result["remaining_work"]) == 1
    assert (
        result["remaining_work"][0]["reason"] == "shared_report_authenticated_failure"
    )


def prerequisite_scenario(
    *,
    prereq_status="passed",
    prereq_job_receipt=True,
    prereq_issuer=JOB_ISSUER,
    prereq_attempt_ref=ATTEMPT_REF,
    consumed_id=None,
):
    """Dependent tach result that consumes a ``check_result`` prerequisite."""
    prereq = native(status=prereq_status, source=STRONG_SOURCE)
    prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "docs-inventory",
                "status": prereq_status,
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [prereq],
            }
        ],
    }
    prereq_report_ref = report_ref_for(prereq_report)
    prereq_job_receipt_doc = {
        **job_receipt_for(prereq_report_ref, issuer=prereq_issuer),
        "job_ref": "job-prereq",
        "attempt_ref": prereq_attempt_ref,
    }
    prereq_input = [
        {"kind": "check_result", "result_id": consumed_id or prereq["result_id"]}
    ]
    entry = make_entry(source=STRONG_SOURCE, input_refs=prereq_input)
    projection = make_projection(entry, source=STRONG_SOURCE)
    dependent = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    report = report_for(dependent)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    resolution = {**resolution_for(entry), "input_refs": copy.deepcopy(prereq_input)}
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    assert receipt["entries"][0]["selected_result_ids"] == [dependent["result_id"]]
    job_receipts = [job_receipt]
    if prereq_job_receipt:
        job_receipts.append(prereq_job_receipt_doc)
    result = admit_evidence(
        projection,
        receipt,
        reports=[report, prereq_report],
        job_receipts=job_receipts,
        policy=policy_for(),
        resolutions=[resolution],
    )
    return result, result["entries"][0], prereq


def test_t1a_new014_authenticated_prerequisite_pass_admits_dependent():
    result, entry_result, prereq = prerequisite_scenario(prereq_status="passed")
    assert entry_result["admitted"] is True
    assert result["remaining_work"] == []
    derived = [
        fact
        for fact in entry_result["facts"]
        if fact["result_id"] == prereq["result_id"]
    ]
    assert derived and derived[0]["selected"] is False
    assert derived[0]["issuer_status"] == "verified"


@pytest.mark.parametrize(
    "scenario,reason",
    [
        ({"prereq_job_receipt": False}, "prerequisite_job_receipt_missing"),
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
        ({"consumed_id": "sha256:" + "a" * 64}, "prerequisite_result_missing"),
    ],
)
def test_t1a_new014_unauthenticated_prerequisite_pass_cannot_satisfy_dependency(
    scenario, reason
):
    result, entry_result, _prereq = prerequisite_scenario(
        prereq_status="passed", **scenario
    )
    assert entry_result["admitted"] is False
    assert entry_result["status"] == "unverified"
    assert entry_result["obligation_status"] == "unknown"
    assert reason in entry_result["reasons"]
    assert "prerequisite_result_failed" not in entry_result["reasons"]
    assert len(result["remaining_work"]) == 1


def test_t1a_new014_prerequisite_from_other_attempt_is_scope_mismatch():
    result, entry_result, _prereq = prerequisite_scenario(
        prereq_status="passed", prereq_attempt_ref="attempt/0"
    )
    assert entry_result["admitted"] is False
    assert "prerequisite_result_scope_mismatch" in entry_result["reasons"]
    assert len(result["remaining_work"]) == 1


def test_t1a_new014_authenticated_prerequisite_failure_blocks_dependent():
    result, entry_result, prereq = prerequisite_scenario(prereq_status="failed")
    assert entry_result["admitted"] is False
    assert entry_result["status"] == "unsatisfied"
    assert entry_result["obligation_status"] == "unsatisfied"
    assert "prerequisite_result_failed" in entry_result["reasons"]
    assert len(result["remaining_work"]) == 1
    assert any(
        fact["result_id"] == prereq["result_id"] and fact["status"] == "failed"
        for fact in entry_result["facts"]
    )


def test_t1a_new014_unrelated_same_name_failure_does_not_contaminate():
    projection, _receipt, report, _job_receipt = setup()
    # Even when an authorized report carries an informational blocked_by edge
    # naming a check that happens to fail in a separate, unconsumed Report, no
    # failure propagates across unrelated reports without a typed check_result.
    authorized_report = copy.deepcopy(report)
    authorized_report["checks"][0]["plan_authorized"] = True
    authorized_report["checks"][0]["check_contract"] = {
        "kind": check_contract.CHECK_CONTRACT_KIND,
        "schema_version": check_contract.CONTRACT_VERSION,
        "status": "valid",
    }
    authorized_report["checks"][0]["blocked_by"] = [
        {"producer_ref": {"kind": "check", "name": "docs-inventory"}}
    ]
    auth_ref = report_ref_for(authorized_report)
    auth_receipt_doc = job_receipt_for(auth_ref)
    entry = projection["checks"][0]
    auth_receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution_for(entry)],
        observations=[observation_for(authorized_report, auth_ref, auth_receipt_doc)],
    )
    unrelated_failed = native(status="failed", source=STRONG_SOURCE)
    unrelated_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "docs-inventory",
                "status": "failed",
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [unrelated_failed],
            }
        ],
    }
    unrelated_ref = report_ref_for(unrelated_report)
    unrelated_receipt = {
        **job_receipt_for(unrelated_ref),
        "job_ref": "job-unrelated",
    }
    result = admit_evidence(
        projection,
        auth_receipt,
        reports=[authorized_report, unrelated_report],
        job_receipts=[auth_receipt_doc, unrelated_receipt],
        policy=policy_for(),
    )
    entry_result = result["entries"][0]
    assert entry_result["admitted"] is True
    assert result["remaining_work"] == []


def test_t1a_new014_transitive_prerequisite_and_unapproved_impl_block_dependent():
    unapproved_impl = {
        **IMPLEMENTATION,
        "implementation_sha256": "f" * 64,
    }
    prereq = native(status="passed", source=STRONG_SOURCE)
    prereq_report = report_for(prereq, implementation=unapproved_impl)
    prereq_ref = report_ref_for(prereq_report)
    prereq_receipt = {**job_receipt_for(prereq_ref), "job_ref": "job-prereq"}
    prereq_input = [{"kind": "check_result", "result_id": prereq["result_id"]}]
    entry = make_entry(source=STRONG_SOURCE, input_refs=prereq_input)
    projection = make_projection(entry, source=STRONG_SOURCE)
    dependent = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    report = report_for(dependent)
    ref = report_ref_for(report)
    jr = job_receipt_for(ref)
    res = {**resolution_for(entry), "input_refs": copy.deepcopy(prereq_input)}
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[res],
        observations=[observation_for(report, ref, jr)],
    )
    unapproved_result = admit_evidence(
        projection,
        receipt,
        reports=[report, prereq_report],
        job_receipts=[jr, prereq_receipt],
        policy=policy_for(),
        resolutions=[res],
        authority=lambda ctx: ctx["issuer_ref"] == JOB_ISSUER,
    )
    assert unapproved_result["entries"][0]["admitted"] is False
    assert (
        "prerequisite_implementation_unapproved"
        in unapproved_result["entries"][0]["reasons"]
    )

    # Transitive chain: dependent -> middle -> root(missing receipt).
    root_res = native(status="passed", source=STRONG_SOURCE)
    root_report = report_for(root_res)
    middle = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="mid-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=[{"kind": "check_result", "result_id": root_res["result_id"]}],
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    mid_report = report_for(middle)
    mid_ref = report_ref_for(mid_report)
    mid_jr = {**job_receipt_for(mid_ref), "job_ref": "job-mid"}
    top_input = [{"kind": "check_result", "result_id": middle["result_id"]}]
    top_entry = make_entry(source=STRONG_SOURCE, input_refs=top_input)
    top_proj = make_projection(top_entry, source=STRONG_SOURCE)
    top = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="top-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(top_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    top_report = report_for(top)
    top_ref = report_ref_for(top_report)
    top_jr = job_receipt_for(top_ref)
    top_res = {**resolution_for(top_entry), "input_refs": copy.deepcopy(top_input)}
    top_receipt = reconciliation.reconcile_expected_results(
        top_proj,
        routing=[routing_for(top_entry)],
        resolutions=[top_res],
        observations=[observation_for(top_report, top_ref, top_jr)],
    )
    transitive_res = admit_evidence(
        top_proj,
        top_receipt,
        reports=[top_report, mid_report, root_report],
        job_receipts=[top_jr, mid_jr],
        policy=policy_for(),
        resolutions=[top_res],
    )
    assert transitive_res["entries"][0]["admitted"] is False
    assert "prerequisite_job_receipt_missing" in transitive_res["entries"][0]["reasons"]


def test_t1a_new014_same_job_attempt_independent_checks_isolate_pass_and_fail():
    tach_entry = make_entry("tach", rule_ref=RULE_TACH, source=STRONG_SOURCE)
    vulture_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
    projection = make_projection([tach_entry, vulture_entry], source=STRONG_SOURCE)
    tach_pass = native(status="passed", source=STRONG_SOURCE, rule=RULE_TACH)
    vulture_def = check_contract.definition_for("vulture")
    vulture_fail = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="failed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=1,
        evidence={"stdout": "unused symbol"},
        rule_ref=copy.deepcopy(RULE_VULTURE),
        runner_ref=RUNNER_REF,
        profile_ref=None,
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
    job_receipt = job_receipt_for(report_ref)
    resolutions = [
        resolution_for(tach_entry),
        {
            **resolution_for(vulture_entry),
            "rule_ref": copy.deepcopy(RULE_VULTURE),
        },
    ]
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(tach_entry), routing_for(vulture_entry)],
        resolutions=resolutions,
        observations=[
            {
                "job_ref": "job-1",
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
        "trusted_issuers": [copy.deepcopy(JOB_ISSUER)],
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
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy,
        resolutions=resolutions,
    )
    assert result["status"] == "partial"
    by_name = {item["name"]: item for item in result["entries"]}
    assert by_name["tach"]["admitted"] is True
    assert by_name["tach"]["obligation_status"] == "satisfied"
    assert by_name["vulture"]["admitted"] is False
    assert by_name["vulture"]["obligation_status"] == "unsatisfied"
    assert "native_failed" in by_name["vulture"]["reasons"]
    assert [item["expected_check_ref"] for item in result["remaining_work"]] == [
        vulture_entry["expected_check_ref"]
    ]


def test_t1a_new014_different_attempt_verified_failure_preserved_for_gate_projection():
    projection, receipt, report, job_receipt = setup()
    failed_result = native(status="failed")
    failed_report = report_for(failed_result)
    failed_report_ref = report_ref_for(failed_report)
    # Prior attempt (attempt/0) failed with verified issuer; current attempt/1
    # passed. T1-a keeps the attempt/1 selected witness while preserving the
    # verified failure in facts/diagnostics for #61 R1 adjudication.
    failed_job_receipt = {
        **job_receipt_for(failed_report_ref),
        "attempt_ref": "attempt/0",
    }
    evidence = compact_evidence(failed_result, failed_report_ref, failed_job_receipt)
    updated = with_observed(receipt, evidence)
    result = admit_evidence(
        projection,
        updated,
        reports=[report, failed_report],
        job_receipts=[job_receipt, failed_job_receipt],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["admitted"] is True
    assert "shared_report_authenticated_failure" not in entry["reasons"]
    assert "native_failed" in entry["reasons"]
    assert any(
        fact["status"] == "failed"
        and fact["integrity_status"] == "verified"
        and fact["issuer_status"] == "verified"
        for fact in entry["observed_diagnostics"]
    )


def test_t1a_shared_report_contamination_blocks_selected_witness():
    projection, receipt, report, job_receipt = setup()
    bad_result = native(status="failed")
    bad_report = report_for(bad_result)
    # Deliberately point the bad observation at the selected report identity.
    evidence = compact_evidence(
        bad_result,
        receipt["entries"][0]["selected_results"][0]["report_ref"],
        job_receipt,
    )
    updated = with_observed(receipt, evidence)
    result = admit_evidence(
        projection,
        updated,
        reports=[report, bad_report],
        job_receipts=[job_receipt],
        policy=policy_for(),
    )
    entry = result["entries"][0]
    assert entry["admitted"] is False
    assert entry["origin_status"] == "rejected"
    assert "selected_witness_contaminated" in entry["reasons"]


def test_t1a_schema_v2_same_name_refs_are_separate_instances():
    from test_reconciliation import (
        EVENT as V2_EVENT,
    )
    from test_reconciliation import (
        HYGIENE_RULE,
        PROFILE,
        PROFILE_REF,
        PROFILE_SOURCE,
        SOURCES_RULE,
    )
    from test_reconciliation import (
        SELECTION_RULE as V2_RULE,
    )
    from test_reconciliation import (
        WEAK_SOURCE as V2_SOURCE,
    )
    from test_reconciliation import (
        make_entry as fixture_entry,
    )

    other_event = {**V2_EVENT, "head_ref": "refs/heads/topic2"}
    first = fixture_entry(
        "tach",
        rule_ref=RULE_TACH,
        source=V2_SOURCE,
        event=V2_EVENT,
        selection_rule=V2_RULE,
        profile_ref=PROFILE_REF,
    )
    second = fixture_entry(
        "tach",
        rule_ref=RULE_TACH,
        source=OTHER_SOURCE,
        event=other_event,
        selection_rule=V2_RULE,
        profile_ref=PROFILE_REF,
    )

    def scope_for(event, source):
        return expected_checks.scope_identity(
            None,
            PROFILE_REF,
            PROFILE_SOURCE,
            event,
            source,
            V2_RULE,
            HYGIENE_RULE,
            SOURCES_RULE,
            profile_sha256=PROFILE["profile_sha256"],
            evaluated_at=PROFILE["evaluated_at"],
        )

    def ref_for(entry, event, source):
        return {
            "source_ref": "refs/heads/topic",
            "local_ref": "refs/heads/topic",
            "remote_ref": "origin",
            "ref_action": "update",
            "force_push": False,
            "baseline_status": "ok",
            "event_ref": copy.deepcopy(event),
            "source": copy.deepcopy(source),
            "scope_id": scope_for(event, source),
            "expected_set_ref": expected_checks.set_identity(
                [entry], (), schema_version=2
            ),
            "checks": [entry],
            "non_check_obligations": [],
            "status": "partial",
        }

    first_ref = ref_for(first, V2_EVENT, V2_SOURCE)
    second_ref = ref_for(second, other_event, OTHER_SOURCE)
    projection = {
        "kind": expected_checks.EXPECTED_KIND,
        "schema_version": 2,
        "projection_source": "effective_profile",
        "status": "partial",
        "reason": "test",
        "effective_profile": copy.deepcopy(PROFILE),
        "trusted_admission_status": "not_evaluated",
        "hygiene_rule_ref": copy.deepcopy(HYGIENE_RULE),
        "sources_rule_ref": copy.deepcopy(SOURCES_RULE),
        "selection_rule_ref": copy.deepcopy(V2_RULE),
        "event_ref": copy.deepcopy(V2_EVENT),
        "source_ref": copy.deepcopy(V2_SOURCE),
        "checks": [],
        "non_check_obligations": [],
        "consumer": None,
        "profile_ref": copy.deepcopy(PROFILE_REF),
        "profile_source": PROFILE_SOURCE,
        "consumer_completeness": "per_ref_container_only",
        "per_ref": [first_ref, second_ref],
    }
    result = native(profile_ref=PROFILE_REF)
    report = report_for(result)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    first_receipt = reconciliation.reconcile_expected_results(
        projection,
        ref_scope_id=first_ref["scope_id"],
        routing=[routing_for(first)],
        resolutions=[resolution_for(first)],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    second_native = native(source=OTHER_SOURCE, profile_ref=PROFILE_REF)
    second_report = report_for(second_native)
    second_report_ref = report_ref_for(second_report)
    second_job_receipt = job_receipt_for(second_report_ref)
    second_resolution = {
        "expected_check_ref": second["expected_check_ref"],
        "rule_ref": copy.deepcopy(RULE_TACH),
        "source_ref": copy.deepcopy(OTHER_SOURCE),
        "rule_source_ref": {"name": "docs-rule", "version": "1", "sha256": "7" * 64},
        "source_receipt_ref": {
            "name": "docs-source",
            "version": "1",
            "sha256": "8" * 64,
        },
    }
    second_receipt = reconciliation.reconcile_expected_results(
        projection,
        ref_scope_id=second_ref["scope_id"],
        routing=[routing_for(second)],
        resolutions=[second_resolution],
        observations=[
            observation_for(second_report, second_report_ref, second_job_receipt)
        ],
    )
    ref_a_verifier = lambda context: context["scope_id"] == first_ref["scope_id"]
    first_result = admit_evidence(
        projection,
        first_receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        ref_scope_id=first_ref["scope_id"],
        resolution_authority=ref_a_verifier,
    )
    second_result = admit_evidence(
        projection,
        second_receipt,
        reports=[second_report],
        job_receipts=[second_job_receipt],
        policy=policy_for(),
        resolutions=[second_resolution],
        ref_scope_id=second_ref["scope_id"],
        resolution_authority=ref_a_verifier,
    )
    assert first_result["status"] == "admitted", (
        first_result["entries"][0]["reasons"],
        first_result["entries"][0]["origin_status"],
        first_result["entries"][0]["integrity_status"],
        first_result["entries"][0].get("facts"),
    )
    assert first_result["entries"][0]["admitted"] is True
    assert second_result["entries"][0]["admitted"] is False
    assert "resolution_authority_unverified" in second_result["entries"][0]["reasons"]
    assert second_result["remaining_work"]
    first_key = f"{first_ref['scope_id']}/{first['expected_check_ref']}"
    second_key = f"{second_ref['scope_id']}/{second['expected_check_ref']}"
    assert first_key in first_result["accepted_coverage_by_instance"]
    assert second_key not in first_result["accepted_coverage_by_instance"]
    assert second_key in second_result["accepted_coverage_by_instance"]
    assert second_key not in first_result["accepted_coverage_by_instance"]


def test_t1a_expected_source_derivation_is_enforced():
    entry = make_entry(source=STRONG_SOURCE)
    projection = make_projection(entry, source=STRONG_SOURCE)
    result = native(source=STRONG_SOURCE)
    report = report_for(result)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    resolution = resolution_for(entry)
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    positive = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        resolutions=[resolution],
    )
    assert positive["status"] == "admitted"

    forged = copy.deepcopy(resolution)
    forged["source_ref"] = copy.deepcopy(OTHER_SOURCE)
    negative = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        resolutions=[forged],
    )
    entry_result = negative["entries"][0]
    assert entry_result["admitted"] is False
    assert entry_result["resolution_status"] == "unverified"
    assert negative["remaining_work"]


def test_t1a_duplicate_receipt_entry_is_rejected():
    projection, receipt, report, job_receipt = setup()
    duplicate = copy.deepcopy(receipt)
    duplicate["entries"].append(copy.deepcopy(duplicate["entries"][0]))
    duplicate["receipt_ref"] = reconciliation._digest(
        {key: value for key, value in duplicate.items() if key != "receipt_ref"}
    )
    with pytest.raises(
        admission.AdmissionError, match="admission_receipt_invalid"
    ) as raised:
        admit_evidence(
            projection,
            duplicate,
            reports=[report],
            job_receipts=[job_receipt],
            policy=policy_for(),
        )
    assert raised.value.native_code == "receipt_expected_check_ref_duplicate"
    with pytest.raises(
        reconciliation.ReconciliationError,
        match="receipt_expected_check_ref_duplicate",
    ):
        reconciliation.validate_receipt(duplicate)


def test_t1a_malformed_receipt_entry_is_not_an_attribute_error():
    projection, receipt, report, job_receipt = setup()
    malformed = copy.deepcopy(receipt)
    malformed["entries"].append("not-an-entry")
    malformed["receipt_ref"] = reconciliation._digest(
        {key: value for key, value in malformed.items() if key != "receipt_ref"}
    )
    with pytest.raises(
        admission.AdmissionError, match="admission_receipt_invalid"
    ) as raised:
        admission.admit_evidence(
            projection,
            malformed,
            reports=[report],
            job_receipts=[job_receipt],
            policy=policy_for(),
            authority=authority_for(),
            resolutions=[],
            resolution_authority=resolution_authority_for(),
        )
    assert raised.value.native_code == "receipt_entries_invalid"


def test_t1a_resolution_verifier_exception_keeps_diagnosis():
    projection, receipt, report, job_receipt = setup()

    def broken(context):
        raise RuntimeError("verifier crashed")

    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        resolution_authority=broken,
    )
    entry = result["entries"][0]
    assert entry["resolution_status"] == "rejected"
    assert "resolution_authority_verifier_error" in entry["reasons"]
    assert entry["admitted"] is False


def _bound_source(
    path_hashes,
    *,
    snapshot="worktree",
    actual="worktree",
    head_commit="2" * 40,
    tree="3" * 40,
    scope_kind="check_input_closure",
    binding_status=None,
    materialization_ref=None,
):
    canonical_paths = {str(k).replace("\\", "/"): v for k, v in path_hashes.items()}
    digest = reconciliation._digest(canonical_paths).removeprefix("sha256:")
    source = check_contract.source_ref(
        snapshot,
        declared_target_tree=tree,
        actual_execution_source=actual,
        head_commit=head_commit,
        content_digest=digest,
        verified_scope=sorted(canonical_paths),
        scope_kind=scope_kind,
        binding_status=binding_status,
        materialization_ref=materialization_ref,
    )
    binding = {
        "algorithm": "sha256-paths",
        "digest": digest,
        "paths": dict(sorted(canonical_paths.items())),
    }
    return source, binding


def _prereq_multi_receipt_fixture(
    *,
    prereq_source=STRONG_SOURCE,
    dep_source=STRONG_SOURCE,
    prereq_runner_ref=RUNNER_REF,
    prereq_binding=None,
    dep_binding=None,
    dep_extra_inputs=(),
    dep_artifact_closures=None,
    receipt_specs=(),
    alt_prereq_reports=(),
    trusted_issuers=None,
    expect_reconcile=True,
):
    docs_def = check_contract.definition_for("docs")
    prereq = check_contract.native_result(
        docs_def,
        source=copy.deepcopy(prereq_source),
        status="passed",
        result_origin="host",
        result_instance="prereq-inv",
        native_exit_code=0,
        evidence={"stdout": "docs/guide.md"},
        rule_ref=check_contract.rule_ref("docs", 1, digest="a" * 64),
        runner_ref=prereq_runner_ref,
        profile_ref=None,
        tool=check_contract.tool_ref("git/ls-files"),
    )
    prereq_check_block = {
        "name": "docs-inventory",
        "status": "passed",
        "verification_implementation": copy.deepcopy(IMPLEMENTATION),
        "native_results": [prereq],
    }
    if prereq_binding is not None:
        prereq_check_block["source_content_binding"] = copy.deepcopy(prereq_binding)
    prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [prereq_check_block],
    }
    prereq_report_ref = report_ref_for(prereq_report)
    all_reports_map = [prereq_report]
    alt_report_refs = []
    for extra_check_meta in alt_prereq_reports:
        alt_report = {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": [
                {
                    **copy.deepcopy(prereq_check_block),
                    **copy.deepcopy(extra_check_meta),
                    "native_results": [prereq],
                }
            ],
        }
        all_reports_map.append(alt_report)
        alt_report_refs.append(report_ref_for(alt_report))
    prereq_input = [
        {"kind": "check_result", "result_id": prereq["result_id"]},
        *[copy.deepcopy(item) for item in dep_extra_inputs],
    ]
    entry = make_entry(source=dep_source, input_refs=prereq_input)
    projection = make_projection(entry, source=dep_source)
    dependent = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(dep_source),
        status="passed",
        result_origin="host",
        result_instance="run-1",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    report = report_for(dependent)
    if dep_binding is not None:
        report["checks"][0]["source_content_binding"] = copy.deepcopy(dep_binding)
    if dep_artifact_closures is not None:
        report["artifact_closure"] = copy.deepcopy(dep_artifact_closures)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    resolution = {
        **resolution_for(entry),
        "source_ref": copy.deepcopy(dep_source),
        "input_refs": copy.deepcopy(prereq_input),
    }
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[resolution],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    if expect_reconcile:
        assert receipt["entries"][0]["binding_status"] == "matched"
    prereq_receipts = []
    for spec in receipt_specs:
        target_report_idx = spec.get("report_idx")
        ref = (
            prereq_report_ref
            if target_report_idx is None
            else alt_report_refs[target_report_idx]
        )
        doc = {
            **job_receipt_for(ref, issuer=spec.get("issuer", JOB_ISSUER)),
            "job_ref": spec.get("job_ref", "job-prereq"),
            "attempt_ref": spec.get("attempt_ref", ATTEMPT_REF),
            "run_ref": spec.get("run_ref", RUN_REF),
            "runner_ref": spec.get("runner_ref", RUNNER_REF),
        }
        for opt in ("scope_id", "expected_set_ref", "invocation_ref", "event_ref"):
            if opt in spec and spec[opt] is not None:
                doc[opt] = spec[opt]
        prereq_receipts.append(doc)
    policy = policy_for()
    if trusted_issuers:
        policy["trusted_issuers"].extend(copy.deepcopy(trusted_issuers))
    policy["approved_implementations"].append(
        {
            "check_id": docs_def.check_id,
            "definition_version": docs_def.definition_version,
            **IMPLEMENTATION,
        }
    )
    accepted_issuers = [
        copy.deepcopy(JOB_ISSUER),
        *(copy.deepcopy(trusted_issuers or ())),
    ]
    result = admit_evidence(
        projection,
        receipt,
        reports=[report, *all_reports_map],
        job_receipts=[job_receipt, *prereq_receipts],
        policy=policy,
        authority=lambda ctx: (
            ctx["issuer_ref"] in accepted_issuers
            and ctx["implementation"] == IMPLEMENTATION
        ),
        resolutions=[resolution],
    )
    return result, result["entries"][0], prereq, prereq_receipts


def test_t1a_new014_multiple_receipts_select_unique_in_scope_regardless_of_order():
    # Create an out-of-scope authenticated receipt whose digest may sort before
    # or after the valid matching-scope receipt, plus an untrusted noise receipt.
    wrong_scope = {
        "job_ref": "job-prereq-000",
        "scope_id": "sha256:" + "0" * 64,
    }
    wrong_attempt = {
        "job_ref": "job-prereq-zzz",
        "attempt_ref": "attempt/0",
    }
    rogue = {
        "job_ref": "job-prereq-rogue",
        "issuer": {"name": "rogue", "version": "1", "sha256": "9" * 64},
    }
    right = {"job_ref": "job-prereq-match"}
    right_sha = None
    for ordered in (
        [wrong_scope, rogue, right],
        [right, wrong_scope, wrong_attempt],
        [wrong_attempt, wrong_scope, right],
    ):
        res, entry_res, prereq, created = _prereq_multi_receipt_fixture(
            receipt_specs=ordered
        )
        assert entry_res["admitted"] is True
        assert entry_res["status"] == "admitted"
        assert res["remaining_work"] == []
        matching = next(doc for doc in created if doc["job_ref"] == "job-prereq-match")
        expected_ref = reconciliation._digest(matching)
        if right_sha is None:
            right_sha = expected_ref
        else:
            assert expected_ref == right_sha
        prereq_facts = [
            f for f in entry_res["facts"] if f["result_id"] == prereq["result_id"]
        ]
        assert [f["job_receipt_ref"] for f in prereq_facts] == [right_sha]


def test_t1a_new014_duplicate_observation_allows_coverage_with_origin_tracing():
    # Under #66-C duplicate-observation rules, two distinct jobs observing the
    # exact same immutable Report, Issuer, Run, Attempt, Runner, and attribution
    # represent redundant delivery of ONE execution fact rather than a conflict.
    rec_a = {"job_ref": "job-prereq-alpha", "invocation_ref": "inv/1"}
    rec_b = {"job_ref": "job-prereq-beta", "invocation_ref": "inv/1"}
    observed_digests = None
    for ordered in ([rec_a, rec_b], [rec_b, rec_a]):
        res, entry_res, prereq, created = _prereq_multi_receipt_fixture(
            receipt_specs=ordered
        )
        assert entry_res["admitted"] is True
        assert res["remaining_work"] == []
        prereq_facts = [
            f for f in entry_res["facts"] if f["result_id"] == prereq["result_id"]
        ]
        assert len(prereq_facts) == 1
        pf = prereq_facts[0]
        assert pf["duplicate_observation"] is True
        assert pf["observed_job_refs"] == ["job-prereq-alpha", "job-prereq-beta"]
        expected_refs = sorted(reconciliation._digest(doc) for doc in created)
        assert pf["observed_job_receipt_refs"] == expected_refs
        if observed_digests is None:
            observed_digests = (pf["job_receipt_ref"], expected_refs)
        else:
            assert (pf["job_receipt_ref"], expected_refs) == observed_digests


def test_t1a_new014_conflicting_attribution_or_reports_preserve_conflict_not_guess():
    second_issuer = {"name": "secondary-issuer", "version": "1", "sha256": "8" * 64}
    # 1. Conflicting Report wrappers claiming same immutable result_id
    for ordered in (
        [{"job_ref": "job-a"}, {"job_ref": "job-b", "report_idx": 0}],
        [{"job_ref": "job-b", "report_idx": 0}, {"job_ref": "job-a"}],
    ):
        res, entry_res, _, _ = _prereq_multi_receipt_fixture(
            receipt_specs=ordered,
            alt_prereq_reports=[{"name": "docs-alt-wrapper"}],
        )
        assert entry_res["admitted"] is False
        assert "prerequisite_result_conflict" in entry_res["reasons"]
        assert len(res["remaining_work"]) == 1

    # 2. Genuine attribution conflicts (different issuer / runner / invocation /
    #    scope_id omission / duplicate (job_ref, run_ref, attempt_ref))
    #    For the differing-runner pair, the Native Result omits runner_ref so
    #    both Host and Dagger job receipts pass R2-runner-consistency and reach
    #    multi-receipt attribution conflict adjudication.
    conflict_pairs = (
        (
            {"job_ref": "job-a", "issuer": JOB_ISSUER},
            {"job_ref": "job-b", "issuer": second_issuer},
            RUNNER_REF,
        ),
        (
            {"job_ref": "job-a", "runner_ref": "execution:host"},
            {"job_ref": "job-b", "runner_ref": "execution:dagger"},
            None,
        ),
        (
            {"job_ref": "job-a", "invocation_ref": "inv/1"},
            {"job_ref": "job-b", "invocation_ref": "inv/2"},
            RUNNER_REF,
        ),
        (
            {"job_ref": "job-a", "invocation_ref": "inv/1"},
            {"job_ref": "job-b"},
            RUNNER_REF,
        ),
        (
            {"job_ref": "job-same", "invocation_ref": "inv/1"},
            {"job_ref": "job-same", "invocation_ref": None},
            RUNNER_REF,
        ),
    )
    for spec_a, spec_b, p_runner in conflict_pairs:
        for ordered in ([spec_a, spec_b], [spec_b, spec_a]):
            res, entry_res, _, _ = _prereq_multi_receipt_fixture(
                prereq_runner_ref=p_runner,
                receipt_specs=ordered,
                trusted_issuers=[second_issuer],
            )
            assert entry_res["admitted"] is False
            assert "prerequisite_result_conflict" in entry_res["reasons"]
            assert len(res["remaining_work"]) == 1


def test_t1a_new014_cross_check_per_check_source_and_consumer_view_closure():
    prereq_src, prereq_bind = _bound_source(
        {"docs/guide.md": "1" * 64},
        actual="worktree",
    )
    dep_overlay_src, dep_bind = _bound_source(
        {"src/app.py": "2" * 64, "tach.toml": "3" * 64, "docs/generated.md": "d" * 64},
        actual="dagger_directory",
        scope_kind="full_input_closure",
        binding_status="byte_tree",
        materialization_ref="sha256:" + "f" * 64,
    )
    res, entry_res, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=prereq_src,
        dep_source=dep_overlay_src,
        prereq_binding=prereq_bind,
        dep_binding=dep_bind,
        dep_extra_inputs=(
            {
                "kind": "generated_input",
                "input_kind": "file",
                "path": "docs/generated.md",
                "sha256": "d" * 64,
            },
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert entry_res["admitted"] is True
    assert res["remaining_work"] == []

    # Same repo identity check still refuses weak/unknown prereq, drifted
    # commit/tree, or same-closure byte drift without overlay (even when dep
    # carries an unrelated generated_input!).
    different_commit = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="9" * 40,
        content_digest="a" * 64,
        verified_scope=["docs/guide.md"],
        scope_kind="check_input_closure",
    )
    for bad_prereq, bad_dep, extra in (
        (different_commit, dep_overlay_src, ()),
        (WEAK_SOURCE, STRONG_SOURCE, ()),
        (OTHER_SOURCE, STRONG_SOURCE, ()),
        (
            OTHER_SOURCE,
            STRONG_SOURCE,
            (
                {
                    "kind": "generated_input",
                    "input_kind": "file",
                    "path": "docs/unrelated.md",
                    "sha256": "d" * 64,
                },
            ),
        ),
    ):
        _res, bad_entry, _, _ = _prereq_multi_receipt_fixture(
            prereq_source=bad_prereq,
            dep_source=bad_dep,
            dep_extra_inputs=extra,
            receipt_specs=[{"job_ref": "job-prereq"}],
        )
        assert bad_entry["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in bad_entry["reasons"]


def test_t1a_new014_overlapping_closure_byte_consistency_and_generated_overlay():
    shared_sha = "4" * 64
    drifted_shared = "5" * 64
    gen_old = "6" * 64
    gen_new = "7" * 64

    # 1. Different Check closures WITH real overlap (`docs/shared.md` & `ci-hygiene.toml`):
    #    when intersecting paths agree byte-for-byte, unrelated paths (`docs/only.md` vs
    #    `src/app.py`) and differing execution source (`worktree` vs `dagger_directory`)
    #    pass cleanly.
    p_src, p_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/only.md": "a" * 64,
        },
        actual="worktree",
    )
    d_src, d_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    res_ok, entry_ok, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_src,
        dep_source=d_src,
        prereq_binding=p_bind,
        dep_binding=d_bind,
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert entry_ok["admitted"] is True
    assert res_ok["remaining_work"] == []

    # 2. Varying ONLY unrelated non-overlapping file (`docs/only.md`) keeps passing.
    p_unrel_src, p_unrel_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/only.md": "c" * 64,
        },
        actual="worktree",
    )
    res_unrel, entry_unrel, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_unrel_src,
        dep_source=d_src,
        prereq_binding=p_unrel_bind,
        dep_binding=d_bind,
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert entry_unrel["admitted"] is True
    assert res_unrel["remaining_work"] == []

    # 3. Drifted byte on overlapping `docs/shared.md`:
    #    (a) no overlay -> rejected
    #    (b) unrelated generated_input -> still rejected
    #    (c) unproven overlap (missing source_content_binding) -> fail-closed rejected
    #    (d) tampered source_content_binding -> rejected
    d_drift_src, d_drift_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": drifted_shared,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    tampered_bind = copy.deepcopy(d_bind)
    tampered_bind["paths"]["docs/shared.md"] = "f" * 64
    for prereq_s, prereq_b, dep_s, dep_b, extra in (
        (p_src, p_bind, d_drift_src, d_drift_bind, ()),
        (
            p_src,
            p_bind,
            d_drift_src,
            d_drift_bind,
            (
                {
                    "kind": "generated_input",
                    "input_kind": "file",
                    "path": "docs/unrelated.md",
                    "sha256": gen_new,
                },
            ),
        ),
        (p_src, None, d_src, None, ()),
        (p_src, p_bind, d_src, tampered_bind, ()),
        (
            p_src,
            p_bind,
            d_drift_src,
            d_drift_bind,
            (
                {
                    "kind": "generated_input",
                    "input_kind": "file",
                    "path": "docs/shared.md",
                    "sha256": "e" * 64,  # mismatches drifted_shared
                },
            ),
        ),
    ):
        _r, bad_e, _, _ = _prereq_multi_receipt_fixture(
            prereq_source=prereq_s,
            dep_source=dep_s,
            prereq_binding=prereq_b,
            dep_binding=dep_b,
            dep_extra_inputs=extra,
            receipt_specs=[{"job_ref": "job-prereq"}],
        )
        assert bad_e["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in bad_e["reasons"]

    # 4. Generated Overlay specifically proving the divergent overlapping path
    #    (`docs/gen.md`) while `docs/shared.md` & `ci-hygiene.toml` remain identical -> ADMITTED.
    p_gen_src, p_gen_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/gen.md": gen_old,
        },
        actual="worktree",
    )
    d_gen_src, d_gen_bind = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/gen.md": gen_new,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    res_gen, entry_gen, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_gen_src,
        dep_source=d_gen_src,
        prereq_binding=p_gen_bind,
        dep_binding=d_gen_bind,
        dep_extra_inputs=(
            {
                "kind": "generated_input",
                "input_kind": "file",
                "path": "docs/gen.md",
                "sha256": gen_new,
            },
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert entry_gen["admitted"] is True
    assert res_gen["remaining_work"] == []


def test_prerequisite_directory_overlay_requires_verified_member_digests():
    shared_sha = "4" * 64
    drifted_sha = "5" * 64
    gen_sha = "7" * 64
    new_shared_sha = "8" * 64
    dir_sha = "9" * 64
    producer_ref = {"kind": "prerequisite_action", "name": "gen-docs"}
    consumer_ref = {"kind": "check", "name": "reconciled"}
    dir_overlay = {
        "kind": "generated_input",
        "input_kind": "directory",
        "producer_ref": producer_ref,
        "path": "docs/",
        "sha256": dir_sha,
    }

    def dir_closure(
        *,
        verified=True,
        sha=dir_sha,
        files=("docs/generated.md",),
        digests=None,
        consumer=consumer_ref,
        producer=producer_ref,
    ):
        entry = {
            "producer_ref": copy.deepcopy(producer),
            "consumer_ref": copy.deepcopy(consumer),
            "output_ref": {"kind": "directory", "path": "docs", "sha256": dir_sha},
            "verified": verified,
            "reason": None if verified else "data_artifact_digest_mismatch",
            "sha256": sha,
            "materialized_files": list(files),
        }
        if digests is not None:
            entry["materialized_file_digests"] = dict(digests)
        return [entry]

    # 1. Directory overlay docs/ generates docs/generated.md ONLY; docs/shared.md drifted
    #    between prereq & dep -> NOT waived by docs/ prefix -> REJECTED!
    p_s1, p_b1 = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/only.md": "a" * 64,
        },
        actual="worktree",
    )
    d_s1, d_b1 = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": drifted_sha,
            "docs/generated.md": gen_sha,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    _r1, e1, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_s1,
        dep_source=d_s1,
        prereq_binding=p_b1,
        dep_binding=d_b1,
        dep_extra_inputs=(dir_overlay,),
        dep_artifact_closures=dir_closure(
            files=("docs/generated.md",),
            digests={"docs/generated.md": gen_sha},
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert e1["admitted"] is False
    assert "prerequisite_result_scope_mismatch" in e1["reasons"]

    # 2. Same setup where docs/shared.md did NOT drift -> docs/shared.md stays in
    #    uncovered_overlap and matches -> ADMITTED.
    d_s2, d_b2 = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": shared_sha,
            "docs/generated.md": gen_sha,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    res2, e2, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_s1,
        dep_source=d_s2,
        prereq_binding=p_b1,
        dep_binding=d_b2,
        dep_extra_inputs=(dir_overlay,),
        dep_artifact_closures=dir_closure(
            files=("docs/generated.md",),
            digests={"docs/generated.md": gen_sha},
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert e2["admitted"] is True
    assert res2["remaining_work"] == []

    # 3. Producer genuinely overwrote docs/shared.md inside docs/ -> verified
    #    materialized_files + materialized_file_digests matches dep_paths -> ADMITTED.
    d_s3, d_b3 = _bound_source(
        {
            "ci-hygiene.toml": "1" * 64,
            "docs/shared.md": new_shared_sha,
            "docs/generated.md": gen_sha,
            "src/app.py": "b" * 64,
        },
        actual="dagger_directory",
    )
    res3, e3, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_s1,
        dep_source=d_s3,
        prereq_binding=p_b1,
        dep_binding=d_b3,
        dep_extra_inputs=(dir_overlay,),
        dep_artifact_closures=dir_closure(
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": new_shared_sha},
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert e3["admitted"] is True
    assert res3["remaining_work"] == []

    # 4. Unproven / broken directory overlay closures MUST fail closed even if sha256 matches:
    bad_closures = [
        None,
        dir_closure(
            verified=False,
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": new_shared_sha},
        ),
        dir_closure(
            sha="f" * 64,
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": new_shared_sha},
        ),
        dir_closure(files=("docs/generated.md", "docs/shared.md"), digests=None),
        dir_closure(
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": "0" * 64},
        ),
        dir_closure(
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha},
        ),
        dir_closure(
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": new_shared_sha},
            consumer={"kind": "check", "name": "other"},
        ),
        dir_closure(
            files=("docs/generated.md", "docs/shared.md"),
            digests={"docs/generated.md": gen_sha, "docs/shared.md": new_shared_sha},
            producer={"kind": "prerequisite_action", "name": "other"},
        ),
        dir_closure(
            files=("docs/generated.md", "other/shared.md"),
            digests={"docs/generated.md": gen_sha, "other/shared.md": new_shared_sha},
        ),
    ]
    for bad_closure in bad_closures:
        _rb, eb, _, _ = _prereq_multi_receipt_fixture(
            prereq_source=p_s1,
            dep_source=d_s3,
            prereq_binding=p_b1,
            dep_binding=d_b3,
            dep_extra_inputs=(dir_overlay,),
            dep_artifact_closures=bad_closure,
            receipt_specs=[{"job_ref": "job-prereq"}],
        )
        assert eb["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in eb["reasons"]

    # 5. Missing dep source_content_binding with directory overlay MUST fail closed:
    _rnb, enb, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=p_s1,
        dep_source=d_s2,
        prereq_binding=p_b1,
        dep_binding=None,
        dep_extra_inputs=(dir_overlay,),
        dep_artifact_closures=dir_closure(
            files=("docs/generated.md",),
            digests={"docs/generated.md": gen_sha},
        ),
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert enb["admitted"] is False
    assert "prerequisite_result_scope_mismatch" in enb["reasons"]


def test_t1a_rejects_local_hook_job_receipt_under_external_issuer_policy():
    local_issuer = {
        "name": "engineering-ci.local-hook-job",
        "version": "1",
        "sha256": "c" * 64,
    }
    projection, receipt, report, job_receipt = setup(issuer=local_issuer)
    assert job_receipt["verification_status"] == "upstream_verified"
    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(issuer=JOB_ISSUER),
        authority=authority_for(issuer=JOB_ISSUER),
    )
    entry = result["entries"][0]
    assert entry["origin_status"] == "rejected"
    assert "authority_rejected" in entry["reasons"]
    assert entry["admitted"] is False

    # Even if the caller's authority callback is permissive, external trusted_issuers still rejects local-hook-job:
    lax = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(issuer=JOB_ISSUER),
        authority=lambda _ctx: True,
    )
    lax_entry = lax["entries"][0]
    assert lax_entry["origin_status"] == "rejected"
    assert "issuer_untrusted" in lax_entry["reasons"]
    assert lax_entry["admitted"] is False


def test_ip08_r2_x10_occurrence_scoped_rejection_does_not_poison_valid_prerequisite():
    prereq_def = check_contract.definition_for("vulture")
    prereq_rule = copy.deepcopy(RULE_VULTURE)
    other_prereq_rule = check_contract.rule_ref("vulture", 1, digest="e" * 64)
    prereq = check_contract.native_result(
        prereq_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="prereq-x10",
        native_exit_code=0,
        evidence={"stdout": "vulture ok"},
        rule_ref=copy.deepcopy(prereq_rule),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    prereq_input = [{"kind": "check_result", "result_id": prereq["result_id"]}]
    prereq_entry = make_entry("vulture", rule_ref=prereq_rule, source=STRONG_SOURCE)
    other_prereq_entry = make_entry(
        "vulture", rule_ref=other_prereq_rule, source=STRONG_SOURCE
    )
    dep_entry = make_entry("tach", source=STRONG_SOURCE, input_refs=prereq_input)
    dependent = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="dep-x10",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    bad_prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "vulture",
                "status": "passed",
                "plan_authorized": False,
                "check_contract": {"status": "valid"},
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [prereq],
            }
        ],
    }
    good_prereq_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [
            {
                "name": "vulture",
                "status": "passed",
                "plan_authorized": True,
                "check_contract": {"status": "valid"},
                "verification_implementation": copy.deepcopy(IMPLEMENTATION),
                "native_results": [prereq],
            }
        ],
    }
    dep_report = report_for(dependent)
    bad_ref = report_ref_for(bad_prereq_report)
    good_ref = report_ref_for(good_prereq_report)
    dep_ref = report_ref_for(dep_report)
    bad_jr = {**job_receipt_for(bad_ref), "job_ref": "job-bad"}
    good_jr = {**job_receipt_for(good_ref), "job_ref": "job-good"}
    dep_jr = job_receipt_for(dep_ref)
    assert len(admission.index_job_receipts([bad_jr, good_jr, dep_jr])) == 3

    # Case 1: Cross-Job X10 — job-bad report-rejected prereq while job-good validly observed it.
    proj_x10 = make_projection([prereq_entry, dep_entry], source=STRONG_SOURCE)
    prereq_routing = {
        "expected_check_ref": prereq_entry["expected_check_ref"],
        "mapping_status": "routed",
        "job_refs": ["job-bad", "job-good"],
        "job_instances": [
            {
                "job_ref": "job-bad",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "attempt_eligibility": "eligible",
                "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
            },
            {
                "job_ref": "job-good",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "attempt_eligibility": "eligible",
                "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
            },
        ],
    }
    resolutions_x10 = [
        {**resolution_for(prereq_entry), "rule_ref": copy.deepcopy(prereq_rule)},
        {**resolution_for(dep_entry), "input_refs": copy.deepcopy(prereq_input)},
    ]
    receipt_x10 = reconciliation.reconcile_expected_results(
        proj_x10,
        routing=[prereq_routing, routing_for(dep_entry)],
        resolutions=resolutions_x10,
        observations=[
            {
                **observation_for(bad_prereq_report, bad_ref, bad_jr),
                "job_ref": "job-bad",
            },
            {
                **observation_for(good_prereq_report, good_ref, good_jr),
                "job_ref": "job-good",
            },
            observation_for(dep_report, dep_ref, dep_jr),
        ],
    )
    policy = policy_for()
    policy["approved_implementations"].append(
        {
            "check_id": prereq_def.check_id,
            "definition_version": prereq_def.definition_version,
            **IMPLEMENTATION,
        }
    )
    admitted_x10 = admit_evidence(
        proj_x10,
        receipt_x10,
        reports=[bad_prereq_report, good_prereq_report, dep_report],
        job_receipts=[bad_jr, good_jr, dep_jr],
        policy=policy,
        resolutions=resolutions_x10,
    )
    dep_res = next(
        item
        for item in admitted_x10["entries"]
        if item["expected_check_ref"] == dep_entry["expected_check_ref"]
    )
    assert dep_res["admitted"] is True
    assert "prerequisite_result_rejected" not in dep_res["reasons"]

    # Case 2: Cross-Check rule_mismatch on an unrelated sibling entry must not poison
    # a prerequisite matched by its own Expected entry.
    proj_sibling = make_projection(
        [prereq_entry, other_prereq_entry, dep_entry], source=STRONG_SOURCE
    )
    resolutions_sib = [
        {**resolution_for(prereq_entry), "rule_ref": copy.deepcopy(prereq_rule)},
        {
            **resolution_for(other_prereq_entry),
            "rule_ref": copy.deepcopy(other_prereq_rule),
        },
        {**resolution_for(dep_entry), "input_refs": copy.deepcopy(prereq_input)},
    ]
    receipt_sib = reconciliation.reconcile_expected_results(
        proj_sibling,
        routing=[
            {
                **routing_for(prereq_entry),
                "job_refs": ["job-good"],
                "job_instances": [prereq_routing["job_instances"][1]],
            },
            {
                **routing_for(other_prereq_entry),
                "job_refs": ["job-good"],
                "job_instances": [prereq_routing["job_instances"][1]],
            },
            routing_for(dep_entry),
        ],
        resolutions=resolutions_sib,
        observations=[
            {
                **observation_for(good_prereq_report, good_ref, good_jr),
                "job_ref": "job-good",
            },
            observation_for(dep_report, dep_ref, dep_jr),
        ],
    )
    assert receipt_sib["entries"][0]["binding_status"] == "matched"
    assert receipt_sib["entries"][1]["rejected_results"][0]["reason"] == "rule_mismatch"
    admitted_sib = admit_evidence(
        proj_sibling,
        receipt_sib,
        reports=[good_prereq_report, dep_report],
        job_receipts=[good_jr, dep_jr],
        policy=policy,
        resolutions=resolutions_sib,
    )
    dep_sib = next(
        item
        for item in admitted_sib["entries"]
        if item["expected_check_ref"] == dep_entry["expected_check_ref"]
    )
    assert dep_sib["admitted"] is True
    assert "prerequisite_result_rejected" not in dep_sib["reasons"]

    # Case 3: Genuine prerequisite rejection (no Expected entry selected prereq; its own
    # Expected entry rejected that occurrence for rule_mismatch) MUST still block.
    proj_rej = make_projection([other_prereq_entry, dep_entry], source=STRONG_SOURCE)
    resolutions_rej = [
        {
            **resolution_for(other_prereq_entry),
            "rule_ref": copy.deepcopy(other_prereq_rule),
        },
        {**resolution_for(dep_entry), "input_refs": copy.deepcopy(prereq_input)},
    ]
    receipt_rej = reconciliation.reconcile_expected_results(
        proj_rej,
        routing=[
            {
                **routing_for(other_prereq_entry),
                "job_refs": ["job-good"],
                "job_instances": [prereq_routing["job_instances"][1]],
            },
            routing_for(dep_entry),
        ],
        resolutions=resolutions_rej,
        observations=[
            {
                **observation_for(good_prereq_report, good_ref, good_jr),
                "job_ref": "job-good",
            },
            observation_for(dep_report, dep_ref, dep_jr),
        ],
    )
    admitted_rej = admit_evidence(
        proj_rej,
        receipt_rej,
        reports=[good_prereq_report, dep_report],
        job_receipts=[good_jr, dep_jr],
        policy=policy,
        resolutions=resolutions_rej,
    )
    dep_rej = next(
        item
        for item in admitted_rej["entries"]
        if item["expected_check_ref"] == dep_entry["expected_check_ref"]
    )
    assert dep_rej["admitted"] is False
    assert "prerequisite_result_rejected" in dep_rej["reasons"]


def test_ip08_r2_callback_mutation_cannot_bypass_trusted_issuer_or_resolution():
    untrusted_issuer = {"name": "rogue-issuer", "version": "1", "sha256": "f" * 64}
    projection, receipt, report, job_receipt = setup(issuer=untrusted_issuer)
    original_issuer = copy.deepcopy(job_receipt["issuer_ref"])

    def mutating_authority(ctx):
        ctx["issuer_ref"]["name"] = JOB_ISSUER["name"]
        ctx["issuer_ref"]["sha256"] = JOB_ISSUER["sha256"]
        return True

    result = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(issuer=JOB_ISSUER),
        authority=mutating_authority,
    )
    entry = result["entries"][0]
    assert entry["admitted"] is False
    assert entry["origin_status"] == "rejected"
    assert "issuer_untrusted" in entry["reasons"]
    assert job_receipt["issuer_ref"] == original_issuer

    # Mutating resolution_authority must not corrupt caller's resolution object.
    projection_ok, receipt_ok, report_ok, job_receipt_ok = setup()
    caller_resolution = resolution_for(projection_ok["checks"][0])
    original_resolution = copy.deepcopy(caller_resolution)

    def mutating_resolution_authority(ctx):
        ctx["resolution"]["rule_ref"]["digest"] = "0" * 64
        return True

    ok = admit_evidence(
        projection_ok,
        receipt_ok,
        reports=[report_ok],
        job_receipts=[job_receipt_ok],
        policy=policy_for(),
        resolutions=[caller_resolution],
        resolution_authority=mutating_resolution_authority,
    )
    assert ok["status"] == "admitted"
    assert caller_resolution == original_resolution


def test_ip08_r2_sc07_sc15_shared_tree_strict_and_posix_backslash_preserved():
    # 1. Ambiguous non-sha256 materialization_ref, weak identity_only binding, two
    #    non-byte_tree content_digest scopes without per-path bindings, or mismatched
    #    actual_execution_source without per-path bindings MUST fail closed.
    mat_sha = "sha256:" + "e" * 64
    weak_mat_prereq = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="1" * 64,
        verified_scope=["docs/shared.md", "docs/only.md"],
        scope_kind="full_input_closure",
        binding_status="byte_tree",
        materialization_ref="tree-v1-ambiguous",
    )
    weak_mat_dep = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="1" * 64,
        verified_scope=["docs/shared.md", "src/app.py"],
        scope_kind="full_input_closure",
        binding_status="byte_tree",
        materialization_ref="tree-v1-ambiguous",
    )
    identity_only_prereq = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        verified_scope=["docs/shared.md", "docs/only.md"],
        scope_kind="check_input_closure",
        binding_status="identity_only",
        materialization_ref=mat_sha,
    )
    non_byte_tree_prereq = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="1" * 64,
        verified_scope=["docs/shared.md", "docs/only.md"],
        scope_kind="check_input_closure",
        binding_status="content_digest",
        materialization_ref=mat_sha,
    )
    non_byte_tree_dep = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="2" * 64,
        verified_scope=["docs/shared.md", "src/app.py"],
        scope_kind="check_input_closure",
        binding_status="content_digest",
        materialization_ref=mat_sha,
    )
    byte_tree_dep = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest="2" * 64,
        verified_scope=["docs/shared.md", "src/app.py"],
        scope_kind="full_input_closure",
        binding_status="byte_tree",
        materialization_ref=mat_sha,
    )
    diff_actual_prereq = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="dagger_directory",
        head_commit="2" * 40,
        content_digest="1" * 64,
        verified_scope=["docs/shared.md", "docs/only.md"],
        scope_kind="check_input_closure",
        binding_status="content_digest",
        materialization_ref=mat_sha,
    )
    for bad_prereq, bad_dep in (
        (weak_mat_prereq, weak_mat_dep),
        (identity_only_prereq, byte_tree_dep),
        (non_byte_tree_prereq, non_byte_tree_dep),
        (diff_actual_prereq, byte_tree_dep),
    ):
        _r, bad_entry, _, _ = _prereq_multi_receipt_fixture(
            prereq_source=bad_prereq,
            dep_source=bad_dep,
            receipt_specs=[{"job_ref": "job-prereq"}],
        )
        assert bad_entry["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in bad_entry["reasons"]

    # 2. Shared immutable sha256 byte_tree materialization with matching execution source passes.
    res_ok, ok_entry, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=non_byte_tree_prereq,
        dep_source=byte_tree_dep,
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert ok_entry["admitted"] is True
    assert res_ok["remaining_work"] == []

    # 3. POSIX literal backslash paths remain distinct from forward-slash paths.
    bs_paths = {"docs\\literal.md": "1" * 64, "docs/shared.md": "2" * 64}
    bs_digest = reconciliation._digest(bs_paths).removeprefix("sha256:")
    bs_source = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest=bs_digest,
        verified_scope=sorted(bs_paths),
        scope_kind="check_input_closure",
    )
    bs_binding = {
        "algorithm": "sha256-paths",
        "digest": bs_digest,
        "paths": dict(sorted(bs_paths.items())),
    }
    slash_paths = {"docs/literal.md": "9" * 64, "docs/shared.md": "2" * 64}
    slash_digest = reconciliation._digest(slash_paths).removeprefix("sha256:")
    slash_source = check_contract.source_ref(
        "worktree",
        declared_target_tree="3" * 40,
        actual_execution_source="worktree",
        head_commit="2" * 40,
        content_digest=slash_digest,
        verified_scope=sorted(slash_paths),
        scope_kind="check_input_closure",
    )
    slash_binding = {
        "algorithm": "sha256-paths",
        "digest": slash_digest,
        "paths": dict(sorted(slash_paths.items())),
    }
    res_bs, bs_entry, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=bs_source,
        dep_source=slash_source,
        prereq_binding=bs_binding,
        dep_binding=slash_binding,
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    # Only docs/shared.md overlaps (matching bytes); docs\literal.md != docs/literal.md.
    assert bs_entry["admitted"] is True
    assert res_bs["remaining_work"] == []


def test_r2_source_proof_equal_scope_without_digest_rejects_weak_and_mismatched():
    # Equal verified_input_scope with byte_tree + full_input_closure and NO content_digest:
    # 1) Same ambiguous non-sha256 materialization_ref must fail closed.
    # 2) Differing actual_execution_source + differing materialization_ref must fail closed.
    # 3) Same actual_execution_source + same valid sha256 materialization_ref passes.
    mat_a = "sha256:" + "a" * 64
    mat_b = "sha256:" + "b" * 64
    same_scope = ["docs/shared.md", "docs/only.md"]

    def bt_no_digest(*, actual="worktree", mat=mat_a):
        return check_contract.source_ref(
            "worktree",
            declared_target_tree="3" * 40,
            actual_execution_source=actual,
            head_commit="2" * 40,
            verified_scope=same_scope,
            scope_kind="full_input_closure",
            binding_status="byte_tree",
            materialization_ref=mat,
        )

    weak_a = bt_no_digest(actual="worktree", mat="tree-v1-ambiguous")
    weak_b = bt_no_digest(actual="worktree", mat="tree-v1-ambiguous")
    diff_src_a = bt_no_digest(actual="worktree", mat=mat_a)
    diff_src_b = bt_no_digest(actual="dagger_directory", mat=mat_b)
    strong_a = bt_no_digest(actual="worktree", mat=mat_a)
    strong_b = bt_no_digest(actual="worktree", mat=mat_a)

    for bad_prereq, bad_dep in ((weak_a, weak_b), (diff_src_a, diff_src_b)):
        _r, bad_entry, _, _ = _prereq_multi_receipt_fixture(
            prereq_source=bad_prereq,
            dep_source=bad_dep,
            receipt_specs=[{"job_ref": "job-prereq"}],
        )
        assert bad_entry["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in bad_entry["reasons"]

    res_ok, ok_entry, _, _ = _prereq_multi_receipt_fixture(
        prereq_source=strong_a,
        dep_source=strong_b,
        receipt_specs=[{"job_ref": "job-prereq"}],
    )
    assert ok_entry["admitted"] is True
    assert res_ok["remaining_work"] == []


def test_r2_production_identity_rejects_cross_run_attempt_and_half_identity():
    entry = make_entry("tach", source=STRONG_SOURCE)
    projection = make_projection(entry, source=STRONG_SOURCE)
    res_native = native(source=STRONG_SOURCE)
    report = report_for(res_native)
    report_ref = report_ref_for(report)
    job_receipt = job_receipt_for(report_ref)
    same_res = {
        **resolution_for(entry),
        "producer_execution_identity": {"run_ref": RUN_REF, "attempt_ref": ATTEMPT_REF},
    }
    receipt = reconciliation.reconcile_expected_results(
        projection,
        routing=[routing_for(entry)],
        resolutions=[same_res],
        observations=[observation_for(report, report_ref, job_receipt)],
    )
    assert receipt["entries"][0]["binding_status"] == "matched"

    # Same Run + Attempt -> admitted.
    ok = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(),
        resolutions=[same_res],
    )
    assert ok["status"] == "admitted"
    assert ok["entries"][0]["admitted"] is True
    assert ok["entries"][0]["reasons"] == []

    # Cross-Attempt or Cross-Run independent Resolution -> refused by T1.
    for bad_ident, expected_reason in (
        (
            {"run_ref": RUN_REF, "attempt_ref": "attempt/2"},
            "producer_handoff_attempt_mismatch",
        ),
        (
            {"run_ref": "run/other", "attempt_ref": ATTEMPT_REF},
            "producer_handoff_attempt_mismatch",
        ),
        (
            {"run_ref": RUN_REF},
            "producer_handoff_attempt_unverified",
        ),
        (
            {"attempt_ref": ATTEMPT_REF},
            "producer_handoff_attempt_unverified",
        ),
    ):
        swapped = {
            **resolution_for(entry),
            "producer_execution_identity": bad_ident,
        }
        denied = admit_evidence(
            projection,
            receipt,
            reports=[report],
            job_receipts=[job_receipt],
            policy=policy_for(),
            resolutions=[swapped],
        )
        ent = denied["entries"][0]
        assert ent["admitted"] is False
        assert expected_reason in ent["reasons"]
        assert denied["remaining_work"]
        cov = next(iter(denied["accepted_coverage_by_instance"].values()))
        assert cov["admitted"] is False


def test_r1_r2_parallel_sources_order_independent_and_conflict_detected():
    denied_issuer = {"name": "denied-issuer", "version": "1", "sha256": "1" * 64}
    second_trusted = {"name": "second-trusted", "version": "1", "sha256": "2" * 64}
    entry = make_entry("tach", source=STRONG_SOURCE)
    projection = make_projection(entry, source=STRONG_SOURCE)
    res_native = native(source=STRONG_SOURCE)
    report = report_for(res_native)
    report_ref = report_ref_for(report)
    jr_denied = {
        **job_receipt_for(report_ref, issuer=denied_issuer),
        "job_ref": "job-denied",
    }
    jr_ok = {
        **job_receipt_for(report_ref, issuer=JOB_ISSUER),
        "job_ref": "job-ok",
    }
    jr_second = {
        **job_receipt_for(report_ref, issuer=second_trusted),
        "job_ref": "job-second",
    }

    def inst(job_ref):
        return {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": "eligible",
            "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
        }

    def obs(job_ref, jr):
        return {
            **observation_for(report, report_ref, jr),
            "job_ref": job_ref,
        }

    # 1. Parallel sources [job-denied, job-ok] vs [job-ok, job-denied]:
    #    R1 selected/observed/alternate witnesses are invariant to order, and
    #    T1 verifies BOTH jobs and admits job-ok in both orders.
    selected_snapshots = []
    for order_jobs, order_obs in (
        (
            ["job-denied", "job-ok"],
            [obs("job-denied", jr_denied), obs("job-ok", jr_ok)],
        ),
        (
            ["job-ok", "job-denied"],
            [obs("job-ok", jr_ok), obs("job-denied", jr_denied)],
        ),
    ):
        receipt = reconciliation.reconcile_expected_results(
            projection,
            routing=[
                {
                    "expected_check_ref": entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": order_jobs,
                    "job_instances": [inst(j) for j in order_jobs],
                }
            ],
            resolutions=[resolution_for(entry)],
            observations=order_obs,
        )
        reconciliation.validate_receipt(receipt)
        rec_entry = receipt["entries"][0]
        selected_snapshots.append(
            (
                rec_entry["selected_results"],
                rec_entry["observed_results"],
                rec_entry.get("alternate_observations"),
            )
        )
        checked_jobs = []

        def tracking_authority(ctx, _checked=checked_jobs):
            _checked.append(ctx["job_ref"])
            return ctx["issuer_ref"] == JOB_ISSUER

        admitted = admit_evidence(
            projection,
            receipt,
            reports=[report],
            job_receipts=[jr_denied, jr_ok],
            policy=policy_for(),
            authority=tracking_authority,
            resolutions=[resolution_for(entry)],
        )
        assert sorted(checked_jobs) == ["job-denied", "job-ok"]
        assert admitted["status"] == "admitted"
        assert admitted["entries"][0]["admitted"] is True
        assert admitted["entries"][0]["reasons"] == []
    assert selected_snapshots[0] == selected_snapshots[1]

    # 2. Genuine conflict: two DIFFERENT trusted issuers both passing authority -> rejected.
    conflict_policy = policy_for()
    conflict_policy["trusted_issuers"].append(copy.deepcopy(second_trusted))
    for order_jobs in (["job-ok", "job-second"], ["job-second", "job-ok"]):
        receipt = reconciliation.reconcile_expected_results(
            projection,
            routing=[
                {
                    "expected_check_ref": entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": order_jobs,
                    "job_instances": [inst(j) for j in order_jobs],
                }
            ],
            resolutions=[resolution_for(entry)],
            observations=[obs("job-ok", jr_ok), obs("job-second", jr_second)],
        )
        conflict_res = admit_evidence(
            projection,
            receipt,
            reports=[report],
            job_receipts=[jr_ok, jr_second],
            policy=conflict_policy,
            authority=lambda ctx: ctx["issuer_ref"] in (JOB_ISSUER, second_trusted),
            resolutions=[resolution_for(entry)],
        )
        ent = conflict_res["entries"][0]
        assert ent["admitted"] is False
        assert ent["origin_status"] == "rejected"
        assert "selected_witness_conflict" in ent["reasons"]


def test_r2_rejection_identity_and_b6_index_reuse(monkeypatch):
    from engineering_ci.evidence import report as evidence_report

    # R2 _prerequisite_occurrence_rejected fails closed for empty/bool/nonexistent job.
    fake_fact = {"job_ref": "job-good", "run_ref": RUN_REF, "attempt_ref": ATTEMPT_REF}
    valid_attempts = frozenset({("job-good", RUN_REF, ATTEMPT_REF)})
    for bad_rec in (
        {"job_ref": "", "run_ref": RUN_REF, "attempt_ref": ATTEMPT_REF},
        {"job_ref": True, "run_ref": True, "attempt_ref": True},
        {"job_ref": "no-such-job", "run_ref": RUN_REF, "attempt_ref": ATTEMPT_REF},
    ):
        rej_map = {
            "sha256:" + "1" * 64: [
                {
                    **bad_rec,
                    "reason": "report_check_unauthorized",
                    "valid_observed_attempts": valid_attempts,
                }
            ]
        }
        assert (
            admission._prerequisite_occurrence_rejected(
                "sha256:" + "1" * 64, fake_fact, None, rej_map
            )
            is True
        )

    # B6-index-reuse in admit_evidence: each distinct report indexed once.
    calls = 0
    original_index = evidence_report.index_report_members

    def counting_index(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_index(*args, **kwargs)

    monkeypatch.setattr(evidence_report, "index_report_members", counting_index)
    res, entry_res, _, _ = _prereq_multi_receipt_fixture(
        receipt_specs=[
            {"job_ref": "job-prereq-a"},
            {"job_ref": "job-prereq-b"},
            {"job_ref": "job-prereq-c"},
        ]
    )
    assert entry_res["admitted"] is True
    assert res["remaining_work"] == []
    # 1 call inside fixture reconcile_expected_results (dep report) + 2 calls inside
    # admit_evidence (dep report + prereq report) regardless of 3 prerequisite receipts.
    assert calls == 3


def test_r2_duplicate_qualification_blocks_excluded_and_unreferenced_materials():
    denied_issuer = {"name": "denied-issuer", "version": "1", "sha256": "1" * 64}
    entry = make_entry("tach", source=STRONG_SOURCE)
    projection = make_projection(entry, source=STRONG_SOURCE)
    res_native = native(source=STRONG_SOURCE)
    report = report_for(res_native)
    report_ref = report_ref_for(report)
    alt_report = {
        **copy.deepcopy(report),
        "checks": [
            {
                **copy.deepcopy(report["checks"][0]),
                "name": "tach-alt-report",
            }
        ],
    }
    alt_report_ref = report_ref_for(alt_report)

    def make_jr(job_ref, *, issuer, ref=report_ref, attempt_ref=ATTEMPT_REF, **extra):
        doc = {
            **job_receipt_for(ref, issuer=issuer),
            "job_ref": job_ref,
            "attempt_ref": attempt_ref,
        }
        doc.update(extra)
        return doc

    def make_inst(job_ref, *, attempt_ref=ATTEMPT_REF, **extra):
        doc = {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": attempt_ref,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": "eligible",
            "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
        }
        doc.update(extra)
        return doc

    # Control 1: B excluded by R1 routing/attribution (runner, report, invocation, scope,
    # expected_set) MUST NOT be resurrected by T1 via receipt["duplicate"].
    exclusion_cases = (
        ("runner", {"runner_ref": "execution:dagger"}, {}),
        ("report", {"report_ref": copy.deepcopy(alt_report_ref)}, {}),
        (
            "invocation",
            {"invocation_ref": "inv/expected"},
            {"invocation_ref": "inv/other"},
        ),
        ("scope", {}, {"scope_id": "sha256:" + "0" * 64}),
        ("expected_set", {}, {"expected_set_ref": "sha256:" + "0" * 64}),
    )
    for _label, inst_b_extra, jr_b_extra in exclusion_cases:
        jr_a = make_jr("job-a", issuer=denied_issuer)
        jr_b = make_jr("job-b", issuer=JOB_ISSUER, **jr_b_extra)
        inst_a = make_inst("job-a")
        inst_b = make_inst("job-b", **inst_b_extra)
        obs_a = {**observation_for(report, report_ref, jr_a), "job_ref": "job-a"}
        obs_b = {**observation_for(report, report_ref, jr_b), "job_ref": "job-b"}
        for order_jobs, order_insts, order_obs in (
            (["job-a", "job-b"], [inst_a, inst_b], [obs_a, obs_b]),
            (["job-b", "job-a"], [inst_b, inst_a], [obs_b, obs_a]),
        ):
            receipt = reconciliation.reconcile_expected_results(
                projection,
                routing=[
                    {
                        "expected_check_ref": entry["expected_check_ref"],
                        "mapping_status": "routed",
                        "job_refs": order_jobs,
                        "job_instances": order_insts,
                    }
                ],
                resolutions=[resolution_for(entry)],
                observations=order_obs,
            )
            reconciliation.validate_receipt(receipt)
            assert "alternate_observations" not in receipt["entries"][0]
            checked = []
            admitted = admit_evidence(
                projection,
                receipt,
                reports=[report],
                job_receipts=[jr_a, jr_b],
                policy=policy_for(),
                authority=lambda ctx, _c=checked: (
                    _c.append(ctx["job_ref"]) or ctx["issuer_ref"] == JOB_ISSUER
                ),
                resolutions=[resolution_for(entry)],
            )
            assert checked == ["job-a"]
            assert admitted["entries"][0]["admitted"] is False
            assert len(admitted["remaining_work"]) == 1

    # Control 1b: Both trusted, only A matches producer Attempt 1, B rejected by R1 ->
    # T1 must NOT resurrect B and cause false selected_witness_conflict.
    jr_a1 = make_jr("job-a", issuer=JOB_ISSUER, attempt_ref="attempt/1")
    jr_b2 = make_jr("job-b", issuer=JOB_ISSUER, attempt_ref="attempt/2")
    inst_a1 = make_inst("job-a", attempt_ref="attempt/1")
    inst_b2 = make_inst("job-b", attempt_ref="attempt/2")
    obs_a1 = {
        **observation_for(report, report_ref, jr_a1),
        "job_ref": "job-a",
        "attempt_ref": "attempt/1",
    }
    obs_b2 = {
        **observation_for(report, report_ref, jr_b2),
        "job_ref": "job-b",
        "attempt_ref": "attempt/2",
    }
    prod_res = {
        **resolution_for(entry),
        "producer_execution_identity": {"run_ref": RUN_REF, "attempt_ref": "attempt/1"},
    }
    for order_jobs, order_insts, order_obs in (
        (["job-a", "job-b"], [inst_a1, inst_b2], [obs_a1, obs_b2]),
        (["job-b", "job-a"], [inst_b2, inst_a1], [obs_b2, obs_a1]),
    ):
        rec_prod = reconciliation.reconcile_expected_results(
            projection,
            routing=[
                {
                    "expected_check_ref": entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": order_jobs,
                    "job_instances": order_insts,
                }
            ],
            resolutions=[prod_res],
            observations=order_obs,
        )
        reconciliation.validate_receipt(rec_prod)
        t1_prod = admit_evidence(
            projection,
            rec_prod,
            reports=[report],
            job_receipts=[jr_a1, jr_b2],
            policy=policy_for(),
            resolutions=[prod_res],
        )
        assert t1_prod["entries"][0]["admitted"] is True
        assert t1_prod["remaining_work"] == []

    # Control 2: Adding unreferenced trusted job_receipt (same or different report) to
    # caller's raw materials bag MUST NOT bypass Receipt-bound untrusted job_receipts.
    jr_a_denied = make_jr("job-a", issuer=denied_issuer)
    jr_b_denied = make_jr("job-b", issuer=denied_issuer)
    inst_a_bound = make_inst("job-a", report_ref=copy.deepcopy(report_ref))
    inst_b_bound = make_inst("job-b", report_ref=copy.deepcopy(report_ref))
    rec_denied = reconciliation.reconcile_expected_results(
        projection,
        routing=[
            {
                "expected_check_ref": entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-a", "job-b"],
                "job_instances": [inst_a_bound, inst_b_bound],
            }
        ],
        resolutions=[resolution_for(entry)],
        observations=[
            {**observation_for(report, report_ref, jr_a_denied), "job_ref": "job-a"},
            {**observation_for(report, report_ref, jr_b_denied), "job_ref": "job-b"},
        ],
    )
    reconciliation.validate_receipt(rec_denied)
    extra_trusted_same = make_jr("job-b", issuer=JOB_ISSUER, ref=report_ref)
    extra_trusted_diff = make_jr("job-b", issuer=JOB_ISSUER, ref=alt_report_ref)
    for raw_reports, raw_jrs in (
        ([report], [jr_a_denied, jr_b_denied, extra_trusted_same]),
        ([report, alt_report], [jr_a_denied, jr_b_denied, extra_trusted_diff]),
        ([alt_report, report], [extra_trusted_diff, jr_b_denied, jr_a_denied]),
    ):
        calls = []
        denied = admit_evidence(
            projection,
            rec_denied,
            reports=raw_reports,
            job_receipts=raw_jrs,
            policy=policy_for(),
            authority=lambda ctx, _c=calls: (
                _c.append(ctx["job_receipt_ref"]) or ctx["issuer_ref"] == JOB_ISSUER
            ),
            resolutions=[resolution_for(entry)],
        )
        assert len(calls) == 2
        assert denied["entries"][0]["admitted"] is False
        assert len(denied["remaining_work"]) == 1


def test_r2_input_shape_isolation_and_zero_raw_parent_lookups(monkeypatch):
    from engineering_ci.evidence import report as evidence_report

    # Unrelated malformed extra reports (non-list checks) never raise TypeError.
    projection, receipt, report, job_receipt = setup()
    for bad_extra in (
        {"checks": 123},
        {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": 123,
        },
    ):
        admitted = admit_evidence(
            projection,
            receipt,
            reports=[report, bad_extra],
            job_receipts=[job_receipt],
            policy=policy_for(),
        )
        assert admitted["status"] == "admitted"
        assert admitted["entries"][0]["admitted"] is True

    # B6-index-reuse: 3 prerequisite receipts invoke zero raw _parent_check scans.
    index_calls = 0
    parent_calls = 0
    orig_index = evidence_report.index_report_members
    orig_parent = admission._parent_check

    def count_index(*args, **kwargs):
        nonlocal index_calls
        index_calls += 1
        return orig_index(*args, **kwargs)

    def count_parent(*args, **kwargs):
        nonlocal parent_calls
        parent_calls += 1
        return orig_parent(*args, **kwargs)

    monkeypatch.setattr(evidence_report, "index_report_members", count_index)
    monkeypatch.setattr(admission, "_parent_check", count_parent)
    res, entry_res, _, _ = _prereq_multi_receipt_fixture(
        receipt_specs=[
            {"job_ref": "job-prereq-a"},
            {"job_ref": "job-prereq-b"},
            {"job_ref": "job-prereq-c"},
        ]
    )
    assert entry_res["admitted"] is True
    assert res["remaining_work"] == []
    assert index_calls == 3
    assert parent_calls == 0


def test_r2_job_attribution_rejects_cross_scope_rebind_and_enforces_r1_fields():
    # Dual-scope A / B setup with distinct scope_id and expected_set_ref sharing
    # the exact same Native Result, Report, Event, and Job/Run/Attempt identity.
    res = native()
    report = report_for(res)
    report_ref = report_ref_for(report)

    sel_rule_b = {
        "name": "engineering-ci.selection-b",
        "version": "1",
        "sha256": "9" * 64,
    }
    entry_a = make_entry()
    entry_b = make_entry(selection_rule_ref=sel_rule_b)
    proj_a = make_projection(entry_a)
    proj_b = make_projection(entry_b)
    proj_b["selection_rule_ref"] = copy.deepcopy(sel_rule_b)
    proj_b["scope_id"] = expected_checks.scope_identity(
        None, None, None, EVENT, WEAK_SOURCE, sel_rule_b
    )
    assert proj_a["scope_id"] != proj_b["scope_id"]
    assert proj_a["expected_set_ref"] != proj_b["expected_set_ref"]

    def make_scoped_jr(proj, *, job_ref="job-1", **overrides):
        doc = {
            **job_receipt_for(report_ref),
            "job_ref": job_ref,
            "event_ref": copy.deepcopy(proj["event_ref"]),
            "scope_id": proj["scope_id"],
            "expected_set_ref": proj["expected_set_ref"],
        }
        doc.update(overrides)
        return doc

    def rebind_receipt(receipt, new_job_receipt, *, entry_idx=0, target_job="job-1"):
        doc = copy.deepcopy(receipt)
        new_ref = reconciliation._digest(new_job_receipt)
        entry_doc = doc["entries"][entry_idx]
        for bucket in (
            "observed_results",
            "selected_results",
            "alternate_observations",
        ):
            for item in entry_doc.get(bucket) or ():
                if item.get("job_ref") == target_job:
                    item["job_receipt_ref"] = new_ref
        payload = {k: v for k, v in doc.items() if k != "receipt_ref"}
        doc["receipt_ref"] = reconciliation._digest(payload)
        return doc

    jr_a = make_scoped_jr(proj_a)
    jr_b = make_scoped_jr(proj_b)
    res_a = resolution_for(entry_a)
    res_b = resolution_for(entry_b)

    rec_a = reconciliation.reconcile_expected_results(
        proj_a,
        routing=[routing_for(entry_a)],
        resolutions=[res_a],
        observations=[observation_for(report, report_ref, jr_a)],
    )
    rec_b = reconciliation.reconcile_expected_results(
        proj_b,
        routing=[routing_for(entry_b)],
        resolutions=[res_b],
        observations=[observation_for(report, report_ref, jr_b)],
    )
    assert rec_a["entries"][0]["binding_status"] == "matched"
    assert rec_b["entries"][0]["binding_status"] == "matched"

    # Positive controls: A with raw A and B with raw B both admit.
    adm_a = admit_evidence(
        proj_a,
        rec_a,
        reports=[report],
        job_receipts=[jr_a],
        policy=policy_for(),
        resolutions=[res_a],
    )
    assert adm_a["status"] == "admitted"
    assert adm_a["remaining_work"] == []

    adm_b = admit_evidence(
        proj_b,
        rec_b,
        reports=[report],
        job_receipts=[jr_b],
        policy=policy_for(),
        resolutions=[res_b],
    )
    assert adm_b["status"] == "admitted"
    assert adm_b["remaining_work"] == []

    # Unrebound mismatch: A receipt referencing A, given raw B -> job_receipt_identity_mismatch.
    adm_a_orig_b = admit_evidence(
        proj_a,
        rec_a,
        reports=[report],
        job_receipts=[jr_b],
        policy=policy_for(),
        resolutions=[res_a],
    )
    assert adm_a_orig_b["status"] == "rejected"
    assert len(adm_a_orig_b["remaining_work"]) == 1
    assert "job_receipt_identity_mismatch" in adm_a_orig_b["entries"][0]["reasons"]

    # Cross-scope rebind: A rebound to raw B (same report, scope B) -> rejected, remaining=1.
    rec_a_rebound = rebind_receipt(rec_a, jr_b)
    reconciliation.validate_receipt(rec_a_rebound)
    adm_a_rebound = admit_evidence(
        proj_a,
        rec_a_rebound,
        reports=[report],
        job_receipts=[jr_b],
        policy=policy_for(),
        resolutions=[res_a],
    )
    assert adm_a_rebound["status"] == "rejected"
    assert adm_a_rebound["entries"][0]["admitted"] is False
    assert len(adm_a_rebound["remaining_work"]) == 1
    assert "job_scope_mismatch" in adm_a_rebound["entries"][0]["reasons"]

    # Cross-scope rebind: B rebound to raw A -> rejected, remaining=1.
    rec_b_rebound = rebind_receipt(rec_b, jr_a)
    reconciliation.validate_receipt(rec_b_rebound)
    adm_b_rebound = admit_evidence(
        proj_b,
        rec_b_rebound,
        reports=[report],
        job_receipts=[jr_a],
        policy=policy_for(),
        resolutions=[res_b],
    )
    assert adm_b_rebound["status"] == "rejected"
    assert adm_b_rebound["entries"][0]["admitted"] is False
    assert len(adm_b_rebound["remaining_work"]) == 1
    assert "job_scope_mismatch" in adm_b_rebound["entries"][0]["reasons"]

    # Single-field raw binding checks with bound invocation_ref:
    bound_jr = make_scoped_jr(proj_a, invocation_ref="inv/curr")
    bound_routing = copy.deepcopy(routing_for(entry_a))
    bound_routing["job_instances"][0]["invocation_ref"] = "inv/curr"
    bound_rec = reconciliation.reconcile_expected_results(
        proj_a,
        routing=[bound_routing],
        resolutions=[res_a],
        observations=[observation_for(report, report_ref, bound_jr)],
        invocation_ref="inv/curr",
    )
    adm_bound_ok = admit_evidence(
        proj_a,
        bound_rec,
        reports=[report],
        job_receipts=[bound_jr],
        policy=policy_for(),
        resolutions=[res_a],
    )
    assert adm_bound_ok["status"] == "admitted"
    assert adm_bound_ok["remaining_work"] == []

    field_cases = (
        (
            "other_scope",
            {"scope_id": "sha256:" + "0" * 64},
            "job_scope_mismatch",
            "rejected",
        ),
        (
            "other_expected",
            {"expected_set_ref": "sha256:" + "0" * 64},
            "job_expected_set_mismatch",
            "rejected",
        ),
        (
            "other_event",
            {"event_ref": {"kind": "pull_request", "name": "other"}},
            "job_event_mismatch",
            "rejected",
        ),
        (
            "other_invocation",
            {"invocation_ref": "inv/other"},
            "job_invocation_mismatch",
            "rejected",
        ),
        (
            "missing_invocation",
            {"invocation_ref": None},
            "job_invocation_unproven",
            "unknown",
        ),
        ("missing_scope", {"scope_id": None}, "job_scope_unproven", "unknown"),
        ("missing_event", {"event_ref": None}, "job_event_unproven", "unknown"),
        (
            "missing_expected_set",
            {"expected_set_ref": None},
            "job_expected_set_unproven",
            "unknown",
        ),
    )
    for _label, overrides, expected_reason, expected_status in field_cases:
        bad_jr = {k: v for k, v in {**bound_jr, **overrides}.items() if v is not None}
        rebound = rebind_receipt(bound_rec, bad_jr)
        reconciliation.validate_receipt(rebound)
        adm = admit_evidence(
            proj_a,
            rebound,
            reports=[report],
            job_receipts=[bad_jr],
            policy=policy_for(),
            resolutions=[res_a],
        )
        assert adm["status"] == expected_status
        assert adm["entries"][0]["admitted"] is False
        assert len(adm["remaining_work"]) == 1
        assert expected_reason in adm["entries"][0]["reasons"]

    # Instance-level invocation_ref (without top-level expected_invocation_ref) +
    # raw job_receipt omitting invocation_ref -> not admitted, job_invocation_unproven.
    inst_only_rec = copy.deepcopy(rec_a)
    inst_only_rec["entries"][0]["job_instances"][0]["invocation_ref"] = "inv/inst"
    payload = {k: v for k, v in inst_only_rec.items() if k != "receipt_ref"}
    inst_only_rec["receipt_ref"] = reconciliation._digest(payload)
    reconciliation.validate_receipt(inst_only_rec)
    adm_inst_inv = admit_evidence(
        proj_a,
        inst_only_rec,
        reports=[report],
        job_receipts=[jr_a],
        policy=policy_for(),
        resolutions=[res_a],
    )
    assert adm_inst_inv["entries"][0]["admitted"] is False
    assert len(adm_inst_inv["remaining_work"]) == 1
    assert "job_invocation_unproven" in adm_inst_inv["entries"][0]["reasons"]

    # Multi-source (primary + alternate_observations): attribution is verified per
    # observation BEFORE merge/conflict adjudication in both job orderings.
    jr_job1 = make_scoped_jr(proj_a, job_ref="job-1")
    jr_job2_ok = make_scoped_jr(proj_a, job_ref="job-2")
    jr_job2_bad = make_scoped_jr(proj_b, job_ref="job-2")
    inst_1 = copy.deepcopy(routing_for(entry_a)["job_instances"][0])
    inst_2 = {**copy.deepcopy(inst_1), "job_ref": "job-2"}
    for job_order, inst_order, obs_order in (
        (
            ["job-1", "job-2"],
            [inst_1, inst_2],
            [
                observation_for(report, report_ref, jr_job1),
                {**observation_for(report, report_ref, jr_job2_ok), "job_ref": "job-2"},
            ],
        ),
        (
            ["job-2", "job-1"],
            [inst_2, inst_1],
            [
                {**observation_for(report, report_ref, jr_job2_ok), "job_ref": "job-2"},
                observation_for(report, report_ref, jr_job1),
            ],
        ),
    ):
        dual_rec = reconciliation.reconcile_expected_results(
            proj_a,
            routing=[
                {
                    "expected_check_ref": entry_a["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": job_order,
                    "job_instances": inst_order,
                }
            ],
            resolutions=[res_a],
            observations=obs_order,
        )
        # Rebind job-2's compact reference to Scope B raw receipt while job-1 stays Scope A:
        rebound_one = rebind_receipt(dual_rec, jr_job2_bad, target_job="job-2")
        reconciliation.validate_receipt(rebound_one)
        adm_one = admit_evidence(
            proj_a,
            rebound_one,
            reports=[report],
            job_receipts=[jr_job1, jr_job2_bad],
            policy=policy_for(),
            resolutions=[res_a],
        )
        assert adm_one["status"] == "admitted"
        assert adm_one["entries"][0]["admitted"] is True
        assert adm_one["remaining_work"] == []

        # Rebind BOTH job-1 and job-2 to Scope B -> rejected, remaining=1.
        jr_job1_bad = make_scoped_jr(proj_b, job_ref="job-1")
        rebound_both = rebind_receipt(rebound_one, jr_job1_bad, target_job="job-1")
        reconciliation.validate_receipt(rebound_both)
        adm_both = admit_evidence(
            proj_a,
            rebound_both,
            reports=[report],
            job_receipts=[jr_job1_bad, jr_job2_bad],
            policy=policy_for(),
            resolutions=[res_a],
        )
        assert adm_both["status"] == "rejected"
        assert adm_both["entries"][0]["admitted"] is False
        assert len(adm_both["remaining_work"]) == 1
        assert "job_scope_mismatch" in adm_both["entries"][0]["reasons"]

    # Positive control: legitimate receipt without extra invocation_ref constraint admits.
    plain_proj, plain_rec, plain_report, plain_jr = setup()
    adm_plain = admit_evidence(
        plain_proj,
        plain_rec,
        reports=[plain_report],
        job_receipts=[plain_jr],
        policy=policy_for(),
    )
    assert adm_plain["status"] == "admitted"
    assert adm_plain["remaining_work"] == []


def test_r2_input_shape_enum_types_and_referenced_vs_extra_bad_report_status():
    projection, receipt, report, job_receipt = setup()

    def rehash_rec(doc):
        payload = {k: v for k, v in doc.items() if k != "receipt_ref"}
        doc["receipt_ref"] = reconciliation._digest(payload)
        return doc

    # 1. Unhashable attempt_eligibility in receipt -> AdmissionError, never TypeError.
    for bad_elig in (["eligible"], {"bad": 1}):
        bad_rec = copy.deepcopy(receipt)
        bad_rec["entries"][0]["job_instances"][0]["attempt_eligibility"] = bad_elig
        with pytest.raises(admission.AdmissionError, match="admission_receipt_invalid"):
            admit_evidence(
                projection,
                rehash_rec(bad_rec),
                reports=[report],
                job_receipts=[job_receipt],
                policy=policy_for(),
            )

    # 2. Unrelated extra report with dict/list checks[].status -> cleanly isolated,
    #    valid referenced report still admits (never TypeError).
    for bad_status in ({"bad": 1}, ["passed"]):
        extra_bad_report = {
            "kind": reconciliation.EXECUTION_REPORT_KIND,
            "schema_version": 1,
            "checks": [{"name": "unrelated", "status": bad_status}],
        }
        adm_iso = admit_evidence(
            projection,
            receipt,
            reports=[report, extra_bad_report],
            job_receipts=[job_receipt],
            policy=policy_for(),
        )
        assert adm_iso["status"] == "admitted"
        assert adm_iso["entries"][0]["admitted"] is True
        assert adm_iso["remaining_work"] == []

    # 3. Referenced report with dict checks[].status -> cleanly rejected as
    #    observation_report_invalid (never TypeError).
    bad_ref_report = copy.deepcopy(report)
    bad_ref_report["checks"][0]["status"] = {"bad": 1}
    bad_ref_report_ref = report_ref_for(bad_ref_report)
    bad_ref_jr = job_receipt_for(bad_ref_report_ref)
    bad_ref_rec = copy.deepcopy(receipt)
    for bucket in ("observed_results", "selected_results"):
        bad_ref_rec["entries"][0][bucket][0]["report_ref"] = copy.deepcopy(
            bad_ref_report_ref
        )
        bad_ref_rec["entries"][0][bucket][0]["job_receipt_ref"] = (
            reconciliation._digest(bad_ref_jr)
        )
    adm_ref_bad = admit_evidence(
        projection,
        rehash_rec(bad_ref_rec),
        reports=[bad_ref_report],
        job_receipts=[bad_ref_jr],
        policy=policy_for(),
    )
    assert adm_ref_bad["status"] == "rejected"
    assert adm_ref_bad["entries"][0]["admitted"] is False
    assert len(adm_ref_bad["remaining_work"]) == 1
    assert "observation_report_invalid" in adm_ref_bad["entries"][0]["reasons"]

    # 4. Whole-group routing tamperings (wrong_first, wrong_last, two_eligible,
    #    unknown_sibling, missing_qualification_ref, other_job) rejected by T1.
    base_inst = copy.deepcopy(receipt["entries"][0]["job_instances"][0])
    wrong_runner = {**copy.deepcopy(base_inst), "runner_ref": "execution:dagger"}
    tampered_variants = (
        [wrong_runner, copy.deepcopy(base_inst)],
        [copy.deepcopy(base_inst), wrong_runner],
        [
            copy.deepcopy(base_inst),
            {**copy.deepcopy(base_inst), "attempt_ref": "attempt/2", "observed": False},
        ],
        [
            copy.deepcopy(base_inst),
            {
                "job_ref": "job-1",
                "run_ref": RUN_REF,
                "attempt_ref": "attempt/2",
                "runner_ref": RUNNER_REF,
                "report_ref": None,
                "attempt_eligibility": "unknown",
                "qualification_ref": None,
                "observed": False,
            },
        ],
        [{**copy.deepcopy(base_inst), "qualification_ref": None}],
        [
            copy.deepcopy(base_inst),
            {
                **copy.deepcopy(base_inst),
                "job_ref": "job-unexpected",
                "observed": False,
            },
        ],
    )
    for variant in tampered_variants:
        tampered = copy.deepcopy(receipt)
        tampered["entries"][0]["job_instances"] = variant
        with pytest.raises(admission.AdmissionError, match="admission_receipt_invalid"):
            admit_evidence(
                projection,
                rehash_rec(tampered),
                reports=[report],
                job_receipts=[job_receipt],
                policy=policy_for(),
            )


def test_r2_prerequisite_attribution_and_rejected_observations_consistent_with_direct():
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    vulture_res = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="vulture-r4",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_VULTURE),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    prereq_input = [{"kind": "check_result", "result_id": vulture_res["result_id"]}]
    tach_res = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="tach-r4",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    vulture_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
    tach_entry = make_entry(
        "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=prereq_input
    )
    proj_dual = make_projection([vulture_entry, tach_entry], source=STRONG_SOURCE)

    dual_policy = policy_for()
    dual_policy["approved_implementations"].append(
        {
            "check_id": vulture_def.check_id,
            "definition_version": vulture_def.definition_version,
            **copy.deepcopy(IMPLEMENTATION),
        }
    )

    def make_vulture_res_obj(entry):
        return {
            **resolution_for(entry),
            "rule_ref": copy.deepcopy(RULE_VULTURE),
        }

    def make_jr(rep_ref, proj, *, job_ref, invocation_ref="inv/curr", **overrides):
        doc = {
            **job_receipt_for(rep_ref),
            "job_ref": job_ref,
            "invocation_ref": invocation_ref,
            "event_ref": copy.deepcopy(proj["event_ref"]),
            "scope_id": proj["scope_id"],
            "expected_set_ref": proj["expected_set_ref"],
        }
        for key, val in overrides.items():
            if val is None:
                doc.pop(key, None)
            else:
                doc[key] = val
        return doc

    def make_inst(job_ref, *, invocation_ref="inv/curr", **extra):
        doc = {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": "eligible",
            "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
            "invocation_ref": invocation_ref,
        }
        doc.update(extra)
        return doc

    other_report_ref = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "sha256": "e" * 64,
    }

    # 1. Dual-entry Vulture -> Tach using unmodified R1-produced Receipts under bound invocation.
    def sibling_materials(
        *,
        vulture_report_inv=None,
        vulture_jr_overrides=None,
        vulture_inst_overrides=None,
        reversed_order=False,
        invocation_ref="inv/curr",
    ):
        v_report = report_for(vulture_res)
        if vulture_report_inv is not None:
            v_report["invocation_ref"] = vulture_report_inv
        v_ref = report_ref_for(v_report)
        t_report = report_for(tach_res)
        t_ref = report_ref_for(t_report)
        v_jr = make_jr(
            v_ref, proj_dual, job_ref="job-vulture", **(vulture_jr_overrides or {})
        )
        t_jr = make_jr(
            t_ref, proj_dual, job_ref="job-tach", invocation_ref=invocation_ref
        )
        v_inst = make_inst("job-vulture", **(vulture_inst_overrides or {}))
        t_inst = make_inst("job-tach", invocation_ref=invocation_ref)
        r_v = {
            "expected_check_ref": vulture_entry["expected_check_ref"],
            "mapping_status": "routed",
            "job_refs": ["job-vulture"],
            "job_instances": [v_inst],
        }
        r_t = {
            "expected_check_ref": tach_entry["expected_check_ref"],
            "mapping_status": "routed",
            "job_refs": ["job-tach"],
            "job_instances": [t_inst],
        }
        obs_v = {**observation_for(v_report, v_ref, v_jr), "job_ref": "job-vulture"}
        obs_t = {**observation_for(t_report, t_ref, t_jr), "job_ref": "job-tach"}
        res_v = make_vulture_res_obj(vulture_entry)
        res_t = resolution_for(tach_entry)
        routings = [r_t, r_v] if reversed_order else [r_v, r_t]
        obs_list = [obs_t, obs_v] if reversed_order else [obs_v, obs_t]
        reps = [t_report, v_report] if reversed_order else [v_report, t_report]
        jrs = [t_jr, v_jr] if reversed_order else [v_jr, t_jr]
        receipt = reconciliation.reconcile_expected_results(
            proj_dual,
            routing=routings,
            resolutions=[res_v, res_t],
            observations=obs_list,
            invocation_ref=invocation_ref,
        )
        reconciliation.validate_receipt(receipt)
        return {
            "projection": proj_dual,
            "receipt": receipt,
            "reports": reps,
            "job_receipts": jrs,
            "policy": dual_policy,
            "resolutions": [res_v, res_t],
        }

    def run_sibling_case(**kwargs):
        adm = admit_evidence(**sibling_materials(**kwargs))
        by_name = {e["name"]: e for e in adm["entries"]}
        return adm, by_name["vulture"], by_name["tach"]

    for rev in (False, True):
        adm_ok, v_ok, t_ok = run_sibling_case(reversed_order=rev)
        assert adm_ok["status"] == "admitted"
        assert v_ok["admitted"] is True
        assert t_ok["admitted"] is True
        assert adm_ok["remaining_work"] == []

    failing_sibling_cases = (
        ("other_report_inv", {"vulture_report_inv": "inv/other"}),
        ("other_jr_inv", {"vulture_jr_overrides": {"invocation_ref": "inv/other"}}),
        ("omit_invocation_ref", {"vulture_jr_overrides": {"invocation_ref": None}}),
        ("omit_scope_id", {"vulture_jr_overrides": {"scope_id": None}}),
        ("omit_event_ref", {"vulture_jr_overrides": {"event_ref": None}}),
        ("omit_expected_set_ref", {"vulture_jr_overrides": {"expected_set_ref": None}}),
        ("route_report", {"vulture_inst_overrides": {"report_ref": other_report_ref}}),
        (
            "route_runner",
            {"vulture_inst_overrides": {"runner_ref": "execution:dagger"}},
        ),
    )
    for _label, kwargs in failing_sibling_cases:
        for rev in (False, True):
            adm_bad, v_bad, t_bad = run_sibling_case(reversed_order=rev, **kwargs)
            assert v_bad["admitted"] is False
            assert t_bad["admitted"] is False
            assert len(adm_bad["remaining_work"]) == 2

    # Keep R1's selection fixed while varying the raw material available at T1.
    for change in ("report", "invocation", "implicit_report", "issuer"):
        route = {"report_ref": report_ref_for(report_for(vulture_res))}
        case = sibling_materials(
            invocation_ref=None,
            vulture_inst_overrides=route if change == "report" else {},
        )
        original, dependent = case["job_receipts"]
        report, tach_report = case["reports"]
        other = dict(original)
        if change in ("report", "implicit_report"):
            replacement = copy.deepcopy(report)
            replacement["checks"][0]["name"] = "other-report"
            other["report_ref"] = report_ref_for(replacement)
            case["reports"] = [replacement, tach_report]
        elif change == "invocation":
            other["invocation_ref"] = "inv/other"
        else:
            other["issuer_ref"] = {**original["issuer_ref"], "name": "second"}
            issuers = [JOB_ISSUER, other["issuer_ref"]]
            case["policy"] = {**dual_policy, "trusted_issuers": issuers}
            case["authority"] = lambda ctx, allowed=issuers: (
                ctx["issuer_ref"] in allowed
            )
        case["job_receipts"] = [other, dependent]
        refused = admit_evidence(**case)
        assert len(refused["remaining_work"]) == 2
        assert not any(item["admitted"] for item in refused["entries"])

        if change in ("report", "implicit_report"):
            case["reports"].append(report)
        case["job_receipts"].append(original)
        original_ref = reconciliation._digest(original)

        def reject_original(ctx, ref=original_ref):
            return ctx["job_receipt_ref"] != ref

        for _ in range(2):
            assert admit_evidence(**case)["status"] == "admitted"
            denied = admit_evidence(**{**case, "authority": reject_original})
            assert len(denied["remaining_work"]) == 2
            case["reports"].reverse()
            case["job_receipts"].reverse()

    # 2. Occurrence-scoped positive control: independent valid sibling Job (job-v-good)
    #    satisfies Tach even when job-v-bad is rejected in rejected_observations.
    v_rep = report_for(vulture_res)
    v_rep_ref = report_ref_for(v_rep)
    t_rep = report_for(tach_res)
    t_rep_ref = report_ref_for(t_rep)
    jr_v_bad = make_jr(v_rep_ref, proj_dual, job_ref="job-v-bad")
    jr_v_good = make_jr(v_rep_ref, proj_dual, job_ref="job-v-good")
    jr_t = make_jr(t_rep_ref, proj_dual, job_ref="job-tach")
    inst_v_bad = make_inst("job-v-bad", runner_ref="execution:dagger")
    inst_v_good = make_inst("job-v-good")
    inst_t = make_inst("job-tach")
    obs_v_bad = {**observation_for(v_rep, v_rep_ref, jr_v_bad), "job_ref": "job-v-bad"}
    obs_v_good = {
        **observation_for(v_rep, v_rep_ref, jr_v_good),
        "job_ref": "job-v-good",
    }
    obs_t = {**observation_for(t_rep, t_rep_ref, jr_t), "job_ref": "job-tach"}
    for jobs_order, insts_order, obs_order in (
        (
            ["job-v-bad", "job-v-good"],
            [inst_v_bad, inst_v_good],
            [obs_v_bad, obs_v_good],
        ),
        (
            ["job-v-good", "job-v-bad"],
            [inst_v_good, inst_v_bad],
            [obs_v_good, obs_v_bad],
        ),
    ):
        rec_mixed = reconciliation.reconcile_expected_results(
            proj_dual,
            routing=[
                {
                    "expected_check_ref": vulture_entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": jobs_order,
                    "job_instances": insts_order,
                },
                {
                    "expected_check_ref": tach_entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": ["job-tach"],
                    "job_instances": [inst_t],
                },
            ],
            resolutions=[
                make_vulture_res_obj(vulture_entry),
                resolution_for(tach_entry),
            ],
            observations=[*obs_order, obs_t],
            invocation_ref="inv/curr",
        )
        reconciliation.validate_receipt(rec_mixed)
        adm_mixed = admit_evidence(
            proj_dual,
            rec_mixed,
            reports=[v_rep, t_rep],
            job_receipts=[jr_v_bad, jr_v_good, jr_t],
            policy=dual_policy,
            resolutions=[
                make_vulture_res_obj(vulture_entry),
                resolution_for(tach_entry),
            ],
        )
        by_name = {e["name"]: e for e in adm_mixed["entries"]}
        assert by_name["vulture"]["admitted"] is True
        assert by_name["tach"]["admitted"] is True
        assert adm_mixed["remaining_work"] == []

    # 3. External prerequisite (only Tach in Expected, Vulture provided externally):
    proj_dep_only = make_projection([tach_entry], source=STRONG_SOURCE)
    jr_t_only = make_jr(t_rep_ref, proj_dep_only, job_ref="job-tach")
    rec_dep_only = reconciliation.reconcile_expected_results(
        proj_dep_only,
        routing=[
            {
                "expected_check_ref": tach_entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-tach"],
                "job_instances": [make_inst("job-tach")],
            }
        ],
        resolutions=[resolution_for(tach_entry)],
        observations=[
            {**observation_for(t_rep, t_rep_ref, jr_t_only), "job_ref": "job-tach"}
        ],
        invocation_ref="inv/curr",
    )
    reconciliation.validate_receipt(rec_dep_only)

    # Good external prereq under bound invocation -> admitted, remaining=0.
    ext_v_good_jr = make_jr(v_rep_ref, proj_dep_only, job_ref="job-vulture")
    adm_ext_ok = admit_evidence(
        proj_dep_only,
        rec_dep_only,
        reports=[t_rep, v_rep],
        job_receipts=[jr_t_only, ext_v_good_jr],
        policy=dual_policy,
        resolutions=[resolution_for(tach_entry)],
    )
    assert adm_ext_ok["status"] == "admitted"
    assert adm_ext_ok["remaining_work"] == []

    # External prereq with wrong Report invocation_ref -> rejected, remaining=1.
    v_rep_other_inv = {**copy.deepcopy(v_rep), "invocation_ref": "inv/other"}
    v_rep_other_ref = report_ref_for(v_rep_other_inv)
    ext_v_other_inv_jr = make_jr(v_rep_other_ref, proj_dep_only, job_ref="job-vulture")
    for reps, jrs in (
        ([t_rep, v_rep_other_inv], [jr_t_only, ext_v_other_inv_jr]),
        ([v_rep_other_inv, t_rep], [ext_v_other_inv_jr, jr_t_only]),
    ):
        adm_ext_inv = admit_evidence(
            proj_dep_only,
            rec_dep_only,
            reports=reps,
            job_receipts=jrs,
            policy=dual_policy,
            resolutions=[resolution_for(tach_entry)],
        )
        assert adm_ext_inv["entries"][0]["admitted"] is False
        assert len(adm_ext_inv["remaining_work"]) == 1
        assert (
            "prerequisite_job_invocation_mismatch"
            in adm_ext_inv["entries"][0]["reasons"]
        )

    # External prereq omitting invocation_ref under bound receipt -> not admitted.
    ext_v_no_inv_jr = make_jr(
        v_rep_ref, proj_dep_only, job_ref="job-vulture", invocation_ref=None
    )
    adm_ext_no_inv = admit_evidence(
        proj_dep_only,
        rec_dep_only,
        reports=[t_rep, v_rep],
        job_receipts=[jr_t_only, ext_v_no_inv_jr],
        policy=dual_policy,
        resolutions=[resolution_for(tach_entry)],
    )
    assert adm_ext_no_inv["entries"][0]["admitted"] is False
    assert len(adm_ext_no_inv["remaining_work"]) == 1
    assert (
        "prerequisite_job_invocation_unproven"
        in adm_ext_no_inv["entries"][0]["reasons"]
    )

    # External prereq with conflicting Job runner_ref (Host result + Dagger receipt) -> rejected.
    ext_v_bad_runner_jr = make_jr(
        v_rep_ref, proj_dep_only, job_ref="job-vulture", runner_ref="execution:dagger"
    )
    for reps, jrs in (
        ([t_rep, v_rep], [jr_t_only, ext_v_bad_runner_jr]),
        ([v_rep, t_rep], [ext_v_bad_runner_jr, jr_t_only]),
    ):
        adm_ext_runner = admit_evidence(
            proj_dep_only,
            rec_dep_only,
            reports=reps,
            job_receipts=jrs,
            policy=dual_policy,
            resolutions=[resolution_for(tach_entry)],
        )
        assert adm_ext_runner["entries"][0]["admitted"] is False
        assert len(adm_ext_runner["remaining_work"]) == 1
        assert (
            "prerequisite_observation_runner_mismatch"
            in adm_ext_runner["entries"][0]["reasons"]
        )


def test_r2_runner_consistency_across_primary_alternate_and_dagger_export():
    projection, receipt, report, job_receipt = setup()

    def rehash_rec(doc):
        payload = {k: v for k, v in doc.items() if k != "receipt_ref"}
        doc["receipt_ref"] = reconciliation._digest(payload)
        return doc

    # 1. Host result + Host receipt: allowed under Host policy, rejected under Dagger policy.
    adm_host = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(allowed_runner_refs=["execution:host"]),
    )
    assert adm_host["status"] == "admitted"
    assert adm_host["remaining_work"] == []

    adm_outside = admit_evidence(
        projection,
        receipt,
        reports=[report],
        job_receipts=[job_receipt],
        policy=policy_for(allowed_runner_refs=["execution:dagger"]),
    )
    assert adm_outside["status"] == "rejected"
    assert adm_outside["entries"][0]["admitted"] is False
    assert "runner_not_authorized" in adm_outside["entries"][0]["reasons"]
    assert len(adm_outside["remaining_work"]) == 1

    # 2. Conflicting runner: Host native result + Dagger routing/compact/JobReceipt ->
    #    MUST be rejected as observation_runner_mismatch even when Dagger is allowed.
    dagger_jr = {**copy.deepcopy(job_receipt), "runner_ref": "execution:dagger"}
    dagger_jr_ref = reconciliation._digest(dagger_jr)
    conflict_rec = copy.deepcopy(receipt)
    conflict_rec["entries"][0]["job_instances"][0]["runner_ref"] = "execution:dagger"
    for bucket in ("observed_results", "selected_results"):
        conflict_rec["entries"][0][bucket][0]["runner_ref"] = "execution:dagger"
        conflict_rec["entries"][0][bucket][0]["job_receipt_ref"] = dagger_jr_ref
    reconciliation.validate_receipt(rehash_rec(conflict_rec))
    adm_conflict = admit_evidence(
        projection,
        conflict_rec,
        reports=[report],
        job_receipts=[dagger_jr],
        policy=policy_for(allowed_runner_refs=["execution:dagger"]),
    )
    assert adm_conflict["status"] == "rejected"
    assert adm_conflict["entries"][0]["admitted"] is False
    assert len(adm_conflict["remaining_work"]) == 1
    assert "observation_runner_mismatch" in adm_conflict["entries"][0]["reasons"]

    # 3. Alternate observation with conflicting runner vs valid Host observation:
    #    valid candidate is selected order-independently; all conflicting rejects.
    alt_rec = copy.deepcopy(receipt)
    alt_rec["entries"][0]["job_refs"] = ["job-1", "job-2"]
    alt_rec["entries"][0]["job_instances"].append(
        {
            **copy.deepcopy(alt_rec["entries"][0]["job_instances"][0]),
            "job_ref": "job-2",
            "runner_ref": "execution:dagger",
        }
    )
    bad_alt_jr = {
        **copy.deepcopy(job_receipt),
        "job_ref": "job-2",
        "runner_ref": "execution:dagger",
    }
    bad_alt_ev = {
        **copy.deepcopy(alt_rec["entries"][0]["selected_results"][0]),
        "job_ref": "job-2",
        "runner_ref": "execution:dagger",
        "job_receipt_ref": reconciliation._digest(bad_alt_jr),
    }
    alt_rec["entries"][0]["alternate_observations"] = [bad_alt_ev]
    reconciliation.validate_receipt(rehash_rec(alt_rec))
    adm_alt_ok = admit_evidence(
        projection,
        alt_rec,
        reports=[report],
        job_receipts=[job_receipt, bad_alt_jr],
        policy=policy_for(allowed_runner_refs=["execution:host", "execution:dagger"]),
    )
    assert adm_alt_ok["status"] == "admitted"
    assert adm_alt_ok["remaining_work"] == []

    # 4. Evidenced dagger_export delegated-execution exception:
    #    Host result with execution:dagger_export + full source_handoff proof is admitted
    #    under execution:dagger JobReceipt; forged dagger_export without proof is rejected.
    export_res = check_contract.native_result(
        check_contract.definition_for("tach"),
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="export-1",
        native_exit_code=0,
        evidence={
            "stdout": "",
            "execution_context": "dagger_export",
            "parent_execution_context": "dagger",
        },
        rule_ref=copy.deepcopy(RULE_TACH),
        runner_ref="execution:dagger_export",
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    export_report = {
        **report_for(export_res),
        "execution_context": "dagger_export",
        "execution_identity": {"execution_ref": "execution:dagger-parent-1"},
        "source_handoff": {
            "parent_execution_ref": "execution:dagger-parent-1",
            "host_result_ids": [export_res["result_id"]],
        },
    }
    export_report["checks"][0]["plan_authorized"] = True
    export_report["checks"][0]["check_contract"] = {"status": "valid"}
    export_report_ref = report_ref_for(export_report)
    export_jr = {
        **job_receipt_for(export_report_ref),
        "runner_ref": "execution:dagger",
    }
    export_entry = make_entry()
    export_proj = make_projection(export_entry)
    export_routing = copy.deepcopy(routing_for(export_entry))
    export_routing["job_instances"][0]["runner_ref"] = "execution:dagger"
    export_obs = {
        **observation_for(export_report, export_report_ref, export_jr),
        "runner_ref": "execution:dagger",
    }
    export_rec = reconciliation.reconcile_expected_results(
        export_proj,
        routing=[export_routing],
        resolutions=[resolution_for(export_entry)],
        observations=[export_obs],
    )
    reconciliation.validate_receipt(export_rec)
    adm_export_ok = admit_evidence(
        export_proj,
        export_rec,
        reports=[export_report],
        job_receipts=[export_jr],
        policy=policy_for(allowed_runner_refs=["execution:dagger"]),
        resolutions=[resolution_for(export_entry)],
    )
    assert adm_export_ok["status"] == "admitted"
    assert adm_export_ok["remaining_work"] == []

    # Forged dagger_export missing host_result_ids proof -> rejected.
    forged_export_report = copy.deepcopy(export_report)
    forged_export_report["source_handoff"]["host_result_ids"] = []
    forged_export_ref = report_ref_for(forged_export_report)
    forged_export_jr = {
        **job_receipt_for(forged_export_ref),
        "runner_ref": "execution:dagger",
    }
    forged_rec = copy.deepcopy(export_rec)
    for bucket in ("observed_results", "selected_results"):
        forged_rec["entries"][0][bucket][0]["report_ref"] = copy.deepcopy(
            forged_export_ref
        )
        forged_rec["entries"][0][bucket][0]["job_receipt_ref"] = reconciliation._digest(
            forged_export_jr
        )
    reconciliation.validate_receipt(rehash_rec(forged_rec))
    adm_forged = admit_evidence(
        export_proj,
        forged_rec,
        reports=[forged_export_report],
        job_receipts=[forged_export_jr],
        policy=policy_for(allowed_runner_refs=["execution:dagger"]),
        resolutions=[resolution_for(export_entry)],
    )
    assert adm_forged["status"] == "rejected"
    assert adm_forged["entries"][0]["admitted"] is False
    assert "observation_runner_mismatch" in adm_forged["entries"][0]["reasons"]
    assert len(adm_forged["remaining_work"]) == 1


def test_r2_prerequisite_eligibility_excludes_inactive_and_unqualified_attempts():
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")

    def make_vulture(instance_tag):
        return check_contract.native_result(
            vulture_def,
            source=copy.deepcopy(STRONG_SOURCE),
            status="passed",
            result_origin="host",
            result_instance=instance_tag,
            native_exit_code=0,
            evidence={"stdout": instance_tag},
            rule_ref=copy.deepcopy(RULE_VULTURE),
            runner_ref=RUNNER_REF,
            profile_ref=None,
            tool=check_contract.tool_ref("vulture/dead-code"),
        )

    v_old = make_vulture("vulture-attempt-1")
    v_cur = make_vulture("vulture-attempt-2")
    assert v_old["result_id"] != v_cur["result_id"]
    rep_v_old = report_for(v_old)
    rep_v_cur = report_for(v_cur)
    ref_v_old = report_ref_for(rep_v_old)
    ref_v_cur = report_ref_for(rep_v_cur)

    dual_policy = policy_for()
    dual_policy["approved_implementations"].append(
        {
            "check_id": vulture_def.check_id,
            "definition_version": vulture_def.definition_version,
            **copy.deepcopy(IMPLEMENTATION),
        }
    )

    def make_jr(rep_ref, proj, *, job_ref, attempt_ref):
        return {
            **job_receipt_for(rep_ref),
            "job_ref": job_ref,
            "attempt_ref": attempt_ref,
            "invocation_ref": "inv/r5",
            "event_ref": copy.deepcopy(proj["event_ref"]),
            "scope_id": proj["scope_id"],
            "expected_set_ref": proj["expected_set_ref"],
        }

    def make_inst(job_ref, *, attempt_ref, eligibility="eligible"):
        return {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": attempt_ref,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": eligibility,
            "qualification_ref": (
                None
                if eligibility == "unknown"
                else copy.deepcopy(ATTEMPT_QUALIFICATION_REF)
            ),
            "invocation_ref": "inv/r5",
        }

    def run_inactive_scenario(
        *,
        inactive_status="superseded",
        tach_attempt="attempt/1",
        consumes_old=True,
        include_old_materials=True,
        good_sibling=False,
        reversed_order=False,
    ):
        consumed_id = v_old["result_id"] if consumes_old else v_cur["result_id"]
        prereq_input = [{"kind": "check_result", "result_id": consumed_id}]
        tach_res = check_contract.native_result(
            tach_def,
            source=copy.deepcopy(STRONG_SOURCE),
            status="passed",
            result_origin="host",
            result_instance=f"tach-{tach_attempt}-{consumed_id[-8:]}",
            native_exit_code=0,
            evidence={"stdout": ""},
            rule_ref=copy.deepcopy(RULE_TACH),
            input_refs=copy.deepcopy(prereq_input),
            runner_ref=RUNNER_REF,
            profile_ref=None,
            tool=check_contract.tool_ref("tach/check"),
        )
        rep_t = report_for(tach_res)
        ref_t = report_ref_for(rep_t)
        v_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
        t_entry = make_entry(
            "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=prereq_input
        )
        proj = make_projection([v_entry, t_entry], source=STRONG_SOURCE)

        jr_v_old = make_jr(ref_v_old, proj, job_ref="job-v", attempt_ref="attempt/1")
        jr_v_cur = make_jr(ref_v_cur, proj, job_ref="job-v", attempt_ref="attempt/2")
        jr_t = make_jr(ref_t, proj, job_ref="job-t", attempt_ref=tach_attempt)
        obs_v_old = {
            **observation_for(rep_v_old, ref_v_old, jr_v_old),
            "job_ref": "job-v",
            "attempt_ref": "attempt/1",
        }
        obs_v_cur = {
            **observation_for(rep_v_cur, ref_v_cur, jr_v_cur),
            "job_ref": "job-v",
            "attempt_ref": "attempt/2",
        }
        obs_t = {
            **observation_for(rep_t, ref_t, jr_t),
            "job_ref": "job-t",
            "attempt_ref": tach_attempt,
        }

        v_jobs = ["job-v"]
        v_insts = [
            make_inst("job-v", attempt_ref="attempt/1", eligibility=inactive_status),
            make_inst("job-v", attempt_ref="attempt/2", eligibility="eligible"),
        ]
        obs_list = [obs_v_old, obs_v_cur, obs_t]
        raw_reports = [rep_v_cur, rep_t]
        raw_jrs = [jr_v_cur, jr_t]
        if include_old_materials:
            raw_reports.append(rep_v_old)
            raw_jrs.append(jr_v_old)

        if good_sibling:
            jr_v_alt = make_jr(
                ref_v_old, proj, job_ref="job-v-alt", attempt_ref="attempt/1"
            )
            obs_v_alt = {
                **observation_for(rep_v_old, ref_v_old, jr_v_alt),
                "job_ref": "job-v-alt",
                "attempt_ref": "attempt/1",
            }
            v_jobs = ["job-v", "job-v-alt"]
            v_insts = [
                make_inst(
                    "job-v", attempt_ref="attempt/1", eligibility=inactive_status
                ),
                make_inst("job-v-alt", attempt_ref="attempt/1", eligibility="eligible"),
            ]
            obs_list = [obs_v_old, obs_v_alt, obs_t]
            raw_reports = [rep_v_old, rep_t]
            raw_jrs = [jr_v_old, jr_v_alt, jr_t]

        if reversed_order:
            v_jobs = list(reversed(v_jobs))
            v_insts = list(reversed(v_insts))
            obs_list = list(reversed(obs_list))
            raw_reports = list(reversed(raw_reports))
            raw_jrs = list(reversed(raw_jrs))

        r_v = {
            "expected_check_ref": v_entry["expected_check_ref"],
            "mapping_status": "routed",
            "job_refs": v_jobs,
            "job_instances": v_insts,
        }
        r_t = {
            "expected_check_ref": t_entry["expected_check_ref"],
            "mapping_status": "routed",
            "job_refs": ["job-t"],
            "job_instances": [make_inst("job-t", attempt_ref=tach_attempt)],
        }
        routings = [r_t, r_v] if reversed_order else [r_v, r_t]
        resolutions = [
            {**resolution_for(v_entry), "rule_ref": copy.deepcopy(RULE_VULTURE)},
            resolution_for(t_entry),
        ]
        rec = reconciliation.reconcile_expected_results(
            proj,
            routing=routings,
            resolutions=resolutions,
            observations=obs_list,
            invocation_ref="inv/r5",
        )
        reconciliation.validate_receipt(rec)
        adm = admit_evidence(
            proj,
            rec,
            reports=raw_reports,
            job_receipts=raw_jrs,
            policy=dual_policy,
            resolutions=resolutions,
        )
        by_name = {e["name"]: e for e in adm["entries"]}
        return adm, by_name["vulture"], by_name["tach"], consumed_id

    # 1. Consuming current eligible attempt/2 -> admitted, remaining=0.
    for rev in (False, True):
        adm, v_e, t_e, cid = run_inactive_scenario(
            tach_attempt="attempt/2", consumes_old=False, reversed_order=rev
        )
        assert adm["status"] == "admitted"
        assert v_e["admitted"] is True
        assert t_e["admitted"] is True
        assert adm["remaining_work"] == []
        derived = [f for f in t_e["facts"] if f["result_id"] == cid]
        assert [(f["job_ref"], f["attempt_ref"]) for f in derived] == [
            ("job-v", "attempt/2")
        ]

    # 2. Cross-attempt consumption (tach attempt/1 consumes attempt/2) -> scope mismatch.
    for rev in (False, True):
        adm, _v, t_e, _cid = run_inactive_scenario(
            tach_attempt="attempt/1", consumes_old=False, reversed_order=rev
        )
        assert adm["status"] == "partial"
        assert t_e["admitted"] is False
        assert "prerequisite_result_scope_mismatch" in t_e["reasons"]
        assert len(adm["remaining_work"]) == 1

    # 3. Consuming superseded or terminal attempt/1 -> MUST be rejected, remaining=1.
    for status_kind in ("superseded", "terminal"):
        for rev in (False, True):
            adm, v_e, t_e, _cid = run_inactive_scenario(
                inactive_status=status_kind,
                tach_attempt="attempt/1",
                consumes_old=True,
                reversed_order=rev,
            )
            assert v_e["admitted"] is True
            assert t_e["admitted"] is False
            assert adm["status"] == "partial"
            assert len(adm["remaining_work"]) == 1
            assert "prerequisite_result_rejected" in t_e["reasons"]

    # 4. Old materials absent -> prerequisite_result_missing.
    for rev in (False, True):
        adm, _v, t_e, _cid = run_inactive_scenario(
            tach_attempt="attempt/1",
            consumes_old=True,
            include_old_materials=False,
            reversed_order=rev,
        )
        assert t_e["admitted"] is False
        assert "prerequisite_result_missing" in t_e["reasons"]
        assert len(adm["remaining_work"]) == 1

    # 5. Independent eligible sibling Job (job-v-alt) providing the SAME result_id:
    #    admitted cleanly, and derived fact cites ONLY job-v-alt (NEVER inactive job-v).
    for rev in (False, True):
        adm, v_e, t_e, cid = run_inactive_scenario(
            inactive_status="superseded",
            tach_attempt="attempt/1",
            consumes_old=True,
            good_sibling=True,
            reversed_order=rev,
        )
        assert adm["status"] == "admitted"
        assert v_e["admitted"] is True
        assert t_e["admitted"] is True
        assert adm["remaining_work"] == []
        derived = [f for f in t_e["facts"] if f["result_id"] == cid]
        assert len(derived) == 1
        assert derived[0]["job_ref"] == "job-v-alt"
        assert derived[0].get("observed_job_refs") is None

    # 6. Single-attempt sibling entries disqualified by R1 (only superseded, only unknown,
    #    or multiple eligible attempts on same Job -> inactive_attempts empty):
    #    BOTH Vulture and Tach stay unadmitted (remaining=2).
    for v_inst_list in (
        [make_inst("job-v", attempt_ref="attempt/1", eligibility="superseded")],
        [make_inst("job-v", attempt_ref="attempt/1", eligibility="unknown")],
        [
            make_inst("job-v", attempt_ref="attempt/1", eligibility="eligible"),
            make_inst("job-v", attempt_ref="attempt/2", eligibility="eligible"),
        ],
    ):
        prereq_input = [{"kind": "check_result", "result_id": v_old["result_id"]}]
        tach_res = check_contract.native_result(
            tach_def,
            source=copy.deepcopy(STRONG_SOURCE),
            status="passed",
            result_origin="host",
            result_instance="tach-unqual-sibling",
            native_exit_code=0,
            evidence={"stdout": ""},
            rule_ref=copy.deepcopy(RULE_TACH),
            input_refs=copy.deepcopy(prereq_input),
            runner_ref=RUNNER_REF,
            profile_ref=None,
            tool=check_contract.tool_ref("tach/check"),
        )
        rep_t = report_for(tach_res)
        ref_t = report_ref_for(rep_t)
        v_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
        t_entry = make_entry(
            "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=prereq_input
        )
        proj = make_projection([v_entry, t_entry], source=STRONG_SOURCE)
        jr_v = make_jr(ref_v_old, proj, job_ref="job-v", attempt_ref="attempt/1")
        jr_t = make_jr(ref_t, proj, job_ref="job-t", attempt_ref="attempt/1")
        obs_v = {
            **observation_for(rep_v_old, ref_v_old, jr_v),
            "job_ref": "job-v",
            "attempt_ref": "attempt/1",
        }
        obs_t = {
            **observation_for(rep_t, ref_t, jr_t),
            "job_ref": "job-t",
            "attempt_ref": "attempt/1",
        }
        resolutions = [
            {**resolution_for(v_entry), "rule_ref": copy.deepcopy(RULE_VULTURE)},
            resolution_for(t_entry),
        ]
        rec = reconciliation.reconcile_expected_results(
            proj,
            routing=[
                {
                    "expected_check_ref": v_entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": ["job-v"],
                    "job_instances": v_inst_list,
                },
                {
                    "expected_check_ref": t_entry["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": ["job-t"],
                    "job_instances": [make_inst("job-t", attempt_ref="attempt/1")],
                },
            ],
            resolutions=resolutions,
            observations=[obs_v, obs_t],
            invocation_ref="inv/r5",
        )
        reconciliation.validate_receipt(rec)
        adm = admit_evidence(
            proj,
            rec,
            reports=[rep_v_old, rep_t],
            job_receipts=[jr_v, jr_t],
            policy=dual_policy,
            resolutions=resolutions,
        )
        by_name = {e["name"]: e for e in adm["entries"]}
        assert by_name["vulture"]["admitted"] is False
        assert by_name["tach"]["admitted"] is False
        assert len(adm["remaining_work"]) == 2
        assert "prerequisite_result_rejected" in by_name["tach"]["reasons"]

    # 7. Legitimate external prerequisite (not listed in Expected) still admits cleanly.
    ext_input = [{"kind": "check_result", "result_id": v_old["result_id"]}]
    ext_tach = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="tach-ext-ok",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(ext_input),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    rep_ext_t = report_for(ext_tach)
    ref_ext_t = report_ref_for(rep_ext_t)
    ext_t_entry = make_entry(
        "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=ext_input
    )
    proj_ext = make_projection([ext_t_entry], source=STRONG_SOURCE)
    jr_ext_t = make_jr(ref_ext_t, proj_ext, job_ref="job-t", attempt_ref="attempt/1")
    jr_ext_v = make_jr(ref_v_old, proj_ext, job_ref="job-v", attempt_ref="attempt/1")
    rec_ext = reconciliation.reconcile_expected_results(
        proj_ext,
        routing=[
            {
                "expected_check_ref": ext_t_entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-t"],
                "job_instances": [make_inst("job-t", attempt_ref="attempt/1")],
            }
        ],
        resolutions=[resolution_for(ext_t_entry)],
        observations=[
            {
                **observation_for(rep_ext_t, ref_ext_t, jr_ext_t),
                "job_ref": "job-t",
                "attempt_ref": "attempt/1",
            }
        ],
        invocation_ref="inv/r5",
    )
    reconciliation.validate_receipt(rec_ext)
    adm_ext = admit_evidence(
        proj_ext,
        rec_ext,
        reports=[rep_ext_t, rep_v_old],
        job_receipts=[jr_ext_t, jr_ext_v],
        policy=dual_policy,
        resolutions=[resolution_for(ext_t_entry)],
    )
    assert adm_ext["status"] == "admitted"
    assert adm_ext["remaining_work"] == []


def test_r2_prerequisite_t1_only_materials_enforce_declared_routing_constraints():
    inv = "test/invocation-r6"
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    v_alt_res = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="prereq-r6-alt",
        native_exit_code=0,
        evidence={"stdout": "vulture alt"},
        rule_ref=copy.deepcopy(RULE_VULTURE),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    v_cur_res = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="prereq-r6-cur",
        native_exit_code=0,
        evidence={"stdout": "vulture cur"},
        rule_ref=copy.deepcopy(RULE_VULTURE),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    links = [{"kind": "check_result", "result_id": v_alt_res["result_id"]}]
    v_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
    t_entry = make_entry(
        "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=links
    )
    tach_res = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="dep-r6",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(links),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    proj = make_projection([v_entry, t_entry], source=STRONG_SOURCE)
    resolutions = [
        {**resolution_for(v_entry), "rule_ref": copy.deepcopy(RULE_VULTURE)},
        {**resolution_for(t_entry), "input_refs": copy.deepcopy(links)},
    ]
    dual_policy = policy_for()
    dual_policy["approved_implementations"].append(
        {
            "check_id": vulture_def.check_id,
            "definition_version": vulture_def.definition_version,
            **copy.deepcopy(IMPLEMENTATION),
        }
    )

    def run_case(
        *,
        timing,
        constraint,
        mixed_double=False,
        extra_good_job=False,
        reversed_order=False,
    ):
        obs = []
        reps = []
        seen_rep_digests = set()
        jrs = []

        def add_obs(job_ref, entry_doc, native_res, attempt, *, eligibility="eligible"):
            rep = {**report_for(native_res), "invocation_ref": inv}
            rep_ref = report_ref_for(rep)
            jr = {
                **job_receipt_for(rep_ref),
                "job_ref": job_ref,
                "attempt_ref": attempt,
                "scope_id": proj["scope_id"],
                "expected_set_ref": proj["expected_set_ref"],
                "event_ref": copy.deepcopy(proj["event_ref"]),
                "invocation_ref": inv,
            }
            inst = {
                **copy.deepcopy(routing_for(entry_doc)["job_instances"][0]),
                "job_ref": job_ref,
                "attempt_ref": attempt,
                "attempt_eligibility": eligibility,
                "report_ref": copy.deepcopy(rep_ref),
            }
            obs.append(
                {
                    **observation_for(rep, rep_ref, jr),
                    "job_ref": job_ref,
                    "attempt_ref": attempt,
                }
            )
            rep_digest = reconciliation._digest(rep)
            if rep_digest not in seen_rep_digests:
                seen_rep_digests.add(rep_digest)
                reps.append(rep)
            jrs.append(jr)
            return inst

        v_insts = [add_obs("job-v", v_entry, v_cur_res, "attempt/1")]
        v_jobs = ["job-v"]
        if mixed_double:
            v_insts.append(add_obs("job-v", v_entry, v_cur_res, "attempt/2"))

        if constraint != "solo":
            v_jobs.append("job-v-alt")
            alt_inst = add_obs("job-v-alt", v_entry, v_alt_res, "attempt/1")
            if constraint == "runner":
                alt_inst["runner_ref"] = "execution:dagger"
            elif constraint == "report":
                alt_inst["report_ref"] = copy.deepcopy(v_insts[0]["report_ref"])
            elif constraint == "inv":
                alt_inst["invocation_ref"] = "other-inv"
            elif constraint == "scope":
                alt_inst["scope_id"] = "sha256:" + "0" * 64
            elif constraint == "event":
                alt_inst["event_ref"] = {"kind": "pull_request", "name": "other"}
            v_insts.append(alt_inst)
            if timing != "observed":
                obs.pop()
            if timing == "missing":
                jrs.pop()

        if extra_good_job:
            v_jobs.append("job-v-good")
            good_inst = add_obs("job-v-good", v_entry, v_alt_res, "attempt/1")
            v_insts.append(good_inst)
            if timing != "observed":
                obs.pop()

        t_inst = add_obs("job-t", t_entry, tach_res, "attempt/1")
        if reversed_order:
            v_insts.reverse()
            v_jobs.reverse()
        routes = [
            {
                **routing_for(v_entry),
                "job_refs": v_jobs,
                "job_instances": v_insts,
            },
            {
                **routing_for(t_entry),
                "job_refs": ["job-t"],
                "job_instances": [t_inst],
            },
        ]
        if reversed_order:
            obs.reverse()
            routes.reverse()
            reps.reverse()
            jrs.reverse()

        rec = reconciliation.reconcile_expected_results(
            proj,
            routing=routes,
            resolutions=resolutions,
            observations=obs,
            invocation_ref=inv,
        )
        reconciliation.validate_receipt(rec)
        before = copy.deepcopy(rec)

        def strict_auth(ctx):
            return authority_for()(ctx) and any(
                ctx["job_receipt_ref"] == reconciliation._digest(j)
                and ctx["report_ref"] == j["report_ref"]
                and all(
                    ctx[k] == j[k]
                    for k in ("job_ref", "run_ref", "attempt_ref", "runner_ref")
                )
                for j in jrs
            )

        res = admit_evidence(
            proj,
            rec,
            reports=reps,
            job_receipts=jrs,
            policy=dual_policy,
            authority=strict_auth,
            resolutions=resolutions,
            resolution_authority=lambda ctx: (
                ctx["resolution"] in resolutions and ctx["scope_id"] == proj["scope_id"]
            ),
        )
        assert rec == before
        by_name = {e["name"]: e for e in res["entries"]}
        derived = [
            f.get("job_ref")
            for f in by_name["tach"]["facts"]
            if f["result_id"] == v_alt_res["result_id"]
        ]
        return {
            "status": res["status"],
            "v": by_name["vulture"]["admitted"],
            "t": by_name["tach"]["admitted"],
            "reasons": by_name["tach"]["reasons"],
            "derived": derived,
            "remaining": len(res["remaining_work"]),
        }

    # 1. Single-attempt controls across observed (R1 sees alt), external (only T1 sees alt),
    #    and missing (alt job receipt absent) in both forward and reversed input orders.
    for timing in ("observed", "external", "missing"):
        for constraint in ("solo", "alt", "runner", "report", "inv", "scope", "event"):
            fwd = run_case(timing=timing, constraint=constraint, reversed_order=False)
            rev = run_case(timing=timing, constraint=constraint, reversed_order=True)
            assert fwd == rev, (timing, constraint, fwd, rev)
            assert fwd["v"] is True
            if timing in ("observed", "external") and constraint == "alt":
                assert fwd["status"] == "admitted"
                assert fwd["t"] is True
                assert fwd["derived"] == ["job-v-alt"]
                assert fwd["remaining"] == 0
            else:
                assert fwd["status"] == "partial"
                assert fwd["t"] is False
                assert fwd["derived"] == []
                assert fwd["remaining"] == 1

    # 2. Mixed-qualification group (multiple_eligible_attempts on job-v):
    #    conflicting alt (runner/report/inv) MUST NOT admit Tach (remaining=2),
    #    while routing-consistent independent alt admits Tach (remaining=1).
    for constraint in ("solo", "alt", "runner", "report", "inv"):
        for timing in ("observed", "external"):
            fwd = run_case(
                timing=timing,
                constraint=constraint,
                mixed_double=True,
                reversed_order=False,
            )
            rev = run_case(
                timing=timing,
                constraint=constraint,
                mixed_double=True,
                reversed_order=True,
            )
            assert fwd == rev, (timing, constraint, fwd, rev)
            assert fwd["v"] is False
            if constraint == "alt":
                assert fwd["t"] is True
                assert fwd["derived"] == ["job-v-alt"]
                assert fwd["remaining"] == 1
            else:
                assert fwd["t"] is False
                assert fwd["derived"] == []
                assert fwd["remaining"] == 2

    # 3. Occurrence-scoped exclusion (no global result_id blacklist): when job-v-alt has
    #    conflicting routing (observed=False) AND job-v-good provides the SAME result_id
    #    with matching routing, Tach admits cleanly citing ONLY job-v-good.
    for constraint in ("runner", "report", "inv"):
        fwd = run_case(
            timing="external",
            constraint=constraint,
            extra_good_job=True,
            reversed_order=False,
        )
        rev = run_case(
            timing="external",
            constraint=constraint,
            extra_good_job=True,
            reversed_order=True,
        )
        assert fwd == rev
        assert fwd["status"] == "admitted"
        assert fwd["t"] is True
        assert fwd["derived"] == ["job-v-good"]
        assert fwd["remaining"] == 0


def test_r2_prerequisite_alternate_selected_and_cross_rule_routing_parity():
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    shellcheck_def = check_contract.definition_for("shellcheck")
    other_rule = {
        **copy.deepcopy(RULE_VULTURE),
        "name": "vulture-strict",
        "sha256": "8" * 64,
    }
    shellcheck_rule = {
        **copy.deepcopy(RULE_VULTURE),
        "name": "shellcheck-rule",
        "sha256": "6" * 64,
    }
    policy = policy_for()
    for defn in (vulture_def, shellcheck_def):
        policy["approved_implementations"].append(
            {
                "check_id": defn.check_id,
                "definition_version": defn.definition_version,
                **copy.deepcopy(IMPLEMENTATION),
            }
        )

    def make_jr(rep_ref, proj, *, job_ref, invocation_ref="inv/curr", **overrides):
        doc = {
            **job_receipt_for(rep_ref),
            "job_ref": job_ref,
            "invocation_ref": invocation_ref,
            "event_ref": copy.deepcopy(proj["event_ref"]),
            "scope_id": proj["scope_id"],
            "expected_set_ref": proj["expected_set_ref"],
        }
        for key, val in overrides.items():
            if val is None:
                doc.pop(key, None)
            else:
                doc[key] = val
        return doc

    def make_inst(job_ref, *, invocation_ref="inv/curr", **extra):
        doc = {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": "eligible",
            "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
        }
        if invocation_ref is not None:
            doc["invocation_ref"] = invocation_ref
        doc.update(extra)
        return doc

    # 1. P3-1: matched alternate_observations failover keeps direct & prerequisite parity
    #    under expected-specific sibling rule_mismatch, while still blocking tampered alternates.
    v_res = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="v-alt-parity",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(RULE_VULTURE),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    links = [{"kind": "check_result", "result_id": v_res["result_id"]}]
    t_res = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="t-alt-parity",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(links),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )
    v1_entry = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
    v2_entry = make_entry("vulture", rule_ref=other_rule, source=STRONG_SOURCE)
    t_entry = make_entry(
        "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=links
    )
    proj_alt = make_projection([v1_entry, v2_entry, t_entry], source=STRONG_SOURCE)
    res_alt = [
        {**resolution_for(v1_entry), "rule_ref": copy.deepcopy(RULE_VULTURE)},
        {**resolution_for(v2_entry), "rule_ref": copy.deepcopy(other_rule)},
        {**resolution_for(t_entry), "input_refs": copy.deepcopy(links)},
    ]
    rep_v = report_for(v_res)
    ref_v = report_ref_for(rep_v)
    rep_t = report_for(t_res)
    ref_t = report_ref_for(rep_t)
    jr_v1 = make_jr(ref_v, proj_alt, job_ref="job-v1", invocation_ref=None)
    jr_v2 = make_jr(ref_v, proj_alt, job_ref="job-v2", invocation_ref=None)
    jr_t = make_jr(ref_t, proj_alt, job_ref="job-t", invocation_ref=None)
    inst_v1 = make_inst("job-v1", invocation_ref=None)
    inst_v2 = make_inst("job-v2", invocation_ref=None)
    inst_t = make_inst("job-t", invocation_ref=None)
    rc_alt = reconciliation.reconcile_expected_results(
        proj_alt,
        routing=[
            {
                "expected_check_ref": v1_entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v1", "job-v2"],
                "job_instances": [inst_v1, inst_v2],
            },
            {
                "expected_check_ref": v2_entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v1", "job-v2"],
                "job_instances": [inst_v1, inst_v2],
            },
            {
                "expected_check_ref": t_entry["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-t"],
                "job_instances": [inst_t],
            },
        ],
        resolutions=res_alt,
        observations=[
            {**observation_for(rep_v, ref_v, jr_v1), "job_ref": "job-v1"},
            {**observation_for(rep_v, ref_v, jr_v2), "job_ref": "job-v2"},
            {**observation_for(rep_t, ref_t, jr_t), "job_ref": "job-t"},
        ],
        invocation_ref=None,
    )
    reconciliation.validate_receipt(rc_alt)
    jr_v1_ref = reconciliation._digest(jr_v1)

    for mode in ("both_valid", "deny_primary_allow_alt", "only_alt_supplied"):
        jrs = [jr_v2, jr_t] if mode == "only_alt_supplied" else [jr_v1, jr_v2, jr_t]
        reps = [rep_v, rep_t]
        auth = (
            (
                lambda ctx, r=jr_v1_ref: (
                    authority_for()(ctx) and ctx["job_receipt_ref"] != r
                )
            )
            if mode == "deny_primary_allow_alt"
            else authority_for()
        )
        results = []
        for rev in (False, True):
            adm = admit_evidence(
                proj_alt,
                rc_alt,
                reports=list(reversed(reps)) if rev else reps,
                job_receipts=list(reversed(jrs)) if rev else jrs,
                policy=policy,
                authority=auth,
                resolutions=res_alt,
            )
            by_ref = {e["expected_check_ref"]: e for e in adm["entries"]}
            results.append(
                (
                    by_ref[v1_entry["expected_check_ref"]]["admitted"],
                    by_ref[v2_entry["expected_check_ref"]]["admitted"],
                    by_ref[t_entry["expected_check_ref"]]["admitted"],
                    by_ref[t_entry["expected_check_ref"]]["reasons"],
                )
            )
        assert results[0] == results[1] == (True, False, True, [])

    # Tampered alternate report on job-v2 MUST still be rejected even with omitted report_ref.
    rep_v_forged = copy.deepcopy(rep_v)
    rep_v_forged["checks"][0]["name"] = "forged-alt"
    ref_v_forged = report_ref_for(rep_v_forged)
    jr_v2_forged = make_jr(
        ref_v_forged, proj_alt, job_ref="job-v2", invocation_ref=None
    )
    adm_forged = admit_evidence(
        proj_alt,
        rc_alt,
        reports=[rep_v_forged, rep_t],
        job_receipts=[jr_v2_forged, jr_t],
        policy=policy,
        authority=authority_for(),
        resolutions=res_alt,
    )
    by_forged = {e["expected_check_ref"]: e for e in adm_forged["entries"]}
    assert by_forged[v1_entry["expected_check_ref"]]["admitted"] is False
    assert by_forged[t_entry["expected_check_ref"]]["admitted"] is False
    assert (
        "prerequisite_job_report_mismatch"
        in by_forged[t_entry["expected_check_ref"]]["reasons"]
    )

    # 2. P3-2: R1-vs-T1 routing scoping parity for cross-rule & cross-check prerequisites
    #    reusing an already-routed (job_ref, run_ref, attempt_ref).
    v_other_res = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="v-cross-rule",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(other_rule),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    shellcheck_res = check_contract.native_result(
        shellcheck_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="sc-cross-check",
        native_exit_code=0,
        evidence={"stdout": "ok"},
        rule_ref=copy.deepcopy(shellcheck_rule),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("shellcheck/check"),
    )
    for prereq_kind, prereq_res, expected_reason in (
        ("cross_rule_report", v_other_res, "prerequisite_job_report_mismatch"),
        ("cross_rule_inv", v_other_res, "prerequisite_job_invocation_mismatch"),
        ("cross_check_inv", shellcheck_res, "prerequisite_job_invocation_mismatch"),
    ):
        p_links = [{"kind": "check_result", "result_id": prereq_res["result_id"]}]
        t_dep_res = check_contract.native_result(
            tach_def,
            source=copy.deepcopy(STRONG_SOURCE),
            status="passed",
            result_origin="host",
            result_instance=f"t-{prereq_kind}",
            native_exit_code=0,
            evidence={"stdout": ""},
            rule_ref=copy.deepcopy(RULE_TACH),
            input_refs=copy.deepcopy(p_links),
            runner_ref=RUNNER_REF,
            profile_ref=None,
            tool=check_contract.tool_ref("tach/check"),
        )
        ve = make_entry("vulture", rule_ref=RULE_VULTURE, source=STRONG_SOURCE)
        te = make_entry(
            "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=p_links
        )
        proj_cr = make_projection([ve, te], source=STRONG_SOURCE)
        res_cr = [
            {**resolution_for(ve), "rule_ref": copy.deepcopy(RULE_VULTURE)},
            {**resolution_for(te), "input_refs": copy.deepcopy(p_links)},
        ]
        rep_a = report_for(v_res)
        ref_a = report_ref_for(rep_a)
        rep_b = report_for(prereq_res)
        ref_b = report_ref_for(rep_b)
        rep_td = report_for(t_dep_res)
        ref_td = report_ref_for(rep_td)
        jr_a = make_jr(ref_a, proj_cr, job_ref="job-v", invocation_ref="inv/A")
        jr_b = make_jr(
            ref_b,
            proj_cr,
            job_ref="job-v",
            invocation_ref="inv/A" if prereq_kind == "cross_rule_report" else "inv/B",
        )
        jr_td = make_jr(ref_td, proj_cr, job_ref="job-t", invocation_ref=None)
        inst_v = make_inst(
            "job-v",
            invocation_ref="inv/A",
            **({"report_ref": ref_a} if prereq_kind != "cross_rule_inv" else {}),
        )
        inst_td = make_inst("job-t", invocation_ref=None)

        for timing in ("observed_b_at_r1", "observed_a_then_b", "unobserved_then_b"):
            obs = [{**observation_for(rep_td, ref_td, jr_td), "job_ref": "job-t"}]
            if timing == "observed_b_at_r1":
                obs.insert(
                    0, {**observation_for(rep_b, ref_b, jr_b), "job_ref": "job-v"}
                )
            elif timing == "observed_a_then_b":
                obs.insert(
                    0, {**observation_for(rep_a, ref_a, jr_a), "job_ref": "job-v"}
                )
            rc_cr = reconciliation.reconcile_expected_results(
                proj_cr,
                routing=[
                    {
                        "expected_check_ref": ve["expected_check_ref"],
                        "mapping_status": "routed",
                        "job_refs": ["job-v"],
                        "job_instances": [inst_v],
                    },
                    {
                        "expected_check_ref": te["expected_check_ref"],
                        "mapping_status": "routed",
                        "job_refs": ["job-t"],
                        "job_instances": [inst_td],
                    },
                ],
                resolutions=res_cr,
                observations=obs,
                invocation_ref=None,
            )
            reconciliation.validate_receipt(rc_cr)
            for rev in (False, True):
                adm_cr = admit_evidence(
                    proj_cr,
                    rc_cr,
                    reports=[rep_td, rep_b] if rev else [rep_b, rep_td],
                    job_receipts=[jr_td, jr_b] if rev else [jr_b, jr_td],
                    policy=policy,
                    authority=authority_for(),
                    resolutions=res_cr,
                )
                by_n = {e["name"]: e for e in adm_cr["entries"]}
                assert by_n["vulture"]["admitted"] is False
                assert by_n["tach"]["admitted"] is False
                assert len(adm_cr["remaining_work"]) == 2
                if timing != "observed_b_at_r1":
                    assert expected_reason in by_n["tach"]["reasons"]

        # Positive control: independent unrouted job-v-ext still satisfies Tach cleanly.
        jr_ext = make_jr(ref_b, proj_cr, job_ref="job-v-ext", invocation_ref="inv/B")
        rc_ext = reconciliation.reconcile_expected_results(
            proj_cr,
            routing=[
                {
                    "expected_check_ref": ve["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": ["job-v"],
                    "job_instances": [inst_v],
                },
                {
                    "expected_check_ref": te["expected_check_ref"],
                    "mapping_status": "routed",
                    "job_refs": ["job-t"],
                    "job_instances": [inst_td],
                },
            ],
            resolutions=res_cr,
            observations=[
                {**observation_for(rep_a, ref_a, jr_a), "job_ref": "job-v"},
                {**observation_for(rep_td, ref_td, jr_td), "job_ref": "job-t"},
            ],
            invocation_ref=None,
        )
        reconciliation.validate_receipt(rc_ext)
        adm_ext = admit_evidence(
            proj_cr,
            rc_ext,
            reports=[rep_a, rep_b, rep_td],
            job_receipts=[jr_a, jr_ext, jr_td],
            policy=policy,
            authority=authority_for(),
            resolutions=res_cr,
        )
        assert adm_ext["status"] == "admitted"
        assert adm_ext["remaining_work"] == []


def test_r2_sibling_unused_route_preserves_exact_prerequisite_and_rejects_substitution():
    """P3 R2-sibling-unused-route: unused sibling route on job-v must not reject Tach.

    Vulture rule A matches on job-v, Vulture rule B matches on job-b and also
    declares an unused candidate route on job-v with another report_ref,
    runner_ref, or invocation_ref. Tach depends precisely on A:
    - A, B, and Tach all admit cleanly in both input orders.
    - Material substitution on job-v (breaking exact owner match) is rejected.
    - Shared-attempt attribution conflict (another entry active/matched on job-v
      with conflicting invocation) is rejected.
    """
    vulture_def = check_contract.definition_for("vulture")
    tach_def = check_contract.definition_for("tach")
    rule_a = check_contract.rule_ref("vulture", 1, digest="a" * 64)
    rule_b = check_contract.rule_ref("vulture", 1, digest="b" * 64)

    res_a = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="v-rule-a",
        native_exit_code=0,
        evidence={"stdout": "a"},
        rule_ref=copy.deepcopy(rule_a),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    res_b = check_contract.native_result(
        vulture_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="v-rule-b",
        native_exit_code=0,
        evidence={"stdout": "b"},
        rule_ref=copy.deepcopy(rule_b),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("vulture/dead-code"),
    )
    prereq_links = [{"kind": "check_result", "result_id": res_a["result_id"]}]
    res_t = check_contract.native_result(
        tach_def,
        source=copy.deepcopy(STRONG_SOURCE),
        status="passed",
        result_origin="host",
        result_instance="tach-dep-a",
        native_exit_code=0,
        evidence={"stdout": ""},
        rule_ref=copy.deepcopy(RULE_TACH),
        input_refs=copy.deepcopy(prereq_links),
        runner_ref=RUNNER_REF,
        profile_ref=None,
        tool=check_contract.tool_ref("tach/check"),
    )

    entry_a = make_entry("vulture", rule_ref=rule_a, source=STRONG_SOURCE)
    entry_b = make_entry("vulture", rule_ref=rule_b, source=STRONG_SOURCE)
    entry_t = make_entry(
        "tach", rule_ref=RULE_TACH, source=STRONG_SOURCE, input_refs=prereq_links
    )
    proj = make_projection([entry_a, entry_b, entry_t], source=STRONG_SOURCE)
    resolutions = [
        {**resolution_for(entry_a), "rule_ref": copy.deepcopy(rule_a)},
        {**resolution_for(entry_b), "rule_ref": copy.deepcopy(rule_b)},
        {**resolution_for(entry_t), "input_refs": copy.deepcopy(prereq_links)},
    ]
    policy = policy_for()
    policy["approved_implementations"].append(
        {
            "check_id": vulture_def.check_id,
            "definition_version": vulture_def.definition_version,
            **copy.deepcopy(IMPLEMENTATION),
        }
    )

    rep_a = report_for(res_a)
    ref_a = report_ref_for(rep_a)
    rep_b = report_for(res_b)
    ref_b = report_ref_for(rep_b)
    rep_t = report_for(res_t)
    ref_t = report_ref_for(rep_t)
    other_rep_ref = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "sha256": "f" * 64,
    }

    def make_jr(rep_ref, job_ref, invocation_ref="inv/A"):
        return {
            **job_receipt_for(rep_ref),
            "job_ref": job_ref,
            "invocation_ref": invocation_ref,
            "event_ref": copy.deepcopy(proj["event_ref"]),
            "scope_id": proj["scope_id"],
            "expected_set_ref": proj["expected_set_ref"],
        }

    def make_inst(job_ref, **extra):
        doc = {
            "job_ref": job_ref,
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": RUNNER_REF,
            "attempt_eligibility": "eligible",
            "qualification_ref": copy.deepcopy(ATTEMPT_QUALIFICATION_REF),
            "invocation_ref": "inv/A",
        }
        doc.update(extra)
        return doc

    jr_a = make_jr(ref_a, "job-v", "inv/A")
    jr_b = make_jr(ref_b, "job-b", "inv/A")
    jr_t = make_jr(ref_t, "job-t", "inv/A")

    # 1. Unused sibling B route on job-v with different report_ref, runner_ref,
    #    or invocation_ref must NOT reject Tach (in both entry/input orders).
    for unused_override in (
        {"report_ref": other_rep_ref},
        {"runner_ref": "execution:dagger"},
        {"invocation_ref": "inv/other"},
    ):
        for rev in (False, True):
            route_a = {
                "expected_check_ref": entry_a["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v"],
                "job_instances": [make_inst("job-v", report_ref=ref_a)],
            }
            route_b = {
                "expected_check_ref": entry_b["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v", "job-b"],
                "job_instances": [
                    make_inst("job-v", **unused_override),
                    make_inst("job-b", report_ref=ref_b),
                ],
            }
            route_t = {
                "expected_check_ref": entry_t["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-t"],
                "job_instances": [make_inst("job-t", report_ref=ref_t)],
            }
            obs_a = {**observation_for(rep_a, ref_a, jr_a), "job_ref": "job-v"}
            obs_b = {**observation_for(rep_b, ref_b, jr_b), "job_ref": "job-b"}
            obs_t = {**observation_for(rep_t, ref_t, jr_t), "job_ref": "job-t"}
            routing = (
                [route_t, route_b, route_a] if rev else [route_a, route_b, route_t]
            )
            observations = [obs_t, obs_b, obs_a] if rev else [obs_a, obs_b, obs_t]
            reps = [rep_t, rep_b, rep_a] if rev else [rep_a, rep_b, rep_t]
            jrs = [jr_t, jr_b, jr_a] if rev else [jr_a, jr_b, jr_t]
            rc = reconciliation.reconcile_expected_results(
                proj,
                routing=routing,
                resolutions=resolutions,
                observations=observations,
                invocation_ref=None,
            )
            reconciliation.validate_receipt(rc)
            adm = admit_evidence(
                proj,
                rc,
                reports=reps,
                job_receipts=jrs,
                policy=policy,
                authority=authority_for(),
                resolutions=resolutions,
            )
            by_ref = {e["expected_check_ref"]: e for e in adm["entries"]}
            assert by_ref[entry_a["expected_check_ref"]]["admitted"] is True
            assert by_ref[entry_b["expected_check_ref"]]["admitted"] is True
            assert by_ref[entry_t["expected_check_ref"]]["admitted"] is True
            assert adm["remaining_work"] == []

    # 2. Material substitution on job-v (replacing rep_a with a different report
    #    at T1) breaks exact owner match and MUST still be rejected.
    rep_a_sub = copy.deepcopy(rep_a)
    rep_a_sub["checks"][0]["name"] = "substituted-report"
    ref_a_sub = report_ref_for(rep_a_sub)
    jr_a_sub = make_jr(ref_a_sub, "job-v", "inv/A")
    rc_sub = reconciliation.reconcile_expected_results(
        proj,
        routing=[
            {
                "expected_check_ref": entry_a["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v"],
                "job_instances": [make_inst("job-v", report_ref=ref_a)],
            },
            {
                "expected_check_ref": entry_b["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v", "job-b"],
                "job_instances": [
                    make_inst("job-v", report_ref=other_rep_ref),
                    make_inst("job-b", report_ref=ref_b),
                ],
            },
            {
                "expected_check_ref": entry_t["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-t"],
                "job_instances": [make_inst("job-t", report_ref=ref_t)],
            },
        ],
        resolutions=resolutions,
        observations=[
            {**observation_for(rep_a, ref_a, jr_a), "job_ref": "job-v"},
            {**observation_for(rep_b, ref_b, jr_b), "job_ref": "job-b"},
            {**observation_for(rep_t, ref_t, jr_t), "job_ref": "job-t"},
        ],
        invocation_ref=None,
    )
    adm_sub = admit_evidence(
        proj,
        rc_sub,
        reports=[rep_a_sub, rep_b, rep_t],
        job_receipts=[jr_a_sub, jr_b, jr_t],
        policy=policy,
        authority=authority_for(),
        resolutions=resolutions,
    )
    by_sub = {e["expected_check_ref"]: e for e in adm_sub["entries"]}
    assert by_sub[entry_a["expected_check_ref"]]["admitted"] is False
    assert by_sub[entry_t["expected_check_ref"]]["admitted"] is False
    assert (
        "prerequisite_job_report_mismatch"
        in by_sub[entry_t["expected_check_ref"]]["reasons"]
    )

    # 3. Shared-attempt attribution conflict: sibling B is NOT matched elsewhere
    #    (unmatched on job-v with conflicting invocation_ref) -> Tach MUST fail closed.
    rc_shared_conflict = reconciliation.reconcile_expected_results(
        proj,
        routing=[
            {
                "expected_check_ref": entry_a["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v"],
                "job_instances": [make_inst("job-v", report_ref=ref_a)],
            },
            {
                "expected_check_ref": entry_b["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-v"],
                "job_instances": [make_inst("job-v", invocation_ref="inv/conflict")],
            },
            {
                "expected_check_ref": entry_t["expected_check_ref"],
                "mapping_status": "routed",
                "job_refs": ["job-t"],
                "job_instances": [make_inst("job-t", report_ref=ref_t)],
            },
        ],
        resolutions=resolutions,
        observations=[
            {**observation_for(rep_a, ref_a, jr_a), "job_ref": "job-v"},
            {**observation_for(rep_t, ref_t, jr_t), "job_ref": "job-t"},
        ],
        invocation_ref=None,
    )
    adm_shared_conflict = admit_evidence(
        proj,
        rc_shared_conflict,
        reports=[rep_a, rep_t],
        job_receipts=[jr_a, jr_t],
        policy=policy,
        authority=authority_for(),
        resolutions=resolutions,
    )
    by_sc = {e["expected_check_ref"]: e for e in adm_shared_conflict["entries"]}
    assert by_sc[entry_t["expected_check_ref"]]["admitted"] is False
    assert (
        "prerequisite_job_invocation_mismatch"
        in by_sc[entry_t["expected_check_ref"]]["reasons"]
    )
