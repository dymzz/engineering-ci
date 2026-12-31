"""#66-C Expected -> Routing -> Native Result reconciliation receipt.

This module is the independent binding layer between the immutable Expected
projection produced before execution (#66-B) and the Native Results produced by
#52 checks. It does not execute checks, enumerate Expected Checks, admit
trusted evidence, or decide Required/Release status.

The receipt preserves the original ``expected_check_ref`` / ``expected_set_ref``
/ ``scope_id`` identities. It binds them to activated scheduler Job instances
(Job + Run/Attempt + runner/report identity), Native Results, and separately
sourced rule/source/baseline evidence. It reports ``matched`` / ``missing`` /
``insufficient`` / ``unknown`` / ``unrouted`` / ``not_applicable`` per Expected
instance plus ``unexpected`` and ``duplicate`` observations.

Witness selection is never duplicated here: for one Expected instance the
identity-qualified candidate group is passed to
``check_contract.evaluate_expected_satisfaction()`` exactly once and its
``selected_result_ids`` are cited. Failed, unqualified or unselected Results
never complete input or coverage constraints.

A multi-ref Expected container is not a runnable scope. Callers reconcile one
Ref at a time with ``ref_scope_id`` and keep the aggregate identities untouched.
"""

from __future__ import annotations

import hashlib
import json
import re

from . import check_contract, expected_checks, source_inventory, terminal_expected
from .evidence import report as evidence_report
from .identity import wire
from .planning import view as planning_view

