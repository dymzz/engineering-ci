"""Independent strong Plan and Expected verification without importing ``selection``.

This module physically cuts the K01 cycle (``selection <-> expected_checks <->
plan_contract``) by implementing ``validate_plan``, ``validate_projection``,
``verify_per_ref_source_handoff`` and ``verify_plan_projection`` strictly over
lower-level Source, Configuration, Dependency DAG and pure Planning modules.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

from .. import check_contract, git_source, hygiene, source_inventory, sources
from ..configuration import binding
from ..configuration import selection as selection_config_mod
from ..dependency import contract as dependency_contract
from . import projection as planning_projection
from . import scope as planning_scope
from . import view as planning_view

PLAN_KIND = "engineering-ci-selection-plan"
PLAN_VERSION = 2
CHECK_SCOPE_STATUSES = planning_view.CHECK_SCOPE_STATUSES
GIT_SNAPSHOTS = frozenset({"worktree", "index", "commit", "push", "pr_merge", "multi"})
WORKFLOW_SCRIPT_CHECK_NAMES = planning_scope.WORKFLOW_SCRIPT_CHECK_NAMES

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_SHA256_REF_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CHECK_ID_RE = re.compile(r"eci/[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)+")


class PlanVerificationError(ValueError):
    """Raised when independent Plan or Expected projection verification fails."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canon_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(s, str) and bool(s) for s in value
    )


def _string_list_mapping(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(k, str)
        and isinstance(v, list)
        and all(isinstance(item, str) for item in v)
        for k, v in value.items()
    )


def _plan_uses_native_tach(
    plan: Any,
    sel_per_ref: Any = None,
) -> bool:
    if isinstance(plan, Mapping):
        inputs = plan.get("inputs")
        if isinstance(inputs, Mapping):
            tach_in = inputs.get("tach")
            if isinstance(tach_in, Mapping) and tach_in.get("graph_status") in {
                "native_tach",
                "native_tach_failed",
            }:
                return True
    if isinstance(sel_per_ref, list):
        for entry in sel_per_ref:
            if not isinstance(entry, Mapping):
                continue
            snap = entry.get("source_snapshot_ref")
            if isinstance(snap, Mapping) and snap.get("tach_graph_status") in {
                "native_tach",
                "native_tach_failed",
            }:
                return True
    return False


def _per_ref_full_flags(sel_per_ref: Any) -> list[bool] | None:
    if not isinstance(sel_per_ref, list):
        return None
    return [
        bool(entry.get("full_tests", False)) if isinstance(entry, Mapping) else False
        for entry in sel_per_ref
    ]


