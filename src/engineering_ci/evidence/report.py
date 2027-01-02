"""Shared native Check report attachment, pure report reducer and strict reader.

This module implements the IP07.B1/B3 evidence report boundary:

- ``_attach``, ``test_check``, ``weaver_check``: canonical native Check result
  attachment shared with ``native_producer``.
- ``reduce_report_facts`` & ``project_report_outcome``: one pure fact reducer
  consumed by both Host ``execution._finalize_report`` and Dagger
  ``plan_execution._aggregate``, preserving their compatible top-level exit
  projections without mutating child native results.
- ``validate_report_exit_projection`` & ``read_execution_report``: strict
  independent report and exit-code reader consumed by ``PlanExecution.enforce``
  and other read-only callers; never re-runs tools and never claims Admission or
  Required authority.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

from .. import check_contract, tool_assets, weaver_tool
from ..dependency import contract as dependency_contract
from ..identity import wire as identity_wire

REPORT_KIND: Final = "engineering-ci-execution-report"
REPORT_SCHEMA_VERSION: Final = 1
MAX_REPORT_BYTES: Final = 16 * 1024 * 1024

_VALID_CONTRACT_STATUSES: Final = frozenset({"valid", "not_started", "unobserved"})
_NON_BLOCKING_STATUSES: Final = frozenset({"passed", "advisory", "not_applicable"})
_FAILED_STATUSES: Final = frozenset({"failed", "error", "failure"})
_EXIT_INT_RE: Final = re.compile(r"^[+-]?\d+$")

ProjectionMode = Literal["host", "dagger"]


class ReportValidationError(ValueError):
    """Raised when an execution report or exit-code file violates wire rules."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        native_code: str | None = None,
    ) -> None:
        self.code = code
        self.native_code = native_code
        super().__init__(message or code)


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _canonical_digest(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


def _attach(
    item: dict[str, Any],
    definition: check_contract.CheckDefinition,
    results: list[dict[str, Any]],
    impl: Mapping[str, Any] | None,
) -> dict[str, Any]:
    unobserved = not results and item.get("status") == "unknown"
    item.update(
        check_id=definition.check_id,
        definition_version=definition.definition_version,
        check_version=definition.definition_version,
        verification_implementation=impl,
        native_results=results,
        execution_started=None if unobserved else bool(results),
        check_contract={
            "kind": check_contract.CHECK_CONTRACT_KIND,
            "schema_version": check_contract.CONTRACT_VERSION,
            "status": "unobserved"
            if unobserved
            else "valid"
            if results
            else "not_started",
        },
    )
    if results:
        item.update(
            native_result=results[-1],
            result_id=results[-1]["result_id"],
            result_origin=results[-1]["result_origin"],
            source_ref=results[-1]["source_ref"],
            native_satisfaction=check_contract.evaluate_check_satisfaction(
                definition, results
            ),
        )
    return item


def test_check(
    item: dict[str, Any],
    *,
    framework: str,
    targets: Sequence[str],
    observation: Mapping[str, Any],
    source: check_contract.SourceRef,
    context: Mapping[str, Any],
    impl: Mapping[str, Any] | None,
    origin: str = "dagger",
    artifact_prefix: str | None = "tests",
    generated_inputs: Sequence[Mapping[str, Any]] = (),
    plan_authorized: bool | None = None,
    binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe the one framework invocation which already produced ``item``."""
    definition = check_contract.definition_for(framework)
    if definition is None:
        raise check_contract.CheckContractError("result_check_unknown")
    if generated_inputs:
        item["generated_input_refs"] = list(generated_inputs)
    if plan_authorized is not None:
        item["plan_authorized"] = plan_authorized
    binding_map = binding or {}
    results: list[dict[str, Any]] = []
    item_status = item.get("status")
    if (
        type(item.get("exit_code")) is int
        and isinstance(item_status, str)
        and item_status in {"passed", "failed", "advisory"}
    ):
        access = "python/" + framework
        rule = binding_map.get("rule_ref") or check_contract.rule_ref(
            "selected-" + framework,
            1,
            digest=_canonical_digest(
                {"framework": framework, "targets": list(targets)}
            ),
        )
        source_ref = binding_map.get("source_ref")
        verified_closure = (
            isinstance(source_ref, dict)
            and source_ref.get("binding_status") == "byte_tree"
            and source_ref.get("scope_kind") == "full_input_closure"
            and bool(source_ref.get("content_digest"))
        )
        artifact_refs: list[str] = []
        if artifact_prefix:
            names = ["stdout.txt", "stderr.txt", "exit-code.txt"]
            if (observation.get("launch") or {}).get("status") == "completed":
                names.extend(("launch.json", "outer-exit-code.txt"))
            artifact_refs = [artifact_prefix + "/" + name for name in names]
        bound_target_refs = [
            {
                "kind": "bound_test_target",
                "raw": entry.get("raw"),
                "argument": entry.get("argument"),
                "is_module": bool(entry.get("is_module")),
                "target_kind": entry.get("kind"),
                "resolved_path": entry.get("resolved_path"),
                **(
                    {"generated_origin": entry["generated_origin"]}
                    if entry.get("generated_origin") is not None
                    else {}
                ),
            }
            for entry in (observation.get("bound_targets") or ())
            if isinstance(entry, dict)
        ]
        result = check_contract.native_result(
            definition,
            source=source_ref if isinstance(source_ref, dict) else source,
            status=item["status"],
            native_exit_code=item["exit_code"],
            result_origin=origin,
            runner_ref="execution:" + origin,
            result_instance=context["execution_ref"] + ":" + access,
            rule_ref=rule,
            baseline_ref=binding_map.get("baseline_ref"),
            profile_ref=binding_map.get("profile_ref"),
            tool=check_contract.tool_ref(
                access,
                executable=observation.get("executable"),
                version=observation.get("tool_version"),
            ),
            input_refs=list(
                binding_map.get(
                    "input_refs", [{"kind": "test_target", "path": t} for t in targets]
                )
            )
            + bound_target_refs
            + list(generated_inputs),
            artifact_refs=artifact_refs,
            evidence={
                "execution": context,
                "observation": observation,
                "verification_implementation": impl,
                **(
                    {}
                    if verified_closure
                    else {"source_limit": "input_closure_not_proven"}
                ),
            },
        )
        results.append(result)
    return _attach(item, definition, results, impl)


def weaver_check(
    raw: Mapping[str, Any],
    *,
    source: check_contract.SourceRef,
    context: Mapping[str, Any],
    impl: Mapping[str, Any] | None,
    source_directory: Mapping[str, Any] | None = None,
    generated_inputs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Map actual stage records, never synthesizing a native gate exit."""
    item = dict(raw)
    if generated_inputs:
        item["generated_input_refs"] = list(generated_inputs)
    definition = check_contract.definition_for(raw["name"])
    if definition is None:
        raise check_contract.CheckContractError("result_check_unknown")
    inputs = raw.get("inputs") or {}
    rule = None
    if inputs.get("config_sha256"):
        rule = check_contract.rule_ref(
            "weaver-config",
            1,
            digest=inputs["config_sha256"],
            baseline_required=raw.get("baseline_required"),
        )
    requirements = {r.requirement_id: r for r in definition.tool_requirements}
    results: list[dict[str, Any]] = []
    by_requirement: dict[str, dict[str, Any]] = {}
    pinned_weaver = tool_assets.ToolAssetRef(
        tool_id="weaver",
        tool_id_source="eci_pinned_asset",
        version=weaver_tool.VERSION,
        platform="linux/amd64",
        source=weaver_tool.LINUX_ASSET,
        artifact_sha256=weaver_tool.LINUX_SHA256,
    )
    for index, command in enumerate(raw.get("commands") or ()):
        stage = str(command.get("stdout", "")).removesuffix(".stdout")
        if stage == "live":
            stage = (
                "terminal-live-check"
                if raw["name"] == "weaver_terminal"
                else "live-check"
            )
        requirement = requirements.get(stage)
        code = command.get("exit_code")
        if requirement is None or type(code) is not int:
            continue
        access = requirement.alternatives[0].access_id
        tool, _ = tool_assets.project_observed_tool_ref(
            access,
            pinned_asset=pinned_weaver,
            observed_artifact_sha256=raw.get("tool_asset_sha256"),
            observed_version=raw.get("version"),
            executable=(command.get("argv") or [None])[0],
            executable_sha256=raw.get("tool_executable_sha256"),
            runtime_asset=raw.get("runtime_tool_asset"),
            runtime_access=raw.get("runtime_tool_access"),
            cache_scope="dagger_tooling_cache",
        )
        consumed = [
            {"kind": "check_result", "result_id": by_requirement[p]["result_id"]}
            for p in requirement.after
            if p in by_requirement
        ]
        result = check_contract.native_result(
            definition,
            source=source,
            status="passed" if code == 0 else "failed",
            native_exit_code=code,
            result_origin="dagger",
            runner_ref="execution:dagger",
            result_instance=f"{context['execution_ref']}:{index}:{access}",
            rule_ref=rule,
            tool=tool,
            phase=raw.get("phase"),
            input_refs=[
                *consumed,
                {"kind": "native_inputs", "value": inputs},
                *generated_inputs,
            ],
            artifact_refs=[command[k] for k in ("stdout", "stderr") if command.get(k)],
            evidence={
                "execution": context,
                "command": command,
                "source_directory": source_directory,
                "native_source_digest": raw.get("source_digest"),
                "native_artifacts": raw.get("native_artifacts"),
                "verification_implementation": impl,
                "environment": raw.get("environment"),
                **(
                    {"tool_executable_sha256": raw["tool_executable_sha256"]}
                    if raw.get("tool_executable_sha256")
                    else {}
                ),
                "gate_status": raw.get("status"),
                "gate_exit_code": raw.get("gate_exit_code"),
                **(
                    {
                        "terminal_correlation_status": raw.get(
                            "terminal_correlation_status"
                        ),
                        "terminal_correlation_reason": raw.get("reason"),
                    }
                    if stage == "terminal-live-check"
                    else {}
                ),
                "source_limit": "input_closure_not_proven",
            },
        )
        results.append(result)
        by_requirement[stage] = result
    return _attach(item, definition, results, impl)


def unsatisfied_native(check: Mapping[str, Any]) -> bool:
    """True when a claimed verdict contradicts the Check's native composition.

    A native PASS requires a fully satisfied composition. A ``not_applicable``
    verdict is clean only when no native tool of that Check actually failed; a
    failed inventory cannot become proof that the Check did not apply.
    """
    decision = check.get("native_satisfaction") or {}
    if not isinstance(decision, Mapping) or decision.get("status") != "unsatisfied":
        return False
    if check.get("status") == "passed":
        return True
    if check.get("status") == "not_applicable":
        native_results = check.get("native_results")
        if not isinstance(native_results, Sequence) or isinstance(
            native_results, (str, bytes)
        ):
            return False
        return any(
            isinstance(result, Mapping) and result.get("status") == "failed"
            for result in native_results
        )
    return False


def _nonzero_exit(item: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    for key in keys:
        value = item.get(key)
        if type(value) is int and value != 0:
            return value
    return None


def _item_failed(item: Mapping[str, Any]) -> tuple[bool, int | None]:
    status = item.get("status")
    code = _nonzero_exit(item, ("gate_exit_code", "exit_code"))
    failed = (isinstance(status, str) and status in _FAILED_STATUSES) or (
        status == "passed" and code is not None
    )
    return failed, code


@dataclass(frozen=True, slots=True)
class ReportFacts:
    """Pure, non-mutating summary of all native, contract, and delivery facts."""

    tests_failed: bool
    tests_failure_exit: int | None
    tests_host_failed: bool
    tests_host_failure_exit: int | None
    failed_checks: tuple[dict[str, Any], ...]
    first_check_failure_exit: int | None
    failed_prerequisites: tuple[dict[str, Any], ...]
    first_prerequisite_failure_exit: int | None
    routing_conflicts: tuple[dict[str, Any], ...]
    routing_conflict_reason: str | None
    invalid_contracts: tuple[dict[str, Any], ...]
    missing_check_contracts: tuple[dict[str, Any], ...]
    unsatisfied_native_checks: tuple[dict[str, Any], ...]
    delivery_blocked: bool
    delivery_reason: str | None
    prerequisite_delivery_failures: tuple[dict[str, Any], ...]
    artifact_blocked: tuple[dict[str, Any], ...]
    host_unfinished: tuple[dict[str, Any], ...]
    host_unresolved: tuple[dict[str, Any], ...]
    dagger_pending: tuple[dict[str, Any], ...]
    metadata_unavailable: tuple[dict[str, Any], ...]
    tests_status: str | None
    tests_reason: str | None

    @property
    def has_blocking_or_failure(self) -> bool:
        return bool(
            self.tests_failed
            or self.failed_checks
            or self.failed_prerequisites
            or self.routing_conflicts
            or self.invalid_contracts
            or self.unsatisfied_native_checks
            or self.delivery_blocked
            or self.prerequisite_delivery_failures
            or self.artifact_blocked
            or self.dagger_pending
            or self.metadata_unavailable
        )


@dataclass(frozen=True, slots=True)
class ReportProjection:
    """Top-level compatible status/exit/reason projection derived from ``ReportFacts``."""

    status: Literal["passed", "failed", "blocked"]
    exit_code: int
    reason: str | None
    routing_conflicts: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ExecutionReportView:
    """Strict independent read-only view of an execution report and exit code."""

    report: Mapping[str, Any]
    kind: str
    schema_version: int
    status: str
    exit_code: int | None
    reason: str | None
    observed_exit_code: int | None
    exit_code_consistent: bool
    facts: ReportFacts
    passed: bool
    facts_contradict_passed: bool
    authority_claim: Literal["unverified_report_only"] = "unverified_report_only"


def reduce_report_facts(report: Mapping[str, Any]) -> ReportFacts:
    """Reduce one execution report into immutable facts without mutating child records."""
    raw_tests = report.get("tests")
    tests: Mapping[str, Any] = raw_tests if isinstance(raw_tests, Mapping) else {}
    raw_checks = report.get("checks")
    checks = (
        [item for item in raw_checks if isinstance(item, Mapping)]
        if isinstance(raw_checks, Sequence) and not isinstance(raw_checks, (str, bytes))
        else []
    )
    raw_prereqs = report.get("prerequisites")
    prerequisites = (
        [item for item in raw_prereqs if isinstance(item, Mapping)]
        if isinstance(raw_prereqs, Sequence)
        and not isinstance(raw_prereqs, (str, bytes))
        else []
    )
    has_targets = bool(report.get("targets"))

    tests_failed, tests_failure_exit = _item_failed(tests)
    tests_status_val = tests.get("status")
    tests_host_failed = bool(
        has_targets
        and (
            (isinstance(tests_status_val, str) and tests_status_val in _FAILED_STATUSES)
            or (
                tests_status_val == "passed"
                and _nonzero_exit(tests, ("gate_exit_code", "exit_code")) is not None
            )
        )
    )
    tests_host_failure_exit = (
        tests.get("exit_code")
        if type(tests.get("exit_code")) is int and tests.get("exit_code") != 0
        else None
    )

    failed_checks: list[dict[str, Any]] = []
    first_check_exit: int | None = None
    for item in checks:
        failed, code = _item_failed(item)
        if failed:
            if not failed_checks:
                first_check_exit = code
            failed_checks.append(dict(item))

    failed_prereqs: list[dict[str, Any]] = []
    first_prereq_exit: int | None = None
    for item in prerequisites:
        failed, code = _item_failed(item)
        if failed:
            if not failed_prereqs:
                first_prereq_exit = code
            failed_prereqs.append(dict(item))

    unauthorized = [item for item in checks if item.get("plan_authorized") is False]
    routing_conflicts = tuple(
        {
            "check": item.get("name"),
            "reason": item.get("routing_conflict") or "unauthorized_check_executed",
            "selected": item.get("selected"),
            "status": item.get("status"),
        }
        for item in unauthorized
    )
    routing_reason: str | None = None
    if unauthorized:
        routing_reason = (
            "configured_check_omitted_from_plan"
            if all(
                item.get("routing_conflict") == "configured_check_omitted_from_plan"
                for item in unauthorized
            )
            else "unauthorized_check_executed"
        )

    invalid_contracts: list[dict[str, Any]] = []
    for item in [tests, *checks]:
        contract = item.get("check_contract")
        if (
            isinstance(contract, Mapping)
            and (
                not isinstance(contract.get("status"), str)
                or contract.get("status") not in _VALID_CONTRACT_STATUSES
            )
        ) or (contract is not None and not isinstance(contract, Mapping)):
            invalid_contracts.append(dict(item))

    missing_check_contracts = tuple(
        dict(item)
        for item in checks
        if not isinstance(item.get("check_contract"), Mapping)
    )

    unsatisfied = tuple(dict(item) for item in checks if unsatisfied_native(item))

    delivery = report.get("artifact_delivery")
    delivery_blocked = (
        isinstance(delivery, Mapping) and delivery.get("status") == "blocked"
    )
    delivery_reason: str | None = None
    if isinstance(delivery, Mapping):
        consumers = delivery.get("consumers")
        if isinstance(consumers, Sequence) and not isinstance(consumers, (str, bytes)):
            ordered_consumers = sorted(
                (dict(c) for c in consumers if isinstance(c, Mapping)),
                key=lambda c: json.dumps(
                    {
                        **c,
                        "failures": sorted(
                            (
                                f
                                for f in (c.get("failures") or ())
                                if isinstance(f, Mapping)
                            ),
                            key=lambda f: json.dumps(f, sort_keys=True),
                        ),
                    },
                    sort_keys=True,
                ),
            )
            if ordered_consumers:
                ordered_failures = sorted(
                    (
                        f
                        for f in (ordered_consumers[0].get("failures") or ())
                        if isinstance(f, Mapping)
                    ),
                    key=lambda f: json.dumps(f, sort_keys=True),
                )
                if ordered_failures and isinstance(
                    ordered_failures[0].get("reason"), str
                ):
                    delivery_reason = ordered_failures[0]["reason"]
        if delivery_reason is None and isinstance(delivery.get("reason"), str):
            delivery_reason = delivery["reason"]

    prereq_delivery_failures: list[dict[str, Any]] = []
    for item in prerequisites:
        prereq_delivery = item.get("artifact_delivery")
        if (
            isinstance(prereq_delivery, Mapping)
            and prereq_delivery.get("status") == "failed"
        ):
            prereq_delivery_failures.append(
                {
                    "name": item.get("name"),
                    "stage": prereq_delivery.get("stage"),
                    "reason": prereq_delivery.get("reason")
                    or "prerequisite_artifact_delivery_failed",
                    "error_type": prereq_delivery.get("error_type"),
                    "diagnostic": prereq_delivery.get("diagnostic"),
                }
            )

    raw_closure = report.get("artifact_closure")
    artifact_blocked_items: list[dict[str, Any]] = []
    if isinstance(raw_closure, Sequence) and not isinstance(raw_closure, (str, bytes)):
        for entry in raw_closure:
            if not isinstance(entry, Mapping):
                artifact_blocked_items.append(
                    {"verified": False, "reason": "artifact_closure_member_invalid"}
                )
            elif entry.get("verified") is not True:
                artifact_blocked_items.append(dict(entry))
    elif raw_closure is not None:
        artifact_blocked_items.append(
            {"verified": False, "reason": "artifact_closure_invalid"}
        )
    artifact_blocked = tuple(artifact_blocked_items)

    host_unfinished = [
        dict(item) for item in checks if item.get("status") == "not_executed"
    ] + [dict(item) for item in prerequisites if item.get("status") == "not_executed"]
    if (
        has_targets
        and isinstance(tests.get("status"), str)
        and tests.get("status") in {"not_executed", "unknown"}
    ):
        host_unfinished.append(dict(tests))
    host_unresolved = tuple(
        dict(item) for item in checks if item.get("status") == "unknown"
    )

    dagger_pending_candidates: list[Mapping[str, Any]] = []
    if has_targets or tests.get("reason"):
        dagger_pending_candidates.append(tests)
    dagger_pending_candidates.extend(checks)
    dagger_pending_candidates.extend(prerequisites)
    dagger_pending = tuple(
        dict(item)
        for item in dagger_pending_candidates
        if not isinstance(item.get("status"), str)
        or item.get("status") not in _NON_BLOCKING_STATUSES
    )

    metadata_unavailable = tuple(
        dict(item) for item in checks if item.get("metadata_status") == "unavailable"
    )

    return ReportFacts(
        tests_failed=tests_failed,
        tests_failure_exit=tests_failure_exit,
        tests_host_failed=tests_host_failed,
        tests_host_failure_exit=tests_host_failure_exit,
        failed_checks=tuple(failed_checks),
        first_check_failure_exit=first_check_exit,
        failed_prerequisites=tuple(failed_prereqs),
        first_prerequisite_failure_exit=first_prereq_exit,
        routing_conflicts=routing_conflicts,
        routing_conflict_reason=routing_reason,
        invalid_contracts=tuple(invalid_contracts),
        missing_check_contracts=missing_check_contracts,
        unsatisfied_native_checks=unsatisfied,
        delivery_blocked=delivery_blocked,
        delivery_reason=delivery_reason,
        prerequisite_delivery_failures=tuple(prereq_delivery_failures),
        artifact_blocked=artifact_blocked,
        host_unfinished=tuple(host_unfinished),
        host_unresolved=host_unresolved,
        dagger_pending=dagger_pending,
        metadata_unavailable=metadata_unavailable,
        tests_status=tests.get("status")
        if isinstance(tests.get("status"), str)
        else None,
        tests_reason=tests.get("reason")
        if isinstance(tests.get("reason"), str)
        else None,
    )


def project_report_outcome(
    facts: ReportFacts, *, projection: ProjectionMode
) -> ReportProjection:
    """Project shared ``ReportFacts`` into compatible Host or Dagger top-level outcomes."""
    if projection == "host":
        if facts.tests_host_failed:
            return ReportProjection(
                status="failed",
                exit_code=facts.tests_host_failure_exit or 1,
                reason="tests_failed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.failed_checks:
            return ReportProjection(
                status="failed",
                exit_code=1,
                reason="checks_failed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.failed_prerequisites:
            return ReportProjection(
                status="failed",
                exit_code=1,
                reason="prerequisites_failed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.routing_conflicts:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason=facts.routing_conflict_reason or "unauthorized_check_executed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.invalid_contracts or facts.missing_check_contracts:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason="check_contract_invalid",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.delivery_blocked:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason=facts.delivery_reason or "data_artifact_conflict",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.prerequisite_delivery_failures:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason=facts.prerequisite_delivery_failures[0].get("reason")
                or "prerequisite_artifact_delivery_failed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.unsatisfied_native_checks:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason="native_satisfaction_incomplete",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.host_unfinished or facts.artifact_blocked or facts.host_unresolved:
            specific = (
                facts.tests_reason
                if facts.tests_status in {"not_executed", "unknown"}
                and facts.tests_reason
                else next(
                    (
                        entry.get("reason")
                        for entry in facts.artifact_blocked
                        if entry.get("reason")
                    ),
                    None,
                )
                or next(
                    (
                        item.get("reason")
                        for item in facts.host_unfinished
                        if item.get("blocked_by") and item.get("reason")
                    ),
                    None,
                )
                or next(
                    (
                        item.get("reason")
                        for item in facts.host_unresolved
                        if item.get("reason")
                    ),
                    None,
                )
            )
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason=specific or "required_checks_not_executed",
                routing_conflicts=facts.routing_conflicts,
            )
        if facts.metadata_unavailable:
            return ReportProjection(
                status="blocked",
                exit_code=5,
                reason="weaver_metadata_unavailable",
                routing_conflicts=facts.routing_conflicts,
            )
        return ReportProjection(
            status="passed",
            exit_code=0,
            reason=None,
            routing_conflicts=facts.routing_conflicts,
        )

    if projection != "dagger":
        raise ValueError(f"unsupported_report_projection:{projection}")

    if facts.tests_failed:
        return ReportProjection(
            status="failed",
            exit_code=facts.tests_failure_exit or 1,
            reason="tests_failed",
        )
    if facts.failed_checks:
        return ReportProjection(
            status="failed",
            exit_code=facts.first_check_failure_exit or 1,
            reason="checks_failed",
        )
    if facts.failed_prerequisites:
        return ReportProjection(
            status="failed",
            exit_code=facts.first_prerequisite_failure_exit or 1,
            reason="prerequisites_failed",
        )
    if facts.invalid_contracts:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason="check_contract_invalid",
        )
    if facts.routing_conflicts:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason=facts.routing_conflict_reason or "unauthorized_check_executed",
            routing_conflicts=facts.routing_conflicts,
        )
    if facts.unsatisfied_native_checks:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason="native_satisfaction_incomplete",
        )
    if facts.dagger_pending:
        first_pending = facts.dagger_pending[0]
        return ReportProjection(
            status="blocked",
            # A native exit from an ODB context probe does not mean the
            # unexecuted prerequisite itself failed. Keep it in the child.
            exit_code=_nonzero_exit(first_pending, ("gate_exit_code",)) or 5,
            reason=first_pending.get("reason") or "required_checks_not_executed",
        )
    if facts.artifact_blocked:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason=facts.artifact_blocked[0].get("reason") or "data_artifact_missing",
        )
    if facts.delivery_blocked:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason=facts.delivery_reason or "data_artifact_conflict",
        )
    if facts.prerequisite_delivery_failures:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason=facts.prerequisite_delivery_failures[0].get("reason")
            or "prerequisite_artifact_delivery_failed",
        )
    if facts.metadata_unavailable:
        return ReportProjection(
            status="blocked",
            exit_code=5,
            reason="weaver_metadata_unavailable",
        )
    return ReportProjection(status="passed", exit_code=0, reason=None)


