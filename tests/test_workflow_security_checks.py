"""End-to-end tests for controlled Workflow, ShellCheck and zizmor integration (Refs #58)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from engineering_ci import (
    check_contract,
    execution,
    expected_checks,
    hygiene,
    plan_contract,
    reconciliation,
    selection,
    workflow_analysis,
)

CLEAN_ZIZMOR_WORKFLOW = """\
name: clean-ci
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          persist-credentials: false
      - shell: bash
        run: echo "ok"
"""
PWSH_ONLY_WORKFLOW = """\
name: pwsh-only-ci
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          persist-credentials: false
      - shell: pwsh
        run: Write-Output "ok"
"""
UNPINNED_VALID_ACTIONLINT_WORKFLOW = """\
name: ci
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - shell: bash
        run: echo "ok"
"""
INLINE_SC2086_WORKFLOW = """\
name: inline-sc
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - shell: bash
        run: echo $UNQUOTED
"""
SYNTAX_BROKEN_WORKFLOW = """\
name: broken
on: [push]
jobs:
  broken:
    steps:
      - run: echo "missing runs-on"
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _init_repo(
    tmp_path: Path,
    *,
    checks: tuple[str, ...] = (
        "actionlint",
        "shellcheck",
        "workflow_shellcheck",
        "zizmor",
    ),
    workflows: dict[str, str] | None = None,
    shells: dict[str, str] | None = None,
    dependency_edges: list[dict] | None = None,
    workflow_checks_extra: str = "",
) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests/test_mod.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        encoding="utf-8",
    )
    checks_toml = ", ".join(f'"{name}"' for name in checks)
    edges_toml = ""
    for edge in dependency_edges or ():
        edges_toml += (
            "\n[[dependency_edges]]\n"
            f'producer_ref = {{ kind = "check", name = "{edge["from"]}" }}\n'
            f'consumer_ref = {{ kind = "check", name = "{edge["to"]}" }}\n'
            f'dependency_kind = "{edge.get("kind", "pre_execution_pass")}"\n'
        )
    (repo / "ci-selection.toml").write_text(
        f"""\
schema_version = 1
checks = [{checks_toml}]

[[non_code_rules]]
prefix = ".github/workflows/"
tests = []
reason = "workflow files"

[[non_code_rules]]
prefix = "scripts/"
tests = []
reason = "shell scripts"
{workflow_checks_extra}
{edges_toml}
""",
        encoding="utf-8",
    )
    (repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "src"\ndepends_on = []\n',
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "ECI Test")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    if workflows or shells:
        for rel, content in (workflows or {}).items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        for rel, content in (shells or {}).items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            # Write LF line endings so ShellCheck never trips on CRLF SC1017 on Windows.
            target.write_text(content, encoding="utf-8", newline="\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD").strip()
    return repo, head


def _build_plan_and_expected(
    repo: Path,
    changed: list[str],
    *,
    effective_profile: dict | None = None,
    full: bool = False,
    snapshot: str = "worktree",
    with_baseline: bool = True,
):
    cfg_path = repo / "ci-selection.toml"
    cfg = selection.load_config(cfg_path)
    hyg_path = repo / "ci-hygiene.toml"
    hyg_cfg = hygiene.load_config(hyg_path)
    head_tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    head_commit = _git(repo, "rev-parse", "HEAD").strip()
    base_commit = None
    if with_baseline:
        if snapshot == "commit" and changed:
            parent_probe = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD~1"],
                cwd=repo,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            base_commit = (
                parent_probe.stdout.strip()
                if parent_probe.returncode == 0
                else head_commit
            )
        else:
            base_commit = head_commit
    changeset = selection.ChangeSet(
        root=repo,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=base_commit,
        head_commit=head_commit,
        tree=head_tree,
        paths=tuple(changed),
        worktree_dirty=False,
        complete=True,
        snapshot=snapshot,
    )
    hyg_id = hygiene.config_identity(hyg_path, hyg_cfg, root=repo)
    sel = selection.select(changeset, cfg, root=repo, full=full)
    plan_doc = selection.plan(
        sel,
        config=cfg,
        config_path=cfg_path,
        root=repo,
        hygiene_config=hyg_cfg,
        hygiene_config_path=hyg_path,
        effective_profile=effective_profile,
    )
    expected = expected_checks.derive_expected_checks(
        changeset,
        plan_doc["check_scope"],
        config_path=cfg_path,
        consumer="dymzz/engineering-ci",
        hygiene_config=hyg_cfg,
        hygiene_identity=hyg_id,
        selection_config=cfg,
        effective_profile=effective_profile,
    )
    return plan_doc, expected


class _CountingRunner:
    """Wrap real local execution (or stub tool exits) while counting tool invocations."""

    def __init__(self, *, overrides=None):
        self.overrides = overrides or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd, data=None):
        argv_list = [str(item) for item in argv]
        self.calls.append(argv_list)
        for predicate, response in self.overrides.items():
            matched = predicate(argv_list)
            if matched:
                return response(argv_list) if callable(response) else response
        return hygiene._run(argv_list, cwd, data)


def test_actionlint_unparseable_json_keeps_native_exit_and_cannot_satisfy_expected(
    tmp_path,
):
    from test_reconciliation import make_observation, make_routing

    relative = ".github/workflows/ci.yml"
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint",),
        workflows={relative: CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [relative], snapshot="commit")
    raw = "unrecognized native output\n"
    stderr = "native diagnostic\n"
    runner = _CountingRunner(
        overrides={
            (lambda argv: "-version" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"{workflow_analysis.ACTIONLINT_VERSION}\n", ""
                )
            ),
            (lambda argv: "-format" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(argv, 0, raw, stderr)
            ),
        }
    )
    resolution = execution.build_source_resolution(plan_doc, "actionlint", root=repo)
    report = execution.execute(plan_doc, root=repo, runner=runner)
    assert report["status"] == "blocked", report
    assert report["reason"] == "actionlint_output_invalid"
    check = next(item for item in report["checks"] if item["name"] == "actionlint")
    assert check["status"] == "unknown"
    assert check["reason"] == "actionlint_output_invalid"
    assert check["exit_code"] == 0
    assert check["check_contract"]["status"] == "valid"
    native = check["native_result"]
    check_contract.validate_result(native)
    assert native["status"] == "unknown"
    assert native["native_exit_code"] == 0
    assert native["evidence"]["stdout"] == raw
    assert native["evidence"]["stderr"] == stderr
    assert native["evidence"]["limitations"]
    assert native["source_ref"] == resolution["source_ref"]
    assert any(ref.get("path") == relative for ref in native["input_refs"])
    assert check["native_satisfaction"]["status"] == "unsatisfied"
    assert check["native_satisfaction"]["selected_result_ids"] == []

    expected = plan_doc["expected_checks"]
    expected_entry = next(
        item for item in expected["checks"] if item["name"] == "actionlint"
    )
    observation = make_observation(
        "job-1", (), runner_ref=native["runner_ref"], report=report
    )
    del observation["native_results"]
    receipt = reconciliation.reconcile_expected_results(
        expected,
        routing=[make_routing(expected_entry, runner_ref=native["runner_ref"])],
        resolutions=[resolution],
        observations=[observation],
    )
    reconciliation.validate_receipt(receipt)
    entry = next(item for item in receipt["entries"] if item["name"] == "actionlint")
    assert entry["binding_status"] == "insufficient"
    assert entry["reason"] == "result_not_passed"
    assert entry["observed_result_ids"] == [native["result_id"]]
    assert entry["selected_result_ids"] == []
    assert entry["observed_results"][0]["run_ref"] == observation["run_ref"]
    assert entry["observed_results"][0]["attempt_ref"] == observation["attempt_ref"]
    assert entry["observed_results"][0]["report_ref"] == observation["report_ref"]


@pytest.mark.parametrize(
    ("raw", "reason", "inline_status", "inline_exit"),
    [
        ("not JSON\n", "actionlint_output_invalid", "not_executed", None),
        (
            json.dumps(
                [
                    {
                        "message": "SC2086: quote this value",
                        "filepath": ".github/workflows/ci.yml",
                        "line": 8,
                        "column": 1,
                        "kind": "shellcheck",
                    }
                ]
            ),
            "actionlint_exit_status_inconsistent",
            "unknown",
            0,
        ),
    ],
)
def test_invalid_actionlint_result_cannot_pass_inline_shellcheck(
    tmp_path, raw, reason, inline_status, inline_exit
):
    relative = ".github/workflows/ci.yml"
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint", "workflow_shellcheck"),
        workflows={relative: CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [relative])
    debug = "[shellcheck] Run shellcheck for bash script:\n[Linter] shellcheck found 0 errors\n"
    runner = _CountingRunner(
        overrides={
            (lambda argv: "-version" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"{workflow_analysis.ACTIONLINT_VERSION}\n", ""
                )
            ),
            (lambda argv: "--version" in argv and "shellcheck" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"version: {workflow_analysis.SHELLCHECK_VERSION}\n", ""
                )
            ),
            (lambda argv: "-format" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(argv, 0, raw, debug)
            ),
        }
    )
    report = execution.execute(plan_doc, root=repo, runner=runner)
    checks = {item["name"]: item for item in report["checks"]}
    assert report["status"] == "blocked"
    assert checks["actionlint"]["status"] == "unknown"
    assert checks["actionlint"]["reason"] == reason
    assert checks["actionlint"]["native_result"]["native_exit_code"] == 0
    inline = checks["workflow_shellcheck"]
    assert inline["status"] == inline_status
    assert inline["reason"] == reason
    assert inline["native_result"]["status"] == inline_status
    assert inline["native_result"]["native_exit_code"] == inline_exit
    assert inline["actionlint_exit_code"] == 0
    assert inline["native_satisfaction"]["selected_result_ids"] == []


_HOST_PLATFORM = execution._host_platform()
_HOST_PLATFORM_STR = f"{_HOST_PLATFORM['os']}/{_HOST_PLATFORM['arch']}"


def _write_policy_state(tmp_path: Path, rules: list[dict], *, now: dt.datetime):
    from test_security_policy import NOW as POLICY_NOW
    from test_security_policy import policy_document, receive

    doc = policy_document(rules=rules)
    state_path = tmp_path / "policy-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot = receive(doc, state=state_path, now=POLICY_NOW)
    return {
        "snapshot": snapshot,
        "state_path": str(state_path),
        "selection_id": "sel-workflow-security",
        "selection_policy_revision": "rev-1",
        "protected_profile": "ci-security",
        "platform": dict(_HOST_PLATFORM),
        "now": POLICY_NOW,
    }


def test_controlled_check_registry_and_partition():
    assert set(check_contract.CHECK_IDS.values()) == (
        check_contract.INTERNAL_CHECK_IDS | check_contract.PROCESS_CHECK_IDS
    )
    assert not (check_contract.INTERNAL_CHECK_IDS & check_contract.PROCESS_CHECK_IDS)
    for name in ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"):
        definition = check_contract.definition_for(name)
        assert definition is not None
        assert definition.check_id in check_contract.PROCESS_CHECK_IDS
        assert len(definition.tool_requirements) == 1
    sc_def = check_contract.definition_for("shellcheck")
    sc_alt_ids = {
        alt.access_id for req in sc_def.tool_requirements for alt in req.alternatives
    }
    assert sc_alt_ids == {"shellcheck/check"}
    wf_sc_def = check_contract.definition_for("workflow_shellcheck")
    wf_sc_alt_ids = {
        alt.access_id for req in wf_sc_def.tool_requirements for alt in req.alternatives
    }
    assert wf_sc_alt_ids == {"actionlint/shellcheck-inline"}


def test_selection_expected_checks_v1_and_v2_binding(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/check.sh": "#!/bin/sh\necho ok\n"},
    )
    plan_v1, exp_v1 = _build_plan_and_expected(
        repo, [".github/workflows/ci.yml", "scripts/check.sh"]
    )
    profile = expected_checks.build_effective_profile(
        profile_ref=check_contract.profile_ref("eci/default", "1.0.0"),
        profile_revision="rev-1",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=[
            "whitespace",
            "actionlint",
            "shellcheck",
            "workflow_shellcheck",
            "zizmor",
        ],
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in (
                "whitespace",
                "actionlint",
                "shellcheck",
                "workflow_shellcheck",
                "zizmor",
            )
        ],
        domain_complete=True,
        authority_verified=True,
    )
    # Attach independent [effective_profile] approval binding in ci-selection.toml
    binding = profile["approval_binding"]
    declared = profile["declared_checks"]
    cfg_path = repo / "ci-selection.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + f"""
