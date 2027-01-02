"""Pre-execution to historical Native Result input equivalence (IP08.R3).

Evaluates **only single-Result factual input equivalence**
(``comparison_scope="single_native_result"``) with explicit per-dimension
statuses (``equal``, ``different``, ``unexamined``, ``not_required``).

This module never imports Host execution dispatchers, never performs Check
satisfaction, never inspects issuer trust, and never grants T2 reuse trust.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from . import check_contract

EQUIVALENCE_DIMENSION_STATUSES = frozenset(
    {"equal", "different", "unexamined", "not_required"}
)
EQUIVALENCE_DIMENSIONS = (
    "pre_execution_proof",
    "historical_result",
    "check_identity",
    "historical_source_scope",
    "source_content",
    "target_tree",
    "baseline",
    "rule",
    "profile",
    "environment",
    "prerequisite_artifacts",
    "tool_identity",
    "requirement_match",
)
_CLOSED_SOURCE_SCOPES = frozenset({"check_input_closure", "full_input_closure"})
_BASELINE_KEYS = (
    "base_commit",
    "base_tree",
    "baseline_status",
    "ref_action",
    "head_commit",
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _initial_dimensions() -> dict[str, str]:
    return {name: "unexamined" for name in EQUIVALENCE_DIMENSIONS}


def _result_payload(
    *,
    equivalent: bool,
    reason: str | None,
    mismatch_reasons: list[str],
    dimensions: dict[str, str],
    matched_requirement_id: str | None,
    closure_digest: Any,
) -> dict[str, Any]:
    return {
        "comparison_scope": "single_native_result",
        "equivalent": equivalent,
        "single_result_inputs_equivalent": equivalent,
        "matched_requirement_id": matched_requirement_id if equivalent else None,
        "whole_check_reuse_admitted": False,
        "check_satisfaction_evaluated": False,
        "reason": reason,
        "mismatch_reasons": list(mismatch_reasons),
        "dimensions": dict(dimensions),
        "closure_digest": closure_digest,
        "trusted": False,
        "admission_status": "not_evaluated",
    }


def compare_pre_execution_to_historical_result(
    pre_proof: Any, historical_result: Any
) -> dict[str, Any]:
    """Compare a P0 pre-execution proof to one historical Native Result's inputs.

    Records explicit per-dimension facts (``equal`` / ``different`` /
    ``unexamined`` / ``not_required``) so callers never infer unexamined
    dimensions as equal from the absence of a specific mismatch reason.
    """
    dimensions = _initial_dimensions()
    closure_digest = (
        pre_proof.get("closure_digest") if isinstance(pre_proof, Mapping) else None
    )

    if (
        not isinstance(pre_proof, Mapping)
        or pre_proof.get("phase") != "pre_execution"
        or pre_proof.get("execution_started") is not False
        or pre_proof.get("status") != "verified_candidate_inputs"
    ):
        dimensions["pre_execution_proof"] = "different"
        return _result_payload(
            equivalent=False,
            reason="pre_execution_source_unverified",
            mismatch_reasons=["pre_execution_source_unverified"],
            dimensions=dimensions,
            matched_requirement_id=None,
            closure_digest=closure_digest,
        )
    pre_src = pre_proof.get("source_ref")
    try:
        check_contract.validate_source_ref(pre_src)
    except check_contract.CheckContractError:
        dimensions["pre_execution_proof"] = "different"
        return _result_payload(
            equivalent=False,
            reason="pre_execution_source_unverified",
            mismatch_reasons=["pre_execution_source_unverified"],
            dimensions=dimensions,
            matched_requirement_id=None,
            closure_digest=closure_digest,
        )
    assert isinstance(pre_src, Mapping)
    if (
        pre_src["scope_kind"] not in _CLOSED_SOURCE_SCOPES
        or pre_src["binding_status"] != "content_digest"
    ):
        dimensions["pre_execution_proof"] = "different"
        return _result_payload(
            equivalent=False,
            reason="pre_execution_source_unverified",
            mismatch_reasons=["pre_execution_source_unverified"],
            dimensions=dimensions,
            matched_requirement_id=None,
            closure_digest=closure_digest,
        )
    dimensions["pre_execution_proof"] = "equal"

    try:
        check_contract.validate_result(historical_result)
    except check_contract.CheckContractError:
        dimensions["historical_result"] = "different"
        return _result_payload(
            equivalent=False,
            reason="historical_result_invalid",
            mismatch_reasons=["historical_result_invalid"],
            dimensions=dimensions,
            matched_requirement_id=None,
            closure_digest=closure_digest,
        )
    assert isinstance(historical_result, Mapping)
    dimensions["historical_result"] = "equal"

    mismatch_reasons: list[str] = []

    def record_mismatch(code: str) -> None:
        if code not in mismatch_reasons:
            mismatch_reasons.append(code)

    hist_check = historical_result["check"]
    if hist_check.get("check_id") != pre_proof.get("check_id") or hist_check.get(
        "definition_version"
    ) != pre_proof.get("definition_version"):
        dimensions["check_identity"] = "different"
        record_mismatch("check_identity_mismatch")
    else:
        dimensions["check_identity"] = "equal"

    hist_src = historical_result["source_ref"]
    if hist_src.get("scope_kind") not in _CLOSED_SOURCE_SCOPES or hist_src.get(
        "binding_status"
    ) not in {"content_digest", "byte_tree"}:
        dimensions["historical_source_scope"] = "different"
        record_mismatch("historical_source_scope_insufficient")
    else:
        dimensions["historical_source_scope"] = "equal"

    if hist_src.get("content_digest") != pre_src.get("content_digest") or hist_src.get(
        "verified_input_scope"
    ) != pre_src.get("verified_input_scope"):
        dimensions["source_content"] = "different"
        record_mismatch("source_content_mismatch")
    else:
        dimensions["source_content"] = "equal"

    if (
        pre_src.get("declared_target_tree") is not None
        and hist_src.get("declared_target_tree") is not None
    ):
        if hist_src["declared_target_tree"] != pre_src["declared_target_tree"]:
            dimensions["target_tree"] = "different"
            record_mismatch("target_tree_mismatch")
        else:
            dimensions["target_tree"] = "equal"
    else:
        dimensions["target_tree"] = "not_required"

    pre_base = pre_proof.get("baseline_ref")
    hist_base = historical_result.get("baseline_ref")
    if pre_base is None and hist_base is None:
        dimensions["baseline"] = "not_required"
    elif (
        not isinstance(pre_base, Mapping)
        or not isinstance(hist_base, Mapping)
        or any(hist_base.get(key) != pre_base.get(key) for key in _BASELINE_KEYS)
    ):
        dimensions["baseline"] = "different"
        record_mismatch("baseline_mismatch")
    else:
        dimensions["baseline"] = "equal"

    if (
        pre_proof.get("rule_ref") is None
        or hist_check.get("rule_ref") != pre_proof["rule_ref"]
    ):
        dimensions["rule"] = "different"
        record_mismatch("rule_mismatch")
    else:
        dimensions["rule"] = "equal"

    if pre_proof.get("profile_ref") is None:
        dimensions["profile"] = "not_required"
    elif hist_check.get("profile_ref") != pre_proof["profile_ref"]:
        dimensions["profile"] = "different"
        record_mismatch("profile_mismatch")
    else:
        dimensions["profile"] = "equal"

    if pre_proof.get("check_name") == "whitespace":
        pre_env = pre_proof.get("environment_inputs")
        hist_env = (historical_result.get("evidence") or {}).get(
            "git_whitespace_config"
        )
        if (
            not isinstance(pre_env, Mapping)
            or not isinstance(hist_env, Mapping)
            or hist_env != pre_env
        ):
            dimensions["environment"] = "different"
            record_mismatch("whitespace_config_mismatch")
        else:
            dimensions["environment"] = "equal"
    else:
        dimensions["environment"] = "not_required"

    pre_gen = [
        ref
        for entry in (pre_proof.get("prerequisite_inputs") or ())
        if isinstance(entry, Mapping)
        for ref in (entry.get("generated_input_refs") or ())
    ]
    hist_gen = [
        ref
        for ref in (historical_result.get("input_refs") or ())
        if isinstance(ref, Mapping) and ref.get("kind") == "generated_input"
    ]
    if not pre_gen and not hist_gen:
        dimensions["prerequisite_artifacts"] = "not_required"
    elif sorted(pre_gen, key=_canonical_json) != sorted(hist_gen, key=_canonical_json):
        dimensions["prerequisite_artifacts"] = "different"
        record_mismatch("prerequisite_artifact_mismatch")
    else:
        dimensions["prerequisite_artifacts"] = "equal"

    tool_reqs = pre_proof.get("tool_identities")
    if isinstance(tool_reqs, list) and tool_reqs:
        result_tool = historical_result.get("tool")
        if not isinstance(result_tool, Mapping):
            dimensions["tool_identity"] = "different"
            record_mismatch("tool_mismatch")
        else:
            matched_pre = False
            for req_dict in tool_reqs:
                if not isinstance(req_dict, Mapping):
                    continue
                for alt in req_dict.get("alternatives") or ():
                    if not isinstance(alt, Mapping):
                        continue
                    if (
                        result_tool.get("access_id") == alt.get("access_id")
                        and result_tool.get("authority") == alt.get("authority")
                        and result_tool.get("tool_id") == alt.get("tool_id")
                        and result_tool.get("tool_id_source")
                        == alt.get("tool_id_source")
                        and not any(
                            alt.get(k) is not None and result_tool.get(k) != alt.get(k)
                            for k in ("version", "artifact_sha256")
                        )
                    ):
                        matched_pre = True
                        break
                if matched_pre:
                    break
            if matched_pre:
                dimensions["tool_identity"] = "equal"
            else:
                dimensions["tool_identity"] = "different"
                record_mismatch("tool_mismatch")
    else:
        dimensions["tool_identity"] = "not_required"

    definition = check_contract.definition_for(pre_proof.get("check_name"))
    matched_req_id: str | None = None
    if definition is not None and definition.tool_requirements:
        active_reqs = check_contract._active_requirements(
            definition, rule=pre_proof.get("rule_ref")
        )
        matched_req_id = next(
            (
                req.requirement_id
                for req in active_reqs
                if check_contract._result_matches_requirement(req, historical_result)
            ),
            None,
        )
        if matched_req_id is None:
            dimensions["requirement_match"] = "different"
            record_mismatch("tool_mismatch")
        else:
            dimensions["requirement_match"] = "equal"
    else:
        dimensions["requirement_match"] = "not_required"

    if mismatch_reasons:
        return _result_payload(
            equivalent=False,
            reason=mismatch_reasons[0],
            mismatch_reasons=mismatch_reasons,
            dimensions=dimensions,
            matched_requirement_id=None,
            closure_digest=closure_digest,
        )

    return _result_payload(
        equivalent=True,
        reason=None,
        mismatch_reasons=[],
        dimensions=dimensions,
        matched_requirement_id=matched_req_id,
        closure_digest=closure_digest,
    )


def _aggregate_dimension_status(statuses: Sequence[str]) -> str:
    if not statuses:
        return "unexamined"
    normalized = [
        item if item in EQUIVALENCE_DIMENSION_STATUSES else "unexamined"
        for item in statuses
    ]
    if "different" in normalized:
        return "different"
    if "unexamined" in normalized:
        return "unexamined"
    if "equal" in normalized:
        return "equal"
    return "not_required"


def project_equivalence_basis(
    pre_proof: Mapping[str, Any],
    comparisons: Sequence[Mapping[str, Any]],
    *,
    origin_authenticated: bool = False,
) -> dict[str, Any]:
    """Project explicit compared per-dimension facts into an equivalence basis.

    Never infers ``equal`` for a dimension that was ``unexamined`` or missing
    from a comparison payload.
    """
    source = pre_proof.get("source_ref") if isinstance(pre_proof, Mapping) else None
    source_map = source if isinstance(source, Mapping) else {}
    dimension_summary: dict[str, str] = {}
    for name in EQUIVALENCE_DIMENSIONS:
        values: list[str] = []
        for item in comparisons:
            dims = item.get("dimensions") if isinstance(item, Mapping) else None
            if isinstance(dims, Mapping) and isinstance(dims.get(name), str):
                values.append(dims[name])
            else:
                values.append("unexamined")
        dimension_summary[name] = _aggregate_dimension_status(values)

    reasons: list[str] = []
    for item in comparisons:
        if not isinstance(item, Mapping):
            continue
        item_reasons = item.get("mismatch_reasons")
        if isinstance(item_reasons, list) and item_reasons:
            for code in item_reasons:
                if isinstance(code, str) and code and code not in reasons:
                    reasons.append(code)
        else:
            code = item.get("reason")
            if isinstance(code, str) and code and code not in reasons:
                reasons.append(code)

    verified = bool(comparisons) and all(
        isinstance(item, Mapping) and item.get("equivalent") is True
        for item in comparisons
    )
    return {
        "verified": verified,
        "requires_baseline": (
            pre_proof.get("baseline_ref") is not None
            if isinstance(pre_proof, Mapping)
            else False
        ),
        "closed_source_scope_kind": source_map.get("scope_kind"),
        "dimensions": dimension_summary,
        "raw_native_source_digest_equal": dimension_summary["source_content"]
        == "equal",
        "raw_native_rule_and_profile_equal": (
            dimension_summary["rule"] == "equal"
            and dimension_summary["profile"] in {"equal", "not_required"}
        ),
        "origin_authenticated": bool(origin_authenticated),
        "closure_digest": (
            pre_proof.get("closure_digest") if isinstance(pre_proof, Mapping) else None
        ),
        "comparison_reasons": reasons,
    }