def apply_report_projection(
    report: dict[str, Any], *, projection: ProjectionMode
) -> ReportFacts:
    """Normalize delivery metadata, reduce facts, and project top-level outcome."""
    dependency_contract.normalize_artifact_delivery(report)
    facts = reduce_report_facts(report)
    projected = project_report_outcome(facts, projection=projection)
    if projected.routing_conflicts:
        report["routing_conflicts"] = [dict(c) for c in projected.routing_conflicts]
    report["status"] = projected.status
    report["exit_code"] = projected.exit_code
    report["reason"] = projected.reason
    return facts


def _parse_strict_exit_code(raw_exit_code: int | str | bytes) -> int:
    if isinstance(raw_exit_code, int):
        if type(raw_exit_code) is not int:
            raise ReportValidationError("plan_result_exit_invalid")
        return raw_exit_code
    if isinstance(raw_exit_code, bytes):
        try:
            text = raw_exit_code.decode("ascii")
        except UnicodeDecodeError as error:
            raise ReportValidationError("plan_result_exit_invalid") from error
    elif isinstance(raw_exit_code, str):
        text = raw_exit_code
    else:
        raise ReportValidationError("plan_result_exit_invalid")
    stripped = text.strip()
    if not _EXIT_INT_RE.fullmatch(stripped):
        raise ReportValidationError("plan_result_exit_invalid")
    return int(stripped)