[effective_profile]
profile_ref = {{ name = "{profile["profile_ref"]["name"]}", version = "{profile["profile_ref"]["version"]}" }}
profile_revision = "{profile["profile_revision"]}"
approval_source = "{binding["approval_source"]}"
approval_digest = "{binding["approval_digest"]}"
effective_at = "{profile["effective_at"]}"
declared_checks = {json.dumps(declared)}
""",
        encoding="utf-8",
    )
    cfg = selection.load_config(cfg_path)
    plan_v2, exp_v2 = _build_plan_and_expected(
        repo,
        [".github/workflows/ci.yml", "scripts/check.sh"],
        effective_profile=profile,
    )
    scope_by_name = {item["name"]: item for item in plan_v1["check_scope"]}
    assert scope_by_name["actionlint"]["status"] == "selected"
    assert scope_by_name["shellcheck"]["status"] == "selected"
    assert scope_by_name["workflow_shellcheck"]["status"] == "selected"
    assert scope_by_name["zizmor"]["status"] == "selected"
    v2_by_name = {entry["name"]: entry for entry in exp_v2["checks"]}
    assert exp_v2["definitions_status"] == "domain_complete"
    assert exp_v2["status"] == "complete"
    assert v2_by_name["actionlint"]["rule_status"] == "resolved"
    assert v2_by_name["shellcheck"]["rule_status"] == "resolved"
    assert v2_by_name["workflow_shellcheck"]["rule_status"] == "resolved"
    assert v2_by_name["zizmor"]["rule_status"] == "resolved"
    # v1 preserves expected input_refs
    v1_by_name = {entry["name"]: entry for entry in exp_v1["checks"]}
    assert v1_by_name["shellcheck"]["definition_status"] == "resolved"
    assert v1_by_name["workflow_shellcheck"]["definition_status"] == "resolved"
    assert plan_v2["selection"]["checks"] == [
        "actionlint",
        "shellcheck",
        "workflow_shellcheck",
        "zizmor",
    ]
    assert cfg.checks == ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor")


def test_real_tools_positive_clean_and_single_shared_actionlint_run(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    rules = expected_checks.governed_domain_rules(
        repo, config_path=repo / "ci-selection.toml"
    )
    profile = expected_checks.build_effective_profile(
        profile_ref=check_contract.profile_ref("eci/default", 1),
        profile_revision="rev-1",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=[
            "whitespace",
            "actionlint",
            "shellcheck",
            "workflow_shellcheck",
            "zizmor",
        ],
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in (
                "whitespace",
                "actionlint",
                "shellcheck",
                "workflow_shellcheck",
                "zizmor",
            )
        ],
        domain_complete=True,
        authority_verified=True,
        governed_rules=rules,
    )
    plan_doc, _ = _build_plan_and_expected(
        repo,
        [".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=profile,
    )
    runner = _CountingRunner()
    report = execution.execute(plan_doc, root=repo, runner=runner)

    assert report["status"] == "passed", report
    assert report["exit_code"] == 0
    by_name = {entry["name"]: entry for entry in report["checks"]}
    for name in ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"):
        entry = by_name[name]
        assert entry["status"] == "passed", entry
        native = entry["native_result"]
        assert native["status"] == "passed"
        assert native["tool"]["version"] is not None
        assert entry["native_satisfaction"]["status"] == "satisfied"
        # Single CheckSatisfaction + ExpectedChecks verification against real Result
        definition = check_contract.definition_for(name)
        sat = check_contract.evaluate_check_satisfaction(
            definition,
            entry["native_results"],
        )
        assert sat["status"] == "satisfied"

    sc_evidence = by_name["shellcheck"]["native_result"]["evidence"]
    assert sc_evidence["coverage"]["standalone_shell"] is True
    assert sc_evidence["coverage"]["per_script_clean_receipts_available"] is False
    wf_sc_evidence = by_name["workflow_shellcheck"]["native_result"]["evidence"]
    assert wf_sc_evidence["coverage"]["workflow_inline_shell"] is True
    assert wf_sc_evidence["shared_actionlint"] is True
    # Actionlint main execution ran ONCE (excluding -version probe), shared with workflow_shellcheck!
    actionlint_scans = [
        call
        for call in runner.calls
        if "actionlint" in " ".join(call) and "-format" in call
    ]
    assert len(actionlint_scans) == 1


def test_real_tools_dag_mode_shares_single_actionlint_execution(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
        dependency_edges=[{"from": "actionlint", "to": "workflow_shellcheck"}],
    )
    plan_doc, _ = _build_plan_and_expected(
        repo, [".github/workflows/ci.yml", "scripts/ok.sh"]
    )
    runner = _CountingRunner()
    report = execution.execute(plan_doc, root=repo, runner=runner)
    assert report["status"] == "passed", report
    actionlint_scans = [
        call
        for call in runner.calls
        if "actionlint" in " ".join(call) and "-format" in call
    ]
    assert len(actionlint_scans) == 1


def test_real_tools_valid_actionlint_still_fails_zizmor_unpinned_uses(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint", "workflow_shellcheck", "zizmor"),
        workflows={".github/workflows/valid.yml": UNPINNED_VALID_ACTIONLINT_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/valid.yml"])
    report = execution.execute(plan_doc, root=repo)

    assert report["status"] == "failed"
    assert report["exit_code"] == 1
    by_name = {entry["name"]: entry for entry in report["checks"]}
    assert by_name["actionlint"]["status"] == "passed"
    assert by_name["actionlint"]["native_result"]["native_exit_code"] == 0
    assert by_name["workflow_shellcheck"]["status"] == "passed"
    assert by_name["zizmor"]["status"] == "failed"
    assert by_name["zizmor"]["native_result"]["native_exit_code"] == 14
    rules = {
        item["rule"]
        for item in by_name["zizmor"]["native_result"]["evidence"]["findings"]
    }
    assert "unpinned-uses" in rules


def test_real_tools_inline_shellcheck_finding_and_standalone_failure(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint", "shellcheck", "workflow_shellcheck"),
        workflows={".github/workflows/inline_sc.yml": INLINE_SC2086_WORKFLOW},
        shells={"scripts/bad.sh": "#!/bin/sh\necho $BAD_VAR\n"},
    )
    plan_doc, _ = _build_plan_and_expected(
        repo, [".github/workflows/inline_sc.yml", "scripts/bad.sh"]
    )
    report = execution.execute(plan_doc, root=repo)

    assert report["status"] == "failed"
    by_name = {entry["name"]: entry for entry in report["checks"]}
    assert by_name["actionlint"]["status"] == "passed"
    assert by_name["actionlint"]["native_result"]["native_exit_code"] == 0
    assert by_name["workflow_shellcheck"]["status"] == "failed"
    assert by_name["workflow_shellcheck"]["native_result"]["native_exit_code"] == 1
    wf_sc_ev = by_name["workflow_shellcheck"]["native_result"]["evidence"]
    assert any(
        f["rule"] == "shellcheck" and "SC2086" in f["message"]
        for f in wf_sc_ev["findings"]
    )
    assert by_name["shellcheck"]["status"] == "failed"
    assert by_name["shellcheck"]["native_result"]["native_exit_code"] == 1
    sc_rules = {
        f["rule"]
        for f in by_name["shellcheck"]["native_result"]["evidence"]["findings"]
    }
    assert "SC2086" in sc_rules


def test_disabled_or_syntax_failed_actionlint_never_counts_as_shellcheck_pass(tmp_path):
    # Case A: actionlint syntactically fails without emitting ShellCheck findings ->
    # workflow_shellcheck MUST stay not_executed, never passed.
    repo_a, _ = _init_repo(
        tmp_path / "case_a",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/broken.yml": SYNTAX_BROKEN_WORKFLOW},
    )
    plan_a, _ = _build_plan_and_expected(repo_a, [".github/workflows/broken.yml"])
    rep_a = execution.execute(plan_a, root=repo_a)
    by_name_a = {entry["name"]: entry for entry in rep_a["checks"]}
    assert by_name_a["actionlint"]["status"] == "failed"
    assert by_name_a["workflow_shellcheck"]["status"] == "not_executed"
    assert by_name_a["workflow_shellcheck"]["native_result"]["native_exit_code"] is None
    assert (
        by_name_a["workflow_shellcheck"]["reason"]
        == "actionlint_failed_without_shellcheck_verdict"
    )
    assert (
        by_name_a["workflow_shellcheck"]["coverage"]["workflow_inline_shell"] is False
    )

    # Case B: shellcheck_inline = false disables inline ShellCheck in ci-selection.toml ->
    # workflow_shellcheck becomes not_applicable (shellcheck_inline_disabled), NOT passed!
    repo_b, _ = _init_repo(
        tmp_path / "case_b",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        workflow_checks_extra="[workflow_checks]\nshellcheck_inline = false\n",
    )
    plan_b, _ = _build_plan_and_expected(repo_b, [".github/workflows/ci.yml"])
    scope_b = {item["name"]: item for item in plan_b["check_scope"]}
    assert scope_b["workflow_shellcheck"]["status"] == "not_applicable"
    assert scope_b["workflow_shellcheck"]["reason"] == "shellcheck_inline_disabled"
    rep_b = execution.execute(plan_b, root=repo_b)
    by_name_b = {entry["name"]: entry for entry in rep_b["checks"]}
    assert by_name_b["actionlint"]["status"] == "passed"
    assert "workflow_shellcheck" not in by_name_b

    # Case C: shellcheck binary / uvx unavailable fails closed as not_executed!
    repo_c, _ = _init_repo(
        tmp_path / "case_c",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_c, _ = _build_plan_and_expected(repo_c, [".github/workflows/ci.yml"])
    missing_sc_runner = _CountingRunner(
        overrides={
            (lambda argv: "--version" in argv and "shellcheck" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 127, "", "shellcheck not installed"
                )
            ),
            (lambda argv: "-version" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, workflow_analysis.ACTIONLINT_VERSION + "\n", ""
                )
            ),
        }
    )
    rep_c = execution.execute(plan_c, root=repo_c, runner=missing_sc_runner)
    by_name_c = {entry["name"]: entry for entry in rep_c["checks"]}
    assert by_name_c["workflow_shellcheck"]["status"] == "not_executed"
    assert by_name_c["workflow_shellcheck"]["reason"] == "shellcheck_unprepared"
    assert rep_c["status"] == "blocked"
    assert rep_c["exit_code"] == 5


def test_protected_admission_fail_closed_and_allowed(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    counting = _CountingRunner()

    # Protected run without admission state fails closed without running tool.
    plan_doc["protected_profile"] = "ci-security"
    blocked = execution.execute(plan_doc, root=repo, runner=counting)
    assert blocked["status"] == "blocked"
    assert blocked["exit_code"] == 5
    blocked_al = next(c for c in blocked["checks"] if c["name"] == "actionlint")
    assert blocked_al["status"] == "not_executed"
    assert blocked_al["reason"] == "policy_admission_missing"
    assert not any("actionlint" in " ".join(c) for c in counting.calls)

    # Protected run with explicit deny rule fails closed without running tool.
    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    deny_adm = _write_policy_state(
        tmp_path / "deny",
        [
            {
                "rule_id": "deny-actionlint",
                "effect": "deny",
                "reason": "maintenance_block",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": None,
                    "source": None,
                    "digest": None,
                },
            }
        ],
        now=now,
    )
    denied = execution.execute(
        plan_doc, root=repo, runner=counting, policy_admission=deny_adm
    )
    assert denied["status"] == "blocked"
    assert denied["exit_code"] == 5
    denied_al = next(c for c in denied["checks"] if c["name"] == "actionlint")
    assert denied_al["status"] == "not_executed"
    assert denied_al["reason"] == "matched_deny"
    assert not any("actionlint" in " ".join(c) for c in counting.calls)

    # Protected run with signed allow rule permits execution.
    allow_adm = _write_policy_state(
        tmp_path / "allow",
        [
            {
                "rule_id": "allow-actionlint",
                "effect": "allow",
                "reason": "approved",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": None,
                },
            }
        ],
        now=now,
    )
    allowed = execution.execute(
        plan_doc, root=repo, runner=counting, policy_admission=allow_adm
    )
    assert allowed["status"] == "passed", allowed
    allowed_al = next(c for c in allowed["checks"] if c["name"] == "actionlint")
    assert allowed_al["status"] == "passed"


def test_omitted_workflow_check_from_plan_blocks_execution(tmp_path):
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint", "zizmor"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    # Simulate an incomplete planner omitting zizmor from check_scope/expected_checks
    # while ci-selection.toml (inputs.config) still requires zizmor.
    plan_doc["check_scope"] = [
        item for item in plan_doc["check_scope"] if item["name"] != "zizmor"
    ]
    plan_doc["selection"]["checks"] = [
        name for name in plan_doc["selection"]["checks"] if name != "zizmor"
    ]
    cfg_path = repo / "ci-selection.toml"
    hyg_path = repo / "ci-hygiene.toml"
    cfg = selection.load_config(cfg_path)
    hyg_cfg = hygiene.load_config(hyg_path)
    head_tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    head_commit = _git(repo, "rev-parse", "HEAD").strip()
    cs = selection.ChangeSet(
        root=repo,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=head_commit,
        head_commit=head_commit,
        tree=head_tree,
        paths=(".github/workflows/ci.yml",),
        worktree_dirty=False,
        complete=True,
        snapshot="worktree",
    )
    plan_doc["expected_checks"] = expected_checks.derive_expected_checks(
        cs,
        plan_doc["check_scope"],
        config_path=cfg_path,
        content_binding=plan_doc["git"].get("content_binding"),
        hygiene_config=hyg_cfg,
        hygiene_identity=hygiene.config_identity(hyg_path, hyg_cfg, root=repo),
        selection_config=cfg,
    )
    report = execution.execute(plan_doc, root=repo)
    assert report["status"] == "blocked"
    assert report["exit_code"] == 5
    assert report["reason"] == "configured_check_omitted_from_plan"


def test_p0_1_separate_shellcheck_and_workflow_shellcheck_native_results(tmp_path):
    # Counterexample 1: standalone .sh is CLEAN while workflow has inline SC2086.
    # Standalone shellcheck MUST pass with genuine exit=0 while workflow_shellcheck fails
    # with genuine exit=1 and valid independent CheckContract NativeResults.
    repo1, _ = _init_repo(
        tmp_path / "c1",
        checks=("shellcheck", "workflow_shellcheck"),
        workflows={".github/workflows/inline_sc.yml": INLINE_SC2086_WORKFLOW},
        shells={"scripts/clean.sh": '#!/bin/sh\necho "clean"\n'},
    )
    plan1, _ = _build_plan_and_expected(
        repo1, [".github/workflows/inline_sc.yml", "scripts/clean.sh"]
    )
    rep1 = execution.execute(plan1, root=repo1)
    assert rep1["status"] == "failed"
    by1 = {entry["name"]: entry for entry in rep1["checks"]}
    sc1 = by1["shellcheck"]
    wf_sc1 = by1["workflow_shellcheck"]
    assert sc1["status"] == "passed"
    assert sc1["native_result"]["native_exit_code"] == 0
    assert sc1["native_result"]["tool"]["access_id"] == "shellcheck/check"
    assert sc1["check_contract"]["status"] == "valid"
    check_contract.validate_result(sc1["native_result"])
    assert (
        check_contract.evaluate_check_satisfaction(
            check_contract.definition_for("shellcheck"), sc1["native_results"]
        )["status"]
        == "satisfied"
    )
    assert wf_sc1["status"] == "failed"
    assert wf_sc1["native_result"]["native_exit_code"] == 1
    assert (
        wf_sc1["native_result"]["tool"]["access_id"] == "actionlint/shellcheck-inline"
    )
    assert wf_sc1["check_contract"]["status"] == "valid"
    check_contract.validate_result(wf_sc1["native_result"])
    assert (
        check_contract.evaluate_check_satisfaction(
            check_contract.definition_for("workflow_shellcheck"),
            wf_sc1["native_results"],
        )["status"]
        == "unsatisfied"
    )

    # Counterexample 2: standalone .sh is CLEAN while workflow fails YAML syntax.
    # Standalone shellcheck passes (exit=0), workflow_shellcheck MUST stay not_executed
    # (exit=None) rather than sharing exit=0 or reusing non-zero exit.
    repo2, _ = _init_repo(
        tmp_path / "c2",
        checks=("actionlint", "shellcheck", "workflow_shellcheck"),
        workflows={".github/workflows/broken.yml": SYNTAX_BROKEN_WORKFLOW},
        shells={"scripts/clean.sh": '#!/bin/sh\necho "clean"\n'},
    )
    plan2, _ = _build_plan_and_expected(
        repo2, [".github/workflows/broken.yml", "scripts/clean.sh"]
    )
    rep2 = execution.execute(plan2, root=repo2)
    by2 = {entry["name"]: entry for entry in rep2["checks"]}
    assert by2["shellcheck"]["status"] == "passed"
    assert by2["shellcheck"]["native_result"]["native_exit_code"] == 0
    assert by2["actionlint"]["status"] == "failed"
    assert by2["workflow_shellcheck"]["status"] == "not_executed"
    assert by2["workflow_shellcheck"]["native_result"]["native_exit_code"] is None
    assert by2["workflow_shellcheck"]["check_contract"]["status"] == "valid"
    check_contract.validate_result(by2["workflow_shellcheck"]["native_result"])


def test_p0_2_composite_admission_and_shared_cache_revocation(tmp_path):
    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint", "shellcheck", "workflow_shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    plan_doc, _ = _build_plan_and_expected(
        repo, [".github/workflows/ci.yml", "scripts/ok.sh"]
    )
    plan_doc["protected_profile"] = "ci-security"

    allow_al = {
        "rule_id": "allow-actionlint",
        "effect": "allow",
        "reason": "approved",
        "asset": {
            "tool_id": "actionlint",
            "access_id": "actionlint/check",
            "version": workflow_analysis.ACTIONLINT_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": None,
        },
    }
    deny_al = {
        "rule_id": "deny-actionlint",
        "effect": "deny",
        "reason": "blocked",
        "asset": {
            "tool_id": "actionlint",
            "access_id": "actionlint/check",
            "version": workflow_analysis.ACTIONLINT_VERSION,
            "platform": None,
            "source": None,
            "digest": None,
        },
    }
    allow_sc = {
        "rule_id": "allow-shellcheck",
        "effect": "allow",
        "reason": "approved",
        "asset": {
            "tool_id": "shellcheck",
            "access_id": "shellcheck/check",
            "version": workflow_analysis.SHELLCHECK_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": None,
        },
    }
    deny_sc = {
        "rule_id": "deny-shellcheck",
        "effect": "deny",
        "reason": "blocked",
        "asset": {
            "tool_id": "shellcheck",
            "access_id": "shellcheck/check",
            "version": workflow_analysis.SHELLCHECK_VERSION,
            "platform": None,
            "source": None,
            "digest": None,
        },
    }

    # Case A: actionlint allowed + shellcheck denied -> workflow_shellcheck and shellcheck
    # both fail closed before any subprocess/probe; actionlint runs ONLY with -shellcheck=.
    adm_a = _write_policy_state(tmp_path / "adm_a", [allow_al, deny_sc], now=now)
    calls_a = _CountingRunner()
    rep_a = execution.execute(
        plan_doc, root=repo, runner=calls_a, policy_admission=adm_a
    )
    by_a = {c["name"]: c for c in rep_a["checks"]}
    assert by_a["actionlint"]["status"] == "passed"
    assert (
        by_a["actionlint"]["native_result"]["evidence"]["coverage"][
            "shellcheck_inline_enabled"
        ]
        is False
    )
    assert by_a["workflow_shellcheck"]["status"] == "not_executed"
    assert by_a["workflow_shellcheck"]["reason"] == "matched_deny"
    assert by_a["shellcheck"]["status"] == "not_executed"
    assert by_a["shellcheck"]["reason"] == "matched_deny"
    assert not any("shellcheck-py" in " ".join(c) for c in calls_a.calls)
    assert not any(c and "shellcheck" in Path(c[0]).name for c in calls_a.calls)
    al_scans_a = [c for c in calls_a.calls if "-format" in c]
    assert al_scans_a and all("-shellcheck=" in c for c in al_scans_a)

    # Case B: workflow_shellcheck selected + actionlint denied + standalone shellcheck allowed ->
    # zero actionlint invocations, workflow_shellcheck blocked, standalone shellcheck passes!
    adm_b = _write_policy_state(tmp_path / "adm_b", [deny_al, allow_sc], now=now)
    calls_b = _CountingRunner()
    rep_b = execution.execute(
        plan_doc, root=repo, runner=calls_b, policy_admission=adm_b
    )
    by_b = {c["name"]: c for c in rep_b["checks"]}
    assert by_b["actionlint"]["status"] == "not_executed"
    assert by_b["actionlint"]["reason"] == "matched_deny"
    assert by_b["workflow_shellcheck"]["status"] == "not_executed"
    assert by_b["workflow_shellcheck"]["reason"] == "matched_deny"
    assert by_b["shellcheck"]["status"] == "passed"
    assert not any("actionlint" in " ".join(c) for c in calls_b.calls)

    # Case C: Cached facts in shared_cache from an allowed run MUST NOT be reused when
    # policy revokes permission in a subsequent run.
    allow_inline_al = {
        **allow_al,
        "rule_id": "allow-actionlint-inline",
        "asset": {
            **allow_al["asset"],
            "access_id": "actionlint/shellcheck-inline",
        },
    }
    allow_inline_sc = {
        **allow_sc,
        "rule_id": "allow-shellcheck-inline",
        "asset": {
            **allow_sc["asset"],
            "access_id": "actionlint/shellcheck-inline",
        },
    }
    adm_allow_both = _write_policy_state(
        tmp_path / "adm_both",
        [allow_al, allow_sc, allow_inline_al, allow_inline_sc],
        now=now,
    )
    wf_sc_item = next(
        c for c in plan_doc["check_scope"] if c["name"] == "workflow_shellcheck"
    )
    shared_cache: dict = {}
    calls_c1 = _CountingRunner()
    rep_c1 = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=calls_c1,
        policy_admission=adm_allow_both,
        shared_cache=shared_cache,
    )
    assert rep_c1["status"] == "passed", rep_c1
    assert shared_cache  # Cache populated from allowed run.

    calls_c2 = _CountingRunner()
    rep_c2 = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=calls_c2,
        policy_admission=adm_a,
        shared_cache=shared_cache,
    )
    assert rep_c2["status"] == "not_executed"
    assert rep_c2["reason"] == "matched_deny"
    assert not calls_c2.calls


def test_p1_1_actionlint_vs_workflow_shellcheck_independent_exit(tmp_path):
    # Scenario 1: workflow has ONLY inline SC2086 (no workflow syntax error) ->
    # actionlint MUST run independently with -shellcheck= and pass with genuine exit=0,
    # while workflow_shellcheck fails with exit=1 and SC2086.
    repo1, _ = _init_repo(
        tmp_path / "only_sc",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/inline_sc.yml": INLINE_SC2086_WORKFLOW},
    )
    plan1, _ = _build_plan_and_expected(repo1, [".github/workflows/inline_sc.yml"])
    calls1 = _CountingRunner()
    rep1 = execution.execute(plan1, root=repo1, runner=calls1)
    by1 = {c["name"]: c for c in rep1["checks"]}
    assert by1["actionlint"]["status"] == "passed"
    assert by1["actionlint"]["native_result"]["native_exit_code"] == 0
    assert (
        by1["actionlint"]["native_result"]["evidence"]["coverage"][
            "shellcheck_inline_enabled"
        ]
        is False
    )
    assert by1["workflow_shellcheck"]["status"] == "failed"
    assert by1["workflow_shellcheck"]["native_result"]["native_exit_code"] == 1
    assert any(
        f["rule"] == "shellcheck" and "SC2086" in f["message"]
        for f in by1["workflow_shellcheck"]["native_result"]["evidence"]["findings"]
    )
    al_scans = [c for c in calls1.calls if "-format" in c]
    assert len(al_scans) == 2
    assert any("-shellcheck=" not in c for c in al_scans)
    assert any("-shellcheck=" in c for c in al_scans)

    # Scenario 2: ONLY workflow syntax error -> actionlint fails, workflow_shellcheck not_executed.
    repo2, _ = _init_repo(
        tmp_path / "only_syntax",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/broken.yml": SYNTAX_BROKEN_WORKFLOW},
    )
    plan2, _ = _build_plan_and_expected(repo2, [".github/workflows/broken.yml"])
    rep2 = execution.execute(plan2, root=repo2)
    by2 = {c["name"]: c for c in rep2["checks"]}
    assert by2["actionlint"]["status"] == "failed"
    assert by2["actionlint"]["native_result"]["native_exit_code"] != 0
    assert by2["workflow_shellcheck"]["status"] == "not_executed"
    assert by2["workflow_shellcheck"]["native_result"]["native_exit_code"] is None

    # Scenario 3: BOTH workflow syntax error (bad runner/uses or step syntax) AND inline SC2086 ->
    # both actionlint and workflow_shellcheck fail independently!
    both_yml = """\
name: both
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  lint:
    runs-on: [self-hosted, unknown-label-never-valid]
    steps:
      - shell: bash
        run: echo $UNQUOTED
  bad_syntax:
    needs: missing-job
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
    repo3, _ = _init_repo(
        tmp_path / "both",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/both.yml": both_yml},
    )
    plan3, _ = _build_plan_and_expected(repo3, [".github/workflows/both.yml"])
    rep3 = execution.execute(plan3, root=repo3)
    by3 = {c["name"]: c for c in rep3["checks"]}
    assert by3["actionlint"]["status"] == "failed"
    assert by3["actionlint"]["native_result"]["native_exit_code"] == 1
    assert by3["actionlint"]["native_result"]["evidence"]["findings"]
    assert by3["workflow_shellcheck"]["status"] == "failed"
    assert by3["workflow_shellcheck"]["native_result"]["native_exit_code"] == 1
    assert any(
        f["rule"] == "shellcheck" and "SC2086" in f["message"]
        for f in by3["workflow_shellcheck"]["native_result"]["evidence"]["findings"]
    )


def test_p1_2_config_only_triggers_and_expected_checks(tmp_path):
    def build_for_diff(
        repo: Path, base_commit: str, paths: list[str], *, full: bool = False
    ):
        cfg_path = repo / "ci-selection.toml"
        cfg = selection.load_config(cfg_path)
        hyg_path = repo / "ci-hygiene.toml"
        hyg_cfg = hygiene.load_config(hyg_path)
        head_commit = _git(repo, "rev-parse", "HEAD").strip()
        head_tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
        cs = selection.ChangeSet(
            root=repo,
            base_ref="origin/main",
            head_ref="HEAD",
            base_commit=base_commit,
            head_commit=head_commit,
            tree=head_tree,
            paths=tuple(paths),
            worktree_dirty=False,
            complete=True,
            snapshot="worktree",
        )
        sel = selection.select(cs, cfg, root=repo, full=full)
        plan_doc = selection.plan(
            sel,
            config=cfg,
            config_path=cfg_path,
            root=repo,
            hygiene_config=hyg_cfg,
            hygiene_config_path=hyg_path,
        )
        exp = expected_checks.derive_expected_checks(
            cs,
            plan_doc["check_scope"],
            config_path=cfg_path,
            consumer="dymzz/engineering-ci",
            hygiene_config=hyg_cfg,
            hygiene_identity=hygiene.config_identity(hyg_path, hyg_cfg, root=repo),
            selection_config=cfg,
        )
        return plan_doc, exp

    repo, base_sha = _init_repo(
        tmp_path,
        checks=("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "ok"\n'},
        workflow_checks_extra="[workflow_checks]\nshellcheck_inline = true\nzizmor_offline = true\n",
    )
    cfg_path = repo / "ci-selection.toml"
    base_cfg_text = cfg_path.read_text(encoding="utf-8")

    # Positive 1: config-only zizmor_persona change triggers zizmor (and preserves expected_checks)
    # while leaving actionlint/shellcheck/workflow_shellcheck not_applicable.
    cfg_path.write_text(
        base_cfg_text.replace(
            "zizmor_offline = true",
            'zizmor_offline = true\nzizmor_persona = "pedantic"',
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "zizmor persona change")
    p1, e1 = build_for_diff(repo, base_sha, ["ci-selection.toml"])
    s1 = {item["name"]: item for item in p1["check_scope"]}
    assert s1["zizmor"]["status"] == "selected"
    assert s1["zizmor"]["inputs"] == [".github/workflows/ci.yml"]
    assert s1["actionlint"]["status"] == "not_applicable"
    assert s1["shellcheck"]["status"] == "not_applicable"
    assert s1["workflow_shellcheck"]["status"] == "not_applicable"
    e1_names = {entry["name"]: entry for entry in e1["checks"]}
    assert e1_names["zizmor"]["applicability"]["status"] == "selected"
    assert e1_names["zizmor"]["input_refs"] == [
        {"kind": "changed_path", "path": ".github/workflows/ci.yml"}
    ]

    # Negative (equivalence): changing only a comment in ci-selection.toml triggers NO checks.
    head1 = _git(repo, "rev-parse", "HEAD").strip()
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + "\n# harmless comment change\n",
        encoding="utf-8",
    )
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "comment-only change")
    p_eq, e_eq = build_for_diff(repo, head1, ["ci-selection.toml"])
    s_eq = {item["name"]: item for item in p_eq["check_scope"]}
    for name in ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"):
        assert s_eq[name]["status"] == "not_applicable"
    e_eq_names = {entry["name"]: entry for entry in e_eq["checks"]}
    assert e_eq_names["zizmor"]["applicability"]["status"] == "not_applicable"

    # Positive 2: shellcheck_inline flipped false -> true triggers workflow_shellcheck only.
    cfg_path.write_text(
        base_cfg_text.replace("shellcheck_inline = true", "shellcheck_inline = false"),
        encoding="utf-8",
    )
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "disable inline shellcheck")
    head_disabled = _git(repo, "rev-parse", "HEAD").strip()
    cfg_path.write_text(base_cfg_text, encoding="utf-8")
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "re-enable inline shellcheck")
    p2, e2 = build_for_diff(repo, head_disabled, ["ci-selection.toml"])
    s2 = {item["name"]: item for item in p2["check_scope"]}
    assert s2["workflow_shellcheck"]["status"] == "selected"
    assert s2["workflow_shellcheck"]["inputs"] == [".github/workflows/ci.yml"]
    assert s2["actionlint"]["status"] == "not_applicable"
    assert s2["zizmor"]["status"] == "not_applicable"
    assert s2["shellcheck"]["status"] == "not_applicable"
    e2_names = {entry["name"]: entry for entry in e2["checks"]}
    assert e2_names["workflow_shellcheck"]["applicability"]["status"] == "selected"
    assert e2_names["workflow_shellcheck"]["input_refs"] == [
        {"kind": "changed_path", "path": ".github/workflows/ci.yml"}
    ]

    # Positive 3: full=True triggers all enabled workflow/script checks even with non-workflow diff.
    head_enabled = _git(repo, "rev-parse", "HEAD").strip()
    p3, _ = build_for_diff(repo, head_enabled, ["README.md"], full=True)
    s3 = {item["name"]: item for item in p3["check_scope"]}
    for name in ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"):
        assert s3[name]["status"] == "selected", (name, s3[name])


