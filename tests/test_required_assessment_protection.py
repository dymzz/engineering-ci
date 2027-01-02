"""#61 G3/R3 Required Assessment server protection observation contract."""

from __future__ import annotations

import copy

import pytest

from engineering_ci import required_assessment_protection as rap
from engineering_ci.github_cli import ApiError
from engineering_ci.required_assessment_check import CHECK_NAME

SOURCE_APP_ID = 42


class FakeGitHub:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, path, method="GET", data=None):
        self.calls.append((method, path))
        assert method == "GET"
        if path not in self.routes:
            raise ApiError(500)
        status, payload = self.routes[path]
        if status != 200:
            raise ApiError(status)
        return copy.deepcopy(payload)


def empty_protection_routes(**extra):
    routes = {
        "rules/branches/main?per_page=100&page=1": (200, []),
        "rulesets?per_page=100&page=1": (200, []),
        "branches/main/protection": (404, None),
    }
    routes.update(extra)
    return routes


def test_inspect_absent_when_no_branch_rules_and_no_branch_protection():
    github = FakeGitHub(empty_protection_routes())
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["visibility"]["branch_rules"] == "readable"
    assert observation["visibility"]["branch_protection"] == "absent"
    assert observation["configuration"]["required_assessment_in_branch_rules"] is False
    assert (
        observation["configuration"]["required_assessment_in_branch_protection"]
        is False
    )
    assert observation["enforcement"]["status"] == "absent"
    assert observation["enforcement"]["probe"] == "not_performed"
    rap.validate_protection_observation(observation)


def test_inspect_configured_via_branch_applicable_rules():
    github = FakeGitHub(
        empty_protection_routes(
            **{
                "rules/branches/main?per_page=100&page=1": (
                    200,
                    [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "strict_required_status_checks_policy": True,
                                "required_status_checks": [
                                    {
                                        "context": CHECK_NAME,
                                        "integration_id": SOURCE_APP_ID,
                                    },
                                    {"context": "python-ci / checks"},
                                ],
                            },
                        }
                    ],
                )
            }
        )
    )
    observation = rap.inspect_server_protection(
        "dymzz/engineering-ci", expected_source_app_id=SOURCE_APP_ID, github=github
    )
    assert observation["enforcement"]["status"] == "configured"
    assert observation["configuration"]["required_assessment_in_branch_rules"] is True
    assert CHECK_NAME in observation["configuration"]["branch_rule_contexts"]
    assert observation["configuration"]["branch_rule_checks"][0] == {
        "context": CHECK_NAME,
        "source_app_id": SOURCE_APP_ID,
        "source_app_status": "pinned",
        "strict": True,
    }
    assert "python-ci / checks" in observation["configuration"]["branch_rule_contexts"]
    rap.validate_protection_observation(observation)


def test_inspect_ignores_ruleset_that_does_not_apply_to_branch():
    # Supplemental Ruleset lists the Check for release/*, but effective branch
    # rules for main do not include it.
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 11, "name": "release-gate"}],
            ),
            "rulesets/11": (
                200,
                {
                    "id": 11,
                    "enforcement": "active",
                    "rules": [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [{"context": CHECK_NAME}]
                            },
                        }
                    ],
                },
            ),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["configuration"]["required_assessment_in_branch_rules"] is False
    assert observation["enforcement"]["status"] == "absent"


def test_inspect_configured_via_branch_protection_contexts():
    github = FakeGitHub(
        empty_protection_routes(
            **{
                "branches/main/protection": (
                    200,
                    {
                        "required_status_checks": {
                            "strict": True,
                            "contexts": [CHECK_NAME],
                            "checks": [{"context": CHECK_NAME, "app_id": 42}],
                        }
                    },
                )
            }
        )
    )
    observation = rap.inspect_server_protection(
        "dymzz/engineering-ci", expected_source_app_id=42, github=github
    )
    assert observation["visibility"]["branch_protection"] == "readable"
    assert (
        observation["configuration"]["required_assessment_in_branch_protection"] is True
    )
    assert observation["enforcement"]["status"] == "configured"
    rap.validate_protection_observation(observation)