def validate_report_exit_projection(
    raw_report: Mapping[str, Any] | str | bytes,
    raw_exit_code: int | str | bytes | None = None,
    *,
    expected_kind: str = REPORT_KIND,
    expected_schema_version: int = REPORT_SCHEMA_VERSION,
) -> ExecutionReportView:
    """Strictly parse an execution report and cross-check its exit projection.

    Never executes tools, never mutates the parsed payload, and never claims
    Admission or Required authority.
    """
    if isinstance(raw_report, (str, bytes)):
        try:
            raw_bytes = (
                raw_report.encode("utf-8")
                if isinstance(raw_report, str)
                else raw_report
            )
            parsed = identity_wire.decode_document(
                raw_bytes, max_bytes=MAX_REPORT_BYTES
            ).payload
        except (UnicodeEncodeError, identity_wire.WireError) as error:
            raise ReportValidationError("plan_result_invalid") from error
    elif isinstance(raw_report, Mapping):
        parsed = dict(raw_report)
    else:
        raise ReportValidationError("plan_result_invalid")
    if not isinstance(parsed, dict):
        raise ReportValidationError("plan_result_invalid")
    if parsed.get("kind") != expected_kind:
        raise ReportValidationError("plan_result_invalid")
    try:
        schema_version = identity_wire.parse_version(
            parsed.get("schema_version"), "schema"
        )
    except identity_wire.WireError as error:
        raise ReportValidationError("plan_result_invalid") from error
    if type(schema_version) is not int or schema_version != expected_schema_version:
        raise ReportValidationError("plan_result_invalid")

    observed_exit: int | None = None
    if raw_exit_code is not None:
        observed_exit = _parse_strict_exit_code(raw_exit_code)

    raw_report_exit = parsed.get("exit_code")
    report_exit_valid = type(raw_report_exit) is int
    report_exit: int | None = raw_report_exit if report_exit_valid else None

    status_raw = parsed.get("status")
    if status_raw is not None and type(status_raw) is not str:
        raise ReportValidationError("plan_result_invalid")
    status = status_raw if isinstance(status_raw, str) else "unknown"
    reason_raw = parsed.get("reason")
    reason = reason_raw if isinstance(reason_raw, str) else None

    raw_tests = parsed.get("tests")
    if raw_tests is not None:
        if not isinstance(raw_tests, Mapping):
            raise ReportValidationError("plan_result_invalid")
        raw_tests_status = raw_tests.get("status")
        if raw_tests_status is not None and type(raw_tests_status) is not str:
            raise ReportValidationError("plan_result_invalid")
    for section_key in ("checks", "prerequisites"):
        raw_section = parsed.get(section_key)
        if raw_section is None:
            continue
        if not isinstance(raw_section, list):
            raise ReportValidationError("plan_result_invalid")
        for item in raw_section:
            if not isinstance(item, Mapping):
                raise ReportValidationError("plan_result_invalid")
            item_status = item.get("status")
            if item_status is not None and type(item_status) is not str:
                raise ReportValidationError("plan_result_invalid")
            item_native = item.get("native_results")
            if item_native is not None and not isinstance(item_native, list):
                raise ReportValidationError("plan_result_invalid")
    raw_closure = parsed.get("artifact_closure")
    if raw_closure is not None:
        if not isinstance(raw_closure, list):
            raise ReportValidationError("plan_result_invalid")
        for closure_entry in raw_closure:
            if (
                not isinstance(closure_entry, Mapping)
                or type(closure_entry.get("verified")) is not bool
            ):
                raise ReportValidationError("plan_result_invalid")

    if observed_exit is not None:
        exit_consistent = report_exit_valid and report_exit == observed_exit
    else:
        exit_consistent = report_exit_valid

    facts = reduce_report_facts(parsed)
    root_claims_passed = (
        status == "passed"
        and report_exit_valid
        and report_exit == 0
        and exit_consistent
        and (observed_exit is None or observed_exit == 0)
    )
    facts_contradict_passed = root_claims_passed and facts.has_blocking_or_failure
    passed = root_claims_passed and not facts_contradict_passed

    return ExecutionReportView(
        report=parsed,
        kind=expected_kind,
        schema_version=schema_version,
        status=status,
        exit_code=report_exit,
        reason=reason,
        observed_exit_code=observed_exit,
        exit_code_consistent=exit_consistent,
        facts=facts,
        passed=passed,
        facts_contradict_passed=facts_contradict_passed,
    )


