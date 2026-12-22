"""Pure Expected Check projection and rule resolution shared by producer and verifier.

This module implements ``PLAN.project`` (``resolve_expected_rules``,
``project_expected_entries``, ``derive_expected_checks``) without importing
``selection``, ``expected_checks`` or ``plan_contract``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .. import check_contract, hygiene, source_inventory
from ..configuration import selection as selection_config_mod
from . import scope as planning_scope
from . import view as planning_view

EXPECTED_VERSION = planning_view.EXPECTED_VERSION
EXPECTED_V2 = planning_view.EXPECTED_V2
EXPECTED_VERSIONS = planning_view.EXPECTED_VERSIONS
EXPECTED_KIND = planning_view.EXPECTED_KIND
SELECTION_RULE_VERSION = 1
STATUSES = planning_view.EXPECTED_STATUSES
PROJECTION_SOURCES = frozenset({"check_scope", "effective_profile"})
OBSERVED_CLOSURE_STATUSES = frozenset({"not_observed", "observed", "complete"})

HYGIENE_MANAGED = frozenset(
    {"whitespace", "forwarding", "docs", "vulture", "tach", "tach_external"}
)
WORKFLOW_SCRIPT_MANAGED = frozenset(
    {"actionlint", "shellcheck", "workflow_shellcheck", "zizmor"}
)
TEST_FRAMEWORKS = frozenset({"pytest", "unittest"})


class ProjectionError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canon_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _file_digest(path: str | Path | None) -> str | None:
    if path is None:
        return None
    try:
        return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def scope_input_refs(name: str, inputs: Sequence[str]) -> list[dict[str, Any]]:
    kind = "test_target" if name in TEST_FRAMEWORKS else "changed_path"
    return [{"kind": kind, "path": path} for path in inputs]


def scope_input_paths(entry: Mapping[str, Any]) -> list[Any]:
    kinds = {"changed_path"}
    if entry.get("name") in TEST_FRAMEWORKS:
        kinds.add("test_target")
    return [
        ref.get("path")
        for ref in entry.get("input_refs", [])
        if ref.get("kind") in kinds
    ]


def selection_rule_ref(config_digest: str | None) -> dict[str, Any]:
    return {
        "name": "engineering-ci.selection",
        "version": str(SELECTION_RULE_VERSION),
        "sha256": config_digest,
    }


def event_ref_for_changeset(changeset: Any) -> dict[str, Any]:
    references = sorted(
        (dict(item) for item in changeset.references),
        key=_canon_key,
    )
    event: dict[str, Any] = {
        "base_ref": changeset.base_ref,
        "head_ref": changeset.head_ref,
        "base_commit": changeset.base_commit,
        "head_commit": changeset.head_commit,
        "references": references,
    }
    if getattr(changeset, "ref_action", None) is not None:
        event["ref_action"] = changeset.ref_action
    if getattr(changeset, "object_type", None) is not None:
        event["object_type"] = changeset.object_type
    if getattr(changeset, "force_push", False):
        event["force_push"] = True
    if getattr(changeset, "baseline_status", None) is not None:
        event["baseline_status"] = changeset.baseline_status
    if getattr(changeset, "base_tree", None) is not None:
        event["base_tree"] = changeset.base_tree
    if getattr(changeset, "raw_before", None) is not None:
        event["raw_before"] = changeset.raw_before
    if getattr(changeset, "raw_after", None) is not None:
        event["raw_after"] = changeset.raw_after
    return event


def source_ref_for_changeset(
    changeset: Any, content_binding: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    declared = changeset.execution_tree or changeset.tree or changeset.index_tree
    source: dict[str, Any] = {
        "snapshot": changeset.snapshot,
        "declared_target_tree": declared,
        "actual_execution_source": "unknown",
        "verified_input_scope": sorted(changeset.paths),
        "scope_kind": "changed_paths",
        "binding_status": "unknown",
    }
    if changeset.index_tree:
        source["index_tree"] = changeset.index_tree
    if changeset.head_commit:
        source["head_commit"] = changeset.head_commit
    if (
        isinstance(content_binding, Mapping)
        and content_binding.get("digest")
        and not content_binding.get("unverified_paths")
        and source["verified_input_scope"]
    ):
        source["content_digest"] = content_binding["digest"]
        source["binding_status"] = "content_digest"
    elif getattr(changeset, "ref_action", None) == "delete":
        source["binding_status"] = "unknown"
    elif changeset.snapshot != "worktree" and declared:
        source["binding_status"] = "identity_only"
    return source


def git_from_changeset(changeset: Any) -> dict[str, Any]:
    return {
        "snapshot": changeset.snapshot,
        "base_ref": changeset.base_ref,
        "head_ref": changeset.head_ref,
        "base_commit": changeset.base_commit,
        "head_commit": changeset.head_commit,
        "ref_action": getattr(changeset, "ref_action", None),
        "references": list(changeset.references),
        "non_check_obligations": list(getattr(changeset, "non_check_obligations", ())),
    }


_target_matches = planning_scope.target_matches


def obligation_matches_scope(
    item: Any,
    *,
    target_ref: Any = None,
    ref_action: Any = None,
    phase: Any = None,
) -> bool:
    if not isinstance(item, dict):
        return True
    phases = item.get("phases")
    if phases is not None and (phase is None or phase not in phases):
        return False
    target_refs = item.get("target_refs")
    if (
        target_ref is not None
        and target_refs
        and not _target_matches(str(target_ref), {str(t) for t in target_refs})
    ):
        return False
    actions = item.get("actions")
    return not (
        ref_action is not None
        and actions
        and str(ref_action) not in {str(a) for a in actions}
    )


def multi_ref_scopes(
    references: Sequence[Any] | None,
) -> list[tuple[str, Any, Any]]:
    scopes: list[tuple[str, Any, Any]] = []
    for ref in references or ():
        if not isinstance(ref, dict):
            continue
        target_ref = ref.get("remote_ref") or ref.get("local_ref")
        ref_action = ref.get("ref_action")
        source_label = (
            ref.get("source_ref")
            or ref.get("remote_ref")
            or ref.get("local_ref")
            or str(ref.get("raw_after") or ref.get("after") or "")
        )
        scopes.append((source_label, target_ref, ref_action))
    return scopes


def resolve_workflow_rules(
    selection_check_rule: Any,
    sel_cfg: Any,
    *,
    root: Path | str | None = None,
    tree: str | None = None,
    file_digests: Mapping[str, Any] | None = None,
    changeset: Any = None,
    config_path: Path | str | None = None,
    admitted_external_configs: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if selection_check_rule is None or sel_cfg is None:
        return None
    effective_root = root
    if effective_root is None and changeset is not None:
        effective_root = getattr(changeset, "root", None)
    if effective_root is None and config_path is not None:
        cfg_candidate = Path(config_path)
        if cfg_candidate.is_file():
            effective_root = cfg_candidate.parent
    effective_tree = tree
    if (
        effective_tree is None
        and file_digests is None
        and changeset is not None
        and getattr(changeset, "snapshot", None) != "multi"
    ):
        effective_tree = getattr(changeset, "execution_tree", None)
    return planning_scope.effective_workflow_rule_refs_for_tree(
        selection_check_rule,
        sel_cfg,
        root=effective_root,
        tree=effective_tree,
        file_digests=file_digests,
        admitted_external_configs=admitted_external_configs,
    )


@dataclass(frozen=True, slots=True)
class ResolvedExpectedRules:
    """Authoritative obligation, rule, waiver and conflict mapping for an EffectiveProfile."""

    obligations_by_check: dict[str, list[dict[str, Any]]]
    required_by_check: dict[str, list[Any]]
    advisory_by_check: dict[str, list[Any]]
    rule_by_check: dict[str, Any]
    rule_conflicts_by_check: dict[str, list[Any]]
    waived_obligations_by_check: dict[str, set[str]]
    profile_non_check: list[dict[str, Any]]

    def as_tuple(self):
        return (
            self.obligations_by_check,
            self.required_by_check,
            self.advisory_by_check,
            self.rule_by_check,
            self.rule_conflicts_by_check,
            self.waived_obligations_by_check,
            self.profile_non_check,
        )


def resolve_expected_rules(
    effective_profile: Mapping[str, Any],
    *,
    hygiene_rule: Any = None,
    sources_rule: Any = None,
    selection_rule: Any = None,
    selection_check_rule: Any = None,
    workflow_rule_by_check: Mapping[str, Any] | None = None,
    weaver_rule: Any = None,
    target_ref: Any = None,
    ref_action: Any = None,
    ref_scopes: Sequence[tuple[str, Any, Any]] | None = None,
) -> ResolvedExpectedRules:
    """Resolve obligations, effective rules, waivers and rule conflicts once.

    Shared by both Expected projection producers (v2 top-level and per-ref) and
    independent verifiers so rule conflict detection cannot drift between them.
    """
    _ = (selection_rule, weaver_rule)
    phase = effective_profile.get("phase")
    obligations_by_check: dict[str, list[dict[str, Any]]] = {}
    required_by_check: dict[str, list[Any]] = {}
    advisory_by_check: dict[str, list[Any]] = {}
    explicit_rules: dict[str, list[Any]] = {}
    raw_allow = effective_profile.get("allowed_inapplicability") or ()
    global_allow_inapp = {item for item in raw_allow if isinstance(item, str) and item}
    waived_obligations_by_check: dict[str, set[str]] = {}
    profile_non_check: list[dict[str, Any]] = []

    for ob in effective_profile.get("required_obligations", []):
        matched_refs: list[str] | None = None
        if ref_scopes is not None:
            matched_refs = [
                src
                for src, tgt, act in ref_scopes
                if obligation_matches_scope(
                    ob, target_ref=tgt, ref_action=act, phase=phase
                )
            ]
            if not matched_refs:
                continue
        elif not obligation_matches_scope(
            ob, target_ref=target_ref, ref_action=ref_action, phase=phase
        ):
            continue
        ob_ref = ob["obligation_ref"]
        kind = ob.get("kind", "check")
        if kind == "non_check":
            non_check_entry: dict[str, Any] = {
                "obligation_ref": ob_ref,
                "kind": ob.get("obligation_kind", "non_check"),
                "status": "required",
                "reason": ob.get("reason") or "required_by_effective_profile",
            }
            if matched_refs is not None:
                non_check_entry["matched_refs"] = matched_refs
            profile_non_check.append(non_check_entry)
            continue
        for name in ob["check_names"]:
            ob_item: dict[str, Any] = {"obligation_ref": ob_ref, "role": "required"}
            if matched_refs is not None:
                ob_item["matched_refs"] = matched_refs
            obligations_by_check.setdefault(name, []).append(ob_item)
            required_by_check.setdefault(name, []).append(ob_ref)
            if ob.get("rule_ref") is not None:
                explicit_rules.setdefault(name, []).append(ob["rule_ref"])
            if ob.get("allow_inapplicable") is True or name in global_allow_inapp:
                waived_obligations_by_check.setdefault(name, set()).add(
                    _canon_key(ob_ref)
                )

    for adv in effective_profile.get("advisory_checks", []):
        matched_refs = None
        if isinstance(adv, dict):
            if ref_scopes is not None:
                matched_refs = [
                    src
                    for src, tgt, act in ref_scopes
                    if obligation_matches_scope(
                        adv, target_ref=tgt, ref_action=act, phase=phase
                    )
                ]
                if not matched_refs:
                    continue
            elif not obligation_matches_scope(
                adv, target_ref=target_ref, ref_action=ref_action, phase=phase
            ):
                continue
        elif ref_scopes is not None:
            matched_refs = [src for src, _tgt, _act in ref_scopes]
        if isinstance(adv, str):
            name, ob_ref, adv_rule = adv, None, None
        else:
            name = adv.get("name")
            ob_ref = adv.get("obligation_ref")
            adv_rule = adv.get("rule_ref")
        if not name:
            continue
        if ob_ref is not None:
            adv_item: dict[str, Any] = {"obligation_ref": ob_ref, "role": "advisory"}
            if matched_refs is not None:
                adv_item["matched_refs"] = matched_refs
            obligations_by_check.setdefault(name, []).append(adv_item)
            advisory_by_check.setdefault(name, []).append(ob_ref)
        else:
            obligations_by_check.setdefault(name, [])
        if adv_rule is not None:
            explicit_rules.setdefault(name, []).append(adv_rule)

    declared_names = set(effective_profile.get("declared_checks") or ())
    rule_by_check: dict[str, Any] = {}
    rule_conflicts_by_check: dict[str, list[Any]] = {}
    all_names = (
        set(explicit_rules)
        | HYGIENE_MANAGED
        | WORKFLOW_SCRIPT_MANAGED
        | {"source"}
        | set(required_by_check)
        | set(advisory_by_check)
        | declared_names
    )
    for name in sorted(all_names):
        distinct = list(
            {_canon_key(r): r for r in explicit_rules.get(name, [])}.values()
        )
        config_rule = (
            hygiene_rule
            if name in HYGIENE_MANAGED
            else sources_rule
            if name == "source"
            else (
                workflow_rule_by_check.get(name)
                if workflow_rule_by_check is not None
                else selection_check_rule
            )
            if name in WORKFLOW_SCRIPT_MANAGED
            else None
        )
        if len(distinct) > 1:
            rule_conflicts_by_check[name] = distinct
        elif len(distinct) == 1:
            chosen = distinct[0]
            if config_rule is not None and _canon_key(chosen) != _canon_key(
                config_rule
            ):
                rule_conflicts_by_check[name] = [chosen, config_rule]
            else:
                rule_by_check[name] = chosen
        elif config_rule is not None:
            rule_by_check[name] = config_rule
        elif (
            name in TEST_FRAMEWORKS
            and name in declared_names
            and effective_profile.get("context") in {"index", "push"}
            and selection_check_rule is not None
        ):
            rule_by_check[name] = selection_check_rule

    for name in list(obligations_by_check):
        obligations_by_check[name] = sorted(
            {_canon_key(item): item for item in obligations_by_check[name]}.values(),
            key=_canon_key,
        )
    for name in list(required_by_check):
        required_by_check[name] = sorted(
            {_canon_key(item): item for item in required_by_check[name]}.values(),
            key=_canon_key,
        )
    for name in list(advisory_by_check):
        advisory_by_check[name] = sorted(
            {_canon_key(item): item for item in advisory_by_check[name]}.values(),
            key=_canon_key,
        )
    return ResolvedExpectedRules(
        obligations_by_check=obligations_by_check,
        required_by_check=required_by_check,
        advisory_by_check=advisory_by_check,
        rule_by_check=rule_by_check,
        rule_conflicts_by_check=rule_conflicts_by_check,
        waived_obligations_by_check=waived_obligations_by_check,
        profile_non_check=profile_non_check,
    )


def configured_domain_names(
    scope_by_name: Mapping[str, Any],
    hygiene_config: Any,
    sources_rule: Any,
    *,
    is_delete: bool = False,
) -> set[str]:
    if is_delete:
        return set()
    configured: set[str] = set()
    if hygiene_config is not None:
        configured.update(hygiene.effective_checks(hygiene_config))
    else:
        configured.update(n for n in scope_by_name if n in HYGIENE_MANAGED)
    if sources_rule is not None:
        configured.add("source")
    for name, item in scope_by_name.items():
        if name in HYGIENE_MANAGED or name == "source":
            continue
        if item.get("status") not in {"not_applicable", "no_tests", "no_changes"}:
            configured.add(name)
    return configured


def expected_non_check_obligations(
    changeset_non_check: Sequence[str] | None,
    profile_non_check: Sequence[Mapping[str, Any]] = (),
    *,
    source_ref: str | None = None,
) -> list[dict[str, Any]]:
    result = [dict(item) for item in profile_non_check]
    for ob_name in changeset_non_check or ():
        entry: dict[str, Any] = {
            "obligation_ref": f"eci/{ob_name}",
            "kind": ob_name,
            "status": "required",
            "reason": "remote_ref_deleted" if ob_name == "ref_deletion" else ob_name,
        }
        if source_ref is not None:
            entry["source_ref"] = source_ref
        result.append(entry)
    return result


def ref_event_and_source(
    ref: Mapping[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    raw_before = ref.get("raw_before") or ref.get("before") or ""
    raw_after = ref.get("raw_after") or ref.get("after") or ""
    ref_action = ref.get("ref_action")
    object_type = ref.get("object_type")
    force_push = bool(ref.get("force_push", False))
    baseline_status = ref.get("baseline_status")
    ref_paths = tuple(sorted(ref.get("paths") or ()))
    source_label = (
        ref.get("source_ref")
        or ref.get("remote_ref")
        or ref.get("local_ref")
        or str(raw_after or "")
    )
    baseline_obj = {
        "base_commit": ref.get("before"),
        "head_commit": ref.get("after"),
        "raw_before": ref.get("raw_before"),
        "raw_after": ref.get("raw_after"),
        "baseline_status": baseline_status,
        "baseline_ref": ref.get("baseline_ref"),
    }
    ref_event = {
        "base_ref": str(raw_before),
        "head_ref": str(source_label),
        "base_commit": ref.get("before"),
        "head_commit": ref.get("after"),
        "local_ref": ref.get("local_ref"),
        "remote_ref": ref.get("remote_ref"),
        "ref_action": ref_action,
        "object_type": object_type,
        "force_push": force_push,
        "baseline_status": baseline_status,
        "references": [dict(ref)],
    }
    ref_source: dict[str, Any] = {
        "snapshot": "push",
        "declared_target_tree": ref.get("tree"),
        "actual_execution_source": "unknown",
        "verified_input_scope": list(ref_paths),
        "scope_kind": "changed_paths",
        "binding_status": (
            "unknown"
            if ref_action == "delete"
            else "identity_only"
            if ref.get("tree")
            else "unknown"
        ),
        "source_ref": source_label,
    }
    if ref.get("after"):
        ref_source["head_commit"] = ref["after"]
    return source_label, baseline_obj, ref_event, ref_source


def project_expected_entries(
    check_names: Sequence[str],
    *,
    scope_by_name: Mapping[str, Any],
    event_ref: Mapping[str, Any],
    source_ref: Mapping[str, Any],
    baseline_ref: Any,
    selection_rule: Any,
    profile_ref: Any,
    effective_profile: Mapping[str, Any] | None = None,
    resolved_rules: ResolvedExpectedRules | None = None,
    hygiene_config: Any = None,
    hygiene_enabled: frozenset[str] = frozenset(),
    is_delete: bool = False,
    is_multi: bool = False,
    resolve_applicability: Callable[[str], tuple[str, Any, list[str], bool]]
    | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]], bool, bool]:
    """Single shared pure entry builder for v1, v2 top-level and per-ref Expected projections.

    Preserves the legitimate contract differences between scope-only (v1) and
    approved-profile (v2) entries while eliminating three duplicated entry
    construction loops.
    """
    rules = resolved_rules or ResolvedExpectedRules({}, {}, {}, {}, {}, {}, [])
    checks: list[dict[str, Any]] = []
    missing: list[str] = []
    conflicts: list[dict[str, Any]] = []
    unresolved_applicability = False
    unresolved_rules = False

    for name in check_names:
        if (
            effective_profile is not None
            and is_delete
            and name in scope_by_name
            and name not in rules.required_by_check
            and name not in rules.advisory_by_check
        ):
            continue
        definition = check_contract.definition_for(name)
        if definition is None:
            missing.append(str(name))

        req_obs = list(rules.required_by_check.get(name, []))
        adv_obs = list(rules.advisory_by_check.get(name, []))
        disabled_by_hygiene = (
            effective_profile is not None
            and bool(req_obs)
            and hygiene_config is not None
            and name in HYGIENE_MANAGED
            and name not in hygiene_enabled
        )
        if disabled_by_hygiene:
            conflicts.append(
                {
                    "kind": "hygiene_profile_conflict",
                    "check": name,
                    "obligation_refs": req_obs,
                    "reason": "required_by_effective_profile_disabled_by_hygiene_config",
                }
            )
            app_status = "config_conflict"
            app_reason: Any = "disabled_by_local_hygiene_config"
            app_inputs: list[str] = []
        elif resolve_applicability is not None:
            app_status, app_reason, app_inputs, extra_unresolved = (
                resolve_applicability(name)
            )
            if extra_unresolved:
                unresolved_applicability = True
        else:
            scope_item = scope_by_name.get(name)
            if scope_item is not None:
                app_status = scope_item.get("status", "unknown")
                app_reason = scope_item.get("reason")
                app_inputs = list(scope_item.get("inputs", ()))
            elif is_delete:
                app_status = "not_applicable"
                app_reason = "remote_ref_deleted"
                app_inputs = []
            else:
                app_status = "unknown"
                app_reason = "check_scope_missing"
                app_inputs = []
                unresolved_applicability = True

        if app_status in {"unknown", "incomplete", "blocked"}:
            unresolved_applicability = True

        unwaived_req_obs = [
            ob_ref
            for ob_ref in req_obs
            if _canon_key(ob_ref)
            not in rules.waived_obligations_by_check.get(name, set())
        ]
        has_inapp_conflict = (
            effective_profile is not None
            and not is_multi
            and app_status == "not_applicable"
            and bool(unwaived_req_obs)
        )
        if has_inapp_conflict:
            conflicts.append(
                {
                    "kind": "inapplicable_required_obligation",
                    "check": name,
                    "obligation_refs": unwaived_req_obs,
                    "reason": app_reason or "not_applicable_without_profile_waiver",
                }
            )

        has_rule_conflict = name in rules.rule_conflicts_by_check
        if has_rule_conflict:
            conflicts.append(
                {
                    "kind": "conflicting_rule_requirements",
                    "check": name,
                    "obligation_refs": req_obs + adv_obs,
                    "rules": rules.rule_conflicts_by_check[name],
                    "reason": "conflicting_rules_for_same_check",
                }
            )
            rule_ref = None
            rule_status = "conflict"
            unresolved_rules = True
        elif effective_profile is not None:
            rule_ref = rules.rule_by_check.get(name)
            rule_status = "resolved" if rule_ref is not None else "unknown"
            if rule_status != "resolved":
                unresolved_rules = True
        else:
            rule_ref = None
            rule_status = "unknown"

        if effective_profile is not None:
            policy_status = (
                "conflict"
                if (disabled_by_hygiene or has_rule_conflict or has_inapp_conflict)
                else "resolved"
                if (req_obs or adv_obs)
                else "advisory_unmapped"
            )
        else:
            policy_status = "unknown"

        entry: dict[str, Any] = {
            "name": name,
            "check_id": definition.check_id if definition else None,
            "definition_version": (
                definition.definition_version if definition else None
            ),
            "definition_status": "resolved" if definition else "unknown",
            "event_ref": json.loads(json.dumps(event_ref)),
            "selection_rule_ref": selection_rule,
            "rule_ref": rule_ref,
            "rule_status": rule_status,
            "profile_ref": profile_ref,
            "applicability": {"status": app_status, "reason": app_reason},
            "policy_status": policy_status,
            "source_ref": json.loads(json.dumps(source_ref)),
            "input_refs": scope_input_refs(name, app_inputs),
            "baseline_ref": (
                json.loads(json.dumps(baseline_ref))
                if baseline_ref is not None
                else None
            ),
        }
        if effective_profile is not None:
            entry["obligation_refs"] = list(rules.obligations_by_check.get(name, []))
            entry["required_by_obligations"] = req_obs
            entry["advisory_for_obligations"] = adv_obs
        entry["expected_check_ref"] = planning_view.entry_identity(entry)
        checks.append(entry)

    return checks, missing, conflicts, unresolved_applicability, unresolved_rules


def recompute_ref_projection(
    ref: Mapping[str, Any],
    *,
    scope_by_name: Mapping[str, Any],
    selection_rule: Any,
    hygiene_rule: Any,
    sources_rule: Any,
    consumer: Any,
    profile_ref: Any,
    profile_source: Any,
    hygiene_config: Any,
    code_prefixes: Any,
    source_prefixes: Any = None,
    weaver_prefixes: Any = None,
    effective_profile: Mapping[str, Any] | None = None,
    root: Path | str | None = None,
    ref_scope: Sequence[Any] | None = None,
    ref_selection: Mapping[str, Any] | None = None,
    sources_config: Any = None,
    sources_identity: Any = None,
    selection_check_rule: Any = None,
    workflow_rule_by_check: Mapping[str, Any] | None = None,
    authority_proven: bool = True,
    profile_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure per-ref Expected projection shared by producer and independent verifier."""
    profile_binding_invalid = isinstance(profile_binding, Mapping) and (
        profile_binding.get("status") in {"missing", "invalid"}
    )
    schema_version = (
        EXPECTED_V2
        if (effective_profile is not None or profile_binding is not None)
        else EXPECTED_VERSION
    )
    ref_action = ref.get("ref_action")
    object_type = ref.get("object_type")
    force_push = bool(ref.get("force_push", False))
    baseline_status = ref.get("baseline_status")
    ref_complete = bool(ref.get("complete", False))
    ref_paths = tuple(sorted(ref.get("paths") or ()))
    ref_deleted = tuple(sorted(ref.get("deleted_paths") or ()))
    target_ref = ref.get("remote_ref") or ref.get("local_ref")
    source_label, baseline_obj, ref_event, ref_source = ref_event_and_source(ref)
    ref_scope_by_name = (
        {
            str(item.get("name")): item
            for item in ref_scope
            if isinstance(item, dict) and item.get("name") is not None
        }
        if isinstance(ref_scope, (list, tuple))
        else None
    )
    active_scope_map = (
        ref_scope_by_name if ref_scope_by_name is not None else scope_by_name
    )

    if effective_profile is not None:
        resolved = resolve_expected_rules(
            effective_profile,
            hygiene_rule=hygiene_rule,
            sources_rule=sources_rule,
            selection_rule=selection_rule,
            selection_check_rule=selection_check_rule,
            workflow_rule_by_check=workflow_rule_by_check,
            weaver_rule=selection_rule,
            target_ref=target_ref,
            ref_action=ref_action,
        )
        hygiene_enabled = (
            frozenset(hygiene.effective_checks(hygiene_config))
            if hygiene_config is not None
            else frozenset(active_scope_map)
        )
        declared_checks = effective_profile.get("declared_checks")
        if declared_checks is not None:
            check_names = list(declared_checks)
            for name, item in active_scope_map.items():
                if (
                    item.get("status")
                    not in {"not_applicable", "no_tests", "no_changes"}
                    and name not in check_names
                ):
                    check_names.append(name)
        else:
            check_names = list(active_scope_map)
        for name in list(resolved.required_by_check) + list(resolved.advisory_by_check):
            if name not in check_names:
                check_names.append(name)
    else:
        resolved = ResolvedExpectedRules({}, {}, {}, {}, {}, {}, [])
        hygiene_enabled = frozenset()
        check_names = [
            name
            for item in active_scope_map.values()
            if isinstance((name := item.get("name")), str) and name
        ]

    pseudo_changes = SimpleNamespace(
        paths=ref_paths,
        deleted_paths=ref_deleted,
        deleted_paths_resolved=True,
        complete=ref_complete,
        snapshot="push",
        tree=ref.get("tree"),
        execution_tree=ref.get("tree"),
        ref_action=ref_action,
    )
    hygiene_app = (
        hygiene.check_applicability(
            pseudo_changes,
            hygiene_config,
            root=root,
            full=False,
            code_prefixes=code_prefixes,
        )
        if hygiene_config is not None
        else {}
    )
    src_pfxs = tuple(source_prefixes or ("data/", "sources/"))
    wvr_pfxs = dict(weaver_prefixes or {})
    source_app = planning_scope.source_check_applicability(
        pseudo_changes,
        SimpleNamespace(check_scope=SimpleNamespace(source_prefixes=src_pfxs)),
        sources_config=sources_config,
        sources_identity=sources_identity,
    )

    def _per_ref_applicability(name: str) -> tuple[str, Any, list[str], bool]:
        if ref_scope_by_name is not None and name in ref_scope_by_name:
            sc_item = ref_scope_by_name[name]
            return (
                sc_item.get("status", "unknown"),
                sc_item.get("reason"),
                list(sc_item.get("inputs", ())),
                False,
            )
        if name in hygiene_app:
            return (
                hygiene_app[name]["status"],
                hygiene_app[name].get("reason"),
                list(hygiene_app[name].get("inputs", ())),
                False,
            )
        if ref_action == "delete":
            return "not_applicable", "remote_ref_deleted", [], False
        if not ref_complete:
            return "unknown", ref.get("error") or "ref_incomplete", [], True
        if name == "source" and "source" in active_scope_map:
            return (
                source_app["status"],
                source_app.get("reason"),
                list(source_app.get("inputs", ())),
                False,
            )
        if str(name).startswith("weaver_") and name in active_scope_map:
            origin = active_scope_map.get(name, {})
            if name in wvr_pfxs:
                pfxs = tuple(wvr_pfxs[name])
                w_inputs: list[str] = [str(p) for p in ref_paths if p.startswith(pfxs)]
            else:
                w_inputs = [str(p) for p in origin.get("inputs", ()) if p in ref_paths]
            if w_inputs:
                return (
                    "selected",
                    origin.get("reason") or "semantic_conventions_changed",
                    w_inputs,
                    False,
                )
            return "not_applicable", "no_changes", [], False
        origin = active_scope_map.get(name, {})
        app_inputs = [p for p in origin.get("inputs", ()) if p in ref_paths]
        if (
            origin.get("status") == "selected"
            and not app_inputs
            and origin.get("inputs")
        ):
            return "not_applicable", "no_changes", [], False
        return origin.get("status", "unknown"), origin.get("reason"), app_inputs, False

    ref_checks, _missing, ref_conflicts, _unres_app, _unres_rules = (
        project_expected_entries(
            check_names,
            scope_by_name=active_scope_map,
            event_ref=ref_event,
            source_ref=ref_source,
            baseline_ref=baseline_obj,
            selection_rule=selection_rule,
            profile_ref=profile_ref,
            effective_profile=effective_profile,
            resolved_rules=resolved,
            hygiene_config=hygiene_config,
            hygiene_enabled=hygiene_enabled,
            is_delete=(ref_action == "delete"),
            is_multi=False,
            resolve_applicability=_per_ref_applicability,
        )
    )

    non_check = expected_non_check_obligations(
        ref.get("non_check_obligations") or (),
        resolved.profile_non_check,
        source_ref=source_label,
    )
    configured_domain = configured_domain_names(
        active_scope_map,
        hygiene_config,
        sources_rule,
        is_delete=(ref_action == "delete"),
    )
    declared_checks = (
        effective_profile.get("declared_checks")
        if effective_profile is not None
        else None
    )
    declared_complete = isinstance(declared_checks, list) and (
        configured_domain <= set(declared_checks)
    )
    if profile_binding_invalid and isinstance(profile_binding, Mapping):
        ref_conflicts = list(ref_conflicts)
        ref_conflicts.append(
            {
                "kind": "effective_profile_binding",
                "code": profile_binding.get("reason") or "effective_profile_invalid",
                "path": profile_binding.get("path"),
            }
        )
    ref_blocked = isinstance(ref_selection, Mapping) and (
        ref_selection.get("status") == "blocked"
    )
    if (
        profile_binding_invalid
        or (not ref_complete and ref_action != "delete")
        or ref_blocked
        or any(
            item["applicability"]["status"] in {"unknown", "incomplete", "blocked"}
            for item in ref_checks
        )
    ):
        ref_status = "unknown"
    elif ref_conflicts or (effective_profile is not None and not authority_proven):
        ref_status = "partial"
    elif (
        effective_profile is not None
        and effective_profile.get("domain_complete")
        and declared_complete
        and all(
            item["definition_status"] == "resolved"
            and item["rule_status"] == "resolved"
            and item["applicability"]["status"]
            not in {"unknown", "incomplete", "blocked"}
            for item in ref_checks
        )
    ):
        ref_status = "complete"
    else:
        ref_status = (
            "partial" if (ref_checks or effective_profile is not None) else "unknown"
        )

    projection: dict[str, Any] = {
        "source_ref": source_label,
        "local_ref": ref.get("local_ref"),
        "remote_ref": ref.get("remote_ref"),
        "ref_action": ref_action,
        "object_type": object_type,
        "force_push": force_push,
        "baseline_status": baseline_status,
        "baseline_ref": baseline_obj,
        "event_ref": ref_event,
        "source": ref_source,
        "scope_id": planning_view.scope_identity(
            consumer,
            profile_ref,
            profile_source,
            ref_event,
            ref_source,
            selection_rule,
            hygiene_rule if effective_profile is not None else None,
            sources_rule if effective_profile is not None else None,
            profile_sha256=(
                effective_profile.get("profile_sha256")
                if effective_profile is not None
                else None
            ),
            evaluated_at=(
                effective_profile.get("evaluated_at")
                if effective_profile is not None
                else None
            ),
        ),
        "expected_set_ref": planning_view.set_identity(
            ref_checks, non_check, schema_version=schema_version
        ),
        "checks": ref_checks,
        "non_check_obligations": non_check,
        "conflicts": ref_conflicts,
        "status": ref_status,
    }
    if isinstance(ref_selection, Mapping):
        if "config_source_binding" in ref_selection:
            projection["config_source_binding"] = ref_selection["config_source_binding"]
        if "source_snapshot_ref" in ref_selection:
            projection["source_snapshot_ref"] = ref_selection["source_snapshot_ref"]
    if isinstance(profile_binding, Mapping):
        projection["profile_binding"] = dict(profile_binding)
        if effective_profile is not None:
            projection["profile_ref"] = dict(effective_profile["profile_ref"])
            projection["profile_revision"] = effective_profile["profile_revision"]
            projection["profile_sha256"] = effective_profile["profile_sha256"]
            projection["profile_source"] = effective_profile["approval_source"]
    return projection


