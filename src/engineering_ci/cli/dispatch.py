"""Single CI Plan producer and verifiable Plan Bundle handoff (IP02.C1).

Composes ONE bound CI applicability decision and ONE bound Selection Plan
together into a digest-pinned Plan Bundle directory:

- ``ci-applicability.json`` — planned-scope applicability report
- ``plan.json`` — full immutable Selection Plan (never truncated to 256 paths)
- ``plan-bundle-manifest.json`` — schema-validated bundle manifest binding exact
  SHA-256 digests for ``plan.json`` and ``ci-applicability.json``, candidate/run
  identity, effective config/graph binding, check flags and Job mappings

Consumers verify schema validity, exact SHA-256 digests, cross-document
semantic coherence and optional independent expected context bindings via
:func:`read_ci_plan_bundle` before using any Plan from an artifact handoff.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from .. import (
    admission,
    ci_applicability,
    ci_check_inputs,
    git_source,
    required_assessment,
    required_assessment_protection,
    selection,
)
from .._io import ReadContract, commit_bytes, observe_bytes
from ..identity import wire as identity_wire
from ..identity.wire_types.ci_plan_bundle_manifest_v1_schema import (
    Candidate,
    CiPlanBundleManifestV1Wire,
    JobMappingEntry,
    SelectionSummary,
)
from ..planning import verification as planning_verification

CI_PLAN_BUNDLE_KIND: Literal["engineering-ci-plan-bundle-manifest"] = (
    "engineering-ci-plan-bundle-manifest"
)
CI_PLAN_BUNDLE_VERSION: Literal[1] = 1
MAX_BUNDLE_FILE_BYTES = 16 * 1024 * 1024
PLAN_FILENAME = "plan.json"
APPLICABILITY_FILENAME = "ci-applicability.json"
MANIFEST_FILENAME = "plan-bundle-manifest.json"


class DispatchError(ValueError):
    """Raised when CI Plan composition or Plan Bundle verification fails closed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canonical_json_bytes(payload: Any) -> bytes:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return text.encode("utf-8")


