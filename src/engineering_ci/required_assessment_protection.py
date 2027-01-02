"""#61 G3/R3 server-side Required Assessment Context observation.

Read-only inspection of **branch-applicable** Rules and Branch Protection for
the stable Required Assessment Check name published by #61 R2/G2. Separates
**visibility**, **configuration**, and **enforcement probe** (always
``not_performed`` here).

Primary source: ``GET .../rules/branches/{branch}`` (effective active rules for
the queried branch, paginated). Repository Ruleset list/detail is supplemental
evidence for disabled/evaluate misconfiguration signals only.

This module does **not**:

- mutate Rulesets, Branch Protection, Apps, bypasses or permissions;
- publish the Required Assessment Check (#61 R2/G2);
- re-run Assessment (#61 R1) or authorize Release (#61 R4/R5);
- treat Workflow PASS or configuration presence as push-rejection proof.
"""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import quote

from .github_cli import ApiError, GitHub
from .providers.github import attempts as github_attempts
from .required_assessment_check import CHECK_NAME

PROTECTION_KIND = "engineering-ci-required-assessment-protection"
PROTECTION_VERSION = 2
VISIBILITY_STATUSES = frozenset({"readable", "absent", "forbidden", "error"})
ENFORCEMENT_STATUSES = frozenset(
    {"configured", "absent", "not_verified", "misconfigured"}
)
PROBE_STATUSES = frozenset({"not_performed"})
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_PAGES = 20
_PER_PAGE = 100


class RequiredAssessmentProtectionError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _digest(value):
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )


def _text(value, code):
    if not isinstance(value, str) or not value.strip():
        raise RequiredAssessmentProtectionError(code)
    return value


def _get(github, path):
    try:
        return "ok", github(path)
    except ApiError as error:
        if error.status == 404:
            return "absent", None
        if error.status in {401, 403}:
            return "forbidden", None
        return "error", {"status": error.status}