def derive_per_ref_projections(
    changeset: Any,
    *,
    scope_by_name: Mapping[str, Any],
    selection_rule: Any,
    hygiene_rule: Any,
    sources_rule: Any,
    consumer: Any,
    profile_ref: Any,
    profile_source: Any,
    hygiene_config: Any,
    code_prefixes: Any,
    source_prefixes: Any = None,
    weaver_prefixes: Any = None,
    effective_profile: Mapping[str, Any] | None = None,
    per_ref_effective_profiles: Sequence[
        tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]
    ]
    | None = None,
    per_ref_scopes: Sequence[Any] | None = None,
    per_ref_selections: Sequence[Any] | None = None,
    sources_config: Any = None,
    sources_identity: Any = None,
    selection_check_rule: Any = None,
    workflow_rule_by_check: Mapping[str, Any] | None = None,
    selection_config: Any = None,
    per_ref_workflow_rule_by_check: Sequence[Mapping[str, Any] | None] | None = None,
    authority_proven: bool = True,
    independent_approval: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = ProjectionError,
) -> list[dict[str, Any]] | None:
    if changeset.snapshot != "multi" or not changeset.references:
        return None
    projections: list[dict[str, Any]] = []
    for idx, ref in enumerate(changeset.references):
        ref_wf_rules: Mapping[str, Any] | None = workflow_rule_by_check
        if isinstance(per_ref_workflow_rule_by_check, (list, tuple)) and idx < len(
            per_ref_workflow_rule_by_check
        ):
            ref_wf_rules = per_ref_workflow_rule_by_check[idx]
        elif (
            selection_check_rule is not None
            and selection_config is not None
            and isinstance(ref, Mapping)
            and ref.get("ref_action") != "delete"
            and isinstance(ref.get("tree"), str)
            and ref.get("tree")
        ):
            ref_wf_rules = resolve_workflow_rules(
                selection_check_rule,
                selection_config,
                root=changeset.root,
                tree=ref["tree"],
            )
        ref_profile: Mapping[str, Any] | None = effective_profile
        ref_profile_binding: Mapping[str, Any] | None = None
        ref_profile_ref = profile_ref
        ref_profile_source = profile_source
        ref_authority = authority_proven
        if isinstance(per_ref_effective_profiles, (list, tuple)) and idx < len(
            per_ref_effective_profiles
        ):
            obs_prof, obs_binding = per_ref_effective_profiles[idx]
            ref_profile_binding = obs_binding
            if obs_prof is not None:
                ref_profile = obs_prof
                ref_profile_ref = obs_prof.get("profile_ref")
                ref_profile_source = obs_prof.get("approval_source")
                ref_authority = planning_scope.verify_profile_authority(
                    obs_prof,
                    selection_rule=selection_rule,
                    hygiene_rule=hygiene_rule,
                    sources_rule=sources_rule,
                    config_policy=getattr(
                        selection_config, "effective_profile_policy", None
                    ),
                    independent_approval=independent_approval,
                    error_type=error_type,
                )
            elif isinstance(obs_binding, Mapping):
                ref_profile = None
                ref_profile_ref = None
                ref_profile_source = None
                ref_authority = False
        projections.append(
            recompute_ref_projection(
                ref,
                scope_by_name=scope_by_name,
                selection_rule=selection_rule,
                hygiene_rule=hygiene_rule,
                sources_rule=sources_rule,
                consumer=consumer,
                profile_ref=ref_profile_ref,
                profile_source=ref_profile_source,
                hygiene_config=hygiene_config,
                code_prefixes=code_prefixes,
                source_prefixes=source_prefixes,
                weaver_prefixes=weaver_prefixes,
                effective_profile=ref_profile,
                root=changeset.root,
                ref_scope=(
                    per_ref_scopes[idx]
                    if isinstance(per_ref_scopes, (list, tuple))
                    and idx < len(per_ref_scopes)
                    else None
                ),
                ref_selection=(
                    per_ref_selections[idx]
                    if isinstance(per_ref_selections, (list, tuple))
                    and idx < len(per_ref_selections)
                    else None
                ),
                sources_config=sources_config,
                sources_identity=sources_identity,
                selection_check_rule=selection_check_rule,
                workflow_rule_by_check=ref_wf_rules,
                authority_proven=ref_authority,
                profile_binding=ref_profile_binding,
            )
        )
    return projections


