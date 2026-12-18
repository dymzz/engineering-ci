"""Git impact selection, machine-readable plan and native test execution.

The selector lives in this installable package only. Dagger and Actions consume
the plan it produces; they never re-implement impact analysis. Consumer-specific
rules (module/test mapping, non-code inputs, escalation, prerequisites) are
configuration, not code.

Lower-level configuration parsing, Git ChangeSet resolution, Dependency DAG
activation, and pure Planning/Scope/View models live in
:mod:`engineering_ci.configuration.selection`, :mod:`engineering_ci.git_source`,
:mod:`engineering_ci.dependency.contract`, and :mod:`engineering_ci.planning`.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace as dc_replace
from importlib import metadata
from pathlib import Path
from typing import Any
from uuid import uuid4

from engineering_ci import (
    expected_checks,
    git_source,
    plan_contract,
    semconv_registry,
    source_inventory,
    workflow_analysis,
)
from engineering_ci.configuration import binding
from engineering_ci.configuration import selection as config_selection
from engineering_ci.dependency import contract as dependency_contract
from engineering_ci.git_source import (
    changeset,
    eci_source_contract,
)
from engineering_ci.identity.digest import DigestDomain, canonical_digest
from engineering_ci.planning import scope as planning_scope
from engineering_ci.planning import view as planning_view
from engineering_ci.pytest_tool import run_pytest
from engineering_ci.weaver_tool import RECORD as _WEAVER_TOOL

# Re-exported git source & configuration models/codecs
ZERO_OID = git_source.ZERO_OID
ChangeSet = git_source.ChangeSet
ref_changeset = git_source.ref_changeset
unborn_index_base = git_source.unborn_index_base


def parse_pre_push_stdin(text):
    return git_source.parse_pre_push_stdin(text, error_type=SelectionError)


def changeset_multi(root, refs, *, new_ref_baseline=None, config=None):
    return git_source.changeset_multi(
        root,
        refs,
        new_ref_baseline=new_ref_baseline,
        config=config,
        error_type=SelectionError,
    )


SCHEMA_VERSION = config_selection.SCHEMA_VERSION
PLAN_KIND = plan_contract.PLAN_KIND
POST_COMPLETION_PHASE = "post_completion"
MAX_CONFIG_BYTES = config_selection.MAX_CONFIG_BYTES
MAX_TEXT = config_selection.MAX_TEXT

_FRAMEWORKS = config_selection._FRAMEWORKS
_CONFIG_KEYS = config_selection._CONFIG_KEYS

SelectionError = config_selection.SelectionError
NonCodeRule = config_selection.NonCodeRule
CheckScopeConfig = config_selection.CheckScopeConfig
WorkflowChecksConfig = config_selection.WorkflowChecksConfig
CommitPolicyConfig = config_selection.CommitPolicyConfig
PushPolicyConfig = config_selection.PushPolicyConfig
Config = config_selection.Config

_text = planning_scope._text
_selection_error_for_path = config_selection._selection_error_for_path
_parse_dependency_edges = config_selection.parse_dependency_edges
_parse_config_bytes = config_selection.parse_config_bytes
_config_from_values = config_selection.config_from_values
load_config = config_selection.load_config
_parse_effective_profile_approvals = config_selection._parse_effective_profile_approvals
_parse_effective_profile_policy = config_selection._parse_effective_profile_policy
_json_sha256 = planning_scope._json_sha256
_normalize_config = config_selection.normalize_config
_config_ref_digest = config_selection._config_ref_digest
_identify_config = config_selection._identify_config
_CONFIG_CODEC = config_selection._CONFIG_CODEC
bind_config = config_selection.bind_config
config_identity = config_selection.config_identity
verify_config_identity_matches_file = (
    config_selection.verify_config_identity_matches_file
)
config_from_identity = config_selection.config_from_identity
resolve_new_ref_baseline = config_selection.resolve_new_ref_baseline
_fallback_hygiene_config = config_selection.fallback_hygiene_config

# Re-exported planning / scope / impact / target models & helpers
Selection = planning_scope.Selection
RefDecision = planning_scope.RefDecision
TargetIntent = planning_scope.TargetIntent
TargetBinding = planning_scope.TargetBinding
ImpactGraphObservation = planning_scope.ImpactGraphObservation
ImpactResolution = planning_scope.ImpactResolution

resolve_target_intents = planning_scope.resolve_target_intents
bind_test_targets = planning_scope.bind_test_targets
observe_tach_impact_graph = planning_scope.observe_tach_impact_graph
resolve_impact = planning_scope.resolve_impact
evaluate_scope = planning_scope.evaluate_scope
select = planning_scope.select

_WORKFLOW_SCRIPT_CHECK_NAMES = planning_scope.WORKFLOW_SCRIPT_CHECK_NAMES
_resolve_hygiene_input = planning_scope.resolve_hygiene_input
_resolve_sources_input = planning_scope.resolve_sources_input
source_check_applicability = planning_scope.source_check_applicability
workflow_script_check_scopes = planning_scope.workflow_script_check_scopes
_non_test_check_scopes = planning_scope.non_test_check_scopes
_check_scope = planning_scope.check_scope
_active_check_names = planning_scope._active_check_names

tree_content_id = planning_scope.tree_content_id
verify_protected_source_content = planning_scope.verify_protected_source_content
protected_source_content_matches = planning_scope.protected_source_content_matches
_ref_config_binding = planning_scope.ref_config_binding
_selection_entry_digest = planning_scope.selection_entry_digest
_ref_source_snapshot = planning_scope.ref_source_snapshot
_test_inventory_contains = planning_scope.test_inventory_contains
verify_per_ref_source_snapshot = planning_scope.verify_per_ref_source_snapshot
verify_materialized_source_snapshot = planning_scope.verify_materialized_source_snapshot
per_ref_selections_and_scopes = planning_scope.per_ref_selections_and_scopes

_normalized = planning_scope._normalized
_pytest_source_path = planning_scope.pytest_target_source_path
_matching_tree_observation = planning_scope.matching_tree_observation
_observe_tree_members = planning_scope.observe_tree_members
_pytest_source_lookup_from_members = planning_scope.pytest_source_lookup_from_members
_pytest_source_lookup = planning_scope.pytest_source_lookup
_discovered_test_target = planning_scope.discovered_test_target
_test_modules = planning_scope.test_modules
_tree_test_modules_from_members = planning_scope.tree_test_modules_from_members


def _tree_test_modules(
    root, tree, tests_dir_rel, source_lookup, *, tree_observation=None
):
    observation = (
        tree_observation
        if tree_observation is not None and tree_observation.locator.tree == tree
        else planning_scope.observe_tree_members(root, tree)
    )
    return planning_scope.tree_test_modules_from_members(
        observation, tests_dir_rel, source_lookup
    )


_configured_pytest_target = planning_scope.configured_pytest_target
pytest_target_candidates = planning_scope.pytest_target_candidates
_with_pytest_node = planning_scope._with_pytest_node
pytest_target_source_path = planning_scope.pytest_target_source_path
pytest_target_identity = planning_scope.pytest_target_identity
_pytest_targets_overlap = planning_scope.pytest_targets_overlap
pytest_native_target = planning_scope.pytest_native_target
pytest_target_arguments = planning_scope.pytest_target_arguments

_tach_graph_text = planning_scope.parse_tach_graph_text
_reverse_closure = planning_scope.reverse_closure
_module_for = planning_scope.module_for

# Git helpers delegated to git_source (preserving monkeypatch hook on _git)
_is_zero_oid = git_source.is_zero_oid
_resolve_git_dir = git_source.resolve_git_dir
_rev_parse = git_source.rev_parse
_object_type = git_source.object_type
_resolve = git_source.resolve_commit
_tree_of = git_source.tree_of


def _git(root, *args, env=None, data=None):
    return git_source.run_git_text(root, *args, env=env, data=data)


def _git_bytes(root, *args, env=None):
    return git_source.run_git_bytes(root, *args, env=env)


def index_source_refusal(root, expected_tree, *, index_file=None):
    """One Index source judgment shared by selection and execution."""
    return git_source.index_source_refusal(
        root, expected_tree, index_file=index_file, git_runner=_git
    )


def worktree_tree_refusal(root, expected_tree):
    """Refuse immutable commit/push/pr_merge execution when the worktree diverges."""
    return git_source.worktree_tree_refusal(root, expected_tree, git_runner=_git)


def worktree_content_binding(root, paths, *, require_files=False):
    """Bind the actual member bytes for a requested Source scope."""
    inventory = source_inventory.observe_members(
        root, paths, link_policy="refuse" if require_files else "internal"
    )
    return source_inventory.content_binding(inventory, require_files=require_files)


def directory_content_id(root, *, version=1):
    """Read a materialized Source using the declared content identity version."""
    inventory = source_inventory.observe_members(root, legacy=version == 1)
    return source_inventory.content_id(inventory, version=version)


def directory_content_id_for(root, declaration):
    return directory_content_id(
        root, version=source_inventory.content_version(declaration)
    )


def _tach_graph(path):
    p = Path(path)
    obs = planning_scope.observe_tach_impact_graph(p.parent, p.name)
    if obs.status == "unavailable":
        raise SelectionError(obs.reason or "tach_config_invalid")
    return obs.as_pair()


def _tree_tach_graph(root, tree, tach_rel_path):
    obs = planning_scope.observe_tach_impact_graph(root, tach_rel_path, tree=tree)
    if obs.status == "unavailable":
        raise SelectionError(obs.reason or "tach_config_invalid")
    return obs.as_pair()


def _selected_dependency_edges(tests, active_checks, base_prerequisites, config):
    return dependency_contract.activate_edges(
        config.dependency_edges,
        tests,
        active_checks,
        base_prerequisites,
        configured_prerequisites=config.prerequisites,
    )


def _build_dependency_contract(
    active_edges, effective_prereqs, config, *, declaration, selected_by, reason
):
    return dependency_contract.project_dependency_contract(
        active_edges,
        effective_prereqs,
        config.prerequisite_actions,
        declaration=declaration,
        selected_by=selected_by,
        reason=reason,
    )


def _version():
    try:
        return metadata.version("engineering-ci")
    except metadata.PackageNotFoundError:
        return "0+uninstalled"


def _digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _tach_check(root, config, changes):
    from engineering_ci import native_checks

    if changes.snapshot == "index":
        refusal = index_source_refusal(
            root, changes.execution_tree, index_file=changes.index_file
        )
    elif changes.execution_tree:
        refusal = worktree_tree_refusal(root, changes.execution_tree)
    else:
        refusal = None
    try:
        raw = binding.read_config_bytes(
            root / config.tach,
            limit=config_selection.MAX_CONFIG_BYTES,
            error_type=SelectionError,
        )
    except SelectionError:
        raw = None
    tach_sha = hashlib.sha256(raw).hexdigest() if raw is not None else None
    refusal = refusal or native_checks.tach_config_discovery_error(
        root, config.tach, raw
    )
    source_tree = changes.execution_tree or changes.tree
    if refusal:
        return {
            "status": "refused",
            "exit_code": 4,
            "stdout": "",
            "stderr": f"execution refused: {refusal}",
            "reason": refusal,
            "tach_sha256": tach_sha,
            "source_tree": source_tree,
            "snapshot": changes.snapshot,
        }
    argv = [*native_checks.LOCKED_TACH_ARGV, "check"]
    bound = native_checks.resolve_native_check_input(
        "tach",
        changes,
        root=root,
        executable=argv[0],
        argv=argv,
        config_ref={"path": config.tach, "sha256": tach_sha},
    )
    try:
        result = subprocess.run(
            list(bound.argv),
            cwd=root,
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return {
            "status": "unavailable",
            "exit_code": 127,
            "stdout": "",
            "stderr": "tach not found",
            "tach_sha256": tach_sha,
            "source_tree": source_tree,
            "snapshot": changes.snapshot,
            "native_check_input": {
                "source_tree": bound.source_tree,
                "config_ref": bound.config_ref,
                "argv": list(bound.argv),
                "executable": bound.executable,
            },
        }
    raw_stdout = result.stdout or b""
    raw_stderr = result.stderr or b""
    stdout_text = raw_stdout.decode("utf-8", errors="replace")
    stderr_text = raw_stderr.decode("utf-8", errors="replace")
    summary = native_checks.reduce_native_diagnostics(
        "tach",
        exit_code=result.returncode,
        finding_exit_codes=(),
        unavailable_exit_codes=(127,),
        require_findings_on_finding_exit=False,
        forbid_findings_on_zero=False,
        failure_reason="tach_check_failed",
        unavailable_reason="tool_unavailable",
    )
    if summary.outcome == "clean":
        status = "passed"
    elif summary.reason == "tool_unavailable" or result.returncode == 127:
        # Reducer reports unavailable tools as outcome=failure + tool_unavailable.
        status = "unavailable"
    else:
        status = "failed"
    return {
        "status": status,
        "exit_code": result.returncode,
        "reason": None if status == "passed" else summary.reason,
        "stdout": stdout_text[-4000:],
        "stderr": stderr_text[-4000:],
        "stdout_sha256": "sha256:" + hashlib.sha256(raw_stdout).hexdigest(),
        "stderr_sha256": "sha256:" + hashlib.sha256(raw_stderr).hexdigest(),
        "tach_sha256": tach_sha,
        "source_tree": source_tree,
        "snapshot": changes.snapshot,
        "locked_tach_version": native_checks.LOCKED_TACH_VERSION,
        "native_check_input": {
            "source_tree": bound.source_tree,
            "config_ref": bound.config_ref,
            "argv": list(bound.argv),
            "executable": bound.executable,
            "changed_paths": list(bound.changed_paths),
            "complete": bound.complete,
        },
    }


def _graph_validation(selection, config, root, value):
    if value is None:
        return {"status": "not_executed"}
    expected_sha = _digest(root / config.tach)
    expected_tree = selection.changeset.execution_tree or selection.changeset.tree
    if value.get("tach_sha256") != expected_sha:
        return {"status": "untrusted", "reason": "tach_config_mismatch"}
    if value.get("source_tree") != expected_tree:
        return {"status": "untrusted", "reason": "source_tree_mismatch"}
    report = {
        "status": value.get("status", "failed"),
        "exit_code": value.get("exit_code"),
        "tach_sha256": value.get("tach_sha256"),
        "source_tree": value.get("source_tree"),
    }
    if value.get("reason") is not None:
        report["reason"] = value.get("reason")
    for key in (
        "stdout_sha256",
        "stderr_sha256",
        "locked_tach_version",
        "native_check_input",
    ):
        if value.get(key) is not None:
            report[key] = value.get(key)
    return report


def plan(
    selection,
    *,
    config,
    config_path,
    root,
    tach_validation=None,
    hygiene_config=None,
    hygiene_config_path=None,
    sources_config=None,
    sources_config_path=None,
    effective_profile=None,
    effective_profile_path=None,
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner=None,
    independent_approval=None,
):
    """Machine-readable handoff shared by local CLI, Dagger and Actions."""
    root, config_path = Path(root), Path(config_path)
    selected_config = bind_config(config_path, config, root=root)
    config = selected_config.model
    tach_path = root / config.tach
    loaded_hygiene, bound_hygiene = _resolve_hygiene_input(
        root,
        config,
        hygiene_config=hygiene_config,
        hygiene_config_path=hygiene_config_path,
    )
    loaded_sources, bound_sources = _resolve_sources_input(
        root,
        sources_config=sources_config,
        sources_config_path=sources_config_path,
    )
    hygiene_identity = bound_hygiene.identity if bound_hygiene is not None else None
    sources_identity = bound_sources.identity if bound_sources is not None else None
    exec_tree = getattr(selection.changeset, "execution_tree", None)
    matching_obs = (
        _matching_tree_observation(selection.tree_observations, root, exec_tree)
        if exec_tree
        else None
    )
    is_multi = selection.changeset.snapshot == "multi" and bool(
        selection.changeset.references
    )
    resolved_profile_path = None
    prof_rel: str | None = None
    profile_scope: str | None = None
    profile_raw_sha: str | None = None
    if effective_profile_path is not None:
        prof_loc = binding.ConfigLocation.resolve(effective_profile_path, root=root)
        resolved_profile_path = prof_loc.path
        profile_scope = prof_loc.policy_scope
        if prof_loc.policy_scope == "repo_target_tree":
            prof_rel = prof_loc.stored_path
    loaded_profile = effective_profile
    per_ref_effective_profiles: (
        list[tuple[dict[str, Any] | None, dict[str, Any]]] | None
    ) = None
    if loaded_profile is None and resolved_profile_path is not None:
        if (
            is_multi
            and prof_rel is not None
            and git_source.resolve_git_dir(root) is not None
        ):
            per_ref_effective_profiles = []
            first_valid_prof: dict[str, Any] | None = None
            first_valid_binding: dict[str, Any] | None = None
            first_error_reason: str | None = None
            for ref in selection.changeset.references:
                if isinstance(ref, dict) and ref.get("ref_action") == "delete":
                    obs_prof, obs_binding = (
                        planning_scope.observe_effective_profile_for_delete_ref(
                            root,
                            prof_rel,
                            ref,
                            error_type=expected_checks.ExpectedError,
                        )
                    )
                    per_ref_effective_profiles.append((obs_prof, obs_binding))
                    if obs_prof is not None and first_valid_prof is None:
                        first_valid_prof = obs_prof
                        first_valid_binding = obs_binding
                    elif obs_prof is None and first_error_reason is None:
                        first_error_reason = str(
                            obs_binding.get("reason") or "effective_profile_missing"
                        )
                elif (
                    isinstance(ref, dict)
                    and isinstance(ref.get("tree"), str)
                    and ref["tree"]
                ):
                    obs_prof, obs_binding = (
                        planning_scope.observe_effective_profile_for_tree(
                            root,
                            ref["tree"],
                            prof_rel,
                            ref=ref,
                            error_type=expected_checks.ExpectedError,
                        )
                    )
                    per_ref_effective_profiles.append((obs_prof, obs_binding))
                    if obs_prof is not None and first_valid_prof is None:
                        first_valid_prof = obs_prof
                        first_valid_binding = obs_binding
                    elif obs_prof is None and first_error_reason is None:
                        first_error_reason = str(
                            obs_binding.get("reason") or "effective_profile_missing"
                        )
                else:
                    per_ref_effective_profiles.append(
                        (
                            None,
                            {
                                "status": "missing",
                                "policy_scope": "repo_target_tree",
                                "path": prof_rel,
                                "reason": "effective_profile_missing",
                            },
                        )
                    )
                    if first_error_reason is None:
                        first_error_reason = "effective_profile_missing"
            if first_valid_prof is not None and first_valid_binding is not None:
                loaded_profile = first_valid_prof
                profile_raw_sha = first_valid_binding.get("sha256")
            else:
                raise expected_checks.ExpectedError(
                    first_error_reason or "effective_profile_missing"
                )
        elif (
            not is_multi
            and prof_rel is not None
            and selection.changeset.snapshot != "worktree"
            and selection.changeset.ref_action != "delete"
            and git_source.resolve_git_dir(root) is not None
        ):
            if selection.changeset.snapshot == "index":
                profile_target_tree = exec_tree or getattr(
                    selection.changeset, "index_tree", None
                )
                if not profile_target_tree:
                    idx_file = getattr(selection.changeset, "index_file", None)
                    idx_env = (
                        {"GIT_INDEX_FILE": str(Path(idx_file).resolve())}
                        if idx_file is not None
                        else None
                    )
                    wt = git_source.run_git_text(root, "write-tree", env=idx_env)
                    profile_target_tree = (
                        wt.stdout.strip() if wt.returncode == 0 else None
                    )
            else:
                profile_target_tree = exec_tree or getattr(
                    selection.changeset, "tree", None
                )
            if not profile_target_tree:
                raise expected_checks.ExpectedError("effective_profile_missing")
            tree_prof, tree_binding = planning_scope.observe_effective_profile_for_tree(
                root,
                profile_target_tree,
                prof_rel,
                error_type=expected_checks.ExpectedError,
            )
            if tree_prof is not None:
                loaded_profile = tree_prof
                profile_raw_sha = tree_binding.get("sha256")
            else:
                raise expected_checks.ExpectedError(
                    str(tree_binding.get("reason") or "effective_profile_missing")
                )
        else:
            loaded_profile = expected_checks.load_effective_profile(
                resolved_profile_path
            )
    profile_identity = (
        expected_checks.effective_profile_identity(
            path=resolved_profile_path,
            profile=loaded_profile,
            root=root,
            raw_sha256=profile_raw_sha,
            policy_scope=profile_scope,
        )
        if loaded_profile is not None
        else None
    )

    observed_graph = getattr(selection, "impact_graph", None)
    tach_obs: ImpactGraphObservation | None = None

    if prof_rel is None:
        prof_rel = planning_scope.effective_profile_rel_path(
            resolved_profile_path, root
        )
    profile_changed = bool(
        prof_rel is not None and prof_rel in set(selection.changeset.paths)
    )

    per_ref_entries = ()
    per_ref_scopes = None
    decision_origin = "automatic"
    if is_multi:
        prior_sels = getattr(selection, "per_ref_selections", ())
        per_ref_full = (
            [bool(item.full_tests) for item in prior_sels]
            if len(prior_sels) == len(selection.changeset.references)
            else None
        )
        per_ref_profile_changed = [
            bool(
                prof_rel is not None
                and isinstance(ref, dict)
                and prof_rel in set(ref.get("paths") or ())
            )
            for ref in selection.changeset.references
        ]
        final_ref_sels: list[planning_scope.Selection] = []
        per_ref_entries, per_ref_scopes = per_ref_selections_and_scopes(
            selection.changeset.references,
            config,
            root,
            full=selection.full_tests,
            hygiene_config=loaded_hygiene,
            sources_config=loaded_sources,
            sources_identity=sources_identity,
            tach_graph=None,
            all_tests=None,
            config_path=config_path,
            hygiene_config_path=hygiene_config_path,
            sources_config_path=sources_config_path,
            bound_configs={
                "ci-selection.toml": selected_config,
                "ci-hygiene.toml": bound_hygiene,
                "ci-sources.toml": bound_sources,
            },
            content_version=source_inventory.MEMBER_CONTENT_VERSION,
            tree_observations=selection.tree_observations,
            prior_per_ref_selections=prior_sels,
            use_native_tach=use_native_tach,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            per_ref_full=per_ref_full,
            per_ref_profile_changed=per_ref_profile_changed,
            collect_selections=final_ref_sels,
        )
        final_selection = planning_scope.aggregate_selection_from_per_ref(
            selection.changeset,
            config,
            per_ref_entries,
            per_ref_selections=final_ref_sels,
            tree_observations=selection.tree_observations,
        )
        if final_selection.impact_graph is not None:
            tach_obs = final_selection.impact_graph
        elif tach_obs is None:
            tach_obs = planning_scope.observe_tach_impact_graph(
                root,
                config.tach,
                src_root=config.src_root,
                tree=None,
                tests_dir=config.tests_dir,
                use_native_cli=False,
            )
        decision = planning_scope.evaluate_scope(
            final_selection.changeset,
            config,
            root,
            explicit_selection=final_selection,
            hygiene_config=loaded_hygiene,
            sources_config=loaded_sources,
            sources_identity=sources_identity,
            config_path=config_path,
            effective_profile_changed=profile_changed,
        )
        scope = list(decision.check_scope)
        active_edges = decision.active_edges
        effective_prereqs = decision.effective_prerequisites
    else:
        # Missing config_digest is an explicit caller target list. Do not stamp
        # the current config digest onto it; that would impersonate an automatic
        # decision produced under this config.
        explicit_selection = None
        recorded_selection = selection
        if selection.config_digest is None:
            explicit_selection = dc_replace(selection, checks=tuple(config.checks))
            recorded_selection = None
            decision_origin = "explicit"
        decision = planning_scope.evaluate_scope(
            selection.changeset,
            config,
            root,
            selection_result=recorded_selection,
            explicit_selection=explicit_selection,
            full=selection.full_tests,
            hygiene_config=loaded_hygiene,
            sources_config=loaded_sources,
            sources_identity=sources_identity,
            config_path=config_path,
            effective_profile_changed=profile_changed,
            tach_graph=(
                observed_graph
                if observed_graph is not None
                and observed_graph.status in {"declared_toml", "native_tach"}
                and (not use_native_tach or observed_graph.status == "native_tach")
                else None
            ),
            tree_observation=matching_obs,
            use_native_tach=use_native_tach,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
        )
        final_selection = decision.selection
        scope = list(decision.check_scope)
        active_edges = decision.active_edges
        effective_prereqs = decision.effective_prerequisites
        if final_selection.impact_graph is not None:
            tach_obs = final_selection.impact_graph

    if tach_obs is None:
        if exec_tree and matching_obs is None:
            matching_obs = planning_scope.observe_tree_members(root, exec_tree)
        tach_obs = planning_scope.observe_tach_impact_graph(
            root,
            config.tach,
            src_root=config.src_root,
            tree=exec_tree
            if matching_obs is not None and matching_obs.status == "complete"
            else None,
            tests_dir=config.tests_dir,
            use_native_cli=use_native_tach,
            tach_executable=tach_executable,
            runner=tach_runner,
        )

    tach_graph = (
        tach_obs.as_pair()
        if tach_obs.status in {"declared_toml", "native_tach"}
        else None
    )
    tach_sha256 = (
        tach_obs.tach_sha256 if tach_obs.tach_sha256 is not None else _digest(tach_path)
    )

    resolved_tests = final_selection.resolved_all_tests
    if resolved_tests is not None:
        all_tests: tuple[str, ...] = resolved_tests
    elif is_multi and per_ref_entries:
        per_ref_test_union = sorted(
            {
                str(test_name)
                for entry in per_ref_entries
                if entry.get("ref_action") != "delete"
                for test_name in (
                    (entry.get("source_snapshot_ref") or {}).get("tests_modules") or ()
                )
                if isinstance(test_name, str)
            }
        )
        if per_ref_test_union or all(
            entry.get("ref_action") == "delete"
            or (entry.get("source_snapshot_ref") or {}).get("inventory_status")
            == "complete"
            for entry in per_ref_entries
        ):
            all_tests = tuple(per_ref_test_union)
        else:
            lookup = (
                _pytest_source_lookup(root) if config.framework == "pytest" else None
            )
            all_tests = _test_modules(root, config.tests_dir, lookup)
    elif (
        matching_obs is not None and matching_obs.status == "complete" and not is_multi
    ):
        tree_lookup = (
            planning_scope.pytest_source_lookup_from_members(matching_obs)
            if config.framework == "pytest"
            else None
        )
        tree_tests = planning_scope.tree_test_modules_from_members(
            matching_obs, config.tests_dir, tree_lookup
        )
        if tree_tests is not None:
            all_tests = tree_tests
        else:
            lookup = (
                _pytest_source_lookup(root) if config.framework == "pytest" else None
            )
            all_tests = _test_modules(root, config.tests_dir, lookup)
    else:
        lookup = _pytest_source_lookup(root) if config.framework == "pytest" else None
        all_tests = _test_modules(root, config.tests_dir, lookup)

    graph = _graph_validation(final_selection, config, root, tach_validation)

    declaration = {
        "path": str(config_path),
        "sha256": selected_config.identity.get("sha256"),
    }
    selected_by = (
        "full"
        if final_selection.full_tests
        else "escalated"
        if final_selection.escalated
        else "targeted"
    )
    dep_contract = _build_dependency_contract(
        active_edges,
        effective_prereqs,
        config,
        declaration=declaration,
        selected_by=selected_by,
        reason=final_selection.escalation_reason,
    )
    content_binding = (
        worktree_content_binding(root, final_selection.changeset.paths)
        if final_selection.changeset.snapshot == "worktree"
        and final_selection.changeset.paths
        else None
    )
    consumer_config = planning_scope.plan_consumer_config(config)
    if not is_multi and exec_tree and git_source.resolve_git_dir(root) is not None:
        wf_digests = planning_scope.workflow_config_digests_from_tree(
            root,
            exec_tree,
            config.workflow_checks,
            tree_observation=matching_obs,
        )
    else:
        wf_digests = workflow_analysis.workflow_config_digests(
            root, config.workflow_checks
        )
    if (
        per_ref_effective_profiles is None
        and is_multi
        and loaded_profile is not None
        and prof_rel is not None
        and git_source.resolve_git_dir(root) is not None
    ):
        per_ref_effective_profiles = []
        for ref in selection.changeset.references:
            if isinstance(ref, dict) and ref.get("ref_action") == "delete":
                per_ref_effective_profiles.append(
                    planning_scope.observe_effective_profile_for_delete_ref(
                        root,
                        prof_rel,
                        ref,
                        error_type=expected_checks.ExpectedError,
                    )
                )
            elif (
                isinstance(ref, dict)
                and isinstance(ref.get("tree"), str)
                and ref["tree"]
            ):
                per_ref_effective_profiles.append(
                    planning_scope.observe_effective_profile_for_tree(
                        root,
                        ref["tree"],
                        prof_rel,
                        ref=ref,
                        error_type=expected_checks.ExpectedError,
                    )
                )
            else:
                per_ref_effective_profiles.append(
                    (
                        None,
                        {
                            "status": "missing",
                            "policy_scope": "repo_target_tree",
                            "path": prof_rel,
                            "reason": "effective_profile_missing",
                        },
                    )
                )
    expected = expected_checks.derive_expected_checks(
        final_selection.changeset,
        scope,
        config_path=config_path,
        selection_binding=selected_config,
        content_binding=content_binding,
        hygiene_config=loaded_hygiene,
        hygiene_identity=hygiene_identity,
        sources_config=loaded_sources,
        sources_identity=sources_identity,
        effective_profile=loaded_profile,
        code_prefixes=config.check_scope.code_prefixes,
        source_prefixes=config.check_scope.source_prefixes,
        weaver_prefixes=consumer_config["weaver_prefixes"],
        selection_config=config,
        per_ref_scopes=per_ref_scopes,
        per_ref_selections=per_ref_entries,
        per_ref_effective_profiles=per_ref_effective_profiles,
        root=root,
        workflow_config_digests=wf_digests,
        independent_approval=independent_approval,
    )
    tach_input = {
        "path": config.tach,
        "sha256": tach_sha256,
        "graph_status": tach_obs.status,
    }
    if tach_obs.graph_digest is not None:
        tach_input["graph_digest"] = tach_obs.graph_digest
    if tach_obs.status == "native_tach":
        tach_input["module_graph_digest"] = tach_obs.module_graph_digest
        tach_input["file_graph_digest"] = tach_obs.file_graph_digest
        tach_input["file_reverse"] = {
            k: list(v) for k, v in sorted(tach_obs.file_reverse.items())
        }
        tach_input["source_roots"] = list(tach_obs.source_roots)
        tach_input["exclude"] = list(tach_obs.exclude)
        tach_input["tool_version"] = tach_obs.tool_version
        tach_input["native_argv"] = list(tach_obs.native_argv)
        tach_input["native_exit_code"] = tach_obs.native_exit_code
        tach_input["native_stdout_sha256"] = tach_obs.native_stdout_sha256
        tach_input["source_origin"] = tach_obs.source_origin
    elif tach_obs.status == "native_tach_failed":
        tach_input["native_tach_status"] = tach_obs.native_tach_status
        tach_input["reason"] = tach_obs.reason
        tach_input["tool_version"] = tach_obs.tool_version
        tach_input["native_argv"] = list(tach_obs.native_argv)
        tach_input["native_exit_code"] = tach_obs.native_exit_code
        tach_input["native_stderr"] = tach_obs.native_stderr
        tach_input["source_origin"] = tach_obs.source_origin
    if tach_graph is not None:
        tach_input["modules"] = list(tach_graph[0])
        tach_input["reverse"] = {k: list(v) for k, v in sorted(tach_graph[1].items())}
    tach_input["all_tests"] = list(all_tests)
    config_id = dict(selected_config.identity)
    if wf_digests or any(c in _WORKFLOW_SCRIPT_CHECK_NAMES for c in config.checks):
        config_id["workflow_config_digests"] = wf_digests
    inputs_payload = {
        "config": config_id,
        "tach": tach_input,
    }
    if hygiene_identity is not None:
        inputs_payload["hygiene"] = hygiene_identity
    if sources_identity is not None:
        inputs_payload["sources"] = sources_identity
    if profile_identity is not None:
        inputs_payload["effective_profile"] = profile_identity
    generator_payload = {
        "name": "engineering-ci",
        "version": _version(),
        "config_sha256": selected_config.identity.get("sha256"),
        "tach_sha256": tach_sha256,
    }
    if loaded_profile is not None:
        generator_payload["effective_profile_sha256"] = loaded_profile.get(
            "profile_sha256"
        )
    selection_payload = {
        "status": final_selection.status,
        "tests": list(final_selection.tests),
        "checks": list(final_selection.checks),
        "prerequisites": sorted(effective_prereqs),
        "escalated": final_selection.escalated,
        "escalation_reason": final_selection.escalation_reason,
        "full_tests": final_selection.full_tests,
        **consumer_config,
        "tach_graph_validation": graph,
        "decision_origin": decision_origin,
        "reasons": {
            name: list(items) for name, items in sorted(final_selection.reasons.items())
        },
    }
    if per_ref_entries:
        selection_payload["per_ref"] = list(per_ref_entries)
    for observed in (selected_config, bound_hygiene, bound_sources):
        if observed is not None and not observed.is_current():
            raise SelectionError("config_changed_during_read")
    final_obs = final_selection.tree_observations or selection.tree_observations
    source_tree_id = (
        tree_content_id(
            root,
            final_selection.changeset.execution_tree,
            version=source_inventory.MEMBER_CONTENT_VERSION,
            observation=_matching_tree_observation(
                final_obs,
                root,
                final_selection.changeset.execution_tree,
            ),
        )
        if final_selection.changeset.execution_tree
        else None
    )
    git_payload = planning_view.project_changeset(
        final_selection.changeset,
        root=root,
        content_binding=content_binding,
        source_tree_id=source_tree_id,
        source_tree_id_version=source_inventory.MEMBER_CONTENT_VERSION,
    )
    return {
        "schema_version": plan_contract.PLAN_VERSION,
        "kind": PLAN_KIND,
        "dependency_contract": dep_contract,
        "generator": generator_payload,
        "git": git_payload,
        "selection": selection_payload,
        "check_scope": scope,
        "expected_checks": expected,
        "prerequisite_actions": {
            name: dict(spec)
            for name, spec in sorted(config.prerequisite_actions.items())
        },
        "inputs": inputs_payload,
    }


def _relative_source_path(root, path):
    root = Path(root).resolve()
    value = Path(path)
    resolved = value.resolve() if value.is_absolute() else (root / value).resolve()
    if not resolved.is_relative_to(root):
        raise SelectionError("post_completion_path_escapes_source")
    return resolved.relative_to(root).as_posix(), resolved


def _file_binding(root, path):
    relative, resolved = _relative_source_path(root, path)
    if not resolved.is_file():
        raise SelectionError("post_completion_input_missing")
    return {"path": relative, "sha256": _digest(resolved)}


def _registry_closure(root, registry_rel, manifest_rel):
    """Bind Registry directory via the existing per-file manifest contract."""
    manifest = _file_binding(root, manifest_rel)
    try:
        expected = json.loads((root / manifest["path"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise SelectionError("post_completion_registry_manifest_invalid") from None
    if not isinstance(expected, dict) or not expected:
        raise SelectionError("post_completion_registry_manifest_invalid")
    reg_rel, reg_path = _relative_source_path(root, registry_rel)
    if not reg_path.is_dir():
        raise SelectionError("post_completion_input_missing")
    actual = {}
    for path in sorted(
        reg_path.rglob("*"), key=lambda item: item.relative_to(reg_path).as_posix()
    ):
        if path.is_symlink():
            raise SelectionError("post_completion_registry_symlink")
        if path.is_file():
            actual[path.relative_to(reg_path).as_posix()] = _digest(path)
    if actual != expected:
        raise SelectionError("post_completion_registry_bytes_mismatch")
    return {
        "path": reg_rel,
        "sha256": semconv_registry.registry_tree_digest(actual),
        "manifest": manifest,
        "files": actual,
    }


def _advice_closure(root, relative):
    adv_rel, adv_path = _relative_source_path(root, relative)
    if not adv_path.is_dir():
        raise SelectionError("post_completion_input_missing")
    files = {}
    for path in sorted(
        adv_path.rglob("*.rego"),
        key=lambda item: item.relative_to(adv_path).as_posix(),
    ):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(adv_path).as_posix()
        if ".." in Path(rel).parts:
            raise SelectionError("post_completion_advice_path_invalid")
        files[rel] = _digest(path)
    if not files:
        raise SelectionError("post_completion_advice_empty")
    if "otel.rego" not in files:
        raise SelectionError("post_completion_advice_default_missing")
    if "cicd-error-type.rego" not in files:
        raise SelectionError("post_completion_advice_conditional_missing")
    return {
        "path": adv_rel,
        "sha256": canonical_digest(files, DigestDomain.WEAVER_ADVICE, 1).sha256,
        "files": files,
    }


def _capture_span_matches(capture, span):
    matches = 0
    for resource in capture.get("resourceSpans") or []:
        for scope in resource.get("scopeSpans") or []:
            for item in scope.get("spans") or []:
                if item.get("traceId") == span.get("trace_id") and item.get(
                    "spanId"
                ) == span.get("span_id"):
                    matches += 1
    return matches


def compute_weaver_input_closure(root, weaver_config):
    """Recompute the Native Weaver input closure from ``ci-weaver.toml`` alone."""
    root = Path(root)
    weaver_rel, weaver_path = _relative_source_path(root, weaver_config)
    if not weaver_path.is_file():
        raise SelectionError("post_completion_input_missing")
    try:
        data = tomllib.loads(weaver_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise SelectionError("post_completion_weaver_config_invalid") from error
    required = (
        "registry",
        "registry_manifest",
        "matcher_config",
        "otlp",
        "expectations",
        "advice_policies",
    )
    for key in required:
        if not isinstance(data.get(key), str) or not data[key]:
            raise SelectionError(f"post_completion_{key}_undeclared")
    registry = _registry_closure(root, data["registry"], data["registry_manifest"])
    matcher = _file_binding(root, data["matcher_config"])
    advice = _advice_closure(root, data["advice_policies"])
    otlp = _file_binding(root, data["otlp"])
    expectations = _file_binding(root, data["expectations"])
    closure = {
        "weaver_config": {"path": weaver_rel, "sha256": _digest(weaver_path)},
        "registry": registry,
        "matcher_config": matcher,
        "advice_policies": advice,
        "otlp": otlp,
        "expectations": expectations,
        "weaver_tool": dict(_WEAVER_TOOL),
        "origin": {
            "repository": (data.get("origin") or {}).get("repository"),
            "commit": (data.get("origin") or {}).get("commit"),
            "version": (data.get("origin") or {}).get("version"),
        },
        "expected_matchers": list(data.get("expected_matchers") or []),
    }
    closure["sha256"] = canonical_digest(
        {
            "weaver_config": closure["weaver_config"],
            "registry": {
                "path": registry["path"],
                "sha256": registry["sha256"],
                "manifest": registry["manifest"],
            },
            "matcher_config": matcher,
            "advice_policies": {
                "path": advice["path"],
                "sha256": advice["sha256"],
                "files": advice["files"],
            },
            "otlp": otlp,
            "expectations": expectations,
            "weaver_tool": closure["weaver_tool"],
        },
        DigestDomain.WEAVER_CLOSURE,
        1,
    ).sha256
    return closure


def post_completion_plan(
    *,
    root,
    config_path,
    weaver_config,
    run_id,
    attempt,
    result,
    source_tree_id=None,
):
    """Explicit Terminal Plan from one ``ci-weaver.toml`` input closure."""
    root = Path(root)
    config_path = Path(config_path)
    if (
        not isinstance(run_id, str)
        or not run_id
        or type(attempt) is not int
        or attempt < 1
        or not isinstance(result, str)
        or not result
    ):
        raise SelectionError("post_completion_identity_invalid")
    closure = compute_weaver_input_closure(root, weaver_config)
    try:
        expected = json.loads(
            (root / closure["expectations"]["path"]).read_text(encoding="utf-8")
        )
        capture = json.loads(
            (root / closure["otlp"]["path"]).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnicodeError) as error:
        raise SelectionError("post_completion_inputs_unreadable") from error
    source = expected.get("source") if isinstance(expected, dict) else None
    evidence = expected.get("terminal_evidence") if isinstance(expected, dict) else None
    if (
        not isinstance(source, dict)
        or source.get("run_id") != run_id
        or source.get("attempt") != attempt
        or not isinstance(evidence, dict)
        or evidence.get("status") != "completed"
        or evidence.get("run_id") != run_id
        or evidence.get("attempt") != attempt
        or evidence.get("result") != result
    ):
        raise SelectionError("post_completion_evidence_mismatch")
    spans = expected.get("spans") if isinstance(expected, dict) else None
    if not isinstance(spans, list) or not spans:
        raise SelectionError("post_completion_expectations_invalid")
    for span in spans:
        if not isinstance(span, dict):
            raise SelectionError("post_completion_expectations_invalid")
        matches = _capture_span_matches(capture, span)
        if matches == 0:
            raise SelectionError("post_completion_missing_capture_span")
        if matches > 1:
            raise SelectionError("post_completion_duplicate_capture_span")
    binding = {
        "run_id": run_id,
        "attempt": attempt,
        "status": "completed",
        "result": result,
        **closure,
    }
    return {
        "schema_version": plan_contract.PLAN_VERSION,
        "kind": PLAN_KIND,
        "dependency_contract": plan_contract.prerequisite_contract(
            (),
            {},
            declaration={},
            selected_by="post_completion",
        ),
        "phase": POST_COMPLETION_PHASE,
        "generator": {
            "name": "engineering-ci",
            "version": _version(),
            "config_sha256": _digest(config_path) if config_path.is_file() else None,
        },
        "git": {
            "snapshot": "worktree",
            "changed_paths": [],
            "source_tree_id": source_tree_id,
            "execution_tree": None,
            "worktree_dirty": True,
        },
        "selection": {
            "status": "selected",
            "tests": [],
            "checks": ["weaver_terminal"],
            "prerequisites": [],
            "framework": "unittest",
            "tests_dir": "tests",
            "src_root": "src",
        },
        "check_scope": [
            {
                "name": "weaver_terminal",
                "status": "selected",
                "inputs": [
                    binding["otlp"]["path"],
                    binding["expectations"]["path"],
                    binding["weaver_config"]["path"],
                    binding["matcher_config"]["path"],
                    binding["advice_policies"]["path"],
                    binding["registry"]["path"],
                ],
                "reason": "post-completion binding",
            }
        ],
        "post_completion": binding,
        "inputs": {
            "config": {
                "path": str(config_path),
                "sha256": _digest(config_path) if config_path.is_file() else None,
            },
            "weaver": binding["weaver_config"],
            "closure_sha256": binding["sha256"],
        },
    }


def validate_post_completion_binding(plan, root):
    """Recompute the weaver.toml closure and refuse Native Terminal on drift."""
    root = Path(root)
    result = {
        "ok": False,
        "reason": None,
        "input_closure_verified": "failed",
        "source_tree_verified": "not_requested",
        "plan_closure_digest": None,
        "actual_closure_digest": None,
    }
    if plan.get("phase") != POST_COMPLETION_PHASE:
        result["reason"] = "post_completion_phase_required"
        return result
    binding = plan.get("post_completion")
    if not isinstance(binding, dict):
        result["reason"] = "post_completion_binding_missing"
        return result
    for key in (
        "run_id",
        "attempt",
        "status",
        "result",
        "weaver_config",
        "otlp",
        "expectations",
        "registry",
        "matcher_config",
        "advice_policies",
        "sha256",
    ):
        if key not in binding:
            result["reason"] = "post_completion_binding_incomplete"
            return result
    if binding.get("status") != "completed":
        result["reason"] = "post_completion_not_completed"
        return result
    if type(binding.get("attempt")) is not int or binding["attempt"] < 1:
        result["reason"] = "post_completion_attempt_invalid"
        return result
    if not isinstance(binding.get("run_id"), str) or not binding["run_id"]:
        result["reason"] = "post_completion_run_id_invalid"
        return result
    if not isinstance(binding.get("result"), str) or not binding["result"]:
        result["reason"] = "post_completion_result_invalid"
        return result
    weaver_cfg = binding.get("weaver_config") or {}
    if not isinstance(weaver_cfg, dict) or not weaver_cfg.get("path"):
        result["reason"] = "post_completion_weaver_config_invalid"
        return result
    result["plan_closure_digest"] = binding.get("sha256")
    try:
        actual = compute_weaver_input_closure(root, weaver_cfg["path"])
    except SelectionError as error:
        result["reason"] = str(error)
        return result
    result["actual_closure_digest"] = actual["sha256"]
    if actual["sha256"] != binding.get("sha256"):
        result["reason"] = "post_completion_closure_digest_mismatch"
        return result
    for key in (
        "weaver_config",
        "matcher_config",
        "otlp",
        "expectations",
        "advice_policies",
    ):
        planned = binding.get(key) or {}
        current = actual.get(key) or {}
        if planned.get("path") != current.get("path") or planned.get(
            "sha256"
        ) != current.get("sha256"):
            result["reason"] = f"post_completion_{key}_digest_mismatch"
            return result
        if key == "advice_policies" and planned.get("files") != current.get("files"):
            result["reason"] = "post_completion_advice_files_mismatch"
            return result
    planned_registry = binding.get("registry") or {}
    actual_registry = actual.get("registry") or {}
    if (
        planned_registry.get("path") != actual_registry.get("path")
        or planned_registry.get("sha256") != actual_registry.get("sha256")
        or (planned_registry.get("manifest") or {}).get("path")
        != (actual_registry.get("manifest") or {}).get("path")
        or (planned_registry.get("manifest") or {}).get("sha256")
        != (actual_registry.get("manifest") or {}).get("sha256")
    ):
        result["reason"] = "post_completion_registry_digest_mismatch"
        return result
    if planned_registry.get("files") is not None and planned_registry.get(
        "files"
    ) != actual_registry.get("files"):
        result["reason"] = "post_completion_registry_files_mismatch"
        return result
    if binding.get("weaver_tool") != actual.get("weaver_tool"):
        result["reason"] = "post_completion_weaver_tool_mismatch"
        return result
    try:
        expected = json.loads(
            (root / actual["expectations"]["path"]).read_text(encoding="utf-8")
        )
        capture = json.loads(
            (root / actual["otlp"]["path"]).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnicodeError):
        result["reason"] = "post_completion_inputs_unreadable"
        return result
    source = expected.get("source") if isinstance(expected, dict) else None
    evidence = expected.get("terminal_evidence") if isinstance(expected, dict) else None
    if (
        not isinstance(source, dict)
        or source.get("run_id") != binding["run_id"]
        or source.get("attempt") != binding["attempt"]
        or not isinstance(evidence, dict)
        or evidence.get("status") != "completed"
        or evidence.get("run_id") != binding["run_id"]
        or evidence.get("attempt") != binding["attempt"]
        or evidence.get("result") != binding["result"]
    ):
        result["reason"] = "post_completion_evidence_mismatch"
        return result
    spans = expected.get("spans") if isinstance(expected, dict) else None
    if not isinstance(spans, list) or not spans:
        result["reason"] = "post_completion_spans_missing"
        return result
    for span in spans:
        if not isinstance(span, dict) or _capture_span_matches(capture, span) != 1:
            result["reason"] = "post_completion_capture_span_mismatch"
            return result
    source_tree_id = (plan.get("git") or {}).get("source_tree_id")
    if source_tree_id:
        source_digest = directory_content_id_for(root, plan["git"])
        result["source_digest"] = source_digest
        if source_digest != source_tree_id:
            result["reason"] = "source_tree_mismatch"
            result["source_tree_verified"] = "failed"
            return result
        result["source_tree_verified"] = "verified"
    result["ok"] = True
    result["reason"] = None
    result["input_closure_verified"] = "verified"
    return result


def _host_pytest_targets(
    targets,
    root,
    tree,
    *,
    overlaid,
    checkout=None,
    base=None,
    delivered_outputs=(),
):
    actual_root = checkout if checkout is not None else root
    actual_lookup = (
        _pytest_source_lookup(actual_root, None)
        if checkout is not None
        else _pytest_source_lookup(root, tree)
    )
    if base is not None:
        base_lookup = _pytest_source_lookup(base, None)
    elif tree:
        base_lookup = _pytest_source_lookup(root, tree)
    else:
        base_lookup = actual_lookup
    live_lookup = _pytest_source_lookup(root, None)
    intents = planning_scope.resolve_target_intents(
        targets,
        lookup=actual_lookup,
        declared_outputs=delivered_outputs,
    )
    bindings = planning_scope.bind_test_targets(
        intents,
        actual_lookup,
        base_lookup=base_lookup,
        live_lookup=live_lookup,
        bound_source=bool(tree),
        overlaid=overlaid,
        delivered_outputs=delivered_outputs,
    )
    return (
        pytest_target_arguments([(item.argument, item.is_module) for item in bindings]),
        bindings,
    )


def _pytest_bound_pythonpath(pythonpath, checkout, source):
    paths = []
    for path in pythonpath.split(os.pathsep) if pythonpath else ():
        member = Path(path)
        if member.is_absolute() and (resolved := member.resolve()).is_relative_to(
            checkout
        ):
            path = str(source / resolved.relative_to(checkout))
        paths.append(path)
    return os.pathsep.join(paths)


def run_tests(
    modules,
    *,
    root,
    framework="unittest",
    src_root="src",
    python=None,
    expected_tree=None,
    index_tree=None,
    index_file=None,
    junit_path=None,
    capture=None,
    full_suite=False,
    source_overlay=None,
    source_checkout=None,
    observe_source=None,
    extra_env=None,
    delivered_outputs=(),
    report_root=None,
    report_directory=None,
    _already_materialized=False,
):
    """Run selected targets with their native framework; return the native exit."""
    modules = tuple(modules)
    if not modules:
        return 3
    if framework not in _FRAMEWORKS:
        raise SelectionError("framework_unsupported")
    root = Path(root).resolve()
    tree = index_tree or expected_tree
    refusal = None
    if index_tree is not None:
        refusal = index_source_refusal(root, index_tree, index_file=index_file)
    elif expected_tree is not None:
        refusal = worktree_tree_refusal(root, expected_tree)
    if refusal:
        if capture is not None:
            capture["source_refusal"] = refusal
        print(f"execution refused: {refusal}", file=sys.stderr)
        return 4

    executable = python or sys.executable
    with ExitStack() as cleanup:
        checkout, environment = root, dict(os.environ)
        if extra_env:
            environment.update({str(k): str(v) for k, v in extra_env.items()})
        materialized = bool(tree and framework == "pytest")
        if materialized and not _already_materialized:
            try:
                checkout, mat_env = cleanup.enter_context(
                    git_source.materialized_tree(
                        root, tree, head=_resolve(root, "HEAD")
                    )
                )
            except (git_source.GitSourceError, OSError) as error:
                if capture is not None:
                    capture["source_refusal"] = "pytest_target_materialization_failed"
                print(
                    f"execution refused: pytest_target_materialization_failed: {error}",
                    file=sys.stderr,
                )
                return 4
            environment = dict(mat_env)
            if extra_env:
                environment.update({str(k): str(v) for k, v in extra_env.items()})
        base = checkout
        source_kind = (
            "materialized_git_tree"
            if (materialized or _already_materialized)
            else "worktree"
        )
        if source_overlay is not None:
            try:
                checkout = cleanup.enter_context(source_overlay(base))
            except SelectionError as error:
                if capture is not None:
                    capture["source_refusal"] = error.code
                print(f"execution refused: {error.code}", file=sys.stderr)
                return 4
            source_kind += "_with_generated"
            environment["ENGINEERING_CI_ARTIFACT_DIR"] = str(checkout)
        if checkout != root:
            for key in ("PYTHONPATH", "ECI_PYTEST_SESSION_PYTHONPATH"):
                if key in environment:
                    environment[key] = _pytest_bound_pythonpath(
                        environment[key], root, checkout
                    )
        if tree:
            environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")

        managed = False
        origin: Path | None = None
        if framework == "pytest":
            origin = Path(source_checkout or root).resolve()
            managed, contract_refusal = eci_source_contract(
                checkout, source_checkout=origin
            )
            if contract_refusal is not None:
                if capture is not None:
                    capture["tool_refusal"] = contract_refusal
                print(f"pytest startup refused: {contract_refusal}", file=sys.stderr)
                return 4

        if observe_source is not None and (
            proof := observe_source(base, checkout, kind=source_kind)
        ):
            if capture is not None:
                capture["source_delivery"] = proof
            if reason := proof.get("refusal"):
                if capture is not None:
                    capture["source_refusal"] = reason
                print(f"execution refused: {reason}", file=sys.stderr)
                return 4

        if framework == "pytest":
            try:
                if tree and _pytest_source_path(src_root) is None:
                    raise SelectionError("pytest_target_source_mismatch")
                native_targets, target_bindings = _host_pytest_targets(
                    modules,
                    root,
                    tree,
                    overlaid=source_overlay is not None,
                    checkout=checkout,
                    base=base,
                    delivered_outputs=delivered_outputs,
                )
            except SelectionError as error:
                if capture is not None:
                    capture["source_refusal"] = error.code
                print(f"execution refused: {error.code}", file=sys.stderr)
                return 4

            resolved_report_dir = (
                Path(report_directory).resolve()
                if report_directory is not None
                else None
            )
            if resolved_report_dir is None and (
                checkout != root
                or report_root is not None
                or (_already_materialized and source_checkout is not None)
            ):
                report_anchor = (
                    Path(report_root).resolve()
                    if report_root is not None
                    else (
                        Path(source_checkout).resolve()
                        if _already_materialized and source_checkout is not None
                        else root
                    )
                )
                if directory := environment.get("ECI_PYTEST_REPORT_DIRECTORY"):
                    resolved_report_dir = (report_anchor / directory).resolve()
                elif (
                    managed or (checkout / "tests" / "_eci_pytest_report.py").is_file()
                ):
                    resolved_report_dir = (
                        report_anchor / ".artifacts" / "pytest" / uuid4().hex
                    )

            arguments = ["-q"]
            if full_suite and (checkout / "tests" / "_eci_pytest_scope.py").is_file():
                arguments.append("--full-suite")
            resolved_junit = (
                Path(junit_path).resolve() if junit_path is not None else None
            )
            if resolved_junit is not None:
                resolved_junit.parent.mkdir(parents=True, exist_ok=True)
                if resolved_junit.exists():
                    resolved_junit.unlink()
                arguments.append(f"--junitxml={resolved_junit}")
            pre_existing_report_dir = (
                resolved_report_dir is not None and resolved_report_dir.exists()
            )
            exit_code = run_pytest(
                [*arguments, *native_targets],
                python=executable,
                root=checkout,
                candidate_source=str((checkout / src_root).resolve()),
                environment=environment,
                lock_path=checkout / "uv.lock" if managed else None,
                source_checkout=origin,
                capture=capture,
                source_kind=source_kind,
                targets=modules,
                full_suite=full_suite,
                junit_path=resolved_junit,
                report_directory=resolved_report_dir,
            )
            if capture is not None:
                capture["bound_targets"] = [
                    {
                        "raw": item.intent.raw_target,
                        "argument": item.argument,
                        "is_module": item.is_module,
                        "kind": item.kind,
                        "resolved_path": item.resolved_path,
                        **(
                            {"generated_origin": item.generated_origin}
                            if item.generated_origin is not None
                            else {}
                        ),
                    }
                    for item in target_bindings
                ]
            launch_rec = capture.get("launch") if capture is not None else None
            launch_completed = (
                isinstance(launch_rec, dict) and launch_rec.get("status") == "completed"
            )
            if (
                capture is not None
                and resolved_junit is not None
                and resolved_junit.is_file()
                and launch_completed
            ):
                capture["junit_written"] = str(resolved_junit)
            if (
                capture is not None
                and resolved_report_dir is not None
                and not pre_existing_report_dir
                and launch_completed
                and f"dir={resolved_report_dir}" in capture.get("stdout", "")
                and (resolved_report_dir / "summary.json").is_file()
                and (resolved_report_dir / "metadata.json").is_file()
            ):
                capture["pytest_report_directory"] = str(resolved_report_dir)
        else:
            existing = environment.get("PYTHONPATH")
            source = str((checkout / src_root).resolve())
            environment["PYTHONPATH"] = source + (
                os.pathsep + existing if existing else ""
            )
            command = [executable, "-X", "utf8", "-m", "unittest", *modules, "-v"]
            result = subprocess.run(
                command,
                cwd=checkout,
                env=environment,
                check=False,
                capture_output=capture is not None,
                text=capture is not None,
                encoding="utf-8" if capture is not None else None,
                errors="replace" if capture is not None else None,
            )
            exit_code = result.returncode
            if capture is not None:
                capture.update(
                    stdout=result.stdout or "",
                    stderr=result.stderr or "",
                    argv=command,
                    executable=executable,
                    execution_source=str(checkout.resolve()),
                )

        if capture is not None and source_kind != "worktree":
            capture["execution_source_kind"] = source_kind
    return exit_code


def _print(value):
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _ref_scope_tag(idx: int, ref: dict) -> str:
    scope_seed = json.dumps(
        {
            "index": idx,
            "ref": ref.get("remote_ref") or ref.get("local_ref"),
            "raw_before": ref.get("raw_before"),
            "raw_after": ref.get("raw_after"),
            "before": ref.get("before"),
            "after": ref.get("after"),
            "tree": ref.get("tree"),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(scope_seed).hexdigest()[:12]


def _ref_junit_path(junit_path: Path | None, idx: int, ref: dict) -> Path | None:
    if junit_path is None:
        return None
    tag = _ref_scope_tag(idx, ref)
    resolved = Path(junit_path).resolve()
    if resolved.suffix.lower() == ".xml":
        target = resolved.with_name(f"{resolved.stem}-{idx:02d}-{tag}{resolved.suffix}")
    else:
        target = resolved / f"{idx:02d}-{tag}.xml"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _ref_report_directory(
    report_root: Path, env_report_dir: str | None, idx: int, ref: dict
) -> Path | None:
    if not env_report_dir:
        return None
    raw = Path(env_report_dir)
    base_dir = raw.resolve() if raw.is_absolute() else (report_root / raw).resolve()
    tag = _ref_scope_tag(idx, ref)
    candidate = base_dir / f"ref-{idx:02d}-{tag}"
    if candidate.exists():
        candidate = base_dir / f"ref-{idx:02d}-{tag}-{uuid4().hex[:8]}"
    return candidate


def _resolve_target_ref_config_for_baseline(
    root: Path,
    after: str | None,
    config_path: Path,
) -> Config | None:
    """Load Selection config from the target commit (or explicit external config)."""
    resolved_root = root.resolve()
    resolved_cfg = config_path.resolve()
    if not resolved_cfg.is_relative_to(resolved_root):
        try:
            return load_config(resolved_cfg)
        except SelectionError:
            return None
    if not after or git_source.is_zero_oid(after):
        return None
    head = git_source.resolve_commit(resolved_root, after)
    if not head:
        return None
    rel_posix = resolved_cfg.relative_to(resolved_root).as_posix()
    raw = git_source.run_git_bytes(resolved_root, "show", f"{head}:{rel_posix}")
    if raw.returncode != 0:
        return None
    try:
        return _parse_config_bytes(raw.stdout)
    except SelectionError:
        return None


def _attach_per_ref_new_baselines(
    root: Path,
    refs: Sequence,
    config_path: Path,
    *,
    explicit_baseline: str | None = None,
) -> list[dict]:
    """Attach each newly created Ref's own target-commit baseline before diffing."""
    attached: list[dict] = []
    for item in refs:
        entry = git_source._normalize_push_ref(item, explicit_baseline)
        before, after = entry.get("before"), entry.get("after")
        if (
            not explicit_baseline
            and before
            and git_source.is_zero_oid(before)
            and after
            and not git_source.is_zero_oid(after)
        ):
            target_cfg = _resolve_target_ref_config_for_baseline(
                root, after, config_path
            )
            entry = {
                **entry,
                "new_ref_baseline": resolve_new_ref_baseline(
                    target_cfg,
                    remote_ref=entry.get("remote_ref"),
                    local_ref=entry.get("local_ref"),
                    explicit_baseline=None,
                ),
            }
        attached.append(entry)
    return attached