def _inspect_list(value, path, invalid_items, unparsed_paths):
    """Return ``value`` as a list while recording malformed non-list payloads."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    invalid_items.append(
        {
            "path": path,
            "reason": "expected_list",
            "observed_type": type(value).__name__,
        }
    )
    if path not in unparsed_paths:
        unparsed_paths.append(path)
    return []


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return []


class _ProtectionPageStop(Exception):
    def __init__(self, status, page):
        self.status = status
        self.page = page
        super().__init__(status)


def _paginate(github, base_path, *, per_page=_PER_PAGE, max_pages=_MAX_PAGES):
    """Fetch all pages for a list endpoint.

    Returns ``(visibility, items, complete)``. Incomplete pagination or a
    mid-stream read failure never claims a negative configuration proof.
    """
    collected = []
    page_counter = 0

    def fetch_page(page_path):
        nonlocal page_counter
        page_counter += 1
        status, payload = _get(github, page_path)
        if status != "ok":
            raise _ProtectionPageStop(status, page_counter)
        if not isinstance(payload, list):
            raise _ProtectionPageStop("error", page_counter)
        collected.extend(payload)
        return payload

    try:
        paginated = github_attempts.paginate_provider_list(
            fetch_page,
            base_path,
            items_key=None,
            per_page=per_page,
            max_pages=max_pages,
            track_total_count=False,
            strict_limit=False,
        )
    except _ProtectionPageStop as stop:
        if stop.page == 1:
            return stop.status, [], False
        return "error", collected, False
    except github_attempts.AttemptProviderError:
        return "error", collected, False
    return "ok", list(paginated.items), paginated.complete


def _required_check(context, app_id, strict):
    if not isinstance(context, str) or not context:
        return None
    pinned = type(app_id) is int and app_id > 0
    return {
        "context": context,
        "source_app_id": app_id if pinned else None,
        "source_app_status": (
            "pinned"
            if pinned
            else "unpinned"
            if app_id is None or type(app_id) is int and app_id == -1
            else "unknown"
        ),
        "strict": strict if type(strict) is bool else None,
    }


def _record_invalid(invalid_items, unparsed_paths, path, reason, value=None):
    entry = {"path": path, "reason": reason}
    if value is not None:
        entry["observed_type"] = type(value).__name__
    invalid_items.append(entry)
    if path not in unparsed_paths:
        unparsed_paths.append(path)


def _checks_from_status_check_rule(
    rule, *, path="rule", invalid_items=None, unparsed_paths=None
):
    inv = invalid_items if invalid_items is not None else []
    unp = unparsed_paths if unparsed_paths is not None else []
    if not isinstance(rule, dict):
        _record_invalid(inv, unp, path, "expected_object", rule)
        return []
    rule_type = rule.get("type")
    if not isinstance(rule_type, str) or not rule_type.strip():
        _record_invalid(
            inv,
            unp,
            f"{path}.type",
            "missing_rule_type" if rule_type is None else "expected_string",
            rule_type,
        )
        return []
    if rule_type != "required_status_checks":
        return []
    if "parameters" not in rule or rule.get("parameters") is None:
        _record_invalid(
            inv,
            unp,
            f"{path}.parameters",
            "missing_parameters",
            rule.get("parameters"),
        )
        return []
    raw_parameters = rule["parameters"]
    if not isinstance(raw_parameters, dict):
        _record_invalid(
            inv, unp, f"{path}.parameters", "expected_object", raw_parameters
        )
        return []
    if (
        "required_status_checks" not in raw_parameters
        or raw_parameters.get("required_status_checks") is None
    ):
        _record_invalid(
            inv,
            unp,
            f"{path}.parameters.required_status_checks",
            "missing_required_status_checks",
            raw_parameters.get("required_status_checks"),
        )
        return []
    checks = []
    strict = raw_parameters.get("strict_required_status_checks_policy")
    raw_checks = _inspect_list(
        raw_parameters.get("required_status_checks"),
        f"{path}.parameters.required_status_checks",
        inv,
        unp,
    )
    for idx, item in enumerate(raw_checks):
        item_path = f"{path}.parameters.required_status_checks[{idx}]"
        if isinstance(item, dict):
            check = _required_check(
                item.get("context"), item.get("integration_id"), strict
            )
        else:
            check = _required_check(item, None, strict)
        if check is None:
            _record_invalid(inv, unp, item_path, "invalid_status_check_entry", item)
        else:
            checks.append(check)
    return checks


def _checks_from_branch_rules(
    rules, *, path="branch_rules", invalid_items=None, unparsed_paths=None
):
    inv = invalid_items if invalid_items is not None else []
    unp = unparsed_paths if unparsed_paths is not None else []
    if rules is None:
        _record_invalid(inv, unp, path, "missing_rules_list", rules)
        return []
    items = _inspect_list(rules, path, inv, unp)
    checks = []
    for idx, rule in enumerate(items):
        checks.extend(
            _checks_from_status_check_rule(
                rule,
                path=f"{path}[{idx}]",
                invalid_items=inv,
                unparsed_paths=unp,
            )
        )
    return checks


def _context_names_from_ruleset_detail(
    detail, *, path="ruleset", invalid_items=None, unparsed_paths=None
):
    if not isinstance(detail, dict):
        if invalid_items is not None and unparsed_paths is not None:
            _record_invalid(
                invalid_items, unparsed_paths, path, "expected_object", detail
            )
        return []
    return [
        check["context"]
        for check in _checks_from_branch_rules(
            detail.get("rules"),
            path=f"{path}.rules",
            invalid_items=invalid_items,
            unparsed_paths=unparsed_paths,
        )
    ]


def _checks_from_branch_protection(
    payload, *, path="branch_protection", invalid_items=None, unparsed_paths=None
):
    inv = invalid_items if invalid_items is not None else []
    unp = unparsed_paths if unparsed_paths is not None else []
    checks = []
    if not isinstance(payload, dict):
        _record_invalid(inv, unp, path, "expected_object", payload)
        return checks
    status_checks = payload.get("required_status_checks")
    if status_checks is None:
        return checks
    if not isinstance(status_checks, dict):
        _record_invalid(
            inv, unp, f"{path}.required_status_checks", "expected_object", status_checks
        )
        return checks
    has_checks = "checks" in status_checks and status_checks.get("checks") is not None
    has_contexts = (
        "contexts" in status_checks and status_checks.get("contexts") is not None
    )
    if not has_checks and not has_contexts:
        _record_invalid(
            inv,
            unp,
            f"{path}.required_status_checks",
            "missing_required_status_checks",
            status_checks,
        )
        return checks
    strict = status_checks.get("strict")
    raw_typed = _inspect_list(
        status_checks.get("checks"),
        f"{path}.required_status_checks.checks",
        inv,
        unp,
    )
    for idx, item in enumerate(raw_typed):
        item_path = f"{path}.required_status_checks.checks[{idx}]"
        if not isinstance(item, dict):
            _record_invalid(inv, unp, item_path, "expected_object", item)
            continue
        check = _required_check(item.get("context"), item.get("app_id"), strict)
        if check is None:
            _record_invalid(inv, unp, item_path, "invalid_status_check_entry", item)
        else:
            checks.append(check)
    # GitHub also lists typed entries in the legacy contexts array.
    typed_names = {check["context"] for check in checks}
    raw_contexts = _inspect_list(
        status_checks.get("contexts"),
        f"{path}.required_status_checks.contexts",
        inv,
        unp,
    )
    for idx, context in enumerate(raw_contexts):
        ctx_path = f"{path}.required_status_checks.contexts[{idx}]"
        if not isinstance(context, str) or not context:
            _record_invalid(inv, unp, ctx_path, "invalid_context_name", context)
            continue
        if context not in typed_names:
            check = _required_check(context, None, strict)
            if check is not None:
                checks.append(check)
    return checks


def _collect_source_app_facts(checks, expected_app_id):
    """Preserve every source-app fact and conflict before synthesizing status."""
    matched = []
    mismatched = []
    unpinned = []
    unknown = []
    for item in checks:
        status = item.get("source_app_status")
        if expected_app_id is None:
            unknown.append(dict(item))
        elif status == "unpinned":
            unpinned.append(dict(item))
        elif status == "pinned":
            if item.get("source_app_id") == expected_app_id:
                matched.append(dict(item))
            else:
                mismatched.append(dict(item))
        else:
            unknown.append(dict(item))

    if not checks or expected_app_id is None:
        overall = "not_verified"
    elif unpinned:
        overall = "unpinned"
    elif mismatched:
        overall = "mismatch"
    elif unknown:
        overall = "not_verified"
    else:
        overall = "matched"

    conflicts = []
    for item in unpinned:
        conflicts.append({"kind": "unpinned", **item})
    for item in mismatched:
        conflicts.append({"kind": "mismatch", **item})
    return {
        "expected_source_app_id": expected_app_id,
        "status": overall,
        "matched": matched,
        "mismatched": mismatched,
        "unpinned": unpinned,
        "unknown": unknown,
        "conflicts": conflicts,
    }


def _match_source_app(checks, expected_app_id):
    return _collect_source_app_facts(checks, expected_app_id)["status"]


def _branch_ref_applicability(
    conditions, branch, *, path="conditions", invalid_items=None, unparsed_paths=None
):
    """Classify Ruleset ref conditions against ``branch`` without a full engine.

    Returns ``applicable``, ``not_applicable``, or ``unknown``. Only exact
    ``refs/heads/{branch}`` includes (no wildcards / tilde aliases) prove
    applicability. Patterned includes stay ``unknown`` so they never drive
    branch ``misconfigured`` alone. Malformed payloads are recorded rather than
    silently collapsed to empty.
    """
    inv = invalid_items if invalid_items is not None else []
    unp = unparsed_paths if unparsed_paths is not None else []
    if conditions is None:
        return "unknown"
    if not isinstance(conditions, dict):
        _record_invalid(inv, unp, path, "expected_object", conditions)
        return "unknown"
    ref_name = conditions.get("ref_name")
    if ref_name is None:
        return "unknown"
    if not isinstance(ref_name, dict):
        _record_invalid(inv, unp, f"{path}.ref_name", "expected_object", ref_name)
        return "unknown"
    include = _inspect_list(
        ref_name.get("include"), f"{path}.ref_name.include", inv, unp
    )
    exclude = _inspect_list(
        ref_name.get("exclude"), f"{path}.ref_name.exclude", inv, unp
    )
    if not include:
        return "unknown"
    target = f"refs/heads/{branch}"
    if any(not isinstance(item, str) for item in include + exclude):
        _record_invalid(inv, unp, f"{path}.ref_name", "non_string_ref_pattern")
        return "unknown"
    if any(("*" in item) or item.startswith("~") for item in include + exclude):
        return "unknown"
    if target in exclude:
        return "not_applicable"
    if target in include:
        return "applicable"
    return "not_applicable"


def parse_ruleset_observation(
    *,
    branch,
    check_name=CHECK_NAME,
    expected_source_app_id=None,
    branch_rules=None,
    branch_rules_visibility="readable",
    branch_rules_complete=True,
    branch_protection=None,
    branch_protection_visibility="absent",
    rulesets=None,
    rulesets_visibility="readable",
    rulesets_complete=True,
    ruleset_errors=(),
):
    """Parse provider branch rules, rulesets, and classic protection without silent loss.

    Early read-only interface (#189 G3/R3, consumed by #187 R3/R4): preserves
    positive hits, invalid/unparsed payload paths, completeness, visibility,
    all source-app conflict facts, and exact native required contexts without
    mutating server rules or claiming push-rejection enforcement.
    """
    branch = _text(branch, "protection_branch_invalid")
    check_name = _text(check_name, "protection_check_name_invalid")
    if expected_source_app_id is not None and (
        type(expected_source_app_id) is not int or expected_source_app_id <= 0
    ):
        raise RequiredAssessmentProtectionError("protection_source_app_invalid")
    for vis in (
        branch_rules_visibility,
        branch_protection_visibility,
        rulesets_visibility,
    ):
        if vis not in VISIBILITY_STATUSES:
            raise RequiredAssessmentProtectionError("protection_visibility_invalid")

    invalid_items = []
    unparsed_paths = []
    reasons = list(ruleset_errors)

    branch_rule_checks = []
    effective_branch_rules_complete = bool(branch_rules_complete)
    if branch_rules_visibility == "readable":
        before_invalid = len(invalid_items)
        branch_rule_checks = _checks_from_branch_rules(
            branch_rules,
            path="branch_rules",
            invalid_items=invalid_items,
            unparsed_paths=unparsed_paths,
        )
        if len(invalid_items) > before_invalid:
            effective_branch_rules_complete = False
            reasons.append("branch_rules_payload_malformed")
        if not branch_rules_complete:
            reasons.append("branch_rules_pagination_incomplete")
    elif branch_rules_visibility == "forbidden":
        effective_branch_rules_complete = False
        reasons.append("branch_rules_not_readable")
    else:
        effective_branch_rules_complete = False

    branch_protection_checks = []
    branch_protection_complete = branch_protection_visibility in {"readable", "absent"}
    if branch_protection_visibility == "readable":
        before_invalid = len(invalid_items)
        branch_protection_checks = _checks_from_branch_protection(
            branch_protection,
            path="branch_protection",
            invalid_items=invalid_items,
            unparsed_paths=unparsed_paths,
        )
        if len(invalid_items) > before_invalid:
            branch_protection_complete = False
            reasons.append("branch_protection_payload_malformed")
    elif branch_protection_visibility == "forbidden":
        branch_protection_complete = False
        reasons.append("branch_protection_not_readable")
    elif branch_protection_visibility == "error":
        branch_protection_complete = False

    parsed_rulesets = []
    effective_rulesets_complete = bool(rulesets_complete)
    if rulesets_visibility == "readable":
        before_invalid = len(invalid_items)
        raw_rulesets = _inspect_list(
            rulesets, "rulesets", invalid_items, unparsed_paths
        )
        for idx, rec in enumerate(raw_rulesets):
            if not isinstance(rec, dict):
                _record_invalid(
                    invalid_items,
                    unparsed_paths,
                    f"rulesets[{idx}]",
                    "expected_object",
                    rec,
                )
                continue
            if "detail_visibility" in rec and "branch_applicability" in rec:
                parsed_rulesets.append(rec)
            else:
                # Support direct raw GitHub ruleset detail payloads in parse_ruleset_observation.
                ruleset_id = rec.get("id")
                if type(ruleset_id) is not int:
                    _record_invalid(
                        invalid_items,
                        unparsed_paths,
                        f"rulesets[{idx}].id",
                        "invalid_ruleset_id",
                        ruleset_id,
                    )
                    continue
                enforcement = rec.get("enforcement")
                contexts = _context_names_from_ruleset_detail(
                    rec,
                    path=f"rulesets[{idx}]",
                    invalid_items=invalid_items,
                    unparsed_paths=unparsed_paths,
                )
                conditions = rec.get("conditions")
                applicability = _branch_ref_applicability(
                    conditions,
                    branch,
                    path=f"rulesets[{idx}].conditions",
                    invalid_items=invalid_items,
                    unparsed_paths=unparsed_paths,
                )
                if enforcement is None:
                    reasons.append(f"ruleset_{ruleset_id}_enforcement_unknown")
                    effective_rulesets_complete = False
                parsed_rulesets.append(
                    {
                        "id": ruleset_id,
                        "name": rec.get("name")
                        if isinstance(rec.get("name"), str)
                        else None,
                        "detail_visibility": "readable",
                        "enforcement": enforcement,
                        "contexts": contexts,
                        "conditions": (
                            copy_conditions(conditions)
                            if isinstance(conditions, dict)
                            else None
                        ),
                        "branch_applicability": applicability,
                        "bypass_actors": (
                            rec.get("bypass_actors")
                            if isinstance(rec.get("bypass_actors"), list)
                            else None
                        ),
                    }
                )
        if len(invalid_items) > before_invalid:
            effective_rulesets_complete = False
            reasons.append("supplemental_rulesets_payload_malformed")
    else:
        effective_rulesets_complete = False

    branch_rule_contexts = [check["context"] for check in branch_rule_checks]
    branch_protection_contexts = [
        check["context"] for check in branch_protection_checks
    ]
    native_required_contexts = [
        ctx
        for ctx in sorted(set(branch_rule_contexts) | set(branch_protection_contexts))
        if ctx != check_name
    ]
    native_context_entries = [
        {"source": "branch_rules", **check} for check in branch_rule_checks
    ] + [{"source": "branch_protection", **check} for check in branch_protection_checks]

    named_checks = [
        check
        for check in branch_rule_checks + branch_protection_checks
        if check["context"] == check_name
    ]
    source_app_facts = _collect_source_app_facts(named_checks, expected_source_app_id)
    source_app_status = source_app_facts["status"]

    in_branch_rules = None
    if branch_rules_visibility == "readable" and effective_branch_rules_complete:
        in_branch_rules = check_name in branch_rule_contexts
    elif branch_rules_visibility == "readable" and not effective_branch_rules_complete:
        if check_name in branch_rule_contexts:
            in_branch_rules = True
        else:
            in_branch_rules = None
            reasons.append("branch_rules_incomplete_negative_unproven")

    in_branch_protection = None
    if branch_protection_visibility == "readable" and branch_protection_complete:
        in_branch_protection = check_name in branch_protection_contexts
    elif branch_protection_visibility == "readable" and not branch_protection_complete:
        if check_name in branch_protection_contexts:
            in_branch_protection = True
        else:
            in_branch_protection = None
            reasons.append("branch_protection_incomplete_negative_unproven")
    elif branch_protection_visibility == "absent":
        in_branch_protection = False

    readable_hits = []
    if in_branch_rules is True:
        readable_hits.append("branch_rules")
    if in_branch_protection is True:
        readable_hits.append("branch_protection")
    readable_misses = []
    if in_branch_rules is False:
        readable_misses.append("branch_rules")
    if in_branch_protection is False:
        readable_misses.append("branch_protection")

    applicable_incomplete = (
        (branch_rules_visibility == "readable" and not effective_branch_rules_complete)
        or (
            branch_protection_visibility == "readable"
            and not branch_protection_complete
        )
        or branch_rules_visibility in {"forbidden", "error"}
        or branch_protection_visibility in {"forbidden", "error"}
        or (in_branch_rules is None and branch_rules_visibility == "readable")
        or (in_branch_protection is None and branch_protection_visibility == "readable")
    )

    branch_disabled_hits = []
    branch_evaluate_hits = []
    supplemental_diagnostics = []
    for record in parsed_rulesets:
        enforcement = record.get("enforcement")
        contexts = record.get("contexts") or ()
        if check_name not in contexts:
            continue
        if enforcement not in {"disabled", "evaluate"}:
            continue
        applicability = record.get("branch_applicability") or "unknown"
        entry = {
            "id": record["id"],
            "enforcement": enforcement,
            "branch_applicability": applicability,
        }
        supplemental_diagnostics.append(entry)
        if applicability != "applicable":
            continue
        if enforcement == "disabled":
            branch_disabled_hits.append(record["id"])
        else:
            branch_evaluate_hits.append(record["id"])

    if readable_hits:
        if source_app_status in {"unpinned", "mismatch"}:
            enforcement_status = "misconfigured"
            reasons.append(f"required_assessment_source_app_{source_app_status}")
        elif applicable_incomplete or source_app_status != "matched":
            enforcement_status = "not_verified"
            reasons.append("required_assessment_source_app_not_verified")
        else:
            enforcement_status = "configured"
            reasons.append("required_assessment_context_configured")
    elif applicable_incomplete and not readable_hits:
        enforcement_status = "not_verified"
        if branch_rules_visibility in {"forbidden", "error"} and (
            branch_protection_visibility in {"forbidden", "error"}
        ):
            reasons.append("no_readable_protection_source")
        else:
            reasons.append("incomplete_protection_observation")
    elif readable_misses and not readable_hits:
        if branch_disabled_hits or branch_evaluate_hits:
            enforcement_status = "misconfigured"
            if branch_disabled_hits:
                reasons.append("required_assessment_context_only_in_disabled_ruleset")
            if branch_evaluate_hits:
                reasons.append("required_assessment_context_only_in_evaluate_ruleset")
        else:
            enforcement_status = "absent"
            reasons.append("required_assessment_context_absent")
            if supplemental_diagnostics:
                reasons.append("supplemental_non_applicable_ruleset_diagnostics")
            if rulesets_visibility in {"forbidden", "error"} or (
                rulesets_visibility == "readable" and not effective_rulesets_complete
            ):
                reasons.append("supplemental_rulesets_incomplete_for_misconfig_scan")
    else:
        enforcement_status = "not_verified"
        reasons.append("protection_observation_inconclusive")

    if branch_disabled_hits and enforcement_status == "configured":
        reasons.append("additional_disabled_ruleset_lists_context")

    deduped_reasons = list(dict.fromkeys(reasons))
    return {
        "kind": "github-ruleset-observation",
        "branch": branch,
        "check_name": check_name,
        "expected_source_app_id": expected_source_app_id,
        "visibility": {
            "branch_rules": branch_rules_visibility,
            "rulesets": rulesets_visibility,
            "branch_protection": branch_protection_visibility,
        },
        "completeness": {
            "branch_rules_complete": effective_branch_rules_complete,
            "branch_protection_complete": branch_protection_complete,
            "supplemental_rulesets_complete": effective_rulesets_complete,
            "authoritative_complete": not applicable_incomplete,
        },
        "branch_rule_checks": branch_rule_checks,
        "branch_rule_contexts": sorted(set(branch_rule_contexts)),
        "branch_protection_checks": branch_protection_checks,
        "branch_protection_contexts": sorted(set(branch_protection_contexts)),
        "native_required_contexts": native_required_contexts,
        "native_context_entries": native_context_entries,
        "rulesets": parsed_rulesets,
        "supplemental_ruleset_diagnostics": supplemental_diagnostics,
        "required_assessment_in_branch_rules": in_branch_rules,
        "required_assessment_in_rulesets": in_branch_rules,
        "required_assessment_in_branch_protection": in_branch_protection,
        "source_app_status": source_app_status,
        "source_app_facts": source_app_facts,
        "enforcement_status": enforcement_status,
        "invalid_items": invalid_items,
        "unparsed_paths": unparsed_paths,
        "reasons": deduped_reasons,
    }


def _load_supplemental_rulesets(github, *, branch):
    """Optional Ruleset list/detail for scoped supplemental diagnostics."""
    status, entries, complete = _paginate(github, "rulesets")
    records = []
    errors = []
    if status == "forbidden":
        return "forbidden", records, errors, False
    if status == "absent":
        return "error", records, ["rulesets_endpoint_absent"], False
    if status != "ok":
        return "error", records, ["rulesets_read_error"], False
    detail_complete = complete
    for item in entries:
        if not isinstance(item, dict) or type(item.get("id")) is not int:
            errors.append("ruleset_list_entry_invalid")
            detail_complete = False
            continue
        ruleset_id = item["id"]
        detail_visibility, detail = _get(github, f"rulesets/{ruleset_id}")
        record = {
            "id": ruleset_id,
            "name": item.get("name") if isinstance(item.get("name"), str) else None,
            "detail_visibility": (
                "readable" if detail_visibility == "ok" else detail_visibility
            ),
            "enforcement": None,
            "contexts": [],
            "conditions": None,
            "branch_applicability": "unknown",
            "bypass_actors": None,
        }
        if detail_visibility == "ok":
            if not isinstance(detail, dict):
                errors.append(f"ruleset_{ruleset_id}_detail_invalid")
                detail_complete = False
            else:
                enforcement = detail.get("enforcement")
                record["enforcement"] = enforcement
                detail_invalid = []
                detail_unparsed = []
                record["contexts"] = _context_names_from_ruleset_detail(
                    detail,
                    path=f"rulesets/{ruleset_id}",
                    invalid_items=detail_invalid,
                    unparsed_paths=detail_unparsed,
                )
                if isinstance(detail.get("bypass_actors"), list):
                    record["bypass_actors"] = detail["bypass_actors"]
                conditions = detail.get("conditions")
                record["conditions"] = (
                    copy_conditions(conditions)
                    if isinstance(conditions, dict)
                    else None
                )
                record["branch_applicability"] = _branch_ref_applicability(
                    conditions,
                    branch,
                    path=f"rulesets/{ruleset_id}.conditions",
                    invalid_items=detail_invalid,
                    unparsed_paths=detail_unparsed,
                )
                if detail_invalid:
                    errors.append(f"ruleset_{ruleset_id}_payload_malformed")
                    detail_complete = False
                if enforcement is None:
                    # Unknown enforcement is not treated as active applicability.
                    errors.append(f"ruleset_{ruleset_id}_enforcement_unknown")
                    detail_complete = False
        elif detail_visibility == "absent":
            errors.append(f"ruleset_{ruleset_id}_detail_absent")
            detail_complete = False
        elif detail_visibility == "forbidden":
            errors.append(f"ruleset_{ruleset_id}_forbidden")
            detail_complete = False
        else:
            errors.append(f"ruleset_{ruleset_id}_error")
            detail_complete = False
        records.append(record)
    return "readable", records, errors, detail_complete and complete


def copy_conditions(conditions):
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    if not isinstance(ref_name, dict):
        return {"ref_name": None}
    return {
        "ref_name": {
            "include": list(_as_list(ref_name.get("include"))),
            "exclude": list(_as_list(ref_name.get("exclude"))),
        }
    }


def inspect_server_protection(
    repository,
    *,
    branch="main",
    check_name=CHECK_NAME,
    expected_source_app_id=None,
    github=None,
):
    """Observe branch-applicable Rules / Branch Protection for ``check_name``.

    Returns a self-digesting observation. Configuration presence is not push
    rejection proof; ``enforcement.probe`` stays ``not_performed``. Incomplete
    reads never yield ``absent``.
    """
    repository = _text(repository, "protection_repository_invalid")
    if not _REPO_RE.fullmatch(repository):
        raise RequiredAssessmentProtectionError("protection_repository_invalid")
    branch = _text(branch, "protection_branch_invalid")
    check_name = _text(check_name, "protection_check_name_invalid")
    if expected_source_app_id is not None and (
        type(expected_source_app_id) is not int or expected_source_app_id <= 0
    ):
        raise RequiredAssessmentProtectionError("protection_source_app_invalid")
    client = github or GitHub(repository)

    fetch_errors = []
    branch_rules_status, branch_rules, branch_rules_complete = _paginate(
        client, f"rules/branches/{quote(branch, safe='')}"
    )
    if branch_rules_status == "ok":
        branch_rules_visibility = "readable"
    elif branch_rules_status == "forbidden":
        branch_rules_visibility = "forbidden"
        branch_rules_complete = False
    elif branch_rules_status == "absent":
        # Endpoint should exist; treat as error rather than "no rules".
        branch_rules_visibility = "error"
        fetch_errors.append("branch_rules_endpoint_absent")
        branch_rules_complete = False
    else:
        branch_rules_visibility = "error"
        fetch_errors.append("branch_rules_read_error")
        branch_rules_complete = False

    (
        supplemental_visibility,
        ruleset_records,
        ruleset_errors,
        supplemental_complete,
    ) = _load_supplemental_rulesets(client, branch=branch)
    fetch_errors.extend(ruleset_errors)

    bp_visibility_raw, bp_payload = _get(
        client, f"branches/{quote(branch, safe='')}/protection"
    )
    if bp_visibility_raw == "ok":
        bp_visibility = "readable"
    elif bp_visibility_raw == "absent":
        bp_visibility = "absent"
    elif bp_visibility_raw == "forbidden":
        bp_visibility = "forbidden"
    else:
        bp_visibility = "error"
        fetch_errors.append("branch_protection_read_error")

    parsed = parse_ruleset_observation(
        branch=branch,
        check_name=check_name,
        expected_source_app_id=expected_source_app_id,
        branch_rules=branch_rules if branch_rules_visibility == "readable" else [],
        branch_rules_visibility=branch_rules_visibility,
        branch_rules_complete=branch_rules_complete,
        branch_protection=bp_payload if bp_visibility == "readable" else None,
        branch_protection_visibility=bp_visibility,
        rulesets=ruleset_records,
        rulesets_visibility=supplemental_visibility,
        rulesets_complete=supplemental_complete,
        ruleset_errors=fetch_errors,
    )

    enforce_admins_payload = (
        bp_payload.get("enforce_admins") if isinstance(bp_payload, dict) else None
    )
    enforcement_status = parsed["enforcement_status"]
    observation = {
        "kind": PROTECTION_KIND,
        "schema_version": PROTECTION_VERSION,
        "repository": repository,
        "branch": branch,
        "check_name": check_name,
        "expected_source_app_id": expected_source_app_id,
        "visibility": parsed["visibility"],
        "configuration": {
            "branch_rules": branch_rules
            if branch_rules_visibility == "readable"
            else [],
            "branch_rule_contexts": parsed["branch_rule_contexts"],
            "branch_rule_checks": parsed["branch_rule_checks"],
            "rulesets": parsed["rulesets"],
            "ruleset_contexts": parsed["branch_rule_contexts"],
            "branch_protection_contexts": parsed["branch_protection_contexts"],
            "branch_protection_checks": parsed["branch_protection_checks"],
            "native_required_contexts": parsed["native_required_contexts"],
            "branch_protection_enforce_admins": (
                enforce_admins_payload.get("enabled")
                if isinstance(enforce_admins_payload, dict)
                else None
            ),
            "required_assessment_in_branch_rules": parsed[
                "required_assessment_in_branch_rules"
            ],
            "required_assessment_in_rulesets": parsed[
                "required_assessment_in_rulesets"
            ],
            "required_assessment_in_branch_protection": parsed[
                "required_assessment_in_branch_protection"
            ],
            "branch_rules_complete": parsed["completeness"]["branch_rules_complete"],
            "supplemental_rulesets_complete": parsed["completeness"][
                "supplemental_rulesets_complete"
            ],
            "supplemental_ruleset_diagnostics": parsed[
                "supplemental_ruleset_diagnostics"
            ],
            "source_app_facts": parsed["source_app_facts"],
            "invalid_items": parsed["invalid_items"],
            "unparsed_paths": parsed["unparsed_paths"],
        },
        "enforcement": {
            "status": enforcement_status,
            "source_app_status": parsed["source_app_status"],
            "probe": "not_performed",
            "reasons": parsed["reasons"],
        },
        "limitations": [
            "observation_does_not_mutate_protection",
            "configuration_presence_is_not_push_rejection_proof",
            "enforcement_probe_not_performed",
            "native_required_contexts_remain_independent",
            "does_not_authorize_release",
            "does_not_publish_required_assessment_check",
            "branch_rules_are_applicability_authority",
        ],
        "observation_ref": None,
    }
    if enforcement_status not in ENFORCEMENT_STATUSES:
        raise RequiredAssessmentProtectionError("protection_enforcement_invalid")
    if observation["enforcement"]["probe"] not in PROBE_STATUSES:
        raise RequiredAssessmentProtectionError("protection_probe_invalid")
    for status in observation["visibility"].values():
        if status not in VISIBILITY_STATUSES:
            raise RequiredAssessmentProtectionError("protection_visibility_invalid")
    observation["observation_ref"] = _digest(
        {key: value for key, value in observation.items() if key != "observation_ref"}
    )
    return observation


def validate_protection_observation(observation):
    """Recompute digest and enforce observation shape invariants."""
    if not isinstance(observation, dict):
        raise RequiredAssessmentProtectionError("protection_observation_invalid")
    if observation.get("kind") != PROTECTION_KIND:
        raise RequiredAssessmentProtectionError("protection_kind_invalid")
    version = observation.get("schema_version")
    if type(version) is not int or version not in {1, PROTECTION_VERSION}:
        raise RequiredAssessmentProtectionError("protection_version_invalid")
    check_name = _text(observation.get("check_name"), "protection_check_name_invalid")
    repository = _text(observation.get("repository"), "protection_repository_invalid")
    if not _REPO_RE.fullmatch(repository):
        raise RequiredAssessmentProtectionError("protection_repository_invalid")
    branch = _text(observation.get("branch"), "protection_branch_invalid")
    visibility = observation.get("visibility")
    if not isinstance(visibility, dict):
        raise RequiredAssessmentProtectionError("protection_visibility_invalid")
    for key in ("branch_rules", "rulesets", "branch_protection"):
        if visibility.get(key) not in VISIBILITY_STATUSES:
            raise RequiredAssessmentProtectionError("protection_visibility_invalid")
    enforcement = observation.get("enforcement")
    if not isinstance(enforcement, dict):
        raise RequiredAssessmentProtectionError("protection_enforcement_invalid")
    if enforcement.get("status") not in ENFORCEMENT_STATUSES:
        raise RequiredAssessmentProtectionError("protection_enforcement_invalid")
    if enforcement.get("probe") not in PROBE_STATUSES:
        raise RequiredAssessmentProtectionError("protection_probe_invalid")
    expected = _digest(
        {key: value for key, value in observation.items() if key != "observation_ref"}
    )
    if observation.get("observation_ref") != expected:
        raise RequiredAssessmentProtectionError("protection_observation_ref_mismatch")
    enforcement_status = enforcement["status"]
    if version == 1 and enforcement_status == "configured":
        enforcement_status = "not_verified"
    if version == PROTECTION_VERSION and enforcement_status == "configured":
        configuration = observation.get("configuration")
        if not isinstance(configuration, dict):
            raise RequiredAssessmentProtectionError("protection_source_app_unverified")
        checks = [
            check
            for key in ("branch_rule_checks", "branch_protection_checks")
            for check in _as_list(configuration.get(key))
            if isinstance(check, dict) and check.get("context") == check_name
        ]
        app_id = observation.get("expected_source_app_id")
        if (
            type(app_id) is not int
            or app_id <= 0
            or not checks
            or any(
                type(check.get("source_app_id")) is not int
                or check["source_app_id"] != app_id
                or check.get("source_app_status") != "pinned"
                for check in checks
            )
            or configuration.get("branch_rules_complete") is not True
            or visibility["branch_rules"] != "readable"
            or visibility["branch_protection"] not in {"readable", "absent"}
            or enforcement.get("source_app_status") != "matched"
        ):
            raise RequiredAssessmentProtectionError("protection_source_app_unverified")
    return {
        "repository": repository,
        "branch": branch,
        "check_name": check_name,
        "enforcement_status": enforcement_status,
        "observation_ref": expected,
    }