RECONCILIATION_KIND = "engineering-ci-expected-result-reconciliation"
RECONCILIATION_VERSION = 1
EXECUTION_REPORT_KIND = "engineering-ci-execution-report"
JOB_RECEIPT_KIND = "engineering-ci-job-attempt-receipt"
JOB_RECEIPT_SCHEMA_VERSION = 1
JOB_RECEIPT_VERIFICATION_STATUSES = frozenset({"upstream_verified"})
ATTEMPT_ELIGIBILITY_STATUSES = frozenset(
    {"eligible", "superseded", "terminal", "unknown"}
)
ENTRY_STATUSES = frozenset(
    {"matched", "missing", "insufficient", "unknown", "unrouted", "not_applicable"}
)
RECEIPT_STATUSES = frozenset({"matched", "partial", "unrouted", "unknown"})
ROUTING_STATUSES = frozenset(
    {"routed", "unrouted", "filtered", "not_configured", "skipped", "unknown"}
)
CURRENT_EXECUTION_ATTRIBUTION_FIELDS = (
    "invocation_ref",
    "event_ref",
    "scope_id",
    "expected_set_ref",
)
EVIDENCE_ADMISSION_HANDOFF_FIELDS = (
    "invocation_ref",
    "event_ref",
    "scope_id",
    "expected_set_ref",
    "receipt_ref",
)
EXECUTION_PHASE_ORDER = (
    "pre_run_history_to_remaining_work",
    "current_execution_to_reconciliation",
    "post_run_evidence_to_gate_projection",
)
_NOT_APPLICABLE_STATUSES = frozenset({"not_applicable", "no_changes", "no_tests"})
_RECONCILABLE_APPLICABILITY = frozenset({"selected", "targeted", "full", "escalated"})
_ENTRY_FIELDS = (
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


class ReconciliationError(ValueError):
    """A malformed or incoherent reconciliation input.

    ``code`` is the stable public reason; ``native_code`` preserves the
    underlying ``check_contract`` rejection when one caused this error.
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


def _text(value, code):
    if not isinstance(value, str) or not value:
        raise ReconciliationError(code)
    return value


def _optional_text(value, code):
    if value is None:
        return None
    return _text(value, code)


def _in_str_set(value, allowed):
    return type(value) is str and value in allowed


def _verified_deleted_paths(value, code):
    if not isinstance(value, (list, tuple)) or any(
        not source_inventory.is_valid_logical_member_path(path) for path in value
    ):
        raise ReconciliationError(code)
    normalized = list(value)
    if len(set(normalized)) != len(normalized):
        raise ReconciliationError(code)
    return normalized


def _sha256_ref(value, code):
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise ReconciliationError(code)
    return value


def _evidence_ref(value, code):
    try:
        wire.parse_evidence_ref(value, wire.EvidenceReferenceKind.BARE)
    except wire.WireError as error:
        raise ReconciliationError(code) from error
    return value


def _report_ref(value, code):
    """A declared Execution Report identity; the full report is not re-read."""
    if not isinstance(value, dict) or set(value) != {
        "kind",
        "schema_version",
        "sha256",
    }:
        raise ReconciliationError(code)
    if value.get("kind") != EXECUTION_REPORT_KIND:
        raise ReconciliationError(code)
    schema_version = value.get("schema_version")
    if type(schema_version) is not int or schema_version < 1:
        raise ReconciliationError(code)
    if not isinstance(value.get("sha256"), str) or not _SHA256_RE.fullmatch(
        value["sha256"]
    ):
        raise ReconciliationError(code)
    return value


def execution_report_ref(report):
    """Identify one original Execution Report by its canonical content."""
    if not isinstance(report, dict) or report.get("kind") != EXECUTION_REPORT_KIND:
        raise ReconciliationError("execution_report_invalid")
    version = report.get("schema_version")
    if type(version) is not int or version < 1:
        raise ReconciliationError("execution_report_invalid")
    return {
        "kind": EXECUTION_REPORT_KIND,
        "schema_version": version,
        "sha256": _digest(report).removeprefix("sha256:"),
    }


def verify_execution_report(report, report_ref=None):
    """Verify one Report reference and return its accepted Native Results."""
    actual = execution_report_ref(report)
    if report_ref is not None and report_ref != actual:
        raise ReconciliationError("execution_report_digest_mismatch")
    results, rejections = _execution_report(report, actual)
    return results, rejections, actual


def observed_execution_ref(report, results, rejections):
    """Qualify an occurrence using the already validated Native Results."""
    if (
        report.get("status") in ("not_executed", "rejected")
        or type(report.get("exit_code")) is not int
    ):
        return None
    identity = report.get("execution_identity")
    ref = identity.get("execution_ref") if isinstance(identity, dict) else None
    if not isinstance(ref, str) or not ref.strip():
        return None
    for result in results:
        if result["result_id"] in rejections or (
            type(result.get("native_exit_code")) is not int
            and result.get("status") not in ("passed", "failed")
        ):
            continue
        observed = (result.get("evidence") or {}).get("execution")
        if isinstance(observed, dict):
            if (
                observed.get("parent_execution_ref") or observed.get("execution_ref")
            ) == ref and all(
                observed.get(key) == identity.get(key)
                for key in ("run_ref", "attempt_ref")
            ):
                return ref
        elif result["result_instance"].startswith(
            (ref + ":", ref.removeprefix("execution:") + ":")
        ):
            # Host Native Results use the original run_instance as their prefix.
            return ref
    return None


def _optional_scope_id(value, code):
    if value is None:
        return None
    return _sha256_ref(value, code)


def _job_receipt(value, *, job_ref, run_ref, attempt_ref, runner_ref, report_ref):
    """Upstream Job/Attempt receipt binding one Report to one Job attempt.

    The receipt status is consumed as an upstream proof state. This module does
    not authenticate the issuer; that admission remains #63's responsibility.
    """
    allowed = {
        "kind",
        "schema_version",
        "job_ref",
        "run_ref",
        "attempt_ref",
        "runner_ref",
        "report_ref",
        "issuer_ref",
        "verification_status",
        "invocation_ref",
        "event_ref",
        "scope_id",
        "expected_set_ref",
    }
    required = {
        "kind",
        "schema_version",
        "job_ref",
        "run_ref",
        "attempt_ref",
        "runner_ref",
        "report_ref",
        "issuer_ref",
        "verification_status",
    }
    if not isinstance(value, dict) or not (required <= set(value) <= allowed):
        raise ReconciliationError("observation_job_receipt_invalid")
    if (
        value.get("kind") != JOB_RECEIPT_KIND
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != JOB_RECEIPT_SCHEMA_VERSION
    ):
        raise ReconciliationError("observation_job_receipt_invalid")
    for key, expected in (
        ("job_ref", job_ref),
        ("run_ref", run_ref),
        ("attempt_ref", attempt_ref),
        ("runner_ref", runner_ref),
        ("report_ref", report_ref),
    ):
        if value.get(key) != expected:
            raise ReconciliationError("observation_job_receipt_mismatch")
    _evidence_ref(value.get("issuer_ref"), "observation_job_receipt_invalid")
    if not isinstance(value.get("verification_status"), str):
        raise ReconciliationError("observation_job_receipt_invalid")
    _optional_text(value.get("invocation_ref"), "observation_job_receipt_invalid")
    if value.get("event_ref") is not None and not isinstance(value["event_ref"], dict):
        raise ReconciliationError("observation_job_receipt_invalid")
    _optional_scope_id(value.get("scope_id"), "observation_job_receipt_invalid")
    _optional_scope_id(value.get("expected_set_ref"), "observation_job_receipt_invalid")
    return value


def matches_job_runner(result, runner_ref, report):
    """Verify compatibility between a Native Result runner_ref and its Job runner_ref.

    Shared by R1 observation binding and T1 evidence admission so both enforce
    identical runner compatibility including the evidenced ``dagger_export``
    delegated-execution exception.
    """
    observed_runner = result.get("runner_ref")
    if runner_ref is None or observed_runner is None or observed_runner == runner_ref:
        return True
    if (
        runner_ref != "execution:dagger"
        or observed_runner != "execution:dagger_export"
        or not isinstance(report, dict)
        or report.get("execution_context") != "dagger_export"
    ):
        return False
    evidence = result.get("evidence")
    handoff = report.get("source_handoff")
    exec_identity = report.get("execution_identity")
    if (
        not isinstance(evidence, dict)
        or not isinstance(handoff, dict)
        or not isinstance(exec_identity, dict)
    ):
        return False
    host_result_ids = handoff.get("host_result_ids")
    parent_exec_ref = handoff.get("parent_execution_ref")
    if (
        not isinstance(host_result_ids, (list, tuple))
        or type(parent_exec_ref) is not str
        or not parent_exec_ref
    ):
        return False
    return (
        result.get("result_origin") == "host"
        and evidence.get("execution_context") == "dagger_export"
        and evidence.get("parent_execution_context") == "dagger"
        and result["result_id"] in host_result_ids
        and parent_exec_ref == exec_identity.get("execution_ref")
    )


_matches_job_runner = matches_job_runner


def _index_execution_report(value, report_ref, *, report_index_cache=None):
    """Verify one Execution Report through the shared B6 member index.

    When ``report_index_cache`` is supplied within a single reconciliation
    pass, each observation's raw Report dict is still independently verified
    against ``report_ref`` (kind, strict ``int`` ``schema_version``, and
    canonical SHA-256 digest) before reusing an already-built immutable
    ``ReportMemberIndex`` for the identical verified bytes.
    """
    if (
        isinstance(report_index_cache, dict)
        and isinstance(value, dict)
        and value.get("kind") == EXECUTION_REPORT_KIND
        and type(value.get("schema_version")) is int
        and value.get("schema_version") == report_ref.get("schema_version")
    ):
        actual_digest = _digest(value)
        if actual_digest == "sha256:" + report_ref["sha256"]:
            cache_key = (actual_digest, value["schema_version"])
            cached = report_index_cache.get(cache_key)
            if cached is not None:
                return cached
            try:
                index = evidence_report.index_report_members(
                    value,
                    report_ref=report_ref,
                    expected_kind=EXECUTION_REPORT_KIND,
                )
            except evidence_report.ReportValidationError as error:
                raise ReconciliationError(
                    error.code, native_code=error.native_code
                ) from None
            report_index_cache[cache_key] = index
            return index
    try:
        return evidence_report.index_report_members(
            value,
            report_ref=report_ref,
            expected_kind=EXECUTION_REPORT_KIND,
        )
    except evidence_report.ReportValidationError as error:
        raise ReconciliationError(error.code, native_code=error.native_code) from None


def producer_execution_identity_problem(resolution, *, run_ref, attempt_ref):
    """Return a mismatch/unverified reason when Run/Attempt breaks producer binding.

    Shared by R1 reconciliation and T1 admission so both layers enforce the
    exact same producer execution identity contract:
    - Omitted ``producer_execution_identity`` or both fields ``None`` imposes
      no cross-attempt constraint (local identity-free handoff).
    - Half-specified identity (only ``run_ref`` or only ``attempt_ref`` present,
      empty/non-string, or missing on the observation/fact) fails closed as
      ``producer_handoff_attempt_unverified``.
    - Differing ``run_ref`` or ``attempt_ref`` fails closed as
      ``producer_handoff_attempt_mismatch``.
    """
    producer_ident = (resolution or {}).get("producer_execution_identity")
    if producer_ident is None:
        return None
    if not isinstance(producer_ident, dict):
        return "producer_handoff_attempt_unverified"
    p_run = producer_ident.get("run_ref")
    p_attempt = producer_ident.get("attempt_ref")
    if p_run is None and p_attempt is None:
        return None
    p_run_ok = type(p_run) is str and bool(p_run.strip())
    p_attempt_ok = type(p_attempt) is str and bool(p_attempt.strip())
    if not p_run_ok or not p_attempt_ok:
        return "producer_handoff_attempt_unverified"
    obs_run_ok = type(run_ref) is str and bool(run_ref.strip())
    obs_attempt_ok = type(attempt_ref) is str and bool(attempt_ref.strip())
    if not obs_run_ok or not obs_attempt_ok:
        return "producer_handoff_attempt_unverified"
    if run_ref != p_run or attempt_ref != p_attempt:
        return "producer_handoff_attempt_mismatch"
    return None


def _execution_report(value, report_ref):
    """Verify the digest of one Execution Report and extract its Native Results."""
    index = _index_execution_report(value, report_ref)
    return list(index.results), dict(index.rejections)


def _select_scope(expected, ref_scope_id):
    """Return one single-Ref Expected scope, never the aggregate container."""
    return planning_view.select_expected_scope(
        expected,
        ref_scope_id,
        require_v2=False,
        error_type=ReconciliationError,
    )


def _verify_scope(scope):
    """Recompute immutable identities and parent/entry consistency."""
    return planning_view.verify_expected_scope(
        scope,
        require_v2=False,
        error_type=ReconciliationError,
    )


def _instance_key(instance):
    return (instance["job_ref"], instance["run_ref"], instance["attempt_ref"])


def _observation_key(observation):
    return (
        observation["job_ref"],
        observation["run_ref"],
        observation["attempt_ref"],
    )


def _job_instance(value):
    if not isinstance(value, dict) or set(value) - {
        "job_ref",
        "run_ref",
        "attempt_ref",
        "runner_ref",
        "report_ref",
        "attempt_eligibility",
        "qualification_ref",
        "invocation_ref",
        "event_ref",
        "scope_id",
    }:
        raise ReconciliationError("routing_job_instance_invalid")
    eligibility = value.get("attempt_eligibility", "unknown")
    if not _in_str_set(eligibility, ATTEMPT_ELIGIBILITY_STATUSES):
        raise ReconciliationError("routing_job_instance_invalid")
    qualification_ref = value.get("qualification_ref")
    if eligibility != "unknown" and qualification_ref is None:
        raise ReconciliationError("routing_attempt_qualification_missing")
    if qualification_ref is not None:
        _evidence_ref(qualification_ref, "routing_attempt_qualification_invalid")
    if value.get("event_ref") is not None and not isinstance(value["event_ref"], dict):
        raise ReconciliationError("routing_job_instance_invalid")
    instance = {
        "job_ref": _text(value.get("job_ref"), "routing_job_instance_invalid"),
        "run_ref": _text(value.get("run_ref"), "routing_job_instance_invalid"),
        "attempt_ref": _text(value.get("attempt_ref"), "routing_job_instance_invalid"),
        "runner_ref": _optional_text(
            value.get("runner_ref"), "routing_job_instance_invalid"
        ),
        "report_ref": None,
        "attempt_eligibility": eligibility,
        "qualification_ref": qualification_ref,
    }
    if value.get("invocation_ref") is not None:
        instance["invocation_ref"] = _text(
            value["invocation_ref"], "routing_job_instance_invalid"
        )
    if value.get("event_ref") is not None:
        instance["event_ref"] = value["event_ref"]
    if value.get("scope_id") is not None:
        instance["scope_id"] = _sha256_ref(
            value["scope_id"], "routing_job_instance_invalid"
        )
    if value.get("report_ref") is not None:
        instance["report_ref"] = _report_ref(
            value["report_ref"], "routing_report_ref_invalid"
        )
    return instance


def _normalize_routing(routing, expected_refs):
    if isinstance(routing, dict) or not isinstance(routing, (list, tuple)):
        raise ReconciliationError("routing_invalid")
    bindings = {}
    for item in routing:
        if not isinstance(item, dict):
            raise ReconciliationError("routing_invalid")
        ref = _sha256_ref(
            item.get("expected_check_ref"), "routing_expected_ref_invalid"
        )
        if ref not in expected_refs:
            raise ReconciliationError("routing_expected_unknown")
        if ref in bindings:
            raise ReconciliationError("routing_duplicate")
        status = item.get("mapping_status")
        if not _in_str_set(status, ROUTING_STATUSES):
            raise ReconciliationError("routing_status_invalid")
        jobs = item.get("job_refs", [])
        if not isinstance(jobs, (list, tuple)):
            raise ReconciliationError("routing_jobs_invalid")
        job_refs = []
        for job in jobs:
            job_ref = _text(job, "routing_job_invalid")
            if job_ref in job_refs:
                raise ReconciliationError("routing_job_duplicate")
            job_refs.append(job_ref)
        if status == "routed" and not job_refs:
            raise ReconciliationError("routing_jobs_missing")
        instances = item.get("job_instances", [])
        if not isinstance(instances, (list, tuple)):
            raise ReconciliationError("routing_job_instances_invalid")
        if status == "unrouted" and (job_refs or instances):
            raise ReconciliationError("routing_unrouted_jobs_unexpected")
        job_instances = []
        instance_keys = set()
        for value in instances:
            instance = _job_instance(value)
            if instance["job_ref"] not in job_refs:
                raise ReconciliationError("routing_job_instance_unexpected")
            key = _instance_key(instance)
            if key in instance_keys:
                raise ReconciliationError("routing_job_instance_duplicate")
            instance_keys.add(key)
            job_instances.append(instance)
        for key in ("scheduler_ref", "effective_config_ref"):
            value = item.get(key)
            if value is not None and not isinstance(value, dict):
                raise ReconciliationError("routing_reference_invalid")
        reason = item.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ReconciliationError("routing_reason_invalid")
        bindings[ref] = {
            "job_refs": job_refs,
            "job_instances": job_instances,
            "mapping_status": status,
            "scheduler_ref": item.get("scheduler_ref"),
            "effective_config_ref": item.get("effective_config_ref"),
            "reason": reason,
        }
    return bindings


def _normalize_resolutions(resolutions, expected_refs):
    if isinstance(resolutions, dict) or not isinstance(resolutions, (list, tuple)):
        raise ReconciliationError("resolution_invalid")
    normalized = {}
    for item in resolutions:
        if not isinstance(item, dict):
            raise ReconciliationError("resolution_invalid")
        ref = _sha256_ref(
            item.get("expected_check_ref"), "resolution_expected_ref_invalid"
        )
        if ref not in expected_refs:
            raise ReconciliationError("resolution_expected_unknown")
        if ref in normalized:
            raise ReconciliationError("resolution_duplicate")
        for key in ("rule_source_ref", "source_receipt_ref", "baseline_source_ref"):
            if item.get(key) is not None:
                _evidence_ref(item[key], f"resolution_{key}_invalid")
        inputs = item.get("input_refs")
        if inputs is not None and (
            not isinstance(inputs, list)
            or any(not isinstance(value, dict) for value in inputs)
        ):
            raise ReconciliationError("resolution_input_refs_invalid")
        res_status = item.get("resolution_status")
        if res_status is not None and not _in_str_set(
            res_status,
            {
                "verified",
                "unverified",
                "insufficient",
                "contradicted",
            },
        ):
            raise ReconciliationError("resolution_status_invalid")
        prod_ident = item.get("producer_execution_identity")
        if prod_ident is not None and not isinstance(prod_ident, dict):
            raise ReconciliationError("resolution_producer_identity_invalid")
        if item.get("verified_deleted_scope") is not None:
            _verified_deleted_paths(
                item["verified_deleted_scope"], "resolution_deleted_scope_invalid"
            )
        normalized[ref] = dict(item)
    return normalized


def normalize_terminal_bindings(terminal_bindings, expected_refs, scope):
    """Validate optional #52-D4 Terminal Expected bindings without minting authority."""
    if isinstance(terminal_bindings, dict) or not isinstance(
        terminal_bindings, (list, tuple)
    ):
        raise ReconciliationError("terminal_binding_invalid")
    bindings = {}
    for item in terminal_bindings:
        try:
            validated = terminal_expected.validate_terminal_expected_binding(item)
        except terminal_expected.TerminalExpectedError:
            raise ReconciliationError("terminal_binding_invalid") from None
        ref = validated["expected_check_ref"]
        if ref not in expected_refs:
            raise ReconciliationError("terminal_binding_expected_unknown")
        if ref in bindings:
            raise ReconciliationError("terminal_binding_duplicate")
        if validated.get("scope_id") != scope.get("scope_id") or validated.get(
            "expected_set_ref"
        ) != scope.get("expected_set_ref"):
            raise ReconciliationError("terminal_binding_scope_mismatch")
        bindings[ref] = validated
    return bindings


def terminal_applicability_authorized(entry, terminal_binding):
    """True only when an authorized #52-D4 binding unlocks weaver_terminal unknown."""
    if terminal_binding is None or entry.get("name") != "weaver_terminal":
        return False
    if entry.get("check_id") != check_contract.CHECK_IDS.get("weaver_terminal"):
        return False
    return (
        terminal_binding.get("authorized") is True
        and terminal_binding.get("status") == "bound"
        and terminal_binding.get("contract_sample") is False
        and terminal_binding.get("authorization_basis") == "authority_verified"
        and terminal_binding.get("input_closure") == "verified"
        and terminal_binding.get("phase_witness_verified") is True
        and terminal_binding.get("projection_verified") is True
        and terminal_binding.get("completed_run_verified") is True
        and terminal_binding.get("subject_correlated") is True
        and terminal_binding.get("check_id") == entry.get("check_id")
        and terminal_binding.get("expected_check_ref")
        == entry.get("expected_check_ref")
    )


def bind_job_observation(item, *, report_index_cache=None):
    """Validate and bind one scheduler Job observation to its Report and Receipt.

    Consumes the shared B6 ``evidence.report.index_report_members`` structural
    index once per distinct verified Report without deciding witness
    eligibility or Admission authority.
    """
    if not isinstance(item, dict):
        raise ReconciliationError("observation_invalid")
    job_ref = _text(item.get("job_ref"), "observation_job_invalid")
    run_ref = _optional_text(item.get("run_ref"), "observation_run_invalid")
    attempt_ref = _optional_text(item.get("attempt_ref"), "observation_attempt_invalid")
    runner_ref = _optional_text(item.get("runner_ref"), "observation_runner_invalid")
    report_ref = None
    if item.get("report_ref") is not None:
        report_ref = _report_ref(item["report_ref"], "observation_report_invalid")
    report_index = None
    report_results = None
    report_rejections = {}
    report_invocation_ref = None
    if item.get("report") is not None:
        if report_ref is None:
            raise ReconciliationError("observation_report_ref_missing")
        report_index = _index_execution_report(
            item["report"], report_ref, report_index_cache=report_index_cache
        )
        report_results = list(report_index.results)
        report_rejections = dict(report_index.rejections)
        report_invocation_ref = report_index.invocation_ref
    provided = item.get("native_results")
    if provided is not None and not isinstance(provided, (list, tuple)):
        raise ReconciliationError("observation_results_invalid")
    if provided is None:
        job_results = list(report_results) if report_results is not None else []
    else:
        job_results = list(provided)
    received_results = {}
    for result in job_results:
        try:
            check_contract.validate_result(result)
        except check_contract.CheckContractError as error:
            raise ReconciliationError(
                "native_result_invalid", native_code=error.code
            ) from None
        if not _matches_job_runner(result, runner_ref, item.get("report")):
            raise ReconciliationError("observation_runner_mismatch")
        received_results[result["result_id"]] = _canonical(result)
    if report_results is not None and provided is not None:
        extracted_results = {
            result["result_id"]: _canonical(result) for result in report_results
        }
        if received_results != extracted_results:
            raise ReconciliationError("observation_report_results_mismatch")
    receipt = None
    if item.get("job_receipt") is not None:
        if report_ref is None:
            raise ReconciliationError("observation_job_receipt_invalid")
        receipt = _job_receipt(
            item["job_receipt"],
            job_ref=job_ref,
            run_ref=run_ref,
            attempt_ref=attempt_ref,
            runner_ref=runner_ref,
            report_ref=report_ref,
        )
    attribution_verified = bool(
        report_results is not None
        and receipt is not None
        and receipt.get("verification_status") in JOB_RECEIPT_VERIFICATION_STATUSES
    )
    identity_complete = bool(run_ref and attempt_ref)
    if job_results:
        identity_complete = (
            identity_complete and bool(runner_ref) and bool(attribution_verified)
        )
    return {
        "job_ref": job_ref,
        "run_ref": run_ref,
        "attempt_ref": attempt_ref,
        "runner_ref": runner_ref,
        "report_ref": report_ref,
        "report_digest": report_index.report_digest
        if report_index is not None
        else None,
        "job_receipt": receipt,
        "report_verified": report_results is not None,
        "report_rejections": report_rejections,
        "report_invocation_ref": report_invocation_ref,
        "attribution_verified": attribution_verified,
        "native_results": job_results,
        "identity_complete": identity_complete,
    }


def _normalize_observations(observations):
    if isinstance(observations, dict) or not isinstance(observations, (list, tuple)):
        raise ReconciliationError("observation_invalid")
    normalized = []
    seen = set()
    occurrences = {}
    report_index_cache = {}
    for item in observations:
        bound = bind_job_observation(item, report_index_cache=report_index_cache)
        identity = _observation_key(bound)
        if identity in seen:
            raise ReconciliationError("observation_identity_duplicate")
        seen.add(identity)
        for result_id in {res["result_id"] for res in bound["native_results"]}:
            occurrences.setdefault(result_id, []).append(identity)
        normalized.append(bound)
    duplicates = [
        {
            "result_id": result_id,
            "observations": [
                {"job_ref": job_ref, "run_ref": run_ref, "attempt_ref": attempt_ref}
                for job_ref, run_ref, attempt_ref in obs_list
            ],
        }
        for result_id, obs_list in sorted(occurrences.items())
        if len(obs_list) > 1
    ]
    return normalized, duplicates


def _unknown_fields(reason):
    mapping = {
        "resolution_missing": ["rule_ref", "source_ref"],
        "resolution_evidence_missing": ["rule_source_ref", "source_receipt_ref"],
        "expected_rule_unproven": ["rule_ref"],
        "expected_source_unproven": ["source_ref"],
        "expected_source_scope_insufficient": ["source_ref"],
        "expected_baseline_missing": ["baseline_ref"],
        "expected_baseline_unresolved": ["baseline_ref"],
        "expected_baseline_rule_unresolved": ["rule_ref"],
        "expected_post_completion_phase_required": ["phase"],
        "expected_phase_invalid": ["phase"],
        "expected_inputs_reduced": ["input_refs"],
        "expected_profile_binding_missing": ["profile_ref"],
        "expected_profile_mismatch": ["profile_ref"],
        "applicability_unknown": ["applicability"],
        "routing_unknown": ["routing"],
        "check_definition_unresolved": ["check_id", "definition_version"],
        "job_activation_identity_missing": ["job_instances"],
        "job_execution_identity_unproven": [
            "run_ref",
            "attempt_ref",
            "runner_ref",
            "report_ref",
        ],
        "job_execution_identity_mismatch": [
            "run_ref",
            "attempt_ref",
            "runner_ref",
            "report_ref",
            "invocation_ref",
        ],
        "job_invocation_mismatch": ["invocation_ref"],
        "job_invocation_unproven": ["invocation_ref"],
        "job_event_mismatch": ["event_ref"],
        "job_scope_mismatch": ["scope_id"],
        "job_expected_set_mismatch": ["expected_set_ref"],
        "job_attribution_unproven": ["job_receipt"],
        "effective_attempt_unqualified": ["attempt_eligibility"],
        "multiple_eligible_attempts": ["attempt_eligibility"],
        "execution_object_mismatch": ["result_identity"],
        "source_resolution_generated_inputs_unproven": ["source_ref", "input_refs"],
        "producer_handoff_invalid": ["source_ref", "input_refs"],
        "producer_handoff_version_unsupported": ["source_ref", "input_refs"],
        "producer_handoff_missing": ["source_ref", "input_refs"],
        "producer_handoff_attempt_unverified": ["source_ref", "input_refs"],
        "producer_execution_not_verified": ["source_ref", "input_refs"],
        "producer_artifact_authority_unverified": ["source_ref", "input_refs"],
        "producer_artifact_missing": ["source_ref", "input_refs"],
        "producer_artifact_unreadable": ["source_ref", "input_refs"],
        "producer_artifact_expired": ["source_ref", "input_refs"],
    }
    return mapping.get(reason, ["expected_constraints"])


def derive_strict_expected(entry, resolved):
    """Pure derivation: immutable Expected + verified resolved facts → #52 Expected.

    Shared by #66-C Resolution and #63 T2 pre-execution promotion. Callers supply
    already-authenticated ``resolved`` facts; this function does not authenticate
    issuers, Receipts or P0 provenance.

    Returns ``(strict_expected, status, reason)``. ``status`` is ``matched``,
    ``unknown`` or ``insufficient``.
    """
    if not isinstance(entry, dict) or not isinstance(resolved, dict):
        return None, "unknown", "expected_source_unproven"

    expected_profile = entry.get("profile_ref")
    if (
        expected_profile is not None
        and resolved.get("profile_ref") is not None
        and resolved["profile_ref"] != expected_profile
    ):
        return None, "insufficient", "expected_profile_mismatch"

    entry_rule = entry.get("rule_ref")
    resolved_rule = resolved.get("rule_ref")
    if resolved_rule is None:
        # The immutable Expected instance may already declare the native rule.
        resolved_rule = entry_rule
    elif entry_rule is not None and entry_rule != resolved_rule:
        return None, "insufficient", "expected_rule_mismatch"

    resolved_baseline = resolved.get("baseline_ref")
    expected_source = entry.get("source_ref")
    if not isinstance(expected_source, dict):
        return None, "unknown", "expected_source_unproven"
    resolved_source = resolved.get("source_ref")
    if not isinstance(resolved_source, dict):
        return None, "unknown", "expected_source_unproven"
    if expected_source.get("snapshot") != resolved_source.get("snapshot"):
        return None, "insufficient", "expected_source_snapshot_mismatch"
    for key in ("declared_target_tree", "head_commit", "index_tree"):
        if expected_source.get(key) is not None and expected_source.get(
            key
        ) != resolved_source.get(key):
            return None, "insufficient", f"expected_source_{key}_mismatch"
    exp_scope_set = set(expected_source.get("verified_input_scope") or ())
    res_scope_set = set(resolved_source.get("verified_input_scope") or ())
    raw_deleted = resolved.get("verified_deleted_scope")
    verified_absent = set()
    if raw_deleted is not None:
        try:
            deleted_list = _verified_deleted_paths(
                raw_deleted, "resolution_deleted_scope_invalid"
            )
        except ReconciliationError as error:
            return None, "insufficient", error.code
        if (
            expected_source.get("scope_kind") != "changed_paths"
            or not _in_str_set(
                resolved_source.get("scope_kind"),
                {"check_input_closure", "full_input_closure"},
            )
            or not _in_str_set(
                resolved_source.get("binding_status"),
                {"byte_tree", "content_digest"},
            )
        ):
            return None, "insufficient", "resolution_deleted_scope_unproven"
        verified_absent = set(deleted_list)
        if verified_absent & res_scope_set:
            return None, "insufficient", "resolution_deleted_scope_contradicted"
    uncovered = exp_scope_set - res_scope_set
    if uncovered - verified_absent:
        return None, "insufficient", "expected_input_scope_uncovered"
    covered_exp_scope = exp_scope_set - verified_absent
    if expected_source.get("content_digest") is not None:
        exp_digest = expected_source["content_digest"]
        res_digest = resolved_source.get("content_digest")
        expanded_closure = (
            expected_source.get("scope_kind") == "changed_paths"
            and _in_str_set(
                resolved_source.get("scope_kind"),
                {"check_input_closure", "full_input_closure"},
            )
            and (
                covered_exp_scope < res_scope_set
                or (bool(verified_absent) and covered_exp_scope <= res_scope_set)
            )
        )
        if exp_digest != res_digest and not (
            expanded_closure
            and resolved.get("changed_paths_content_digest") == exp_digest
        ):
            return None, "insufficient", "expected_source_content_digest_mismatch"

    # The immutable Expected input constraints are a floor. Resolution may add
    # native input evidence, but it may never drop or shrink an expected input.
    expected_inputs = list(entry.get("input_refs") or ())
    resolved_inputs = resolved.get("input_refs")
    if resolved_inputs is not None:
        if not isinstance(resolved_inputs, list):
            return None, "unknown", "expected_input_refs_invalid"
        missing_inputs = [ref for ref in expected_inputs if ref not in resolved_inputs]
        if missing_inputs:
            return None, "insufficient", "expected_inputs_reduced"
        merged_inputs = list(expected_inputs)
        for ref in resolved_inputs:
            if ref not in merged_inputs:
                merged_inputs.append(ref)
    else:
        merged_inputs = list(expected_inputs)

    expected_baseline = entry.get("baseline_ref")
    if isinstance(expected_baseline, dict):
        base_commit = expected_baseline.get("base_commit")
        if check_contract.is_unborn_index_baseline(expected_baseline):
            if resolved_baseline is None:
                return None, "unknown", "expected_baseline_unresolved"
            if resolved_baseline != expected_baseline:
                return None, "insufficient", "expected_baseline_mismatch"
        elif base_commit is not None:
            if resolved_baseline is None:
                # The immutable Expected baseline stays authoritative when the
                # resolution supplies no competing comparison envelope.
                resolved_baseline = {"base_commit": base_commit}
            elif (
                not isinstance(resolved_baseline, dict)
                or resolved_baseline.get("base_commit") != base_commit
            ):
                return None, "insufficient", "expected_baseline_mismatch"
        elif _in_str_set(
            expected_baseline.get("baseline_status"),
            {
                "unknown",
                "old_object_unavailable",
                "policy",
            },
        ) or expected_baseline.get("raw_before") in (None, ""):
            return None, "unknown", "expected_baseline_unresolved"

    if resolved_rule is None:
        return None, "unknown", "expected_rule_unproven"

    strict = {
        "check_id": entry["check_id"],
        "definition_version": entry["definition_version"],
        "rule_ref": resolved_rule,
        "source_ref": resolved_source,
    }
    if expected_profile is not None:
        strict["profile_ref"] = expected_profile
    if merged_inputs:
        strict["input_refs"] = merged_inputs
    if resolved_baseline is not None:
        strict["baseline_ref"] = resolved_baseline
    for key in ("coverage", "coverage_by_requirement", "phase"):
        if resolved.get(key) is not None:
            strict[key] = resolved[key]
    if entry.get("comparison"):
        strict["comparison"] = entry["comparison"]
    try:
        check_contract.validate_expected_instance(strict)
    except check_contract.CheckContractError as error:
        return None, "unknown", error.code
    return strict, "matched", None


def _resolve_expected(entry, resolution):
    """Build the strict #52 Expected instance from separately sourced evidence.

    Returns ``(strict_expected, status, reason, evidence_refs)``. ``status`` is
    ``unknown`` when authoritative evidence is absent and ``insufficient`` when
    the resolved identity conflicts with the immutable Expected instance.
    """
    if resolution is None:
        return None, "unknown", "resolution_missing", {}
    res_status = resolution.get("resolution_status")
    if res_status in {"unverified", "insufficient", "contradicted"}:
        reason = resolution.get("reason")
        if not isinstance(reason, str) or not reason:
            reason = (
                "resolution_evidence_missing"
                if res_status == "unverified"
                else "resolution_source_contradicted"
            )
        mapped = "unknown" if res_status == "unverified" else "insufficient"
        return None, mapped, reason, {}
    evidence = {}
    for key in ("rule_source_ref", "source_receipt_ref"):
        if resolution.get(key) is None:
            return None, "unknown", "resolution_evidence_missing", evidence
        evidence[key] = resolution[key]

    resolved_baseline = resolution.get("baseline_ref")
    if resolved_baseline is not None:
        if resolution.get("baseline_source_ref") is None:
            return None, "unknown", "resolution_evidence_missing", evidence
        evidence["baseline_source_ref"] = resolution["baseline_source_ref"]

    strict, status, reason = derive_strict_expected(entry, resolution)
    return strict, status, reason, evidence


def job_attribution_problem(
    instance,
    *,
    job_receipt=None,
    report_invocation_ref=None,
    scope=None,
    invocation_ref=None,
):
    """Evaluate R1 Job/Attempt attribution against current Expected scope & routing.

    Shared by R1 reconciliation (``index_qualified_observations``) and T1
    evidence admission (``admission._authenticate_evidence``) so both layers
    enforce identical invocation, event, scope, and expected-set binding.
    """
    inst = instance if isinstance(instance, dict) else {}
    expected_inv = (
        invocation_ref if invocation_ref is not None else inst.get("invocation_ref")
    )
    if (
        invocation_ref is not None
        and inst.get("invocation_ref") is not None
        and inst["invocation_ref"] != invocation_ref
    ):
        return "job_invocation_mismatch"
    if isinstance(job_receipt, dict):
        if expected_inv is not None:
            rec_inv = job_receipt.get("invocation_ref")
            if rec_inv is None:
                return "job_invocation_unproven"
            if rec_inv != expected_inv:
                return "job_invocation_mismatch"
            if scope is not None:
                if job_receipt.get("event_ref") is None:
                    return "job_event_unproven"
                if job_receipt.get("scope_id") is None:
                    return "job_scope_unproven"
                if job_receipt.get("expected_set_ref") is None:
                    return "job_expected_set_unproven"
        if scope is not None:
            if (
                job_receipt.get("event_ref") is not None
                and job_receipt["event_ref"] != scope["event_ref"]
            ):
                return "job_event_mismatch"
            if (
                job_receipt.get("scope_id") is not None
                and job_receipt["scope_id"] != scope["scope_id"]
            ):
                return "job_scope_mismatch"
            if (
                job_receipt.get("expected_set_ref") is not None
                and job_receipt["expected_set_ref"] != scope["expected_set_ref"]
            ):
                return "job_expected_set_mismatch"
    if scope is not None:
        if (
            inst.get("event_ref") is not None
            and inst["event_ref"] != scope["event_ref"]
        ):
            return "job_event_mismatch"
        if inst.get("scope_id") is not None and inst["scope_id"] != scope["scope_id"]:
            return "job_scope_mismatch"
    if (
        report_invocation_ref is not None
        and expected_inv is not None
        and report_invocation_ref != expected_inv
    ):
        return "job_invocation_mismatch"
    return None


def routing_instance_observation_problem(
    instance,
    *,
    runner_ref=None,
    report_ref=None,
    job_receipt=None,
    report_invocation_ref=None,
    scope=None,
    invocation_ref=None,
):
    """Verify one observation or raw evidence binding against a declared routing instance.

    Shared by R1 observation qualification and T1 evidence/prerequisite admission
    so both layers enforce identical explicit ``runner_ref``, ``report_ref``,
    and invocation/event/scope/expected-set attribution constraints.
    """
    if isinstance(instance, dict):
        if (
            instance.get("runner_ref") is not None
            and runner_ref != instance["runner_ref"]
        ):
            return "job_runner_mismatch"
        if (
            instance.get("report_ref") is not None
            and report_ref != instance["report_ref"]
        ):
            return "job_report_mismatch"
    return job_attribution_problem(
        instance,
        job_receipt=job_receipt,
        report_invocation_ref=report_invocation_ref,
        scope=scope,
        invocation_ref=invocation_ref,
    )


def _attribution_problem(instance, observation, *, scope=None, invocation_ref=None):
    return job_attribution_problem(
        instance,
        job_receipt=observation.get("job_receipt"),
        report_invocation_ref=observation.get("report_invocation_ref"),
        scope=scope,
        invocation_ref=invocation_ref,
    )


def index_qualified_observations(
    entry,
    instances,
    observations_by_identity,
    job_refs,
    inactive_identities=(),
    *,
    scope=None,
    invocation_ref=None,
):
    """Qualify bound observations per full occurrence key before witness selection.

    Implements IP08.R1 / X10: each observation occurrence is qualified by
    ``(job_ref, run_ref, attempt_ref, report_sha256, result_id)`` before
    deduplicating qualified candidates by ``result_id``, so a report-rejected
    occurrence on one Job never swallows an independent valid occurrence of
    the same Result on another eligible Job.
    """
    candidates = []
    version_mismatch = []
    report_rejected = []
    problems = []
    observed_identities = set()
    seen_occurrences = set()
    for instance in instances:
        key = _instance_key(instance)
        observation = observations_by_identity.get(key)
        if observation is None:
            continue
        observed_identities.add(key)
        if (
            instance.get("runner_ref") is not None
            and observation.get("runner_ref") != instance["runner_ref"]
        ):
            problems.append(
                {
                    "reason": "job_runner_mismatch",
                    "job_ref": instance["job_ref"],
                    "run_ref": instance["run_ref"],
                    "attempt_ref": instance["attempt_ref"],
                    "observed_runner_ref": observation.get("runner_ref"),
                }
            )
            continue
        if (
            instance.get("report_ref") is not None
            and observation.get("report_ref") != instance["report_ref"]
        ):
            problems.append(
                {
                    "reason": "job_report_mismatch",
                    "job_ref": instance["job_ref"],
                    "run_ref": instance["run_ref"],
                    "attempt_ref": instance["attempt_ref"],
                    "observed_report_ref": observation.get("report_ref"),
                }
            )
            continue
        if observation["native_results"] and not observation["identity_complete"]:
            problems.append(
                {
                    "reason": (
                        "job_attribution_unproven"
                        if not observation["attribution_verified"]
                        else "job_execution_identity_unproven"
                    ),
                    "job_ref": instance["job_ref"],
                    "run_ref": instance["run_ref"],
                    "attempt_ref": instance["attempt_ref"],
                }
            )
            continue
        attr_problem = _attribution_problem(
            instance, observation, scope=scope, invocation_ref=invocation_ref
        )
        if attr_problem is not None:
            problems.append(
                {
                    "reason": attr_problem,
                    "job_ref": instance["job_ref"],
                    "run_ref": instance["run_ref"],
                    "attempt_ref": instance["attempt_ref"],
                }
            )
            continue
        rejections = observation.get("report_rejections") or {}
        obs_report_sha = (
            observation["report_ref"].get("sha256")
            if isinstance(observation.get("report_ref"), dict)
            else None
        )
        for result in observation["native_results"]:
            check = result["check"]
            if check["check_id"] != entry["check_id"]:
                continue
            if check["definition_version"] != entry["definition_version"]:
                version_mismatch.append((result, observation))
                continue
            rid = result["result_id"]
            occurrence_key = (
                observation["job_ref"],
                observation["run_ref"],
                observation["attempt_ref"],
                obs_report_sha,
                rid,
            )
            if occurrence_key in seen_occurrences:
                continue
            seen_occurrences.add(occurrence_key)
            rejection_reason = rejections.get(rid)
            if rejection_reason is not None:
                report_rejected.append((result, observation, rejection_reason))
                continue
            candidates.append((result, observation))

    for observation in observations_by_identity.values():
        if _observation_key(observation) in observed_identities:
            continue
        if _observation_key(observation) in inactive_identities:
            continue
        if observation["job_ref"] not in job_refs:
            continue
        if observation["native_results"] and not observation["identity_complete"]:
            problems.append(
                {
                    "reason": (
                        "job_attribution_unproven"
                        if not observation["attribution_verified"]
                        else "job_execution_identity_unproven"
                    ),
                    "job_ref": observation["job_ref"],
                    "run_ref": observation.get("run_ref"),
                    "attempt_ref": observation.get("attempt_ref"),
                }
            )
    return candidates, version_mismatch, report_rejected, problems


_candidate_results = index_qualified_observations


def _object_mismatch(result, strict):
    check = result["check"]
    if check.get("rule_ref") != strict.get("rule_ref"):
        return "rule_mismatch"
    if result.get("source_ref") != strict.get("source_ref"):
        return "source_mismatch"
    if result.get("baseline_ref") != strict.get("baseline_ref"):
        return "baseline_mismatch"
    if "phase" in strict and result.get("phase") != strict.get("phase"):
        return "phase_mismatch"
    return None


def evaluate_candidates(strict_expected, candidates, *, eligible_statuses=None):
    """Call #52 exactly once for the identity-qualified candidate group."""
    if not candidates:
        return None, "native_result_missing"
    try:
        return (
            check_contract.evaluate_expected_satisfaction(
                candidates,
                strict_expected,
                eligible_statuses=eligible_statuses,
            ),
            None,
        )
    except check_contract.CheckContractError as error:
        return None, error.code


_evaluate_candidates = evaluate_candidates


def _native_status(results):
    statuses = {item["status"] for item in results}
    for value in ("passed", "failed", "advisory", "not_executed", "not_applicable"):
        if value in statuses:
            return value
    return "unknown" if statuses else None


def _result_evidence(result, observation):
    """Compact observed/native evidence reference; never a second Result copy."""
    receipt = observation.get("job_receipt")
    return {
        "result_id": result["result_id"],
        "result_instance": result.get("result_instance"),
        "status": result["status"],
        "result_origin": result["result_origin"],
        "native_exit_code": result.get("native_exit_code"),
        "tool": result.get("tool"),
        "job_ref": observation["job_ref"],
        "run_ref": observation["run_ref"],
        "attempt_ref": observation["attempt_ref"],
        "runner_ref": observation["runner_ref"],
        "report_ref": observation["report_ref"],
        "job_receipt_ref": _digest(receipt) if receipt is not None else None,
    }


def _routing_entry(entry, binding):
    if binding is None or binding["mapping_status"] == "unrouted":
        return "unrouted", "routing_unrouted", [], binding
    if binding["mapping_status"] in {"filtered", "not_configured", "skipped"}:
        return (
            "missing",
            f"job_{binding['mapping_status']}",
            list(binding["job_refs"]),
            binding,
        )
    if binding["mapping_status"] == "unknown":
        return (
            "unknown",
            binding.get("reason") or "routing_unknown",
            list(binding["job_refs"]),
            binding,
        )
    return None, None, list(binding["job_refs"]), binding


def _unsatisfied_status(reasons):
    if any(
        reason in {"baseline_rule_unresolved", "rule_condition_unresolved"}
        for reason in reasons
    ):
        return "unknown"
    return "insufficient"


def _observation_sort_key(observation):
    receipt = observation.get("job_receipt")
    return (
        observation.get("job_ref") or "",
        observation.get("run_ref") or "",
        observation.get("attempt_ref") or "",
        (observation.get("report_ref") or {}).get("sha256") or "",
        _digest(receipt) if receipt is not None else "",
    )


def _set_observed_evidence(output, primary_pairs, fallback_pairs=()):
    observed = []
    observed_seen = set()
    for res, obs in primary_pairs:
        rid = res["result_id"]
        if rid not in observed_seen:
            observed_seen.add(rid)
            observed.append((res, obs))
    for res, obs in fallback_pairs:
        rid = res["result_id"]
        if rid not in observed_seen:
            observed_seen.add(rid)
            observed.append((res, obs))
    output["observed_result_ids"] = [result["result_id"] for result, _ in observed]
    output["observed_results"] = [
        _result_evidence(result, observation) for result, observation in observed
    ]
    output["native_status"] = _native_status([result for result, _ in observed])


def _sort_rejected_results(rejected):
    rejected.sort(
        key=lambda item: (
            item.get("job_ref") or "",
            item.get("run_ref") or "",
            item.get("attempt_ref") or "",
            item.get("result_id") or "",
            item.get("reason") or "",
        )
    )


def _evaluate_attempt_qualification(instances):
    """Evaluate whole-group attempt eligibility for one routed Expected entry.

    Shared by R1 production (``_reconcile_entry``) and independent receipt
    validation (``validate_receipt``) so both apply identical activation rules.
    """
    if not instances:
        return "job_activation_identity_missing", [], []
    eligibility = {instance["attempt_eligibility"] for instance in instances}
    if "unknown" in eligibility:
        return "effective_attempt_unqualified", [], []
    eligible_instances = [
        instance
        for instance in instances
        if instance["attempt_eligibility"] == "eligible"
    ]
    inactive_instances = [
        instance
        for instance in instances
        if instance["attempt_eligibility"] != "eligible"
    ]
    if not eligible_instances:
        return "effective_attempt_unqualified", [], []
    if len({instance["job_ref"] for instance in eligible_instances}) != len(
        eligible_instances
    ):
        return "multiple_eligible_attempts", [], []
    return None, eligible_instances, inactive_instances


def _reconcile_entry(
    entry,
    binding,
    resolution,
    observations_by_identity,
    *,
    scope=None,
    invocation_ref=None,
    terminal_binding=None,
    eligible_statuses=None,
):
    output = {
        "expected_check_ref": entry["expected_check_ref"],
        "name": entry.get("name"),
        "check_id": entry.get("check_id"),
        "definition_version": entry.get("definition_version"),
        "applicability": entry["applicability"],
        "job_refs": [],
        "job_instances": [],
        "inactive_attempts": [],
        "mapping_status": "unrouted",
        "scheduler_ref": None,
        "effective_config_ref": None,
        "routing_reason": None,
        "binding_status": "unknown",
        "reason": None,
        "observed_result_ids": [],
        "observed_results": [],
        "selected_result_ids": [],
        "selected_results": [],
        "rejected_results": [],
        "rejected_observations": [],
        "native_status": None,
        "resolved_expected": None,
        "resolved_expected_ref": None,
        "evidence_refs": {},
        "native_satisfaction": None,
        "unknown_fields": [],
    }
    applicability = entry["applicability"]
    application_status = applicability.get("status")
    if _in_str_set(application_status, _NOT_APPLICABLE_STATUSES):
        output.update(
            binding_status="not_applicable",
            reason=applicability.get("reason") or "not_applicable",
        )
        return output
    if entry.get("definition_status") != "resolved" or entry.get("check_id") is None:
        output.update(
            binding_status="unknown",
            reason="check_definition_unresolved",
            unknown_fields=_unknown_fields("check_definition_unresolved"),
        )
        return output
    if not _in_str_set(application_status, _RECONCILABLE_APPLICABILITY):
        if not terminal_applicability_authorized(entry, terminal_binding):
            output.update(
                binding_status="unknown",
                reason="applicability_unknown",
                unknown_fields=_unknown_fields("applicability_unknown"),
            )
            return output
        assert terminal_binding is not None
        output["terminal_binding_ref"] = terminal_binding["binding_ref"]
    if binding is not None:
        output.update(
            scheduler_ref=binding.get("scheduler_ref"),
            effective_config_ref=binding.get("effective_config_ref"),
            routing_reason=binding.get("reason"),
        )
    status, reason, job_refs, binding = _routing_entry(entry, binding)
    output["job_refs"] = job_refs
    output["mapping_status"] = (
        binding["mapping_status"] if binding is not None else "unrouted"
    )
    instances = (binding.get("job_instances") or []) if binding is not None else []
    output["job_instances"] = [
        {**instance, "observed": _instance_key(instance) in observations_by_identity}
        for instance in instances
    ]
    if status is not None:
        output.update(
            binding_status=status,
            reason=reason,
            unknown_fields=_unknown_fields(reason) if status == "unknown" else [],
        )
        return output
    qual_problem, eligible_instances, inactive_instances = (
        _evaluate_attempt_qualification(instances)
    )
    if qual_problem is not None:
        output.update(
            binding_status="unknown",
            reason=qual_problem,
            unknown_fields=_unknown_fields(qual_problem),
        )
        return output
    inactive_identities = set()
    for instance in inactive_instances:
        key = _instance_key(instance)
        inactive_identities.add(key)
        observation = observations_by_identity.get(key)
        output["inactive_attempts"].append(
            {
                "job_ref": instance["job_ref"],
                "run_ref": instance["run_ref"],
                "attempt_ref": instance["attempt_ref"],
                "attempt_eligibility": instance["attempt_eligibility"],
                "observed": observation is not None,
                "result_ids": (
                    [result["result_id"] for result in observation["native_results"]]
                    if observation is not None
                    else []
                ),
            }
        )

    candidates, version_mismatch, report_rejected, problems = (
        index_qualified_observations(
            entry,
            eligible_instances,
            observations_by_identity,
            set(job_refs),
            inactive_identities,
            scope=scope,
            invocation_ref=invocation_ref,
        )
    )
    candidates.sort(
        key=lambda pair: (pair[0]["result_id"], _observation_sort_key(pair[1]))
    )
    version_mismatch.sort(
        key=lambda pair: (pair[0]["result_id"], _observation_sort_key(pair[1]))
    )
    report_rejected.sort(
        key=lambda triple: (
            triple[0]["result_id"],
            _observation_sort_key(triple[1]),
            triple[2],
        )
    )
    fallback_unqualified = [
        *version_mismatch,
        *((res, obs) for res, obs, _ in report_rejected),
    ]
    _set_observed_evidence(output, candidates, fallback_unqualified)
    for result, observation, rej_reason in report_rejected:
        output["rejected_results"].append(
            {
                "result_id": result["result_id"],
                "reason": rej_reason,
                "job_ref": observation["job_ref"],
                "run_ref": observation["run_ref"],
                "attempt_ref": observation["attempt_ref"],
            }
        )
    _sort_rejected_results(output["rejected_results"])
    output["rejected_observations"] = list(problems)
    if not candidates:
        if problems:
            first_reason = problems[0]["reason"]
            if any(
                item["reason"]
                in {
                    "job_runner_mismatch",
                    "job_report_mismatch",
                    "job_invocation_mismatch",
                    "job_event_mismatch",
                    "job_scope_mismatch",
                    "job_expected_set_mismatch",
                }
                for item in problems
            ):
                reason = (
                    first_reason
                    if first_reason
                    in {
                        "job_invocation_mismatch",
                        "job_event_mismatch",
                        "job_scope_mismatch",
                        "job_expected_set_mismatch",
                    }
                    else "job_execution_identity_mismatch"
                )
            else:
                reason = first_reason
            output.update(
                binding_status="unknown",
                reason=reason,
                unknown_fields=_unknown_fields(reason),
            )
        elif report_rejected:
            output.update(
                binding_status="insufficient",
                reason=report_rejected[0][2],
            )
        elif version_mismatch:
            output.update(
                binding_status="insufficient",
                reason="definition_version_mismatch",
            )
        else:
            output.update(binding_status="missing", reason="native_result_missing")
        return output

    strict, resolved_status, resolution_reason, evidence = _resolve_expected(
        entry, resolution
    )
    output["evidence_refs"] = evidence
    if strict is None:
        output.update(
            binding_status=resolved_status,
            reason=resolution_reason,
            unknown_fields=(
                _unknown_fields(resolution_reason)
                if resolved_status == "unknown"
                else []
            ),
        )
        return output
    output["resolved_expected"] = strict
    output["resolved_expected_ref"] = _digest(strict)

    rejected_candidates = []
    attempt_bound = []
    attempt_rej_reasons = set()
    for result, observation in candidates:
        prod_problem = producer_execution_identity_problem(
            resolution,
            run_ref=observation.get("run_ref"),
            attempt_ref=observation.get("attempt_ref"),
        )
        if prod_problem is None:
            attempt_bound.append((result, observation))
            continue
        rejected_candidates.append((result, observation))
        attempt_rej_reasons.add(prod_problem)
        output["rejected_results"].append(
            {
                "result_id": result["result_id"],
                "reason": prod_problem,
                "job_ref": observation["job_ref"],
                "run_ref": observation.get("run_ref"),
                "attempt_ref": observation.get("attempt_ref"),
            }
        )
    if not attempt_bound:
        _set_observed_evidence(
            output, [], [*rejected_candidates, *fallback_unqualified]
        )
        _sort_rejected_results(output["rejected_results"])
        fail_reason = (
            "producer_handoff_attempt_mismatch"
            if "producer_handoff_attempt_mismatch" in attempt_rej_reasons
            else "producer_handoff_attempt_unverified"
        )
        fail_status = (
            "insufficient"
            if fail_reason == "producer_handoff_attempt_mismatch"
            else "unknown"
        )
        output.update(
            binding_status=fail_status,
            reason=fail_reason,
            unknown_fields=(
                _unknown_fields(fail_reason) if fail_status == "unknown" else []
            ),
        )
        return output
    candidates = attempt_bound

    expected_profile = entry.get("profile_ref")
    if expected_profile is not None:
        bound_candidates = []
        for result, observation in candidates:
            profile = result["check"].get("profile_ref")
            if profile == expected_profile:
                bound_candidates.append((result, observation))
                continue
            rejected_candidates.append((result, observation))
            output["rejected_results"].append(
                {
                    "result_id": result["result_id"],
                    "reason": (
                        "profile_binding_missing"
                        if profile is None
                        else "profile_mismatch"
                    ),
                    "job_ref": observation["job_ref"],
                    "run_ref": observation["run_ref"],
                    "attempt_ref": observation["attempt_ref"],
                }
            )
        if not bound_candidates:
            _set_observed_evidence(
                output, [], [*rejected_candidates, *fallback_unqualified]
            )
            _sort_rejected_results(output["rejected_results"])
            reasons = {item["reason"] for item in output["rejected_results"]}
            output.update(
                binding_status="unknown",
                reason=(
                    "expected_profile_binding_missing"
                    if "profile_binding_missing" in reasons
                    else "expected_profile_mismatch"
                ),
                unknown_fields=_unknown_fields("expected_profile_binding_missing"),
            )
            return output
        candidates = bound_candidates

    eligible = []
    for result, observation in candidates:
        reason = _object_mismatch(result, strict)
        if reason is None:
            eligible.append((result, observation))
            continue
        rejected_candidates.append((result, observation))
        output["rejected_results"].append(
            {
                "result_id": result["result_id"],
                "reason": reason,
                "job_ref": observation["job_ref"],
                "run_ref": observation["run_ref"],
                "attempt_ref": observation["attempt_ref"],
            }
        )
    _sort_rejected_results(output["rejected_results"])
    if not eligible:
        _set_observed_evidence(
            output, [], [*rejected_candidates, *fallback_unqualified]
        )
        output.update(
            binding_status="insufficient",
            reason="execution_object_mismatch",
        )
        return output

    eligible_by_id = {}
    for result, observation in eligible:
        eligible_by_id.setdefault(result["result_id"], []).append((result, observation))
    primary_eligible = [pairs[0] for pairs in eligible_by_id.values()]
    _set_observed_evidence(
        output, primary_eligible, [*rejected_candidates, *fallback_unqualified]
    )

    decision, error = evaluate_candidates(
        strict,
        [result for result, _ in primary_eligible],
        eligible_statuses=eligible_statuses,
    )
    if error is not None or decision is None:
        output.update(
            binding_status="unknown",
            reason=error or "native_satisfaction_missing",
            unknown_fields=["native_satisfaction"],
        )
        return output
    output["native_satisfaction"] = decision
    alternate_observations = [
        _result_evidence(result, observation)
        for rid in output["observed_result_ids"]
        if rid in eligible_by_id
        for result, observation in eligible_by_id[rid][1:]
    ]
    if alternate_observations:
        output["alternate_observations"] = alternate_observations
    if decision["status"] == "satisfied":
        selected_ids = list(decision.get("selected_result_ids") or ())
        output.update(
            binding_status="matched",
            reason="native_witness_satisfied",
            selected_result_ids=selected_ids,
            selected_results=[
                _result_evidence(*eligible_by_id[rid][0])
                for rid in selected_ids
                if rid in eligible_by_id
            ],
        )
        return output
    status = _unsatisfied_status([decision["reason"]])
    output.update(
        binding_status=status,
        reason=decision["reason"],
        unknown_fields=(
            _unknown_fields(decision["reason"]) if status == "unknown" else []
        ),
    )
    return output


def _unexpected_observations(observations, routing, reconciled_by_ref):
    identity_refs = {}
    job_name_refs = {}
    for ref, binding in routing.items():
        for instance in binding["job_instances"]:
            identity_refs.setdefault(_instance_key(instance), set()).add(ref)
            job_name_refs.setdefault(instance["job_ref"], set()).add(ref)
    unexpected = []
    for observation in observations:
        key = _observation_key(observation)
        refs = identity_refs.get(key)
        if not refs:
            if observation["native_results"] and not observation["identity_complete"]:
                reason = (
                    "job_attribution_unproven"
                    if not observation["attribution_verified"]
                    else "job_execution_identity_unproven"
                )
            elif observation["job_ref"] in job_name_refs:
                reason = "job_instance_not_activated"
            else:
                reason = "job_not_routed"
            for result in observation["native_results"]:
                unexpected.append(
                    {
                        "result_id": result["result_id"],
                        "job_ref": observation["job_ref"],
                        "run_ref": observation["run_ref"],
                        "attempt_ref": observation["attempt_ref"],
                        "check_id": result["check"]["check_id"],
                        "reason": reason,
                    }
                )
            continue
        for result in observation["native_results"]:
            check_id = result["check"]["check_id"]
            matches = [
                reconciled_by_ref[ref]
                for ref in refs
                if ref in reconciled_by_ref
                and reconciled_by_ref[ref]["check_id"] == check_id
            ]
            if not matches:
                reason = "result_check_not_expected"
            elif all(item["binding_status"] == "not_applicable" for item in matches):
                reason = "expected_not_applicable"
            else:
                continue
            unexpected.append(
                {
                    "result_id": result["result_id"],
                    "job_ref": observation["job_ref"],
                    "run_ref": observation["run_ref"],
                    "attempt_ref": observation["attempt_ref"],
                    "check_id": check_id,
                    "reason": reason,
                }
            )
    return unexpected


def _receipt_status(expected_status, entries, unexpected, unreconciled):
    eligible = [item for item in entries if item["binding_status"] != "not_applicable"]
    if not entries:
        if expected_status == "complete" and not unexpected and not unreconciled:
            return "matched"
        return "partial" if unexpected or unreconciled else "unknown"
    if not eligible:
        return (
            "matched"
            if expected_status == "complete" and not unexpected and not unreconciled
            else "partial"
        )
    statuses = {item["binding_status"] for item in eligible}
    if (
        expected_status == "complete"
        and statuses == {"matched"}
        and not unexpected
        and not unreconciled
    ):
        return "matched"
    if statuses == {"unrouted"}:
        return "unrouted"
    if statuses == {"unknown"}:
        return "unknown"
    return "partial"


def _receipt_aggregates(expected_status, entries, unexpected, duplicates):
    rejected_results = sum(len(item["rejected_results"]) for item in entries)
    rejected_observations = sum(len(item["rejected_observations"]) for item in entries)
    inactive_attempts = sum(len(item["inactive_attempts"]) for item in entries)
    unreconciled = len(unexpected) + rejected_results + rejected_observations
    summary = {
        "expected": len(entries),
        "matched": sum(item["binding_status"] == "matched" for item in entries),
        "missing": sum(item["binding_status"] == "missing" for item in entries),
        "insufficient": sum(
            item["binding_status"] == "insufficient" for item in entries
        ),
        "unknown": sum(item["binding_status"] == "unknown" for item in entries),
        "unrouted": sum(item["binding_status"] == "unrouted" for item in entries),
        "not_applicable": sum(
            item["binding_status"] == "not_applicable" for item in entries
        ),
        "unexpected": len(unexpected),
        "duplicate": len(duplicates),
        "rejected_results": rejected_results,
        "rejected_observations": rejected_observations,
        "inactive_attempts": inactive_attempts,
        "selected_results": len(
            {result_id for item in entries for result_id in item["selected_result_ids"]}
        ),
    }
    status = _receipt_status(expected_status, entries, unexpected, unreconciled)
    all_reconciled = unreconciled == 0
    return summary, unreconciled, all_reconciled, status


def reconcile_expected_results(
    expected,
    *,
    ref_scope_id=None,
    routing=(),
    resolutions=(),
    observations=(),
    invocation_ref=None,
    terminal_bindings=(),
    eligible_statuses=None,
):
    """Reconcile one immutable Expected scope with activated Jobs and results.

    ``expected`` is the #66-B projection (or, for a multi-ref Schema v2
    projection, select one child scope with ``ref_scope_id``). ``routing``
    carries activated Job identities, ``resolutions`` carries separately
    sourced rule/source/baseline evidence, ``observations`` carries genuine
    #52 Native Results under the exact Job/Run/Attempt/Report identity they came
    from, and optional ``terminal_bindings`` carries verified #52-D4 bindings
    for post-completion ``weaver_terminal``.

    ``eligible_statuses`` defaults to passed-only PASS witnesses. Local Hook
    settlement may pass ``LOCAL_SETTLEMENT_WITNESS_STATUSES`` so advisory
    findings remain non-blocking without rewriting native status or enlarging
    #63/#61 trusted PASS.

    The returned receipt is additive and versioned. It never rewrites the
    Expected projection and does not claim trusted evidence or Required status.
    """
    scope = _select_scope(expected, ref_scope_id)
    checks = _verify_scope(scope)
    expected_refs = {item["expected_check_ref"] for item in checks}
    bindings = _normalize_routing(routing, expected_refs)
    resolutions_by_ref = _normalize_resolutions(resolutions, expected_refs)
    terminal_by_ref = normalize_terminal_bindings(
        terminal_bindings, expected_refs, scope
    )
    normalized_observations, duplicates = _normalize_observations(observations)
    observations_by_identity = {
        _observation_key(item): item for item in normalized_observations
    }
    entries = [
        _reconcile_entry(
            entry,
            bindings.get(entry["expected_check_ref"]),
            resolutions_by_ref.get(entry["expected_check_ref"]),
            observations_by_identity,
            scope=scope,
            invocation_ref=invocation_ref,
            terminal_binding=terminal_by_ref.get(entry["expected_check_ref"]),
            eligible_statuses=eligible_statuses,
        )
        for entry in checks
    ]
    entries_by_ref = {item["expected_check_ref"]: item for item in entries}
    unexpected = _unexpected_observations(
        normalized_observations, bindings, entries_by_ref
    )
    summary, _unreconciled, all_reconciled, status = _receipt_aggregates(
        scope["status"], entries, unexpected, duplicates
    )
    limitations = [
        "trusted_evidence_not_admitted",
        "required_gate_not_evaluated",
        "expected_completeness_not_upgraded",
        "expected_projection_authority_not_reverified",
        "cross_run_reuse_requires_upstream_admission",
        "native_witness_selected_once_by_check_contract",
    ]
    payload = {
        "kind": RECONCILIATION_KIND,
        "schema_version": RECONCILIATION_VERSION,
        "expected_set_ref": scope.get("expected_set_ref"),
        "scope_id": scope.get("scope_id"),
        "expected_schema_version": scope["schema_version"],
        "expected_status": scope["status"],
        "expected_reason": scope.get("reason"),
        "expected_completeness": scope.get("consumer_completeness"),
        "expected_event_ref": scope["event_ref"],
        "expected_source_ref": scope["source_ref"],
        "ref": scope.get("ref") or None,
        "reconciled_scope": "declared_expected_instances",
        "all_observations_reconciled": all_reconciled,
        "status": status,
        "entries": entries,
        "unexpected": unexpected,
        "duplicate": duplicates,
        "summary": summary,
        "trusted": False,
        "required": False,
        "evidence_admission": "not_evaluated",
        "required_gate": "not_evaluated",
        "limitations": limitations,
    }
    if invocation_ref is not None:
        payload["expected_invocation_ref"] = _text(
            invocation_ref, "expected_invocation_ref_invalid"
        )
    payload["receipt_ref"] = _digest(payload)
    return payload


def hook_exit_code(receipts):
    """Return the local exit for the receipts covering one Hook Invocation.

    Callers supply the full set of scope receipts. Success requires complete
    Expected enumeration and reconciled observations in every scope.
    """
    if not isinstance(receipts, list) or not receipts:
        return 1
    for receipt in receipts:
        if not isinstance(receipt, dict):
            return 1
        if (
            receipt.get("status") != "matched"
            or receipt.get("all_observations_reconciled") is not True
        ):
            return 1
        completeness = receipt.get("expected_completeness")
        closed = completeness in ("expected_domain_complete", "domain_complete_empty")
        if not (
            closed or (receipt.get("ref") is not None and completeness == "per_ref")
        ):
            return 1
        entries = receipt.get("entries")
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict)
            or entry.get("binding_status") not in ("matched", "not_applicable")
            for entry in entries
        ):
            return 1
    return 0