def test_pwsh_only_and_unproven_debug_never_satisfy_workflow_shellcheck(tmp_path):
    # P0-1: pwsh-only workflow has zero applicable inline POSIX shell steps ->
    # actionlint passes, but workflow_shellcheck MUST report not_applicable (NOT passed)
    # and MUST return "unsatisfied" against an explicit Required ExpectedCheck.
    repo_pwsh, _ = _init_repo(
        tmp_path / "pwsh",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/pwsh.yml": PWSH_ONLY_WORKFLOW},
    )
    plan_pwsh, _ = _build_plan_and_expected(repo_pwsh, [".github/workflows/pwsh.yml"])
    rep_pwsh = execution.execute(plan_pwsh, root=repo_pwsh)
    by_pwsh = {c["name"]: c for c in rep_pwsh["checks"]}
    assert by_pwsh["actionlint"]["status"] == "passed"
    wf_sc = by_pwsh["workflow_shellcheck"]
    assert wf_sc["status"] == "not_applicable"
    assert wf_sc["reason"] == "no_applicable_inline_shell_steps"
    assert wf_sc["coverage"]["workflow_inline_shell"] is False
    assert wf_sc["coverage"]["inline_shell_steps_invoked"] == 0
    wf_sc_def = check_contract.definition_for("workflow_shellcheck")
    nr = wf_sc["native_result"]
    assert nr["native_exit_code"] == 0
    assert nr["status"] == "not_applicable"
    req_expected = {
        "check_id": wf_sc_def.check_id,
        "definition_version": wf_sc_def.definition_version,
        "rule_ref": nr["check"]["rule_ref"],
        "source_ref": {
            **nr["source_ref"],
            "binding_status": "content_digest",
            "scope_kind": "check_input_closure",
        },
    }
    satisfaction_no_exp = check_contract.evaluate_check_satisfaction(
        wf_sc_def, wf_sc["native_results"]
    )
    assert satisfaction_no_exp["status"] == "unsatisfied"
    satisfaction = check_contract.evaluate_check_satisfaction(
        wf_sc_def, wf_sc["native_results"], expected=req_expected
    )
    assert satisfaction["status"] == "unsatisfied"

    # P0-2: If actionlint -debug output lacks shellcheck execution proof -> fail closed not_executed.
    repo_unproven, _ = _init_repo(
        tmp_path / "unproven",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/bash.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_unp, _ = _build_plan_and_expected(
        repo_unproven, [".github/workflows/bash.yml"]
    )
    unproven_runner = _CountingRunner(
        overrides={
            (lambda argv: "-version" in argv and "actionlint" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"{workflow_analysis.ACTIONLINT_VERSION}\n", ""
                )
            ),
            (lambda argv: "--version" in argv and "shellcheck" in " ".join(argv)): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"version: {workflow_analysis.SHELLCHECK_VERSION}\n", ""
                )
            ),
            (lambda argv: "actionlint" in " ".join(argv) and "-format" in argv): (
                lambda argv: subprocess.CompletedProcess(argv, 0, "[]\n", "")
            ),
        }
    )
    rep_unp = execution.execute(plan_unp, root=repo_unproven, runner=unproven_runner)
    by_unp = {c["name"]: c for c in rep_unp["checks"]}
    wf_unp = by_unp["workflow_shellcheck"]
    assert wf_unp["status"] == "not_executed"
    assert wf_unp["reason"] == "shellcheck_execution_unproven"
    assert wf_unp["native_result"]["native_exit_code"] is None
    assert rep_unp["status"] == "blocked"


def test_shellcheck_rcfile_isolation_and_config_tracking(tmp_path):
    # Case A: ambient .shellcheckrc exists, shellcheck_config is NOT declared ->
    # execution MUST pass --norc so ambient .shellcheckrc cannot weaken standalone shellcheck.
    repo_amb, _ = _init_repo(
        tmp_path / "ambient",
        checks=("shellcheck",),
        shells={"scripts/warn.sh": '#!/bin/sh\nval="hello world"\necho $val\n'},
    )
    (repo_amb / ".shellcheckrc").write_text(
        "disable=SC2086\n", encoding="utf-8", newline="\n"
    )
    _git(repo_amb, "add", ".shellcheckrc")
    _git(repo_amb, "commit", "-q", "-m", "add ambient shellcheckrc")
    plan_amb, _ = _build_plan_and_expected(repo_amb, ["scripts/warn.sh"])
    calls_amb = _CountingRunner()
    rep_amb = execution.execute(plan_amb, root=repo_amb, runner=calls_amb)
    by_amb = {c["name"]: c for c in rep_amb["checks"]}
    assert by_amb["shellcheck"]["status"] == "failed"
    assert by_amb["shellcheck"]["native_result"]["native_exit_code"] == 1
    assert any(
        f["rule"] == "SC2086"
        for f in by_amb["shellcheck"]["native_result"]["evidence"]["findings"]
    )
    sc_scans_amb = [c for c in calls_amb.calls if "--format=json1" in c]
    assert sc_scans_amb and all("--norc" in c for c in sc_scans_amb)

    # Case B: declared shellcheck_config = ".shellcheckrc" passes --rcfile=.shellcheckrc,
    # applies its rule, AND triggers shellcheck + expected_checks when .shellcheckrc changes.
    repo_cfg, base_sha = _init_repo(
        tmp_path / "declared",
        checks=("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/warn.sh": '#!/bin/sh\nval="hello world"\necho $val\n'},
        workflow_checks_extra=(
            '[[non_code_rules]]\nprefix = ".shellcheckrc"\ntests = []\n'
            'reason = "shellcheck config"\n\n'
            '[workflow_checks]\nshellcheck_config = ".shellcheckrc"\n'
        ),
    )
    (repo_cfg / ".shellcheckrc").write_text(
        "disable=SC2086\n", encoding="utf-8", newline="\n"
    )
    _git(repo_cfg, "add", ".shellcheckrc")
    _git(repo_cfg, "commit", "-q", "-m", "add declared shellcheckrc")

    cfg_path = repo_cfg / "ci-selection.toml"
    cfg = selection.load_config(cfg_path)
    hyg_path = repo_cfg / "ci-hygiene.toml"
    hyg_cfg = hygiene.load_config(hyg_path)
    head_commit = _git(repo_cfg, "rev-parse", "HEAD").strip()
    head_tree = _git(repo_cfg, "rev-parse", "HEAD^{tree}").strip()
    cs = selection.ChangeSet(
        root=repo_cfg,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=base_sha,
        head_commit=head_commit,
        tree=head_tree,
        paths=(".shellcheckrc",),
        worktree_dirty=False,
        complete=True,
        snapshot="worktree",
    )
    sel = selection.select(cs, cfg, root=repo_cfg)
    plan_rc = selection.plan(
        sel,
        config=cfg,
        config_path=cfg_path,
        root=repo_cfg,
        hygiene_config=hyg_cfg,
        hygiene_config_path=hyg_path,
    )
    exp_rc = expected_checks.derive_expected_checks(
        cs,
        plan_rc["check_scope"],
        config_path=cfg_path,
        consumer="dymzz/engineering-ci",
        hygiene_config=hyg_cfg,
        hygiene_identity=hygiene.config_identity(hyg_path, hyg_cfg, root=repo_cfg),
        selection_config=cfg,
    )
    scope_rc = {item["name"]: item for item in plan_rc["check_scope"]}
    assert scope_rc["shellcheck"]["status"] == "selected"
    assert scope_rc["shellcheck"]["inputs"] == ["scripts/warn.sh"]
    assert scope_rc["actionlint"]["status"] == "not_applicable"
    assert scope_rc["workflow_shellcheck"]["status"] == "not_applicable"
    assert scope_rc["zizmor"]["status"] == "not_applicable"
    exp_sc = next(entry for entry in exp_rc["checks"] if entry["name"] == "shellcheck")
    assert exp_sc["applicability"]["status"] == "selected"
    assert exp_sc["input_refs"] == [{"kind": "changed_path", "path": "scripts/warn.sh"}]

    calls_rc = _CountingRunner()
    rep_rc = execution.execute(plan_rc, root=repo_cfg, runner=calls_rc)
    assert rep_rc["status"] == "passed", (
        rep_rc.get("reason"),
        rep_rc.get("tests"),
        [
            (c["name"], c["status"], c.get("reason"), c.get("findings"))
            for c in rep_rc["checks"]
        ],
    )
    by_rc = {c["name"]: c for c in rep_rc["checks"]}
    assert by_rc["shellcheck"]["status"] == "passed"
    assert by_rc["shellcheck"]["native_result"]["native_exit_code"] == 0
    sc_scans_rc = [c for c in calls_rc.calls if "--format=json1" in c]
    assert sc_scans_rc and all("--rcfile=.shellcheckrc" in c for c in sc_scans_rc)


def test_scoped_execution_scans_and_reports_only_selected_inputs(tmp_path):
    # Repo contains clean modified workflow a.yml + ok.sh AND untouched failing
    # workflow b.yml (zizmor unpinned-uses + SC2086 + syntax error) + bad.sh (SC2086).
    # Incremental selection for a.yml + ok.sh MUST pass only a.yml / ok.sh to
    # native tools, NativeResult.input_refs, ExpectedChecks, and Report.
    repo, _ = _init_repo(
        tmp_path,
        checks=("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"),
        workflows={
            ".github/workflows/a.yml": CLEAN_ZIZMOR_WORKFLOW,
            ".github/workflows/b.yml": UNPINNED_VALID_ACTIONLINT_WORKFLOW.replace(
                'echo "ok"', "echo $UNQUOTED"
            ),
        },
        shells={
            "scripts/ok.sh": '#!/bin/sh\necho "clean"\n',
            "scripts/bad.sh": "#!/bin/sh\necho $BAD_VAR\n",
        },
    )
    plan_doc, exp_doc = _build_plan_and_expected(
        repo, [".github/workflows/a.yml", "scripts/ok.sh"]
    )
    exp_by = {entry["name"]: entry for entry in exp_doc["checks"]}
    for name in ("actionlint", "workflow_shellcheck", "zizmor"):
        assert exp_by[name]["input_refs"] == [
            {"kind": "changed_path", "path": ".github/workflows/a.yml"}
        ]
    assert exp_by["shellcheck"]["input_refs"] == [
        {"kind": "changed_path", "path": "scripts/ok.sh"}
    ]

    calls = _CountingRunner()
    report = execution.execute(plan_doc, root=repo, runner=calls)
    assert report["status"] == "passed", report
    by_name = {entry["name"]: entry for entry in report["checks"]}
    for name in ("actionlint", "workflow_shellcheck", "zizmor"):
        assert by_name[name]["status"] == "passed"
        ref_paths = {
            ref["path"]
            for ref in by_name[name]["native_result"]["input_refs"]
            if ref.get("kind") == "changed_path"
        }
        assert ref_paths == {".github/workflows/a.yml"}
    sc_paths = {
        ref["path"]
        for ref in by_name["shellcheck"]["native_result"]["input_refs"]
        if ref.get("kind") == "changed_path"
    }
    assert sc_paths == {"scripts/ok.sh"}

    al_scans = [c for c in calls.calls if "-format" in c]
    sc_scans = [c for c in calls.calls if "--format=json1" in c]
    zz_scans = [c for c in calls.calls if "--format" in c and "json" in c]
    assert al_scans and all(
        any(arg.endswith("/.github/workflows/a.yml") for arg in c)
        and not any(arg.endswith("/.github/workflows/b.yml") for arg in c)
        for c in al_scans
    )
    assert sc_scans and all(
        any(arg.endswith("/scripts/ok.sh") for arg in c)
        and not any(arg.endswith("/scripts/bad.sh") for arg in c)
        for c in sc_scans
    )
    assert zz_scans and all(
        any(arg.endswith("/.github/workflows/a.yml") for arg in c)
        and not any(arg.endswith("/.github/workflows/b.yml") for arg in c)
        for c in zz_scans
    )