def read_execution_report(
    raw_report: Mapping[str, Any] | str | bytes,
    *,
    raw_exit_code: int | str | bytes | None = None,
) -> ExecutionReportView:
    """Read-only independent report reader returning typed native, delivery and gate facts."""
    return validate_report_exit_projection(raw_report, raw_exit_code)


@dataclass(frozen=True, slots=True)
class ReportMemberIndex:
    """Immutable structural index of Native Result members inside one Report.

    Owns report-level member extraction, legal same-execution ``tests``/``checks``
    alias deduplication (X06), duplicate/conflict rejection, and Check-level
    report rejection classification. Does not decide observation eligibility,
    Admission, or Required authority.

    Both input payloads and read-out dicts are isolated via snapshot copies so
    post-index caller mutations or consumer mutations cannot alter stored facts.
    """

    report_digest: str
    schema_version: int
    invocation_ref: str | None
    _results: tuple[dict[str, Any], ...]
    _by_result_id: Mapping[str, dict[str, Any]]
    _parent_check_by_result_id: Mapping[str, dict[str, Any]]
    _rejections: Mapping[str, str]
    alias_result_ids: frozenset[str]
    source_section_by_id: Mapping[str, Literal["checks", "tests"]]

    @property
    def result_ids(self) -> frozenset[str]:
        return frozenset(self._by_result_id)

    @property
    def results(self) -> tuple[dict[str, Any], ...]:
        return copy.deepcopy(self._results)

    @property
    def by_result_id(self) -> Mapping[str, dict[str, Any]]:
        return MappingProxyType(copy.deepcopy(dict(self._by_result_id)))

    @property
    def parent_check_by_result_id(self) -> Mapping[str, dict[str, Any]]:
        return MappingProxyType(copy.deepcopy(dict(self._parent_check_by_result_id)))

    @property
    def rejections(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self._rejections))

    def get_result(self, result_id: str) -> dict[str, Any] | None:
        item = self._by_result_id.get(result_id)
        return copy.deepcopy(item) if item is not None else None

    def get_parent_check(self, result_id: str) -> dict[str, Any] | None:
        item = self._parent_check_by_result_id.get(result_id)
        return copy.deepcopy(item) if item is not None else None