def _result_id_list(value, code, *, allow_empty=False):
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ReconciliationError(code)
    seen = set()
    for item in value:
        if not isinstance(item, str) or not item or item in seen:
            raise ReconciliationError(code)
        seen.add(item)
    return value


def _valid_occurrence_triple(item):
    """Return strict non-empty string ``(job_ref, run_ref, attempt_ref)`` or None."""
    if not isinstance(item, dict):
        return None
    job_ref = item.get("job_ref")
    run_ref = item.get("run_ref")
    attempt_ref = item.get("attempt_ref")
    if (
        type(job_ref) is not str
        or not job_ref.strip()
        or type(run_ref) is not str
        or not run_ref.strip()
        or type(attempt_ref) is not str
        or not attempt_ref.strip()
    ):
        return None
    return (job_ref, run_ref, attempt_ref)


def _validate_result_evidence_shape(item, *, require_complete=False):
    """Validate one observed/selected/alternate evidence row before hashing or binding."""
    if not isinstance(item, dict):
        raise ReconciliationError("receipt_result_evidence_invalid")
    rid = item.get("result_id")
    if type(rid) is not str or not rid.strip():
        raise ReconciliationError("receipt_result_evidence_invalid")
    report_ref = item.get("report_ref")
    if report_ref is not None:
        _report_ref(report_ref, "receipt_result_evidence_invalid")
    job_receipt_ref = item.get("job_receipt_ref")
    if job_receipt_ref is not None:
        _sha256_ref(job_receipt_ref, "receipt_result_evidence_invalid")
    for field in ("runner_ref", "status", "result_origin"):
        val = item.get(field)
        if val is not None and (type(val) is not str or not val.strip()):
            raise ReconciliationError("receipt_result_evidence_invalid")
    if require_complete:
        if _valid_occurrence_triple(item) is None:
            raise ReconciliationError("receipt_result_evidence_invalid")
        if (
            type(item.get("status")) is not str
            or not item["status"].strip()
            or type(item.get("result_origin")) is not str
            or not item["result_origin"].strip()
            or type(item.get("runner_ref")) is not str
            or not item["runner_ref"].strip()
            or report_ref is None
            or job_receipt_ref is None
        ):
            raise ReconciliationError("receipt_result_evidence_invalid")