@pytest.mark.parametrize(
    "observed,expected,source_status,status",
    [
        (99, SOURCE_APP_ID, "mismatch", "misconfigured"),
        (-1, SOURCE_APP_ID, "unpinned", "misconfigured"),
        (None, SOURCE_APP_ID, "unpinned", "misconfigured"),
        ("42", SOURCE_APP_ID, "not_verified", "not_verified"),
        (SOURCE_APP_ID, None, "not_verified", "not_verified"),
    ],
)
def test_inspect_same_name_requires_expected_source_app(
    observed, expected, source_status, status
):
    required = {"contexts": [CHECK_NAME], "strict": False}
    if observed is not None:
        required["checks"] = [{"context": CHECK_NAME, "app_id": observed}]
    github = FakeGitHub(
        empty_protection_routes(
            **{"branches/main/protection": (200, {"required_status_checks": required})}
        )
    )
    observation = rap.inspect_server_protection(
        "dymzz/engineering-ci", expected_source_app_id=expected, github=github
    )
    assert observation["enforcement"]["status"] == status
    assert observation["enforcement"]["source_app_status"] == source_status
    assert observation["enforcement"]["probe"] == "not_performed"
    assert (
        rap.validate_protection_observation(observation)["enforcement_status"] == status
    )


def test_mixed_sources_do_not_verify_even_if_one_matches():
    github = FakeGitHub(
        empty_protection_routes(
            **{
                "rules/branches/main?per_page=100&page=1": (
                    200,
                    [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [
                                    {
                                        "context": CHECK_NAME,
                                        "integration_id": SOURCE_APP_ID,
                                    }
                                ]
                            },
                        }
                    ],
                ),
                "branches/main/protection": (
                    200,
                    {
                        "required_status_checks": {
                            "checks": [{"context": CHECK_NAME, "app_id": 99}]
                        }
                    },
                ),
            }
        )
    )
    observation = rap.inspect_server_protection(
        "dymzz/engineering-ci", expected_source_app_id=SOURCE_APP_ID, github=github
    )
    assert observation["enforcement"]["status"] == "misconfigured"
    assert observation["enforcement"]["source_app_status"] == "mismatch"


def test_inspect_not_verified_when_branch_rules_and_protection_forbidden():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (403, None),
            "rulesets?per_page=100&page=1": (403, None),
            "branches/main/protection": (403, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["visibility"]["branch_rules"] == "forbidden"
    assert observation["visibility"]["branch_protection"] == "forbidden"
    assert observation["configuration"]["required_assessment_in_branch_rules"] is None
    assert observation["enforcement"]["status"] == "not_verified"
    assert "no_readable_protection_source" in observation["enforcement"]["reasons"]
    rap.validate_protection_observation(observation)


def test_inspect_not_verified_when_only_partial_visibility():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (403, None),
            "rulesets?per_page=100&page=1": (200, []),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["enforcement"]["status"] == "not_verified"
    assert "incomplete_protection_observation" in observation["enforcement"]["reasons"]


def test_inspect_not_verified_when_later_page_unread():
    page1 = [{"type": "deletion"} for _ in range(100)]
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, page1),
            # Missing page 2 fails closed; Check may live on a later page.
            "rulesets?per_page=100&page=1": (200, []),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["configuration"]["branch_rules_complete"] is False
    assert observation["enforcement"]["status"] == "not_verified"
    assert observation["enforcement"]["status"] != "absent"
    assert any(
        reason in observation["enforcement"]["reasons"]
        for reason in (
            "branch_rules_pagination_incomplete",
            "branch_rules_read_error",
            "incomplete_protection_observation",
        )
    )