def _derive_v2_from_profile(
    changeset: Any,
    check_scope: Sequence[Mapping[str, Any]],
    *,
    effective_profile: dict[str, Any],
    selection_rule: Any,
    hygiene_config: Any,
    hygiene_identity: Mapping[str, Any] | None,
    sources_identity: Mapping[str, Any] | None,
    consumer: Any,
    content_binding: Mapping[str, Any] | None,
    per_ref: list[dict[str, Any]] | None,
    selection_config: Any = None,
    selection_check_rule: Any = None,
    workflow_rule_by_check: Mapping[str, Any] | None = None,
    authority_proven: bool | None = None,
    parsed_profile: planning_scope.ParsedEffectiveProfile | None = None,
    git_map: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = ProjectionError,
) -> dict[str, Any]:
    effective_git = git_map if git_map is not None else git_from_changeset(changeset)
    if parsed_profile is None:
        parsed_profile = planning_scope.parse_effective_profile(
            effective_profile, git=effective_git, error_type=error_type
        )
    profile_ref = parsed_profile.profile_ref
    profile_source = parsed_profile.approval_source
    event_ref = event_ref_for_changeset(changeset)
    source_ref = source_ref_for_changeset(changeset, content_binding)
    hygiene_rule = (hygiene_identity or {}).get("effective_check_config_ref")
    sources_rule = (sources_identity or {}).get("effective_check_config_ref")
    if authority_proven is None:
        authority_proven = planning_scope.verify_profile_authority(
            effective_profile,
            selection_rule=selection_rule,
            hygiene_rule=hygiene_rule,
            sources_rule=sources_rule,
            config_policy=getattr(selection_config, "effective_profile_policy", None),
            error_type=error_type,
        )
    scope_by_name = {
        str(item.get("name")): item for item in check_scope if item.get("name")
    }
    hygiene_enabled = (
        frozenset(hygiene.effective_checks(hygiene_config))
        if hygiene_config is not None
        else frozenset(scope_by_name)
    )
    target_ref = planning_scope._scope_target(effective_git)
    ref_action = getattr(changeset, "ref_action", None)
    is_multi = changeset.snapshot == "multi"
    ref_scopes = multi_ref_scopes(changeset.references) if is_multi else None
    resolved = resolve_expected_rules(
        effective_profile,
        hygiene_rule=hygiene_rule,
        sources_rule=sources_rule,
        selection_rule=selection_rule,
        weaver_rule=selection_rule,
        selection_check_rule=selection_check_rule,
        workflow_rule_by_check=workflow_rule_by_check,
        target_ref=target_ref if not is_multi else None,
        ref_action=ref_action if not is_multi else None,
        ref_scopes=ref_scopes,
    )
    non_check_obligations = expected_non_check_obligations(
        getattr(changeset, "non_check_obligations", ()),
        resolved.profile_non_check,
    )

    declared_checks = effective_profile.get("declared_checks")
    if declared_checks is not None:
        ordered_names = list(declared_checks)
        for name, item in scope_by_name.items():
            if (
                item.get("status") not in {"not_applicable", "no_tests", "no_changes"}
                and name not in ordered_names
            ):
                ordered_names.append(name)
    else:
        ordered_names = list(scope_by_name)
    for name in list(resolved.required_by_check) + list(resolved.advisory_by_check):
        if name not in ordered_names:
            ordered_names.append(name)

    is_delete = ref_action == "delete"
    checks, missing, conflicts, unresolved_applicability, unresolved_rules = (
        project_expected_entries(
            ordered_names,
            scope_by_name=scope_by_name,
            event_ref=event_ref,
            source_ref=source_ref,
            baseline_ref=planning_view.baseline_ref_for_changes(changeset),
            selection_rule=selection_rule,
            profile_ref=profile_ref,
            effective_profile=effective_profile,
            resolved_rules=resolved,
            hygiene_config=hygiene_config,
            hygiene_enabled=hygiene_enabled,
            is_delete=is_delete,
            is_multi=is_multi,
        )
    )

    if is_multi and per_ref:
        existing_conflict_keys = {_canon_key(c) for c in conflicts}
        for ref_proj in per_ref:
            for ref_conf in ref_proj.get("conflicts") or ():
                annotated = {**ref_conf, "source_ref": ref_proj.get("source_ref")}
                if _canon_key(annotated) not in existing_conflict_keys:
                    conflicts.append(annotated)
                    existing_conflict_keys.add(_canon_key(annotated))

    configured_domain = configured_domain_names(
        scope_by_name, hygiene_config, sources_rule, is_delete=is_delete
    )
    domain_complete_flag = bool(effective_profile.get("domain_complete", False))
    missing_declared_domain = not isinstance(declared_checks, list)
    declared_domain_incomplete = isinstance(declared_checks, list) and not (
        configured_domain <= set(declared_checks)
    )
    domain_complete = (
        domain_complete_flag
        and not missing_declared_domain
        and not declared_domain_incomplete
    )
    phase_status = (
        "unverified" if effective_profile.get("phase") is not None else "not_applicable"
    )
    per_ref_incomplete = bool(
        per_ref and any(item.get("status") != "complete" for item in per_ref)
    )
    if conflicts:
        status = "partial"
        reason = "profile_hygiene_or_rule_conflict"
        consumer_completeness = "incomplete_conflict"
    elif unresolved_applicability or (
        not getattr(changeset, "complete", True) and not is_delete
    ):
        status = "unknown"
        reason = "applicability_or_changeset_incomplete"
        consumer_completeness = "unknown"
    elif not authority_proven:
        status = "partial"
        reason = "effective_profile_authority_unverified"
        consumer_completeness = "incomplete_profile"
    elif phase_status == "unverified":
        status = "partial"
        reason = "effective_profile_phase_unverified"
        consumer_completeness = "incomplete_profile"
    elif is_multi:
        status = "partial"
        reason = "multi_ref_requires_per_ref_evaluation"
        consumer_completeness = "per_ref_container_only"
    elif not domain_complete or missing or unresolved_rules or per_ref_incomplete:
        status = "partial"
        reason = (
            "check_rule_unresolved"
            if unresolved_rules
            else "declared_domain_incomplete"
            if (domain_complete_flag and declared_domain_incomplete)
            else "expected_domain_or_definitions_incomplete"
        )
        consumer_completeness = "incomplete_profile"
    else:
        status = "complete"
        reason = "domain_complete_empty" if not checks else "expected_domain_complete"
        consumer_completeness = "expected_domain_complete"

    definitions_status = (
        "partial"
        if missing
        else "domain_complete"
        if domain_complete
        else "requested_names_complete"
    )
    applicability_status = (
        "unknown"
        if unresolved_applicability
        else "domain_complete"
        if domain_complete and not conflicts
        else "partial"
    )
    projection: dict[str, Any] = {
        "kind": EXPECTED_KIND,
        "schema_version": EXPECTED_V2,
        "projection_source": "effective_profile",
        "status": status,
        "reason": reason,
        "scope_id": planning_view.scope_identity(
            consumer,
            profile_ref,
            profile_source,
            event_ref,
            source_ref,
            selection_rule,
            hygiene_rule,
            sources_rule,
            profile_sha256=effective_profile.get("profile_sha256"),
            evaluated_at=effective_profile.get("evaluated_at"),
        ),
        "selection_rule_ref": selection_rule,
        "hygiene_rule_ref": hygiene_rule,
        "sources_rule_ref": sources_rule,
        "expected_set_ref": planning_view.set_identity(
            checks, non_check_obligations, schema_version=EXPECTED_V2
        ),
        "definitions_status": definitions_status,
        "applicability_status": applicability_status,
        "consumer": consumer,
        "profile_ref": profile_ref,
        "profile_source": profile_source,
        "effective_profile": json.loads(json.dumps(effective_profile)),
        "authority_status": "verified" if authority_proven else "unverified",
        "phase": effective_profile.get("phase"),
        "phase_status": phase_status,
        "trusted_admission_status": "not_evaluated",
        "consumer_completeness": consumer_completeness,
        "observed_input_closure_status": "not_observed",
        "event_ref": event_ref,
        "source_ref": source_ref,
        "checks": checks,
        "non_check_obligations": non_check_obligations,
        "missing": missing,
        "conflicts": conflicts,
    }
    if per_ref is not None:
        projection["per_ref"] = per_ref
    return projection


