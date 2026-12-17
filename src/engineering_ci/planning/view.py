"""Presence-aware PlanView, ChangeSet projection/reader and shared Expected scope contracts.

This module provides the consumer-facing read models shared across Host
execution, Dagger execution, Verify diagnostics, Plan contract validation,
Reconciliation and Required Assessment without importing ``selection`` or
``expected_checks``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .. import git_source
from ..identity import wire as identity_wire

EXPECTED_VERSION = 1
EXPECTED_V2 = 2
EXPECTED_VERSIONS = frozenset({EXPECTED_VERSION, EXPECTED_V2})
EXPECTED_KIND = "engineering-ci-expected-checks"
EXPECTED_STATUSES = frozenset({"complete", "partial", "unknown"})
CHECK_SCOPE_STATUSES = frozenset(
    {
        "selected",
        "unknown",
        "not_applicable",
        "targeted",
        "escalated",
        "no_tests",
        "no_changes",
    }
)

_SHA256_REF_RE = re.compile(r"sha256:[0-9a-f]{64}")

_V1_ENTRY_FIELDS = (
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
    "expected_check_ref",
)

_V2_ENTRY_FIELDS = (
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
    "expected_check_ref",
)


class PlanViewError(ValueError):
    """Raised when a Plan, ChangeSet or Expected scope payload is invalid."""

    def __init__(self, code: str, *, native_code: str | None = None) -> None:
        self.code = code
        self.native_code = native_code
        super().__init__(code)


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _parse_expected_version(
    value: object, *, error_type: type[ValueError] = PlanViewError
) -> int:
    try:
        version = identity_wire.parse_version(value, "schema")
    except identity_wire.WireError as error:
        raise error_type("expected_checks_schema_unsupported") from error
    if version not in EXPECTED_VERSIONS:
        raise error_type("expected_checks_schema_unsupported")
    return version


def entry_identity(entry: Mapping[str, Any]) -> str:
    """Canonical digest over one Expected Check entry excluding ``expected_check_ref``."""
    payload = {
        key: value for key, value in entry.items() if key != "expected_check_ref"
    }
    return _canonical_digest(payload)


def set_identity(
    checks: Sequence[Mapping[str, Any]],
    non_check_obligations: Sequence[Any] = (),
    *,
    schema_version: int = EXPECTED_VERSION,
    error_type: type[ValueError] = PlanViewError,
) -> str:
    """Canonical digest over an Expected Check set and optional non-check obligations."""
    version = _parse_expected_version(schema_version, error_type=error_type)
    non_check = list(non_check_obligations or ())
    if version == EXPECTED_VERSION and not non_check:
        return _canonical_digest(list(checks))
    return _canonical_digest(
        {"checks": list(checks), "non_check_obligations": non_check}
    )


def scope_identity(
    consumer: Any,
    profile_ref: Any,
    profile_source: Any,
    event_ref: Any,
    source_ref: Any,
    selection_rule_ref: Any,
    hygiene_rule_ref: Any = None,
    sources_rule_ref: Any = None,
    *,
    profile_sha256: str | None = None,
    evaluated_at: str | None = None,
) -> str:
    """Canonical scope identifier shared by v1 and v2 Expected projections."""
    payload: dict[str, Any] = {
        "consumer": consumer,
        "profile_ref": profile_ref,
        "profile_source": profile_source,
        "event_ref": event_ref,
        "source_ref": source_ref,
        "selection_rule_ref": selection_rule_ref,
    }
    if hygiene_rule_ref is not None:
        payload["hygiene_rule_ref"] = hygiene_rule_ref
    if sources_rule_ref is not None:
        payload["sources_rule_ref"] = sources_rule_ref
    if profile_sha256 is not None:
        payload["profile_sha256"] = profile_sha256
    if evaluated_at is not None:
        payload["evaluated_at"] = evaluated_at
    return _canonical_digest(payload)


def baseline_ref_for_changes(changeset: Any) -> dict[str, Any] | None:
    """Single authoritative baseline_ref projection for a ChangeSet or plan git dict."""
    if isinstance(changeset, Mapping):
        ref_action = changeset.get("ref_action")
        baseline_status = changeset.get("baseline_status")
        base_tree = changeset.get("base_tree")
        base_commit = changeset.get("base_commit")
        head_commit = changeset.get("head_commit")
    else:
        ref_action = getattr(changeset, "ref_action", None)
        baseline_status = getattr(changeset, "baseline_status", None)
        base_tree = getattr(changeset, "base_tree", None)
        base_commit = getattr(changeset, "base_commit", None)
        head_commit = getattr(changeset, "head_commit", None)
    if baseline_status == "unborn":
        return {"base_tree": base_tree, "baseline_status": baseline_status}
    if ref_action in {"create", "delete", "force_update"} or baseline_status in {
        "policy",
        "not_applicable",
        "old_object_unavailable",
        "unknown",
    }:
        return {
            "base_commit": base_commit,
            "head_commit": head_commit,
            "baseline_status": baseline_status,
            "ref_action": ref_action,
        }
    return {"base_commit": base_commit} if base_commit else None


@dataclass(frozen=True, slots=True)
class PlanView:
    """Presence-aware consumer view over one immutable Selection Plan.

    Distinguishes declared checks, dispatch-eligible checks, Expected required
    instances, test targets/producer, prerequisites, per-ref views and original
    plan identity without truthiness fallback between top-level and nested scope.
    """

    schema_version: int
    declared_checks: tuple[str, ...]
    check_scope: tuple[dict[str, Any], ...]
    scope_source: Literal["top_level", "nested_selection", "legacy_checks", "empty"]
    has_explicit_scope: bool
    eligible_checks: tuple[dict[str, Any], ...]
    scoped_active_check_names: frozenset[str]
    required_instances: tuple[dict[str, Any], ...]
    test_targets: tuple[str, ...]
    framework: str
    test_producer: dict[str, Any]
    prerequisites: tuple[str, ...]
    ref_views: tuple[dict[str, Any], ...]
    original_plan_ref: dict[str, Any]


def _validate_scope_list(
    raw: object, *, error_type: type[ValueError]
) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise error_type("check_scope_invalid")
    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not item["name"]
            or not isinstance(item.get("status"), str)
            or not item["status"]
        ):
            raise error_type("check_scope_invalid")
        if item["status"] not in CHECK_SCOPE_STATUSES:
            raise error_type("check_scope_status_unsupported")
        name = item["name"]
        if name in seen_names:
            raise error_type("check_scope_duplicate")
        seen_names.add(name)
        items.append(dict(item))
    return items


def read_plan_view(
    plan: Mapping[str, Any], *, error_type: type[ValueError] = PlanViewError
) -> PlanView:
    """Read a Plan using explicit presence rules instead of truthiness fallback.

    Rules:
    - Top-level ``check_scope`` and nested ``selection.check_scope`` are read
      by key presence, never ``or``.
    - When both are present and differ (including top-level ``[]`` vs non-empty
      nested scope), fail closed with ``check_scope_conflict``.
    - Explicit empty ``check_scope: []`` is a known empty scope and never falls
      back to ``selection.checks``.
    - When both scopes are absent and ``selection.checks`` is declared, derive
      legacy entries with ``status="unknown"`` rather than ``"selected"``.
    """
    if not isinstance(plan, Mapping):
        raise error_type("plan_invalid")
    chosen = plan.get("selection")
    if not isinstance(chosen, Mapping):
        raise error_type("plan_invalid")
    raw_version = plan.get("schema_version", 1)
    try:
        parsed_version = identity_wire.parse_version(raw_version, "schema")
    except identity_wire.WireError as error:
        raise error_type("plan_schema_unsupported") from error
    if not isinstance(parsed_version, int):
        raise error_type("plan_schema_unsupported")
    schema_version = parsed_version

    has_top = "check_scope" in plan
    has_nested = "check_scope" in chosen
    top_scope = (
        _validate_scope_list(plan["check_scope"], error_type=error_type)
        if has_top
        else None
    )
    nested_scope = (
        _validate_scope_list(chosen["check_scope"], error_type=error_type)
        if has_nested
        else None
    )
    if top_scope is not None and nested_scope is not None:
        if top_scope != nested_scope:
            raise error_type("check_scope_conflict")
        scope_items = top_scope
        scope_source: Literal[
            "top_level", "nested_selection", "legacy_checks", "empty"
        ] = "top_level"
        has_explicit_scope = True
    elif top_scope is not None:
        scope_items = top_scope
        scope_source = "top_level"
        has_explicit_scope = True
    elif nested_scope is not None:
        scope_items = nested_scope
        scope_source = "nested_selection"
        has_explicit_scope = True
    elif isinstance(chosen.get("checks"), list) and chosen["checks"]:
        scope_items = [
            {"name": name, "status": "unknown"}
            for name in chosen["checks"]
            if isinstance(name, str) and name
        ]
        scope_source = "legacy_checks"
        has_explicit_scope = False
    else:
        scope_items = []
        scope_source = "empty"
        has_explicit_scope = False

    declared_checks = tuple(
        name for name in (chosen.get("checks") or ()) if isinstance(name, str) and name
    )
    tests = tuple(
        target for target in (chosen.get("tests") or ()) if isinstance(target, str)
    )
    raw_framework = chosen.get("framework", "unittest")
    framework = raw_framework if isinstance(raw_framework, str) else "unittest"
    if chosen.get("status") == "blocked" and tests:
        raise error_type("blocked_plan_has_test_targets")
    if tests and has_explicit_scope:
        for item in scope_items:
            if item.get("name") == framework and item.get("status") in {
                "not_applicable",
                "no_tests",
                "no_changes",
            }:
                raise error_type("framework_scope_conflict")

    active_scope_items = [
        item for item in scope_items if item.get("status") in {"selected", "unknown"}
    ]
    scoped_active_names = frozenset(item["name"] for item in active_scope_items)
    if tests:
        eligible = tuple(
            item for item in active_scope_items if item.get("name") != framework
        )
    else:
        eligible = tuple(active_scope_items)

    expected_obj = plan.get("expected_checks")
    required_instances: list[dict[str, Any]] = []
    if isinstance(expected_obj, Mapping) and isinstance(
        expected_obj.get("checks"), list
    ):
        for entry in expected_obj["checks"]:
            if isinstance(entry, Mapping):
                required_instances.append(dict(entry))

    prerequisites = tuple(
        item
        for item in (chosen.get("prerequisites") or ())
        if isinstance(item, str) and item
    )
    raw_per_ref = chosen.get("per_ref")
    ref_views = (
        tuple(dict(item) for item in raw_per_ref if isinstance(item, Mapping))
        if isinstance(raw_per_ref, list)
        else ()
    )
    test_producer = {
        "name": framework,
        "status": chosen.get("status"),
        "targets": list(tests),
        "full_tests": bool(chosen.get("full_tests", False)),
        "escalated": bool(chosen.get("escalated", False)),
    }
    git_block = plan.get("git")
    original_plan_ref = {
        "kind": plan.get("kind"),
        "schema_version": schema_version,
        "generator": dict(plan["generator"])
        if isinstance(plan.get("generator"), Mapping)
        else None,
        "git": dict(git_block) if isinstance(git_block, Mapping) else None,
    }
    return PlanView(
        schema_version=schema_version,
        declared_checks=declared_checks,
        check_scope=tuple(scope_items),
        scope_source=scope_source,
        has_explicit_scope=has_explicit_scope,
        eligible_checks=eligible,
        scoped_active_check_names=scoped_active_names,
        required_instances=tuple(required_instances),
        test_targets=tests,
        framework=framework,
        test_producer=test_producer,
        prerequisites=prerequisites,
        ref_views=ref_views,
        original_plan_ref=original_plan_ref,
    )


def project_changeset(
    changeset: git_source.ChangeSet,
    *,
    root: Path | str,
    content_binding: dict[str, Any] | None = None,
    source_tree_id: str | None = None,
    source_tree_id_version: int | None = None,
) -> dict[str, Any]:
    """Project one authoritative ChangeSet into the Plan ``git`` wire payload.

    Emits explicit ``comparison_status``, ``comparison_reason`` and
    ``deleted_scope_status`` so downstream consumers never infer completeness
    from field presence alone.
    """
    payload: dict[str, Any] = {
        "repo_root": str(Path(root).resolve()),
        "base_ref": changeset.base_ref,
        "head_ref": changeset.head_ref,
        "base_commit": changeset.base_commit,
        **(
            {"base_tree": changeset.base_tree}
            if changeset.base_tree is not None
            else {}
        ),
        "base_tip": changeset.base_tip,
        "head_commit": changeset.head_commit,
        "tree": changeset.tree,
        "worktree_dirty": changeset.worktree_dirty,
        "snapshot": changeset.snapshot,
        "index_tree": changeset.index_tree,
        "index_file": changeset.index_file,
        "merge_tree": changeset.merge_tree,
        "execution_tree": changeset.execution_tree,
        "references": list(changeset.references),
        "changed_paths": list(changeset.paths),
        "deleted_paths": list(changeset.deleted_paths),
        "ref_action": changeset.ref_action,
        "object_type": changeset.object_type,
        "force_push": changeset.force_push,
        "baseline_status": changeset.baseline_status,
        "non_check_obligations": list(changeset.non_check_obligations),
        "comparison_status": changeset.comparison_status,
        "comparison_reason": changeset.comparison_reason,
        "deleted_scope_status": changeset.deleted_scope_status,
        "content_binding": content_binding,
        "source_tree_id": source_tree_id,
    }
    if changeset.raw_before is not None:
        payload["raw_before"] = changeset.raw_before
    if changeset.raw_after is not None:
        payload["raw_after"] = changeset.raw_after
    if source_tree_id_version is not None:
        payload["source_tree_id_version"] = source_tree_id_version
    return payload


def read_changeset(
    plan_or_git: Mapping[str, Any],
    root: Path | str,
    *,
    extra_paths: Sequence[str] = (),
    error_type: type[ValueError] = PlanViewError,
) -> git_source.ChangeSet:
    """Reconstruct a ChangeSet from a Plan ``git`` payload strictly from explicit facts.

    ``comparison_status`` is authoritative and must be explicit; missing
    ``comparison_status`` never infers ``complete=True`` from ``base_commit`` /
    ``changed_paths`` presence. Contradictory combinations (such as
    ``comparison_status="complete"`` alongside a non-empty ``comparison_reason`` /
    ``error`` or an ``unknown`` / ``old_object_unavailable`` baseline) fail closed
    to ``complete=False``.
    """
    if not isinstance(plan_or_git, Mapping):
        raise error_type("git_invalid")
    git = (
        plan_or_git["git"]
        if "git" in plan_or_git and isinstance(plan_or_git["git"], Mapping)
        else plan_or_git
    )
    if not isinstance(git, Mapping):
        raise error_type("git_invalid")

    ref_action = git.get("ref_action")
    baseline_status = git.get("baseline_status")
    has_changed = "changed_paths" in git and isinstance(git.get("changed_paths"), list)
    comparison_status = git.get("comparison_status")
    comparison_reason = git.get("comparison_reason")
    if comparison_reason is None and isinstance(git.get("error"), str):
        comparison_reason = git.get("error")
    reason_str = (
        comparison_reason.strip()
        if isinstance(comparison_reason, str) and comparison_reason.strip()
        else None
    )
    unknown_baseline = ref_action != "delete" and baseline_status in {
        "unknown",
        "old_object_unavailable",
    }

    raw_refs = git.get("references")
    has_baseline = bool(git.get("base_commit") or git.get("base_tree")) or (
        git.get("snapshot") == "multi"
        and isinstance(raw_refs, list)
        and bool(raw_refs)
        and all(
            isinstance(ref, Mapping) and ref.get("complete") is True for ref in raw_refs
        )
    )
    is_legacy_v1 = "git" in plan_or_git and plan_or_git.get("schema_version") == 1
    if comparison_status is not None:
        if comparison_status == "deleted":
            complete = ref_action == "delete" and reason_str is None
            error = None if complete else (reason_str or "plan_git_deleted_mismatch")
        elif comparison_status == "complete":
            complete = (
                reason_str is None
                and not unknown_baseline
                and (has_baseline or ref_action == "delete")
                and has_changed
            )
            error = (
                None
                if complete
                else (
                    reason_str
                    or (
                        "plan_git_baseline_unknown"
                        if unknown_baseline
                        else "plan_git_incomplete"
                    )
                )
            )
        elif comparison_status == "incomplete":
            complete = False
            error = reason_str or "plan_git_incomplete"
        else:
            complete = False
            error = "plan_git_comparison_status_unsupported"
    else:
        # Never infer complete=True from field presence for current Plans
        # (schema_version >= 2) or bare git payloads without comparison_status.
        # Only historical schema_version == 1 Plans (which pre-dated explicit
        # comparison_status) retain their original v1 baseline/paths contract
        # while still refusing explicit errors or unknown baselines.
        complete = (
            is_legacy_v1
            and reason_str is None
            and not unknown_baseline
            and (has_baseline or ref_action == "delete")
            and has_changed
        )
        error = (
            None
            if complete
            else (
                reason_str
                or (
                    "plan_git_baseline_unknown"
                    if unknown_baseline
                    else "plan_git_comparison_status_missing"
                )
            )
        )

    deleted_scope_status = git.get("deleted_scope_status")
    if deleted_scope_status == "resolved":
        deleted_resolved = "deleted_paths" in git and isinstance(
            git.get("deleted_paths"), list
        )
    elif deleted_scope_status == "unknown":
        deleted_resolved = False
    elif deleted_scope_status is None and is_legacy_v1:
        deleted_resolved = "deleted_paths" in git and isinstance(
            git.get("deleted_paths"), list
        )
    else:
        deleted_resolved = False

    raw_paths = git.get("changed_paths")
    paths = tuple(str(p) for p in raw_paths) if isinstance(raw_paths, list) else ()
    raw_deleted = git.get("deleted_paths")
    deleted = (
        tuple(str(p) for p in raw_deleted) if isinstance(raw_deleted, list) else ()
    )
    references = (
        tuple(dict(item) for item in raw_refs if isinstance(item, Mapping))
        if isinstance(raw_refs, list)
        else ()
    )
    raw_non_check = git.get("non_check_obligations")
    non_check = (
        tuple(str(item) for item in raw_non_check)
        if isinstance(raw_non_check, list)
        else ()
    )

    generated = tuple(
        sorted(
            {
                str(p).replace("\\", "/")
                for p in extra_paths
                if isinstance(p, str) and p.strip()
            }
        )
    )
    target_tree = git.get("execution_tree")
    snapshot = str(git.get("snapshot") or ("commit" if target_tree else "worktree"))

    return git_source.ChangeSet(
        root=Path(root),
        base_ref=str(git.get("base_ref") or ""),
        head_ref=str(git.get("head_ref") or "HEAD"),
        base_commit=git.get("base_commit"),
        base_tree=git.get("base_tree"),
        head_commit=git.get("head_commit"),
        tree=git.get("tree")
        or (target_tree if snapshot in {"commit", "push"} else None),
        paths=paths,
        worktree_dirty=bool(git.get("worktree_dirty")),
        complete=complete,
        error=error,
        snapshot=snapshot,
        index_tree=git.get("index_tree")
        or (target_tree if snapshot == "index" else None),
        index_file=git.get("index_file"),
        merge_tree=git.get("merge_tree")
        or (target_tree if snapshot == "pr_merge" else None),
        references=references,
        base_tip=git.get("base_tip"),
        deleted_paths=deleted,
        deleted_paths_resolved=deleted_resolved,
        generated_paths=generated,
        ref_action=ref_action,
        object_type=git.get("object_type"),
        force_push=bool(git.get("force_push", False)),
        baseline_status=baseline_status,
        non_check_obligations=non_check,
        raw_before=git.get("raw_before")
        if isinstance(git.get("raw_before"), str)
        else None,
        raw_after=git.get("raw_after")
        if isinstance(git.get("raw_after"), str)
        else None,
    )


def _sha256_ref(
    value: object, code: str, *, error_type: type[ValueError] = PlanViewError
) -> str:
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise error_type(code)
    return value


def select_expected_scope(
    expected: object,
    ref_scope_id: str | None = None,
    *,
    require_v2: bool = False,
    error_type: type[ValueError] = PlanViewError,
) -> dict[str, Any]:
    """Return one single-Ref Expected scope, never the aggregate multi-Ref container.

    Shared by Reconciliation (v1/v2) and Required Assessment (v2-only) while
    preserving exact schema-version and error-code boundaries.
    """
    if not isinstance(expected, dict):
        raise error_type("expected_invalid")
    if expected.get("kind") != EXPECTED_KIND:
        raise error_type("expected_kind_invalid")
    raw_version = expected.get("schema_version")
    if require_v2:
        if type(raw_version) is not int or raw_version != EXPECTED_V2:
            raise error_type("expected_schema_requires_v2")
        if expected.get("projection_source") != "effective_profile":
            raise error_type("expected_projection_source_unsupported")
        schema_version = EXPECTED_V2
    else:
        if type(raw_version) is not int or raw_version not in EXPECTED_VERSIONS:
            raise error_type("expected_schema_unsupported")
        schema_version = raw_version

    per_ref = expected.get("per_ref")
    if per_ref is not None:
        if ref_scope_id is None:
            raise error_type("expected_ref_scope_required")
        if not isinstance(per_ref, (list, tuple)):
            raise error_type("expected_invalid")
        matches = [
            item
            for item in per_ref
            if isinstance(item, dict) and item.get("scope_id") == ref_scope_id
        ]
        if len(matches) != 1:
            raise error_type("expected_ref_scope_unknown")
        ref = matches[0]
        ref_keys = (
            ("local_ref", "remote_ref", "ref_action", "source_ref")
            if require_v2
            else (
                "local_ref",
                "remote_ref",
                "ref_action",
                "force_push",
                "baseline_status",
                "source_ref",
            )
        )
        scope: dict[str, Any] = {
            "schema_version": schema_version,
            "status": ref.get("status"),
            "reason": ref.get("reason"),
            "consumer": expected.get("consumer"),
            "profile_ref": expected.get("profile_ref"),
            "profile_source": expected.get("profile_source"),
            "effective_profile": expected.get("effective_profile"),
            "selection_rule_ref": expected.get("selection_rule_ref"),
            "hygiene_rule_ref": expected.get("hygiene_rule_ref"),
            "sources_rule_ref": expected.get("sources_rule_ref"),
            "event_ref": ref.get("event_ref"),
            "source_ref": ref.get("source"),
            "checks": ref.get("checks", []),
            "non_check_obligations": ref.get("non_check_obligations", []),
            "scope_id": ref.get("scope_id"),
            "expected_set_ref": ref.get("expected_set_ref"),
            "consumer_completeness": "per_ref",
            "ref": {key: ref[key] for key in ref_keys if key in ref},
        }
        if require_v2:
            scope.update(
                per_ref=True,
                phase=expected.get("phase"),
                phase_status=expected.get("phase_status"),
                phase_proof=expected.get("phase_proof"),
                conflicts=ref.get("conflicts") or [],
                authority_status=expected.get("authority_status"),
                trusted_admission_status=expected.get("trusted_admission_status"),
            )
    else:
        if ref_scope_id is not None:
            raise error_type("expected_ref_scope_unexpected")
        scope = {
            "schema_version": schema_version,
            "status": expected.get("status"),
            "reason": expected.get("reason"),
            "consumer": expected.get("consumer"),
            "profile_ref": expected.get("profile_ref"),
            "profile_source": expected.get("profile_source"),
            "effective_profile": expected.get("effective_profile"),
            "selection_rule_ref": expected.get("selection_rule_ref"),
            "hygiene_rule_ref": expected.get("hygiene_rule_ref"),
            "sources_rule_ref": expected.get("sources_rule_ref"),
            "event_ref": expected.get("event_ref"),
            "source_ref": expected.get("source_ref"),
            "checks": expected.get("checks"),
            "non_check_obligations": expected.get("non_check_obligations", []),
            "scope_id": expected.get("scope_id"),
            "expected_set_ref": expected.get("expected_set_ref"),
            "consumer_completeness": expected.get("consumer_completeness"),
            "ref": {},
        }
        if require_v2:
            scope.update(
                per_ref=False,
                phase=expected.get("phase"),
                phase_status=expected.get("phase_status"),
                phase_proof=expected.get("phase_proof"),
                conflicts=expected.get("conflicts") or [],
                authority_status=expected.get("authority_status"),
                trusted_admission_status=expected.get("trusted_admission_status"),
            )

    if scope["status"] not in EXPECTED_STATUSES:
        raise error_type("expected_status_invalid")
    if not isinstance(scope["checks"], (list, tuple)):
        raise error_type("expected_checks_invalid")
    if not isinstance(scope["event_ref"], dict):
        raise error_type("expected_event_invalid")
    if not isinstance(scope["source_ref"], dict):
        raise error_type("expected_source_invalid")
    if require_v2:
        if scope["source_ref"].get("snapshot") == "multi":
            raise error_type("expected_multi_ref_requires_per_ref")
        if not isinstance(scope["selection_rule_ref"], dict):
            raise error_type("expected_selection_rule_invalid")
        if not isinstance(scope["non_check_obligations"], (list, tuple)):
            raise error_type("expected_non_check_obligations_invalid")
    else:
        if not isinstance(scope["selection_rule_ref"], dict):
            raise error_type("expected_selection_rule_invalid")
        if schema_version == EXPECTED_V2 and not isinstance(
            scope["effective_profile"], dict
        ):
            raise error_type("expected_effective_profile_missing")
        if scope["source_ref"].get("snapshot") == "multi":
            raise error_type("expected_multi_ref_requires_per_ref")
    return scope


def verify_expected_scope(
    scope: Mapping[str, Any],
    *,
    require_v2: bool = False,
    validate_profile_fn: Callable[[dict[str, Any]], Any] | None = None,
    validate_rule_ref_fn: Callable[[dict[str, Any]], Any] | None = None,
    error_type: type[ValueError] = PlanViewError,
) -> list[dict[str, Any]]:
    """Recompute immutable Expected identities and refuse tampered projections."""
    schema_version = scope.get(
        "schema_version", EXPECTED_V2 if require_v2 else EXPECTED_VERSION
    )
    profile = scope.get("effective_profile")
    if require_v2:
        if not isinstance(profile, dict):
            raise error_type("expected_profile_missing")
        if validate_profile_fn is not None:
            validate_profile_fn(profile)
        if scope.get("authority_status") not in {None, "verified", "unverified"}:
            raise error_type("expected_authority_status_invalid")
        if scope.get("trusted_admission_status", "not_evaluated") != "not_evaluated":
            raise error_type("expected_trust_claimed")
        profile_phase = profile.get("phase")
        scope_phase = scope.get("phase")
        phase_status = scope.get("phase_status")
        if profile_phase is not None:
            if scope_phase != profile_phase or phase_status not in {
                "unverified",
                "verified",
            }:
                raise error_type("expected_phase_status_invalid")
        elif scope_phase is not None or phase_status not in {None, "not_applicable"}:
            raise error_type("expected_phase_status_invalid")

    entry_fields = _V2_ENTRY_FIELDS if require_v2 else _V1_ENTRY_FIELDS
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in scope["checks"]:
        if not isinstance(entry, dict):
            raise error_type("expected_check_invalid")
        if any(key not in entry for key in entry_fields):
            raise error_type("expected_check_incomplete")
        ref = _sha256_ref(
            entry.get("expected_check_ref"),
            "expected_check_ref_invalid",
            error_type=error_type,
        )
        if ref in seen:
            raise error_type("expected_check_ref_duplicate")
        seen.add(ref)
        if entry_identity(entry) != ref:
            raise error_type("expected_check_ref_mismatch")
        if entry.get("event_ref") != scope["event_ref"]:
            raise error_type("expected_entry_event_mismatch")
        if entry.get("source_ref") != scope["source_ref"]:
            raise error_type("expected_entry_source_mismatch")
        if entry.get("selection_rule_ref") != scope["selection_rule_ref"]:
            raise error_type("expected_entry_rule_mismatch")
        if entry.get("profile_ref") != scope["profile_ref"]:
            raise error_type("expected_entry_profile_mismatch")
        if not isinstance(entry.get("applicability"), dict):
            raise error_type("expected_applicability_invalid")
        if require_v2:
            if not isinstance(entry.get("name"), str) or not entry["name"]:
                raise error_type("expected_check_invalid")
            if not isinstance(entry.get("required_by_obligations", []), list):
                raise error_type("expected_check_invalid")
        if not isinstance(entry.get("input_refs"), list):
            raise error_type("expected_input_refs_invalid")
        if (
            require_v2
            and entry.get("rule_ref") is not None
            and validate_rule_ref_fn is not None
        ):
            validate_rule_ref_fn(entry["rule_ref"])
        checks.append(entry)

    expected_set_ref = set_identity(
        checks,
        scope.get("non_check_obligations") or (),
        schema_version=EXPECTED_V2 if require_v2 else schema_version,
        error_type=error_type,
    )
    if expected_set_ref != _sha256_ref(
        scope.get("expected_set_ref"),
        "expected_set_ref_invalid",
        error_type=error_type,
    ):
        raise error_type("expected_set_ref_mismatch")

    profile_dict = profile if isinstance(profile, dict) else {}
    if not require_v2 and schema_version == EXPECTED_VERSION:
        computed_scope = scope_identity(
            scope.get("consumer"),
            scope.get("profile_ref"),
            scope.get("profile_source"),
            scope["event_ref"],
            scope["source_ref"],
            scope.get("selection_rule_ref"),
        )
    else:
        computed_scope = scope_identity(
            scope.get("consumer"),
            scope.get("profile_ref"),
            scope.get("profile_source"),
            scope["event_ref"],
            scope["source_ref"],
            scope.get("selection_rule_ref"),
            scope.get("hygiene_rule_ref"),
            scope.get("sources_rule_ref"),
            profile_sha256=profile_dict.get("profile_sha256"),
            evaluated_at=profile_dict.get("evaluated_at"),
        )
    if computed_scope != _sha256_ref(
        scope.get("scope_id"),
        "expected_scope_id_invalid",
        error_type=error_type,
    ):
        raise error_type("expected_scope_id_mismatch")
    return checks