def _sha256_ref(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _safe_bundle_member(bundle_dir: Path, filename: object, *, code: str) -> Path:
    if (
        not isinstance(filename, str)
        or not filename
        or "/" in filename
        or "\\" in filename
        or filename in {".", ".."}
        or ".." in Path(filename).parts
    ):
        raise DispatchError(code)
    resolved_dir = bundle_dir.resolve()
    member = (resolved_dir / filename).resolve()
    if not member.is_relative_to(resolved_dir) or member.parent != resolved_dir:
        raise DispatchError(code)
    return member


def _read_bounded_json(
    path: Path, *, missing_code: str, invalid_code: str
) -> tuple[dict[str, Any], bytes, str]:
    observed = observe_bytes(
        path, ReadContract(max_bytes=MAX_BUNDLE_FILE_BYTES, follow_symlinks=False)
    )
    if observed.status == "missing":
        raise DispatchError(missing_code)
    if observed.status != "observed" or observed.raw is None:
        raise DispatchError(invalid_code)
    raw = observed.raw
    try:
        decoded = identity_wire.decode_document(
            raw, max_bytes=MAX_BUNDLE_FILE_BYTES
        ).payload
    except identity_wire.WireError as error:
        raise DispatchError(invalid_code) from error
    if not isinstance(decoded, dict):
        raise DispatchError(invalid_code)
    return decoded, raw, _sha256_ref(raw)


def _validate_manifest_schema(manifest: dict[str, Any]) -> CiPlanBundleManifestV1Wire:
    """Validate manifest via the single Draft 2020-12 schema and strict version rules."""
    try:
        validated = identity_wire.validate_document(
            manifest,
            CI_PLAN_BUNDLE_KIND,
            CI_PLAN_BUNDLE_VERSION,
            require_envelope_kind=True,
            require_envelope_version=True,
        )
    except identity_wire.WireError as error:
        if error.code in {"wire_version_invalid", "document_version_unsupported"}:
            raise DispatchError("plan_bundle_schema_unsupported") from error
        if error.path == ("plan_mode",):
            raise DispatchError("plan_bundle_mode_invalid") from error
        raise DispatchError("plan_bundle_manifest_invalid") from error
    return cast(CiPlanBundleManifestV1Wire, validated.payload)


def _extract_applicability_facts(
    applicability: Mapping[str, Any],
) -> tuple[str, bool, Candidate, dict[str, bool], list[JobMappingEntry]]:
    # Applicability is an authoritative typed report, not a loose JSON bag:
    # reject bool/string coercions that would otherwise change mode or scope.
    if applicability.get("kind") != ci_applicability.KIND:
        raise DispatchError("plan_bundle_applicability_invalid")
    schema_version = applicability.get("schema_version")
    if (
        type(schema_version) is not int
        or schema_version != ci_applicability.SCHEMA_VERSION
    ):
        raise DispatchError("plan_bundle_applicability_invalid")
    layer1 = applicability.get("layer_1_trigger")
    layer2 = applicability.get("layer_2_candidate")
    layer3 = applicability.get("layer_3_planned_scope")
    if (
        not isinstance(layer1, Mapping)
        or not isinstance(layer2, Mapping)
        or not isinstance(layer3, Mapping)
    ):
        raise DispatchError("plan_bundle_applicability_invalid")
    event = layer1.get("event")
    if not isinstance(event, str) or not event:
        raise DispatchError("plan_bundle_applicability_invalid")
    if "full_requested" not in layer1:
        full_requested = False
    else:
        full_requested = layer1["full_requested"]
        if type(full_requested) is not bool:
            raise DispatchError("plan_bundle_applicability_invalid")
    raw_checks = layer3.get("checks")
    raw_invocations = layer3.get("invocations")
    if not isinstance(raw_checks, list) or not isinstance(raw_invocations, list):
        raise DispatchError("plan_bundle_applicability_invalid")
    checks_map: dict[str, bool] = {}
    for item in raw_checks:
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("name"), str)
            or not item["name"]
        ):
            raise DispatchError("plan_bundle_applicability_invalid")
        name = item["name"]
        if name in checks_map:
            raise DispatchError("plan_bundle_applicability_invalid")
        status = item.get("status")
        if status not in {"applicable", "not_applicable"}:
            raise DispatchError("plan_bundle_applicability_invalid")
        checks_map[name] = status == "applicable"
    job_mapping: list[JobMappingEntry] = []
    for inv in raw_invocations:
        if not isinstance(inv, Mapping):
            raise DispatchError("plan_bundle_applicability_invalid")
        job = inv.get("job")
        if not isinstance(job, str) or not job:
            raise DispatchError("plan_bundle_applicability_invalid")
        raw_job_checks = inv.get("checks", [])
        if not isinstance(raw_job_checks, list) or any(
            not isinstance(check, str) or not check for check in raw_job_checks
        ):
            raise DispatchError("plan_bundle_applicability_invalid")
        if "planned" not in inv:
            planned = False
        else:
            planned = inv["planned"]
            if type(planned) is not bool:
                raise DispatchError("plan_bundle_applicability_invalid")
        entry: JobMappingEntry = {
            "job": job,
            "checks": list(raw_job_checks),
            "planned": planned,
        }
        if isinstance(inv.get("entry_point"), str):
            entry["entry_point"] = inv["entry_point"]
        if isinstance(inv.get("gate"), str):
            entry["gate"] = inv["gate"]
        job_mapping.append(entry)
    catalog = {check.name: check for check in ci_check_inputs.CI_CHECKS}
    catalog_checks = []
    for item in raw_checks:
        if not isinstance(item, Mapping):
            raise DispatchError("plan_bundle_applicability_invalid")
        item_name = item.get("name")
        spec = catalog.get(item_name) if isinstance(item_name, str) else None
        if spec is None or item.get("status") not in {"applicable", "not_applicable"}:
            raise DispatchError("plan_bundle_applicability_invalid")
        if "job" in item and item.get("job") != spec.job:
            raise DispatchError("plan_bundle_applicability_invalid")
        if "dagger_check" in item and item.get("dagger_check") != spec.dagger_check:
            raise DispatchError("plan_bundle_applicability_invalid")
        catalog_checks.append(
            {
                "name": spec.name,
                "job": spec.job,
                "dagger_check": spec.dagger_check,
                "status": item["status"],
            }
        )
    if {item["name"] for item in catalog_checks} != set(catalog):
        raise DispatchError("plan_bundle_applicability_invalid")
    expected_invocations = ci_applicability._planned_invocations(catalog_checks)

    def _planned_signature(item: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            item.get("job"),
            tuple(item.get("checks") or ()),
            bool(item.get("planned")),
            item.get("entry_point"),
            item.get("gate"),
        )

    if [_planned_signature(item) for item in expected_invocations] != [
        _planned_signature(item) for item in job_mapping
    ]:
        raise DispatchError("plan_bundle_applicability_invalid")
    candidate: Candidate = {
        "snapshot": layer2.get("snapshot"),
        "base_commit": layer2.get("base_commit"),
        "head_commit": layer2.get("head_commit"),
        "tree": layer2.get("tree"),
        "identity_status": layer2.get("identity_status"),
        "candidate_status": layer2.get("status"),
        "candidate_reason": layer2.get("reason"),
    }
    return event, full_requested, candidate, checks_map, job_mapping