def test_profile_to_native_result_to_expected_strict_binding(tmp_path):
    from test_reconciliation import (
        ATTEMPT_QUALIFICATION_REF,
        ATTEMPT_REF,
        JOB_ISSUER_REF,
        RULE_SOURCE_REF,
        RUN_REF,
        RUNNER_REF,
        SOURCE_RECEIPT_REF,
        report_ref_for,
    )

    # Positive E2E: Authority-verified EffectiveProfile v2 -> Plan/CheckScope/Expected ->
    # real native execution (whitespace + actionlint + shellcheck + workflow_shellcheck + zizmor) ->
    # evaluate_expected_satisfaction & #104 reconcile_expected_results.
    repo, _ = _init_repo(
        tmp_path / "verified",
        workflows={},
        shells={},
    )
    declared = [
        "whitespace",
        "actionlint",
        "shellcheck",
        "workflow_shellcheck",
        "zizmor",
    ]
    prof_ref_v1 = check_contract.profile_ref("eci/default", "1.0.0")
    profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref_v1,
        profile_revision="rev-1",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="commit",
        action="commit",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        domain_complete=True,
        authority_verified=True,
    )
    binding = profile["approval_binding"]
    cfg_path = repo / "ci-selection.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8", newline="\n")
        + f"""
[effective_profile]
profile_ref = {{ name = "{prof_ref_v1["name"]}", version = "{prof_ref_v1["version"]}" }}
profile_revision = "{profile["profile_revision"]}"
approval_source = "{binding["approval_source"]}"
approval_digest = "{binding["approval_digest"]}"
effective_at = "{profile["effective_at"]}"
declared_checks = {json.dumps(declared)}
""",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "bind effective profile policy")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github/workflows/ci.yml").write_text(
        CLEAN_ZIZMOR_WORKFLOW, encoding="utf-8", newline="\n"
    )
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts/ok.sh").write_text(
        '#!/bin/sh\necho "clean"\n', encoding="utf-8", newline="\n"
    )
    _git(repo, "add", ".github/workflows/ci.yml", "scripts/ok.sh")
    _git(repo, "commit", "-q", "-m", "add workflow and shell targets")

    plan_v2, exp_v2 = _build_plan_and_expected(
        repo,
        [".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=profile,
        snapshot="commit",
    )
    assert exp_v2["schema_version"] == 2
    assert exp_v2["authority_status"] == "verified"
    assert exp_v2["status"] == "complete"

    report = execution.execute(plan_v2, root=repo)
    assert report["status"] == "passed", report
    by_name = {entry["name"]: entry for entry in report["checks"]}

    # Common Execution Producer binds verified profile_ref onto every Check family
    # while keeping Rule, Source, and Input identities intact.
    for name in declared:
        nr = by_name[name]["native_result"]
        assert nr["check"]["profile_ref"] == prof_ref_v1
        assert nr["check"]["rule_ref"]["sha256"]
        assert nr["source_ref"]["binding_status"] == "byte_tree"
        if name in {"actionlint", "workflow_shellcheck", "zizmor"}:
            assert {"kind": "changed_path", "path": ".github/workflows/ci.yml"} in nr[
                "input_refs"
            ]
        elif name == "shellcheck":
            assert {"kind": "changed_path", "path": "scripts/ok.sh"} in nr["input_refs"]

    # Resolve each Check from Plan and disk independently of its Native Result.
    exp_v2 = plan_v2["expected_checks"]
    exp_by_name = {entry["name"]: entry for entry in exp_v2["checks"]}
    resolutions = [
        execution.build_source_resolution(
            plan_v2,
            name,
            root=repo,
            expected_check_ref=exp_by_name[name]["expected_check_ref"],
        )
        for name in declared
    ]
    routings = [
        {
            "expected_check_ref": entry["expected_check_ref"],
            "job_refs": ["job-1"],
            "job_instances": [
                {
                    "job_ref": "job-1",
                    "run_ref": RUN_REF,
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": "execution:host",
                    "attempt_eligibility": "eligible",
                    "qualification_ref": dict(ATTEMPT_QUALIFICATION_REF),
                }
            ],
            "mapping_status": "routed",
            "scheduler_ref": {"name": "lefthook", "version": "2.2.2"},
            "effective_config_ref": {"name": "hook-job", "version": "1"},
            "reason": None,
        }
        for entry in exp_by_name.values()
    ]
    native_results = [by_name[name]["native_result"] for name in declared]
    rec_report = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [{"name": "reconciled", "native_results": native_results}],
    }
    rec_report_ref = report_ref_for(rec_report)
    rec_observation = {
        "job_ref": "job-1",
        "run_ref": RUN_REF,
        "attempt_ref": ATTEMPT_REF,
        "runner_ref": "execution:host",
        "report": rec_report,
        "report_ref": rec_report_ref,
        "native_results": native_results,
        "job_receipt": {
            "kind": reconciliation.JOB_RECEIPT_KIND,
            "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
            "job_ref": "job-1",
            "run_ref": RUN_REF,
            "attempt_ref": ATTEMPT_REF,
            "runner_ref": "execution:host",
            "report_ref": rec_report_ref,
            "issuer_ref": dict(JOB_ISSUER_REF),
            "verification_status": "upstream_verified",
        },
    }

    def reconcile(resolved):
        return {
            item["name"]: item
            for item in reconciliation.reconcile_expected_results(
                exp_v2,
                routing=routings,
                resolutions=resolved,
                observations=[rec_observation],
            )["entries"]
        }

    matched = reconcile(resolutions)
    for name, resolved in zip(declared, resolutions, strict=True):
        if name == "whitespace":
            continue
        native = by_name[name]["native_result"]
        assert matched[name]["binding_status"] == "matched", (name, matched[name])
        assert native["source_ref"] == resolved["source_ref"]
        assert native["source_ref"]["scope_kind"] == "full_input_closure"
        scan_inputs = [
            ref for ref in resolved["input_refs"] if ref["kind"] == "scan_target"
        ]
        assert len(scan_inputs) == 1 and scan_inputs[0] in native["input_refs"]
        assert scan_inputs[0]["path"] == (
            "scripts/ok.sh" if name == "shellcheck" else ".github/workflows/ci.yml"
        )

    al_idx = declared.index("actionlint")
    actual = resolutions[al_idx]
    for source_update, reason in (
        (
            {"verified_input_scope": [".github/workflows/ci.yml"]},
            "expected_input_scope_uncovered",
        ),
        ({"actual_execution_source": "different_view"}, "execution_object_mismatch"),
    ):
        incompatible = list(resolutions)
        incompatible[al_idx] = {
            **actual,
            "source_ref": {**actual["source_ref"], **source_update},
        }
        assert reconcile(incompatible)["actionlint"]["reason"] == reason

    # A different scan digest does not match the actual observed bytes even
    # when the Plan Source and all other identity fields are unchanged.
    incompatible = list(resolutions)
    incompatible[al_idx] = {
        **actual,
        "input_refs": [
            {**ref, "sha256": "0" * 64} if ref["kind"] == "scan_target" else ref
            for ref in actual["input_refs"]
        ],
    }
    assert (
        reconcile(incompatible)["actionlint"]["reason"] == "expected_inputs_uncovered"
    )

    # Negative 1: Profile without [effective_profile] policy proof (authority_status == "unverified") ->
    # Execution Producer MUST keep native profile_ref None and strict satisfaction/reconciliation MUST fail.
    repo_unauth, _ = _init_repo(
        tmp_path / "unauth",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    rules_unauth = expected_checks.governed_domain_rules(
        repo_unauth, config_path=repo_unauth / "ci-selection.toml"
    )
    unauth_profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref_v1,
        profile_revision="rev-1",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        governed_rules=rules_unauth,
        domain_complete=True,
        authority_verified=True,
    )
    plan_unauth, exp_unauth = _build_plan_and_expected(
        repo_unauth,
        [".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=unauth_profile,
    )
    assert exp_unauth["authority_status"] == "unverified"
    rep_unauth = execution.execute(plan_unauth, root=repo_unauth)
    by_unauth = {entry["name"]: entry for entry in rep_unauth["checks"]}
    for name in declared:
        assert by_unauth[name]["native_result"]["check"]["profile_ref"] is None

    unauth_nr = by_unauth["actionlint"]["native_result"]
    unauth_sat = check_contract.evaluate_expected_satisfaction(
        [unauth_nr],
        {
            "check_id": unauth_nr["check"]["check_id"],
            "definition_version": unauth_nr["check"]["definition_version"],
            "rule_ref": unauth_nr["check"]["rule_ref"],
            "profile_ref": prof_ref_v1,
            "source_ref": {
                **unauth_nr["source_ref"],
                "scope_kind": "check_input_closure",
            },
        },
    )
    assert unauth_sat["status"] == "unsatisfied"

    al_closure_unauth = {
        **unauth_nr["source_ref"],
        "scope_kind": "check_input_closure",
    }
    al_unauth_closed = check_contract.native_result(
        check_contract.definition_for("actionlint"),
        source=al_closure_unauth,
        status=unauth_nr["status"],
        result_origin=unauth_nr["result_origin"],
        result_instance=unauth_nr["result_instance"],
        native_exit_code=unauth_nr["native_exit_code"],
        input_refs=unauth_nr["input_refs"],
        coverage=unauth_nr.get("coverage"),
        rule_ref=unauth_nr["check"]["rule_ref"],
        profile_ref=None,
        evidence=unauth_nr["evidence"],
        runner_ref=RUNNER_REF,
        tool=unauth_nr.get("tool"),
    )
    unauth_exp_al = next(e for e in exp_unauth["checks"] if e["name"] == "actionlint")
    unauth_rec_rep = {
        "kind": reconciliation.EXECUTION_REPORT_KIND,
        "schema_version": 1,
        "checks": [{"name": "reconciled", "native_results": [al_unauth_closed]}],
    }
    unauth_rec_ref = report_ref_for(unauth_rec_rep)
    unauth_rec = reconciliation.reconcile_expected_results(
        exp_unauth,
        routing=[
            {
                "expected_check_ref": unauth_exp_al["expected_check_ref"],
                "job_refs": ["job-1"],
                "job_instances": [
                    {
                        "job_ref": "job-1",
                        "run_ref": RUN_REF,
                        "attempt_ref": ATTEMPT_REF,
                        "runner_ref": RUNNER_REF,
                        "attempt_eligibility": "eligible",
                        "qualification_ref": dict(ATTEMPT_QUALIFICATION_REF),
                    }
                ],
                "mapping_status": "routed",
                "scheduler_ref": {"name": "lefthook", "version": "2.2.2"},
                "effective_config_ref": {"name": "hook-job", "version": "1"},
                "reason": None,
            }
        ],
        resolutions=[
            {
                "expected_check_ref": unauth_exp_al["expected_check_ref"],
                "rule_ref": unauth_nr["check"]["rule_ref"],
                "source_ref": al_closure_unauth,
                "input_refs": unauth_nr["input_refs"],
                "rule_source_ref": dict(RULE_SOURCE_REF),
                "source_receipt_ref": dict(SOURCE_RECEIPT_REF),
            }
        ],
        observations=[
            {
                "job_ref": "job-1",
                "run_ref": RUN_REF,
                "attempt_ref": ATTEMPT_REF,
                "runner_ref": RUNNER_REF,
                "report": unauth_rec_rep,
                "report_ref": unauth_rec_ref,
                "native_results": [al_unauth_closed],
                "job_receipt": {
                    "kind": reconciliation.JOB_RECEIPT_KIND,
                    "schema_version": reconciliation.JOB_RECEIPT_SCHEMA_VERSION,
                    "job_ref": "job-1",
                    "run_ref": RUN_REF,
                    "attempt_ref": ATTEMPT_REF,
                    "runner_ref": RUNNER_REF,
                    "report_ref": unauth_rec_ref,
                    "issuer_ref": dict(JOB_ISSUER_REF),
                    "verification_status": "upstream_verified",
                },
            }
        ],
    )
    unauth_al_entry = next(
        e for e in unauth_rec["entries"] if e["name"] == "actionlint"
    )
    assert unauth_al_entry["binding_status"] == "unknown"
    assert unauth_al_entry["reason"] == "expected_profile_binding_missing"
    assert unauth_al_entry["rejected_results"][0]["reason"] == "profile_binding_missing"

    # Negative 2: Expected binds a different Profile version (2.0.0 vs 1.0.0) ->
    # reconciliation refuses with expected_profile_mismatch and never returns matched.
    prof_ref_v2 = check_contract.profile_ref("eci/default", "2.0.0")
    profile_other = expected_checks.build_effective_profile(
        profile_ref=prof_ref_v2,
        profile_revision="rev-2",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="commit",
        action="commit",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        domain_complete=True,
        authority_verified=True,
    )
    hyg_path = repo / "ci-hygiene.toml"
    hyg_cfg = hygiene.load_config(hyg_path)
    other_cs = selection.ChangeSet(
        root=repo,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=plan_v2["git"]["base_commit"],
        head_commit=plan_v2["git"]["head_commit"],
        tree=plan_v2["git"]["tree"],
        paths=(".github/workflows/ci.yml", "scripts/ok.sh"),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
    )
    exp_v2_other = expected_checks.derive_expected_checks(
        other_cs,
        plan_v2["check_scope"],
        config_path=cfg_path,
        consumer="dymzz/engineering-ci",
        content_binding=plan_v2["git"]["content_binding"],
        hygiene_config=hyg_cfg,
        hygiene_identity=hygiene.config_identity(hyg_path, hyg_cfg, root=repo),
        effective_profile=profile_other,
    )
    other_ref_by_name = {
        e["name"]: e["expected_check_ref"] for e in exp_v2_other["checks"]
    }
    orig_name_by_ref = {e["expected_check_ref"]: e["name"] for e in exp_v2["checks"]}
    other_routings = [
        {
            **r,
            "expected_check_ref": other_ref_by_name[
                orig_name_by_ref[r["expected_check_ref"]]
            ],
        }
        for r in routings
    ]
    other_resolutions = [
        {
            **{key: val for key, val in res.items() if key != "profile_ref"},
            "expected_check_ref": other_ref_by_name[
                orig_name_by_ref[res["expected_check_ref"]]
            ],
        }
        for res in resolutions
    ]
    mismatch_rec = reconciliation.reconcile_expected_results(
        exp_v2_other,
        routing=other_routings,
        resolutions=other_resolutions,
        observations=[rec_observation],
    )
    assert mismatch_rec["status"] != "matched"
    mismatch_by_name = {item["name"]: item for item in mismatch_rec["entries"]}
    for wf_check in ("actionlint", "shellcheck", "workflow_shellcheck", "zizmor"):
        item = mismatch_by_name[wf_check]
        assert item["binding_status"] == "unknown"
        assert item["reason"] == "expected_profile_mismatch"
        assert item["rejected_results"][0]["reason"] == "profile_mismatch"

    # Negative 3: Spoofed profile_ref override without Plan/inputs/config proof is rejected,
    # while verified Dagger host-adapter narrowing retains verified profile_ref.
    assert execution._profile_reference(plan_unauth, profile_ref=prof_ref_v1) is None
    narrowed_valid = json.loads(json.dumps(plan_v2))
    narrowed_valid.pop("expected_checks", None)
    assert (
        execution._profile_reference(narrowed_valid, profile_ref=prof_ref_v1)
        == prof_ref_v1
    )
    narrowed_valid["inputs"]["config"]["normalized"]["effective_profile"] = None
    assert execution._profile_reference(narrowed_valid, profile_ref=prof_ref_v1) is None


def test_tool_config_change_updates_effective_rule_ref_without_selection_edit(tmp_path):
    repo, _ = _init_repo(
        tmp_path / "rule_digest",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    declared = [
        "whitespace",
        "actionlint",
        "shellcheck",
        "workflow_shellcheck",
        "zizmor",
    ]
    (repo / ".shellcheckrc").write_text("enable=all\n", encoding="utf-8", newline="\n")
    (repo / ".zizmor.yml").write_text("rules: {}\n", encoding="utf-8", newline="\n")
    prof_ref = check_contract.profile_ref("eci/default", "1.0.0")
    profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref,
        profile_revision="rev-1",
        approval_source="governance-signed",
        effective_at="2026-11-15T00:00:00Z",
        evaluated_at="2026-11-15T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        domain_complete=True,
        authority_verified=True,
    )
    binding = profile["approval_binding"]
    cfg_path = repo / "ci-selection.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8", newline="\n")
        + f"""
[workflow_checks]
shellcheck_config = ".shellcheckrc"
zizmor_config = ".zizmor.yml"

[[non_code_rules]]
exact = ".shellcheckrc"
tests = []
reason = "shellcheck rule config"

[[non_code_rules]]
exact = ".zizmor.yml"
tests = []
reason = "zizmor rule config"

[effective_profile]
profile_ref = {{ name = "{prof_ref["name"]}", version = "{prof_ref["version"]}" }}
profile_revision = "{profile["profile_revision"]}"
approval_source = "{binding["approval_source"]}"
approval_digest = "{binding["approval_digest"]}"
effective_at = "{profile["effective_at"]}"
declared_checks = {json.dumps(declared)}
""",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".shellcheckrc", ".zizmor.yml", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "configure tool rules and effective profile")

    plan1, exp1 = _build_plan_and_expected(
        repo,
        [".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=profile,
    )
    rep1 = execution.execute(plan1, root=repo)
    assert rep1["status"] == "passed", rep1
    exp1_by = {c["name"]: c for c in exp1["checks"]}
    nr1_by = {c["name"]: c["native_result"] for c in rep1["checks"]}
    for name in ("actionlint", "workflow_shellcheck", "shellcheck", "zizmor"):
        assert exp1_by[name]["rule_ref"] == nr1_by[name]["check"]["rule_ref"]
    assert exp1_by["shellcheck"]["rule_ref"] != exp1["selection_rule_ref"]
    assert exp1_by["zizmor"]["rule_ref"] != exp1["selection_rule_ref"]

    # Edit ONLY .shellcheckrc while ci-selection.toml remains byte-for-byte unchanged.
    (repo / ".shellcheckrc").write_text(
        "disable=SC2086\n", encoding="utf-8", newline="\n"
    )
    plan2, exp2 = _build_plan_and_expected(
        repo,
        [".shellcheckrc"],
        effective_profile=profile,
    )
    rep2 = execution.execute(plan2, root=repo)
    assert rep2["status"] == "passed", rep2
    exp2_by = {c["name"]: c for c in exp2["checks"]}
    nr2_by = {c["name"]: c["native_result"] for c in rep2["checks"]}

    assert exp2["selection_rule_ref"] == exp1["selection_rule_ref"]
    assert (
        exp2_by["shellcheck"]["rule_ref"] == nr2_by["shellcheck"]["check"]["rule_ref"]
    )
    assert (
        exp2_by["shellcheck"]["rule_ref"]["sha256"]
        != exp1_by["shellcheck"]["rule_ref"]["sha256"]
    )
    for unchanged in ("actionlint", "workflow_shellcheck", "zizmor"):
        assert (
            exp2_by[unchanged]["rule_ref"]["sha256"]
            == exp1_by[unchanged]["rule_ref"]["sha256"]
        )
        assert unchanged not in nr2_by

    plan3, exp3 = _build_plan_and_expected(
        repo,
        [".shellcheckrc", ".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=profile,
    )
    rep3 = execution.execute(plan3, root=repo)
    assert rep3["status"] == "passed", rep3
    exp3_by = {c["name"]: c for c in exp3["checks"]}
    nr3_by = {c["name"]: c["native_result"] for c in rep3["checks"]}
    for name in ("actionlint", "workflow_shellcheck", "shellcheck", "zizmor"):
        assert exp3_by[name]["rule_ref"] == nr3_by[name]["check"]["rule_ref"]
    assert (
        exp3_by["shellcheck"]["rule_ref"]["sha256"]
        == exp2_by["shellcheck"]["rule_ref"]["sha256"]
    )
    for unchanged in ("actionlint", "workflow_shellcheck", "zizmor"):
        assert (
            exp3_by[unchanged]["rule_ref"]["sha256"]
            == exp1_by[unchanged]["rule_ref"]["sha256"]
        )

    # Editing .shellcheckrc on disk AFTER plan2 was created causes execution to reject
    # the stale plan at the worktree content binding boundary.
    (repo / ".shellcheckrc").write_text("enable=all\n", encoding="utf-8", newline="\n")
    rep_drift = execution.execute(plan2, root=repo)
    assert rep_drift["status"] == "not_executed", rep_drift

    # Editing ONLY .zizmor.yml updates ONLY zizmor's rule_ref in both Expected and NativeResult.
    (repo / ".zizmor.yml").write_text(
        "rules:\n  unpinned-uses:\n    disable: false\n",
        encoding="utf-8",
        newline="\n",
    )
    plan4, exp4 = _build_plan_and_expected(
        repo,
        [".zizmor.yml", ".github/workflows/ci.yml", "scripts/ok.sh"],
        effective_profile=profile,
    )
    rep4 = execution.execute(plan4, root=repo)
    assert rep4["status"] == "passed", rep4
    exp4_by = {c["name"]: c for c in exp4["checks"]}
    nr4_by = {c["name"]: c["native_result"] for c in rep4["checks"]}
    assert exp4_by["zizmor"]["rule_ref"] == nr4_by["zizmor"]["check"]["rule_ref"]
    assert (
        exp4_by["zizmor"]["rule_ref"]["sha256"]
        != exp3_by["zizmor"]["rule_ref"]["sha256"]
    )
    for unchanged in ("actionlint", "workflow_shellcheck"):
        assert (
            exp4_by[unchanged]["rule_ref"]["sha256"]
            == exp3_by[unchanged]["rule_ref"]["sha256"]
        )


def test_shellcheck_opts_env_does_not_bypass_standalone_or_inline_shellcheck(
    tmp_path, monkeypatch
):
    repo, _ = _init_repo(
        tmp_path / "env_bypass",
        workflows={
            ".github/workflows/inline_bad.yml": (
                "name: CI\n"
                "on: [push]\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo $UNQUOTED\n"
            )
        },
        shells={"scripts/bad.sh": "#!/bin/sh\necho $UNQUOTED\n"},
    )
    plan, _ = _build_plan_and_expected(
        repo, [".github/workflows/inline_bad.yml", "scripts/bad.sh"]
    )
    monkeypatch.setenv("SHELLCHECK_OPTS", "-e SC2086")
    report = execution.execute(plan, root=repo)
    by_name = {entry["name"]: entry for entry in report["checks"]}

    assert by_name["shellcheck"]["status"] == "failed"
    assert by_name["shellcheck"]["exit_code"] == 1
    assert any(
        f.get("rule") == "SC2086" or f.get("code") == 2086
        for f in by_name["shellcheck"].get("findings", [])
    )

    assert by_name["workflow_shellcheck"]["status"] == "failed"
    assert by_name["workflow_shellcheck"]["exit_code"] == 1
    assert any(
        "SC2086" in str(f.get("message") or f.get("code") or "")
        for f in by_name["workflow_shellcheck"].get("findings", [])
    )


def test_plan_tool_config_drift_before_execution_fails_closed_without_running_tools(
    tmp_path,
):
    repo, _ = _init_repo(
        tmp_path / "drift",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    (repo / ".shellcheckrc").write_text("enable=all\n", encoding="utf-8", newline="\n")
    declared = ["whitespace", "actionlint", "shellcheck", "workflow_shellcheck"]
    prof_ref = check_contract.profile_ref("eci/default", "1.0.0")
    profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref,
        profile_revision="rev-drift",
        approval_source="governance-signed",
        effective_at="2026-11-16T00:00:00Z",
        evaluated_at="2026-11-16T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        domain_complete=True,
        authority_verified=True,
    )
    binding = profile["approval_binding"]
    cfg_path = repo / "ci-selection.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8", newline="\n")
        + f"""
[workflow_checks]
shellcheck_config = ".shellcheckrc"

[effective_profile]
profile_ref = {{ name = "{prof_ref["name"]}", version = "{prof_ref["version"]}" }}
profile_revision = "{profile["profile_revision"]}"
approval_source = "{binding["approval_source"]}"
approval_digest = "{binding["approval_digest"]}"
effective_at = "{profile["effective_at"]}"
declared_checks = {json.dumps(declared)}
""",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".shellcheckrc", "ci-selection.toml")
    _git(repo, "commit", "-q", "-m", "add shellcheck config and profile")

    # T1: build Plan with ShellCheck config A; only scripts/ok.sh is in ChangeSet.
    plan1, exp1 = _build_plan_and_expected(
        repo,
        ["scripts/ok.sh"],
        effective_profile=profile,
    )
    exp1_sc = next(c for c in exp1["checks"] if c["name"] == "shellcheck")
    rep_ok = execution.execute(plan1, root=repo)
    assert rep_ok["status"] == "passed", rep_ok
    sc_ok = next(c for c in rep_ok["checks"] if c["name"] == "shellcheck")
    assert sc_ok["native_result"]["check"]["rule_ref"] == exp1_sc["rule_ref"]

    # A persisted Plan missing the workflow config snapshot must not execute.
    missing = json.loads(json.dumps(plan1))
    del missing["inputs"]["config"]["workflow_config_digests"]
    with pytest.raises(plan_contract.PlanError) as raised:
        plan_contract.validate(missing)
    assert raised.value.code == "workflow_config_snapshot_missing"

    missing_invoked = []

    def missing_runner(argv, root, data=None):
        missing_invoked.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    missing_report = execution.execute(missing, root=repo, runner=missing_runner)
    assert missing_report["status"] == "not_executed"
    assert missing_report["reason"] == "workflow_config_snapshot_missing"
    assert missing_invoked == []

    # T2: mutate ONLY .shellcheckrc (not in plan1.git.changed_paths).
    (repo / ".shellcheckrc").write_text(
        "disable=SC2086\n", encoding="utf-8", newline="\n"
    )

    # T3: executing old Plan must fail closed BEFORE starting any tools.
    invoked = []

    def spy_runner(argv, root, data=None):
        invoked.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    rep_stale = execution.execute(plan1, root=repo, runner=spy_runner)
    assert rep_stale["status"] == "not_executed"
    assert rep_stale["reason"] == "workflow_config_snapshot_stale"
    assert invoked == []

    host_stale = execution.run_host_check(
        plan1,
        {"name": "shellcheck", "status": "selected", "inputs": ["scripts/ok.sh"]},
        root=repo,
        runner=spy_runner,
    )
    assert host_stale["status"] == "not_executed"
    assert host_stale["reason"] == "workflow_config_snapshot_stale"
    assert invoked == []

    # Also verify adding a brand-new .github/actionlint.yml after Plan fails closed.
    (repo / ".shellcheckrc").write_text("enable=all\n", encoding="utf-8", newline="\n")
    (repo / ".github/actionlint.yml").write_text(
        "self-hosted-runner:\n  labels: [ubuntu-latest]\n",
        encoding="utf-8",
        newline="\n",
    )
    rep_added = execution.execute(plan1, root=repo, runner=spy_runner)
    assert rep_added["status"] == "not_executed"
    assert rep_added["reason"] == "workflow_config_snapshot_stale"
    assert invoked == []