def _validate_qualified_evidence_binding(
    item,
    *,
    observed_eligible_instances,
    observed_eligible_attempts,
    inactive_attempts,
    rejected_observation_attempts,
    rejected_entries,
    receipt_scope_id=None,
    receipt_event_ref=None,
    receipt_invocation_ref=None,
    selected_by_id=None,
    is_alternate=False,
):
    """Enforce identical observation/routing/rejection invariants on primary & alternate witnesses."""
    _validate_result_evidence_shape(item, require_complete=True)
    rid = item["result_id"]
    if selected_by_id is not None and rid in selected_by_id:
        if not _in_str_set(item.get("status"), {"passed", "advisory"}):
            raise ReconciliationError("receipt_selected_status_invalid")
        if is_alternate and (
            item.get("status") != selected_by_id[rid].get("status")
            or item.get("result_origin") != selected_by_id[rid].get("result_origin")
        ):
            raise ReconciliationError("receipt_result_evidence_mismatch")
    attempt_key = _valid_occurrence_triple(item)
    assert attempt_key is not None
    if attempt_key in inactive_attempts:
        raise ReconciliationError("receipt_selected_inactive_attempt")
    inst = observed_eligible_instances.get(attempt_key)
    if inst is None:
        raise ReconciliationError(
            "receipt_result_evidence_mismatch"
            if is_alternate
            else "receipt_selected_unqualified_attempt"
        )
    if attempt_key in rejected_observation_attempts:
        raise ReconciliationError("receipt_selected_rejected_conflict")
    if (
        inst.get("runner_ref") is not None
        and item.get("runner_ref") != inst["runner_ref"]
    ):
        raise ReconciliationError("receipt_selected_routing_mismatch")
    if (
        inst.get("report_ref") is not None
        and item.get("report_ref") != inst["report_ref"]
    ):
        raise ReconciliationError("receipt_selected_routing_mismatch")
    if (
        receipt_scope_id is not None
        and inst.get("scope_id") is not None
        and inst["scope_id"] != receipt_scope_id
    ):
        raise ReconciliationError("receipt_selected_routing_mismatch")
    if (
        receipt_event_ref is not None
        and inst.get("event_ref") is not None
        and inst["event_ref"] != receipt_event_ref
    ):
        raise ReconciliationError("receipt_selected_routing_mismatch")
    if (
        receipt_invocation_ref is not None
        and inst.get("invocation_ref") is not None
        and inst["invocation_ref"] != receipt_invocation_ref
    ):
        raise ReconciliationError("receipt_selected_routing_mismatch")
    if _is_rejected_occurrence(
        rid,
        item,
        rejected_entries,
        valid_observed_attempts=observed_eligible_attempts,
    ):
        raise ReconciliationError("receipt_selected_rejected_conflict")