def test_inspect_configured_when_check_appears_on_later_page():
    page1 = [{"type": "deletion"} for _ in range(100)]
    page2 = [
        {
            "type": "required_status_checks",
            "parameters": {
                "required_status_checks": [
                    {"context": CHECK_NAME, "integration_id": 42}
                ]
            },
        }
    ]
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, page1),
            "rules/branches/main?per_page=100&page=2": (200, page2),
            "rulesets?per_page=100&page=1": (200, []),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection(
        "dymzz/engineering-ci", expected_source_app_id=42, github=github
    )
    assert observation["configuration"]["branch_rules_complete"] is True
    assert observation["enforcement"]["status"] == "configured"


def test_inspect_not_verified_when_ruleset_detail_absent_after_list():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 9, "name": "stale"}],
            ),
            "rulesets/9": (404, None),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    # Applicable sources complete without the Check => absent; detail race is
    # recorded but does not invent configuration.
    assert observation["enforcement"]["status"] == "absent"
    assert "ruleset_9_detail_absent" in observation["enforcement"]["reasons"]


def test_inspect_misconfigured_when_disabled_ruleset_applies_to_branch():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 5, "name": "disabled-main"}],
            ),
            "rulesets/5": (
                200,
                {
                    "id": 5,
                    "enforcement": "disabled",
                    "conditions": {
                        "ref_name": {
                            "include": ["refs/heads/main"],
                            "exclude": [],
                        }
                    },
                    "rules": [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [{"context": CHECK_NAME}]
                            },
                        }
                    ],
                },
            ),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["enforcement"]["status"] == "misconfigured"
    assert (
        "required_assessment_context_only_in_disabled_ruleset"
        in observation["enforcement"]["reasons"]
    )
    rap.validate_protection_observation(observation)


def test_inspect_absent_when_disabled_ruleset_only_targets_release():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 5, "name": "disabled-release"}],
            ),
            "rulesets/5": (
                200,
                {
                    "id": 5,
                    "enforcement": "disabled",
                    "conditions": {
                        "ref_name": {
                            "include": ["refs/heads/release/v1"],
                            "exclude": [],
                        }
                    },
                    "rules": [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [{"context": CHECK_NAME}]
                            },
                        }
                    ],
                },
            ),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["enforcement"]["status"] == "absent"
    assert observation["configuration"]["supplemental_ruleset_diagnostics"]
    assert (
        observation["configuration"]["supplemental_ruleset_diagnostics"][0][
            "branch_applicability"
        ]
        == "not_applicable"
    )


def test_inspect_misconfigured_when_evaluate_ruleset_applies_to_branch():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 6, "name": "evaluate-main"}],
            ),
            "rulesets/6": (
                200,
                {
                    "id": 6,
                    "enforcement": "evaluate",
                    "conditions": {
                        "ref_name": {
                            "include": ["refs/heads/main"],
                            "exclude": [],
                        }
                    },
                    "rules": [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [{"context": CHECK_NAME}]
                            },
                        }
                    ],
                },
            ),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["enforcement"]["status"] == "misconfigured"
    assert (
        "required_assessment_context_only_in_evaluate_ruleset"
        in observation["enforcement"]["reasons"]
    )


def test_unknown_enforcement_does_not_count_as_active_applicable():
    github = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, []),
            "rulesets?per_page=100&page=1": (
                200,
                [{"id": 7, "name": "unknown"}],
            ),
            "rulesets/7": (
                200,
                {
                    "id": 7,
                    "enforcement": None,
                    "rules": [
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [{"context": CHECK_NAME}]
                            },
                        }
                    ],
                },
            ),
            "branches/main/protection": (404, None),
        }
    )
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert observation["enforcement"]["status"] == "absent"
    assert "ruleset_7_enforcement_unknown" in observation["enforcement"]["reasons"]


def test_validate_rejects_tampered_observation_ref():
    github = FakeGitHub(empty_protection_routes())
    observation = rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    observation["observation_ref"] = "sha256:" + ("0" * 64)
    with pytest.raises(rap.RequiredAssessmentProtectionError) as raised:
        rap.validate_protection_observation(observation)
    assert raised.value.code == "protection_observation_ref_mismatch"


