"""Single CI Plan producer and verifiable Plan Bundle handoff (IP02.C1).

Composes ONE bound CI applicability decision and ONE bound Selection Plan
together into a digest-pinned Plan Bundle directory:

- ``ci-applicability.json`` — planned-scope applicability report
- ``plan.json`` — full immutable Selection Plan (never truncated to 256 paths)
- ``plan-bundle-manifest.json`` — bundle manifest binding exact SHA-256 digests
  for ``plan.json`` and ``ci-applicability.json`` plus candidate/run identity

Consumers verify exact SHA-256 digests and Plan validity via
:func:`read_ci_plan_bundle` before using any Plan from an artifact handoff.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from .. import ci_applicability, git_source, selection
from .._io import ReadContract, commit_bytes, observe_bytes
from ..identity import wire as identity_wire
from ..planning import verification as planning_verification

CI_PLAN_BUNDLE_KIND = "engineering-ci-plan-bundle-manifest"
CI_PLAN_BUNDLE_VERSION = 1
MAX_BUNDLE_FILE_BYTES = 16 * 1024 * 1024
PLAN_FILENAME = "plan.json"
APPLICABILITY_FILENAME = "ci-applicability.json"
MANIFEST_FILENAME = "plan-bundle-manifest.json"

_VALID_PLAN_MODES = frozenset({"full", "selected", "no_work"})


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
    use_native_tach: bool = False,
    applicability_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose ONE bound CI applicability report, Selection Plan and bundle manifest.

    Computes exact SHA-256 digests over serialized ``plan.json`` and
    ``ci-applicability.json`` bytes (never over truncated path summaries). When
    ``bundle_dir`` is provided, writes all bundle members atomically.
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
    applicability_bytes = _canonical_json_bytes(applicability)
    applicability_sha256 = _sha256_ref(applicability_bytes)

    checks = applicability.get("layer_3_planned_scope", {}).get("checks") or ()
    jobs_map = {
        str(item["name"]): item.get("status") == "applicable"
        for item in checks
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    tests_applicable = bool(jobs_map.get("tests", False))
    any_applicable = any(jobs_map.values())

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
    selection_summary: dict[str, Any] | None = None

    if changes is None:
        plan_status = "unavailable_no_changeset"
        plan_mode = "full" if (full or any_applicable) else "no_work"
    elif not cfg_path.is_file():
        plan_status = "unavailable_no_config"
        plan_mode = "full" if (full or any_applicable) else "no_work"
    else:
        try:
            cfg = selection.load_config(cfg_path)
            sel = selection.select(
                changes,
                cfg,
                root=root_path,
                full=bool(full),
                use_native_tach=use_native_tach,
            )
            composed = selection.plan(
                sel,
                config=cfg,
                config_path=cfg_path,
                root=root_path,
                use_native_tach=use_native_tach,
            )
            plan_payload = composed
        except selection.SelectionError as error:
            raise DispatchError(error.code) from error

        planning_verification.validate_plan(
            composed, root=root_path, error_type=DispatchError
        )
        plan_bytes = _canonical_json_bytes(composed)
        plan_sha256 = _sha256_ref(plan_bytes)
        plan_status = "composed"

        if full or sel.full_tests or sel.escalated:
            plan_mode = "full"
        elif tests_applicable and sel.tests:
            plan_mode = "selected"
        elif tests_applicable:
            # Fail closed: if CI applicability marks tests applicable but
            # selector returned no targeted tests, never drop verification.
            plan_mode = "full"
        else:
            plan_mode = "no_work"

        inputs_block = composed.get("inputs") or {}
        tach_block = inputs_block.get("tach") if isinstance(inputs_block, dict) else {}
        gen_block = composed.get("generator") or {}
        selection_summary = {
            "status": sel.status,
            "escalated": bool(sel.escalated),
            "full_tests": bool(sel.full_tests),
            "test_target_count": len(sel.tests),
            "config_sha256": gen_block.get("config_sha256"),
            "tach_sha256": gen_block.get("tach_sha256"),
            "tach_graph_status": (
                tach_block.get("graph_status") if isinstance(tach_block, dict) else None
            ),
            "tach_graph_digest": (
                tach_block.get("graph_digest") if isinstance(tach_block, dict) else None
            ),
        }

    candidate = applicability.get("layer_2_candidate") or {}
    manifest: dict[str, Any] = {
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
        "candidate": {
            "snapshot": candidate.get("snapshot"),
            "base_commit": candidate.get("base_commit"),
            "head_commit": candidate.get("head_commit"),
            "tree": candidate.get("tree"),
            "identity_status": candidate.get("identity_status"),
            "candidate_status": candidate.get("status"),
            "candidate_reason": candidate.get("reason"),
        },
        "checks": jobs_map,
    }
    if selection_summary is not None:
        manifest["selection_summary"] = selection_summary

    written_dir: str | None = None
    if bundle_dir is not None:
        out_dir = Path(bundle_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        commit_bytes(out_dir / APPLICABILITY_FILENAME, applicability_bytes)
        if plan_bytes is not None:
            commit_bytes(out_dir / PLAN_FILENAME, plan_bytes)
        commit_bytes(out_dir / MANIFEST_FILENAME, _canonical_json_bytes(manifest))
        written_dir = str(out_dir)

    return {
        "manifest": manifest,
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
    verify_plan: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Read and cryptographically verify a CI Plan Bundle directory (fail-closed)."""
    base_dir = Path(bundle_dir)
    if not base_dir.is_dir():
        raise DispatchError("plan_bundle_dir_missing")

    manifest_path = _safe_bundle_member(
        base_dir, MANIFEST_FILENAME, code="plan_bundle_manifest_invalid"
    )
    manifest, _manifest_raw, manifest_sha256 = _read_bounded_json(
        manifest_path,
        missing_code="plan_bundle_manifest_missing",
        invalid_code="plan_bundle_manifest_invalid",
    )
    if manifest.get("kind") != CI_PLAN_BUNDLE_KIND:
        raise DispatchError("plan_bundle_manifest_invalid")
    try:
        version = identity_wire.parse_version(manifest.get("schema_version"), "schema")
    except identity_wire.WireError as error:
        raise DispatchError("plan_bundle_schema_unsupported") from error
    if version != CI_PLAN_BUNDLE_VERSION:
        raise DispatchError("plan_bundle_schema_unsupported")

    plan_mode = manifest.get("plan_mode")
    if plan_mode not in _VALID_PLAN_MODES:
        raise DispatchError("plan_bundle_mode_invalid")

    app_file = manifest.get("applicability_file")
    app_path = _safe_bundle_member(
        base_dir, app_file, code="plan_bundle_applicability_invalid"
    )
    applicability, _app_raw, actual_app_sha = _read_bounded_json(
        app_path,
        missing_code="plan_bundle_applicability_missing",
        invalid_code="plan_bundle_applicability_invalid",
    )
    declared_app_sha = manifest.get("applicability_sha256")
    if not isinstance(declared_app_sha, str) or actual_app_sha != declared_app_sha:
        raise DispatchError("plan_bundle_applicability_digest_mismatch")
    if (
        expected_applicability_sha256 is not None
        and actual_app_sha != expected_applicability_sha256
    ):
        raise DispatchError("plan_bundle_applicability_digest_mismatch")

    plan_file = manifest.get("plan_file")
    declared_plan_sha = manifest.get("plan_sha256")
    plan_payload: dict[str, Any] | None = None
    actual_plan_sha: str | None = None

    if plan_file is not None or declared_plan_sha is not None:
        if not isinstance(plan_file, str) or not isinstance(declared_plan_sha, str):
            raise DispatchError("plan_bundle_manifest_invalid")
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
        if verify_plan:
            planning_verification.validate_plan(
                plan_payload, root=root, error_type=DispatchError
            )
    elif expected_plan_sha256 is not None:
        raise DispatchError("plan_bundle_plan_missing")

    return {
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "applicability": applicability,
        "applicability_sha256": actual_app_sha,
        "plan": plan_payload,
        "plan_sha256": actual_plan_sha,
        "plan_mode": plan_mode,
    }


