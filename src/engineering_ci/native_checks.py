"""Shared input binding and diagnostic reduction contracts for native checks.

Domain adapters (``hygiene``, ``workflow_analysis``, Dagger static scanners)
keep their own native tool invocation, argument grammar and platform rules;
this module provides the shared typed input and fail-closed diagnostic summary
boundary defined by ``CHK.adapters``.

Module-level imports stay stdlib-only so minimal container scan bundles (such
as ``workflow_analysis.repository_scan_package_sources``) can ship this module
without pulling in ``identity`` or third-party schema dependencies.
"""

from __future__ import annotations

import shutil
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from . import check_contract

LOCKED_TACH_VERSION = "0.35.3"
LOCKED_TACH_ARGV = ("uvx", "--from", f"tach=={LOCKED_TACH_VERSION}", "tach")
TACH_CONFIG_EXIT = 65

# Tach 0.35.3's Map CLI can replace a failed pyproject parse with ProjectConfig().
# Use the same native parser and Map implementation with the actual parsed object.
_BOUND_PYPROJECT_MAP = f"""
import sys
from pathlib import Path
from tach import __version__, extension
from tach.cli import parse_arguments, tach_map

if __version__ != sys.argv[1]:
    raise SystemExit(f"Tach version mismatch: {{__version__}}")
root = Path.cwd()
try:
    config = extension.parse_project_config_from_pyproject(root / "pyproject.toml")
except Exception as error:
    print(error, file=sys.stderr)
    raise SystemExit({TACH_CONFIG_EXIT}) from None
args, _ = parse_arguments(sys.argv[2:])
tach_map(config, root, args.output, args.direction, args.closure)
""".strip()


def tach_map_argv(prefix: Sequence[str], config_path: str) -> list[str] | None:
    """Return the pinned Map invocation for the discovered configuration."""
    args = ["map", "--direction", "dependents", "-o", "-"]
    if config_path != "pyproject.toml":
        return [*prefix, *args]
    if prefix and Path(prefix[0]).stem.lower() == "uvx" and prefix[-1] == "tach":
        python = [*prefix[:-1], "python"]
    elif list(prefix) in (["tach"], ["tach.exe"]):
        # An installed console shim can sit next to an unrelated python.exe.
        python = [*LOCKED_TACH_ARGV[:-1], "python"]
    else:
        executable = shutil.which(prefix[0]) if len(prefix) == 1 else None
        if executable is None:
            return None
        interpreter = (
            Path(executable)
            .resolve()
            .with_name(
                "python.exe" if Path(executable).suffix.lower() == ".exe" else "python"
            )
        )
        if not interpreter.is_file():
            return None
        python = [str(interpreter)]
    return [*python, "-I", "-c", _BOUND_PYPROJECT_MAP, LOCKED_TACH_VERSION, *args]