def test_unverifiable_workflow_configs_refuse_sentinel_rule_identity_and_block_execution(
    tmp_path, monkeypatch
):
    # 1. Outside-root config (symlink if OS permits, plus ../ escaping path) & external content change
    ext_dir = tmp_path / "external"
    ext_dir.mkdir(parents=True)
    ext_rc = ext_dir / "ext.shellcheckrc"
    ext_rc.write_text("disable=SC2086\n", encoding="utf-8", newline="\n")

    repo_out, _ = _init_repo(
        tmp_path / "outside",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/bad.sh": "#!/bin/sh\necho $UNQUOTED\n"},
    )
    try:
        (repo_out / ".shellcheckrc").symlink_to(ext_rc)
        sc_cfg_rel = ".shellcheckrc"
    except OSError:
        sc_cfg_rel = "../../external/ext.shellcheckrc"

    cfg_path = repo_out / "ci-selection.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8", newline="\n")
        + f'\n[workflow_checks]\nshellcheck_config = "{sc_cfg_rel}"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_out, "add", "ci-selection.toml")
    _git(repo_out, "commit", "-q", "-m", "add escaping shellcheck config")

    sel_cfg = selection.load_config(cfg_path)
    digests_v1 = workflow_analysis.workflow_config_digests(
        repo_out, sel_cfg.workflow_checks
    )
    assert digests_v1[sc_cfg_rel]["status"] == "outside_root"
    assert digests_v1[sc_cfg_rel]["sha256"] is None
    assert digests_v1[sc_cfg_rel]["reason"] == "workflow_config_outside_root"

    sel_rule = check_contract.rule_ref("engineering-ci.selection", 1, digest="a" * 64)
    assert (
        workflow_analysis.effective_check_rule_ref(
            "shellcheck",
            selection_rule_ref=sel_rule,
            selection_config=sel_cfg,
            root=repo_out,
        )
        is None
    )
    # Changing external target contents must still refuse verified rule identity.
    ext_rc.write_text("enable=all\n", encoding="utf-8", newline="\n")
    assert (
        workflow_analysis.effective_check_rule_ref(
            "shellcheck",
            selection_rule_ref=sel_rule,
            selection_config=sel_cfg,
            root=repo_out,
        )
        is None
    )

    declared = ["shellcheck", "actionlint"]
    prof_ref = check_contract.profile_ref("eci/default", "1.0.0")
    profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref,
        profile_revision="rev-out",
        approval_source="governance-signed",
        effective_at="2026-11-16T00:00:00Z",
        evaluated_at="2026-11-16T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{name}", "check_names": [name]}
            for name in declared
        ],
        domain_complete=True,
        authority_verified=True,
    )
    plan_out, exp_out = _build_plan_and_expected(
        repo_out,
        ["scripts/bad.sh"],
        effective_profile=profile,
    )
    scope_out = {
        c["name"]: c for c in plan_out["check_scope"] if c["name"] == "shellcheck"
    }
    assert scope_out["shellcheck"]["status"] == "unknown"
    assert scope_out["shellcheck"]["reason"] == "workflow_config_outside_root"

    exp_out_sc = next(c for c in exp_out["checks"] if c["name"] == "shellcheck")
    assert exp_out_sc["rule_ref"] is None
    assert exp_out_sc["rule_status"] == "unknown"
    assert exp_out_sc["applicability"]["status"] == "unknown"

    called_out = []

    def spy_out(argv, root, data=None):
        called_out.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    rep_out = execution.execute(plan_out, root=repo_out, runner=spy_out)
    assert rep_out["status"] != "passed"
    rep_out_sc = next(c for c in rep_out["checks"] if c["name"] == "shellcheck")
    assert rep_out_sc["status"] == "not_executed"
    assert rep_out_sc["reason"] == "workflow_config_outside_root"
    assert "native_result" not in rep_out_sc
    assert not any("shellcheck" in " ".join(cmd) for cmd in called_out)

    # Admitted external config with matching proof & live bytes IS accepted:
    ext_sha = hashlib.sha256(ext_rc.read_bytes()).hexdigest()
    admitted = {
        sc_cfg_rel: {
            "policy_scope": "event_external",
            "path": str(ext_rc.resolve()),
            "sha256": ext_sha,
        }
    }
    adm_digests = workflow_analysis.workflow_config_digests(
        repo_out, sel_cfg.workflow_checks, admitted_external_configs=admitted
    )
    assert adm_digests[sc_cfg_rel]["status"] == "verified_external"
    assert adm_digests[sc_cfg_rel]["sha256"] == ext_sha
    adm_rule = workflow_analysis.effective_check_rule_ref(
        "shellcheck",
        selection_rule_ref=sel_rule,
        selection_config=sel_cfg,
        root=repo_out,
        admitted_external_configs=admitted,
    )
    assert adm_rule is not None
    assert re.fullmatch(r"[0-9a-f]{64}", adm_rule["sha256"])

    # 2. Missing configured rule file
    repo_miss, _ = _init_repo(
        tmp_path / "missing_cfg",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/bad.sh": "#!/bin/sh\necho $UNQUOTED\n"},
    )
    miss_cfg_path = repo_miss / "ci-selection.toml"
    miss_cfg_path.write_text(
        miss_cfg_path.read_text(encoding="utf-8", newline="\n")
        + '\n[workflow_checks]\nshellcheck_config = "missing.shellcheckrc"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_miss, "add", "ci-selection.toml")
    _git(repo_miss, "commit", "-q", "-m", "missing shellcheck config")
    plan_miss, exp_miss = _build_plan_and_expected(repo_miss, ["scripts/bad.sh"])
    miss_scope = next(c for c in plan_miss["check_scope"] if c["name"] == "shellcheck")
    assert miss_scope["status"] == "unknown"
    assert miss_scope["reason"] == "workflow_config_missing"
    exp_miss_sc = next(c for c in exp_miss["checks"] if c["name"] == "shellcheck")
    assert exp_miss_sc["rule_ref"] is None
    assert exp_miss_sc["rule_status"] == "unknown"
    rep_miss = execution.execute(plan_miss, root=repo_miss, runner=spy_out)
    rep_miss_sc = next(c for c in rep_miss["checks"] if c["name"] == "shellcheck")
    assert rep_miss_sc["status"] == "not_executed"
    assert rep_miss_sc["reason"] == "workflow_config_missing"
    assert "native_result" not in rep_miss_sc

    # 3. Unreadable configured rule file
    repo_unr, _ = _init_repo(
        tmp_path / "unreadable_cfg",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": '#!/bin/sh\necho "clean"\n'},
    )
    unr_file = repo_unr / ".zizmor.yml"
    unr_file.write_text("rules: {}\n", encoding="utf-8", newline="\n")
    unr_cfg_path = repo_unr / "ci-selection.toml"
    unr_cfg_path.write_text(
        unr_cfg_path.read_text(encoding="utf-8", newline="\n")
        + '\n[workflow_checks]\nzizmor_config = ".zizmor.yml"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_unr, "add", ".zizmor.yml", "ci-selection.toml")
    _git(repo_unr, "commit", "-q", "-m", "add zizmor config")

    orig_read_bytes = Path.read_bytes

    def guarded_read_bytes(self):
        if self.resolve() == unr_file.resolve():
            raise PermissionError("unreadable config")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    plan_unr, exp_unr = _build_plan_and_expected(repo_unr, [".github/workflows/ci.yml"])
    unr_scope = next(c for c in plan_unr["check_scope"] if c["name"] == "zizmor")
    assert unr_scope["status"] == "unknown"
    assert unr_scope["reason"] == "workflow_config_unreadable"
    exp_unr_zz = next(c for c in exp_unr["checks"] if c["name"] == "zizmor")
    assert exp_unr_zz["rule_ref"] is None
    assert exp_unr_zz["rule_status"] == "unknown"
    rep_unr = execution.execute(plan_unr, root=repo_unr, runner=spy_out)
    rep_unr_zz = next(c for c in rep_unr["checks"] if c["name"] == "zizmor")
    assert rep_unr_zz["status"] == "not_executed"
    assert rep_unr_zz["reason"] == "workflow_config_unreadable"
    assert "native_result" not in rep_unr_zz

    # 4. Positive in-repo config: actually read by shellcheck CLI & emits valid SHA-256 rule_ref
    monkeypatch.undo()
    repo_pos, _ = _init_repo(
        tmp_path / "positive_cfg",
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/bad.sh": "#!/bin/sh\necho $UNQUOTED\n"},
    )
    (repo_pos / ".shellcheckrc").write_text(
        "disable=SC2086\n", encoding="utf-8", newline="\n"
    )
    pos_profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref,
        profile_revision="rev-pos",
        approval_source="governance-signed",
        effective_at="2026-11-16T00:00:00Z",
        evaluated_at="2026-11-16T00:00:00Z",
        context="worktree",
        action="worktree",
        target="HEAD",
        declared_checks=["shellcheck"],
        required_obligations=[
            {"obligation_ref": "req-shellcheck", "check_names": ["shellcheck"]}
        ],
        domain_complete=True,
        authority_verified=True,
    )
    pos_binding = pos_profile["approval_binding"]
    pos_cfg_path = repo_pos / "ci-selection.toml"
    pos_cfg_path.write_text(
        pos_cfg_path.read_text(encoding="utf-8", newline="\n")
        + f"""
[workflow_checks]
shellcheck_config = ".shellcheckrc"

[effective_profile]
profile_ref = {{ name = "{prof_ref["name"]}", version = "{prof_ref["version"]}" }}
profile_revision = "{pos_profile["profile_revision"]}"
approval_source = "{pos_binding["approval_source"]}"
approval_digest = "{pos_binding["approval_digest"]}"
effective_at = "{pos_profile["effective_at"]}"
declared_checks = ["shellcheck"]
""",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo_pos, "add", ".shellcheckrc", "ci-selection.toml")
    _git(repo_pos, "commit", "-q", "-m", "enable in-repo shellcheckrc")
    plan_pos, exp_pos = _build_plan_and_expected(
        repo_pos,
        ["scripts/bad.sh"],
        effective_profile=pos_profile,
    )
    rep_pos = execution.execute(plan_pos, root=repo_pos)
    rep_pos_sc = next(c for c in rep_pos["checks"] if c["name"] == "shellcheck")
    exp_pos_sc = next(c for c in exp_pos["checks"] if c["name"] == "shellcheck")
    assert rep_pos_sc["status"] == "passed"
    assert exp_pos_sc["rule_status"] == "resolved"
    assert rep_pos_sc["native_result"]["check"]["rule_ref"] == exp_pos_sc["rule_ref"]


def _make_runnable_actionlint_wrapper(
    directory: Path, name: str = "actionlint-pinned"
) -> Path:
    import sys

    if sys.platform == "win32":
        wrapper = directory / f"{name}.cmd"
        wrapper.write_text(
            "@echo off\r\n"
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 0\r\n",
            encoding="ascii",
        )
    else:
        wrapper = directory / name
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            'printf "[]\\n"\n'
            "exit 0\n",
            encoding="ascii",
        )
        wrapper.chmod(0o755)
    return wrapper


def test_stage04_protected_consumer_binds_prepared_asset_binary_and_platform(tmp_path):
    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"

    wrapper = _make_runnable_actionlint_wrapper(tmp_path)
    original_bytes = wrapper.read_bytes()
    binary_sha = hashlib.sha256(original_bytes).hexdigest()
    artifact_sha = "1" * 64
    prepared = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint",
            artifact_sha256=artifact_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(wrapper),
        executable_sha256=binary_sha,
    )

    base_adm = _write_policy_state(
        tmp_path / "policy",
        [
            {
                "rule_id": "allow-actionlint",
                "effect": "allow",
                "reason": "approved",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": artifact_sha,
                },
            },
            {
                "rule_id": "allow-shellcheck-only",
                "effect": "allow",
                "reason": "approved shellcheck",
                "asset": {
                    "tool_id": "shellcheck",
                    "access_id": "shellcheck/check",
                    "version": workflow_analysis.SHELLCHECK_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": None,
                },
            },
        ],
        now=now,
    )

    # 1. Valid PreparedToolAsset + intact runnable executable actually spawns that verified argv[0] (not uvx).
    ok_adm = {
        **base_adm,
        "assets": {"actionlint": prepared},
        "observed_platform": _HOST_PLATFORM_STR,
        "verify_executable": True,
    }
    ok_runner = _CountingRunner()
    ok_report = execution.execute(
        plan_doc, root=repo, runner=ok_runner, policy_admission=ok_adm
    )
    assert ok_report["status"] == "passed", ok_report
    wrapper_calls = [c for c in ok_runner.calls if c and c[0] == str(wrapper)]
    assert len(wrapper_calls) == 2
    assert any("-version" in c for c in wrapper_calls)
    assert any("-format" in c for c in wrapper_calls)
    assert not any(c and c[0] == "uvx" for c in ok_runner.calls)

    # 2. Mismatched runtime platform blocks before any subprocess invocation.
    bad_plat_runner = _CountingRunner()
    bad_plat_report = execution.execute(
        plan_doc,
        root=repo,
        runner=bad_plat_runner,
        policy_admission={**ok_adm, "observed_platform": "darwin/arm64"},
    )
    assert bad_plat_report["status"] == "blocked"
    bad_plat_check = next(
        c for c in bad_plat_report["checks"] if c["name"] == "actionlint"
    )
    assert bad_plat_check["status"] == "not_executed"
    assert bad_plat_check["reason"] == "asset_platform_mismatch"
    assert not any("actionlint" in " ".join(c) for c in bad_plat_runner.calls)

    # 3. Substituted executable bytes on disk block before any subprocess invocation.
    wrapper.write_bytes(b"substituted-actionlint-binary")
    bad_bin_runner = _CountingRunner()
    bad_bin_report = execution.execute(
        plan_doc, root=repo, runner=bad_bin_runner, policy_admission=ok_adm
    )
    assert bad_bin_report["status"] == "blocked"
    bad_bin_check = next(
        c for c in bad_bin_report["checks"] if c["name"] == "actionlint"
    )
    assert bad_bin_check["status"] == "not_executed"
    assert bad_bin_check["reason"] == "executable_digest_mismatch"
    assert not any("actionlint" in " ".join(c) for c in bad_bin_runner.calls)
    wrapper.write_bytes(original_bytes)

    # 4. Wrong tool's PreparedToolAsset AND spoofed dict asset under actionlint fail closed before launch.
    wrong_tool = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="shellcheck",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.SHELLCHECK_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/shellcheck",
            artifact_sha256=artifact_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="shellcheck/check",
            authority="eci_local_entry",
            tool_id="shellcheck",
        ),
    )
    spoofed_dict = {
        "tool_id": "shellcheck",
        "access_id": "shellcheck/check",
        "version": workflow_analysis.SHELLCHECK_VERSION,
        "platform": dict(_HOST_PLATFORM),
    }
    for label, spoofed_asset in (
        ("prepared", wrong_tool),
        ("dict", spoofed_dict),
    ):
        spoof_runner = _CountingRunner()
        spoof_report = execution.execute(
            plan_doc,
            root=repo,
            runner=spoof_runner,
            policy_admission={**base_adm, "assets": {"actionlint": spoofed_asset}},
        )
        assert spoof_report["status"] == "blocked", label
        spoof_check = next(
            c for c in spoof_report["checks"] if c["name"] == "actionlint"
        )
        assert spoof_check["status"] == "not_executed", label
        assert spoof_check["reason"] == "prepared_asset_binding_mismatch", label
        assert not any("actionlint" in " ".join(c) for c in spoof_runner.calls), label


def test_stage04_per_launch_recheck_blocks_mid_flight_revocation_and_tampering(
    tmp_path,
):
    from test_security_policy import (
        PolicyAPI,
        anchor,
        policy_bytes,
        policy_document,
        published_manifest,
    )

    from engineering_ci import security_policy, tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"

    wrapper = _make_runnable_actionlint_wrapper(tmp_path)
    original_bytes = wrapper.read_bytes()
    binary_sha = hashlib.sha256(original_bytes).hexdigest()
    artifact_sha = "2" * 64
    prepared = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint",
            artifact_sha256=artifact_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(wrapper),
        executable_sha256=binary_sha,
    )

    state_file = tmp_path / "policy" / "state.json"
    rev7_doc = policy_document(
        revision=7,
        minimum_revision=1,
        issued_at="2026-10-01T00:00:00Z",
        not_before="2026-10-01T00:00:00Z",
        expires_at="2026-12-31T00:00:00Z",
        rules=[
            {
                "rule_id": "allow-actionlint-rev7",
                "effect": "allow",
                "reason": "approved rev 7",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": artifact_sha,
                },
            }
        ],
    )
    manifest7 = published_manifest()
    raw7 = policy_bytes(rev7_doc)
    pub7 = security_policy.publish(raw7, manifest7, now=now)
    snap7 = security_policy.receive(
        raw7,
        pub7,
        manifest7,
        anchor(),
        state_file,
        now=now,
        bootstrap=True,
        api=PolicyAPI(raw7, pub7, manifest7),
    )

    # 1. Advance persistent policy state from rev 7 (allow) to rev 8 (deny) right after -version probe.
    rev8_doc = policy_document(
        revision=8,
        minimum_revision=1,
        issued_at="2026-10-02T00:00:00Z",
        not_before="2026-10-01T00:00:00Z",
        expires_at="2026-12-31T00:00:00Z",
        rules=[
            {
                "rule_id": "deny-actionlint-rev8",
                "effect": "deny",
                "reason": "revoked in rev 8",
                "asset": {"tool_id": "actionlint"},
            }
        ],
    )
    raw8 = policy_bytes(rev8_doc)
    pub8 = security_policy.publish(raw8, manifest7, now=now)

    def revoke_after_version(argv):
        res = hygiene._run(argv, repo, None)
        security_policy.receive(
            raw8,
            pub8,
            manifest7,
            anchor(),
            state_file,
            now=now,
            api=PolicyAPI(raw8, pub8, manifest7),
        )
        return res

    revoke_runner = _CountingRunner(
        overrides={(lambda argv: "-version" in argv): revoke_after_version}
    )
    revoke_report = execution.execute(
        plan_doc,
        root=repo,
        runner=revoke_runner,
        policy_admission={
            "snapshot": snap7,
            "state_path": str(state_file),
            "selection_id": "mid-flight-revoke",
            "protected_profile": "ci-security",
            "assets": {"actionlint": prepared},
            "verify_executable": True,
            "now": now,
        },
    )
    assert revoke_report["status"] == "blocked"
    revoke_check = next(c for c in revoke_report["checks"] if c["name"] == "actionlint")
    assert revoke_check["status"] == "not_executed"
    assert revoke_check["execution_started"] is False
    assert revoke_check["reason"] == "policy_superseded"
    wrapper_calls = [c for c in revoke_runner.calls if c and c[0] == str(wrapper)]
    assert len(wrapper_calls) == 1 and "-version" in wrapper_calls[0]
    assert not any("-format" in c for c in wrapper_calls)

    # 2. Tampering with the executable on disk after -version probe also blocks scan launch.
    state_tamper = tmp_path / "policy-tamper" / "state.json"
    snap_tamper = security_policy.receive(
        raw7,
        pub7,
        manifest7,
        anchor(),
        state_tamper,
        now=now,
        bootstrap=True,
        api=PolicyAPI(raw7, pub7, manifest7),
    )

    def tamper_after_version(argv):
        res = hygiene._run(argv, repo, None)
        wrapper.write_bytes(b"tampered-between-version-and-scan")
        return res

    tamper_runner = _CountingRunner(
        overrides={(lambda argv: "-version" in argv): tamper_after_version}
    )
    tamper_report = execution.execute(
        plan_doc,
        root=repo,
        runner=tamper_runner,
        policy_admission={
            "snapshot": snap_tamper,
            "state_path": str(state_tamper),
            "selection_id": "mid-flight-tamper",
            "protected_profile": "ci-security",
            "assets": {"actionlint": prepared},
            "verify_executable": True,
            "now": now,
        },
    )
    assert tamper_report["status"] == "blocked"
    tamper_check = next(c for c in tamper_report["checks"] if c["name"] == "actionlint")
    assert tamper_check["status"] == "not_executed"
    assert tamper_check["reason"] == "executable_digest_mismatch"
    tamper_calls = [c for c in tamper_runner.calls if c and c[0] == str(wrapper)]
    assert len(tamper_calls) == 1 and "-version" in tamper_calls[0]
    wrapper.write_bytes(original_bytes)