def _write_github_output_with_plan(
    path: str | Path,
    report: dict[str, Any],
    *,
    plan_sha256: str | None,
    plan_mode: str,
) -> None:
    lines = [
        f"{check['name'].replace('-', '_')}="
        f"{'true' if check['status'] == 'applicable' else 'false'}"
        for check in report["layer_3_planned_scope"]["checks"]
    ]
    lines.append(f"candidate_status={report['layer_2_candidate']['status']}")
    lines.append("applicability=recorded")
    lines.append(f"plan_sha256={plan_sha256 or ''}")
    lines.append(f"plan_mode={plan_mode}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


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

    parser = argparse.ArgumentParser(
        prog="engineering-ci ci-applicability",
        description=(
            "Decide the planned native-check scope and compose a digest-pinned "
            "CI Plan Bundle for a cumulative candidate; read-only and fail-closed"
        ),
    )
    parser.add_argument("--root", default=".")
    parser.add_argument("--event", default="local")
    parser.add_argument("--snapshot", choices=("commit", "push"), default="commit")
    parser.add_argument("--base")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument("--previous-commit")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--full-reason")
    parser.add_argument("--output")
    parser.add_argument("--github-output")
    parser.add_argument("--summary")
    parser.add_argument("--json", action="store_true")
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

    report = bundle["applicability"]
    if args.output:
        ci_applicability._write_json(args.output, report)
    if args.github_output:
        _write_github_output_with_plan(
            args.github_output,
            report,
            plan_sha256=bundle["plan_sha256"],
            plan_mode=bundle["plan_mode"],
        )
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as handle:
            handle.write(ci_applicability._summary_markdown(report))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        ci_applicability._print_summary(report)
    return 0
