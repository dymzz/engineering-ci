"""Shared input binding and diagnostic reduction contracts for native checks.

Domain adapters (``hygiene``, ``workflow_analysis``, Dagger static scanners)
keep their own native tool invocation, argument grammar and platform rules;
this module provides the shared typed input and fail-closed diagnostic summary
boundary defined by ``CHK.adapters``.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from . import check_contract

DiagnosticOutcome = Literal[
    "clean",
    "findings",
    "advisory",
    "not_applicable",
    "not_executed",
    "failure",
]


@dataclass(frozen=True, slots=True)
class NativeCheckInput:
    """Bound per-check input snapshot derived from a ChangeSet and Definition."""

    check_name: str
    check_id: str | None
    definition_version: int | None
    root: Path
    changed_paths: tuple[str, ...]
    deleted_paths: tuple[str, ...]
    generated_input_paths: tuple[str, ...]
    complete: bool
    full: bool
    ref_action: str | None
    tool_requirements: tuple[check_contract.ToolRequirement, ...]
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NativeDiagnosticSummary:
    """Fail-closed diagnostic summary preserving raw exit and malformed flags."""

    check_name: str
    outcome: DiagnosticOutcome
    exit_code: int | None
    reason: str
    findings: tuple[dict[str, Any], ...]
    limitations: tuple[str, ...]
    malformed: bool
    advisory: bool
    evidence: Mapping[str, Any] = field(default_factory=dict)


def resolve_native_check_input(
    check_name: str,
    changes: Any,
    *,
    root: Path | str,
    full: bool = False,
    generated_input_paths: Sequence[str] = (),
    definition_version: int | None = None,
    require_registered: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> NativeCheckInput:
    """Resolve one typed native check input bound to its registered CheckDefinition."""
    if not isinstance(check_name, str) or not check_name:
        raise check_contract.CheckContractError("check_name_invalid")
    definition: check_contract.CheckDefinition | None
    if require_registered or definition_version is not None:
        definition = check_contract.parse_check_definition(
            check_name, version=definition_version
        )
    else:
        definition = check_contract.definition_for(check_name)
    changed = tuple(sorted(str(path) for path in (getattr(changes, "paths", ()) or ())))
    deleted = tuple(
        sorted(str(path) for path in (getattr(changes, "deleted_paths", ()) or ()))
    )
    generated = tuple(sorted(str(path) for path in generated_input_paths))
    return NativeCheckInput(
        check_name=check_name,
        check_id=definition.check_id if definition is not None else None,
        definition_version=(
            definition.definition_version if definition is not None else None
        ),
        root=Path(root),
        changed_paths=changed,
        deleted_paths=deleted,
        generated_input_paths=generated,
        complete=bool(getattr(changes, "complete", False)),
        full=bool(full),
        ref_action=getattr(changes, "ref_action", None),
        tool_requirements=(
            definition.tool_requirements if definition is not None else ()
        ),
        extra=dict(extra) if extra is not None else {},
    )


def reduce_native_diagnostics(
    check_name: str,
    *,
    exit_code: int | None,
    findings: Sequence[Mapping[str, Any]] = (),
    limitations: Sequence[str] = (),
    finding_exit_codes: Collection[int] = (1,),
    advisory_exit_codes: Collection[int] = (),
    require_findings_on_finding_exit: bool = True,
    forbid_findings_on_zero: bool = True,
    malformed: bool = False,
    reason: str | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> NativeDiagnosticSummary:
    """Reduce native tool exit code, structured findings and limitations fail-closed.

    Malformed structured output never produces ``clean``, and a finding exit
    code with zero structured findings fails closed when
    ``require_findings_on_finding_exit`` is enabled.
    """
    if exit_code is not None and (type(exit_code) is not int or exit_code < 0):
        raise check_contract.CheckContractError("native_exit_code_invalid")
    normalized_findings = tuple(dict(item) for item in findings)
    normalized_limitations = tuple(str(item) for item in limitations if item)
    advisory_codes = set(advisory_exit_codes)
    finding_codes = set(finding_exit_codes)

    if exit_code is None:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="not_executed",
            exit_code=None,
            reason=reason or f"{check_name}_not_executed",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=bool(malformed),
            advisory=False,
            evidence=dict(evidence) if evidence is not None else {},
        )

    if malformed:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="failure",
            exit_code=exit_code,
            reason=reason or f"{check_name}_report_unavailable",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=True,
            advisory=False,
            evidence=dict(evidence) if evidence is not None else {},
        )

    if exit_code == 0:
        if forbid_findings_on_zero and normalized_findings:
            return NativeDiagnosticSummary(
                check_name=check_name,
                outcome="failure",
                exit_code=0,
                reason=reason or f"{check_name}_report_inconsistent",
                findings=normalized_findings,
                limitations=normalized_limitations,
                malformed=True,
                advisory=False,
                evidence=dict(evidence) if evidence is not None else {},
            )
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="clean",
            exit_code=0,
            reason=reason or f"{check_name}_clean",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=False,
            evidence=dict(evidence) if evidence is not None else {},
        )

    if exit_code in advisory_codes:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="advisory",
            exit_code=exit_code,
            reason=reason or f"{check_name}_advisory",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=True,
            evidence=dict(evidence) if evidence is not None else {},
        )

    if exit_code in finding_codes:
        if require_findings_on_finding_exit and not normalized_findings:
            return NativeDiagnosticSummary(
                check_name=check_name,
                outcome="failure",
                exit_code=exit_code,
                reason=reason or f"{check_name}_report_unavailable",
                findings=normalized_findings,
                limitations=normalized_limitations,
                malformed=True,
                advisory=False,
                evidence=dict(evidence) if evidence is not None else {},
            )
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="findings",
            exit_code=exit_code,
            reason=reason or f"{check_name}_findings",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=False,
            evidence=dict(evidence) if evidence is not None else {},
        )

    return NativeDiagnosticSummary(
        check_name=check_name,
        outcome="failure",
        exit_code=exit_code,
        reason=reason or f"{check_name}_execution_error",
        findings=normalized_findings,
        limitations=normalized_limitations,
        malformed=False,
        advisory=False,
        evidence=dict(evidence) if evidence is not None else {},
    )