def test_stage04_candidate_sha_binding_enforces_plan_head_and_blocks_self_auth(
    tmp_path,
):
    import copy

    from engineering_ci import security_policy

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, repo_head = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    assert plan_doc["git"]["head_commit"] == repo_head

    base_adm = _write_policy_state(
        tmp_path / "policy",
        [
            {
                "rule_id": "allow-actionlint",
                "effect": "allow",
                "reason": "approved",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": None,
                },
            }
        ],
        now=now,
    )

    # Bind policy snapshot & persistent state release commit_sha to this repo's real HEAD.
    self_snap = copy.deepcopy(base_adm["snapshot"])
    self_snap["release"]["commit_sha"] = repo_head
    self_state_path = tmp_path / "self-policy-state.json"
    saved_state = json.loads(Path(base_adm["state_path"]).read_text(encoding="utf-8"))
    saved_state["release"]["commit_sha"] = repo_head
    saved_state["snapshot_sha256"] = security_policy._snapshot_digest(self_snap)
    self_state_path.write_text(security_policy.encode(saved_state), encoding="utf-8")
    self_adm = {
        **base_adm,
        "snapshot": self_snap,
        "state_path": str(self_state_path),
    }

    # 1. Omitting current_candidate_sha binds plan["git"]["head_commit"] and blocks self-authorization.
    omitted_runner = _CountingRunner()
    omitted_report = execution.execute(
        plan_doc, root=repo, runner=omitted_runner, policy_admission=self_adm
    )
    assert omitted_report["status"] == "blocked", omitted_report
    omitted_check = next(
        c for c in omitted_report["checks"] if c["name"] == "actionlint"
    )
    assert omitted_check["status"] == "not_executed"
    assert omitted_check["reason"] == "policy_self_authorization_forbidden"
    assert not any("actionlint" in " ".join(c) for c in omitted_runner.calls)

    # 2. Matching explicit current_candidate_sha also blocks self-authorization.
    same_runner = _CountingRunner()
    same_report = execution.execute(
        plan_doc,
        root=repo,
        runner=same_runner,
        policy_admission={**self_adm, "current_candidate_sha": repo_head},
    )
    assert same_report["status"] == "blocked", same_report
    same_check = next(c for c in same_report["checks"] if c["name"] == "actionlint")
    assert same_check["status"] == "not_executed"
    assert same_check["reason"] == "policy_self_authorization_forbidden"
    assert not any("actionlint" in " ".join(c) for c in same_runner.calls)

    # 3. Explicit current_candidate_sha contradicting plan["git"]["head_commit"] fails closed.
    spoof_sha = "b" * 40 if repo_head != "b" * 40 else "c" * 40
    mismatch_runner = _CountingRunner()
    mismatch_report = execution.execute(
        plan_doc,
        root=repo,
        runner=mismatch_runner,
        policy_admission={**self_adm, "current_candidate_sha": spoof_sha},
    )
    assert mismatch_report["status"] == "blocked", mismatch_report
    mismatch_check = next(
        c for c in mismatch_report["checks"] if c["name"] == "actionlint"
    )
    assert mismatch_check["status"] == "not_executed"
    assert mismatch_check["reason"] == "policy_candidate_mismatch"
    assert not any("actionlint" in " ".join(c) for c in mismatch_runner.calls)

    # 4. Distinct historical policy release commit SHA (plan head != policy commit) passes cleanly.
    ok_runner = _CountingRunner(
        overrides={
            (lambda argv: "-version" in argv): (
                lambda argv: subprocess.CompletedProcess(
                    argv, 0, f"{workflow_analysis.ACTIONLINT_VERSION}\n", ""
                )
            ),
            (lambda argv: "-format" in argv): (
                lambda argv: subprocess.CompletedProcess(argv, 0, "[]\n", "")
            ),
        }
    )
    ok_report = execution.execute(
        plan_doc, root=repo, runner=ok_runner, policy_admission=base_adm
    )
    assert ok_report["status"] == "passed", ok_report
    assert any("-format" in c for c in ok_runner.calls)


def _write_runnable_actionlint_script(
    path: Path, *, scan_exit: int = 0, scan_stdout: str = "[]"
) -> bytes:
    import sys

    if sys.platform == "win32":
        content = (
            "@echo off\r\n"
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            f"echo {scan_stdout}\r\n"
            f"exit /b {scan_exit}\r\n"
        ).encode("ascii")
    else:
        content = (
            "#!/bin/sh\n"
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            f"printf '%s\\n' '{scan_stdout}'\n"
            f"exit {scan_exit}\n"
        ).encode("ascii")
    path.write_bytes(content)
    if sys.platform != "win32":
        path.chmod(0o755)
    return content


def _write_runnable_shellcheck_script(path: Path, *, version_exit: int = 0) -> bytes:
    import sys

    if sys.platform == "win32":
        content = (
            "@echo off\r\n"
            'if "%~1"=="--version" (\r\n'
            f"  echo version: {workflow_analysis.SHELLCHECK_VERSION}\r\n"
            f"  exit /b {version_exit}\r\n"
            ")\r\n"
            'echo {"comments":[]}\r\n'
            "exit /b 0\r\n"
        ).encode("ascii")
    else:
        content = (
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            f'  printf "version: %s\\n" "{workflow_analysis.SHELLCHECK_VERSION}"\n'
            f"  exit {version_exit}\n"
            "fi\n"
            "printf '{\"comments\":[]}\\n'\n"
            "exit 0\n"
        ).encode("ascii")
    path.write_bytes(content)
    if sys.platform != "win32":
        path.chmod(0o755)
    return content


def test_stage04_protected_default_verifies_bound_executable_without_flag(tmp_path):
    import sys

    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")

    exe_path = tmp_path / (
        "actionlint-slot.cmd" if sys.platform == "win32" else "actionlint-slot"
    )
    bytes_a = _write_runnable_actionlint_script(exe_path, scan_exit=0, scan_stdout="[]")
    sha_a = hashlib.sha256(bytes_a).hexdigest()
    bytes_b = _write_runnable_actionlint_script(exe_path, scan_exit=6, scan_stdout="[]")
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    assert sha_a != sha_b

    asset_a = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint-a",
            artifact_sha256=sha_a,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(exe_path),
        executable_sha256=sha_a,
    )
    asset_b = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint-b",
            artifact_sha256=sha_b,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(exe_path),
        executable_sha256=sha_b,
    )

    # Policy allows ONLY program A (pinned by digest=sha_a).
    adm_only_a = _write_policy_state(
        tmp_path / "policy-a",
        [
            {
                "rule_id": "allow-a",
                "effect": "allow",
                "reason": "allow A only",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_a,
                },
            }
        ],
        now=now,
    )

    # 1. Disk currently holds B; caller supplies A's metadata and OMITS verify_executable -> blocked, 0 calls!
    r1 = _CountingRunner()
    c1 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r1,
        policy_admission={**adm_only_a, "assets": {"actionlint": asset_a}},
    )
    assert c1["status"] == "not_executed"
    assert c1["reason"] == "executable_digest_mismatch"
    assert not [c for c in r1.calls if c and c[0] == str(exe_path)]

    # 2. Same with explicit verify_executable=True -> blocked, 0 calls.
    r2 = _CountingRunner()
    c2 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r2,
        policy_admission={
            **adm_only_a,
            "assets": {"actionlint": asset_a},
            "verify_executable": True,
        },
    )
    assert c2["status"] == "not_executed"
    assert c2["reason"] == "executable_digest_mismatch"
    assert not [c for c in r2.calls if c and c[0] == str(exe_path)]

    # 3. Caller supplies B's metadata with disk B -> no_matching_rule, 0 calls.
    r3 = _CountingRunner()
    c3 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r3,
        policy_admission={**adm_only_a, "assets": {"actionlint": asset_b}},
    )
    assert c3["status"] == "not_executed"
    assert c3["reason"] == "no_matching_rule"
    assert not [c for c in r3.calls if c and c[0] == str(exe_path)]

    # 4. Restore A on disk with A's metadata (verify_executable omitted) -> runs 2 calls and passes.
    exe_path.write_bytes(bytes_a)
    r4 = _CountingRunner()
    c4 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r4,
        policy_admission={**adm_only_a, "assets": {"actionlint": asset_a}},
    )
    assert c4["status"] == "passed", c4
    assert len([c for c in r4.calls if c and c[0] == str(exe_path)]) == 2


def test_stage04_shared_cache_binds_verified_executable_identity(tmp_path):
    import sys

    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint", "shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
        shells={"scripts/ok.sh": "#!/bin/sh\necho ok\n"},
    )
    plan_doc, _ = _build_plan_and_expected(
        repo, [".github/workflows/ci.yml", "scripts/ok.sh"]
    )
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")
    sc_item = next(c for c in plan_doc["check_scope"] if c["name"] == "shellcheck")

    al_slot = tmp_path / (
        "actionlint-cache.cmd" if sys.platform == "win32" else "actionlint-cache"
    )
    al_bytes_a = _write_runnable_actionlint_script(
        al_slot, scan_exit=0, scan_stdout="[]"
    )
    al_sha_a = hashlib.sha256(al_bytes_a).hexdigest()
    al_bytes_b = _write_runnable_actionlint_script(
        al_slot, scan_exit=6, scan_stdout="[]"
    )
    al_sha_b = hashlib.sha256(al_bytes_b).hexdigest()

    sc_slot = tmp_path / (
        "shellcheck-cache.cmd" if sys.platform == "win32" else "shellcheck-cache"
    )
    sc_bytes_a = _write_runnable_shellcheck_script(sc_slot, version_exit=0)
    sc_sha_a = hashlib.sha256(sc_bytes_a).hexdigest()
    sc_bytes_b = _write_runnable_shellcheck_script(sc_slot, version_exit=2)
    sc_sha_b = hashlib.sha256(sc_bytes_b).hexdigest()

    def _mk_asset(tool, access, version, slot, sha):
        return tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id=tool,
                tool_id_source="eci_pinned_asset",
                version=version,
                platform=_HOST_PLATFORM_STR,
                source=f"https://example.invalid/{tool}/{sha[:8]}",
                artifact_sha256=sha,
            ),
            tool_assets.ToolAccessRef(
                access_id=access,
                authority="eci_local_entry",
                tool_id=tool,
            ),
            executable_path=str(slot),
            executable_sha256=sha,
        )

    al_a = _mk_asset(
        "actionlint",
        "actionlint/check",
        workflow_analysis.ACTIONLINT_VERSION,
        al_slot,
        al_sha_a,
    )
    al_b = _mk_asset(
        "actionlint",
        "actionlint/check",
        workflow_analysis.ACTIONLINT_VERSION,
        al_slot,
        al_sha_b,
    )
    sc_a = _mk_asset(
        "shellcheck",
        "shellcheck/check",
        workflow_analysis.SHELLCHECK_VERSION,
        sc_slot,
        sc_sha_a,
    )
    sc_b = _mk_asset(
        "shellcheck",
        "shellcheck/check",
        workflow_analysis.SHELLCHECK_VERSION,
        sc_slot,
        sc_sha_b,
    )

    adm_both = _write_policy_state(
        tmp_path / "policy-both",
        [
            {
                "rule_id": "allow-al-a",
                "effect": "allow",
                "reason": "allow A",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": al_sha_a,
                },
            },
            {
                "rule_id": "allow-al-b",
                "effect": "allow",
                "reason": "allow B",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": al_sha_b,
                },
            },
            {
                "rule_id": "allow-sc-a",
                "effect": "allow",
                "reason": "allow SC A",
                "asset": {
                    "tool_id": "shellcheck",
                    "access_id": "shellcheck/check",
                    "version": workflow_analysis.SHELLCHECK_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sc_sha_a,
                },
            },
            {
                "rule_id": "allow-sc-b",
                "effect": "allow",
                "reason": "allow SC B",
                "asset": {
                    "tool_id": "shellcheck",
                    "access_id": "shellcheck/check",
                    "version": workflow_analysis.SHELLCHECK_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sc_sha_b,
                },
            },
        ],
        now=now,
    )
    adm_deny = _write_policy_state(
        tmp_path / "policy-deny",
        [
            {
                "rule_id": "deny-all",
                "effect": "deny",
                "reason": "revoked",
                "asset": {"tool_id": "actionlint"},
            }
        ],
        now=now,
    )

    shared_cache: dict = {}

    # 1. A on empty cache -> 2 calls, passed / 0.
    al_slot.write_bytes(al_bytes_a)
    r_a1 = _CountingRunner()
    res_a1 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_a1,
        policy_admission={
            **adm_both,
            "assets": {"actionlint": al_a},
            "verify_executable": True,
        },
        shared_cache=shared_cache,
    )
    assert res_a1["status"] == "passed"
    assert len([c for c in r_a1.calls if c and c[0] == str(al_slot)]) == 2

    # 2. Same verified A reuses A's cache -> 0 calls, passed / 0.
    r_a2 = _CountingRunner()
    res_a2 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_a2,
        policy_admission={
            **adm_both,
            "assets": {"actionlint": al_a},
            "verify_executable": True,
        },
        shared_cache=shared_cache,
    )
    assert res_a2["status"] == "passed"
    assert not [c for c in r_a2.calls if c and c[0] == str(al_slot)]

    # 3. Swap disk at SAME path to approved B with B's valid metadata -> cache MUST MISS, runs B (2 calls, failed / 6).
    al_slot.write_bytes(al_bytes_b)
    r_b = _CountingRunner()
    res_b = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_b,
        policy_admission={
            **adm_both,
            "assets": {"actionlint": al_b},
            "verify_executable": True,
        },
        shared_cache=shared_cache,
    )
    assert res_b["status"] == "failed"
    assert res_b["native_result"]["native_exit_code"] == 6
    assert len([c for c in r_b.calls if c and c[0] == str(al_slot)]) == 2

    # 4. Revoked policy with warm cache still denies before cache reuse -> 0 calls, not_executed.
    r_revoked = _CountingRunner()
    res_revoked = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_revoked,
        policy_admission={
            **adm_deny,
            "assets": {"actionlint": al_b},
            "verify_executable": True,
        },
        shared_cache=shared_cache,
    )
    assert res_revoked["status"] == "not_executed"
    assert res_revoked["reason"] == "matched_deny"
    assert not [c for c in r_revoked.calls if c and c[0] == str(al_slot)]

    # 5. ShellCheck readiness cache also binds verified executable identity at the same path.
    sc_cache: dict = {}
    sc_slot.write_bytes(sc_bytes_a)
    r_sc1 = _CountingRunner()
    res_sc1 = execution.run_host_check(
        plan_doc,
        sc_item,
        root=repo,
        runner=r_sc1,
        policy_admission={
            **adm_both,
            "assets": {"shellcheck": sc_a},
            "verify_executable": True,
        },
        shared_cache=sc_cache,
    )
    assert res_sc1["status"] == "passed"
    assert any("--version" in c for c in r_sc1.calls if c and c[0] == str(sc_slot))

    # Same SC A reuses readiness cache (0 --version calls, only scan call).
    r_sc2 = _CountingRunner()
    res_sc2 = execution.run_host_check(
        plan_doc,
        sc_item,
        root=repo,
        runner=r_sc2,
        policy_admission={
            **adm_both,
            "assets": {"shellcheck": sc_a},
            "verify_executable": True,
        },
        shared_cache=sc_cache,
    )
    assert res_sc2["status"] == "passed"
    assert not any("--version" in c for c in r_sc2.calls if c and c[0] == str(sc_slot))

    # Swap SC at SAME path to approved SC B (whose --version fails exit 2) -> readiness cache MUST MISS!
    sc_slot.write_bytes(sc_bytes_b)
    r_sc3 = _CountingRunner()
    res_sc3 = execution.run_host_check(
        plan_doc,
        sc_item,
        root=repo,
        runner=r_sc3,
        policy_admission={
            **adm_both,
            "assets": {"shellcheck": sc_b},
            "verify_executable": True,
        },
        shared_cache=sc_cache,
    )
    assert res_sc3["status"] == "not_executed"
    assert res_sc3["reason"] == "shellcheck_unprepared"
    assert any("--version" in c for c in r_sc3.calls if c and c[0] == str(sc_slot))


def test_stage04_launch_binding_rejects_relative_and_bare_paths_across_different_cwds(
    tmp_path, monkeypatch
):
    import sys

    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    repo, _ = _init_repo(
        tmp_path / "project",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    assert caller_dir.resolve() != repo.resolve()
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")

    tool_name = "same-tool.cmd" if sys.platform == "win32" else "same-tool"
    b_marker = tmp_path / "unapproved_b_executed.flag"
    a_path = caller_dir / tool_name
    b_path = repo / tool_name

    bytes_a = _write_runnable_actionlint_script(a_path, scan_exit=0, scan_stdout="[]")
    sha_a = hashlib.sha256(bytes_a).hexdigest()

    # Program B (in repo root with identical filename) records a sentinel if ever launched.
    if sys.platform == "win32":
        b_content = (
            "@echo off\r\n"
            f'echo B_RAN>>"{b_marker}"\r\n'
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 6\r\n"
        ).encode("ascii")
    else:
        b_content = (
            "#!/bin/sh\n"
            f'printf "B_RAN\\n" >> "{b_marker}"\n'
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            "printf '[]\\n'\n"
            "exit 6\n"
        ).encode("ascii")
    b_path.write_bytes(b_content)
    if sys.platform != "win32":
        b_path.chmod(0o755)

    def _asset_for(exe_text: str) -> tool_assets.PreparedToolAsset:
        return tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id="actionlint",
                tool_id_source="eci_pinned_asset",
                version=workflow_analysis.ACTIONLINT_VERSION,
                platform=_HOST_PLATFORM_STR,
                source="https://example.invalid/actionlint-a",
                artifact_sha256=sha_a,
            ),
            tool_assets.ToolAccessRef(
                access_id="actionlint/check",
                authority="eci_local_entry",
                tool_id="actionlint",
            ),
            executable_path=exe_text,
            executable_sha256=sha_a,
        )

    adm_only_a = _write_policy_state(
        tmp_path / "policy-cwd",
        [
            {
                "rule_id": "allow-a-only",
                "effect": "allow",
                "reason": "allow A only",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_a,
                },
            }
        ],
        now=now,
    )

    monkeypatch.chdir(caller_dir)

    # 1. Absolute path to approved A in caller_dir runs A twice and passes (both default & explicit verify).
    for verify_opt in ({}, {"verify_executable": True}):
        r_a = _CountingRunner()
        res_a = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_a,
            policy_admission={
                **adm_only_a,
                **verify_opt,
                "assets": {"actionlint": _asset_for(str(a_path))},
            },
        )
        assert res_a["status"] == "passed", res_a
        assert len([c for c in r_a.calls if c and c[0] == str(a_path.resolve())]) == 2
        assert not b_marker.exists()

    # 2. Absolute path to unapproved B in repo fails closed before launch (0 calls to B).
    for verify_opt in ({}, {"verify_executable": True}):
        r_b = _CountingRunner()
        res_b = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_b,
            policy_admission={
                **adm_only_a,
                **verify_opt,
                "assets": {"actionlint": _asset_for(str(b_path))},
            },
        )
        assert res_b["status"] == "not_executed"
        assert res_b["reason"] == "executable_digest_mismatch"
        assert not [c for c in r_b.calls if c and tool_name in c[0]]
        assert not b_marker.exists()

    # 3. Relative path (./same-tool) and bare filename (same-tool) without explicit trusted base
    #    MUST be rejected BEFORE launch (using BOTH CountingRunner and native default_run runner=None).
    for rel_input in (f"./{tool_name}", tool_name):
        for verify_opt in ({}, {"verify_executable": True}):
            for runner_arg in (_CountingRunner(), None):
                res_rel = execution.run_host_check(
                    plan_doc,
                    al_item,
                    root=repo,
                    runner=runner_arg,
                    policy_admission={
                        **adm_only_a,
                        **verify_opt,
                        "assets": {"actionlint": _asset_for(rel_input)},
                    },
                )
                assert res_rel["status"] == "not_executed", (rel_input, verify_opt)
                assert res_rel["reason"] == "executable_path_not_absolute", rel_input
                if isinstance(runner_arg, _CountingRunner):
                    assert not [c for c in runner_arg.calls if c and tool_name in c[0]]
                assert not b_marker.exists()

    # 4. Relative path and bare filename WITH explicit trusted executable_base_dir=caller_dir
    #    resolve ONCE to absolute A, pass absolute A to argv[0] & cache, and NEVER run B.
    shared_cache: dict = {}
    for idx, rel_input in enumerate((f"./{tool_name}", tool_name)):
        r_trusted = _CountingRunner()
        res_trusted = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_trusted,
            policy_admission={
                **adm_only_a,
                "executable_base_dir": str(caller_dir),
                "assets": {"actionlint": _asset_for(rel_input)},
            },
            shared_cache=shared_cache,
        )
        assert res_trusted["status"] == "passed", res_trusted
        if idx == 0:
            tool_calls = [c for c in r_trusted.calls if c and tool_name in c[0]]
            assert len(tool_calls) == 2
            assert all(c[0] == str(a_path.resolve()) for c in tool_calls)
        else:
            assert not [c for c in r_trusted.calls if c and tool_name in c[0]]
        assert not b_marker.exists()

    # 5. Native default runner (runner=None) with explicit trusted base also executes A cleanly and never B.
    res_native = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=None,
        policy_admission={
            **adm_only_a,
            "executable_base_dir": str(caller_dir),
            "assets": {"actionlint": _asset_for(tool_name)},
        },
    )
    assert res_native["status"] == "passed", res_native
    assert not b_marker.exists()

    # 6. Path traversal escaping executable_base_dir fails closed before launch.
    escape_rel = f"../project/repo/{tool_name}"
    res_escape = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=None,
        policy_admission={
            **adm_only_a,
            "executable_base_dir": str(caller_dir),
            "assets": {"actionlint": _asset_for(escape_rel)},
        },
    )
    assert res_escape["status"] == "not_executed"
    assert res_escape["reason"] == "executable_path_outside_base"
    assert not b_marker.exists()