def _is_rejected_occurrence(
    result_id, evidence_item, rejected_entries, *, valid_observed_attempts=None
):
    """Return True when ``result_id``'s observed/selected occurrence was rejected.

    Occurrence-scoped exclusions require a strict non-empty string
    ``(job_ref, run_ref, attempt_ref)`` triple that belongs to the entry's
    actually observed eligible ``job_instances`` and differs from the selected
    occurrence. Missing, empty, non-string, or nonexistent job attributions
    fail closed as conflicting (X10 / R1-rejection-identity).
    """
    occ = _valid_occurrence_triple(evidence_item)
    for item in rejected_entries:
        if not isinstance(item, dict) or item.get("result_id") != result_id:
            continue
        rej_triple = _valid_occurrence_triple(item)
        if rej_triple is None:
            return True
        if (
            valid_observed_attempts is not None
            and rej_triple not in valid_observed_attempts
        ):
            return True
        if occ is None or occ == rej_triple:
            return True
    return False


def _validate_satisfied_requirements(
    entry,
    satisfaction,
    resolved_expected,
    *,
    selected,
    observed_by_id,
    selected_by_id,
    rejected_entries,
    valid_observed_attempts=None,
):
    """Verify matched native_satisfaction and requirements[] consistency."""
    if (
        satisfaction.get("kind") != check_contract.SATISFACTION_KIND
        or type(satisfaction.get("schema_version")) is not int
        or satisfaction.get("schema_version") != check_contract.CONTRACT_VERSION
        or satisfaction.get("consumer_scope") != "supplied_expected_only"
    ):
        raise ReconciliationError("receipt_satisfaction_invalid")
    if (
        satisfaction.get("required") is not False
        or satisfaction.get("trusted") is not False
    ):
        raise ReconciliationError("receipt_satisfaction_authority_claimed")
    sat_result_ids = _result_id_list(
        satisfaction.get("result_ids"), "receipt_satisfaction_result_ids_invalid"
    )
    sat_result_ids_set = set(sat_result_ids)
    if any(
        _is_rejected_occurrence(
            rid,
            observed_by_id.get(rid),
            rejected_entries,
            valid_observed_attempts=valid_observed_attempts,
        )
        for rid in sat_result_ids
    ):
        raise ReconciliationError("receipt_satisfaction_rejected_conflict")
    if not sat_result_ids_set.issubset(observed_by_id) or not set(selected).issubset(
        sat_result_ids_set
    ):
        raise ReconciliationError("receipt_satisfaction_result_ids_mismatch")
    try:
        definition = check_contract._registered_definition(
            entry.get("check_id"), entry.get("definition_version")
        )
    except check_contract.CheckContractError:
        raise ReconciliationError("receipt_satisfaction_invalid") from None

    if definition.tool_requirements:
        if satisfaction.get("reason") != "all_requirements_satisfied":
            raise ReconciliationError("receipt_satisfaction_reason_invalid")
    elif len(selected) != 1:
        raise ReconciliationError("receipt_witness_mismatch")
    else:
        selected_status = selected_by_id[selected[0]].get("status")
        expected_reason = (
            "native_advisory" if selected_status == "advisory" else "native_pass"
        )
        if satisfaction.get("reason") != expected_reason:
            raise ReconciliationError("receipt_satisfaction_reason_invalid")
    if satisfaction.get("expected_failures_complete") is not False:
        raise ReconciliationError("receipt_satisfaction_expected_failures_invalid")

    reqs = satisfaction.get("requirements")
    if not isinstance(reqs, list):
        raise ReconciliationError("receipt_satisfaction_requirements_invalid")

    if not definition.tool_requirements:
        if reqs:
            raise ReconciliationError("receipt_satisfaction_requirements_mismatch")
        return

    rule = resolved_expected.get("rule_ref")
    if check_contract._unresolved_conditions(definition, rule=rule):
        raise ReconciliationError("receipt_satisfaction_rule_unresolved")
    expected_reqs = check_contract._requirement_order(
        check_contract._active_requirements(definition, rule=rule)
    )
    if not expected_reqs:
        raise ReconciliationError("receipt_satisfaction_requirements_mismatch")

    req_by_id = {}
    for item in reqs:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("requirement_id"), str)
            or not item.get("requirement_id")
        ):
            raise ReconciliationError("receipt_satisfaction_requirements_invalid")
        req_id = item["requirement_id"]
        if req_id in req_by_id:
            raise ReconciliationError("receipt_requirement_duplicate")
        req_by_id[req_id] = item

    expected_ids = [req.requirement_id for req in expected_reqs]
    if set(req_by_id) != set(expected_ids):
        raise ReconciliationError("receipt_satisfaction_requirements_mismatch")

    selected_set = set(selected)
    for req_def in expected_reqs:
        req_entry = req_by_id[req_def.requirement_id]
        if req_entry.get("status") != "satisfied":
            raise ReconciliationError("receipt_requirement_unsatisfied")
        sat_by = req_entry.get("satisfied_by")
        if not isinstance(sat_by, str) or not sat_by:
            raise ReconciliationError("receipt_requirement_witness_missing")
        if _is_rejected_occurrence(
            sat_by,
            selected_by_id.get(sat_by) or observed_by_id.get(sat_by),
            rejected_entries,
            valid_observed_attempts=valid_observed_attempts,
        ):
            raise ReconciliationError("receipt_selected_rejected_conflict")
        if sat_by not in selected_set or sat_by not in selected_by_id:
            raise ReconciliationError("receipt_requirement_witness_unselected")
        sel_item = selected_by_id[sat_by]
        expected_req_reason = (
            "native_advisory" if sel_item.get("status") == "advisory" else "native_pass"
        )
        if req_entry.get("reason") != expected_req_reason:
            raise ReconciliationError("receipt_requirement_reason_invalid")
        if req_entry.get("after") != list(req_def.after):
            raise ReconciliationError("receipt_requirement_structure_mismatch")
        expected_alts = [alt.access_id for alt in req_def.alternatives]
        if req_entry.get("alternatives") != expected_alts:
            raise ReconciliationError("receipt_requirement_structure_mismatch")
        req_observed = _result_id_list(
            req_entry.get("observed"), "receipt_requirement_observed_invalid"
        )
        req_observed_set = set(req_observed)
        if any(
            _is_rejected_occurrence(
                rid,
                observed_by_id.get(rid),
                rejected_entries,
                valid_observed_attempts=valid_observed_attempts,
            )
            for rid in req_observed
        ):
            raise ReconciliationError("receipt_requirement_rejected_conflict")
        if not req_observed_set.issubset(sat_result_ids_set):
            raise ReconciliationError("receipt_requirement_observed_mismatch")
        if sat_by not in req_observed_set:
            raise ReconciliationError("receipt_requirement_witness_unobserved")
        if not check_contract._result_matches_requirement(req_def, sel_item):
            raise ReconciliationError("receipt_requirement_tool_mismatch")
        expected_req_observed = [
            rid
            for rid in sat_result_ids
            if check_contract._result_matches_requirement(req_def, observed_by_id[rid])
        ]
        if req_observed != expected_req_observed:
            raise ReconciliationError("receipt_requirement_observed_mismatch")
        for pred_id in req_def.after:
            pred_entry = req_by_id.get(pred_id)
            if (
                not isinstance(pred_entry, dict)
                or pred_entry.get("status") != "satisfied"
                or pred_entry.get("satisfied_by") == sat_by
            ):
                raise ReconciliationError("receipt_requirement_prerequisite_invalid")

    if [req_by_id[req_id]["satisfied_by"] for req_id in expected_ids] != selected:
        raise ReconciliationError("receipt_witness_mismatch")