def _item_actually_executed(item: object) -> bool:
    """Return True only when a check or prerequisite report proves actual execution.

    Pre-execution config/binding failures set ``execution_started=False`` or
    ``execution_kind="not_started"`` while still carrying ``status="failed"``
    or ``"unknown"``; those are refusals/not-started facts, never executed work.
    """
    if not isinstance(item, dict):
        return False
    if "execution_started" in item:
        return bool(item.get("execution_started"))
    if item.get("execution_kind") == "not_started":
        return False
    status = item.get("status")
    if status in {None, "not_executed", "not_applicable", "blocked"}:
        return False
    if status == "unknown":
        if type(item.get("exit_code")) is int:
            return True
        if isinstance(item.get("native_result"), dict):
            nr = item["native_result"]
            return nr.get("status") not in {
                None,
                "not_executed",
                "not_applicable",
            } and (type(nr.get("native_exit_code")) is int or bool(nr.get("evidence")))
        return False
    return True


def _project_ref_test_execution(
    *,
    tests_status: str,
    refusal: str | None = None,
    launch: dict | None = None,
    native_exit: int | None = None,
    junit_written: str | None = None,
    report_dir: str | None = None,
    prerequisites_executed: bool = False,
    checks_executed: bool = False,
) -> tuple[bool | None, bool | None, str, int | None, str | None, str | None]:
    """Project completed / refused / unknown execution facts uniformly across branches."""
    launch_status = launch.get("status") if isinstance(launch, dict) else None
    if refusal or tests_status == "not_executed" or launch_status == "refused":
        t_status = "not_executed"
        t_executed: bool | None = False
        t_exit: int | None = None
        j_path: str | None = None
        r_dir: str | None = None
    elif tests_status == "unknown" or (
        launch_status is not None and launch_status != "completed"
    ):
        t_status = "unknown"
        t_executed = None
        t_exit = None
        j_path = None
        r_dir = None
    else:
        t_status = tests_status
        t_executed = True
        t_exit = native_exit
        j_path = junit_written
        r_dir = report_dir

    if t_executed is True or prerequisites_executed or checks_executed:
        overall_executed: bool | None = True
    elif t_executed is None:
        overall_executed = None
    else:
        overall_executed = False
    return overall_executed, t_executed, t_status, t_exit, j_path, r_dir