def test_stage04_digest_pinned_path_and_wrapper_launch_binding(tmp_path, monkeypatch):
    import os
    import sys

    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")
    wf_sc_item = next(
        c for c in plan_doc["check_scope"] if c["name"] == "workflow_shellcheck"
    )

    path_bin = tmp_path / "path_bin"
    path_bin.mkdir()
    al_exe = path_bin / ("actionlint.cmd" if sys.platform == "win32" else "actionlint")
    sc_exe = path_bin / ("shellcheck.cmd" if sys.platform == "win32" else "shellcheck")
    b_marker = tmp_path / "path_unapproved_b.flag"

    bytes_a = _write_runnable_actionlint_script(al_exe, scan_exit=0, scan_stdout="[]")
    sha_a = hashlib.sha256(bytes_a).hexdigest()

    if sys.platform == "win32":
        bytes_b = (
            "@echo off\r\n"
            f'echo B_RAN>>"{b_marker}"\r\n'
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 6\r\n"
        ).encode("ascii")
    else:
        bytes_b = (
            "#!/bin/sh\n"
            f'printf "B_RAN\\n" >> "{b_marker}"\n'
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            "printf '[]\\n'\n"
            "exit 6\n"
        ).encode("ascii")
    sha_b = hashlib.sha256(bytes_b).hexdigest()
    assert sha_a != sha_b

    sc_bytes_a = _write_runnable_shellcheck_script(sc_exe, version_exit=0)
    sc_sha_a = hashlib.sha256(sc_bytes_a).hexdigest()
    sc_bytes_b = _write_runnable_shellcheck_script(sc_exe, version_exit=2)
    sc_sha_b = hashlib.sha256(sc_bytes_b).hexdigest()
    assert sc_sha_a != sc_sha_b
    sc_exe.write_bytes(sc_bytes_a)
    if sys.platform != "win32":
        sc_exe.chmod(0o755)

    dict_a = {
        "tool_id": "actionlint",
        "access_id": "actionlint/check",
        "version": workflow_analysis.ACTIONLINT_VERSION,
        "platform": dict(_HOST_PLATFORM),
        "digest": sha_a,
    }
    dict_b = {
        "tool_id": "actionlint",
        "access_id": "actionlint/check",
        "version": workflow_analysis.ACTIONLINT_VERSION,
        "platform": dict(_HOST_PLATFORM),
        "digest": sha_b,
    }
    prep_a_unbound = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/releases/actionlint-bin",
            artifact_sha256=sha_a,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
    )
    prep_a_bound = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/releases/actionlint-bin",
            artifact_sha256=sha_a,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(al_exe),
        executable_sha256=sha_a,
    )

    adm_only_a = _write_policy_state(
        tmp_path / "policy-only-a",
        [
            {
                "rule_id": "allow-a-only",
                "effect": "allow",
                "reason": "allow A only",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": None,
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_a,
                },
            },
            {
                "rule_id": "allow-sc-a-only",
                "effect": "allow",
                "reason": "allow SC A only",
                "asset": {
                    "tool_id": "shellcheck",
                    "access_id": None,
                    "version": workflow_analysis.SHELLCHECK_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sc_sha_a,
                },
            },
        ],
        now=now,
    )

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")

    # 1. Disk has approved A: bound PreparedToolAsset, dict-only, and unbound PreparedToolAsset all run A (2 calls) & pass.
    al_exe.write_bytes(bytes_a)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    for label, asset in (
        ("bound", prep_a_bound),
        ("dict-a", dict_a),
        ("unbound-prep-a", prep_a_unbound),
    ):
        for verify_opt in ({}, {"verify_executable": True}):
            runner_ok = _CountingRunner()
            res_ok = execution.run_host_check(
                plan_doc,
                al_item,
                root=repo,
                runner=runner_ok,
                policy_admission={
                    **adm_only_a,
                    **verify_opt,
                    "assets": {"actionlint": asset},
                },
            )
            assert res_ok["status"] == "passed", (label, verify_opt, res_ok)
            assert (
                len([c for c in runner_ok.calls if c and c[0] == str(al_exe.resolve())])
                == 2
            ), label
            assert not b_marker.exists()

    # Also verify real default runner (runner=None) with dict-only & unbound PreparedToolAsset on A.
    for asset in (dict_a, prep_a_unbound):
        res_def_a = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=None,
            policy_admission={**adm_only_a, "assets": {"actionlint": asset}},
        )
        assert res_def_a["status"] == "passed", res_def_a
        assert not b_marker.exists()

    # 2. Swap PATH binary to unapproved B: ALL three A inputs MUST fail closed with 0 launches (omitted & explicit verify).
    al_exe.write_bytes(bytes_b)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    for label, asset in (
        ("bound", prep_a_bound),
        ("dict-a", dict_a),
        ("unbound-prep-a", prep_a_unbound),
    ):
        for verify_opt in ({}, {"verify_executable": True}):
            for runner_arg in (_CountingRunner(), None):
                res_bad = execution.run_host_check(
                    plan_doc,
                    al_item,
                    root=repo,
                    runner=runner_arg,
                    policy_admission={
                        **adm_only_a,
                        **verify_opt,
                        "assets": {"actionlint": asset},
                    },
                )
                assert res_bad["status"] == "not_executed", (label, verify_opt)
                assert res_bad["reason"] == "executable_digest_mismatch", (
                    label,
                    verify_opt,
                )
                if isinstance(runner_arg, _CountingRunner):
                    assert not [
                        c for c in runner_arg.calls if c and "actionlint" in c[0]
                    ]
                assert not b_marker.exists()

    # 3. B's own dict asset on disk B fails policy matching with no_matching_rule and 0 launches.
    r_b_self = _CountingRunner()
    res_b_self = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_b_self,
        policy_admission={**adm_only_a, "assets": {"actionlint": dict_b}},
    )
    assert res_b_self["status"] == "not_executed"
    assert res_b_self["reason"] == "no_matching_rule"
    assert not [c for c in r_b_self.calls if c and "actionlint" in c[0]]
    assert not b_marker.exists()

    # 4. Archive source identity vs extracted binary identity must remain distinct.
    archive_sha = "a" * 64
    adm_archive = _write_policy_state(
        tmp_path / "policy-archive",
        [
            {
                "rule_id": "allow-archive",
                "effect": "allow",
                "reason": "allow archive",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": archive_sha,
                },
            }
        ],
        now=now,
    )
    al_exe.write_bytes(bytes_a)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    archive_without_exe_sha = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint_1.7.12_linux_amd64.tar.gz",
            artifact_sha256=archive_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
    )
    r_arch_unpinned = _CountingRunner()
    res_arch_unpinned = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_arch_unpinned,
        policy_admission={
            **adm_archive,
            "assets": {"actionlint": archive_without_exe_sha},
        },
    )
    assert res_arch_unpinned["status"] == "not_executed"
    assert res_arch_unpinned["reason"] == "executable_digest_unpinned"
    assert not [c for c in r_arch_unpinned.calls if c and "actionlint" in c[0]]

    archive_with_exe_sha = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint_1.7.12_linux_amd64.tar.gz",
            artifact_sha256=archive_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(al_exe),
        executable_sha256=sha_a,
    )
    r_arch_ok = _CountingRunner()
    res_arch_ok = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_arch_ok,
        policy_admission={
            **adm_archive,
            "assets": {"actionlint": archive_with_exe_sha},
        },
    )
    assert res_arch_ok["status"] == "passed", res_arch_ok
    assert len([c for c in r_arch_ok.calls if c and c[0] == str(al_exe.resolve())]) == 2

    # 5. Wrapper launch (uvx, ECI_PREFER_PATH_TOOLS unset) with digest-pinned asset and no bound executable
    #    refuses before -version because wrapper identity does not verify the wrapped tool bytes.
    monkeypatch.delenv("ECI_PREFER_PATH_TOOLS", raising=False)
    for asset in (dict_a, prep_a_unbound):
        r_wrap = _CountingRunner()
        res_wrap = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_wrap,
            policy_admission={**adm_only_a, "assets": {"actionlint": asset}},
        )
        assert res_wrap["status"] == "not_executed"
        assert res_wrap["reason"] == "wrapper_executable_unverifiable"
        assert not [c for c in r_wrap.calls if c and "actionlint" in " ".join(c)]

    # 6. Restore ECI_PREFER_PATH_TOOLS=1: verify same-program cache reuse, swap invalidation,
    #    and composite workflow_shellcheck dependency mismatch blocking.
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")
    adm_both_ab = _write_policy_state(
        tmp_path / "policy-ab",
        [
            {
                "rule_id": "allow-a",
                "effect": "allow",
                "reason": "allow A",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_a,
                },
            },
            {
                "rule_id": "allow-b",
                "effect": "allow",
                "reason": "allow B",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_b,
                },
            },
        ],
        now=now,
    )
    shared_cache: dict = {}
    al_exe.write_bytes(bytes_a)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    r_c1 = _CountingRunner()
    res_c1 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_c1,
        policy_admission={**adm_both_ab, "assets": {"actionlint": dict_a}},
        shared_cache=shared_cache,
    )
    assert res_c1["status"] == "passed"
    assert len([c for c in r_c1.calls if c and c[0] == str(al_exe.resolve())]) == 2

    # Same digest-pinned dict A hits cache (0 calls).
    r_c2 = _CountingRunner()
    res_c2 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_c2,
        policy_admission={**adm_both_ab, "assets": {"actionlint": dict_a}},
        shared_cache=shared_cache,
    )
    assert res_c2["status"] == "passed"
    assert not [c for c in r_c2.calls if c and c[0] == str(al_exe.resolve())]

    # Swap PATH binary to approved B with dict B -> cache MUST miss and run B (exit 6).
    al_exe.write_bytes(bytes_b)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    r_c3 = _CountingRunner()
    res_c3 = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_c3,
        policy_admission={**adm_both_ab, "assets": {"actionlint": dict_b}},
        shared_cache=shared_cache,
    )
    assert res_c3["status"] == "failed"
    assert res_c3["native_result"]["native_exit_code"] == 6
    assert len([c for c in r_c3.calls if c and c[0] == str(al_exe.resolve())]) == 2

    # Composite workflow_shellcheck blocks before launch when PATH shellcheck bytes mismatch digest.
    al_exe.write_bytes(bytes_a)
    sc_exe.write_bytes(sc_bytes_b)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
        sc_exe.chmod(0o755)
    dict_sc_a = {
        "tool_id": "shellcheck",
        "access_id": "shellcheck/check",
        "version": workflow_analysis.SHELLCHECK_VERSION,
        "platform": dict(_HOST_PLATFORM),
        "digest": sc_sha_a,
    }
    r_comp = _CountingRunner()
    res_comp = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=r_comp,
        policy_admission={
            **adm_only_a,
            "assets": {"actionlint": dict_a, "shellcheck": dict_sc_a},
        },
    )
    assert res_comp["status"] == "not_executed"
    assert res_comp["reason"] == "executable_digest_mismatch"
    assert not [
        c for c in r_comp.calls if c and ("actionlint" in c[0] or "shellcheck" in c[0])
    ]


def test_stage04_default_assets_enforce_direct_digest_deny_and_wrapper_exclusion(
    tmp_path, monkeypatch
):
    import os
    import sys

    from engineering_ci import tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")

    path_bin = tmp_path / "path_bin"
    path_bin.mkdir()
    al_exe = path_bin / ("actionlint.cmd" if sys.platform == "win32" else "actionlint")
    ran_marker = tmp_path / "denied_binary_ran.flag"

    if sys.platform == "win32":
        al_bytes = (
            "@echo off\r\n"
            f'echo RAN>>"{ran_marker}"\r\n'
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 0\r\n"
        ).encode("ascii")
    else:
        al_bytes = (
            "#!/bin/sh\n"
            f'printf "RAN\\n" >> "{ran_marker}"\n'
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            "printf '[]\\n'\n"
            "exit 0\n"
        ).encode("ascii")
    al_exe.write_bytes(al_bytes)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    sha_actual = hashlib.sha256(al_bytes).hexdigest()
    sha_other = "0" * 64 if sha_actual != "0" * 64 else "f" * 64

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")

    adm_deny_actual = _write_policy_state(
        tmp_path / "policy-deny-actual",
        [
            {
                "rule_id": "allow-al-broad",
                "effect": "allow",
                "reason": "broad allow",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": None,
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": None,
                },
            },
            {
                "rule_id": "deny-al-actual-sha",
                "effect": "deny",
                "reason": "revoked binary digest",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_actual,
                },
            },
        ],
        now=now,
    )

    # 1. Explicit digest -> matched_deny, 0 calls.
    explicit_dict = {
        "tool_id": "actionlint",
        "access_id": "actionlint/check",
        "version": workflow_analysis.ACTIONLINT_VERSION,
        "platform": dict(_HOST_PLATFORM),
        "digest": sha_actual,
    }
    r_exp = _CountingRunner()
    res_exp = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_exp,
        policy_admission={**adm_deny_actual, "assets": {"actionlint": explicit_dict}},
    )
    assert res_exp["status"] == "not_executed"
    assert res_exp["reason"] == "matched_deny"
    assert not [c for c in r_exp.calls if c and "actionlint" in c[0]]
    assert not ran_marker.exists()

    # 2. Omitted `assets` (default direct PATH binary) MUST also observe file SHA and hit matched_deny (0 calls).
    for runner_arg in (_CountingRunner(), None):
        res_def = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=runner_arg,
            policy_admission=adm_deny_actual,
        )
        assert res_def["status"] == "not_executed"
        assert res_def["reason"] == "matched_deny"
        if isinstance(runner_arg, _CountingRunner):
            assert not [c for c in runner_arg.calls if c and "actionlint" in c[0]]
        assert not ran_marker.exists()

    # 3. Policy denying ONLY a different digest allows the actual direct binary cleanly (2 calls).
    adm_deny_other = _write_policy_state(
        tmp_path / "policy-deny-other",
        [
            {
                "rule_id": "allow-al-broad",
                "effect": "allow",
                "reason": "broad allow",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": None,
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": None,
                },
            },
            {
                "rule_id": "deny-al-other-sha",
                "effect": "deny",
                "reason": "revoked other digest",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_other,
                },
            },
        ],
        now=now,
    )
    r_other = _CountingRunner()
    res_other = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_other,
        policy_admission=adm_deny_other,
    )
    assert res_other["status"] == "passed", res_other
    assert len([c for c in r_other.calls if c and c[0] == str(al_exe.resolve())]) == 2
    assert ran_marker.exists()
    ran_marker.unlink()

    # 4. Archive asset allowed by archive SHA is still blocked if its unpacked binary SHA is denied.
    archive_sha = "a" * 64
    adm_arch_deny_exe = _write_policy_state(
        tmp_path / "policy-arch-deny-exe",
        [
            {
                "rule_id": "allow-archive",
                "effect": "allow",
                "reason": "allow archive",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": None,
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": archive_sha,
                },
            },
            {
                "rule_id": "deny-unpacked-binary",
                "effect": "deny",
                "reason": "revoked unpacked binary",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_actual,
                },
            },
        ],
        now=now,
    )
    arch_prep = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint.tar.gz",
            artifact_sha256=archive_sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(al_exe),
        executable_sha256=sha_actual,
    )
    r_arch = _CountingRunner()
    res_arch = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_arch,
        policy_admission={**adm_arch_deny_exe, "assets": {"actionlint": arch_prep}},
    )
    assert res_arch["status"] == "not_executed"
    assert res_arch["reason"] == "matched_deny"
    assert not ran_marker.exists()

    # 5. Archive asset with omitted digest/executable_sha256 cannot exclude an applicable digest-scoped
    #    deny and fails closed without conflating archive source with a direct binary digest.
    r_arch_unpinned = _CountingRunner()
    res_arch_unpinned = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_arch_unpinned,
        policy_admission={
            **adm_deny_other,
            "assets": {
                "actionlint": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": "https://example.invalid/actionlint.tar.gz",
                }
            },
        },
    )
    assert res_arch_unpinned["status"] == "not_executed"
    assert res_arch_unpinned["reason"] == "executable_digest_unpinned"
    assert not ran_marker.exists()

    # 6. Wrapper launch (uvx, ECI_PREFER_PATH_TOOLS unset) with omitted assets cannot exclude an
    #    applicable digest-scoped deny rule and fails closed before -version.
    monkeypatch.delenv("ECI_PREFER_PATH_TOOLS", raising=False)
    r_wrap = _CountingRunner()
    res_wrap = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_wrap,
        policy_admission=adm_deny_other,
    )
    assert res_wrap["status"] == "not_executed"
    assert res_wrap["reason"] == "wrapper_executable_unverifiable"
    assert not [c for c in r_wrap.calls if c and "actionlint" in " ".join(c)]