def _dep_name(dep: object) -> str | None:
    if isinstance(dep, str):
        return dep
    if isinstance(dep, dict):
        ref = dep.get("producer_ref")
        if isinstance(ref, dict) and isinstance(ref.get("name"), str):
            return ref["name"]
        if isinstance(dep.get("name"), str):
            return dep["name"]
    return None


def _check_report_rejection(
    check: Mapping[str, Any],
    native_list: list[Any] | None,
    primary: dict[str, Any] | None,
    check_results: Sequence[dict[str, Any]],
    *,
    is_eci_report: bool = False,
    report_reason: str | None = None,
    failed_checks: frozenset[str] = frozenset(),
) -> str | None:
    """Return a Check-level report admissibility rejection reason, or None if valid."""
    if report_reason is not None:
        return report_reason
    if check.get("plan_authorized") is False:
        return "report_check_unauthorized"
    if is_eci_report and check.get("plan_authorized") is not True:
        return "report_check_unauthorized"
    if "check_contract" in check or is_eci_report:
        contract = check.get("check_contract")
        if not isinstance(contract, dict) or contract.get("status") != "valid":
            return "report_check_contract_invalid"
    blocked_by = check.get("blocked_by")
    deps = (
        [blocked_by]
        if isinstance(blocked_by, str)
        else list(blocked_by)
        if isinstance(blocked_by, list)
        else []
    )
    if check.get("reason") == "pre_execution_prerequisite_failed" or any(
        _dep_name(dep) in failed_checks
        or (
            isinstance(dep, dict)
            and dep.get("reason") == "pre_execution_prerequisite_failed"
        )
        for dep in deps
    ):
        return "report_prerequisite_failed"
    if primary is not None and native_list is not None:
        try:
            check_contract.validate_result(primary)
        except check_contract.CheckContractError:
            return "report_primary_result_mismatch"
        canonical_items = [_canonical_json(item) for item in native_list]
        primary_canon = _canonical_json(primary)
        if primary_canon not in canonical_items or (
            len(native_list) == 1 and primary_canon != canonical_items[0]
        ):
            return "report_primary_result_mismatch"
    declared_check_id = check.get("check_id")
    if declared_check_id is not None and any(
        result["check"]["check_id"] != declared_check_id for result in check_results
    ):
        return "report_check_id_mismatch"
    declared_status = check.get("status")
    if (
        declared_status is not None
        and primary is not None
        and declared_status != primary["status"]
    ):
        return "report_check_status_mismatch"
    return None