def _multi_ref_entry(
    *,
    idx: int,
    ref_name: str,
    ref_action: str,
    ref_before: str | None,
    ref_after: str | None,
    tree: str | None,
    status: str,
    executed: bool | None,
    tests_executed: bool | None,
    tests_status: str,
    tests_exit_code: int | None,
    prerequisites_executed: bool,
    exit_code: int | None,
    junit_path: str | None,
    execution_ref: str | None,
    pytest_report_directory: str | None,
) -> dict:
    return {
        "index": idx,
        "ref": ref_name,
        "ref_action": ref_action,
        "before": ref_before,
        "after": ref_after,
        "tree": tree,
        "status": status,
        "executed": executed,
        "tests_executed": tests_executed,
        "tests_status": tests_status,
        "tests_exit_code": tests_exit_code,
        "prerequisites_executed": prerequisites_executed,
        "exit_code": exit_code,
        "junit_path": junit_path,
        "execution_ref": execution_ref,
        "pytest_report_directory": pytest_report_directory,
    }


def _run_multi_ref_selection(
    root: Path,
    changes: git_source.ChangeSet,
    config_path: Path,
    args,
    *,
    use_native_tach: bool,
    plan_executor=None,
) -> int:
    """Execute each Ref in its own materialized Git Tree; never run aggregate on checkout."""
    if not changes.references:
        print(
            "selection multi_ref_incomplete: no references to execute; refusing a pass",
            file=sys.stderr,
        )
        return 3
    resolved_root = root.resolve()
    resolved_cfg = config_path.resolve()
    config_rel = (
        resolved_cfg.relative_to(resolved_root)
        if resolved_cfg.is_relative_to(resolved_root)
        else None
    )
    profile_rel: Path | None = None
    external_profile_path: Path | None = None
    if args.effective_profile is not None:
        prof_loc = binding.ConfigLocation.resolve(
            args.effective_profile, root=resolved_root
        )
        if prof_loc.policy_scope == "repo_target_tree":
            profile_rel = Path(prof_loc.stored_path)
        else:
            external_profile_path = prof_loc.path
    env_report_dir = os.environ.get("ECI_PYTEST_REPORT_DIRECTORY")
    results: list[dict] = []
    for idx, ref in enumerate(changes.references):
        ref_name = ref.get("remote_ref") or ref.get("local_ref") or f"ref-{idx}"
        ref_action = ref.get("ref_action") or "update"
        ref_before = ref.get("before")
        ref_after = ref.get("after")
        ref_tree = ref.get("tree")
        if ref_action == "delete":
            results.append(
                _multi_ref_entry(
                    idx=idx,
                    ref_name=ref_name,
                    ref_action="delete",
                    ref_before=ref_before,
                    ref_after=ref_after,
                    tree=None,
                    status="ref_deleted",
                    executed=False,
                    tests_executed=False,
                    tests_status="not_executed",
                    tests_exit_code=None,
                    prerequisites_executed=False,
                    exit_code=None,
                    junit_path=None,
                    execution_ref=None,
                    pytest_report_directory=None,
                )
            )
            continue

        ref_cs = git_source.ref_changeset(resolved_root, ref)
        if not ref_cs.complete or not ref_cs.execution_tree:
            reason = ref_cs.error or "ref_unexecutable"
            print(
                f"selection {ref_name} refused: {reason}",
                file=sys.stderr,
            )
            results.append(
                _multi_ref_entry(
                    idx=idx,
                    ref_name=ref_name,
                    ref_action=ref_action,
                    ref_before=ref_before,
                    ref_after=ref_after,
                    tree=ref_tree,
                    status=reason,
                    executed=False,
                    tests_executed=False,
                    tests_status="not_executed",
                    tests_exit_code=None,
                    prerequisites_executed=False,
                    exit_code=4,
                    junit_path=None,
                    execution_ref=None,
                    pytest_report_directory=None,
                )
            )
            continue

        try:
            with git_source.materialized_tree(
                resolved_root, ref_cs.execution_tree, head=ref_cs.head_commit
            ) as (mat_root, mat_env):
                ref_cfg_path = (
                    (mat_root / config_rel) if config_rel is not None else resolved_cfg
                )
                try:
                    ref_cfg = load_config(ref_cfg_path)
                except SelectionError as error:
                    print(
                        f"selection {ref_name} rejected: {error.code}",
                        file=sys.stderr,
                    )
                    results.append(
                        _multi_ref_entry(
                            idx=idx,
                            ref_name=ref_name,
                            ref_action=ref_action,
                            ref_before=ref_before,
                            ref_after=ref_after,
                            tree=ref_cs.execution_tree,
                            status=error.code,
                            executed=False,
                            tests_executed=False,
                            tests_status="not_executed",
                            tests_exit_code=None,
                            prerequisites_executed=False,
                            exit_code=4,
                            junit_path=None,
                            execution_ref=None,
                            pytest_report_directory=None,
                        )
                    )
                    continue

                mat_cs = dc_replace(ref_cs, root=mat_root)
                try:
                    ref_sel = select(
                        mat_cs,
                        ref_cfg,
                        root=mat_root,
                        full=args.full,
                        use_native_tach=use_native_tach,
                        _preview_dependencies=False,
                    )
                    ref_profile_path = (
                        (mat_root / profile_rel)
                        if profile_rel is not None
                        else external_profile_path
                    )
                    ref_plan = plan(
                        ref_sel,
                        config=ref_cfg,
                        config_path=ref_cfg_path,
                        root=mat_root,
                        effective_profile_path=ref_profile_path,
                        use_native_tach=use_native_tach,
                    )
                except ValueError as error:
                    err_code = getattr(error, "code", None)
                    if not (isinstance(err_code, str) and err_code):
                        raise
                    print(
                        f"selection {ref_name} rejected: {err_code}",
                        file=sys.stderr,
                    )
                    results.append(
                        _multi_ref_entry(
                            idx=idx,
                            ref_name=ref_name,
                            ref_action=ref_action,
                            ref_before=ref_before,
                            ref_after=ref_after,
                            tree=ref_cs.execution_tree,
                            status=err_code,
                            executed=False,
                            tests_executed=False,
                            tests_status="not_executed",
                            tests_exit_code=None,
                            prerequisites_executed=False,
                            exit_code=4,
                            junit_path=None,
                            execution_ref=None,
                            pytest_report_directory=None,
                        )
                    )
                    continue
                ref_tests = tuple(ref_plan["selection"]["tests"])
                ref_prereqs = tuple(ref_plan["selection"].get("prerequisites") or ())
                ref_edges = tuple(
                    (ref_plan.get("dependency_contract") or {}).get("edges") or ()
                )
                if ref_sel.status in {"blocked", "unknown"}:
                    print(
                        f"selection {ref_name} {ref_sel.status}: refusing a pass",
                        file=sys.stderr,
                    )
                    results.append(
                        _multi_ref_entry(
                            idx=idx,
                            ref_name=ref_name,
                            ref_action=ref_action,
                            ref_before=ref_before,
                            ref_after=ref_after,
                            tree=ref_cs.execution_tree,
                            status=ref_sel.status,
                            executed=False,
                            tests_executed=False,
                            tests_status="not_executed",
                            tests_exit_code=None,
                            prerequisites_executed=False,
                            exit_code=3,
                            junit_path=None,
                            execution_ref=None,
                            pytest_report_directory=None,
                        )
                    )
                    continue
                use_plan_executor = bool(
                    ref_prereqs or ref_edges or args.effective_profile is not None
                )
                if not ref_tests and not use_plan_executor:
                    if ref_sel.status in {"no_changes", "no_tests"}:
                        results.append(
                            _multi_ref_entry(
                                idx=idx,
                                ref_name=ref_name,
                                ref_action=ref_action,
                                ref_before=ref_before,
                                ref_after=ref_after,
                                tree=ref_cs.execution_tree,
                                status=ref_sel.status,
                                executed=False,
                                tests_executed=False,
                                tests_status="not_executed",
                                tests_exit_code=None,
                                prerequisites_executed=False,
                                exit_code=0,
                                junit_path=None,
                                execution_ref=None,
                                pytest_report_directory=None,
                            )
                        )
                    else:
                        print(
                            f"selection {ref_name} {ref_sel.status}: no tests executed; refusing a pass",
                            file=sys.stderr,
                        )
                        results.append(
                            _multi_ref_entry(
                                idx=idx,
                                ref_name=ref_name,
                                ref_action=ref_action,
                                ref_before=ref_before,
                                ref_after=ref_after,
                                tree=ref_cs.execution_tree,
                                status=ref_sel.status,
                                executed=False,
                                tests_executed=False,
                                tests_status="not_executed",
                                tests_exit_code=None,
                                prerequisites_executed=False,
                                exit_code=3,
                                junit_path=None,
                                execution_ref=None,
                                pytest_report_directory=None,
                            )
                        )
                    continue

                ref_junit = _ref_junit_path(args.junit, idx, ref)
                ref_report_dir = _ref_report_directory(
                    resolved_root, env_report_dir, idx, ref
                )
                if use_plan_executor:
                    if plan_executor is None:
                        print(
                            f"selection {ref_name} refused: active DATA/PASS prerequisites require engineering-ci cli select or execute",
                            file=sys.stderr,
                        )
                        results.append(
                            _multi_ref_entry(
                                idx=idx,
                                ref_name=ref_name,
                                ref_action=ref_action,
                                ref_before=ref_before,
                                ref_after=ref_after,
                                tree=ref_cs.execution_tree,
                                status="prerequisites_require_plan_executor",
                                executed=False,
                                tests_executed=False,
                                tests_status="not_executed",
                                tests_exit_code=None,
                                prerequisites_executed=False,
                                exit_code=4,
                                junit_path=None,
                                execution_ref=None,
                                pytest_report_directory=None,
                            )
                        )
                        continue
                    exec_kwargs = {"root": mat_root, "junit_path": ref_junit}
                    exec_params = inspect.signature(plan_executor).parameters
                    if "source_checkout" in exec_params:
                        exec_kwargs["source_checkout"] = resolved_root
                    if "report_root" in exec_params:
                        exec_kwargs["report_root"] = resolved_root
                    if "pytest_report_directory" in exec_params:
                        exec_kwargs["pytest_report_directory"] = ref_report_dir
                    report = plan_executor(ref_plan, **exec_kwargs)
                    prereqs_list = report.get("prerequisites") or []
                    prerequisites_executed = any(
                        _item_actually_executed(item) for item in prereqs_list
                    )
                    checks_executed = any(
                        _item_actually_executed(item)
                        for item in (report.get("checks") or [])
                    )
                    raw_tests = report.get("tests")
                    tests_block = raw_tests if isinstance(raw_tests, dict) else {}
                    raw_obs = tests_block.get("observation")
                    tests_obs = raw_obs if isinstance(raw_obs, dict) else {}
                    raw_launch = tests_block.get("launch") or tests_obs.get("launch")
                    tests_launch = raw_launch if isinstance(raw_launch, dict) else None
                    tests_refusal = tests_block.get(
                        "source_refusal"
                    ) or tests_block.get("tool_refusal")
                    raw_tests_exit = tests_block.get("exit_code")
                    (
                        executed,
                        tests_executed,
                        tests_status,
                        tests_exit_code,
                        junit_written,
                        report_dir_written,
                    ) = _project_ref_test_execution(
                        tests_status=str(tests_block.get("status") or "not_executed"),
                        refusal=str(tests_refusal) if tests_refusal else None,
                        launch=tests_launch,
                        native_exit=raw_tests_exit
                        if type(raw_tests_exit) is int
                        else None,
                        junit_written=tests_obs.get("junit_written"),
                        report_dir=tests_obs.get("pytest_report_directory"),
                        prerequisites_executed=prerequisites_executed,
                        checks_executed=checks_executed,
                    )
                    rep_exit = report.get("exit_code")
                    if (
                        type(rep_exit) is not int
                        or (report.get("status") != "passed" and rep_exit == 0)
                        or (tests_status == "unknown" and rep_exit == 0)
                    ):
                        rep_exit = 4 if executed is not True else 1
                    raw_exec_id = report.get("execution_identity")
                    exec_id = raw_exec_id if isinstance(raw_exec_id, dict) else {}
                    execution_ref = (
                        exec_id.get("execution_ref") if executed is not False else None
                    )
                    if executed is True:
                        entry_status = str(report.get("status") or ref_sel.status)
                    elif executed is None:
                        entry_status = str(
                            tests_block.get("reason")
                            or (tests_launch.get("reason") if tests_launch else None)
                            or report.get("reason")
                            or "unknown"
                        )
                    else:
                        entry_status = str(report.get("reason") or "not_executed")
                    results.append(
                        _multi_ref_entry(
                            idx=idx,
                            ref_name=ref_name,
                            ref_action=ref_action,
                            ref_before=ref_before,
                            ref_after=ref_after,
                            tree=ref_cs.execution_tree,
                            status=entry_status,
                            executed=executed,
                            tests_executed=tests_executed,
                            tests_status=tests_status,
                            tests_exit_code=tests_exit_code,
                            prerequisites_executed=prerequisites_executed,
                            exit_code=rep_exit,
                            junit_path=junit_written,
                            execution_ref=execution_ref,
                            pytest_report_directory=report_dir_written,
                        )
                    )
                    continue

                if ref_sel.full_tests and ref_sel.escalated:
                    print(
                        f"selection {ref_name} escalated to full tests: {ref_sel.escalation_reason}",
                        file=sys.stderr,
                    )
                ref_capture: dict = {}
                ref_exit = run_tests(
                    ref_tests,
                    root=mat_root,
                    framework=ref_cfg.framework,
                    src_root=ref_cfg.src_root,
                    expected_tree=ref_cs.execution_tree,
                    junit_path=ref_junit,
                    full_suite=ref_sel.full_tests,
                    source_checkout=resolved_root,
                    report_root=resolved_root,
                    report_directory=ref_report_dir,
                    extra_env=mat_env,
                    capture=ref_capture,
                    _already_materialized=True,
                )
                if ref_capture.get("stdout"):
                    sys.stdout.write(ref_capture["stdout"])
                if ref_capture.get("stderr"):
                    sys.stderr.write(ref_capture["stderr"])
                refusal = ref_capture.get("source_refusal") or ref_capture.get(
                    "tool_refusal"
                )
                raw_ref_launch = ref_capture.get("launch")
                launch = raw_ref_launch if isinstance(raw_ref_launch, dict) else None
                native_exit = (
                    launch.get("native_exit_code")
                    if launch is not None
                    and type(launch.get("native_exit_code")) is int
                    else ref_exit
                )
                raw_t_status = "passed" if native_exit == 0 else "failed"
                (
                    executed,
                    tests_executed,
                    tests_status,
                    tests_exit_code,
                    junit_written,
                    report_dir_written,
                ) = _project_ref_test_execution(
                    tests_status=raw_t_status,
                    refusal=str(refusal) if refusal else None,
                    launch=launch,
                    native_exit=native_exit,
                    junit_written=ref_capture.get("junit_written"),
                    report_dir=ref_capture.get("pytest_report_directory"),
                )
                if refusal:
                    entry_status = str(refusal)
                    entry_exit = ref_exit if ref_exit != 0 else 4
                elif tests_executed is None:
                    entry_status = str(
                        (launch.get("reason") if launch else None) or "unknown"
                    )
                    entry_exit = ref_exit if ref_exit != 0 else 4
                elif tests_executed is False:
                    entry_status = str(
                        (launch.get("reason") if launch else None) or "not_executed"
                    )
                    entry_exit = ref_exit if ref_exit != 0 else 4
                else:
                    entry_status = tests_status
                    entry_exit = native_exit
                results.append(
                    _multi_ref_entry(
                        idx=idx,
                        ref_name=ref_name,
                        ref_action=ref_action,
                        ref_before=ref_before,
                        ref_after=ref_after,
                        tree=ref_cs.execution_tree,
                        status=entry_status,
                        executed=executed,
                        tests_executed=tests_executed,
                        tests_status=tests_status,
                        tests_exit_code=tests_exit_code,
                        prerequisites_executed=False,
                        exit_code=entry_exit,
                        junit_path=junit_written,
                        execution_ref=None,
                        pytest_report_directory=report_dir_written,
                    )
                )
        except (git_source.GitSourceError, OSError) as error:
            print(
                f"selection {ref_name} refused: materialization_failed: {error}",
                file=sys.stderr,
            )
            results.append(
                _multi_ref_entry(
                    idx=idx,
                    ref_name=ref_name,
                    ref_action=ref_action,
                    ref_before=ref_before,
                    ref_after=ref_after,
                    tree=ref_cs.execution_tree,
                    status="materialization_failed",
                    executed=False,
                    tests_executed=False,
                    tests_status="not_executed",
                    tests_exit_code=None,
                    prerequisites_executed=False,
                    exit_code=4,
                    junit_path=None,
                    execution_ref=None,
                    pytest_report_directory=None,
                )
            )

    print(
        "multi_ref_summary: "
        + json.dumps(results, sort_keys=True, separators=(",", ":")),
        file=sys.stderr,
    )
    failures = [
        item["exit_code"]
        for item in results
        if type(item.get("exit_code")) is int and item["exit_code"] != 0
    ]
    if failures:
        return failures[0]
    if not any(item.get("executed") for item in results):
        if args.allow_empty and all(
            item.get("status") in {"no_changes", "no_tests"} for item in results
        ):
            print(
                "no applicable tests across refs; explicitly allowed without execution",
                file=sys.stderr,
            )
            return 0
        print(
            "selection multi: no tests executed; refusing a pass",
            file=sys.stderr,
        )
        return 3
    return 0