def _validate_tach_input(
    tach: Any,
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    if not isinstance(tach, dict):
        raise error_type("inputs_invalid")
    if "path" in tach and not isinstance(tach["path"], str):
        raise error_type("inputs_invalid")
    if tach.get("sha256") is not None and not _SHA256_HEX_RE.fullmatch(
        str(tach["sha256"])
    ):
        raise error_type("inputs_invalid")
    graph_status = tach.get("graph_status")
    if graph_status is not None and graph_status not in {
        "declared_toml",
        "native_tach",
        "unavailable",
        "native_tach_failed",
    }:
        raise error_type("inputs_invalid")
    if graph_status == "native_tach":
        modules = tach.get("modules")
        reverse = tach.get("reverse")
        file_reverse = tach.get("file_reverse")
        tool_version = tach.get("tool_version")
        native_exit_code = tach.get("native_exit_code")
        if (
            not isinstance(modules, list)
            or any(not isinstance(m, str) for m in modules)
            or not _string_list_mapping(reverse)
            or not _string_list_mapping(file_reverse)
            or not isinstance(tool_version, str)
            or not tool_version.strip()
            or type(native_exit_code) is not int
            or native_exit_code != 0
        ):
            raise error_type("inputs_invalid")
        assert isinstance(reverse, dict)
        assert isinstance(file_reverse, dict)
        raw_roots = tach.get("source_roots") or ()
        raw_exclude = tach.get("exclude") or ()
        if not isinstance(raw_roots, (list, tuple)) or any(
            not isinstance(item, str) for item in raw_roots
        ):
            raise error_type("inputs_invalid")
        if not isinstance(raw_exclude, (list, tuple)) or any(
            not isinstance(item, str) for item in raw_exclude
        ):
            raise error_type("inputs_invalid")
        expected_mod_digest = planning_scope.tach_graph_digest(modules, reverse)
        expected_file_digest = planning_scope.tach_file_graph_digest(file_reverse)
        expected_eff_digest = planning_scope.effective_tach_graph_digest(
            status="native_tach",
            modules=modules,
            reverse=reverse,
            file_reverse=file_reverse,
            source_roots=raw_roots,
            exclude=raw_exclude,
            tach_sha256=tach.get("sha256"),
            tool_version=tool_version,
        )
        if (
            tach.get("module_graph_digest") is not None
            and tach.get("module_graph_digest") != expected_mod_digest
        ):
            raise error_type("inputs_invalid")
        if tach.get("file_graph_digest") != expected_file_digest:
            raise error_type("inputs_invalid")
        if tach.get("graph_digest") != expected_eff_digest:
            raise error_type("inputs_invalid")
    elif (
        graph_status == "declared_toml"
        and tach.get("graph_digest") is not None
        and isinstance(tach.get("modules"), list)
        and isinstance(tach.get("reverse"), dict)
    ):
        modules = tach["modules"]
        reverse = tach["reverse"]
        if any(not isinstance(m, str) for m in modules) or not _string_list_mapping(
            reverse
        ):
            raise error_type("inputs_invalid")
        if tach.get("graph_digest") != planning_scope.tach_graph_digest(
            modules, reverse
        ):
            raise error_type("inputs_invalid")


def _selection_for_validation(
    plan: Any,
    *,
    root: Path | str | None = None,
    error_type: type[ValueError] = PlanVerificationError,
):
    if not isinstance(plan, Mapping):
        return None, None, None
    inputs = plan.get("inputs") or {}
    cfg_input = inputs.get("config") if isinstance(inputs, Mapping) else None
    sel_cfg = None
    if isinstance(cfg_input, dict) and isinstance(cfg_input.get("normalized"), dict):
        repo_root = (
            (plan.get("git") or {}).get("repo_root")
            if isinstance(plan.get("git"), Mapping)
            else None
        )
        try:
            sel_cfg = selection_config_mod.verify_config_identity_matches_file(
                cfg_input, root=root or repo_root
            )
        except selection_config_mod.SelectionError as error:
            raise error_type(error.code) from None
    elif root is not None and (plan.get("git") or {}).get("snapshot") == "multi":
        bound = _replay_bound_config(
            cfg_input,
            selection_config_mod.bind_config,
            root,
            root,
            error_type=error_type,
        )
        if bound is not None:
            sel_cfg = bound.model
            validate_consumer_config(plan["selection"], sel_cfg, error_type=error_type)
    tach_input = inputs.get("tach") if isinstance(inputs, Mapping) else None
    tach_graph = None
    all_tests = None
    if isinstance(tach_input, Mapping):
        if isinstance(tach_input.get("modules"), list) and isinstance(
            tach_input.get("reverse"), dict
        ):
            tach_graph = (
                tuple(tach_input["modules"]),
                {str(k): list(v) for k, v in tach_input["reverse"].items()},
            )
        if isinstance(tach_input.get("all_tests"), list):
            all_tests = tuple(tach_input["all_tests"])
    return sel_cfg, tach_graph, all_tests


def _hygiene_config_for_validation(
    plan: Any,
    *,
    sel_cfg: Any = None,
    error_type: type[ValueError] = PlanVerificationError,
):
    if not isinstance(plan, Mapping):
        return None
    inputs = plan.get("inputs") or {}
    hygiene_input = inputs.get("hygiene") if isinstance(inputs, Mapping) else None
    if isinstance(hygiene_input, dict) and isinstance(
        hygiene_input.get("normalized"), dict
    ):
        try:
            return hygiene.config_from_identity(hygiene_input)
        except hygiene.HygieneError as error:
            raise error_type(error.code) from None
    if sel_cfg is not None:
        return selection_config_mod.fallback_hygiene_config(sel_cfg)
    return None


def _sources_for_validation(
    plan: Any, *, error_type: type[ValueError] = PlanVerificationError
):
    if not isinstance(plan, Mapping):
        return None, None
    inputs = plan.get("inputs") or {}
    src_input = inputs.get("sources") if isinstance(inputs, Mapping) else None
    if isinstance(src_input, dict) and isinstance(src_input.get("normalized"), dict):
        try:
            return sources.config_from_identity(src_input), src_input
        except sources.SourcesError as error:
            raise error_type(error.code) from None
    return None, src_input if isinstance(src_input, dict) else None


def _resolve_per_ref_odb_root(
    plan: Any, explicit_root: Path | str | None = None
) -> Path | None:
    """Return a verified Git ODB root with target tree objects, or None in non-ODB mode."""
    if explicit_root is not None:
        candidate = Path(explicit_root)
    elif isinstance(plan, Mapping) and isinstance(plan.get("git"), Mapping):
        repo_root_str = plan["git"].get("repo_root", "")
        if not isinstance(repo_root_str, str) or not repo_root_str:
            return None
        candidate = Path(repo_root_str)
    else:
        return None
    if git_source.resolve_git_dir(candidate) is None:
        return None
    resolved_root = candidate.resolve()
    refs = (
        (plan.get("git") or {}).get("references") or ()
        if isinstance(plan, Mapping) and isinstance(plan.get("git"), Mapping)
        else ()
    )
    for ref in refs:
        if not isinstance(ref, Mapping) or ref.get("ref_action") == "delete":
            continue
        tree = ref.get("tree")
        if (
            not isinstance(tree, str)
            or not tree
            or git_source.run_git_text(
                resolved_root, "cat-file", "-e", f"{tree}^{{tree}}"
            ).returncode
            != 0
        ):
            return None
    return resolved_root


def _lookup_materialized_source(
    materialized_sources: Any, plan_ref: Mapping[str, Any], idx: int
) -> Any:
    if not isinstance(materialized_sources, Mapping):
        return None
    for key in (
        plan_ref.get("tree"),
        plan_ref.get("remote_ref"),
        plan_ref.get("local_ref"),
        plan_ref.get("source_ref"),
        idx,
    ):
        if key is not None and key in materialized_sources:
            return materialized_sources[key]
    return None


class _RefComparisonObservation(NamedTuple):
    observed: git_source.ChangeSet
    effective_refs: tuple[dict[str, Any], ...]
    all_verified: bool


def _observe_ref_comparison(
    plan: Mapping[str, Any], root: Path | str, *, error_type: type[ValueError]
) -> _RefComparisonObservation:
    """Independently compare declared occurrences per Ref without dropping partial facts."""
    git = plan["git"]
    declared_refs = git["references"]
    sel_block = plan.get("selection")
    sel_per_ref = sel_block.get("per_ref") if isinstance(sel_block, Mapping) else None
    observed = git_source.changeset_multi(
        root,
        [
            {
                "before": ref.get("raw_before") or ref.get("before"),
                "after": ref.get("raw_after")
                or (
                    "0" * 40 if ref.get("ref_action") == "delete" else ref.get("after")
                ),
                "local_ref": ref.get("local_ref"),
                "remote_ref": ref.get("remote_ref"),
                "new_ref_baseline": ref.get("before")
                if ref.get("ref_action") == "create"
                else None,
            }
            for ref in declared_refs
        ],
        error_type=error_type,
    )
    all_verified = bool(observed.complete)
    effective_refs: list[dict[str, Any]] = []
    for idx, (declared, actual) in enumerate(
        zip(declared_refs, observed.references, strict=True)
    ):
        if not actual["complete"]:
            all_verified = False
            if (
                actual.get("after") is not None
                and declared.get("after") is not None
                and actual["after"] != declared.get("after")
            ) or (
                actual.get("tree") is not None
                and declared.get("tree") is not None
                and actual["tree"] != declared.get("tree")
            ):
                raise error_type("expected_per_ref_comparison_mismatch")
            effective_refs.append(declared)
            continue

        # Actual comparison succeeded for this Ref: always verify observed facts
        # regardless of whether declared omitted deleted_paths or claimed incomplete.
        if any(
            actual[key] != declared.get(key)
            for key in ("after", "tree", "ref_action", "object_type")
        ):
            raise error_type("expected_per_ref_comparison_mismatch")
        if declared.get("complete"):
            if (
                any(
                    actual[key] != declared.get(key)
                    for key in ("baseline_status", "error")
                )
                or actual["force_push"] != bool(declared.get("force_push"))
                or (
                    actual["before"] != declared.get("before")
                    and (
                        actual["ref_action"] != "delete" or actual["before"] is not None
                    )
                )
                or any(
                    set(actual[key]) != set(declared.get(key) or ())
                    for key in ("paths", "non_check_obligations")
                )
            ):
                raise error_type("expected_per_ref_comparison_mismatch")
            if "deleted_paths" in declared or declared.get("deleted_paths"):
                if set(actual["deleted_paths"]) != set(
                    declared.get("deleted_paths") or ()
                ):
                    raise error_type("expected_per_ref_comparison_mismatch")
            else:
                all_verified = False
            effective_refs.append(actual)
        else:
            all_verified = False
            sel_entry = (
                sel_per_ref[idx]
                if isinstance(sel_per_ref, list)
                and idx < len(sel_per_ref)
                and isinstance(sel_per_ref[idx], Mapping)
                else {}
            )
            ref_escalated = (
                bool(sel_entry.get("escalated") or sel_entry.get("full_tests"))
                or sel_entry.get("status") == "blocked"
                or actual["ref_action"] == "delete"
            )
            declared_paths = declared.get("paths") or ()
            if not ref_escalated or (
                declared_paths and set(actual["paths"]) != set(declared_paths)
            ):
                raise error_type("expected_per_ref_comparison_mismatch")
            effective_refs.append(declared)

    declared_top = planning_view.read_changeset(plan, root, error_type=error_type)
    if all_verified:
        if (
            not declared_top.complete
            or not declared_top.deleted_paths_resolved
            or set(declared_top.paths) != set(observed.paths)
            or set(declared_top.deleted_paths) != set(observed.deleted_paths)
            or set(declared_top.non_check_obligations)
            != set(observed.non_check_obligations)
        ):
            raise error_type("expected_multi_comparison_mismatch")
    else:
        for declared, actual in zip(declared_refs, observed.references, strict=True):
            if not (actual["complete"] and declared.get("complete")):
                continue
            if (
                not set(actual["paths"]).issubset(set(declared_top.paths))
                or not set(actual["non_check_obligations"]).issubset(
                    set(declared_top.non_check_obligations)
                )
                or (
                    declared_top.deleted_paths_resolved
                    and not set(actual["deleted_paths"]).issubset(
                        set(declared_top.deleted_paths)
                    )
                )
            ):
                raise error_type("expected_multi_comparison_mismatch")
    return _RefComparisonObservation(
        observed=observed,
        effective_refs=tuple(effective_refs),
        all_verified=all_verified,
    )


def _summarize_per_ref_config_binding(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[list[str], str]:
    """Return per-Ref config binding states (actual/unknown/mismatch/ref_deleted) and aggregate axis."""
    per_ref_states: list[str] = []
    for entry in entries:
        binding_block = (
            entry.get("config_source_binding") if isinstance(entry, Mapping) else None
        )
        raw_status = (
            binding_block.get("status") if isinstance(binding_block, Mapping) else None
        )
        if raw_status in {"verified", "event_shared"}:
            per_ref_states.append("actual")
        elif raw_status == "mismatch":
            per_ref_states.append("mismatch")
        elif raw_status == "not_applicable":
            per_ref_states.append("ref_deleted")
        else:
            per_ref_states.append("unknown")
    if not per_ref_states or all(state == "ref_deleted" for state in per_ref_states):
        return per_ref_states, "ref_deleted"
    if any(state == "mismatch" for state in per_ref_states):
        return per_ref_states, "mismatch"
    if any(state == "unknown" for state in per_ref_states):
        return per_ref_states, "unverifiable"
    return per_ref_states, "verified"


def _verify_multi_aggregate_tach_input(
    tach: Any,
    cfg: Any,
    root: Path | str,
    selections: Sequence[planning_scope.Selection],
    *,
    has_non_delete: bool,
    error_type: type[ValueError],
    handoff_sink: dict[str, Any] | None = None,
) -> None:
    """Verify multi-ref top-level inputs.tach against observed per-Ref or checkout graphs."""
    if not has_non_delete or not isinstance(tach, Mapping):
        return
    graph_status = tach.get("graph_status")
    if graph_status not in {"declared_toml", "native_tach"}:
        return
    observed_graphs: list[planning_scope.ImpactGraphObservation] = [
        sel.impact_graph
        for sel in selections
        if sel.impact_graph is not None
        and sel.impact_graph.status in {"declared_toml", "native_tach"}
    ]
    declared_digest = tach.get("graph_digest")
    declared_file_digest = tach.get("file_graph_digest")

    def _matches(graphs: Sequence[planning_scope.ImpactGraphObservation]) -> bool:
        for obs in graphs:
            if declared_digest is not None:
                if obs.graph_digest != declared_digest:
                    continue
                if (
                    declared_file_digest is not None
                    and obs.file_graph_digest != declared_file_digest
                ):
                    continue
                return True
            if (
                isinstance(tach.get("modules"), list)
                and isinstance(tach.get("reverse"), Mapping)
                and tuple(tach["modules"]) == obs.modules
                and {str(k): list(v) for k, v in tach["reverse"].items()}
                == {k: list(v) for k, v in obs.reverse.items()}
            ):
                return True
        return False

    if _matches(observed_graphs):
        _record_verification(handoff_sink, "tach_graph_verification", "verified", None)
        return
    if not observed_graphs or graph_status == "declared_toml":
        checkout_graph = planning_scope.observe_tach_impact_graph(
            root,
            cfg.tach,
            src_root=cfg.src_root,
            tree=None,
            tests_dir=cfg.tests_dir,
            use_native_cli=False,
        )
        if checkout_graph.status in {"declared_toml", "native_tach"}:
            observed_graphs.append(checkout_graph)
            if _matches([checkout_graph]):
                _record_verification(
                    handoff_sink, "tach_graph_verification", "verified", None
                )
                return
    if not observed_graphs:
        _record_verification(
            handoff_sink, "tach_graph_verification", "unverifiable", "graph_unavailable"
        )
        return
    raise error_type("tach_graph_digest_mismatch")


def _observe_per_ref_effective_profile(
    inputs_block: Mapping[str, Any],
    plan_ref: Mapping[str, Any],
    *,
    odb_root: Path | None,
    mat_dir: Path | str | None,
    fallback_root: Path | str | None,
    error_type: type[ValueError],
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    """Observe a repo-local EffectiveProfile for one Ref from ODB or materialized dir."""
    prof_input = inputs_block.get("effective_profile")
    if not isinstance(prof_input, Mapping):
        return False, None, None
    if prof_input.get("policy_scope") == "event_external":
        return False, None, None
    lookup_root = odb_root or mat_dir or fallback_root
    prof_rel = planning_scope.effective_profile_rel_path(prof_input, lookup_root)
    if prof_rel is None:
        return False, None, None
    if plan_ref.get("ref_action") == "delete":
        disk_root = odb_root or fallback_root
        if disk_root is None:
            return False, None, None
        obs_prof, obs_binding = planning_scope.observe_effective_profile_for_delete_ref(
            disk_root, prof_rel, plan_ref, error_type=error_type
        )
        return True, obs_prof, obs_binding
    ref_tree = plan_ref.get("tree")
    if odb_root is not None and isinstance(ref_tree, str) and ref_tree:
        obs_prof, obs_binding = planning_scope.observe_effective_profile_for_tree(
            odb_root, ref_tree, prof_rel, ref=plan_ref, error_type=error_type
        )
        return True, obs_prof, obs_binding
    if odb_root is None and mat_dir is not None:
        obs_prof, obs_binding = planning_scope.observe_effective_profile_in_dir(
            mat_dir, prof_rel, ref=plan_ref, error_type=error_type
        )
        return True, obs_prof, obs_binding
    return False, None, None


def _verify_per_ref_effective_profile_binding(
    proj_ref: Mapping[str, Any],
    *,
    plan_ref: Mapping[str, Any] | None = None,
    observed_profile: Mapping[str, Any] | None,
    observed_binding: Mapping[str, Any],
    fallback_profile: Mapping[str, Any] | None,
    error_type: type[ValueError],
) -> bool:
    """Verify per-Ref EffectiveProfile binding; return True if a deleted-Ref disk profile is unavailable."""
    declared_binding = proj_ref.get("profile_binding")
    if (
        isinstance(declared_binding, Mapping)
        and declared_binding.get("status") == "ref_deleted"
    ):
        raise error_type("effective_profile_input_mismatch")
    if observed_profile is not None:
        declared_sha = proj_ref.get("profile_sha256") or (
            fallback_profile.get("profile_sha256")
            if isinstance(fallback_profile, Mapping)
            else None
        )
        if declared_sha != observed_profile.get("profile_sha256"):
            raise error_type("effective_profile_input_mismatch")
        if declared_binding is not None and declared_binding != observed_binding:
            raise error_type("effective_profile_input_mismatch")
        if (
            observed_binding.get("binding_source") == "ref_deleted_disk"
            and declared_binding is None
        ):
            raise error_type("effective_profile_input_mismatch")
        if proj_ref.get("profile_ref") is not None and proj_ref.get(
            "profile_ref"
        ) != observed_profile.get("profile_ref"):
            raise error_type("effective_profile_input_mismatch")
        if proj_ref.get("profile_revision") is not None and proj_ref.get(
            "profile_revision"
        ) != observed_profile.get("profile_revision"):
            raise error_type("effective_profile_input_mismatch")
        return False
    if (
        observed_binding.get("binding_source") == "ref_deleted_disk"
        and observed_binding.get("status") == "missing"
        and isinstance(declared_binding, Mapping)
        and declared_binding.get("binding_source") == "ref_deleted_disk"
        and declared_binding.get("path") == observed_binding.get("path")
        and declared_binding.get("status") in {"verified", "invalid"}
    ):
        if (
            declared_binding.get("status") == "verified"
            and isinstance(plan_ref, Mapping)
            and isinstance(fallback_profile, Mapping)
            and (
                proj_ref.get("profile_sha256") is None
                or proj_ref.get("profile_sha256")
                == fallback_profile.get("profile_sha256")
            )
        ):
            try:
                planning_scope.match_per_ref_profile_event(
                    fallback_profile, plan_ref, error_type=error_type
                )
            except ValueError:
                raise error_type("effective_profile_input_mismatch") from None
        return True
    if (
        not isinstance(declared_binding, Mapping)
        or declared_binding != observed_binding
        or proj_ref.get("status") != "unknown"
    ):
        raise error_type("effective_profile_input_mismatch")
    return False


def _replay_odb_ref_selections(
    plan,
    root,
    cfg,
    *,
    hygiene_config,
    sources_config,
    sources_identity,
    authority_axis,
    tach_executable,
    tach_runner,
    error_type,
    handoff_sink=None,
):
    obs = _observe_ref_comparison(plan, root, error_type=error_type)
    refs = list(obs.effective_refs)
    chosen = plan.get("selection") or {}
    inputs = plan.get("inputs") or {}
    profile_input = inputs.get("effective_profile")
    recorded = chosen.get("per_ref")
    config_path = (inputs.get("config") or {}).get("path")

    if obs.all_verified:
        effective_comparison = obs.observed
    else:
        declared_top = planning_view.read_changeset(plan, root, error_type=error_type)
        effective_comparison = replace(
            declared_top,
            paths=tuple(
                sorted({path for ref in refs for path in (ref.get("paths") or ())})
            ),
            deleted_paths=tuple(
                sorted(
                    {path for ref in refs for path in (ref.get("deleted_paths") or ())}
                )
            ),
            non_check_obligations=tuple(
                sorted(
                    {
                        ob
                        for ref in refs
                        for ob in (ref.get("non_check_obligations") or ())
                    }
                )
            ),
            references=tuple(refs),
        )

    expected_block = plan.get("expected_checks")
    delete_profile_unavailable = False
    representative_profile_unavailable = False
    if (
        isinstance(expected_block, Mapping)
        and expected_block.get("schema_version") == planning_view.EXPECTED_V2
        and isinstance(expected_block.get("per_ref"), list)
        and len(expected_block["per_ref"]) == len(refs)
    ):
        fallback_prof = (
            expected_block.get("effective_profile")
            if isinstance(expected_block.get("effective_profile"), Mapping)
            else None
        )
        for plan_ref, proj_ref in zip(refs, expected_block["per_ref"], strict=True):
            if not isinstance(plan_ref, Mapping) or not isinstance(proj_ref, Mapping):
                continue
            repo_scoped, obs_prof, obs_binding = _observe_per_ref_effective_profile(
                inputs,
                plan_ref,
                odb_root=Path(root),
                mat_dir=None,
                fallback_root=root,
                error_type=error_type,
            )
            if (
                repo_scoped
                and obs_binding is not None
                and _verify_per_ref_effective_profile_binding(
                    proj_ref,
                    plan_ref=plan_ref,
                    observed_profile=obs_prof,
                    observed_binding=obs_binding,
                    fallback_profile=fallback_prof,
                    error_type=error_type,
                )
            ):
                delete_profile_unavailable = True
                declared_binding = proj_ref.get("profile_binding")
                if (
                    isinstance(profile_input, Mapping)
                    and isinstance(declared_binding, Mapping)
                    and declared_binding.get("status") == "verified"
                    and isinstance(declared_binding.get("sha256"), str)
                    and declared_binding.get("sha256") == profile_input.get("sha256")
                    and proj_ref.get("profile_sha256")
                    == profile_input.get("profile_sha256")
                ):
                    representative_profile_unavailable = True

    profile_changed = _replay_profile_changed(
        profile_input,
        root,
        effective_comparison,
        error_type=error_type,
        unavailable_deleted_profile=representative_profile_unavailable,
    )
    # A missing representative does not erase the Profile path from the comparison
    # for Refs that still have their target trees.
    prof_rel = (
        planning_scope.effective_profile_rel_path(profile_input, root)
        if profile_changed is not None or representative_profile_unavailable
        else None
    )
    per_ref_profile_changed = [
        bool(
            prof_rel is not None
            and isinstance(ref, Mapping)
            and ref.get("ref_action") != "delete"
            and prof_rel in set(ref.get("paths") or ())
        )
        for ref in refs
    ]

    selections: list[planning_scope.Selection] = []
    entries, scopes = planning_scope.per_ref_selections_and_scopes(
        refs,
        cfg,
        root,
        full=bool(chosen.get("full_tests")),
        hygiene_config=hygiene_config,
        sources_config=sources_config,
        sources_identity=sources_identity,
        config_path=config_path,
        hygiene_config_path=(inputs.get("hygiene") or {}).get("path"),
        sources_config_path=(inputs.get("sources") or {}).get("path"),
        content_version=source_inventory.content_version(plan["git"]),
        use_native_tach=_plan_uses_native_tach(plan, recorded),
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        per_ref_full=_per_ref_full_flags(recorded),
        per_ref_profile_changed=per_ref_profile_changed,
        collect_selections=selections,
    )
    if recorded is not None and entries != recorded:
        raise error_type("expected_per_ref_selection_mismatch")

    if delete_profile_unavailable:
        profile_changed = None

    has_non_delete = any(
        isinstance(ref, Mapping) and ref.get("ref_action") != "delete" for ref in refs
    )
    _verify_multi_aggregate_tach_input(
        inputs.get("tach"),
        cfg,
        root,
        selections,
        has_non_delete=has_non_delete,
        error_type=error_type,
        handoff_sink=handoff_sink,
    )

    if profile_changed is not None:
        if obs.all_verified or (
            isinstance(plan.get("dependency_contract"), Mapping)
            and isinstance(inputs.get("config"), Mapping)
        ):
            aggregate = planning_scope.aggregate_selection_from_per_ref(
                effective_comparison, cfg, entries, per_ref_selections=selections
            )
            decision = planning_scope.evaluate_scope(
                effective_comparison,
                cfg,
                root,
                explicit_selection=aggregate,
                hygiene_config=hygiene_config,
                sources_config=sources_config,
                sources_identity=sources_identity,
                config_path=config_path,
                effective_profile_changed=profile_changed,
            )
            _verify_decision_projection(plan, cfg, decision, error_type=error_type)
    elif isinstance(plan.get("dependency_contract"), Mapping) and isinstance(
        inputs.get("config"), Mapping
    ):
        _verify_declared_obligations(
            plan,
            chosen,
            effective_comparison,
            cfg,
            Path(root),
            verify_check_scope=False,
            error_type=error_type,
        )

    if not obs.all_verified:
        reason: str | None = "per_ref_comparison_unverifiable"
        projection_replay = (
            "declared_changes" if profile_changed is not None else "unverifiable"
        )
    elif profile_changed is None:
        reason = "effective_profile_unavailable"
        projection_replay = "unverifiable"
    else:
        reason = None
        projection_replay = "verified"

    source_axis = "verified" if has_non_delete else "ref_deleted"
    per_ref_cfg_states, cfg_axis = _summarize_per_ref_config_binding(entries)
    return (
        entries,
        scopes,
        {
            "status": "unknown" if reason else "verified",
            "reason": reason,
            "origin": "git_odb",
            "internal_snapshot_status": "consistent",
            "verified_refs": list(range(len(refs))),
            "missing_refs": [],
            "per_ref_config_binding": per_ref_cfg_states,
            "axes": {
                "tree_membership": source_axis,
                "content_binding": source_axis,
                "config_binding": cfg_axis,
                "inventory_status": source_axis,
                "git_comparison": "verified" if obs.all_verified else "unverifiable",
                "projection_replay": projection_replay,
                "authority_status": authority_axis,
            },
        },
    )


def _non_odb_handoff_result(
    *,
    non_delete_count: int,
    verified_refs: list[int],
    authority_axis: Any,
    has_selection_config: bool,
    sel_entries: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    per_ref_cfg_states, cfg_axis = (
        _summarize_per_ref_config_binding(sel_entries)
        if sel_entries
        else ([], "ref_deleted" if non_delete_count == 0 else "verified")
    )
    if non_delete_count == 0:
        result: dict[str, Any] = {
            "status": "verified" if has_selection_config else "unknown",
            "origin": "ref_deleted_only",
            "internal_snapshot_status": "consistent",
            "verified_refs": verified_refs,
            "missing_refs": [],
            "per_ref_config_binding": per_ref_cfg_states,
            "axes": {
                "tree_membership": "ref_deleted",
                "content_binding": "ref_deleted",
                "config_binding": "ref_deleted",
                "inventory_status": "ref_deleted",
                "git_comparison": "unverifiable",
                "projection_replay": "unverifiable",
                "authority_status": authority_axis,
            },
        }
        if not has_selection_config:
            result["reason"] = "selection_config_unverifiable"
        return result
    return {
        "status": "verified",
        "origin": "materialized_source_tree",
        "internal_snapshot_status": "consistent",
        "verified_refs": verified_refs,
        "missing_refs": [],
        "per_ref_config_binding": per_ref_cfg_states,
        "axes": {
            "tree_membership": "verified",
            "content_binding": "verified",
            "config_binding": cfg_axis,
            "inventory_status": "verified",
            "git_comparison": "unverifiable",
            "projection_replay": "declared_changes",
            "authority_status": authority_axis,
        },
    }


def verify_per_ref_source_handoff(
    plan: Any,
    *,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _cached_selection: tuple[Any, Any, Any] | None = None,
) -> dict[str, Any]:
    """Assess non-ODB vs ODB per-Ref Source-bound verification with explicit axes.

    Never claims ``status == "verified"`` or observed Source/replay axes when
    required Selection configuration, Git comparison, or Ref inputs are absent.
    """
    if not isinstance(plan, dict):
        raise error_type("expected_checks_invalid")
    git = plan.get("git") or {}
    if not isinstance(git, dict) or git.get("snapshot") != "multi":
        return {"status": "not_applicable", "reason": "not_multi_ref"}
    raw_refs = git.get("references")
    refs = raw_refs if isinstance(raw_refs, list) else []
    expected = plan.get("expected_checks") or {}
    proj_per_ref = expected.get("per_ref") if isinstance(expected, dict) else None
    selection_block = plan.get("selection") or {}
    if isinstance(selection_block, dict):
        decision_origin = selection_block.get("decision_origin")
        if decision_origin is not None and (
            not isinstance(decision_origin, str)
            or decision_origin not in {"automatic", "explicit"}
        ):
            raise error_type("decision_origin_unsupported")
    sel_per_ref = (
        selection_block.get("per_ref") if isinstance(selection_block, dict) else None
    )
    if (
        not isinstance(proj_per_ref, list)
        or not isinstance(sel_per_ref, list)
        or len(proj_per_ref) != len(refs)
        or len(sel_per_ref) != len(refs)
    ):
        raise error_type("expected_per_ref_source_unverifiable")
    authority_axis = (
        expected.get("authority_status", "not_applicable")
        if isinstance(expected, dict)
        else "not_applicable"
    )
    if not refs:
        return {
            "status": "unknown",
            "reason": "multi_ref_incomplete",
            "origin": None,
            "internal_snapshot_status": "not_applicable",
            "verified_refs": [],
            "missing_refs": [],
            "axes": {
                "tree_membership": "unverifiable",
                "content_binding": "unverifiable",
                "config_binding": "unverifiable",
                "inventory_status": "unverifiable",
                "git_comparison": "unverifiable",
                "projection_replay": "unverifiable",
                "authority_status": authority_axis,
            },
        }
    inputs_block = plan.get("inputs") or {}
    sel_cfg, _tach_graph, _all_tests = (
        _cached_selection
        if _cached_selection is not None
        else _selection_for_validation(plan, root=root, error_type=error_type)
    )
    hygiene_config = _hygiene_config_for_validation(
        plan, sel_cfg=sel_cfg, error_type=error_type
    )
    sources_config, sources_identity = _sources_for_validation(
        plan, error_type=error_type
    )
    odb_root = _resolve_per_ref_odb_root(plan, root)
    non_delete_refs = [
        ref
        for ref in refs
        if isinstance(ref, dict) and ref.get("ref_action") != "delete"
    ]
    if odb_root is not None:
        for plan_ref, sel_entry, proj_ref in zip(
            refs, sel_per_ref, proj_per_ref, strict=True
        ):
            try:
                planning_scope.verify_per_ref_source_snapshot(
                    sel_entry,
                    plan_ref=plan_ref,
                    proj_ref=proj_ref,
                    inputs=inputs_block,
                )
            except planning_scope.SelectionError:
                raise error_type("expected_per_ref_source_unverifiable") from None
        if sel_cfg is not None:
            _, _, handoff = _replay_odb_ref_selections(
                plan,
                odb_root,
                sel_cfg,
                hygiene_config=hygiene_config,
                sources_config=sources_config,
                sources_identity=sources_identity,
                authority_axis=authority_axis,
                tach_executable=tach_executable,
                tach_runner=tach_runner,
                error_type=error_type,
            )
            return handoff
        if non_delete_refs:
            return {
                "status": "unknown",
                "reason": "selection_config_unverifiable",
                "origin": "git_odb",
                "internal_snapshot_status": "consistent",
                "verified_refs": [
                    idx
                    for idx, ref in enumerate(refs)
                    if isinstance(ref, dict) and ref.get("ref_action") == "delete"
                ],
                "missing_refs": [
                    ref.get("source_ref")
                    or ref.get("remote_ref")
                    or ref.get("local_ref")
                    or ref.get("tree")
                    or idx
                    for idx, ref in enumerate(refs)
                    if not (isinstance(ref, dict) and ref.get("ref_action") == "delete")
                ],
                "axes": {
                    "tree_membership": "unverified",
                    "content_binding": "unverified",
                    "config_binding": "unverifiable",
                    "inventory_status": "unverified",
                    "git_comparison": "unverifiable",
                    "projection_replay": "unverifiable",
                    "authority_status": authority_axis,
                },
            }
        obs = _observe_ref_comparison(plan, odb_root, error_type=error_type)
        return {
            "status": "unknown",
            "reason": "selection_config_unverifiable",
            "origin": "git_odb",
            "internal_snapshot_status": "consistent",
            "verified_refs": list(range(len(refs))),
            "missing_refs": [],
            "axes": {
                "tree_membership": "ref_deleted",
                "content_binding": "ref_deleted",
                "config_binding": "ref_deleted",
                "inventory_status": "ref_deleted",
                "git_comparison": "verified" if obs.all_verified else "unverifiable",
                "projection_replay": "unverifiable",
                "authority_status": authority_axis,
            },
        }

    verified_refs: list[int] = []
    missing_refs: list[Any] = []
    non_delete_count = 0
    for idx, (plan_ref, sel_entry, proj_ref) in enumerate(
        zip(refs, sel_per_ref, proj_per_ref, strict=True)
    ):
        try:
            planning_scope.verify_per_ref_source_snapshot(
                sel_entry,
                plan_ref=plan_ref,
                proj_ref=proj_ref,
                inputs=inputs_block,
            )
        except planning_scope.SelectionError:
            raise error_type("expected_per_ref_source_unverifiable") from None
        if plan_ref.get("ref_action") == "delete":
            if expected.get("schema_version") == planning_view.EXPECTED_V2:
                repo_scoped, obs_prof, obs_binding = _observe_per_ref_effective_profile(
                    inputs_block,
                    plan_ref,
                    odb_root=None,
                    mat_dir=None,
                    fallback_root=root,
                    error_type=error_type,
                )
                if repo_scoped and obs_binding is not None:
                    _verify_per_ref_effective_profile_binding(
                        proj_ref,
                        plan_ref=plan_ref,
                        observed_profile=obs_prof,
                        observed_binding=obs_binding,
                        fallback_profile=(
                            expected.get("effective_profile")
                            if isinstance(expected.get("effective_profile"), Mapping)
                            else None
                        ),
                        error_type=error_type,
                    )
            verified_refs.append(idx)
            continue
        non_delete_count += 1
        mat_dir = _lookup_materialized_source(materialized_sources, plan_ref, idx)
        if mat_dir is None:
            missing_refs.append(
                plan_ref.get("source_ref")
                or plan_ref.get("remote_ref")
                or plan_ref.get("local_ref")
                or plan_ref.get("tree")
                or idx
            )
            continue
        if sel_cfg is None and not (
            isinstance(inputs_block.get("config"), Mapping)
            and inputs_block["config"].get("policy_scope") == "repo_target_tree"
        ):
            raise error_type("expected_per_ref_source_unverifiable")
        mat_prof_rel = planning_scope.effective_profile_rel_path(
            inputs_block.get("effective_profile"), mat_dir
        )
        mat_prof_changed = bool(
            mat_prof_rel is not None
            and mat_prof_rel in set(plan_ref.get("paths") or ())
        )
        try:
            planning_scope.verify_materialized_source_snapshot(
                sel_entry,
                mat_dir,
                sel_cfg=sel_cfg,
                full=bool(
                    sel_entry.get(
                        "full_tests",
                        selection_block.get("full_tests", False)
                        if isinstance(selection_block, dict)
                        else False,
                    )
                ),
                hygiene_config=hygiene_config,
                sources_config=sources_config,
                sources_identity=sources_identity,
                plan_ref=plan_ref,
                proj_ref=proj_ref,
                inputs=inputs_block,
                effective_profile_changed=mat_prof_changed,
                tach_executable=tach_executable,
                tach_runner=tach_runner,
            )
        except planning_scope.SelectionError as error:
            if error.code == "config_identity_file_mismatch":
                raise error_type("config_identity_file_mismatch") from None
            raise error_type("expected_per_ref_source_unverifiable") from None
        if expected.get("schema_version") == planning_view.EXPECTED_V2:
            repo_scoped, obs_prof, obs_binding = _observe_per_ref_effective_profile(
                inputs_block,
                plan_ref,
                odb_root=None,
                mat_dir=mat_dir,
                fallback_root=root,
                error_type=error_type,
            )
            if repo_scoped and obs_binding is not None:
                _verify_per_ref_effective_profile_binding(
                    proj_ref,
                    plan_ref=plan_ref,
                    observed_profile=obs_prof,
                    observed_binding=obs_binding,
                    fallback_profile=(
                        expected.get("effective_profile")
                        if isinstance(expected.get("effective_profile"), Mapping)
                        else None
                    ),
                    error_type=error_type,
                )
        verified_refs.append(idx)

    if missing_refs:
        return {
            "status": "unknown",
            "reason": "source_handoff_insufficient",
            "internal_snapshot_status": "consistent",
            "origin": None,
            "verified_refs": verified_refs,
            "missing_refs": missing_refs,
            "axes": {
                "tree_membership": "unverified",
                "content_binding": "unverified",
                "config_binding": "unverified",
                "inventory_status": "unverified",
                "git_comparison": "unverifiable",
                "projection_replay": "unverified",
                "authority_status": authority_axis,
            },
        }
    return _non_odb_handoff_result(
        non_delete_count=non_delete_count,
        verified_refs=verified_refs,
        authority_axis=authority_axis,
        has_selection_config=(sel_cfg is not None),
        sel_entries=sel_per_ref,
    )


def _validate_profile_check_mappings(
    checks: Sequence[Mapping[str, Any]],
    *,
    declared_checks: Any = None,
    resolved: planning_projection.ResolvedExpectedRules,
    conflicts: Sequence[Mapping[str, Any]],
    is_delete: bool = False,
    is_multi: bool = False,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    present_names = {item.get("name") for item in checks}
    expected_names = set(resolved.required_by_check) | set(resolved.advisory_by_check)
    if not (expected_names <= present_names):
        raise error_type("expected_obligation_mapping_mismatch")
    if (
        isinstance(declared_checks, list)
        and not is_delete
        and not (set(declared_checks) <= present_names)
    ):
        raise error_type("expected_declared_check_missing")
    waived_map = resolved.waived_obligations_by_check or {}
    recorded_inapp = {
        c.get("check"): c.get("obligation_refs")
        for c in (conflicts or [])
        if isinstance(c, dict) and c.get("kind") == "inapplicable_required_obligation"
    }
    for item in checks:
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise error_type("expected_check_invalid")
        req_obs = resolved.required_by_check.get(name, [])
        if item.get("required_by_obligations") != req_obs:
            raise error_type("expected_obligation_mapping_mismatch")
        if item.get("advisory_for_obligations") != resolved.advisory_by_check.get(
            name, []
        ):
            raise error_type("expected_obligation_mapping_mismatch")
        if item.get("obligation_refs") != resolved.obligations_by_check.get(name, []):
            raise error_type("expected_obligation_mapping_mismatch")
        if name in resolved.rule_conflicts_by_check and (
            item.get("rule_ref") is not None
            or item.get("rule_status") != "conflict"
            or item.get("policy_status") != "conflict"
        ):
            raise error_type("expected_rule_conflict_unrecorded")
        unwaived_req_obs = [
            ob_ref
            for ob_ref in req_obs
            if _canon_key(ob_ref) not in waived_map.get(name, set())
        ]
        if (
            not is_multi
            and item.get("applicability", {}).get("status") == "not_applicable"
            and unwaived_req_obs
            and (
                item.get("policy_status") != "conflict"
                or recorded_inapp.get(name) != unwaived_req_obs
            )
        ):
            raise error_type("expected_inapplicable_obligation_unrecorded")
    recorded_rule_conflicts = {
        c.get("check")
        for c in (conflicts or [])
        if isinstance(c, dict) and c.get("kind") == "conflicting_rule_requirements"
    }
    if not (set(resolved.rule_conflicts_by_check) <= recorded_rule_conflicts):
        raise error_type("expected_rule_conflict_unrecorded")


def _validate_per_ref(
    expected: Mapping[str, Any],
    git: Mapping[str, Any],
    *,
    check_scope: Sequence[Any] | None = None,
    plan: Any = None,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    sel_cfg: Any = None,
    tach_graph: Any = None,
    all_tests: Any = None,
    hygiene_config: Any = None,
    sources_config: Any = None,
    sources_identity: Any = None,
    authority_proven: bool = True,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _handoff_sink: dict[str, Any] | None = None,
) -> None:
    refs = git.get("references") or []
    per_ref = expected.get("per_ref")
    if git.get("snapshot") != "multi" and per_ref is None:
        return
    if not isinstance(per_ref, list) or len(per_ref) != len(refs):
        raise error_type("expected_per_ref_mismatch")
    schema_version = planning_view._parse_expected_version(
        expected.get("schema_version", planning_view.EXPECTED_VERSION),
        error_type=error_type,
    )
    profile = (
        expected.get("effective_profile")
        if schema_version == planning_view.EXPECTED_V2
        else None
    )
    scope_by_name = {
        name: item
        for item in (check_scope or [])
        if isinstance(item, dict)
        and isinstance((name := item.get("name")), str)
        and name
    }
    selection_block = (
        (plan or {}).get("selection") if isinstance(plan, Mapping) else None
    )
    code_prefixes = (
        selection_block.get("code_prefixes")
        if isinstance(selection_block, Mapping)
        else None
    )
    source_prefixes = (
        selection_block.get("source_prefixes")
        if isinstance(selection_block, Mapping)
        else None
    )
    weaver_prefixes = (
        selection_block.get("weaver_prefixes")
        if isinstance(selection_block, Mapping)
        else None
    )
    odb_root = _resolve_per_ref_odb_root(plan, root)
    inputs_block = (plan.get("inputs") or {}) if isinstance(plan, Mapping) else {}
    recomputed_scopes = None
    ref_selections_by_idx: dict[int, Any] = {}
    recomputed_sel_entries = None
    verified_mats: list[Path | None] = []
    authority_axis = (
        expected.get("authority_status", "not_applicable")
        if isinstance(expected, Mapping)
        else "not_applicable"
    )
    if sel_cfg is not None and refs:
        sel_per_ref_existing = (
            selection_block.get("per_ref")
            if isinstance(selection_block, Mapping)
            else None
        )
        if odb_root is not None:
            recomputed_sel_entries, recomputed_scopes, handoff = (
                _replay_odb_ref_selections(
                    plan,
                    odb_root,
                    sel_cfg,
                    hygiene_config=hygiene_config,
                    sources_config=sources_config,
                    sources_identity=sources_identity,
                    authority_axis=authority_axis,
                    tach_executable=tach_executable,
                    tach_runner=tach_runner,
                    error_type=error_type,
                    handoff_sink=_handoff_sink,
                )
            )
            if isinstance(selection_block, Mapping) and "per_ref" in selection_block:
                for plan_ref, sel_entry, proj_ref in zip(
                    refs, recomputed_sel_entries, per_ref, strict=True
                ):
                    try:
                        planning_scope.verify_per_ref_source_snapshot(
                            sel_entry,
                            plan_ref=plan_ref,
                            proj_ref=proj_ref,
                            inputs=inputs_block,
                        )
                    except planning_scope.SelectionError:
                        raise error_type(
                            "expected_per_ref_source_unverifiable"
                        ) from None
                if _handoff_sink is not None and git.get("snapshot") == "multi":
                    _handoff_sink["result"] = handoff
            ref_selections_by_idx = {
                idx: entry for idx, entry in enumerate(recomputed_sel_entries)
            }
        else:
            sel_per_ref = sel_per_ref_existing
            if not isinstance(sel_per_ref, list) or len(sel_per_ref) != len(refs):
                raise error_type("expected_per_ref_source_unverifiable")
            recomputed_scopes = []
            non_delete_count = 0
            for idx, (plan_ref, sel_entry, proj_ref) in enumerate(
                zip(refs, sel_per_ref, per_ref, strict=True)
            ):
                is_delete = plan_ref.get("ref_action") == "delete"
                mat_dir = _lookup_materialized_source(
                    materialized_sources, plan_ref, idx
                )
                try:
                    if is_delete:
                        planning_scope.verify_per_ref_source_snapshot(
                            sel_entry,
                            plan_ref=plan_ref,
                            proj_ref=proj_ref,
                            inputs=inputs_block,
                        )
                        verified_mats.append(None)
                    elif mat_dir is not None:
                        non_delete_count += 1
                        mat_prof_rel = planning_scope.effective_profile_rel_path(
                            inputs_block.get("effective_profile"), mat_dir
                        )
                        mat_prof_changed = bool(
                            mat_prof_rel is not None
                            and mat_prof_rel in set(plan_ref.get("paths") or ())
                        )
                        planning_scope.verify_materialized_source_snapshot(
                            sel_entry,
                            mat_dir,
                            sel_cfg=sel_cfg,
                            full=bool(
                                sel_entry.get(
                                    "full_tests",
                                    selection_block.get("full_tests", False)
                                    if isinstance(selection_block, Mapping)
                                    else False,
                                )
                            ),
                            hygiene_config=hygiene_config,
                            sources_config=sources_config,
                            sources_identity=sources_identity,
                            plan_ref=plan_ref,
                            proj_ref=proj_ref,
                            inputs=inputs_block,
                            effective_profile_changed=mat_prof_changed,
                            tach_executable=tach_executable,
                            tach_runner=tach_runner,
                        )
                        verified_mats.append(Path(mat_dir))
                    else:
                        planning_scope.verify_per_ref_source_snapshot(
                            sel_entry,
                            plan_ref=plan_ref,
                            proj_ref=proj_ref,
                            inputs=inputs_block,
                        )
                        raise error_type("expected_per_ref_source_unverifiable")
                except planning_scope.SelectionError as error:
                    if error.code == "config_identity_file_mismatch":
                        raise error_type("config_identity_file_mismatch") from None
                    raise error_type("expected_per_ref_source_unverifiable") from None
                scope_list = sel_entry.get("check_scope")
                if not isinstance(scope_list, list):
                    raise error_type("expected_per_ref_source_unverifiable")
                recomputed_scopes.append(scope_list)
                ref_selections_by_idx[idx] = sel_entry
            if _handoff_sink is not None and git.get("snapshot") == "multi":
                _handoff_sink["result"] = _non_odb_handoff_result(
                    non_delete_count=non_delete_count,
                    verified_refs=list(range(len(refs))),
                    authority_axis=authority_axis,
                    has_selection_config=True,
                    sel_entries=sel_per_ref,
                )

    for idx, (plan_ref, proj_ref) in enumerate(zip(refs, per_ref, strict=True)):
        if not isinstance(proj_ref, dict):
            raise error_type("expected_per_ref_invalid")
        ref_checks = proj_ref.get("checks")
        if not isinstance(ref_checks, list):
            raise error_type("expected_per_ref_invalid")
        (
            source_label,
            expected_baseline,
            expected_ref_event,
            expected_ref_source,
        ) = planning_projection.ref_event_and_source(plan_ref)
        ref_action = plan_ref.get("ref_action")
        if (
            proj_ref.get("source_ref") != source_label
            or proj_ref.get("local_ref") != plan_ref.get("local_ref")
            or proj_ref.get("remote_ref") != plan_ref.get("remote_ref")
            or proj_ref.get("ref_action") != ref_action
            or proj_ref.get("object_type") != plan_ref.get("object_type")
            or proj_ref.get("force_push") != bool(plan_ref.get("force_push", False))
            or proj_ref.get("baseline_status") != plan_ref.get("baseline_status")
            or proj_ref.get("baseline_ref") != expected_baseline
        ):
            raise error_type("expected_baseline_mismatch")
        if proj_ref.get("event_ref") != expected_ref_event:
            raise error_type("expected_per_ref_event_mismatch")
        if proj_ref.get("source") != expected_ref_source:
            raise error_type("expected_per_ref_source_mismatch")

        active_ref_profile: Mapping[str, Any] | None = profile
        active_ref_profile_ref = expected.get("profile_ref")
        active_ref_profile_source = expected.get("profile_source")
        active_ref_authority = authority_proven
        active_ref_binding: Mapping[str, Any] | None = None
        ref_profile_unavailable = False
        if schema_version == planning_view.EXPECTED_V2 and profile is not None:
            declared_ref_binding = proj_ref.get("profile_binding")
            if (
                isinstance(declared_ref_binding, Mapping)
                and declared_ref_binding.get("status") == "ref_deleted"
            ):
                raise error_type("effective_profile_input_mismatch")
            ref_mat_dir = verified_mats[idx] if idx < len(verified_mats) else None
            repo_scoped, obs_ref_prof, obs_ref_binding = (
                _observe_per_ref_effective_profile(
                    inputs_block,
                    plan_ref,
                    odb_root=odb_root,
                    mat_dir=ref_mat_dir,
                    fallback_root=root,
                    error_type=error_type,
                )
            )
            if repo_scoped and obs_ref_binding is not None:
                ref_profile_unavailable = _verify_per_ref_effective_profile_binding(
                    proj_ref,
                    plan_ref=plan_ref,
                    observed_profile=obs_ref_prof,
                    observed_binding=obs_ref_binding,
                    fallback_profile=profile,
                    error_type=error_type,
                )
                if obs_ref_prof is not None:
                    active_ref_profile = obs_ref_prof
                    active_ref_profile_ref = obs_ref_prof.get("profile_ref")
                    active_ref_profile_source = obs_ref_prof.get("approval_source")
                    active_ref_authority = planning_scope.verify_profile_authority(
                        obs_ref_prof,
                        selection_rule=expected.get("selection_rule_ref"),
                        hygiene_rule=expected.get("hygiene_rule_ref"),
                        sources_rule=expected.get("sources_rule_ref"),
                        config_policy=getattr(
                            sel_cfg, "effective_profile_policy", None
                        ),
                        error_type=error_type,
                    )
                    active_ref_binding = obs_ref_binding
                elif ref_profile_unavailable:
                    if (
                        isinstance(declared_ref_binding, Mapping)
                        and declared_ref_binding.get("status") == "verified"
                        and (
                            proj_ref.get("profile_sha256") is None
                            or proj_ref.get("profile_sha256")
                            == profile.get("profile_sha256")
                        )
                    ):
                        active_ref_binding = declared_ref_binding
                        ref_profile_unavailable = False
                    elif (
                        isinstance(declared_ref_binding, Mapping)
                        and declared_ref_binding.get("status") == "invalid"
                    ):
                        active_ref_profile = None
                        active_ref_profile_ref = None
                        active_ref_profile_source = None
                        active_ref_authority = False
                        active_ref_binding = declared_ref_binding
                        ref_profile_unavailable = False
                else:
                    active_ref_profile = None
                    active_ref_profile_ref = None
                    active_ref_profile_source = None
                    active_ref_authority = False
                    active_ref_binding = obs_ref_binding
            elif (
                isinstance(inputs_block.get("effective_profile"), Mapping)
                and inputs_block["effective_profile"].get("policy_scope")
                == "repo_target_tree"
            ):
                if isinstance(
                    declared_ref_binding, Mapping
                ) and declared_ref_binding.get("status") in {"missing", "invalid"}:
                    active_ref_profile = None
                    active_ref_profile_ref = None
                    active_ref_profile_source = None
                    active_ref_authority = False
                    active_ref_binding = declared_ref_binding
                elif proj_ref.get("profile_sha256") is None or proj_ref.get(
                    "profile_sha256"
                ) == profile.get("profile_sha256"):
                    planning_scope.match_per_ref_profile_event(
                        profile, plan_ref, error_type=error_type
                    )
                    if isinstance(declared_ref_binding, Mapping):
                        active_ref_binding = declared_ref_binding
                else:
                    # Structure-only validation without ODB/disk for a distinct per-Ref profile.
                    ref_profile_unavailable = True

        if not ref_profile_unavailable:
            expected_scope = planning_view.scope_identity(
                expected.get("consumer"),
                active_ref_profile_ref,
                active_ref_profile_source,
                expected_ref_event,
                expected_ref_source,
                expected.get("selection_rule_ref"),
                (
                    expected.get("hygiene_rule_ref")
                    if active_ref_profile is not None
                    else None
                ),
                (
                    expected.get("sources_rule_ref")
                    if active_ref_profile is not None
                    else None
                ),
                profile_sha256=(
                    active_ref_profile.get("profile_sha256")
                    if active_ref_profile is not None
                    else None
                ),
                evaluated_at=(
                    active_ref_profile.get("evaluated_at")
                    if active_ref_profile is not None
                    else None
                ),
            )
            if proj_ref.get("scope_id") != expected_scope:
                raise error_type("expected_per_ref_scope_id_mismatch")

        target_ref = plan_ref.get("remote_ref") or plan_ref.get("local_ref")
        if (
            not ref_profile_unavailable
            and schema_version == planning_view.EXPECTED_V2
            and active_ref_profile is not None
        ):
            resolved = planning_projection.resolve_expected_rules(
                active_ref_profile,
                hygiene_rule=expected.get("hygiene_rule_ref"),
                sources_rule=expected.get("sources_rule_ref"),
                selection_rule=expected.get("selection_rule_ref"),
                weaver_rule=expected.get("selection_rule_ref"),
                target_ref=target_ref,
                ref_action=ref_action,
            )
        else:
            resolved = planning_projection.ResolvedExpectedRules(
                {}, {}, {}, {}, {}, {}, []
            )

        plan_ref_obs = list(plan_ref.get("non_check_obligations") or ())
        if ref_action == "delete" and "ref_deletion" not in plan_ref_obs:
            raise error_type("expected_per_ref_obligations_mismatch")
        actual_non_check = proj_ref.get("non_check_obligations")
        if not ref_profile_unavailable:
            expected_non_check = planning_projection.expected_non_check_obligations(
                plan_ref_obs,
                resolved.profile_non_check,
                source_ref=source_label,
            )
            if (
                not isinstance(actual_non_check, list)
                or actual_non_check != expected_non_check
            ):
                raise error_type("expected_per_ref_obligations_mismatch")
        elif not isinstance(actual_non_check, list):
            raise error_type("expected_per_ref_obligations_mismatch")

        ref_paths = set(plan_ref.get("paths") or ())
        for item in ref_checks:
            if not isinstance(item, dict):
                raise error_type("expected_check_invalid")
            if "job_refs" in item or "job_ref" in item:
                raise error_type("expected_routing_forbidden")
            if item.get("expected_check_ref") != planning_view.entry_identity(item):
                raise error_type("expected_check_ref_mismatch")
            if item.get("baseline_ref") != expected_baseline:
                raise error_type("expected_baseline_mismatch")
            if item.get("event_ref") != expected_ref_event:
                raise error_type("expected_per_ref_event_mismatch")
            if item.get("source_ref") != expected_ref_source:
                raise error_type("expected_per_ref_source_mismatch")
            item_paths = {
                ref_item.get("path")
                for ref_item in item.get("input_refs", [])
                if ref_item.get("kind") == "changed_path"
            }
            if (
                item.get("name") not in {"unittest", "pytest"}
                and not (
                    item.get("name") in planning_scope.WORKFLOW_SCRIPT_CHECK_NAMES
                    and recomputed_scopes is not None
                )
                and not (item_paths <= ref_paths)
            ):
                raise error_type("expected_per_ref_input_mismatch")
            if ref_action == "delete" and (
                item.get("applicability", {}).get("status") == "selected"
            ):
                raise error_type("expected_per_ref_applicability_mismatch")

        if (
            not plan_ref.get("complete")
            and ref_action != "delete"
            and proj_ref.get("status") != "unknown"
        ):
            raise error_type("expected_per_ref_status_invalid")

        if (
            not ref_profile_unavailable
            and schema_version == planning_view.EXPECTED_V2
            and active_ref_profile is not None
        ):
            _validate_profile_check_mappings(
                ref_checks,
                declared_checks=active_ref_profile.get("declared_checks"),
                resolved=resolved,
                conflicts=proj_ref.get("conflicts") or [],
                is_delete=(ref_action == "delete"),
                error_type=error_type,
            )

        if check_scope is not None and not ref_profile_unavailable:
            if (
                recomputed_sel_entries is not None
                and isinstance(selection_block, Mapping)
                and "per_ref" in selection_block
                and (
                    proj_ref.get("source_snapshot_ref")
                    != recomputed_sel_entries[idx].get("source_snapshot_ref")
                    or proj_ref.get("config_source_binding")
                    != recomputed_sel_entries[idx].get("config_source_binding")
                )
            ):
                raise error_type("expected_per_ref_source_unverifiable")
            ref_root = (
                odb_root
                if odb_root is not None
                else (verified_mats[idx] if idx < len(verified_mats) else None)
            )
            cfg_input = (
                inputs_block.get("config")
                if isinstance(inputs_block, Mapping)
                else None
            )
            ref_sel_rule = (
                cfg_input.get("effective_check_config_ref")
                if isinstance(cfg_input, Mapping)
                else None
            )
            ref_tree = (
                plan_ref.get("tree")
                if plan_ref.get("ref_action") != "delete"
                and isinstance(plan_ref.get("tree"), str)
                and plan_ref.get("tree")
                else None
            )
            if odb_root is not None and ref_tree is not None:
                ref_wf_rules = planning_projection.resolve_workflow_rules(
                    ref_sel_rule,
                    sel_cfg,
                    root=odb_root,
                    tree=ref_tree,
                )
            elif odb_root is None and ref_root is not None and ref_tree is not None:
                ref_wf_rules = planning_projection.resolve_workflow_rules(
                    ref_sel_rule,
                    sel_cfg,
                    root=ref_root,
                )
            else:
                ref_wf_rules = planning_projection.resolve_workflow_rules(
                    ref_sel_rule,
                    sel_cfg,
                    root=ref_root,
                    file_digests=(
                        cfg_input.get("workflow_config_digests")
                        if isinstance(cfg_input, Mapping)
                        else None
                    ),
                )
            recomputed = planning_projection.recompute_ref_projection(
                plan_ref,
                scope_by_name=scope_by_name,
                selection_rule=expected.get("selection_rule_ref"),
                hygiene_rule=expected.get("hygiene_rule_ref"),
                sources_rule=expected.get("sources_rule_ref"),
                consumer=expected.get("consumer"),
                profile_ref=active_ref_profile_ref,
                profile_source=active_ref_profile_source,
                hygiene_config=hygiene_config,
                code_prefixes=code_prefixes,
                source_prefixes=source_prefixes,
                weaver_prefixes=weaver_prefixes,
                effective_profile=active_ref_profile,
                root=ref_root,
                ref_scope=(
                    recomputed_scopes[idx]
                    if recomputed_scopes is not None and idx < len(recomputed_scopes)
                    else None
                ),
                ref_selection=ref_selections_by_idx.get(idx),
                sources_config=sources_config,
                sources_identity=sources_identity,
                selection_check_rule=ref_sel_rule,
                workflow_rule_by_check=ref_wf_rules,
                authority_proven=active_ref_authority,
                profile_binding=active_ref_binding,
            )
            recomputed_by_name = {c["name"]: c for c in recomputed["checks"]}
            actual_names = [c.get("name") for c in ref_checks]
            expected_names = [c["name"] for c in recomputed["checks"]]
            if actual_names != expected_names:
                raise error_type("expected_per_ref_applicability_mismatch")
            for item in ref_checks:
                exp_item = recomputed_by_name[item["name"]]
                if item.get("applicability") != exp_item.get("applicability"):
                    raise error_type("expected_per_ref_applicability_mismatch")
                if item.get("input_refs") != exp_item.get("input_refs"):
                    raise error_type("expected_per_ref_input_mismatch")
                if (
                    item.get("policy_status") != exp_item.get("policy_status")
                    or item.get("rule_ref") != exp_item.get("rule_ref")
                    or item.get("rule_status") != exp_item.get("rule_status")
                ):
                    raise error_type("expected_per_ref_conflicts_mismatch")
            if (proj_ref.get("conflicts") or []) != recomputed["conflicts"]:
                raise error_type("expected_per_ref_conflicts_mismatch")
            if proj_ref.get("status") != recomputed["status"]:
                raise error_type("expected_per_ref_status_invalid")

        if proj_ref.get("expected_set_ref") != planning_view.set_identity(
            ref_checks,
            actual_non_check,
            schema_version=schema_version,
            error_type=error_type,
        ):
            raise error_type("expected_set_ref_mismatch")


def validate_projection(
    expected: Any,
    git: Mapping[str, Any],
    check_scope: Sequence[Any] | None = None,
    *,
    plan: Any = None,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _handoff_sink: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recompute identities and independently verify an Expected projection."""
    if not isinstance(expected, dict):
        raise error_type("expected_checks_invalid")
    sel_cfg, tach_graph, all_tests = (
        _selection_for_validation(plan, root=root, error_type=error_type)
        if isinstance(plan, Mapping)
        else (None, None, None)
    )
    hygiene_config = _hygiene_config_for_validation(
        plan, sel_cfg=sel_cfg, error_type=error_type
    )
    sources_config, sources_identity = _sources_for_validation(
        plan, error_type=error_type
    )
    schema_version = planning_view._parse_expected_version(
        expected.get("schema_version", planning_view.EXPECTED_VERSION),
        error_type=error_type,
    )
    projection_source = expected.get("projection_source")
    if projection_source not in planning_projection.PROJECTION_SOURCES:
        raise error_type("expected_projection_source_unsupported")
    if (
        schema_version == planning_view.EXPECTED_VERSION
        and projection_source != "check_scope"
    ):
        raise error_type("expected_projection_source_unsupported")
    if (
        schema_version == planning_view.EXPECTED_V2
        and projection_source != "effective_profile"
    ):
        raise error_type("expected_projection_source_unsupported")

    checks = expected.get("checks")
    if not isinstance(checks, list):
        raise error_type("expected_checks_invalid")
    profile: dict[str, Any] | None = None
    authority_proven = True
    if projection_source == "check_scope":
        if check_scope is None:
            raise error_type("expected_check_scope_missing")
        scope_names = [str(item.get("name")) for item in check_scope]
        expected_names = [str(item.get("name")) for item in checks]
        if len(scope_names) != len(set(scope_names)) or sorted(scope_names) != sorted(
            expected_names
        ):
            raise error_type("expected_scope_mismatch")
        git_non_check = git.get("non_check_obligations") or []
        if git_non_check or git.get("ref_action") == "delete":
            expected_non_check = planning_projection.expected_non_check_obligations(
                git_non_check
            )
            if expected.get("non_check_obligations") != expected_non_check:
                raise error_type("expected_non_check_obligations_mismatch")
    else:
        container_git: Mapping[str, Any] | None = git
        if (
            git.get("snapshot") == "multi"
            and isinstance(plan, Mapping)
            and isinstance((plan.get("inputs") or {}).get("effective_profile"), Mapping)
            and (plan.get("inputs") or {})["effective_profile"].get("policy_scope")
            == "repo_target_tree"
        ):
            container_git = None
        parsed_prof = planning_scope.parse_effective_profile(
            expected.get("effective_profile"), git=container_git, error_type=error_type
        )
        if container_git is None and git.get("snapshot") == "multi":
            multi_refs = git.get("references") or ()
            any_ref_covered = False
            for ref in multi_refs:
                if not isinstance(ref, Mapping):
                    continue
                try:
                    planning_scope.match_per_ref_profile_event(
                        parsed_prof.raw, ref, error_type=error_type
                    )
                    any_ref_covered = True
                    break
                except ValueError:
                    continue
            if not any_ref_covered:
                raise error_type("effective_profile_event_mismatch")
        profile = parsed_prof.raw
        canonical_phase = profile.get("phase")
        expected_phase = expected.get("phase")
        phase_status = expected.get("phase_status")
        if canonical_phase is not None:
            if expected_phase != canonical_phase or phase_status != "unverified":
                raise error_type("effective_profile_phase_untrusted")
        elif expected_phase is not None or phase_status not in {
            None,
            "not_applicable",
        }:
            raise error_type("effective_profile_phase_untrusted")
        authority_proven = planning_scope.verify_profile_authority(
            profile,
            selection_rule=expected.get("selection_rule_ref"),
            hygiene_rule=expected.get("hygiene_rule_ref"),
            sources_rule=expected.get("sources_rule_ref"),
            config_policy=getattr(sel_cfg, "effective_profile_policy", None),
            error_type=error_type,
        )
        if expected.get("trusted_admission_status", "not_evaluated") != "not_evaluated":
            raise error_type("expected_trusted_admission_unproven")
        auth_status = expected.get("authority_status")
        if auth_status not in {"verified", "unverified"}:
            raise error_type("effective_profile_authority_untrusted")
        if phase_status not in {None, "not_applicable", "unverified"}:
            raise error_type("effective_profile_phase_untrusted")
        if phase_status == "unverified" and (
            expected.get("status") == "complete"
            or expected.get("consumer_completeness") == "expected_domain_complete"
        ):
            raise error_type("expected_phase_complete_unproven")
        if auth_status == "verified" and not authority_proven:
            raise error_type("expected_complete_unproven")
        if not authority_proven and expected.get("consumer_completeness") == (
            "expected_domain_complete"
        ):
            raise error_type("expected_complete_unproven")
        if isinstance(plan, Mapping):
            prof_input = (plan.get("inputs") or {}).get("effective_profile")
            gen_sha = (plan.get("generator") or {}).get("effective_profile_sha256")
            if (
                not isinstance(prof_input, Mapping)
                or (prof_input.get("effective_profile_ref") or {}).get("sha256")
                != profile.get("profile_sha256")
                or prof_input.get("profile_ref") != profile.get("profile_ref")
                or prof_input.get("profile_revision") != profile.get("profile_revision")
                or prof_input.get("approval_source") != profile.get("approval_source")
                or prof_input.get("evaluated_at") != profile.get("evaluated_at")
                or prof_input.get("domain_complete")
                != bool(profile.get("domain_complete", False))
                or prof_input.get("authority_verified")
                != bool(profile.get("authority_verified", False))
                or gen_sha != profile.get("profile_sha256")
            ):
                raise error_type("effective_profile_input_mismatch")
        is_multi = git.get("snapshot") == "multi"
        target_ref = planning_scope._scope_target(git) if not is_multi else None
        ref_action = git.get("ref_action") if not is_multi else None
        ref_scopes = (
            planning_projection.multi_ref_scopes(git.get("references"))
            if is_multi
            else None
        )
        resolved = planning_projection.resolve_expected_rules(
            profile,
            hygiene_rule=expected.get("hygiene_rule_ref"),
            sources_rule=expected.get("sources_rule_ref"),
            selection_rule=expected.get("selection_rule_ref"),
            weaver_rule=expected.get("selection_rule_ref"),
            target_ref=target_ref,
            ref_action=ref_action,
            ref_scopes=ref_scopes,
        )
        expected_non_check = planning_projection.expected_non_check_obligations(
            git.get("non_check_obligations") or (),
            resolved.profile_non_check,
        )
        if git.get("ref_action") == "delete" and "ref_deletion" not in (
            git.get("non_check_obligations") or ()
        ):
            raise error_type("expected_non_check_obligations_mismatch")
        if expected.get("non_check_obligations") != expected_non_check:
            raise error_type("expected_non_check_obligations_mismatch")
        is_delete = git.get("ref_action") == "delete"
        _validate_profile_check_mappings(
            checks,
            declared_checks=profile.get("declared_checks"),
            resolved=resolved,
            conflicts=expected.get("conflicts") or [],
            is_delete=is_delete,
            is_multi=is_multi,
            error_type=error_type,
        )
        scope_by_name = {
            str(item.get("name")): item
            for item in (check_scope or [])
            if isinstance(item, dict) and item.get("name")
        }
        if check_scope is not None:
            present_names = {str(item.get("name")) for item in checks}
            for name, scope_item in scope_by_name.items():
                if (
                    not is_delete
                    and scope_item.get("status")
                    not in {"not_applicable", "no_tests", "no_changes"}
                    and name not in present_names
                ):
                    raise error_type("expected_scope_mismatch")
            for item in checks:
                name = str(item.get("name"))
                origin = scope_by_name.get(name)
                app = item.get("applicability") or {}
                if origin is not None and app.get("status") != "config_conflict":
                    if app.get("status") != origin.get("status") or app.get(
                        "reason"
                    ) != origin.get("reason"):
                        raise error_type("expected_applicability_mismatch")
                    expected_inputs = planning_projection.scope_input_paths(item)
                    if expected_inputs != list(origin.get("inputs", [])):
                        raise error_type("expected_input_mismatch")
        configured_domain = planning_projection.configured_domain_names(
            scope_by_name,
            hygiene_config,
            expected.get("sources_rule_ref"),
            is_delete=is_delete,
        )
        declared_checks = profile.get("declared_checks")
        declared_complete = isinstance(declared_checks, list) and (
            configured_domain <= set(declared_checks)
        )
        per_ref_list = expected.get("per_ref")
        per_ref_incomplete = bool(
            isinstance(per_ref_list, list)
            and any(
                isinstance(r, dict) and r.get("status") != "complete"
                for r in per_ref_list
            )
        )
        if expected.get("status") == "complete" and (
            not authority_proven
            or is_multi
            or not profile.get("domain_complete")
            or not declared_complete
            or expected.get("missing")
            or expected.get("conflicts")
            or per_ref_incomplete
            or any(
                item.get("definition_status") != "resolved"
                or item.get("rule_status") != "resolved"
                or item.get("applicability", {}).get("status")
                in {"unknown", "incomplete", "blocked"}
                for item in checks
            )
        ):
            raise error_type("expected_complete_unproven")

    for item in checks:
        if not isinstance(item, dict):
            raise error_type("expected_check_invalid")
        if "job_refs" in item or "job_ref" in item:
            raise error_type("expected_routing_forbidden")
        if item.get("expected_check_ref") != planning_view.entry_identity(item):
            raise error_type("expected_check_ref_mismatch")
        if schema_version == planning_view.EXPECTED_V2 and not isinstance(
            item.get("obligation_refs"), list
        ):
            raise error_type("expected_obligation_refs_invalid")
    if expected.get("expected_set_ref") != planning_view.set_identity(
        checks,
        expected.get("non_check_obligations") or (),
        schema_version=schema_version,
        error_type=error_type,
    ):
        raise error_type("expected_set_ref_mismatch")

    source = expected.get("source_ref")
    try:
        check_contract.validate_source_ref(source)
    except check_contract.CheckContractError as error:
        raise error_type(error.code) from None
    assert isinstance(source, dict)
    if git.get("snapshot") is not None and source.get("snapshot") != git["snapshot"]:
        raise error_type("expected_source_mismatch")
    snapshot = git.get("snapshot")
    declared = source.get("declared_target_tree")
    if snapshot == "index":
        target = git.get("execution_tree") or git.get("index_tree")
        if not target or declared != target:
            raise error_type("expected_source_mismatch")
    elif snapshot in {"commit", "push"}:
        target = git.get("execution_tree") or git.get("tree")
        if target and declared != target:
            raise error_type("expected_source_mismatch")
    elif snapshot == "pr_merge":
        target = git.get("merge_tree") or git.get("execution_tree")
        if target and declared != target:
            raise error_type("expected_source_mismatch")
    elif snapshot == "worktree":
        target = git.get("tree")
        if target and declared != target:
            raise error_type("expected_source_mismatch")
    content = git.get("content_binding")
    if isinstance(content, dict) and content.get("digest"):
        expected_digest = None if content.get("unverified_paths") else content["digest"]
        if source.get("content_digest") != expected_digest:
            raise error_type("expected_content_binding_mismatch")
    changed = sorted(git.get("changed_paths") or [])
    scope_paths = sorted(source.get("verified_input_scope") or [])
    if scope_paths != changed:
        raise error_type("expected_source_scope_mismatch")
    if isinstance(content, dict) and isinstance(content.get("paths"), dict):
        binding_paths = sorted(content["paths"])
        if binding_paths != scope_paths:
            raise error_type("expected_source_scope_mismatch")

    _validate_per_ref(
        expected,
        git,
        check_scope=check_scope,
        plan=plan,
        root=root,
        materialized_sources=materialized_sources,
        sel_cfg=sel_cfg,
        tach_graph=tach_graph,
        all_tests=all_tests,
        hygiene_config=hygiene_config,
        sources_config=sources_config,
        sources_identity=sources_identity,
        authority_proven=authority_proven,
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        error_type=error_type,
        _handoff_sink=_handoff_sink,
    )
    if snapshot != "multi":
        expected_baseline = planning_view.baseline_ref_for_changes(git)
        for item in checks:
            if item.get("baseline_ref") != expected_baseline:
                raise error_type("expected_baseline_mismatch")

    if projection_source == "check_scope" and check_scope is not None:
        scope_by_name = {item.get("name"): item for item in check_scope}
        for item in checks:
            origin = scope_by_name.get(item.get("name"))
            if origin is None:
                raise error_type("expected_scope_mismatch")
            if item.get("applicability", {}).get("status") != origin.get("status"):
                raise error_type("expected_applicability_mismatch")
            if item.get("applicability", {}).get("reason") != origin.get("reason"):
                raise error_type("expected_applicability_mismatch")
            expected_inputs = planning_projection.scope_input_paths(item)
            if expected_inputs != list(origin.get("inputs", [])):
                raise error_type("expected_input_mismatch")

    event = expected.get("event_ref")
    if not isinstance(event, dict):
        raise error_type("expected_event_invalid")
    for key in ("base_ref", "head_ref", "base_commit", "head_commit", "base_tree"):
        if event.get(key) != git.get(key):
            raise error_type("expected_event_mismatch")
    if (
        git.get("baseline_status") == "unborn"
        and event.get("baseline_status") != "unborn"
    ):
        raise error_type("expected_event_mismatch")
    expected_refs = sorted(
        (dict(item) for item in event.get("references", [])),
        key=_canon_key,
    )
    plan_refs = sorted(
        (dict(item) for item in (git.get("references") or [])),
        key=_canon_key,
    )
    if expected_refs != plan_refs:
        raise error_type("expected_event_mismatch")
    for item in checks:
        if item.get("event_ref") != event:
            raise error_type("expected_entry_event_mismatch")
        if item.get("source_ref") != source:
            raise error_type("expected_entry_source_mismatch")
        if item.get("profile_ref") != expected.get("profile_ref"):
            raise error_type("expected_entry_profile_mismatch")
        if item.get("selection_rule_ref") != expected.get("selection_rule_ref"):
            raise error_type("expected_entry_rule_mismatch")
    expected_scope = planning_view.scope_identity(
        expected.get("consumer"),
        expected.get("profile_ref"),
        expected.get("profile_source"),
        expected.get("event_ref"),
        expected.get("source_ref"),
        expected.get("selection_rule_ref"),
        expected.get("hygiene_rule_ref"),
        expected.get("sources_rule_ref"),
        profile_sha256=profile.get("profile_sha256") if profile else None,
        evaluated_at=profile.get("evaluated_at") if profile else None,
    )
    if expected.get("scope_id") != expected_scope:
        raise error_type("expected_scope_id_mismatch")
    return expected


def _validate_expected_block(
    expected: Any,
    git: Mapping[str, Any],
    plan: Mapping[str, Any],
    *,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _handoff_sink: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(expected, dict):
        raise error_type("expected_checks_invalid")
    if expected.get("kind") != planning_view.EXPECTED_KIND:
        raise error_type("expected_checks_invalid")
    schema_version = expected.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        raise error_type("expected_checks_schema_unsupported")
    if expected.get("status") not in planning_view.EXPECTED_STATUSES:
        raise error_type("expected_status_invalid")
    projection_source = expected.get("projection_source")
    if schema_version == 1:
        if expected.get("status") == "complete":
            raise error_type("expected_complete_unproven")
        if expected.get("consumer_completeness") != "not_claimed":
            raise error_type("expected_consumer_completeness_unproven")
        if projection_source != "check_scope":
            raise error_type("expected_projection_source_unsupported")
    else:
        if projection_source != "effective_profile":
            raise error_type("expected_checks_schema_unsupported")
        if expected.get("consumer_completeness") not in {
            "expected_domain_complete",
            "incomplete_conflict",
            "incomplete_profile",
            "per_ref_container_only",
            "unknown",
        }:
            raise error_type("expected_consumer_completeness_invalid")
        if expected.get("authority_status") not in {"verified", "unverified"}:
            raise error_type("effective_profile_authority_untrusted")
        if expected.get("trusted_admission_status", "not_evaluated") != "not_evaluated":
            raise error_type("expected_trusted_admission_unproven")
        if expected.get("observed_input_closure_status") not in {
            "not_observed",
            "observed",
            "complete",
        }:
            raise error_type("expected_observed_closure_invalid")
        if "non_check_obligations" in expected and not isinstance(
            expected["non_check_obligations"], list
        ):
            raise error_type("expected_non_check_obligations_invalid")

    plan_view = planning_view.read_plan_view(plan, error_type=error_type)
    check_scope_arg: list[dict[str, Any]] | None = (
        list(plan_view.check_scope) if plan_view.has_explicit_scope else None
    )
    if schema_version == 1 and check_scope_arg is None:
        raise error_type("expected_check_scope_missing")
    rule = expected.get("selection_rule_ref")
    generator = plan.get("generator")
    if (
        not isinstance(rule, dict)
        or rule.get("name") != "engineering-ci.selection"
        or not isinstance(rule.get("sha256"), str)
        or not isinstance(generator, dict)
        or not isinstance(generator.get("config_sha256"), str)
        or rule["sha256"] != f"sha256:{generator['config_sha256']}"
    ):
        raise error_type("expected_selection_rule_mismatch")
    for key in ("scope_id", "expected_set_ref"):
        val = expected.get(key)
        if not isinstance(val, str) or not _SHA256_REF_RE.fullmatch(val):
            raise error_type(f"expected_{key}_invalid")
    checks = expected.get("checks")
    if not isinstance(checks, list):
        raise error_type("expected_checks_invalid")
    refs = [item.get("expected_check_ref") for item in checks if isinstance(item, dict)]
    if len(refs) != len(set(refs)):
        raise error_type("expected_duplicate")
    validate_projection(
        expected,
        git,
        check_scope_arg,
        plan=plan,
        root=root,
        materialized_sources=materialized_sources,
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        error_type=error_type,
        _handoff_sink=_handoff_sink,
    )
    seen: set[str] = set()
    for item in checks:
        if not isinstance(item, dict):
            raise error_type("expected_check_invalid")
        if item.get("definition_status") not in {"resolved", "unknown"}:
            raise error_type("expected_definition_status_invalid")
        definition = check_contract.definition_for(
            item.get("name"), item.get("definition_version")
        )
        check_id = item.get("check_id")
        if item.get("definition_status") == "resolved":
            if (
                definition is None
                or check_id != definition.check_id
                or item.get("definition_version") != definition.definition_version
            ):
                raise error_type("expected_definition_mismatch")
        elif definition is not None or check_id is not None:
            raise error_type("expected_definition_mismatch")
        if check_id is not None and (
            not isinstance(check_id, str) or not _CHECK_ID_RE.fullmatch(check_id)
        ):
            raise error_type("expected_check_id_invalid")
        ref = item.get("expected_check_ref")
        if not isinstance(ref, str) or not _SHA256_REF_RE.fullmatch(ref):
            raise error_type("expected_check_ref_invalid")
        if ref in seen:
            raise error_type("expected_duplicate")
        seen.add(ref)
        applicability = item.get("applicability")
        if not isinstance(applicability, dict) or not isinstance(
            applicability.get("status"), str
        ):
            raise error_type("expected_applicability_invalid")
        if not isinstance(item.get("policy_status"), str):
            raise error_type("expected_policy_invalid")
    missing = expected.get("missing")
    if not isinstance(missing, list) or any(
        not isinstance(item, str) for item in missing
    ):
        raise error_type("expected_missing_invalid")
    conflicts = expected.get("conflicts") or []
    if schema_version == 1:
        if conflicts:
            raise error_type("expected_conflicts_unresolved")
        if not checks and (
            expected.get("status") != "unknown"
            or expected.get("definitions_status") != "unknown"
        ):
            raise error_type("expected_status_inconsistent")
        if missing and expected.get("definitions_status") == "requested_names_complete":
            raise error_type("expected_status_inconsistent")
    else:
        if conflicts and (
            expected.get("status") == "complete"
            or expected.get("consumer_completeness") != "incomplete_conflict"
        ):
            raise error_type("expected_status_inconsistent")
        if expected.get("status") == "complete" and (
            expected.get("consumer_completeness") != "expected_domain_complete"
            or expected.get("definitions_status") != "domain_complete"
            or expected.get("applicability_status") != "domain_complete"
            or missing
            or conflicts
            or not isinstance(
                (expected.get("effective_profile") or {}).get("declared_checks"), list
            )
            or not (expected.get("effective_profile") or {}).get("domain_complete")
            or any(
                item.get("rule_status") != "resolved"
                or item.get("definition_status") != "resolved"
                or item.get("applicability", {}).get("status")
                in {"unknown", "incomplete"}
                for item in checks
            )
        ):
            raise error_type("expected_complete_unproven")
        if missing and expected.get("definitions_status") in {
            "requested_names_complete",
            "domain_complete",
        }:
            raise error_type("expected_status_inconsistent")
    unknown_names = sorted(
        str(item.get("name"))
        for item in checks
        if item.get("definition_status") == "unknown"
    )
    if sorted(missing) != unknown_names:
        raise error_type("expected_status_inconsistent")
    return expected


def validate_consumer_config(
    chosen, config, *, error_type: type[ValueError] = PlanVerificationError
):
    """Check the effective Plan projection against the supplied configuration."""
    defaults = {
        "framework": "unittest",
        "src_root": "src",
        "tests_dir": "tests",
        "coverage_required": False,
    }
    for key, expected in planning_scope.plan_consumer_config(config).items():
        if chosen.get(key, defaults.get(key, expected)) != expected:
            raise error_type("decision_consumer_config_mismatch")


def _validate_consumer_fields(
    value: Mapping[str, Any],
    chosen: Mapping[str, Any],
    git: Mapping[str, Any],
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    for container in (value, chosen):
        if "check_scope" in container:
            scope = container["check_scope"]
            if not isinstance(scope, list) or any(
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"]
                or not isinstance(item.get("status"), str)
                or not item["status"]
                for item in scope
            ):
                raise error_type("check_scope_invalid")
            if any(item["status"] not in CHECK_SCOPE_STATUSES for item in scope):
                raise error_type("check_scope_status_unsupported")
            seen_scope_names: set[str] = set()
            for item in scope:
                item_name = item["name"]
                if item_name in seen_scope_names:
                    raise error_type("check_scope_duplicate")
                seen_scope_names.add(item_name)
    if (
        "check_scope" in value
        and "check_scope" in chosen
        and value["check_scope"] != chosen["check_scope"]
    ):
        raise error_type("check_scope_conflict")
    if "checks" in chosen and not _string_list(chosen["checks"]):
        raise error_type("checks_invalid")
    if "code_prefixes" in chosen and not _string_list(chosen["code_prefixes"]):
        raise error_type("code_prefixes_invalid")
    if "source_prefixes" in chosen and not _string_list(chosen["source_prefixes"]):
        raise error_type("source_prefixes_invalid")
    if "weaver_prefixes" in chosen and (
        not isinstance(chosen["weaver_prefixes"], dict)
        or any(
            not isinstance(k, str) or not _string_list(v)
            for k, v in chosen["weaver_prefixes"].items()
        )
    ):
        raise error_type("weaver_prefixes_invalid")
    if not _string_list(chosen.get("prerequisites", [])):
        raise error_type("dependency_prerequisites_invalid")
    if chosen.get("tach_graph_validation") is not None and not isinstance(
        chosen["tach_graph_validation"], dict
    ):
        raise error_type("tach_graph_validation_invalid")
    if "src_root" in chosen and not isinstance(chosen["src_root"], str):
        raise error_type("src_root_invalid")
    if "tests_dir" in chosen and not isinstance(chosen["tests_dir"], str):
        raise error_type("tests_dir_invalid")
    if chosen.get("status") == "blocked" and chosen.get("tests"):
        raise error_type("blocked_plan_has_test_targets")
    decision_origin = chosen.get("decision_origin")
    if decision_origin is not None and (
        not isinstance(decision_origin, str)
        or decision_origin not in {"automatic", "explicit"}
    ):
        raise error_type("decision_origin_unsupported")
    for key in (
        "snapshot",
        "execution_tree",
        "index_tree",
        "index_file",
        "head_commit",
        "base_commit",
        "base_tree",
        "source_tree_id",
        "tree",
        "merge_tree",
        "base_tip",
        "base_ref",
        "head_ref",
    ):
        if git.get(key) is not None and not isinstance(git[key], str):
            raise error_type("git_invalid")
    if git.get("snapshot") is not None and git["snapshot"] not in GIT_SNAPSHOTS:
        raise error_type("git_snapshot_unsupported")
    comp_status = git.get("comparison_status")
    if comp_status is not None and (
        not isinstance(comp_status, str)
        or comp_status not in {"complete", "incomplete", "deleted"}
    ):
        raise error_type("plan_git_comparison_status_unsupported")
    del_scope_status = git.get("deleted_scope_status")
    if del_scope_status is not None and (
        not isinstance(del_scope_status, str)
        or del_scope_status not in {"resolved", "unknown"}
    ):
        raise error_type("git_deleted_paths_invalid")
    try:
        source_inventory.content_version(git)
    except ValueError as error:
        raise error_type("source_tree_id_version_invalid") from error
    unborn_baseline = (
        git.get("base_tree") is not None or git.get("baseline_status") == "unborn"
    )
    if unborn_baseline and (
        git.get("snapshot") != "index"
        or git.get("head_ref") != "HEAD"
        or git.get("head_commit") is not None
        or git.get("base_tip") is not None
        or git.get("tree") is not None
        or not check_contract.is_unborn_index_baseline(git)
    ):
        raise error_type("index_unborn_baseline_invalid")
    if (
        git.get("snapshot") == "index"
        and git.get("execution_tree")
        and git.get("index_tree")
        and git["execution_tree"] != git["index_tree"]
    ):
        raise error_type("index_source_identity_mismatch")
    if "changed_paths" in git and not _string_list(git["changed_paths"]):
        raise error_type("git_invalid")
    if "deleted_paths" in git:
        deleted = git["deleted_paths"]
        if not _string_list(deleted) or any(
            not source_inventory.is_valid_logical_member_path(path) for path in deleted
        ):
            raise error_type("git_deleted_paths_invalid")
    content = git.get("content_binding")
    if content is not None and (
        not isinstance(content, dict)
        or (
            content.get("digest") is not None and not isinstance(content["digest"], str)
        )
    ):
        raise error_type("git_invalid")
    inputs = value.get("inputs")
    if inputs is not None and not isinstance(inputs, dict):
        raise error_type("inputs_invalid")
    for key in ("config", "hygiene", "sources"):
        declared = (inputs or {}).get(key)
        if declared is not None:
            if not isinstance(declared, dict) or (
                "path" in declared and not isinstance(declared["path"], str)
            ):
                raise error_type("inputs_invalid")
            if declared.get("sha256") is not None and not _SHA256_HEX_RE.fullmatch(
                str(declared["sha256"])
            ):
                raise error_type("inputs_invalid")
            if declared.get("schema_version") is not None and (
                type(declared["schema_version"]) is not int
            ):
                raise error_type("inputs_invalid")
            eff = declared.get(
                "effective_config_ref"
                if key == "config"
                else "effective_check_config_ref"
            )
            if eff is not None and (
                not isinstance(eff, dict)
                or not isinstance(eff.get("name"), str)
                or not isinstance(eff.get("version"), str)
                or not isinstance(eff.get("sha256"), str)
            ):
                raise error_type("inputs_invalid")
    declared_config = (inputs or {}).get("config")
    if isinstance(declared_config, dict) and isinstance(
        declared_config.get("normalized"), dict
    ):
        try:
            cfg = selection_config_mod.config_from_identity(declared_config)
        except selection_config_mod.SelectionError as error:
            raise error_type(error.code) from None
        validate_consumer_config(chosen, cfg, error_type=error_type)
    if isinstance(inputs, dict) and "tach" in inputs and inputs["tach"] is not None:
        _validate_tach_input(inputs["tach"], error_type=error_type)
    binding_obj = value.get("post_completion")
    if binding_obj is not None:
        if not isinstance(binding_obj, dict):
            raise error_type("post_completion_invalid")
        for key in (
            "weaver_config",
            "otlp",
            "expectations",
            "registry",
            "matcher_config",
            "advice_policies",
        ):
            declared = binding_obj.get(key)
            if declared is not None and (
                not isinstance(declared, dict)
                or ("path" in declared and not isinstance(declared["path"], str))
            ):
                raise error_type("post_completion_invalid")
        manifest = (binding_obj.get("registry") or {}).get("manifest")
        if manifest is not None and not isinstance(manifest, dict):
            raise error_type("post_completion_invalid")


def _validate_declaration_ref(
    edge: Mapping[str, Any],
    generator: Mapping[str, Any],
    *,
    expected_section: str | None = None,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    declaration = edge.get("declaration_ref")
    if (
        edge.get("source_binding_ref") != "git"
        or not isinstance(declaration, dict)
        or not isinstance(declaration.get("path"), str)
        or not declaration["path"]
        or declaration.get("sha256") != generator.get("config_sha256")
        or not isinstance(declaration.get("sha256"), str)
        or not _SHA256_HEX_RE.fullmatch(declaration["sha256"])
        or not isinstance(declaration.get("section"), str)
        or not declaration["section"]
        or (expected_section is not None and declaration["section"] != expected_section)
    ):
        raise error_type("dependency_binding_invalid")


def _validate_action(
    actions: Mapping[str, Any],
    name: str,
    edge: Mapping[str, Any],
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    spec = actions.get(name)
    resolved = dependency_contract.supported_action(spec)
    if spec is not None and not resolved:
        raise error_type("dependency_action_unsupported")
    if resolved:
        assert isinstance(spec, dict)
        if spec["type"] in {"command", "dagger_command"}:
            argv = spec.get("argv")
            if (
                not isinstance(argv, list)
                or not argv
                or any(not isinstance(a, str) or not a for a in argv)
            ):
                raise error_type("dependency_action_parameters_invalid")
            if spec["type"] == "dagger_command":
                dependency_contract.validate_dagger_command(spec, error_type=error_type)
                if edge.get("dependency_kind") == "policy_only":
                    raise error_type("dagger_command_requires_pre_execution")
        elif not isinstance(spec.get("commit"), str) or not spec["commit"]:
            raise error_type("dependency_action_parameters_invalid")
    if edge.get("resolution") != ("resolved" if resolved else "unresolved") or edge.get(
        "unresolved_reason"
    ) != (None if resolved else "action_parameters_missing"):
        raise error_type("dependency_resolution_invalid")


def _validate_dependency_v1(
    contract: Mapping[str, Any],
    names: Sequence[str],
    actions: Mapping[str, Any],
    generator: Mapping[str, Any],
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    semantics = contract.get("required_semantics")
    if not isinstance(semantics, list) or semantics != [dependency_contract.SEMANTIC]:
        raise error_type("dependency_semantics_unsupported")
    edges = contract.get("edges")
    if not isinstance(edges, list):
        raise error_type("dependency_edges_invalid")
    found: list[str] = []
    for edge in edges:
        if not isinstance(edge, dict) or edge.get("dependency_kind") != "policy_only":
            raise error_type("dependency_kind_unsupported")
        producer, consumer = edge.get("producer_ref"), edge.get("consumer_ref")
        if (
            not isinstance(producer, dict)
            or producer.get("kind") != "prerequisite_action"
            or producer.get("name") not in names
        ):
            raise error_type("dependency_producer_invalid")
        if consumer != {"kind": "execution_report", "name": "prerequisites"}:
            raise error_type("dependency_consumer_unsupported")
        if (
            edge.get("requires_pass") is not False
            or "output_ref" not in edge
            or edge["output_ref"] is not None
        ):
            raise error_type("dependency_condition_unsupported")
        _validate_declaration_ref(
            edge,
            generator,
            expected_section=f"prerequisite_actions.{producer['name']}",
            error_type=error_type,
        )
        if edge.get("execution_phase") != "post_check":
            raise error_type("dependency_phase_unsupported")
        _validate_action(actions, producer["name"], edge, error_type=error_type)
        found.append(producer["name"])
    if sorted(found) != sorted(names):
        raise error_type("dependency_inventory_mismatch")


def _validate_dependency_v2(
    value: Mapping[str, Any],
    contract: Mapping[str, Any],
    names: Sequence[str],
    actions: Mapping[str, Any],
    generator: Mapping[str, Any],
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    semantics = contract.get("required_semantics")
    if (
        not isinstance(semantics, list)
        or not semantics
        or any(
            not isinstance(item, str)
            or item not in dependency_contract.SUPPORTED_SEMANTICS
            for item in semantics
        )
        or len(set(semantics)) != len(semantics)
    ):
        raise error_type("dependency_semantics_unsupported")
    edges = contract.get("edges")
    if not isinstance(edges, list):
        raise error_type("dependency_edges_invalid")
    plan_view = planning_view.read_plan_view(value, error_type=error_type)
    selected_checks = plan_view.scoped_active_check_names
    found_prereqs: set[str] = set()
    pre_pairs: list[
        tuple[dependency_contract.NodeKey, dependency_contract.NodeKey]
    ] = []
    for edge in edges:
        if not isinstance(edge, dict):
            raise error_type("dependency_edges_invalid")
        kind = edge.get("dependency_kind")
        if (
            not isinstance(kind, str)
            or kind not in dependency_contract.DEPENDENCY_KINDS
        ):
            raise error_type("dependency_kind_unsupported")
        if dependency_contract.KIND_SEMANTIC[kind] not in semantics:
            raise error_type("dependency_semantics_unsupported")
        # Shared base wire grammar with Config parse_edges (same helper).
        shape_edge: dict[str, Any] = {
            "dependency_kind": kind,
            "producer_ref": edge.get("producer_ref"),
            "consumer_ref": edge.get("consumer_ref"),
        }
        if "requires_pass" in edge:
            shape_edge["requires_pass"] = edge["requires_pass"]
        if "output_ref" in edge:
            shape_edge["output_ref"] = edge["output_ref"]
        try:
            shaped = dependency_contract.validate_edge_wire_shape(
                shape_edge,
                version=2,
                allow_policy_only=True,
                error_type=error_type,
                kind_code="dependency_kind_unsupported",
                producer_code=(
                    "dependency_producer_unsupported"
                    if kind == "data"
                    and isinstance(edge.get("producer_ref"), Mapping)
                    and edge["producer_ref"].get("kind") == "check"
                    else "dependency_producer_invalid"
                ),
                consumer_code="dependency_consumer_unsupported",
                condition_code="dependency_condition_unsupported",
            )
        except error_type as shape_error:
            # Prefer Plan's output_ref-specific codes for data edges.
            if (
                kind == "data"
                and str(shape_error) == "dependency_condition_unsupported"
                and "output_ref" in edge
            ):
                dependency_contract.validate_output_ref(
                    edge.get("output_ref"), error_type=error_type
                )
            raise
        producer, consumer = shaped["producer_ref"], shaped["consumer_ref"]
        p_kind, p_name = producer["kind"], producer["name"]
        if p_kind == "prerequisite_action":
            if not isinstance(p_name, str) or p_name not in names:
                raise error_type("dependency_producer_invalid")
            _validate_action(actions, p_name, edge, error_type=error_type)
            _validate_declaration_ref(
                edge,
                generator,
                expected_section=f"prerequisite_actions.{p_name}",
                error_type=error_type,
            )
            found_prereqs.add(p_name)
        elif p_kind == "check" and kind != "policy_only":
            if kind == "data":
                raise error_type("dependency_producer_unsupported")
            if not isinstance(p_name, str) or p_name not in selected_checks:
                raise error_type("dependency_producer_invalid")
            if (
                edge.get("resolution") != "resolved"
                or edge.get("unresolved_reason") is not None
            ):
                raise error_type("dependency_resolution_invalid")
            _validate_declaration_ref(edge, generator, error_type=error_type)
        else:
            raise error_type("dependency_producer_invalid")
        # Grammar already checked kind/consumer/condition values. Plan still
        # requires the keys to be present and the consumer to be in scope.
        if "requires_pass" not in edge or "output_ref" not in edge:
            raise error_type("dependency_condition_unsupported")
        if kind == "policy_only":
            if edge.get("execution_phase") != "post_check":
                raise error_type("dependency_phase_unsupported")
            continue
        c_kind = consumer.get("kind")
        in_scope = c_kind == "check" and consumer.get("name") in selected_checks
        artifact_consumer = kind == "data" and consumer == {
            "kind": "execution_report",
            "name": "artifacts",
        }
        if c_kind != "tests" and not in_scope and not artifact_consumer:
            raise error_type("dependency_consumer_unsupported")
        if edge.get("execution_phase") != "pre_execution":
            raise error_type("dependency_phase_unsupported")
        pre_pairs.append(
            (
                dependency_contract.node_key(producer),
                dependency_contract.node_key(consumer),
            )
        )
    if found_prereqs != set(names):
        raise error_type("dependency_inventory_mismatch")
    dependency_contract.check_cycles(pre_pairs, error_type=error_type)


def _plan_check_names(value: Mapping[str, Any], chosen: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for item in chosen.get("checks") or ():
        if isinstance(item, str):
            names.add(item)
    for source in (chosen.get("check_scope"), value.get("check_scope")):
        for item in source or ():
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.add(item["name"])
    return names


def _validate_workflow_config_snapshot(
    value: Mapping[str, Any],
    chosen: Mapping[str, Any],
    *,
    error_type: type[ValueError] = PlanVerificationError,
) -> None:
    if not (_plan_check_names(value, chosen) & WORKFLOW_SCRIPT_CHECK_NAMES):
        return
    inputs = value.get("inputs")
    config = inputs.get("config") if isinstance(inputs, Mapping) else None
    if not isinstance(config, Mapping) or "workflow_config_digests" not in config:
        raise error_type("workflow_config_snapshot_missing")
    if not isinstance(config["workflow_config_digests"], dict):
        raise error_type("workflow_config_snapshot_invalid")


def _record_verification(
    sink: dict[str, Any] | None, axis: str, status: str, reason: str | None = None
) -> str:
    if sink is not None:
        sink[axis] = {"status": status, "reason": reason}
    return status


def _observe_plan_comparison(
    declared: git_source.ChangeSet,
) -> git_source.ChangeSet | None:
    """Replay the snapshot with Git's own comparison and path identities."""
    snapshot = declared.snapshot
    if snapshot == "index" and (
        declared.base_tree is not None or declared.baseline_status == "unborn"
    ):
        return git_source.changeset(
            declared.root,
            base=declared.base_ref or "HEAD",
            head="HEAD",
            mode="index",
            index_file=declared.index_file,
        )
    base, head = declared.base_commit, declared.head_commit
    if snapshot == "push":
        ref_label = (
            declared.head_ref
            if isinstance(declared.head_ref, str)
            and declared.head_ref.startswith("refs/")
            else None
        )
        is_delete = declared.ref_action == "delete" or bool(
            declared.raw_after and git_source.is_zero_oid(declared.raw_after)
        )
        if is_delete:
            return git_source.changeset(
                declared.root,
                base=base or "",
                mode="push",
                before=declared.raw_before or base,
                after=declared.raw_after or ("0" * 40),
                local_ref=ref_label,
                remote_ref=ref_label,
            )
        if not head:
            return None
        is_create = declared.ref_action == "create" or bool(
            declared.raw_before and git_source.is_zero_oid(declared.raw_before)
        )
        if is_create:
            if not base:
                return None
            return git_source.changeset(
                declared.root,
                base=base,
                mode="push",
                before=declared.raw_before or ("0" * 40),
                after=declared.raw_after or head,
                local_ref=ref_label,
                remote_ref=ref_label,
                new_ref_baseline=base,
            )
        if not base:
            return None
        return git_source.changeset(
            declared.root,
            base=base,
            mode="push",
            before=declared.raw_before or base,
            after=declared.raw_after or head,
            local_ref=ref_label,
            remote_ref=ref_label,
        )
    if not base or not head:
        return None
    if snapshot == "pr_merge" and declared.base_tip:
        return git_source.changeset(
            declared.root, base=declared.base_tip, head=head, mode="pr"
        )
    if snapshot in {"commit", "worktree", "index"}:
        # A live observation belongs to the actual HEAD/index supplied by root.
        target = "HEAD" if snapshot in {"worktree", "index"} else head
        return git_source.changeset(
            declared.root,
            base=base,
            head=target,
            mode=snapshot,
            index_file=declared.index_file if snapshot == "index" else None,
        )
    return None


def _check_declared_comparison(
    declared: git_source.ChangeSet,
    comparison: git_source.ChangeSet | None,
    *,
    error_type: type[ValueError],
    check_deleted_paths: bool = True,
) -> str | None:
    """Compare independently observed Git diff against declared Plan ChangeSet.

    Raises ``error_type("comparison_scope_mismatch")`` when a complete actual
    comparison on a tree-pinned snapshot (``commit``, ``push``, ``pr_merge``,
    ``index``) contradicts declared identities, changed paths, or resolved
    deleted paths. Mutable live ``worktree`` discrepancies return
    ``"comparison_scope_mismatch"`` (keeping verification ``unverifiable`` while
    allowing scoped worktree content-binding checks) because post-Plan working
    tree activity (e.g. ``__pycache__`` or out-of-Plan edits) mutates live diff.
    Returns an unavailability reason (never raising) when the comparison cannot
    be observed or deletion scope was legitimately unknown.
    """
    if comparison is None or not comparison.complete:
        return "comparison_scope_unreadable"
    is_mutable_worktree = declared.snapshot == "worktree"
    if (
        comparison.base_commit != declared.base_commit
        or comparison.base_tree != declared.base_tree
        or comparison.head_commit != declared.head_commit
        or comparison.execution_tree != declared.execution_tree
        or set(comparison.paths) != set(declared.paths)
    ):
        if is_mutable_worktree:
            return "comparison_scope_mismatch"
        raise error_type("comparison_scope_mismatch")
    if declared.snapshot == "push" and (
        (
            declared.ref_action is not None
            and comparison.ref_action != declared.ref_action
        )
        or (
            declared.object_type is not None
            and comparison.object_type != declared.object_type
        )
        or comparison.force_push != declared.force_push
        or (
            declared.baseline_status is not None
            and comparison.baseline_status != declared.baseline_status
        )
        or set(comparison.non_check_obligations) != set(declared.non_check_obligations)
    ):
        raise error_type("comparison_scope_mismatch")
    if not check_deleted_paths:
        return None
    if declared.deleted_paths_resolved or declared.deleted_paths:
        if set(comparison.deleted_paths) != set(declared.deleted_paths):
            if is_mutable_worktree:
                return "comparison_scope_mismatch"
            raise error_type("comparison_scope_mismatch")
    else:
        return "deleted_paths_unverifiable"
    return None


def _replay_bound_config(identity, binder, source, checkout, *, error_type):
    if (
        not isinstance(identity, dict)
        or identity.get("policy_scope") != "repo_target_tree"
    ):
        return None
    ref = identity.get("effective_check_config_ref")
    path = ref.get("path") if isinstance(ref, dict) else None
    if path is None:
        path = identity.get("path")
    if not source_inventory.is_valid_logical_member_path(path):
        return None

    def bind_at(root):
        location = binding.ConfigLocation.resolve(path, root=root)
        return binder(location) if location.policy_scope == "repo_target_tree" else None

    try:
        observed = bind_at(source)
        if observed is None:
            return None
        witness = observed
        if observed.identity["sha256"] != identity.get("sha256"):
            witness = bind_at(checkout)
            if witness is None:
                return None
            if witness.identity["sha256"] != identity.get(
                "sha256"
            ) or binding.config_source_text(
                witness.observation.require_bytes()
            ) != binding.config_source_text(observed.observation.require_bytes()):
                raise error_type("config_identity_file_mismatch")
        if not binding.DeclaredConfig.from_input(identity).matches_model(
            witness.identity
        ):
            raise error_type("config_identity_file_mismatch")
        return observed
    except (
        selection_config_mod.SelectionError,
        hygiene.HygieneError,
        sources.SourcesError,
    ) as error:
        if error.code in {"config_missing", "config_identity_file_missing"}:
            return None
        raise error_type(error.code) from None


def _replay_profile_changed(
    profile, source, comparison, *, error_type, unavailable_deleted_profile=False
):
    if not isinstance(profile, Mapping) or profile.get("path") is None:
        return False
    path = profile["path"]
    if not isinstance(path, str) or not path.strip():
        return None
    policy_scope = profile.get("policy_scope")
    is_logical = source_inventory.is_valid_logical_member_path(path)

    # External (event_external) profiles live outside the repository tree.
    if policy_scope == "event_external" or not is_logical:
        try:
            ext_loc = binding.ConfigLocation.resolve(path, root=source)
            raw = binding.read_config_bytes(
                ext_loc.path,
                limit=selection_config_mod.MAX_CONFIG_BYTES,
                error_type=selection_config_mod.SelectionError,
            )
        except (OSError, ValueError):
            return None
        if hashlib.sha256(raw).hexdigest() != profile.get("sha256"):
            raise error_type("effective_profile_input_mismatch")
        decoded = planning_scope.decode_effective_profile(
            path, raw, error_type=error_type
        )
        if decoded["profile_sha256"] != profile.get("profile_sha256"):
            raise error_type("effective_profile_input_mismatch")
        return False

    # Multi-ref ODB repo_target_tree profiles are resolved directly from each
    # non-delete Ref's Git target tree and (for delete Refs) disk/event policy.
    if (
        getattr(comparison, "snapshot", None) == "multi"
        and getattr(comparison, "references", ())
        and git_source.resolve_git_dir(source) is not None
    ):
        non_delete_refs = [
            ref
            for ref in comparison.references
            if isinstance(ref, Mapping) and ref.get("ref_action") != "delete"
        ]
        delete_refs = [
            ref
            for ref in comparison.references
            if isinstance(ref, Mapping) and ref.get("ref_action") == "delete"
        ]
        valid_observed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ref in non_delete_refs:
            ref_tree = ref.get("tree")
            if not isinstance(ref_tree, str) or not ref_tree:
                continue
            obs_prof, obs_binding = planning_scope.observe_effective_profile_for_tree(
                source, ref_tree, path, ref=ref, error_type=error_type
            )
            if obs_prof is not None:
                valid_observed.append((obs_prof, obs_binding))
        for ref in delete_refs:
            obs_prof, obs_binding = (
                planning_scope.observe_effective_profile_for_delete_ref(
                    source, path, ref, error_type=error_type
                )
            )
            if obs_prof is not None:
                valid_observed.append((obs_prof, obs_binding))
        if not valid_observed:
            if delete_refs and not non_delete_refs:
                # Distinguish missing disk file (unavailable) from present wrong-event/invalid disk file (mismatch).
                _, disk_check_binding = (
                    planning_scope.observe_effective_profile_for_delete_ref(
                        source, path, delete_refs[0], error_type=error_type
                    )
                )
                if disk_check_binding.get("status") == "invalid":
                    raise error_type("effective_profile_input_mismatch")
            return None
        declared_sha = profile.get("sha256")
        declared_prof_sha = profile.get("profile_sha256")
        matched = any(
            obs_b.get("sha256") == declared_sha
            and obs_p.get("profile_sha256") == declared_prof_sha
            for obs_p, obs_b in valid_observed
        )
        if not matched:
            # Tolerate legacy LF/CRLF line-ending difference only when text matches.
            for ref in non_delete_refs:
                ref_tree = ref.get("tree")
                if not isinstance(ref_tree, str) or not ref_tree:
                    continue
                blob = git_source.run_git_bytes(
                    Path(source), "show", f"{ref_tree}:{path}"
                )
                if blob.returncode != 0:
                    continue
                try:
                    checkout_loc = binding.ConfigLocation.resolve(
                        path, root=comparison.root
                    )
                    if checkout_loc.policy_scope == "repo_target_tree":
                        checkout_raw = binding.read_config_bytes(
                            checkout_loc.path,
                            limit=selection_config_mod.MAX_CONFIG_BYTES,
                            error_type=selection_config_mod.SelectionError,
                        )
                        if hashlib.sha256(
                            checkout_raw
                        ).hexdigest() == declared_sha and binding.config_source_text(
                            checkout_raw
                        ) == binding.config_source_text(blob.stdout):
                            decoded = planning_scope.decode_effective_profile(
                                path, blob.stdout, error_type=error_type
                            )
                            if decoded["profile_sha256"] == declared_prof_sha:
                                matched = True
                                break
                except (OSError, ValueError):
                    continue
        if not matched:
            if unavailable_deleted_profile:
                return None
            raise error_type("effective_profile_input_mismatch")
        return path in comparison.paths

    def read_at(root):
        location = binding.ConfigLocation.resolve(path, root=root)
        if location.policy_scope != "repo_target_tree":
            raise selection_config_mod.SelectionError("config_missing")
        return binding.read_config_bytes(
            location.path,
            limit=selection_config_mod.MAX_CONFIG_BYTES,
            error_type=selection_config_mod.SelectionError,
        )

    try:
        raw = read_at(source)
    except selection_config_mod.SelectionError as error:
        if error.code == "config_missing":
            return None
        raise error_type(error.code) from None
    if hashlib.sha256(raw).hexdigest() != profile.get("sha256"):
        try:
            checkout_raw = read_at(comparison.root)
        except selection_config_mod.SelectionError:
            raise error_type("effective_profile_input_mismatch") from None
        if hashlib.sha256(checkout_raw).hexdigest() != profile.get(
            "sha256"
        ) or binding.config_source_text(checkout_raw) != binding.config_source_text(
            raw
        ):
            raise error_type("effective_profile_input_mismatch")
    decoded = planning_scope.decode_effective_profile(path, raw, error_type=error_type)
    if decoded["profile_sha256"] != profile.get("profile_sha256"):
        raise error_type("effective_profile_input_mismatch")
    return path in comparison.paths


def _edge_facts(contract):
    fields = (
        "producer_ref",
        "consumer_ref",
        "dependency_kind",
        "requires_pass",
        "output_ref",
    )
    return Counter(
        _canon_key({name: edge.get(name) for name in fields})
        for edge in contract["edges"]
    )


def _base_prerequisites_for_declared_tests(
    cfg: Any,
    declared_tests: Sequence[str],
    *,
    escalated: bool = False,
    full_tests: bool = False,
    source: Path,
    tree_members: git_source.GitMembers | None = None,
) -> frozenset[str]:
    lookup = None
    if cfg.framework == "pytest" and not (escalated or full_tests) and declared_tests:
        lookup = (
            planning_scope.pytest_source_lookup_from_members(tree_members)
            if tree_members is not None
            else planning_scope.pytest_source_lookup(source, None)
        )
    return planning_scope.match_base_prerequisites(
        cfg,
        declared_tests,
        escalated=escalated,
        full_tests=full_tests,
        source_lookup=lookup,
    )


def _verify_dependency_projection(
    plan: Mapping[str, Any],
    cfg: Any,
    active_edges: Any,
    effective_prerequisites: frozenset[str],
    *,
    reason: Any = None,
    error_type: type[ValueError],
) -> None:
    view = planning_view.read_plan_view(plan, error_type=error_type)
    config_ref = plan["inputs"]["config"]
    expected = dependency_contract.project_dependency_contract(
        active_edges,
        effective_prerequisites,
        cfg.prerequisite_actions,
        declaration={"path": config_ref["path"], "sha256": config_ref["sha256"]},
        selected_by="targeted",
        reason=reason,
    )
    if (
        effective_prerequisites != frozenset(view.prerequisites)
        or _edge_facts(expected) != _edge_facts(plan["dependency_contract"])
        or any(
            _canon_key(plan.get("prerequisite_actions", {}).get(name))
            != _canon_key(cfg.prerequisite_actions.get(name))
            for name in effective_prerequisites
        )
    ):
        raise error_type("dependency_activation_mismatch")


_HYGIENE_CHECK_NAMES = frozenset(
    {"whitespace", "forwarding", "docs", "vulture", "tach", "tach_external"}
)


class _ReplayPolicyState(NamedTuple):
    policies: dict[str, Any]
    profile_changed: bool | None
    reason: str | None
    hygiene_ready: bool
    sources_ready: bool
    profile_ready: bool


def _verify_declared_obligations(
    plan: Mapping[str, Any],
    chosen: Mapping[str, Any],
    changeset: git_source.ChangeSet,
    cfg: Any,
    source: Path,
    *,
    tree_members: git_source.GitMembers | None = None,
    hygiene_binding: Any = None,
    sources_binding: Any = None,
    selection_config_location: Any = None,
    profile_changed: bool | None = None,
    verify_check_scope: bool = False,
    hygiene_ready: bool | None = None,
    sources_ready: bool | None = None,
    check_scope_allowed: bool | None = None,
    error_type: type[ValueError],
) -> None:
    """Verify CheckScope (for every independently available policy family) and DATA/PASS edges."""
    declared_tests = tuple(chosen.get("tests") or ())
    declared_status = chosen.get("status")
    escalated = bool(chosen.get("escalated"))
    full_tests = bool(chosen.get("full_tests"))
    valid_statuses = {"targeted", "escalated", "no_changes", "no_tests", "blocked"}
    all_deleted_multi = (
        changeset.snapshot == "multi"
        and bool(changeset.references)
        and all(
            isinstance(ref, Mapping) and ref.get("ref_action") == "delete"
            for ref in changeset.references
        )
    )
    if (changeset.ref_action == "delete" or all_deleted_multi) and not declared_tests:
        valid_statuses.add("not_applicable")
    if (
        (declared_status not in valid_statuses)
        or (declared_status == "escalated" and not (escalated or full_tests))
        or (declared_status == "blocked" and bool(declared_tests))
    ):
        raise error_type("tach_selection_mismatch")
    base_prereqs = _base_prerequisites_for_declared_tests(
        cfg,
        declared_tests,
        escalated=escalated,
        full_tests=full_tests,
        source=source,
        tree_members=tree_members,
    )
    view = planning_view.read_plan_view(plan, error_type=error_type)
    if verify_check_scope and profile_changed is not None:
        explicit_sel = planning_scope.Selection(
            changeset=changeset,
            tests=declared_tests,
            checks=cfg.checks,
            status=str(chosen.get("status") or ""),
            escalated=escalated,
            full_tests=full_tests,
            escalation_reason=chosen.get("escalation_reason"),
            prerequisites=base_prereqs,
            base_prerequisites=base_prereqs,
        )
        decision = planning_scope.evaluate_scope(
            changeset,
            cfg,
            source,
            explicit_selection=explicit_sel,
            hygiene_config=hygiene_binding.model if hygiene_binding else None,
            sources_config=sources_binding.model if sources_binding else None,
            sources_identity=sources_binding.identity if sources_binding else None,
            config_path=selection_config_location,
            effective_profile_changed=profile_changed,
            tree_observation=tree_members,
        )
        if decision.check_scope != view.check_scope:
            raise error_type("decision_check_scope_mismatch")
        _verify_dependency_projection(
            plan,
            cfg,
            decision.active_edges,
            decision.effective_prerequisites,
            reason=chosen.get("escalation_reason"),
            error_type=error_type,
        )
        return
    # Partial policy availability: still verify every check family whose own
    # policy inputs were independently bound so an unrelated missing policy
    # cannot mask a contradiction in check_scope.
    can_partial_scope = (
        check_scope_allowed
        if check_scope_allowed is not None
        else (changeset.complete and view.has_explicit_scope)
    )
    if (
        can_partial_scope
        and view.has_explicit_scope
        and (hygiene_ready or sources_ready or profile_changed is not None)
    ):
        explicit_sel = planning_scope.Selection(
            changeset=changeset,
            tests=declared_tests,
            checks=cfg.checks,
            status=str(chosen.get("status") or ""),
            escalated=escalated,
            full_tests=full_tests,
            escalation_reason=chosen.get("escalation_reason"),
            prerequisites=base_prereqs,
            base_prerequisites=base_prereqs,
        )
        partial_scope = planning_scope.check_scope(
            explicit_sel,
            cfg,
            source,
            hygiene_config=hygiene_binding.model if hygiene_binding else None,
            sources_config=sources_binding.model if sources_binding else None,
            sources_identity=sources_binding.identity if sources_binding else None,
            config_path=selection_config_location,
            full=full_tests,
            effective_profile_changed=bool(profile_changed),
            tree_observation=tree_members,
        )
        view_by_name = {item["name"]: item for item in view.check_scope}
        for item in partial_scope:
            name = item.get("name")
            if name == cfg.framework:
                check_it = True
            elif name in _HYGIENE_CHECK_NAMES:
                check_it = bool(hygiene_ready)
            elif name == "source":
                check_it = bool(sources_ready)
            elif name in WORKFLOW_SCRIPT_CHECK_NAMES:
                check_it = profile_changed is not None
            else:
                check_it = True
            if check_it and view_by_name.get(name) != item:
                raise error_type("decision_check_scope_mismatch")
    active_checks = frozenset(
        item["name"]
        for item in view.check_scope[1:]
        if isinstance(item, Mapping) and item.get("status") in {"selected", "unknown"}
    )
    active_edges, effective_prereqs = dependency_contract.activate_edges(
        cfg.dependency_edges,
        declared_tests,
        active_checks,
        base_prereqs,
        configured_prerequisites=cfg.prerequisites,
    )
    _verify_dependency_projection(
        plan,
        cfg,
        active_edges,
        frozenset(effective_prereqs),
        reason=chosen.get("escalation_reason"),
        error_type=error_type,
    )


def _bind_replay_policies(
    inputs: Mapping[str, Any],
    source: Path,
    comparison: git_source.ChangeSet,
    *,
    error_type: type[ValueError],
) -> _ReplayPolicyState:
    """Bind hygiene, sources and effective_profile independently without short-circuiting."""
    policies: dict[str, Any] = {}
    slot_ready: dict[str, bool] = {"hygiene": True, "sources": True}
    first_reason: str | None = None
    for slot, binder in (
        ("hygiene", hygiene.bind_config),
        ("sources", sources.bind_config),
    ):
        if slot in inputs:
            policies[slot] = _replay_bound_config(
                inputs[slot],
                binder,
                source,
                comparison.root,
                error_type=error_type,
            )
            if policies[slot] is None:
                slot_ready[slot] = False
                if first_reason is None:
                    first_reason = "decision_config_unavailable"
        elif (source / f"ci-{slot}.toml").exists():
            slot_ready[slot] = False
            if first_reason is None:
                first_reason = "decision_config_unavailable"
    profile_changed = _replay_profile_changed(
        inputs.get("effective_profile"),
        source,
        comparison,
        error_type=error_type,
    )
    if profile_changed is None and first_reason is None:
        first_reason = "effective_profile_unavailable"
    return _ReplayPolicyState(
        policies=policies,
        profile_changed=profile_changed,
        reason=first_reason,
        hygiene_ready=slot_ready["hygiene"],
        sources_ready=slot_ready["sources"],
        profile_ready=profile_changed is not None,
    )


def _verify_replayed_decision(
    plan,
    chosen,
    comparison,
    source,
    selection_config,
    tree_members,
    *,
    tach_executable,
    tach_runner,
    error_type,
    handoff_sink,
):
    inputs = plan["inputs"]
    cfg = selection_config.model
    validate_consumer_config(chosen, cfg, error_type=error_type)
    pol_state = _bind_replay_policies(inputs, source, comparison, error_type=error_type)
    policies = pol_state.policies
    profile_changed = pol_state.profile_changed
    policy_reason = pol_state.reason
    hygiene_binding, sources_binding = policies.get("hygiene"), policies.get("sources")
    tach = inputs.get("tach")
    claims_native = (
        isinstance(tach, Mapping) and tach.get("graph_status") == "native_tach"
    )
    if policy_reason is not None:
        # Even when an unrelated policy slot is unavailable, verify independent
        # test selection (when graph/inputs allow), available CheckScope families,
        # and dependency obligations before returning unverifiable.
        if comparison.complete and chosen.get("status") != "blocked":
            try:
                replayed_sel = planning_scope.select(
                    comparison,
                    cfg,
                    root=source,
                    full=bool(chosen.get("full_tests")),
                    use_native_tach=claims_native,
                    tree_observation=tree_members,
                    tach_executable=tach_executable,
                    tach_runner=tach_runner,
                    _preview_dependencies=False,
                    _materialized_root=source
                    if comparison.execution_tree is not None
                    else None,
                )
            except planning_scope.SelectionError:
                replayed_sel = None
            if replayed_sel is not None:
                graph_ok = True
                if replayed_sel.impact_graph is not None:
                    if not claims_native:
                        graph_ok = False
                    else:
                        graph_reason = _verify_observed_graph(
                            tach, replayed_sel.impact_graph, error_type=error_type
                        )
                        _record_verification(
                            handoff_sink,
                            "tach_graph_verification",
                            "unverifiable" if graph_reason else "verified",
                            graph_reason,
                        )
                        graph_ok = graph_reason is None
                if graph_ok and (
                    replayed_sel.tests != tuple(chosen.get("tests") or ())
                    or replayed_sel.full_tests != bool(chosen.get("full_tests"))
                    or replayed_sel.escalated != bool(chosen.get("escalated"))
                    or replayed_sel.status != chosen.get("status")
                ):
                    raise error_type("tach_selection_mismatch")
        _verify_declared_obligations(
            plan,
            chosen,
            comparison,
            cfg,
            source,
            tree_members=tree_members,
            hygiene_binding=hygiene_binding,
            sources_binding=sources_binding,
            selection_config_location=selection_config.location.declared,
            profile_changed=profile_changed,
            verify_check_scope=False,
            hygiene_ready=pol_state.hygiene_ready,
            sources_ready=pol_state.sources_ready,
            check_scope_allowed=comparison.complete,
            error_type=error_type,
        )
        return policy_reason
    try:
        decision = planning_scope.evaluate_scope(
            comparison,
            cfg,
            source,
            full=bool(chosen.get("full_tests")),
            use_native_tach=claims_native,
            tree_observation=tree_members,
            hygiene_config=hygiene_binding.model if hygiene_binding else None,
            sources_config=sources_binding.model if sources_binding else None,
            sources_identity=sources_binding.identity if sources_binding else None,
            config_path=selection_config.location.declared,
            effective_profile_changed=bool(profile_changed),
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            _materialized_root=source
            if comparison.execution_tree is not None
            else None,
        )
    except planning_scope.SelectionError:
        _verify_declared_obligations(
            plan,
            chosen,
            comparison,
            cfg,
            source,
            tree_members=tree_members,
            hygiene_binding=hygiene_binding,
            sources_binding=sources_binding,
            selection_config_location=selection_config.location.declared,
            profile_changed=profile_changed,
            verify_check_scope=True,
            error_type=error_type,
        )
        return "selection_replay_failed"
    replayed = decision.selection
    if replayed.impact_graph is not None:
        graph_reason: str | None = None
        if not claims_native:
            graph_reason = "native_graph_not_bound"
        else:
            graph_reason = _verify_observed_graph(
                tach, replayed.impact_graph, error_type=error_type
            )
            _record_verification(
                handoff_sink,
                "tach_graph_verification",
                "unverifiable" if graph_reason else "verified",
                graph_reason,
            )
        if graph_reason is not None:
            # Graph proof is unavailable/unbound: do not force-equate conservatively
            # escalated tests against targeted tests, but still verify graph-independent
            # CheckScope, effective prerequisites, DATA/PASS edges and actions.
            _verify_declared_obligations(
                plan,
                chosen,
                comparison,
                cfg,
                source,
                tree_members=tree_members,
                hygiene_binding=hygiene_binding,
                sources_binding=sources_binding,
                selection_config_location=selection_config.location.declared,
                profile_changed=profile_changed,
                verify_check_scope=True,
                error_type=error_type,
            )
            return graph_reason
    else:
        _record_verification(
            handoff_sink,
            "tach_graph_verification",
            "not_applicable",
            "decision_graph_not_used",
        )
    _verify_decision_projection(plan, cfg, decision, error_type=error_type)
    return None


def _verify_decision_projection(plan, cfg, decision, *, error_type):
    chosen = plan["selection"]
    replayed = decision.selection
    if (
        replayed.tests != tuple(chosen.get("tests") or ())
        or replayed.full_tests != bool(chosen.get("full_tests"))
        or replayed.escalated != bool(chosen.get("escalated"))
        or replayed.status != chosen.get("status")
    ):
        raise error_type("tach_selection_mismatch")
    view = planning_view.read_plan_view(plan, error_type=error_type)
    if decision.check_scope != view.check_scope:
        raise error_type("decision_check_scope_mismatch")
    _verify_dependency_projection(
        plan,
        cfg,
        decision.active_edges,
        decision.effective_prerequisites,
        reason=replayed.escalation_reason,
        error_type=error_type,
    )


def _verify_observed_graph(tach, observed, *, error_type):
    if observed.status != "native_tach" or observed.native_exit_code != 0:
        if observed.native_tach_status in {
            "unavailable",
            "version_mismatch",
            "config_path_unsupported",
            "materialization_failed",
            "source_changed",
        }:
            return observed.reason or observed.native_tach_status
        raise error_type("tach_graph_observation_mismatch")
    if observed.graph_digest != tach.get("graph_digest"):
        raise error_type("tach_graph_digest_mismatch")
    if (
        tach.get("file_graph_digest") is not None
        and observed.file_graph_digest != tach["file_graph_digest"]
    ):
        raise error_type("tach_graph_digest_mismatch")
    return None


def _verify_partial_target_decision(
    plan: Mapping[str, Any],
    chosen: Mapping[str, Any],
    declared: git_source.ChangeSet,
    root: Path | str,
    *,
    require_full_inventory: bool = False,
    error_type: type[ValueError],
) -> None:
    """Verify full/escalated inventory, CheckScope and DATA/PASS edges from target Tree/Config.

    Used whenever independent Git diff is unavailable (e.g. shallow clone missing
    baseline) or the Plan self-declared incomplete while escalating, reusing the
    common Selection, CheckScope and dependency activation contracts.
    """
    if chosen.get("status") == "blocked":
        if chosen.get("tests"):
            raise error_type("tach_selection_mismatch")
        return
    inputs = plan.get("inputs") or {}
    cfg_input = inputs.get("config")
    if not isinstance(cfg_input, Mapping):
        return
    with ExitStack() as resources:
        source = Path(root)
        tree_members = None
        if tree := declared.execution_tree:
            if git_source.resolve_git_dir(root) is None:
                return
            tree_members = planning_scope.observe_tree_members(root, tree)
            if tree_members is None or tree_members.status != "complete":
                return
            try:
                source, _ = resources.enter_context(
                    git_source.materialized_tree(root, tree)
                )
            except (git_source.GitSourceError, OSError):
                return
        config_bound = _replay_bound_config(
            cfg_input,
            selection_config_mod.bind_config,
            source,
            root,
            error_type=error_type,
        )
        if config_bound is None:
            return
        cfg = config_bound.model
        validate_consumer_config(chosen, cfg, error_type=error_type)
        pol_state = _bind_replay_policies(
            inputs, source, declared, error_type=error_type
        )
        policies = pol_state.policies
        profile_changed = pol_state.profile_changed
        policy_reason = pol_state.reason
        hygiene_binding = policies.get("hygiene")
        sources_binding = policies.get("sources")
        policies_ready = policy_reason is None
        declared_tests: tuple[str, ...] = tuple(chosen.get("tests") or ())
        claims_escalated = bool(chosen.get("escalated") or chosen.get("full_tests"))
        if require_full_inventory or claims_escalated:
            replayed = planning_scope.select(
                declared,
                cfg,
                root=source,
                full=bool(chosen.get("full_tests")) or declared.complete,
                tree_observation=tree_members,
                _preview_dependencies=False,
            )
            if replayed.tests != declared_tests:
                raise error_type("tach_selection_mismatch")
            if not declared.complete:
                if (
                    replayed.status != chosen.get("status")
                    or replayed.escalated != bool(chosen.get("escalated"))
                    or replayed.full_tests != bool(chosen.get("full_tests"))
                ):
                    raise error_type("tach_selection_mismatch")
            elif chosen.get("status") != "escalated" or not chosen.get("escalated"):
                raise error_type("tach_selection_mismatch")
        else:
            if chosen.get("status") == "escalated":
                raise error_type("tach_selection_mismatch")
            if declared_tests:
                full_inv = set(
                    planning_scope.select(
                        declared,
                        cfg,
                        root=source,
                        full=True,
                        tree_observation=tree_members,
                        _preview_dependencies=False,
                    ).tests
                )
                test_data_outputs: list[str | Mapping[str, Any]] = []
                for edge in (plan.get("dependency_contract") or {}).get("edges", ()):
                    if (
                        isinstance(edge, Mapping)
                        and edge.get("dependency_kind") == "data"
                        and edge.get("consumer_ref") == {"kind": "tests"}
                    ):
                        out_ref = edge.get("output_ref")
                        if isinstance(out_ref, (str, Mapping)):
                            test_data_outputs.append(out_ref)
                lookup = (
                    planning_scope.pytest_source_lookup_from_members(tree_members)
                    if tree_members is not None
                    else planning_scope.pytest_source_lookup(source, None)
                )
                if cfg.framework == "pytest":
                    try:
                        intents = planning_scope.resolve_target_intents(
                            declared_tests,
                            lookup=lookup,
                            configured=True,
                            declared_outputs=test_data_outputs,
                        )
                    except planning_scope.SelectionError:
                        raise error_type("tach_selection_mismatch") from None
                    for intent in intents:
                        if intent.generated_origin is not None:
                            continue
                        if intent.raw_target in full_inv:
                            continue
                        if (
                            intent.intent_kind in {"file", "directory", "node"}
                            and intent.logical_path is not None
                            and lookup(intent.logical_path) is not None
                        ):
                            continue
                        raise error_type("tach_selection_mismatch")
                else:
                    for target in declared_tests:
                        if target in full_inv:
                            continue
                        rel_file = target.replace(".", "/") + ".py"
                        rel_pkg = target.replace(".", "/") + "/__init__.py"
                        if lookup(rel_file) == "file" or lookup(rel_pkg) == "file":
                            continue
                        if (
                            planning_scope._generated_match_for_path(
                                rel_file, test_data_outputs
                            )
                            is not None
                            or planning_scope._generated_match_for_path(
                                rel_pkg, test_data_outputs
                            )
                            is not None
                        ):
                            continue
                        raise error_type("tach_selection_mismatch")
        _verify_declared_obligations(
            plan,
            chosen,
            declared,
            cfg,
            source,
            tree_members=tree_members,
            hygiene_binding=hygiene_binding,
            sources_binding=sources_binding,
            selection_config_location=config_bound.location.declared,
            profile_changed=profile_changed,
            verify_check_scope=policies_ready
            and (declared.complete or require_full_inventory),
            hygiene_ready=pol_state.hygiene_ready,
            sources_ready=pol_state.sources_ready,
            check_scope_allowed=(declared.complete or require_full_inventory),
            error_type=error_type,
        )


def _verify_single_source_decision(
    plan: Mapping[str, Any],
    *,
    root: Path | str | None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _handoff_sink: dict[str, Any] | None = None,
) -> str:
    """Replay automatic decisions, or observe only the graph of a legacy Plan."""

    def decision(status, reason=None):
        return _record_verification(_handoff_sink, "decision", status, reason)

    git = plan.get("git") or {}
    chosen = plan.get("selection") or {}
    if git.get("snapshot") == "multi":
        return decision("not_applicable", "multi_ref")
    inputs = plan.get("inputs") or {}
    tach = inputs.get("tach")
    claims_native = (
        isinstance(tach, Mapping) and tach.get("graph_status") == "native_tach"
    )

    def unavailable(reason):
        if claims_native:
            _record_verification(
                _handoff_sink, "tach_graph_verification", "unverifiable", reason
            )
        return decision("unverifiable", reason)

    is_v2 = plan.get("schema_version") == PLAN_VERSION
    origin = chosen.get("decision_origin")
    automatic = is_v2 and origin == "automatic"
    declared: git_source.ChangeSet | None = None
    comparison: git_source.ChangeSet | None = None
    comp_unavailable: str | None = None

    if is_v2 and root is not None:
        declared = planning_view.read_changeset(plan, root, error_type=error_type)
        # Always attempt independent Git comparison regardless of self-declared
        # comparison_status / comparison_reason / baseline_status / escalated flags.
        comparison = _observe_plan_comparison(declared)
        claims_escalated = bool(chosen.get("escalated") or chosen.get("full_tests"))
        is_blocked = chosen.get("status") == "blocked"
        is_deleted_ref = (
            declared.ref_action == "delete" and declared.execution_tree is None
        )
        legacy_non_git_worktree = (
            not automatic
            and declared.snapshot == "worktree"
            and declared.execution_tree is None
            and git.get("comparison_status") is None
            and not git.get("comparison_reason")
            and git.get("baseline_status") is None
        )
        git_free_no_baseline = (
            declared.base_commit is None
            and git.get("comparison_status") == "complete"
            and not git.get("comparison_reason")
            and git.get("baseline_status") != "unknown"
            and not chosen.get("tests")
            and chosen.get("status") in {"no_tests", "no_changes"}
        )
        if comparison is not None and comparison.complete:
            comp_unavailable = _check_declared_comparison(
                declared,
                comparison,
                error_type=error_type,
                check_deleted_paths=origin != "explicit",
            )
            if not declared.complete and origin != "explicit":
                if is_blocked or is_deleted_ref:
                    if chosen.get("tests"):
                        raise error_type("tach_selection_mismatch")
                elif claims_escalated:
                    _verify_partial_target_decision(
                        plan,
                        chosen,
                        declared,
                        root,
                        require_full_inventory=True,
                        error_type=error_type,
                    )
                else:
                    raise error_type("comparison_scope_mismatch")
        elif origin != "explicit":
            if declared.complete:
                comp_unavailable = "comparison_scope_unreadable"
                if automatic:
                    _verify_partial_target_decision(
                        plan,
                        chosen,
                        declared,
                        root,
                        require_full_inventory=claims_escalated,
                        error_type=error_type,
                    )
            else:
                if is_blocked or is_deleted_ref:
                    if chosen.get("tests"):
                        raise error_type("tach_selection_mismatch")
                elif claims_escalated:
                    _verify_partial_target_decision(
                        plan,
                        chosen,
                        declared,
                        root,
                        require_full_inventory=True,
                        error_type=error_type,
                    )
                elif legacy_non_git_worktree:
                    pass
                elif not git_free_no_baseline:
                    raise error_type("comparison_scope_mismatch")
                elif automatic:
                    _verify_partial_target_decision(
                        plan,
                        chosen,
                        declared,
                        root,
                        require_full_inventory=False,
                        error_type=error_type,
                    )

    if not automatic:
        has_targets = bool(chosen.get("tests"))
        if origin == "explicit":
            return decision("unverifiable", "explicit_selection_unbound")
        if not claims_native or not isinstance(tach, Mapping):
            if has_targets and not chosen.get("full_tests"):
                return decision("unverifiable", "native_graph_not_bound")
            return decision("not_applicable", "no_automatic_replay_obligation")
        if root is None:
            return unavailable("root_unavailable")
        if declared is None:
            declared = planning_view.read_changeset(plan, root, error_type=error_type)
        observed = planning_scope.observe_tach_impact_graph(
            root,
            tach.get("path") or "tach.toml",
            src_root=chosen.get("src_root", "src"),
            tree=declared.execution_tree,
            tests_dir=chosen.get("tests_dir", "tests"),
            use_native_cli=True,
            tach_executable=tach_executable,
            runner=tach_runner,
        )
        reason = _verify_observed_graph(tach, observed, error_type=error_type)
        _record_verification(
            _handoff_sink,
            "tach_graph_verification",
            "unverifiable" if reason else "verified",
            reason or "graph_only",
        )
        return decision("unverifiable", reason or "graph_only")

    if root is None:
        return unavailable("root_unavailable")
    assert declared is not None
    if not declared.complete:
        return unavailable("changeset_incomplete")
    if (
        comp_unavailable is not None
        and comp_unavailable != "deleted_paths_unverifiable"
    ):
        return unavailable(comp_unavailable)
    assert comparison is not None

    with ExitStack() as resources:
        source = Path(root)
        tree_members = None
        if tree := comparison.execution_tree:
            try:
                source, _ = resources.enter_context(
                    git_source.materialized_tree(root, tree)
                )
            except (git_source.GitSourceError, OSError):
                return unavailable("tach_tree_materialization_failed")
            tree_members = planning_scope.observe_tree_members(root, tree)
            if tree_members is None or tree_members.status != "complete":
                return unavailable("pytest_target_tree_unavailable")
        config_bound = _replay_bound_config(
            inputs.get("config"),
            selection_config_mod.bind_config,
            source,
            root,
            error_type=error_type,
        )
        if config_bound is None:
            return unavailable("selection_config_unavailable")
        reason = _verify_replayed_decision(
            plan,
            chosen,
            comparison,
            source,
            config_bound,
            tree_members,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            error_type=error_type,
            handoff_sink=_handoff_sink,
        )
        if reason is not None:
            return decision("unverifiable", reason)
        if comp_unavailable is not None:
            return decision("unverifiable", comp_unavailable)
        return decision("verified", None)


def validate_plan(
    value: Any,
    *,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
    _handoff_sink: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strong fail-closed Plan validation shared by CLI, Python and Dagger entries."""
    if not isinstance(value, dict) or value.get("kind") != PLAN_KIND:
        raise error_type("plan_invalid")
    version = value.get("schema_version")
    if type(version) is not int or version not in {1, PLAN_VERSION}:
        raise error_type("plan_schema_unsupported")
    chosen, git = value.get("selection"), value.get("git")
    if not isinstance(chosen, dict) or not isinstance(git, dict):
        raise error_type("plan_invalid")
    tests = chosen.get("tests")
    if not isinstance(tests, list) or any(not isinstance(t, str) for t in tests):
        raise error_type("tests_invalid")
    framework = chosen.get("framework", "unittest")
    if not isinstance(framework, str) or framework not in {"pytest", "unittest"}:
        raise error_type("framework_invalid")
    _validate_consumer_fields(value, chosen, git, error_type=error_type)
    if version == PLAN_VERSION:
        _validate_workflow_config_snapshot(value, chosen, error_type=error_type)
    if "expected_checks" in value:
        if version != PLAN_VERSION:
            raise error_type("expected_checks_requires_plan_v2")
        _validate_expected_block(
            value["expected_checks"],
            git,
            value,
            root=root,
            materialized_sources=materialized_sources,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            error_type=error_type,
            _handoff_sink=_handoff_sink,
        )
    contract = value.get("dependency_contract")
    if version == 1:
        if "dependency_contract" in value:
            raise error_type("dependency_contract_requires_plan_v2")
    else:
        if not isinstance(contract, dict):
            raise error_type("dependency_contract_missing")
        dep_version = contract.get("schema_version")
        if (
            type(dep_version) is not int
            or dep_version not in dependency_contract.SUPPORTED_DEPENDENCY_VERSIONS
        ):
            raise error_type("dependency_schema_unsupported")
        names = chosen.get("prerequisites", [])
        if (
            not isinstance(names, list)
            or any(not isinstance(n, str) or not n for n in names)
            or len(set(names)) != len(names)
        ):
            raise error_type("dependency_prerequisites_invalid")
        actions = value.get("prerequisite_actions", {})
        if not isinstance(actions, dict):
            raise error_type("dependency_actions_invalid")
        generator = value.get("generator")
        if not isinstance(generator, dict):
            raise error_type("dependency_binding_invalid")
        if dep_version == 1:
            _validate_dependency_v1(
                contract, names, actions, generator, error_type=error_type
            )
        else:
            _validate_dependency_v2(
                value, contract, names, actions, generator, error_type=error_type
            )
    _verify_single_source_decision(
        value,
        root=root,
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        error_type=error_type,
        _handoff_sink=_handoff_sink,
    )
    return value


def verify_plan_projection(
    plan: Any,
    *,
    root: Path | str | None = None,
    materialized_sources: Mapping[Any, Any] | None = None,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    error_type: type[ValueError] = PlanVerificationError,
) -> dict[str, Any]:
    """Run independent strong Plan, Expected and per-Ref handoff verification."""
    handoff_sink: dict[str, Any] = {}
    validated = validate_plan(
        plan,
        root=root,
        materialized_sources=materialized_sources,
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        error_type=error_type,
        _handoff_sink=handoff_sink,
    )
    view = planning_view.read_plan_view(validated, error_type=error_type)
    handoff = (
        handoff_sink["result"]
        if "result" in handoff_sink
        else verify_per_ref_source_handoff(
            validated,
            root=root,
            materialized_sources=materialized_sources,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            error_type=error_type,
        )
    )
    decision = handoff_sink["decision"]
    proof = decision if decision["status"] != "not_applicable" else handoff
    if (
        proof is handoff
        and handoff.get("status") == "verified"
        and handoff.get("axes", {}).get("git_comparison") == "unverifiable"
    ):
        proof = {"status": "unverifiable", "reason": "per_ref_comparison_unverifiable"}
    return {
        "status": proof.get("status", "unknown"),
        "reason": proof.get("reason"),
        "plan_schema_version": view.schema_version,
        "scope_source": view.scope_source,
        "per_ref_handoff": handoff,
        "tach_graph_verification": handoff_sink.get(
            "tach_graph_verification", {"status": "not_applicable", "reason": None}
        ),
    }