def _extract_section_results(
    entry: dict[str, Any],
    *,
    is_eci_report: bool,
    report_reason: str | None,
    failed_checks: frozenset[str],
) -> tuple[list[dict[str, Any]], str | None] | None:
    native_list = entry.get("native_results")
    primary = entry.get("native_result")
    if native_list is not None and not isinstance(native_list, list):
        raise ReportValidationError("observation_report_invalid")
    if primary is not None and not isinstance(primary, dict):
        raise ReportValidationError("observation_report_invalid")
    if native_list is None and primary is None:
        return None
    if primary is not None and native_list == []:
        # Contradiction: non-empty primary native_result alongside empty native_results.
        try:
            check_contract.validate_result(primary)
        except check_contract.CheckContractError as error:
            raise ReportValidationError(
                "native_result_invalid", native_code=error.code
            ) from None
        return [primary], (report_reason or "report_primary_result_mismatch")
    check_results = list(native_list) if native_list is not None else [primary]
    validated: list[dict[str, Any]] = []
    for result in check_results:
        try:
            check_contract.validate_result(result)
        except check_contract.CheckContractError as error:
            raise ReportValidationError(
                "native_result_invalid", native_code=error.code
            ) from None
        assert isinstance(result, dict)
        validated.append(result)
    rejection = _check_report_rejection(
        entry,
        native_list,
        primary,
        validated,
        is_eci_report=is_eci_report,
        report_reason=report_reason,
        failed_checks=failed_checks,
    )
    return validated, rejection