def tach_config_discovery_error(root: Path, path: str, raw: bytes | None) -> str | None:
    """Require the declared file to win the locked Tach CLI's local discovery."""
    declared = PurePosixPath(path.replace("\\", "/")).as_posix()
    if declared not in {"tach.toml", "pyproject.toml"}:
        return "tach_native_config_path_unsupported"
    if raw is None:
        return "tach_config_missing"
    if declared == "pyproject.toml" and (
        (root / "tach.toml").exists() or b"tool.tach" not in raw
    ):
        return "tach_native_config_path_mismatch"
    return None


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
    """Bound per-check execution input derived from Source, Config and Definition."""

    check_name: str
    check_id: str | None
    definition_version: int | None
    root: Path
    source_tree: str | None
    config_ref: Mapping[str, Any] | None
    executable: str | None
    argv: tuple[str, ...]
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
    source_tree: str | None = None,
    config_ref: Mapping[str, Any] | None = None,
    executable: str | None = None,
    argv: Sequence[str] = (),
    generated_input_paths: Sequence[str] = (),
    definition_version: int | None = None,
    require_registered: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> NativeCheckInput:
    """Resolve one typed native check input bound to Source, Config and Definition."""
    from . import check_contract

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
    resolved_tree = (
        source_tree
        if source_tree is not None
        else (
            getattr(changes, "execution_tree", None) or getattr(changes, "tree", None)
        )
    )
    bound_argv = tuple(str(arg) for arg in argv)
    resolved_exe = (
        executable
        if executable is not None
        else (bound_argv[0] if bound_argv else None)
    )
    return NativeCheckInput(
        check_name=check_name,
        check_id=definition.check_id if definition is not None else None,
        definition_version=(
            definition.definition_version if definition is not None else None
        ),
        root=Path(root),
        source_tree=str(resolved_tree) if isinstance(resolved_tree, str) else None,
        config_ref=dict(config_ref) if config_ref is not None else None,
        executable=resolved_exe,
        argv=bound_argv,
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
    unavailable_exit_codes: Collection[int] = (),
    require_findings_on_finding_exit: bool = True,
    forbid_findings_on_zero: bool = True,
    advisory_on_zero: bool = False,
    findings_on_zero_outcome: Literal["failure", "advisory", "findings"] | None = None,
    malformed: bool = False,
    reason: str | None = None,
    clean_reason: str | None = None,
    finding_reason: str | None = None,
    advisory_reason: str | None = None,
    failure_reason: str | None = None,
    unavailable_reason: str | None = None,
    malformed_reason: str | None = None,
    inconsistent_reason: str | None = None,
    empty_findings_reason: str | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> NativeDiagnosticSummary:
    """Reduce native tool exit code, structured findings and limitations fail-closed.

    Domain adapters configure their native exit and rc0+advisory semantics
    explicitly:

    - Malformed structured output never produces ``clean``.
    - Tools that report findings or advisories on exit code ``0`` opt in via
      ``advisory_on_zero=True`` or ``findings_on_zero_outcome``.
    - Tools that treat exit code ``0`` with findings as inconsistent keep
      ``forbid_findings_on_zero=True`` (the fail-closed default).
    - Structured tools keep ``require_findings_on_finding_exit=True`` so a
      finding exit code with zero parsed findings fails closed; raw-output
      CLI tools (such as ``tach`` / ``vulture`` / ``lychee``) set it to
      ``False`` while preserving exact exit codes and advisory rules.
    """
    # Preserve POSIX native return codes (including signal terminations such as
    # -15). Wire/normalized 0–255 shell exits are a separate contract and must
    # not be conflated with the observed subprocess returncode here.
    if exit_code is not None and type(exit_code) is not int:
        raise ValueError("native_exit_code_invalid")
    normalized_findings = tuple(dict(item) for item in findings)
    normalized_limitations = tuple(str(item) for item in limitations if item)
    advisory_codes = set(advisory_exit_codes)
    finding_codes = set(finding_exit_codes)
    unavailable_codes = set(unavailable_exit_codes)
    ev = dict(evidence) if evidence is not None else {}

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
            evidence=ev,
        )

    if malformed:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="failure",
            exit_code=exit_code,
            reason=reason or malformed_reason or f"{check_name}_report_unavailable",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=True,
            advisory=False,
            evidence=ev,
        )

    if exit_code == 0:
        if normalized_findings:
            zero_policy = findings_on_zero_outcome
            if zero_policy is None:
                if advisory_on_zero:
                    zero_policy = "advisory"
                elif forbid_findings_on_zero:
                    zero_policy = "failure"
            if zero_policy == "advisory":
                return NativeDiagnosticSummary(
                    check_name=check_name,
                    outcome="advisory",
                    exit_code=0,
                    reason=reason or advisory_reason or f"{check_name}_advisory",
                    findings=normalized_findings,
                    limitations=normalized_limitations,
                    malformed=False,
                    advisory=True,
                    evidence=ev,
                )
            if zero_policy == "findings":
                return NativeDiagnosticSummary(
                    check_name=check_name,
                    outcome="findings",
                    exit_code=0,
                    reason=reason or finding_reason or f"{check_name}_findings",
                    findings=normalized_findings,
                    limitations=normalized_limitations,
                    malformed=False,
                    advisory=False,
                    evidence=ev,
                )
            if zero_policy == "failure":
                return NativeDiagnosticSummary(
                    check_name=check_name,
                    outcome="failure",
                    exit_code=0,
                    reason=reason
                    or inconsistent_reason
                    or f"{check_name}_report_inconsistent",
                    findings=normalized_findings,
                    limitations=normalized_limitations,
                    malformed=True,
                    advisory=False,
                    evidence=ev,
                )
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="clean",
            exit_code=0,
            reason=reason or clean_reason or f"{check_name}_clean",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=False,
            evidence=ev,
        )

    if exit_code in advisory_codes:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="advisory",
            exit_code=exit_code,
            reason=reason or advisory_reason or f"{check_name}_advisory",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=True,
            evidence=ev,
        )

    if exit_code in unavailable_codes:
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="failure",
            exit_code=exit_code,
            reason=reason or unavailable_reason or "tool_unavailable",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=False,
            evidence=ev,
        )

    if exit_code in finding_codes:
        if require_findings_on_finding_exit and not normalized_findings:
            return NativeDiagnosticSummary(
                check_name=check_name,
                outcome="failure",
                exit_code=exit_code,
                reason=reason
                or empty_findings_reason
                or f"{check_name}_report_unavailable",
                findings=normalized_findings,
                limitations=normalized_limitations,
                malformed=True,
                advisory=False,
                evidence=ev,
            )
        return NativeDiagnosticSummary(
            check_name=check_name,
            outcome="findings",
            exit_code=exit_code,
            reason=reason or finding_reason or f"{check_name}_findings",
            findings=normalized_findings,
            limitations=normalized_limitations,
            malformed=False,
            advisory=False,
            evidence=ev,
        )

    return NativeDiagnosticSummary(
        check_name=check_name,
        outcome="failure",
        exit_code=exit_code,
        reason=reason or failure_reason or f"{check_name}_execution_error",
        findings=normalized_findings,
        limitations=normalized_limitations,
        malformed=False,
        advisory=False,
        evidence=ev,
    )