def test_inspect_never_mutates_protection():
    github = FakeGitHub(empty_protection_routes())
    rap.inspect_server_protection("dymzz/engineering-ci", github=github)
    assert all(method == "GET" for method, _path in github.calls)


def test_parse_ruleset_observation_preserves_malformed_and_multi_conflict_facts():
    # 1. Valid rules + classic protection expose independent native_required_contexts.
    parsed_ok = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "ruleset_id": 10,
                "ruleset_source": "dymzz/engineering-ci",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [
                        {"context": CHECK_NAME, "integration_id": 77},
                        {"context": "tach", "integration_id": 15368},
                    ],
                },
            }
        ],
        branch_protection={
            "required_status_checks": {
                "strict": True,
                "checks": [
                    {"context": "python-ci / checks", "app_id": 15368},
                ],
            }
        },
        branch_protection_visibility="readable",
        check_name=CHECK_NAME,
        expected_source_app_id=77,
    )
    assert parsed_ok["kind"] == "github-ruleset-observation"
    assert parsed_ok["completeness"]["authoritative_complete"] is True
    assert parsed_ok["visibility"]["branch_rules"] == "readable"
    assert parsed_ok["visibility"]["branch_protection"] == "readable"
    assert parsed_ok["invalid_items"] == []
    assert parsed_ok["unparsed_paths"] == []
    assert parsed_ok["native_required_contexts"] == ["python-ci / checks", "tach"]
    assert parsed_ok["source_app_status"] == "matched"
    assert len(parsed_ok["source_app_facts"]["matched"]) == 1
    assert parsed_ok["source_app_facts"]["conflicts"] == []

    # 2. Malformed payloads MUST record invalid_items/unparsed_paths and NEVER
    #    collapse into an authoritative "absent" status.
    parsed_malformed = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            "not-a-rule-dict",
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": ""},
                        {"context": "tach", "integration_id": "bad-id"},
                    ]
                },
            },
        ],
        branch_protection={"required_status_checks": "unexpected-string"},
        branch_protection_visibility="readable",
        check_name=CHECK_NAME,
        expected_source_app_id=77,
    )
    assert parsed_malformed["completeness"]["authoritative_complete"] is False
    assert len(parsed_malformed["invalid_items"]) >= 3
    assert parsed_malformed["unparsed_paths"]

    github_malformed = FakeGitHub(
        {
            "rules/branches/main?per_page=100&page=1": (200, ["bad-rule-entry"]),
            "rulesets?per_page=100&page=1": (200, []),
            "branches/main/protection": (404, None),
        }
    )
    obs_malformed = rap.inspect_server_protection(
        "dymzz/engineering-ci", github=github_malformed, expected_source_app_id=77
    )
    assert obs_malformed["enforcement"]["status"] == "not_verified"
    assert "branch_rules_payload_malformed" in obs_malformed["enforcement"]["reasons"]

    # 3. Multiple source-app occurrences (one matched, one mismatch, one unpinned)
    #    keep ALL conflict facts in source_app_facts rather than first-match winning.
    parsed_conflict = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "ruleset_id": 1,
                "parameters": {
                    "required_status_checks": [
                        {"context": CHECK_NAME, "integration_id": 77},
                        {"context": CHECK_NAME, "integration_id": 999},
                        {"context": CHECK_NAME},
                    ]
                },
            }
        ],
        branch_protection=None,
        branch_protection_visibility="absent",
        check_name=CHECK_NAME,
        expected_source_app_id=77,
    )
    facts = parsed_conflict["source_app_facts"]
    assert len(facts["matched"]) == 1
    assert len(facts["mismatched"]) == 1
    assert len(facts["unpinned"]) == 1
    assert len(facts["conflicts"]) == 2
    assert parsed_conflict["source_app_status"] == "unpinned"