def _derive_plan_mode_from_selection(
    *,
    full_requested: bool,
    tests_applicable: bool,
    plan_selection: Mapping[str, Any],
) -> Literal["full", "selected", "no_work"]:
    final_tests = plan_selection.get("tests") or ()
    final_full = bool(plan_selection.get("full_tests", False))
    final_escalated = bool(plan_selection.get("escalated", False))
    final_status = str(plan_selection.get("status") or "")
    if full_requested or final_full or final_escalated or final_status == "blocked":
        return "full"
    if tests_applicable and bool(final_tests):
        return "selected"
    if tests_applicable:
        # Fail closed: if CI applicability marks tests applicable but selector
        # produced no targeted tests, never drop verification.
        return "full"
    return "no_work"


def _selection_summary_from_plan(composed: Mapping[str, Any]) -> SelectionSummary:
    plan_sel = composed.get("selection") or {}
    inputs_block = composed.get("inputs") or {}
    tach_block = inputs_block.get("tach") if isinstance(inputs_block, Mapping) else {}
    gen_block = composed.get("generator") or {}
    summary: SelectionSummary = {
        "status": str(plan_sel.get("status") or "unknown"),
        "escalated": bool(plan_sel.get("escalated", False)),
        "full_tests": bool(plan_sel.get("full_tests", False)),
        "test_target_count": len(plan_sel.get("tests") or ()),
        "config_sha256": gen_block.get("config_sha256"),
        "tach_sha256": gen_block.get("tach_sha256"),
        "tach_graph_status": (
            tach_block.get("graph_status") if isinstance(tach_block, Mapping) else None
        ),
        "tach_graph_digest": (
            tach_block.get("graph_digest") if isinstance(tach_block, Mapping) else None
        ),
    }
    if isinstance(tach_block, Mapping):
        if tach_block.get("file_graph_digest") is not None:
            summary["tach_file_graph_digest"] = tach_block["file_graph_digest"]
        if tach_block.get("tool_version") is not None:
            summary["tach_tool_version"] = tach_block["tool_version"]
    return summary


