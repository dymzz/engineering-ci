"""One materialized Plan result; readers never accept Source or start tools."""

import json

import dagger
from dagger import function, object_type


@object_type
class PlanExecution:
    artifacts: dagger.Directory = dagger.field()

    @function
    async def report(self) -> str:
        """Read the report from this result's immutable artifact Directory."""
        return await self.artifacts.file("report.json").contents()

    @function
    async def enforce(self) -> None:
        """Fail on a non-passed Report, preserving this result's artifacts."""
        from engineering_ci import execution
        from engineering_ci.evidence import report as evidence_report

        raw_report = await self.report()
        try:
            view = evidence_report.validate_report_exit_projection(
                raw_report,
                expected_kind=execution.REPORT_KIND,
                expected_schema_version=execution.SCHEMA_VERSION,
            )
        except evidence_report.ReportValidationError as error:
            raise RuntimeError(error.code) from None
        raw_exit = await self.artifacts.file("exit-code.txt").contents()
        try:
            view = evidence_report.validate_report_exit_projection(
                view.report,
                raw_exit,
                expected_kind=execution.REPORT_KIND,
                expected_schema_version=execution.SCHEMA_VERSION,
            )
        except evidence_report.ReportValidationError as error:
            raise RuntimeError(error.code) from None
        if not view.passed or view.facts_contradict_passed:
            reason = (
                "report_facts_contradict_passed"
                if view.facts_contradict_passed
                else (view.reason or "nonzero_or_inconsistent_exit")
            )
            raise RuntimeError(
                f"Plan {view.status}: {reason} (exit {view.observed_exit_code})"
            )


def result(report: dict, artifacts: dagger.Directory) -> PlanExecution:
    """Materialize current facts, never a host pass receipt or evidence admission."""
    from engineering_ci import execution

    report.setdefault("kind", execution.REPORT_KIND)
    report.setdefault("schema_version", execution.SCHEMA_VERSION)
    report.setdefault("exit_code", 3)
    report.setdefault("tests", {"status": "not_executed"})
    report.setdefault("checks", [])
    report.setdefault("prerequisites", [])
    report.setdefault("source_binding_verified", "unknown")
    report.setdefault("plan_declaration_consistent", None)
    report.setdefault("trusted", False)
    tests = report["tests"]
    if tests.get("native_results") and not any(
        item.get("check_id") == tests.get("check_id") for item in report["checks"]
    ):
        # One observation of the existing tests producer, available to the
        # same per-Check reconciliation consumers. No second execution.
        report["checks"].append({"name": report.get("framework"), **tests})
    bundle = artifacts.with_new_file(
        "report.json", json.dumps(report, ensure_ascii=False, sort_keys=True)
    ).with_new_file("exit-code.txt", str(report["exit_code"]) + "\n")
    return PlanExecution(artifacts=bundle)