def test_f04_truncated_status_check_rules_fail_closed_and_preserve_positive_hits():
    """F04: missing/null parameters or required_status_checks never look like an authoritative empty set."""
    truncated_rules = [
        {"type": "required_status_checks"},
        {"type": "required_status_checks", "parameters": None},
        {"type": "required_status_checks", "parameters": {}},
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": None},
        },
    ]
    for rule in truncated_rules:
        parsed = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=[rule],
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        assert parsed["completeness"]["authoritative_complete"] is False
        assert parsed["completeness"]["branch_rules_complete"] is False
        assert parsed["enforcement_status"] == "not_verified"
        assert parsed["invalid_items"]
        assert parsed["unparsed_paths"]

    # Truncated sibling rule preserves positive hit from valid sibling while failing completeness.
    mixed = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "tach", "integration_id": 15368}
                    ]
                },
            },
            {"type": "required_status_checks", "parameters": {}},
        ],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    assert mixed["native_required_contexts"] == ["tach"]
    assert mixed["completeness"]["authoritative_complete"] is False
    assert (
        "branch_rules[1].parameters.required_status_checks" in (mixed["unparsed_paths"])
    )

    # Classic branch protection with empty required_status_checks dict fails closed.
    bp_truncated = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[],
        branch_protection={"required_status_checks": {}},
        branch_protection_visibility="readable",
    )
    assert bp_truncated["completeness"]["authoritative_complete"] is False
    assert bp_truncated["enforcement_status"] == "not_verified"
    assert "branch_protection.required_status_checks" in bp_truncated["unparsed_paths"]

    # Positive control: explicit empty required_status_checks list IS complete and absent.
    legal_empty = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": []},
            }
        ],
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    assert legal_empty["completeness"]["authoritative_complete"] is True
    assert legal_empty["enforcement_status"] == "absent"
    assert legal_empty["invalid_items"] == []
    assert legal_empty["unparsed_paths"] == []


def test_f04_round2_branch_rules_none_and_missing_or_non_string_rule_type():
    """F04 Round 2: readable branch_rules=None and missing/null/non-string rule types fail closed."""
    valid_params = {
        "required_status_checks": [{"context": "tach", "integration_id": 15368}]
    }
    malformed_cases = [
        (None, "branch_rules"),
        ([{}], "branch_rules[0].type"),
        ([{"parameters": valid_params}], "branch_rules[0].type"),
        ([{"type": None, "parameters": valid_params}], "branch_rules[0].type"),
        ([{"type": 123, "parameters": valid_params}], "branch_rules[0].type"),
        ([{"type": "  ", "parameters": valid_params}], "branch_rules[0].type"),
    ]
    for raw_rules, expected_path in malformed_cases:
        parsed = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=raw_rules,
            branch_rules_visibility="readable",
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        assert parsed["completeness"]["authoritative_complete"] is False
        assert parsed["completeness"]["branch_rules_complete"] is False
        assert parsed["enforcement_status"] == "not_verified"
        assert expected_path in parsed["unparsed_paths"]
        assert parsed["invalid_items"]

    # Mixed valid required_status_checks + missing-type sibling keeps positive hit and marks incomplete.
    mixed = rap.parse_ruleset_observation(
        branch="main",
        branch_rules=[
            {"type": "required_status_checks", "parameters": valid_params},
            {"parameters": valid_params},
        ],
        branch_rules_visibility="readable",
        branch_protection=None,
        branch_protection_visibility="absent",
    )
    assert mixed["native_required_contexts"] == ["tach"]
    assert mixed["completeness"]["authoritative_complete"] is False
    assert "branch_rules[1].type" in mixed["unparsed_paths"]

    # Legitimate other GitHub rule types and explicit empty lists remain complete.
    for valid_rules in (
        [],
        [
            {
                "type": "pull_request",
                "parameters": {"required_approving_review_count": 1},
            }
        ],
    ):
        ok = rap.parse_ruleset_observation(
            branch="main",
            branch_rules=valid_rules,
            branch_rules_visibility="readable",
            branch_protection=None,
            branch_protection_visibility="absent",
        )
        assert ok["completeness"]["authoritative_complete"] is True
        assert ok["enforcement_status"] == "absent"
        assert ok["invalid_items"] == []
        assert ok["unparsed_paths"] == []