def compose_ci_plan(
    root: Path | str,
    changes: git_source.ChangeSet | None,
    *,
    event: str,
    full: bool = False,
    full_reason: str | None = None,
    config_path: Path | str | None = None,
    requested_base: str | None = None,
    requested_head: str | None = None,
    previous_commit: str | None = None,
    bundle_dir: Path | str | None = None,
    run_id: str | None = None,
    run_attempt: str | None = None,
    use_native_tach: bool = True,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    applicability_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose ONE bound CI applicability report, Selection Plan and bundle manifest.

    Derives ``plan_mode`` and ``selection_summary`` strictly from the final
    composed Selection Plan (never pre-plan preview state) and validates the
    manifest against ``ci_plan_bundle_manifest.v1.schema.json``.

    Default ``use_native_tach=True`` so CI/local bundle composition consumes the
    locked Tach map observation when available; callers may opt out explicitly.
    """
    root_path = Path(root).resolve()
    applicability = (
        applicability_report
        if applicability_report is not None
        else ci_applicability.build_report(
            changes,
            event=event,
            full=full,
            full_reason=full_reason,
            requested_base=requested_base,
            requested_head=requested_head,
            previous_commit=previous_commit,
            root=root_path,
        )
    )
    app_event, app_full_requested, candidate, jobs_map, job_mapping = (
        _extract_applicability_facts(applicability)
    )
    if app_event != event:
        raise DispatchError("plan_bundle_event_mismatch")
    applicability_bytes = _canonical_json_bytes(applicability)
    applicability_sha256 = _sha256_ref(applicability_bytes)

    tests_applicable = bool(jobs_map.get("tests", False))
    any_applicable = any(jobs_map.values())
    effective_full = bool(full or app_full_requested)

    if config_path is not None:
        cfg_candidate = Path(config_path)
        cfg_path = (
            cfg_candidate
            if cfg_candidate.is_absolute()
            else (root_path / cfg_candidate)
        )
    else:
        cfg_path = root_path / "ci-selection.toml"

    plan_payload: dict[str, Any] | None = None
    plan_bytes: bytes | None = None
    plan_sha256: str | None = None
    selection_summary: SelectionSummary | None = None
    plan_status: Literal[
        "composed", "unavailable_no_changeset", "unavailable_no_config"
    ]
    plan_mode: Literal["full", "selected", "no_work"]

    if changes is None:
        plan_status = "unavailable_no_changeset"
        plan_mode = "full" if (effective_full or any_applicable) else "no_work"
    elif not cfg_path.is_file():
        plan_status = "unavailable_no_config"
        plan_mode = "full" if (effective_full or any_applicable) else "no_work"
    else:
        try:
            cfg = selection.load_config(cfg_path)
            sel = selection.select(
                changes,
                cfg,
                root=root_path,
                full=bool(full),
                use_native_tach=use_native_tach,
                tach_executable=tach_executable,
                tach_runner=tach_runner,
                _preview_dependencies=False,
            )
            composed = selection.plan(
                sel,
                config=cfg,
                config_path=cfg_path,
                root=root_path,
                use_native_tach=use_native_tach,
                tach_executable=tach_executable,
                tach_runner=tach_runner,
            )
            plan_payload = composed
        except selection.SelectionError as error:
            raise DispatchError(error.code) from error

        planning_verification.validate_plan(
            composed,
            root=root_path,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            error_type=DispatchError,
        )
        plan_bytes = _canonical_json_bytes(composed)
        plan_sha256 = _sha256_ref(plan_bytes)
        plan_status = "composed"

        final_selection_block = composed.get("selection") or {}
        plan_mode = _derive_plan_mode_from_selection(
            full_requested=effective_full,
            tests_applicable=tests_applicable,
            plan_selection=final_selection_block,
        )
        selection_summary = _selection_summary_from_plan(composed)

    manifest_dict: CiPlanBundleManifestV1Wire = {
        "kind": CI_PLAN_BUNDLE_KIND,
        "schema_version": CI_PLAN_BUNDLE_VERSION,
        "event": event,
        "run_id": run_id or None,
        "run_attempt": run_attempt or None,
        "plan_mode": plan_mode,
        "plan_status": plan_status,
        "applicability_file": APPLICABILITY_FILENAME,
        "applicability_sha256": applicability_sha256,
        "plan_file": PLAN_FILENAME if plan_payload is not None else None,
        "plan_sha256": plan_sha256,
        "candidate": candidate,
        "checks": jobs_map,
        "job_mapping": job_mapping,
    }
    if selection_summary is not None:
        manifest_dict["selection_summary"] = selection_summary

    validated_manifest = _validate_manifest_schema(cast(dict[str, Any], manifest_dict))
    manifest_bytes = _canonical_json_bytes(validated_manifest)
    manifest_sha256 = _sha256_ref(manifest_bytes)

    written_dir: str | None = None
    if bundle_dir is not None:
        out_dir = Path(bundle_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        commit_bytes(out_dir / APPLICABILITY_FILENAME, applicability_bytes)
        if plan_bytes is not None:
            commit_bytes(out_dir / PLAN_FILENAME, plan_bytes)
        commit_bytes(out_dir / MANIFEST_FILENAME, manifest_bytes)
        written_dir = str(out_dir)

    return {
        "manifest": dict(validated_manifest),
        "manifest_sha256": manifest_sha256,
        "applicability": applicability,
        "plan": plan_payload,
        "plan_sha256": plan_sha256,
        "applicability_sha256": applicability_sha256,
        "plan_mode": plan_mode,
        "bundle_dir": written_dir,
    }


def read_ci_plan_bundle(
    bundle_dir: Path | str,
    *,
    expected_plan_sha256: str | None = None,
    expected_applicability_sha256: str | None = None,
    expected_manifest_sha256: str | None = None,
    expected_plan_mode: str | None = None,
    expected_event: str | None = None,
    expected_head_sha: str | None = None,
    expected_base_sha: str | None = None,
    expected_tree: str | None = None,
    expected_run_id: str | None = None,
    expected_run_attempt: str | None = None,
    verify_plan: bool = True,
    root: Path | str | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read and cryptographically verify a CI Plan Bundle directory (fail-closed).

    Validates the manifest against ``ci_plan_bundle_manifest.v1.schema.json``,
    verifies exact member digests, cross-checks manifest fields against both
    ``ci-applicability.json`` and ``plan.json`` (including ``plan_mode``,
    ``candidate``, ``checks``, ``job_mapping`` and ``selection_summary``),
    refuses ``selected`` without a valid Plan, and enforces all caller-supplied
    independent expected context bindings.
    """
    base_dir = Path(bundle_dir)
    if not base_dir.is_dir():
        raise DispatchError("plan_bundle_dir_missing")

    manifest_path = _safe_bundle_member(
        base_dir, MANIFEST_FILENAME, code="plan_bundle_manifest_invalid"
    )
    raw_manifest, _manifest_raw, manifest_sha256 = _read_bounded_json(
        manifest_path,
        missing_code="plan_bundle_manifest_missing",
        invalid_code="plan_bundle_manifest_invalid",
    )
    if (
        expected_manifest_sha256 is not None
        and manifest_sha256 != expected_manifest_sha256
    ):
        raise DispatchError("plan_bundle_manifest_digest_mismatch")

    manifest = _validate_manifest_schema(raw_manifest)
    plan_mode = manifest["plan_mode"]
    plan_status = manifest["plan_status"]

    app_path = _safe_bundle_member(
        base_dir,
        manifest["applicability_file"],
        code="plan_bundle_applicability_invalid",
    )
    applicability, _app_raw, actual_app_sha = _read_bounded_json(
        app_path,
        missing_code="plan_bundle_applicability_missing",
        invalid_code="plan_bundle_applicability_invalid",
    )
    if actual_app_sha != manifest["applicability_sha256"]:
        raise DispatchError("plan_bundle_applicability_digest_mismatch")
    if (
        expected_applicability_sha256 is not None
        and actual_app_sha != expected_applicability_sha256
    ):
        raise DispatchError("plan_bundle_applicability_digest_mismatch")

    app_event, app_full_requested, app_candidate, app_checks, app_job_mapping = (
        _extract_applicability_facts(applicability)
    )
    if manifest["event"] != app_event:
        raise DispatchError("plan_bundle_event_mismatch")
    if manifest["candidate"] != app_candidate:
        raise DispatchError("plan_bundle_candidate_mismatch")
    if manifest["checks"] != app_checks:
        raise DispatchError("plan_bundle_checks_mismatch")
    if manifest["job_mapping"] != app_job_mapping:
        raise DispatchError("plan_bundle_job_mapping_mismatch")

    plan_file = manifest["plan_file"]
    declared_plan_sha = manifest["plan_sha256"]
    plan_payload: dict[str, Any] | None = None
    actual_plan_sha: str | None = None
    plan_verification: dict[str, Any] | None = None

    if plan_status == "composed":
        if (
            plan_file is None
            or declared_plan_sha is None
            or "selection_summary" not in manifest
        ):
            raise DispatchError(
                "plan_bundle_selected_requires_plan"
                if plan_mode == "selected"
                else "plan_bundle_plan_missing"
            )
        plan_path = _safe_bundle_member(
            base_dir, plan_file, code="plan_bundle_plan_invalid"
        )
        plan_payload, _plan_raw, actual_plan_sha = _read_bounded_json(
            plan_path,
            missing_code="plan_bundle_plan_missing",
            invalid_code="plan_bundle_plan_invalid",
        )
        if actual_plan_sha != declared_plan_sha:
            raise DispatchError("plan_bundle_digest_mismatch")
        if expected_plan_sha256 is not None and actual_plan_sha != expected_plan_sha256:
            raise DispatchError("plan_bundle_digest_mismatch")
        plan_git = plan_payload.get("git")
        plan_sel = plan_payload.get("selection")
        if not isinstance(plan_git, Mapping) or not isinstance(plan_sel, Mapping):
            raise DispatchError("plan_bundle_plan_invalid")
        if plan_mode == "selected" and plan_sel.get("decision_origin") != "automatic":
            raise DispatchError("plan_bundle_automatic_selection_required")
        if (
            plan_git.get("snapshot") != app_candidate["snapshot"]
            or plan_git.get("base_commit") != app_candidate["base_commit"]
            or plan_git.get("head_commit") != app_candidate["head_commit"]
            or plan_git.get("execution_tree") != app_candidate["tree"]
        ):
            raise DispatchError("plan_bundle_candidate_mismatch")
        expected_summary = _selection_summary_from_plan(plan_payload)
        if manifest["selection_summary"] != expected_summary:
            raise DispatchError("plan_bundle_selection_mismatch")
        expected_mode = _derive_plan_mode_from_selection(
            full_requested=app_full_requested,
            tests_applicable=bool(app_checks.get("tests", False)),
            plan_selection=plan_sel,
        )
        if plan_mode != expected_mode:
            raise DispatchError("plan_bundle_mode_mismatch")
    else:
        if plan_mode == "selected":
            raise DispatchError("plan_bundle_selected_requires_plan")
        if (
            plan_file is not None
            or declared_plan_sha is not None
            or "selection_summary" in manifest
        ):
            raise DispatchError("plan_bundle_manifest_invalid")
        if expected_plan_sha256 is not None:
            raise DispatchError("plan_bundle_plan_missing")
        if (
            plan_status == "unavailable_no_changeset"
            and app_candidate["snapshot"] is not None
        ):
            raise DispatchError("plan_bundle_candidate_mismatch")
        any_applicable = any(app_checks.values())
        expected_no_plan_mode = (
            "full" if (app_full_requested or any_applicable) else "no_work"
        )
        if plan_mode != expected_no_plan_mode:
            raise DispatchError("plan_bundle_mode_mismatch")

    if expected_plan_mode is not None and plan_mode != expected_plan_mode:
        raise DispatchError("plan_bundle_mode_mismatch")
    if expected_event is not None and manifest["event"] != expected_event:
        raise DispatchError("plan_bundle_event_mismatch")
    if (
        expected_head_sha is not None
        and manifest["candidate"]["head_commit"] != expected_head_sha
    ):
        raise DispatchError("plan_bundle_candidate_mismatch")
    if (
        expected_base_sha is not None
        and manifest["candidate"]["base_commit"] != expected_base_sha
    ):
        raise DispatchError("plan_bundle_candidate_mismatch")
    if expected_tree is not None and manifest["candidate"]["tree"] != expected_tree:
        raise DispatchError("plan_bundle_candidate_mismatch")
    if expected_run_id is not None and manifest["run_id"] != expected_run_id:
        raise DispatchError("plan_bundle_run_mismatch")
    if (
        expected_run_attempt is not None
        and manifest["run_attempt"] != expected_run_attempt
    ):
        raise DispatchError("plan_bundle_run_mismatch")

    if verify_plan and plan_payload is not None:
        plan_verification = planning_verification.verify_plan_projection(
            plan_payload,
            root=root,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            error_type=DispatchError,
        )

    return {
        "manifest": dict(manifest),
        "manifest_sha256": manifest_sha256,
        "applicability": applicability,
        "applicability_sha256": actual_app_sha,
        "plan": plan_payload,
        "plan_sha256": actual_plan_sha,
        "plan_mode": plan_mode,
        "plan_verification": plan_verification,
    }


def ci_applicability_main(argv: list[str] | None = None) -> int:
    """CLI handler for ``engineering-ci ci-applicability`` with optional Plan Bundle output."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    bundle_flags = {
        "--plan-bundle-dir",
        "--run-id",
        "--run-attempt",
        "--use-native-tach",
    }
    has_bundle_flag = any(
        token in bundle_flags
        or any(token.startswith(f"{flag}=") for flag in bundle_flags)
        for token in raw_argv
    )
    if not has_bundle_flag:
        return ci_applicability.main(raw_argv)

    parser = ci_applicability.build_parser(
        description=(
            "Decide the planned native-check scope and compose a digest-pinned "
            "CI Plan Bundle for a cumulative candidate; read-only and fail-closed"
        )
    )
    parser.add_argument("--plan-bundle-dir", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--run-attempt")
    parser.add_argument("--use-native-tach", action="store_true")
    args = parser.parse_args(raw_argv)

    root = Path(args.root)
    try:
        changes = ci_applicability._changes(root, args)
        bundle = compose_ci_plan(
            root,
            changes,
            event=args.event,
            full=args.full,
            full_reason=args.full_reason,
            requested_base=args.before if args.snapshot == "push" else args.base,
            requested_head=args.after if args.snapshot == "push" else args.head,
            previous_commit=args.previous_commit,
            bundle_dir=args.plan_bundle_dir,
            run_id=args.run_id or None,
            run_attempt=args.run_attempt or None,
            use_native_tach=args.use_native_tach,
        )
    except (
        ci_applicability.ApplicabilityError,
        DispatchError,
        selection.SelectionError,
        OSError,
    ) as error:
        print(f"ci-applicability: {error}", file=sys.stderr)
        return 2

    ci_applicability._emit_outputs(
        args,
        bundle["applicability"],
        extra_github_lines=(
            f"plan_sha256={bundle['plan_sha256'] or ''}",
            f"plan_mode={bundle['plan_mode']}",
        ),
    )
    return 0


GATE_INPUTS_KIND: Literal["engineering-ci-gate-inputs"] = "engineering-ci-gate-inputs"
GATE_INPUTS_VERSION: Literal[2] = 2
_LOCAL_HANDOFF_KIND = "engineering-ci-local-actions-handoff"


def compose_current_gate_inputs(
    *,
    expected: Mapping[str, Any],
    universe: Mapping[str, Any],
    evaluated_at: Any,
    current_authorization: Mapping[str, Any],
    source_authority: Callable[..., Any],
    current_admission: Mapping[str, Any] | None = None,
    current_receipt: Mapping[str, Any] | None = None,
    historical_admission: Mapping[str, Any] | None = None,
    additional_admissions: Sequence[Mapping[str, Any]] = (),
    additional_receipts: Sequence[Mapping[str, Any]] = (),
    adjudications: Sequence[Mapping[str, Any]] = (),
    ruleset_observation: Mapping[str, Any] | None = None,
    raw_branch_rules: Any = None,
    raw_classic_protection: Any = None,
    contract_sample: bool = False,
    ref_scope_id: str | None = None,
    pre_dispatch_authorization: Mapping[str, Any] | None = None,
    pre_dispatch_evaluation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose final Actions current (T1-a) and historical (T2) Gate inputs (IP08.R4).

    Enforces the Actions-only boundary and final-time revalidation:

    - Rejects Local → Actions T1-b handoff inputs.
    - Re-validates final ``universe``, ``expected``, Profile authority window at
      ``evaluated_at``, and ``current_authorization`` rather than trusting
      pre-dispatch verdicts.
    - Never fabricates a current Receipt on legitimate all-T2 runs, and requires
      an independently closed/complete domain when zero obligations are due.
    - Projects all supplied Actions T1-a / T2 sources into a Mixed Gate v2
      Projection without running checks or re-admitting T2 evidence.
    """
    try:
        assessed_at = required_assessment._datetime(
            evaluated_at, "assessment_evaluated_at_invalid"
        )
        scope = required_assessment._select_expected_scope(expected, ref_scope_id)
        checks = required_assessment._verify_expected_scope(scope)
        normalized_universe = required_assessment._validate_universe(universe)
    except required_assessment.RequiredAssessmentError as error:
        raise DispatchError(error.code) from error

    authority_verified, authority_reasons = required_assessment._authority_fact(
        normalized_universe, assessed_at
    )
    if not authority_verified:
        raise DispatchError(
            authority_reasons[0]
            if authority_reasons
            else "profile_authority_unverified"
        )

    try:
        check_waivers = required_assessment._authorized_check_waivers(scope)
        associations = required_assessment.build_obligation_associations(
            normalized_universe,
            expected,
            evaluated_at=assessed_at,
            ref_scope_id=ref_scope_id,
            check_waivers=check_waivers,
            _normalized=(
                normalized_universe,
                scope,
                checks,
                assessed_at,
                check_waivers,
            ),
        )
    except required_assessment.RequiredAssessmentError as error:
        raise DispatchError(error.code) from error

    if associations["cross_check_reasons"]:
        raise DispatchError(associations["cross_check_reasons"][0])

    evaluation = required_assessment._projection_evaluation(normalized_universe)
    try:
        authorization, authorization_ref = admission.bind_projection_authorization(
            dict(current_authorization), evaluation
        )
    except admission.AdmissionError as error:
        raise DispatchError(error.code) from error

    auth_changed = False
    if pre_dispatch_authorization is not None:
        if not isinstance(pre_dispatch_authorization, Mapping):
            raise DispatchError("gate_inputs_pre_dispatch_context_invalid")
        auth_changed = any(
            pre_dispatch_authorization.get(key) != authorization.get(key)
            for key in ("target_ref", "phase", "action", "candidate_digest")
        )
    eval_changed = False
    if pre_dispatch_evaluation is not None:
        if not isinstance(pre_dispatch_evaluation, Mapping):
            raise DispatchError("gate_inputs_pre_dispatch_context_invalid")
        eval_changed = _sha256_ref(
            _canonical_json_bytes(dict(pre_dispatch_evaluation))
        ) != _sha256_ref(_canonical_json_bytes(evaluation))

    if not isinstance(additional_admissions, (list, tuple)):
        raise DispatchError("gate_inputs_sources_invalid")
    if not isinstance(additional_receipts, (list, tuple)):
        raise DispatchError("gate_inputs_receipts_invalid")

    sources: list[dict[str, Any]] = []
    for item in (current_admission, historical_admission, *additional_admissions):
        if item is None:
            continue
        if not isinstance(item, Mapping):
            raise DispatchError("gate_inputs_sources_invalid")
        if item.get("kind") == _LOCAL_HANDOFF_KIND:
            raise DispatchError("gate_inputs_local_handoff_not_permitted")
        sources.append(dict(item))

    receipts_list: list[dict[str, Any]] = []
    for item in (current_receipt, *additional_receipts):
        if item is None:
            continue
        if not isinstance(item, Mapping):
            raise DispatchError("gate_inputs_receipts_invalid")
        receipts_list.append(dict(item))

    parsed_ruleset: dict[str, Any] | None = None
    target_ref = authorization["target_ref"]
    expected_branch = (
        target_ref.removeprefix("refs/heads/")
        if target_ref.startswith("refs/heads/")
        else None
    )
    if ruleset_observation is not None:
        if (
            not isinstance(ruleset_observation, Mapping)
            or ruleset_observation.get("kind") != "github-ruleset-observation"
        ):
            raise DispatchError("ruleset_observation_invalid")
        observed_branch = ruleset_observation.get("branch")
        if (
            expected_branch is None
            or not expected_branch.strip()
            or not isinstance(observed_branch, str)
            or not observed_branch.strip()
            or observed_branch != expected_branch
        ):
            raise DispatchError("ruleset_observation_target_mismatch")
        parsed_ruleset = dict(ruleset_observation)
    elif raw_branch_rules is not None or raw_classic_protection is not None:
        if expected_branch is None or not expected_branch.strip():
            raise DispatchError("ruleset_observation_target_mismatch")
        parsed_ruleset = required_assessment_protection.parse_ruleset_observation(
            branch=expected_branch,
            branch_rules=raw_branch_rules if raw_branch_rules is not None else [],
            branch_rules_visibility=(
                "readable" if raw_branch_rules is not None else "absent"
            ),
            branch_protection=raw_classic_protection,
            branch_protection_visibility=(
                "readable" if raw_classic_protection is not None else "absent"
            ),
        )

    due_check_refs = list(associations["due_check_refs"])
    due_non_check_refs = list(associations["due_non_check_refs"])
    domain_closed_complete = (
        normalized_universe["universe_status"] == "complete"
        and normalized_universe["governance_domain"]["closure_status"] == "closed"
        and scope.get("status") == "complete"
    )
    if not due_check_refs and not due_non_check_refs and not domain_closed_complete:
        raise DispatchError("empty_obligations_domain_unproven")

    mixed_projection: dict[str, Any] | None = None
    if not sources:
        if due_check_refs or not domain_closed_complete:
            raise DispatchError("gate_inputs_sources_missing")
        if receipts_list:
            raise DispatchError("admission_receipt_mismatch")
    else:
        has_t1_source = any(
            src.get("kind") == admission.ADMISSION_KIND for src in sources
        )
        if not has_t1_source and receipts_list:
            raise DispatchError("admission_receipt_mismatch")
        try:
            mixed_projection = admission.project_mixed_gate_admission(
                sources,
                expected=dict(expected),
                evaluation=evaluation,
                current_authorization=dict(current_authorization),
                source_authority=source_authority,
                receipts=receipts_list,
                adjudications=list(adjudications),
                assessed_at=assessed_at.isoformat(),
                contract_sample=contract_sample,
                ref_scope_id=ref_scope_id,
            )
        except admission.AdmissionError as error:
            raise DispatchError(error.code) from error

    all_historical = bool(sources) and all(
        src.get("kind") == admission.HISTORICAL_REUSE_KIND for src in sources
    )
    return {
        "kind": GATE_INPUTS_KIND,
        "schema_version": GATE_INPUTS_VERSION,
        "scope_id": associations["scope_id"],
        "expected_set_ref": associations["expected_set_ref"],
        "universe_ref": associations["universe_ref"],
        "evaluated_at": assessed_at.isoformat(),
        "current_authorization": authorization,
        "current_authorization_ref": authorization_ref,
        "evaluation": evaluation,
        "obligation_associations": associations,
        "ruleset_observation": parsed_ruleset,
        "admission": mixed_projection,
        "receipts": list(receipts_list),
        "receipt": receipts_list[0] if len(receipts_list) == 1 else None,
        "all_historical": all_historical,
        "due_check_refs": due_check_refs,
        "due_non_check_refs": due_non_check_refs,
        "revalidated_against_final_context": True,
        "authorization_changed_since_pre_dispatch": auth_changed,
        "evaluation_changed_since_pre_dispatch": eval_changed,
    }