def main(argv=None, *, plan_executor=None):
    parser = argparse.ArgumentParser(
        prog="engineering-ci select",
        description="Select tests impacted by a Git change set; output a reusable plan.",
    )
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=Path("ci-selection.toml"))
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--mode",
        choices=("worktree", "index", "commit", "push", "pr", "multi"),
        default="worktree",
        help="Git snapshot mode; push uses --before/--after, multi uses --refs",
    )
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument(
        "--index-file",
        type=Path,
        help="Use this Git index for --mode index instead of the default index",
    )
    parser.add_argument(
        "--refs",
        help="Comma-separated before:after pairs for --mode multi",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read Git pre-push 4-tuple lines from stdin for --mode multi",
    )
    parser.add_argument(
        "--new-ref-baseline",
        help="Controlled baseline ref/commit for newly pushed remote refs",
    )
    parser.add_argument(
        "--effective-profile",
        type=Path,
        help="Authoritative EffectiveProfile JSON/TOML for Expected Checks Schema v2",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run the full discovered test suite; it does not run every hygiene check",
    )
    parser.add_argument("--allow-empty", action="store_true")
    parser.add_argument(
        "--validate-tach",
        action="store_true",
        help="Run locked native tach check and bind its result to a --json plan",
    )
    parser.add_argument(
        "--use-native-tach",
        action="store_true",
        help="Observe locked Tach map for impact selection (same as CI Plan composition)",
    )
    parser.add_argument(
        "--junit",
        type=Path,
        help="Write a native JUnit XML for pytest targets in this execution",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--run", action="store_true")
    args = parser.parse_args(argv)
    if args.validate_tach and not args.json:
        parser.error("--validate-tach requires --json")
    root = args.root.resolve()
    config_path = args.config if args.config.is_absolute() else root / args.config
    if args.index_file is not None and args.mode != "index":
        parser.exit(2, "--index-file requires --mode index\n")
    if args.mode == "multi":
        try:
            if args.stdin:
                refs = parse_pre_push_stdin(sys.stdin.read())
                if not refs:
                    raise ValueError
            else:
                refs = [
                    tuple(item.split(":", 1))
                    for item in (args.refs or "").split(",")
                    if item
                ]
                if not refs or any(len(pair) != 2 for pair in refs):
                    raise ValueError
        except (ValueError, SelectionError):
            parser.exit(2, "multi mode requires --refs before:after,... or --stdin\n")
        attached_refs = _attach_per_ref_new_baselines(
            root,
            refs,
            config_path,
            explicit_baseline=args.new_ref_baseline,
        )
        changes = changeset_multi(
            root,
            attached_refs,
            new_ref_baseline=args.new_ref_baseline,
            config=None,
        )
    else:
        push_target_cfg = None
        if (
            args.mode == "push"
            and not args.new_ref_baseline
            and args.before
            and git_source.is_zero_oid(args.before)
            and args.after
            and not git_source.is_zero_oid(args.after)
        ):
            push_target_cfg = _resolve_target_ref_config_for_baseline(
                root, args.after, config_path
            )
        changes = changeset(
            root,
            base=args.base,
            head=args.head,
            mode=args.mode,
            before=args.before,
            after=args.after,
            index_file=args.index_file,
            new_ref_baseline=args.new_ref_baseline,
            config=push_target_cfg,
        )
    if getattr(changes, "source_refusal", None):
        parser.exit(4, f"source rejected: {changes.source_refusal}\n")
    use_native_tach = bool(args.use_native_tach or args.validate_tach)
    if args.run and args.mode == "multi":
        return _run_multi_ref_selection(
            root,
            changes,
            config_path,
            args,
            use_native_tach=use_native_tach,
            plan_executor=plan_executor,
        )
    try:
        config = load_config(config_path)
    except SelectionError as error:
        parser.exit(1, f"selection rejected: {error.code}\n")
    will_build_plan = bool(
        args.json
        or (
            args.run
            and (
                config.dependency_edges
                or config.prerequisite_actions
                or args.effective_profile is not None
            )
        )
    )
    selection = select(
        changes,
        config,
        root=root,
        full=args.full,
        use_native_tach=use_native_tach,
        _preview_dependencies=not will_build_plan,
    )
    if args.json:
        try:
            payload = plan(
                selection,
                config=config,
                config_path=config_path,
                root=root,
                tach_validation=_tach_check(root, config, selection.changeset)
                if args.validate_tach
                else None,
                effective_profile_path=args.effective_profile,
                use_native_tach=use_native_tach,
            )
        except expected_checks.ExpectedError as error:
            parser.exit(1, f"effective profile rejected: {error.code}\n")
        _print(payload)
        return 0
    if args.list:
        print(" ".join(selection.tests))
        return 0
    if args.run:
        if (
            config.dependency_edges
            or config.prerequisite_actions
            or args.effective_profile is not None
        ):
            try:
                single_plan = plan(
                    selection,
                    config=config,
                    config_path=config_path,
                    root=root,
                    effective_profile_path=args.effective_profile,
                    use_native_tach=use_native_tach,
                )
            except expected_checks.ExpectedError as error:
                parser.exit(1, f"effective profile rejected: {error.code}\n")
            has_active_plan_work = bool(
                single_plan["selection"].get("prerequisites")
                or (single_plan.get("dependency_contract") or {}).get("edges")
                or args.effective_profile is not None
            )
            if has_active_plan_work:
                if plan_executor is None:
                    print(
                        "selection refused: active DATA/PASS prerequisites or --effective-profile require engineering-ci cli select or execute",
                        file=sys.stderr,
                    )
                    return 4
                exec_kwargs = {"root": root, "junit_path": args.junit}
                exec_params = inspect.signature(plan_executor).parameters
                if "source_checkout" in exec_params:
                    exec_kwargs["source_checkout"] = root
                if "report_root" in exec_params:
                    exec_kwargs["report_root"] = root
                report = plan_executor(single_plan, **exec_kwargs)
                rep_exit = report.get("exit_code")
                if type(rep_exit) is not int or (
                    report.get("status") != "passed" and rep_exit == 0
                ):
                    return 1
                return rep_exit
        if not selection.tests:
            if selection.status in {"no_changes", "no_tests"} and args.allow_empty:
                print(
                    "no applicable tests; explicitly allowed without execution",
                    file=sys.stderr,
                )
                return 0
            print(
                f"selection {selection.status}: no tests executed; refusing a pass",
                file=sys.stderr,
            )
            return 3
        if selection.full_tests and selection.escalated:
            print(
                f"selection escalated to full tests: {selection.escalation_reason}",
                file=sys.stderr,
            )
        return run_tests(
            selection.tests,
            root=root,
            framework=config.framework,
            src_root=config.src_root,
            expected_tree=selection.changeset.execution_tree,
            index_tree=selection.changeset.index_tree,
            index_file=selection.changeset.index_file,
            junit_path=args.junit,
            full_suite=selection.full_tests,
        )
    print(f"status: {selection.status}")
    print(f"tests: {' '.join(selection.tests) or '(none)'}")
    print(f"full_tests: {'yes (tests only)' if selection.full_tests else 'no'}")
    if selection.escalated:
        print(f"escalation: {selection.escalation_reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