def validate_receipt(receipt):
    """Validate the receipt shape and recompute its immutable reference."""
    if not isinstance(receipt, dict):
        raise ReconciliationError("receipt_invalid")
    if receipt.get("kind") != RECONCILIATION_KIND:
        raise ReconciliationError("receipt_kind_invalid")
    if (
        type(receipt.get("schema_version")) is not int
        or receipt.get("schema_version") != RECONCILIATION_VERSION
    ):
        raise ReconciliationError("receipt_schema_unsupported")
    _sha256_ref(receipt.get("expected_set_ref"), "receipt_expected_set_ref_invalid")
    receipt_scope_id = _sha256_ref(receipt.get("scope_id"), "receipt_scope_id_invalid")
    receipt_event_ref = receipt.get("expected_event_ref")
    if not isinstance(receipt_event_ref, dict):
        raise ReconciliationError("receipt_scope_invalid")
    receipt_invocation_ref = receipt.get("expected_invocation_ref")
    if receipt_invocation_ref is not None and (
        type(receipt_invocation_ref) is not str or not receipt_invocation_ref.strip()
    ):
        raise ReconciliationError("receipt_expected_invocation_ref_invalid")
    if not _in_str_set(receipt.get("status"), RECEIPT_STATUSES):
        raise ReconciliationError("receipt_status_invalid")
    if receipt.get("trusted") is not False or receipt.get("required") is not False:
        raise ReconciliationError("receipt_authority_claimed")
    if receipt.get("evidence_admission") != "not_evaluated":
        raise ReconciliationError("receipt_authority_claimed")
    if receipt.get("required_gate") != "not_evaluated":
        raise ReconciliationError("receipt_authority_claimed")
    if receipt.get("reconciled_scope") != "declared_expected_instances":
        raise ReconciliationError("receipt_scope_invalid")
    if not isinstance(receipt.get("all_observations_reconciled"), bool):
        raise ReconciliationError("receipt_scope_invalid")
    entries = receipt.get("entries")
    if not isinstance(entries, list):
        raise ReconciliationError("receipt_entries_invalid")
    seen_expected_refs = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ReconciliationError("receipt_entries_invalid")
        expected_ref = _sha256_ref(
            entry.get("expected_check_ref"), "receipt_expected_check_ref_invalid"
        )
        if expected_ref in seen_expected_refs:
            raise ReconciliationError("receipt_expected_check_ref_duplicate")
        seen_expected_refs.add(expected_ref)
        if not _in_str_set(entry.get("binding_status"), ENTRY_STATUSES):
            raise ReconciliationError("receipt_entry_status_invalid")
        mapping_status = entry.get("mapping_status")
        if not _in_str_set(mapping_status, ROUTING_STATUSES):
            raise ReconciliationError("receipt_routing_invalid")
        raw_job_refs = entry.get("job_refs")
        if not isinstance(raw_job_refs, list):
            raise ReconciliationError("receipt_routing_invalid")
        job_ref_set = set()
        for job_ref in raw_job_refs:
            if (
                type(job_ref) is not str
                or not job_ref.strip()
                or job_ref in job_ref_set
            ):
                raise ReconciliationError("receipt_routing_invalid")
            job_ref_set.add(job_ref)
        if mapping_status == "routed" and not job_ref_set:
            raise ReconciliationError("receipt_routing_invalid")
        if mapping_status == "unrouted" and job_ref_set:
            raise ReconciliationError("receipt_routing_invalid")
        observed = _result_id_list(
            entry.get("observed_result_ids"),
            "receipt_result_ids_invalid",
            allow_empty=True,
        )
        selected = _result_id_list(
            entry.get("selected_result_ids"),
            "receipt_result_ids_invalid",
            allow_empty=True,
        )
        observed_set = set(observed)
        selected_set = set(selected)
        if any(item not in observed_set for item in selected):
            raise ReconciliationError("receipt_selected_not_observed")
        observed_results = entry.get("observed_results")
        selected_results = entry.get("selected_results")
        if not isinstance(observed_results, list) or not isinstance(
            selected_results, list
        ):
            raise ReconciliationError("receipt_result_evidence_invalid")
        if len(observed_results) != len(observed) or len(selected_results) != len(
            selected
        ):
            raise ReconciliationError("receipt_result_evidence_mismatch")
        observed_by_id = {}
        for item in observed_results:
            _validate_result_evidence_shape(item, require_complete=False)
            if item["result_id"] in observed_by_id:
                raise ReconciliationError("receipt_result_evidence_mismatch")
            observed_by_id[item["result_id"]] = item
        if set(observed_by_id) != observed_set:
            raise ReconciliationError("receipt_result_evidence_mismatch")
        selected_by_id = {}
        for item in selected_results:
            _validate_result_evidence_shape(item, require_complete=False)
            if (
                item["result_id"] in selected_by_id
                or observed_by_id.get(item["result_id"]) != item
            ):
                raise ReconciliationError("receipt_result_evidence_mismatch")
            selected_by_id[item["result_id"]] = item
        if set(selected_by_id) != selected_set:
            raise ReconciliationError("receipt_result_evidence_mismatch")
        job_instances = entry.get("job_instances")
        if not isinstance(job_instances, list):
            raise ReconciliationError("receipt_job_instances_invalid")
        validated_instances = []
        seen_instance_keys = set()
        observed_eligible_instances = {}
        for inst in job_instances:
            if (
                not isinstance(inst, dict)
                or type(inst.get("observed")) is not bool
                or not _in_str_set(
                    inst.get("attempt_eligibility"), ATTEMPT_ELIGIBILITY_STATUSES
                )
                or _valid_occurrence_triple(inst) is None
            ):
                raise ReconciliationError("receipt_job_instances_invalid")
            raw_inst = {k: v for k, v in inst.items() if k != "observed"}
            try:
                normalized_inst = _job_instance(raw_inst)
            except ReconciliationError as error:
                if error.code == "routing_attempt_qualification_missing":
                    raise ReconciliationError(
                        "receipt_job_instance_qualification_missing"
                    ) from None
                if error.code == "routing_attempt_qualification_invalid":
                    raise ReconciliationError(
                        "receipt_job_instance_qualification_invalid"
                    ) from None
                raise ReconciliationError("receipt_job_instances_invalid") from None
            for opt_str_field in ("runner_ref", "invocation_ref"):
                opt_val = normalized_inst.get(opt_str_field)
                if opt_val is not None and not opt_val.strip():
                    raise ReconciliationError("receipt_job_instances_invalid")
            if normalized_inst["job_ref"] not in job_ref_set:
                raise ReconciliationError("receipt_job_instance_unexpected")
            inst_triple = _instance_key(normalized_inst)
            if inst_triple in seen_instance_keys:
                raise ReconciliationError("receipt_job_instance_duplicate")
            seen_instance_keys.add(inst_triple)
            validated_instances.append(normalized_inst)
            if (
                normalized_inst["attempt_eligibility"] == "eligible"
                and inst["observed"] is True
            ):
                observed_eligible_instances[inst_triple] = normalized_inst
        qual_problem, _eligible_insts, _inactive_insts = (
            _evaluate_attempt_qualification(validated_instances)
        )
        observed_eligible_attempts = frozenset(observed_eligible_instances)
        for key in (
            "rejected_results",
            "rejected_observations",
            "inactive_attempts",
        ):
            if not isinstance(entry.get(key), list):
                raise ReconciliationError("receipt_rejected_evidence_invalid")
        inactive_attempts = set()
        for item in entry["inactive_attempts"]:
            if not isinstance(item, dict):
                raise ReconciliationError("receipt_rejected_evidence_invalid")
            triple = _valid_occurrence_triple(item)
            if triple is not None:
                inactive_attempts.add(triple)
        rejected_observation_attempts = set()
        for item in entry["rejected_observations"]:
            if not isinstance(item, dict):
                raise ReconciliationError("receipt_rejected_evidence_invalid")
            if type(item.get("reason")) is not str or not item["reason"].strip():
                raise ReconciliationError("receipt_rejected_evidence_invalid")
            triple = _valid_occurrence_triple(item)
            if triple is not None:
                rejected_observation_attempts.add(triple)
        if entry["binding_status"] == "matched" and not selected:
            raise ReconciliationError("receipt_entry_status_inconsistent")
        if entry["binding_status"] != "matched" and selected:
            raise ReconciliationError("receipt_entry_status_inconsistent")
        resolved_expected = entry.get("resolved_expected")
        resolved_ref = entry.get("resolved_expected_ref")
        if resolved_expected is not None:
            if (
                not isinstance(resolved_expected, dict)
                or _digest(resolved_expected) != resolved_ref
                or resolved_expected.get("check_id") != entry.get("check_id")
                or resolved_expected.get("definition_version")
                != entry.get("definition_version")
            ):
                raise ReconciliationError("receipt_resolved_expected_mismatch")
            try:
                check_contract.validate_expected_instance(resolved_expected)
            except check_contract.CheckContractError:
                raise ReconciliationError(
                    "receipt_resolved_expected_mismatch"
                ) from None
        elif resolved_ref is not None:
            raise ReconciliationError("receipt_resolved_expected_mismatch")
        satisfaction = entry.get("native_satisfaction")
        qual_receipt_errors = {
            "job_activation_identity_missing": "receipt_selected_unqualified_attempt",
            "effective_attempt_unqualified": "receipt_effective_attempt_unqualified",
            "multiple_eligible_attempts": "receipt_multiple_eligible_attempts",
        }
        if entry["binding_status"] == "matched":
            if mapping_status != "routed":
                raise ReconciliationError("receipt_entry_status_inconsistent")
            if qual_problem is not None:
                raise ReconciliationError(
                    qual_receipt_errors.get(qual_problem, f"receipt_{qual_problem}")
                )
            if resolved_expected is None or not resolved_ref:
                raise ReconciliationError("receipt_resolved_expected_missing")
            if (
                not isinstance(satisfaction, dict)
                or satisfaction.get("status") != "satisfied"
                or satisfaction.get("check_id") != entry.get("check_id")
                or satisfaction.get("definition_version")
                != entry.get("definition_version")
            ):
                raise ReconciliationError("receipt_satisfaction_invalid")
            raw_sat_selected = satisfaction.get("selected_result_ids")
            if not isinstance(raw_sat_selected, list) or raw_sat_selected != selected:
                raise ReconciliationError("receipt_witness_mismatch")
            rejected_entries = entry["rejected_results"]
            if any(
                _is_rejected_occurrence(
                    rid,
                    selected_by_id.get(rid),
                    rejected_entries,
                    valid_observed_attempts=observed_eligible_attempts,
                )
                for rid in selected
            ):
                raise ReconciliationError("receipt_selected_rejected_conflict")
            for item in selected_results:
                _validate_qualified_evidence_binding(
                    item,
                    observed_eligible_instances=observed_eligible_instances,
                    observed_eligible_attempts=observed_eligible_attempts,
                    inactive_attempts=inactive_attempts,
                    rejected_observation_attempts=rejected_observation_attempts,
                    rejected_entries=rejected_entries,
                    receipt_scope_id=receipt_scope_id,
                    receipt_event_ref=receipt_event_ref,
                    receipt_invocation_ref=receipt_invocation_ref,
                    selected_by_id=selected_by_id,
                    is_alternate=False,
                )
            _validate_satisfied_requirements(
                entry,
                satisfaction,
                resolved_expected,
                selected=selected,
                observed_by_id=observed_by_id,
                selected_by_id=selected_by_id,
                rejected_entries=rejected_entries,
                valid_observed_attempts=observed_eligible_attempts,
            )
        elif isinstance(satisfaction, dict):
            if satisfaction.get("status") == "satisfied":
                raise ReconciliationError("receipt_entry_status_inconsistent")
            if (
                satisfaction.get("required") is not False
                or satisfaction.get("trusted") is not False
            ):
                raise ReconciliationError("receipt_satisfaction_authority_claimed")
        if "alternate_observations" in entry:
            alt_obs = entry.get("alternate_observations")
            if not isinstance(alt_obs, list):
                raise ReconciliationError("receipt_result_evidence_invalid")
            if alt_obs:
                if mapping_status != "routed":
                    raise ReconciliationError("receipt_entry_status_inconsistent")
                if qual_problem is not None:
                    raise ReconciliationError(
                        qual_receipt_errors.get(qual_problem, f"receipt_{qual_problem}")
                    )
            seen_alt_keys = {
                (rid, triple)
                for rid, item in observed_by_id.items()
                if (triple := _valid_occurrence_triple(item)) is not None
            }
            for item in alt_obs:
                _validate_result_evidence_shape(item, require_complete=True)
                alt_rid = item["result_id"]
                alt_triple = _valid_occurrence_triple(item)
                assert alt_triple is not None
                if alt_rid not in observed_set:
                    raise ReconciliationError("receipt_result_evidence_mismatch")
                alt_key = (alt_rid, alt_triple)
                if alt_key in seen_alt_keys:
                    raise ReconciliationError("receipt_result_evidence_mismatch")
                seen_alt_keys.add(alt_key)
                _validate_qualified_evidence_binding(
                    item,
                    observed_eligible_instances=observed_eligible_instances,
                    observed_eligible_attempts=observed_eligible_attempts,
                    inactive_attempts=inactive_attempts,
                    rejected_observation_attempts=rejected_observation_attempts,
                    rejected_entries=entry["rejected_results"],
                    receipt_scope_id=receipt_scope_id,
                    receipt_event_ref=receipt_event_ref,
                    receipt_invocation_ref=receipt_invocation_ref,
                    selected_by_id=(
                        selected_by_id if entry["binding_status"] == "matched" else None
                    ),
                    is_alternate=True,
                )
        for rej in entry["rejected_results"]:
            if not isinstance(rej, dict):
                raise ReconciliationError("receipt_rejected_evidence_invalid")
            if (
                type(rej.get("result_id")) is not str
                or not rej["result_id"].strip()
                or type(rej.get("reason")) is not str
                or not rej["reason"].strip()
            ):
                raise ReconciliationError("receipt_rejected_evidence_invalid")
            if any(field in rej for field in ("job_ref", "run_ref", "attempt_ref")):
                rej_triple = _valid_occurrence_triple(rej)
                if rej_triple is None or rej_triple not in observed_eligible_attempts:
                    raise ReconciliationError("receipt_rejected_evidence_invalid")
    for key in ("unexpected", "duplicate"):
        if not isinstance(receipt.get(key), list):
            raise ReconciliationError("receipt_observations_invalid")
    for item in receipt["unexpected"]:
        if not isinstance(item, dict):
            raise ReconciliationError("receipt_observations_invalid")
    for item in receipt["duplicate"]:
        if (
            not isinstance(item, dict)
            or type(item.get("result_id")) is not str
            or not item["result_id"].strip()
            or not isinstance(item.get("observations"), list)
            or any(not isinstance(obs, dict) for obs in item["observations"])
        ):
            raise ReconciliationError("receipt_observations_invalid")
    expected_status = receipt.get("expected_status")
    if not _in_str_set(expected_status, expected_checks.STATUSES):
        raise ReconciliationError("receipt_expected_status_invalid")
    (
        expected_summary,
        _unreconciled,
        expected_all_reconciled,
        expected_receipt_status,
    ) = _receipt_aggregates(
        expected_status,
        entries,
        receipt["unexpected"],
        receipt["duplicate"],
    )
    if receipt.get("summary") != expected_summary:
        raise ReconciliationError("receipt_summary_mismatch")
    if receipt.get("all_observations_reconciled") != expected_all_reconciled:
        raise ReconciliationError("receipt_reconciliation_flag_mismatch")
    if receipt.get("status") != expected_receipt_status:
        raise ReconciliationError("receipt_status_mismatch")
    receipt_ref = receipt.get("receipt_ref")
    payload = {key: value for key, value in receipt.items() if key != "receipt_ref"}
    if _digest(payload) != _sha256_ref(receipt_ref, "receipt_ref_invalid"):
        raise ReconciliationError("receipt_ref_mismatch")
    return receipt