def derive_expected_checks(
    changeset: Any,
    check_scope: Sequence[Mapping[str, Any]],
    *,
    config_path: Path | str | None,
    consumer: Any = None,
    profile_ref: Any = None,
    profile_source: Any = None,
    content_binding: Mapping[str, Any] | None = None,
    hygiene_config: Any = None,
    hygiene_identity: Mapping[str, Any] | None = None,
    sources_config: Any = None,
    sources_identity: Mapping[str, Any] | None = None,
    effective_profile: dict[str, Any] | None = None,
    code_prefixes: Any = None,
    source_prefixes: Any = None,
    weaver_prefixes: Any = None,
    selection_config: Any = None,
    selection_binding: Any = None,
    per_ref_scopes: Sequence[Any] | None = None,
    per_ref_selections: Sequence[Any] | None = None,
    per_ref_effective_profiles: Sequence[
        tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]
    ]
    | None = None,
    root: Path | str | None = None,
    workflow_config_digests: Mapping[str, Any] | None = None,
    independent_approval: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = ProjectionError,
) -> dict[str, Any]:
    """Derive Expected Checks projection (Schema v1 partial, or Schema v2 with EffectiveProfile)."""
    config_digest = (
        f"sha256:{selection_binding.identity['sha256']}"
        if selection_binding is not None
        else _file_digest(config_path)
    )
    sel_rule = selection_rule_ref(config_digest)
    selection_check_rule = None
    if selection_binding is not None:
        selection_check_rule = selection_binding.identity["effective_check_config_ref"]
        selection_config = selection_binding.model
    elif (
        config_path is not None
        and isinstance(config_digest, str)
        and config_digest.startswith("sha256:")
    ):
        raw_cfg_path = Path(config_path)
        stored_cfg_path = str(config_path)
        try:
            root_resolved = Path(changeset.root).resolve()
            resolved_cfg = (
                raw_cfg_path.resolve()
                if raw_cfg_path.is_absolute()
                else (root_resolved / raw_cfg_path).resolve()
            )
            if resolved_cfg.is_relative_to(root_resolved):
                stored_cfg_path = resolved_cfg.relative_to(root_resolved).as_posix()
        except OSError:
            pass
        selection_check_rule = check_contract.rule_ref(
            "engineering-ci.selection",
            getattr(selection_config, "schema_version", 1),
            path=stored_cfg_path,
            digest=config_digest.removeprefix("sha256:"),
        )
    hygiene_rule = (hygiene_identity or {}).get("effective_check_config_ref")
    sources_rule = (sources_identity or {}).get("effective_check_config_ref")
    effective_sel_cfg = selection_config
    if (
        effective_sel_cfg is None
        and config_path is not None
        and Path(config_path).is_file()
    ):
        try:
            effective_sel_cfg = selection_config_mod.load_config(config_path)
        except selection_config_mod.SelectionError:
            effective_sel_cfg = None
    workflow_rule_by_check = resolve_workflow_rules(
        selection_check_rule,
        effective_sel_cfg,
        root=root,
        file_digests=workflow_config_digests,
        changeset=changeset,
        config_path=config_path,
    )
    scope_by_name = {
        name: item
        for item in check_scope
        if isinstance((name := item.get("name")), str) and name
    }
    authority_proven = True
    parsed_profile: planning_scope.ParsedEffectiveProfile | None = None
    changeset_git = (
        git_from_changeset(changeset) if effective_profile is not None else None
    )
    if effective_profile is not None:
        assert changeset_git is not None
        # When repo-local per-Ref profiles are independently observed and validated
        # against each Ref's own target/action, the multi-ref container profile is
        # validated structurally without forcing Ref A's single-branch target to
        # list every sibling branch in the same push.
        container_git = (
            None
            if (
                changeset.snapshot == "multi" and per_ref_effective_profiles is not None
            )
            else changeset_git
        )
        parsed_profile = planning_scope.parse_effective_profile(
            effective_profile, git=container_git, error_type=error_type
        )
        if container_git is None and changeset.snapshot == "multi":
            refs_for_check = list(changeset.references or ())
            any_ref_covered = False
            for ref in refs_for_check:
                if not isinstance(ref, Mapping):
                    continue
                try:
                    planning_scope.match_per_ref_profile_event(
                        effective_profile, ref, error_type=error_type
                    )
                    any_ref_covered = True
                    break
                except ValueError:
                    continue
            if not any_ref_covered:
                raise error_type("effective_profile_event_mismatch")
        authority_proven = planning_scope.verify_profile_authority(
            effective_profile,
            selection_rule=sel_rule,
            hygiene_rule=hygiene_rule,
            sources_rule=sources_rule,
            config_policy=getattr(selection_config, "effective_profile_policy", None),
            independent_approval=independent_approval,
            error_type=error_type,
        )
    if (
        per_ref_scopes is None
        and changeset.snapshot == "multi"
        and changeset.references
    ):
        sel_cfg = effective_sel_cfg
        if sel_cfg is not None:
            per_ref_selections, per_ref_scopes = (
                planning_scope.per_ref_selections_and_scopes(
                    changeset.references,
                    sel_cfg,
                    changeset.root,
                    hygiene_config=hygiene_config,
                    sources_config=sources_config,
                    sources_identity=sources_identity,
                    config_path=config_path,
                    hygiene_config_path=(
                        hygiene_identity.get("path")
                        if isinstance(hygiene_identity, Mapping)
                        else None
                    ),
                    sources_config_path=(
                        sources_identity.get("path")
                        if isinstance(sources_identity, Mapping)
                        else None
                    ),
                    content_version=source_inventory.MEMBER_CONTENT_VERSION,
                )
            )
    per_ref = derive_per_ref_projections(
        changeset,
        scope_by_name=scope_by_name,
        selection_rule=sel_rule,
        hygiene_rule=hygiene_rule,
        sources_rule=sources_rule,
        consumer=consumer,
        profile_ref=profile_ref or (effective_profile or {}).get("profile_ref"),
        profile_source=profile_source
        or (effective_profile or {}).get("approval_source"),
        hygiene_config=hygiene_config,
        code_prefixes=code_prefixes,
        source_prefixes=source_prefixes,
        weaver_prefixes=weaver_prefixes,
        effective_profile=effective_profile,
        per_ref_effective_profiles=per_ref_effective_profiles,
        per_ref_scopes=per_ref_scopes,
        per_ref_selections=per_ref_selections,
        sources_config=sources_config,
        sources_identity=sources_identity,
        selection_check_rule=selection_check_rule,
        workflow_rule_by_check=workflow_rule_by_check,
        selection_config=effective_sel_cfg,
        authority_proven=authority_proven,
        independent_approval=independent_approval,
        error_type=error_type,
    )
    if effective_profile is not None:
        return _derive_v2_from_profile(
            changeset,
            check_scope,
            effective_profile=effective_profile,
            selection_rule=sel_rule,
            hygiene_config=hygiene_config,
            hygiene_identity=hygiene_identity,
            sources_identity=sources_identity,
            consumer=consumer,
            content_binding=content_binding,
            per_ref=per_ref,
            selection_config=selection_config,
            selection_check_rule=selection_check_rule,
            workflow_rule_by_check=workflow_rule_by_check,
            authority_proven=authority_proven,
            parsed_profile=parsed_profile,
            git_map=changeset_git,
            error_type=error_type,
        )

    event_ref = event_ref_for_changeset(changeset)
    source_ref = source_ref_for_changeset(changeset, content_binding)
    baseline = planning_view.baseline_ref_for_changes(changeset)
    check_names = [str(item.get("name")) for item in check_scope]
    checks, missing, _conflicts, _unres_app, _unres_rules = project_expected_entries(
        check_names,
        scope_by_name={str(item.get("name")): item for item in check_scope},
        event_ref=event_ref,
        source_ref=source_ref,
        baseline_ref=baseline,
        selection_rule=sel_rule,
        profile_ref=profile_ref,
        effective_profile=None,
    )

    non_check = expected_non_check_obligations(
        getattr(changeset, "non_check_obligations", ())
    )
    if not checks and not non_check:
        status = "unknown"
        reason = "no_expected_checks"
        definitions_status = "unknown"
    elif not checks and non_check:
        status = "partial"
        reason = "consumer_profile_not_resolved"
        definitions_status = "requested_names_complete"
    else:
        status = "partial"
        reason = "consumer_profile_not_resolved"
        definitions_status = "partial" if missing else "requested_names_complete"
    projection: dict[str, Any] = {
        "kind": EXPECTED_KIND,
        "schema_version": EXPECTED_VERSION,
        "projection_source": "check_scope",
        "status": status,
        "reason": reason,
        "scope_id": planning_view.scope_identity(
            consumer,
            profile_ref,
            profile_source,
            event_ref,
            source_ref,
            sel_rule,
        ),
        "selection_rule_ref": sel_rule,
        "expected_set_ref": planning_view.set_identity(
            checks, non_check, schema_version=EXPECTED_VERSION
        ),
        "definitions_status": definitions_status,
        "applicability_status": "partial" if missing else "requested_scope",
        "consumer": consumer,
        "profile_ref": profile_ref,
        "profile_source": profile_source,
        "consumer_completeness": "not_claimed",
        "event_ref": event_ref,
        "source_ref": source_ref,
        "checks": checks,
        "missing": missing,
        "conflicts": [],
    }
    if non_check:
        projection["non_check_obligations"] = non_check
    if per_ref is not None:
        projection["per_ref"] = per_ref
    return projection