def test_stage04_host_platform_uses_actual_os_and_blocks_declaration_conflict(
    tmp_path, monkeypatch
):
    import os
    import sys

    from engineering_ci import security_policy, tool_assets

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")

    path_bin = tmp_path / "path_bin"
    path_bin.mkdir()
    al_exe = path_bin / ("actionlint.cmd" if sys.platform == "win32" else "actionlint")
    ran_marker = tmp_path / "local_binary_ran.flag"
    if sys.platform == "win32":
        al_bytes = (
            "@echo off\r\n"
            f'echo RAN>>"{ran_marker}"\r\n'
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 0\r\n"
        ).encode("ascii")
    else:
        al_bytes = (
            "#!/bin/sh\n"
            f'printf "RAN\\n" >> "{ran_marker}"\n'
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            "printf '[]\\n'\n"
            "exit 0\n"
        ).encode("ascii")
    al_exe.write_bytes(al_bytes)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    sha_actual = hashlib.sha256(al_bytes).hexdigest()

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")

    real_plat = execution._host_platform()
    other_plat = (
        {"os": "linux", "arch": "x86_64"}
        if real_plat["os"] != "linux"
        else {"os": "windows", "arch": "x86_64"}
    )
    os_alias = {
        "windows": "win32",
        "linux": "Linux",
        "darwin": "macos",
    }.get(real_plat["os"], real_plat["os"])
    arch_alias = {
        "x86_64": "amd64",
        "arm64": "aarch64",
    }.get(real_plat["arch"], real_plat["arch"])
    real_alias_str = f"{os_alias}/{arch_alias}"
    real_alias_map = {"os": os_alias, "arch": arch_alias}

    adm_allow_other_deny_real = _write_policy_state(
        tmp_path / "policy-deny-real",
        [
            {
                "rule_id": "allow-other-os",
                "effect": "allow",
                "reason": "allow other OS",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": other_plat,
                    "source": None,
                    "digest": sha_actual,
                },
            },
            {
                "rule_id": "deny-real-os",
                "effect": "deny",
                "reason": "deny real host OS",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": real_plat,
                    "source": None,
                    "digest": sha_actual,
                },
            },
        ],
        now=now,
    )
    adm_allow_other_deny_real.pop("platform")

    adm_allow_real_deny_other = _write_policy_state(
        tmp_path / "policy-allow-real",
        [
            {
                "rule_id": "allow-real-os",
                "effect": "allow",
                "reason": "allow real host OS",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": real_plat,
                    "source": None,
                    "digest": sha_actual,
                },
            },
            {
                "rule_id": "deny-other-os",
                "effect": "deny",
                "reason": "deny other OS",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": other_plat,
                    "source": None,
                    "digest": sha_actual,
                },
            },
        ],
        now=now,
    )
    adm_allow_real_deny_other.pop("platform")

    # 1. Policy allows other OS, denies real host OS: omitted, explicit real, and valid alias
    #    all deny with 0 launches on BOTH run_host_check and execute(execution_context="host").
    for extra_opts in (
        {},
        {"platform": real_plat, "observed_platform": real_plat},
        {"platform": real_alias_str, "observed_platform": real_alias_map},
    ):
        r1 = _CountingRunner()
        res1 = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r1,
            execution_context="host",
            policy_admission={**adm_allow_other_deny_real, **extra_opts},
        )
        assert res1["status"] == "not_executed", extra_opts
        assert res1["reason"] == "matched_deny", extra_opts
        assert not [c for c in r1.calls if c and "actionlint" in c[0]]

        r1_exec = _CountingRunner()
        rep1 = execution.execute(
            plan_doc,
            root=repo,
            runner=r1_exec,
            execution_context="host",
            policy_admission={**adm_allow_other_deny_real, **extra_opts},
        )
        assert rep1["status"] == "blocked", extra_opts
        chk1 = next(c for c in rep1["checks"] if c["name"] == "actionlint")
        assert chk1["status"] == "not_executed", extra_opts
        assert chk1["reason"] == "matched_deny", extra_opts
        assert not [c for c in r1_exec.calls if c and "actionlint" in c[0]]
        assert not ran_marker.exists()

    # 2. Policy allows real host OS, denies other OS: omitted, explicit real, and valid alias
    #    all pass with 2 launches on BOTH run_host_check and execute(execution_context="host").
    for extra_opts in (
        {},
        {"platform": real_plat, "observed_platform": real_plat},
        {"platform": real_alias_str, "observed_platform": real_alias_map},
    ):
        r2 = _CountingRunner()
        res2 = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r2,
            execution_context="host",
            policy_admission={**adm_allow_real_deny_other, **extra_opts},
        )
        assert res2["status"] == "passed", (extra_opts, res2)
        assert len([c for c in r2.calls if c and c[0] == str(al_exe.resolve())]) == 2

        r2_exec = _CountingRunner()
        rep2 = execution.execute(
            plan_doc,
            root=repo,
            runner=r2_exec,
            execution_context="host",
            policy_admission={**adm_allow_real_deny_other, **extra_opts},
        )
        assert rep2["status"] == "passed", (extra_opts, rep2)
        assert (
            len([c for c in r2_exec.calls if c and c[0] == str(al_exe.resolve())]) == 2
        )
    if ran_marker.exists():
        ran_marker.unlink()

    # 3. Single-field AND dual-field platform conflicts on local host execution MUST fail closed
    #    with asset_platform_mismatch and 0 launches on BOTH run_host_check and execute
    #    (tested with both CountingRunner and real native runner=None).
    for base_policy in (adm_allow_other_deny_real, adm_allow_real_deny_other):
        for conflict_opts in (
            {"platform": other_plat},
            {"observed_platform": other_plat},
            {"platform": other_plat, "observed_platform": other_plat},
        ):
            for runner_arg in (_CountingRunner(), None):
                res_c = execution.run_host_check(
                    plan_doc,
                    al_item,
                    root=repo,
                    runner=runner_arg,
                    execution_context="host",
                    policy_admission={**base_policy, **conflict_opts},
                )
                assert res_c["status"] == "not_executed", conflict_opts
                assert res_c["reason"] == "asset_platform_mismatch", conflict_opts
                if isinstance(runner_arg, _CountingRunner):
                    assert not [
                        c for c in runner_arg.calls if c and "actionlint" in c[0]
                    ]
                assert not ran_marker.exists()

            for runner_arg in (_CountingRunner(), None):
                rep_c = execution.execute(
                    plan_doc,
                    root=repo,
                    runner=runner_arg,
                    execution_context="host",
                    policy_admission={**base_policy, **conflict_opts},
                )
                assert rep_c["status"] == "blocked", conflict_opts
                chk_c = next(c for c in rep_c["checks"] if c["name"] == "actionlint")
                assert chk_c["status"] == "not_executed", conflict_opts
                assert chk_c["reason"] == "asset_platform_mismatch", conflict_opts
                if isinstance(runner_arg, _CountingRunner):
                    assert not [
                        c for c in runner_arg.calls if c and "actionlint" in c[0]
                    ]
                assert not ran_marker.exists()

    # 4. Malformed observed_platform types return structured asset_invalid (0 launches, no crash).
    for bad_obs in ([], {}, "invalid-platform-without-slash"):
        r_bad = _CountingRunner()
        res_bad = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_bad,
            execution_context="host",
            policy_admission={
                **adm_allow_real_deny_other,
                "observed_platform": bad_obs,
            },
        )
        assert res_bad["status"] == "not_executed", bad_obs
        assert res_bad["reason"] == "asset_invalid", bad_obs
        assert not [c for c in r_bad.calls if c and "actionlint" in c[0]]

        rep_bad = execution.execute(
            plan_doc,
            root=repo,
            runner=_CountingRunner(),
            execution_context="host",
            policy_admission={
                **adm_allow_real_deny_other,
                "observed_platform": bad_obs,
            },
        )
        assert rep_bad["status"] == "blocked", bad_obs
        chk_bad = next(c for c in rep_bad["checks"] if c["name"] == "actionlint")
        assert chk_bad["status"] == "not_executed", bad_obs
        assert chk_bad["reason"] == "asset_invalid", bad_obs
        assert not ran_marker.exists()

    # 5. Canonical general policy evaluator still supports trusted non-local observation bound to
    #    its own non-local execution target (without executing any local binary).
    other_plat_str = f"{other_plat['os']}/{other_plat['arch']}"
    nonlocal_target = {
        "target_kind": "remote_container",
        "observed_platform": other_plat_str,
        "asset": tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=other_plat_str,
            source="https://example.invalid/actionlint-nonlocal",
            artifact_sha256=sha_actual,
        ),
    }
    nonlocal_allow = security_policy.evaluate_tool_admission(
        adm_allow_other_deny_real["snapshot"],
        {
            "tool_id": nonlocal_target["asset"].tool_id,
            "access_id": "actionlint/check",
            "version": nonlocal_target["asset"].version,
            "platform": nonlocal_target["asset"].platform,
            "digest": nonlocal_target["asset"].artifact_sha256,
        },
        state_path=Path(adm_allow_other_deny_real["state_path"]),
        selection_id="nonlocal-target-positive",
        protected_profile="ci-security",
        now=now,
        observed_platform=nonlocal_target["observed_platform"],
    )
    assert nonlocal_allow.allowed is True
    assert nonlocal_allow.decision == "allow"
    assert nonlocal_allow.reason == "matched_allow"

    nonlocal_mismatch = security_policy.evaluate_tool_admission(
        adm_allow_other_deny_real["snapshot"],
        {
            "tool_id": "actionlint",
            "access_id": "actionlint/check",
            "version": workflow_analysis.ACTIONLINT_VERSION,
            "platform": real_plat,
            "digest": sha_actual,
        },
        state_path=Path(adm_allow_other_deny_real["state_path"]),
        selection_id="nonlocal-target-mismatch",
        protected_profile="ci-security",
        now=now,
        observed_platform=nonlocal_target["observed_platform"],
    )
    assert nonlocal_mismatch.allowed is False
    assert nonlocal_mismatch.decision == "deny"
    assert nonlocal_mismatch.reason == "asset_platform_mismatch"
    assert not ran_marker.exists()


def test_stage04_invalid_access_id_types_return_binding_mismatch_without_type_error(
    tmp_path, monkeypatch
):
    import os
    import sys

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint",),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")

    path_bin = tmp_path / "path_bin"
    path_bin.mkdir()
    al_exe = path_bin / ("actionlint.cmd" if sys.platform == "win32" else "actionlint")
    al_bytes = _write_runnable_actionlint_script(al_exe, scan_exit=0, scan_stdout="[]")
    sha_actual = hashlib.sha256(al_bytes).hexdigest()

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")

    base_adm = _write_policy_state(
        tmp_path / "policy-access-input",
        [
            {
                "rule_id": "allow-al",
                "effect": "allow",
                "reason": "allow actionlint",
                "asset": {
                    "tool_id": "actionlint",
                    "access_id": "actionlint/check",
                    "version": workflow_analysis.ACTIONLINT_VERSION,
                    "platform": dict(_HOST_PLATFORM),
                    "source": None,
                    "digest": sha_actual,
                },
            }
        ],
        now=now,
    )
    valid_asset = {
        "tool_id": "actionlint",
        "access_id": "actionlint/check",
        "version": workflow_analysis.ACTIONLINT_VERSION,
        "platform": dict(_HOST_PLATFORM),
        "digest": sha_actual,
    }

    # 1. Valid access_id passes on BOTH run_host_check and execute.
    r_ok = _CountingRunner()
    res_ok = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_ok,
        policy_admission={**base_adm, "assets": {"actionlint": valid_asset}},
    )
    assert res_ok["status"] == "passed", res_ok
    assert len([c for c in r_ok.calls if c and c[0] == str(al_exe.resolve())]) == 2

    r_ok_exec = _CountingRunner()
    rep_ok = execution.execute(
        plan_doc,
        root=repo,
        runner=r_ok_exec,
        policy_admission={**base_adm, "assets": {"actionlint": valid_asset}},
    )
    assert rep_ok["status"] == "passed", rep_ok
    assert len([c for c in r_ok_exec.calls if c and c[0] == str(al_exe.resolve())]) == 2

    # 2. Wrong string, None, number, AND unhashable list/dict access_id (plus non-str tool_id/version)
    #    MUST return structured prepared_asset_binding_mismatch with 0 launches on BOTH entry points.
    invalid_overrides = [
        {**valid_asset, "access_id": "shellcheck/check"},
        {**valid_asset, "access_id": None},
        {**valid_asset, "access_id": 123},
        {**valid_asset, "access_id": []},
        {**valid_asset, "access_id": {}},
        {**valid_asset, "access_id": ["actionlint/check"]},
        {**valid_asset, "tool_id": ["actionlint"]},
        {**valid_asset, "version": {"v": workflow_analysis.ACTIONLINT_VERSION}},
    ]
    for bad_asset in invalid_overrides:
        r_host = _CountingRunner()
        res_host = execution.run_host_check(
            plan_doc,
            al_item,
            root=repo,
            runner=r_host,
            policy_admission={**base_adm, "assets": {"actionlint": bad_asset}},
        )
        assert res_host["status"] == "not_executed", bad_asset
        assert res_host["reason"] == "prepared_asset_binding_mismatch", bad_asset
        assert not [c for c in r_host.calls if c and "actionlint" in c[0]]

        r_plan = _CountingRunner()
        rep_plan = execution.execute(
            plan_doc,
            root=repo,
            runner=r_plan,
            policy_admission={**base_adm, "assets": {"actionlint": bad_asset}},
        )
        assert rep_plan["status"] == "blocked", bad_asset
        chk_plan = next(c for c in rep_plan["checks"] if c["name"] == "actionlint")
        assert chk_plan["status"] == "not_executed", bad_asset
        assert chk_plan["reason"] == "prepared_asset_binding_mismatch", bad_asset
        assert not [c for c in r_plan.calls if c and "actionlint" in c[0]]


def test_stage04_inline_access_enforced_across_execution_combined_scan_and_cache(
    tmp_path, monkeypatch
):
    import os
    import sys

    from engineering_ci import tool_assets

    inline_access = workflow_analysis.registered_workflow_access_id(
        "workflow_shellcheck"
    )
    wf_def = check_contract.definition_for("workflow_shellcheck")
    assert wf_def is not None
    assert inline_access == wf_def.tool_requirements[0].alternatives[0].access_id
    assert inline_access == "actionlint/shellcheck-inline"

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    repo, _ = _init_repo(
        tmp_path / "repo",
        checks=("actionlint", "workflow_shellcheck"),
        workflows={".github/workflows/ci.yml": CLEAN_ZIZMOR_WORKFLOW},
    )
    plan_doc, _ = _build_plan_and_expected(repo, [".github/workflows/ci.yml"])
    plan_doc["protected_profile"] = "ci-security"
    al_item = next(c for c in plan_doc["check_scope"] if c["name"] == "actionlint")
    wf_sc_item = next(
        c for c in plan_doc["check_scope"] if c["name"] == "workflow_shellcheck"
    )

    path_bin = tmp_path / "path_bin"
    path_bin.mkdir()
    al_exe = path_bin / ("actionlint.cmd" if sys.platform == "win32" else "actionlint")
    sc_exe = path_bin / ("shellcheck.cmd" if sys.platform == "win32" else "shellcheck")

    # Authentic actionlint wrapper emitting inline shellcheck debug lines when -debug is passed.
    if sys.platform == "win32":
        al_bytes = (
            "@echo off\r\n"
            'if "%~1"=="-version" (\r\n'
            f"  echo {workflow_analysis.ACTIONLINT_VERSION}\r\n"
            "  exit /b 0\r\n"
            ")\r\n"
            'echo %* | findstr /C:"-debug" >NUL\r\n'
            "if not errorlevel 1 (\r\n"
            "  echo [shellcheck] Run shellcheck for step 1 1>&2\r\n"
            "  echo [Linter] shellcheck found 0 issues 1>&2\r\n"
            ")\r\n"
            "echo []\r\n"
            "exit /b 0\r\n"
        ).encode("ascii")
    else:
        al_bytes = (
            "#!/bin/sh\n"
            'if [ "$1" = "-version" ]; then\n'
            f'  printf "%s\\n" "{workflow_analysis.ACTIONLINT_VERSION}"\n'
            "  exit 0\n"
            "fi\n"
            'case " $* " in *" -debug "*)\n'
            '  printf "[shellcheck] Run shellcheck for step 1\\n" >&2\n'
            '  printf "[Linter] shellcheck found 0 issues\\n" >&2\n'
            "  ;;\n"
            "esac\n"
            "printf '[]\\n'\n"
            "exit 0\n"
        ).encode("ascii")
    al_exe.write_bytes(al_bytes)
    if sys.platform != "win32":
        al_exe.chmod(0o755)
    sha_al = hashlib.sha256(al_bytes).hexdigest()

    sc_bytes = _write_runnable_shellcheck_script(sc_exe, version_exit=0)
    sha_sc = hashlib.sha256(sc_bytes).hexdigest()

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{orig_path}")
    monkeypatch.setenv("ECI_PREFER_PATH_TOOLS", "1")

    al_asset = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="actionlint",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.ACTIONLINT_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/actionlint",
            artifact_sha256=sha_al,
        ),
        tool_assets.ToolAccessRef(
            access_id="actionlint/check",
            authority="eci_local_entry",
            tool_id="actionlint",
        ),
        executable_path=str(al_exe),
        executable_sha256=sha_al,
    )
    sc_asset = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="shellcheck",
            tool_id_source="eci_pinned_asset",
            version=workflow_analysis.SHELLCHECK_VERSION,
            platform=_HOST_PLATFORM_STR,
            source="https://example.invalid/shellcheck",
            artifact_sha256=sha_sc,
        ),
        tool_assets.ToolAccessRef(
            access_id="shellcheck/check",
            authority="eci_local_entry",
            tool_id="shellcheck",
        ),
        executable_path=str(sc_exe),
        executable_sha256=sha_sc,
    )
    bound_assets = {"actionlint": al_asset, "shellcheck": sc_asset}

    allow_al_broad = {
        "rule_id": "allow-al",
        "effect": "allow",
        "reason": "allow actionlint",
        "asset": {
            "tool_id": "actionlint",
            "access_id": None,
            "version": workflow_analysis.ACTIONLINT_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": sha_al,
        },
    }
    allow_sc_broad = {
        "rule_id": "allow-sc",
        "effect": "allow",
        "reason": "allow shellcheck",
        "asset": {
            "tool_id": "shellcheck",
            "access_id": None,
            "version": workflow_analysis.SHELLCHECK_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": sha_sc,
        },
    }
    deny_inline_al = {
        "rule_id": "deny-inline-al",
        "effect": "deny",
        "reason": "deny inline actionlint",
        "asset": {
            "tool_id": "actionlint",
            "access_id": inline_access,
            "version": workflow_analysis.ACTIONLINT_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": sha_al,
        },
    }
    deny_inline_sc = {
        "rule_id": "deny-inline-sc",
        "effect": "deny",
        "reason": "deny inline shellcheck",
        "asset": {
            "tool_id": "shellcheck",
            "access_id": inline_access,
            "version": workflow_analysis.SHELLCHECK_VERSION,
            "platform": dict(_HOST_PLATFORM),
            "source": None,
            "digest": sha_sc,
        },
    }

    adm_allow_all = {
        **_write_policy_state(
            tmp_path / "pol-allow-all", [allow_al_broad, allow_sc_broad], now=now
        ),
        "assets": bound_assets,
    }
    adm_deny_inline_both = {
        **_write_policy_state(
            tmp_path / "pol-deny-inline-both",
            [allow_al_broad, allow_sc_broad, deny_inline_al, deny_inline_sc],
            now=now,
        ),
        "assets": bound_assets,
    }
    adm_deny_inline_al_only = {
        **_write_policy_state(
            tmp_path / "pol-deny-inline-al",
            [allow_al_broad, allow_sc_broad, deny_inline_al],
            now=now,
        ),
        "assets": bound_assets,
    }
    adm_deny_inline_sc_only = {
        **_write_policy_state(
            tmp_path / "pol-deny-inline-sc",
            [allow_al_broad, allow_sc_broad, deny_inline_sc],
            now=now,
        ),
        "assets": bound_assets,
    }

    # 1. Warm cache when inline is allowed -> executes inline step (1 step) and passes.
    shared_cache: dict = {}
    r_warm = _CountingRunner()
    res_warm = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=r_warm,
        policy_admission=adm_allow_all,
        shared_cache=shared_cache,
    )
    assert res_warm["status"] == "passed", res_warm
    assert (
        res_warm["native_result"]["evidence"]["coverage"]["inline_shell_steps_invoked"]
        == 1
    )

    # 2. Switch to inline-denied policy on BOTH empty cache AND warm cache -> matched_deny, 0 calls!
    for label, adm_denied in (
        ("deny-both", adm_deny_inline_both),
        ("deny-al-inline", adm_deny_inline_al_only),
        ("deny-sc-inline", adm_deny_inline_sc_only),
    ):
        for cache_arg in ({}, shared_cache):
            r_blk = _CountingRunner()
            res_blk = execution.run_host_check(
                plan_doc,
                wf_sc_item,
                root=repo,
                runner=r_blk,
                policy_admission=adm_denied,
                shared_cache=cache_arg,
            )
            assert res_blk["status"] == "not_executed", label
            assert res_blk["reason"] == "matched_deny", label
            assert not [
                c
                for c in r_blk.calls
                if c and ("actionlint" in c[0] or "shellcheck" in c[0])
            ], label

    # 3. Standalone actionlint remains allowed when only inline access is denied.
    r_al_only = _CountingRunner()
    res_al_only = execution.run_host_check(
        plan_doc,
        al_item,
        root=repo,
        runner=r_al_only,
        policy_admission=adm_deny_inline_both,
    )
    assert res_al_only["status"] == "passed", res_al_only
    assert len([c for c in r_al_only.calls if c and c[0] == str(al_exe.resolve())]) == 2
    assert not any("-debug" in c for c in r_al_only.calls)

    # 4. Combined execution (actionlint + workflow_shellcheck) with inline denied:
    #    actionlint runs standalone with -shellcheck= (0 inline steps), workflow_shellcheck is matched_deny.
    r_combined = _CountingRunner()
    rep_combined = execution.execute(
        plan_doc,
        root=repo,
        runner=r_combined,
        policy_admission=adm_deny_inline_both,
    )
    by_comb = {c["name"]: c for c in rep_combined["checks"]}
    assert by_comb["actionlint"]["status"] == "passed"
    assert (
        by_comb["actionlint"]["native_result"]["evidence"]["coverage"][
            "shellcheck_inline_enabled"
        ]
        is False
    )
    assert by_comb["workflow_shellcheck"]["status"] == "not_executed"
    assert by_comb["workflow_shellcheck"]["reason"] == "matched_deny"
    assert not any("shellcheck" in Path(c[0]).name for c in r_combined.calls if c)
    al_scans = [c for c in r_combined.calls if "-format" in c]
    assert al_scans and all("-shellcheck=" in c for c in al_scans)

    # 5. Component-only allow (actionlint/check + shellcheck/check, NO inline allow) fails closed on inline
    #    while standalone actionlint still passes.
    adm_comp_only = {
        **_write_policy_state(
            tmp_path / "pol-comp-only",
            [
                {
                    **allow_al_broad,
                    "asset": {
                        **allow_al_broad["asset"],
                        "access_id": "actionlint/check",
                    },
                },
                {
                    **allow_sc_broad,
                    "asset": {
                        **allow_sc_broad["asset"],
                        "access_id": "shellcheck/check",
                    },
                },
            ],
            now=now,
        ),
        "assets": bound_assets,
    }
    r_no_inline = _CountingRunner()
    res_no_inline = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=r_no_inline,
        policy_admission=adm_comp_only,
    )
    assert res_no_inline["status"] == "not_executed"
    assert res_no_inline["reason"] == "no_matching_rule"
    assert not [
        c
        for c in r_no_inline.calls
        if c and ("actionlint" in c[0] or "shellcheck" in c[0])
    ]

    # 6. Component constraint still applies even when inline access itself is allowed.
    adm_deny_sc_comp = {
        **_write_policy_state(
            tmp_path / "pol-deny-sc-comp",
            [
                allow_al_broad,
                allow_sc_broad,
                {
                    "rule_id": "deny-sc-component",
                    "effect": "deny",
                    "reason": "deny shellcheck component",
                    "asset": {
                        "tool_id": "shellcheck",
                        "access_id": "shellcheck/check",
                        "version": workflow_analysis.SHELLCHECK_VERSION,
                        "platform": dict(_HOST_PLATFORM),
                        "source": None,
                        "digest": sha_sc,
                    },
                },
            ],
            now=now,
        ),
        "assets": bound_assets,
    }
    r_comp_deny = _CountingRunner()
    res_comp_deny = execution.run_host_check(
        plan_doc,
        wf_sc_item,
        root=repo,
        runner=r_comp_deny,
        policy_admission=adm_deny_sc_comp,
    )
    assert res_comp_deny["status"] == "not_executed"
    assert res_comp_deny["reason"] == "matched_deny"
    assert not [
        c
        for c in r_comp_deny.calls
        if c and ("actionlint" in c[0] or "shellcheck" in c[0])
    ]