def index_report_members(
    report: Mapping[str, Any],
    *,
    report_ref: Mapping[str, Any] | None = None,
    expected_kind: str = REPORT_KIND,
) -> ReportMemberIndex:
    """Verify one Execution Report and build its immutable Native Result index.

    Implements the IP07.B6 / X06 structural index shared by Receipt
    reconciliation and Evidence Admission:
    - Verifies report kind, strict ``int`` ``schema_version``, and optional
      ``report_ref`` digest match.
    - Extracts and validates every Native Result in ``checks`` (rejecting any
      duplicate ``result_id`` inside ``checks``).
    - Merges a legal same-execution ``tests``/``checks`` alias only when the
      canonical Native Result payloads match verbatim; conflicting duplicates
      are rejected as ``observation_report_result_duplicate``.
    - Computes Check-level report rejections without deciding observation
      eligibility, Admission, or Required authority.
    """
    if not isinstance(report, dict):
        raise ReportValidationError("observation_report_invalid")
    if report.get("kind") != expected_kind:
        raise ReportValidationError("observation_report_invalid")
    raw_version = report.get("schema_version")
    if type(raw_version) is not int or raw_version < 1:
        raise ReportValidationError("observation_report_invalid")
    report_digest = "sha256:" + _canonical_digest(report)
    if report_ref is not None:
        if not isinstance(report_ref, Mapping):
            raise ReportValidationError("observation_report_invalid")
        ref_version = report_ref.get("schema_version")
        if type(ref_version) is not int or raw_version != ref_version:
            raise ReportValidationError("observation_report_invalid")
        ref_sha = report_ref.get("sha256")
        if not isinstance(ref_sha, str) or report_digest != "sha256:" + ref_sha:
            raise ReportValidationError("observation_report_digest_mismatch")

    checks = report.get("checks")
    if not isinstance(checks, list):
        raise ReportValidationError("observation_report_invalid")
    raw_report_status = report.get("status")
    if raw_report_status is not None and type(raw_report_status) is not str:
        raise ReportValidationError("observation_report_invalid")
    raw_inv = report.get("invocation_ref")
    if raw_inv is not None and type(raw_inv) is not str:
        raise ReportValidationError("observation_report_invalid")
    for check in checks:
        if not isinstance(check, dict):
            raise ReportValidationError("observation_report_invalid")
        raw_check_status = check.get("status")
        if raw_check_status is not None and type(raw_check_status) is not str:
            raise ReportValidationError("observation_report_invalid")
    raw_tests = report.get("tests")
    if raw_tests is not None and not isinstance(raw_tests, dict):
        raise ReportValidationError("observation_report_invalid")
    if isinstance(raw_tests, dict):
        raw_tests_status = raw_tests.get("status")
        if raw_tests_status is not None and type(raw_tests_status) is not str:
            raise ReportValidationError("observation_report_invalid")

    is_eci_report = (
        any(
            key in report
            for key in (
                "check_contract",
                "execution_context",
                "plan",
                "plan_declaration_consistent",
            )
        )
        or any(
            isinstance(item, dict)
            and any(
                field in item
                for field in ("plan_authorized", "check_contract", "blocked_by")
            )
            for item in checks
        )
        or raw_version >= 2
    )
    report_reason: str | None = None
    if report.get("plan_declaration_consistent") is False:
        report_reason = "report_plan_declaration_inconsistent"
    elif isinstance(report.get("check_contract"), dict) and (
        report["check_contract"].get("kind") != check_contract.CHECK_CONTRACT_KIND
    ):
        report_reason = "report_contract_invalid"
    elif report.get("status") == "not_executed":
        report_reason = "report_not_executed"

    failed_checks = frozenset(
        item["name"]
        for item in checks
        if isinstance(item, dict)
        and isinstance(item.get("status"), str)
        and item["status"] in {"failed", "not_executed"}
        and isinstance(item.get("name"), str)
        and item["name"]
    )

    results: list[dict[str, Any]] = []
    by_result_id: dict[str, dict[str, Any]] = {}
    canonical_by_id: dict[str, str] = {}
    parent_check_by_result_id: dict[str, dict[str, Any]] = {}
    rejections: dict[str, str] = {}
    alias_result_ids: set[str] = set()
    source_section_by_id: dict[str, Literal["checks", "tests"]] = {}

    for check in checks:
        if not isinstance(check, dict):
            raise ReportValidationError("observation_report_invalid")
        extracted = _extract_section_results(
            check,
            is_eci_report=is_eci_report,
            report_reason=report_reason,
            failed_checks=failed_checks,
        )
        if extracted is None:
            continue
        check_results, rejection = extracted
        check_snapshot = copy.deepcopy(check)
        for result in check_results:
            rid = result["result_id"]
            if rid in by_result_id:
                raise ReportValidationError("observation_report_result_duplicate")
            result_snapshot = copy.deepcopy(result)
            results.append(result_snapshot)
            by_result_id[rid] = result_snapshot
            canonical_by_id[rid] = _canonical_json(result_snapshot)
            parent_check_by_result_id[rid] = check_snapshot
            source_section_by_id[rid] = "checks"
            if rejection is not None:
                rejections[rid] = rejection

    if isinstance(raw_tests, dict):
        extracted_tests = _extract_section_results(
            raw_tests,
            is_eci_report=is_eci_report,
            report_reason=report_reason,
            failed_checks=failed_checks,
        )
        if extracted_tests is not None:
            test_results, test_rejection = extracted_tests
            tests_snapshot = copy.deepcopy(raw_tests)
            seen_in_tests: set[str] = set()
            for result in test_results:
                rid = result["result_id"]
                if rid in seen_in_tests:
                    raise ReportValidationError("observation_report_result_duplicate")
                seen_in_tests.add(rid)
                result_snapshot = copy.deepcopy(result)
                canon = _canonical_json(result_snapshot)
                if rid in by_result_id:
                    if canonical_by_id[rid] != canon:
                        raise ReportValidationError(
                            "observation_report_result_duplicate"
                        )
                    alias_result_ids.add(rid)
                    if test_rejection is not None and rid not in rejections:
                        rejections[rid] = test_rejection
                    continue
                results.append(result_snapshot)
                by_result_id[rid] = result_snapshot
                canonical_by_id[rid] = canon
                parent_check_by_result_id[rid] = tests_snapshot
                source_section_by_id[rid] = "tests"
                if test_rejection is not None:
                    rejections[rid] = test_rejection

    invocation_ref = raw_inv if isinstance(raw_inv, str) else None
    return ReportMemberIndex(
        report_digest=report_digest,
        schema_version=raw_version,
        invocation_ref=invocation_ref,
        _results=tuple(results),
        _by_result_id=MappingProxyType(by_result_id),
        _parent_check_by_result_id=MappingProxyType(parent_check_by_result_id),
        _rejections=MappingProxyType(rejections),
        alias_result_ids=frozenset(alias_result_ids),
        source_section_by_id=MappingProxyType(source_section_by_id),
    )
