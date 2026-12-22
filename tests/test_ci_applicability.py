"""CI applicability policy: cumulative input contract and fail-closed wiring."""

import ast
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from engineering_ci import ci_applicability, ci_check_inputs, selection
from engineering_ci.cli import dispatch

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
DAGGER_MAIN = ROOT / ".dagger/src/engineering_ci_module/main.py"
DAGGER_REPOSITORY = ROOT / ".dagger/src/engineering_ci_module/repository.py"
DAGGER_TOOLING = ROOT / ".dagger/src/engineering_ci_module/tooling.py"
CONTRACT = ROOT / "src/engineering_ci/ci_check_inputs.py"


def _git(root, *args):
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "applicability@example.invalid")
    _git(path, "config", "user.name", "Applicability Test")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "base.txt")
    _git(path, "commit", "-q", "-m", "base")
    return path


def _commit(root, relative, text="# change\n"):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(root, "add", relative)
    _git(root, "commit", "-q", "-m", f"change {relative}")


def _changes(root, base="HEAD^"):
    return selection.changeset(root, base=base, head="HEAD", mode="commit")


def _report(root, *, base="HEAD^", full=False, full_reason=None, previous_commit=None):
    return ci_applicability.build_report(
        _changes(root, base=base) if root is not None else None,
        event="pull_request",
        full=full,
        full_reason=full_reason,
        requested_base="HEAD^" if root is not None else None,
        requested_head="HEAD",
        previous_commit=previous_commit,
    )


def _statuses(report):
    return {
        check["name"]: check["status"]
        for check in report["layer_3_planned_scope"]["checks"]
    }


def _check(report, name):
    return next(
        check
        for check in report["layer_3_planned_scope"]["checks"]
        if check["name"] == name
    )


_SOURCE_PYTHON = (
    "lint",
    "format-check",
    "pyright-contracts",
    "vulture",
    "deptry",
    "tach",
    "tests",
)


def _only(*names):
    result = dict.fromkeys(
        [
            "lint",
            "format-check",
            "pyright-contracts",
            "vulture",
            "deptry",
            "tach",
            "local-links",
            "tests",
            "version",
            "lock",
        ],
        "not_applicable",
    )
    for name in names:
        result[name] = "applicable"
    return result


@pytest.mark.parametrize(
    ("relative", "text"),
    [
        ("guides/common-tasks.md", "# guide\n"),
        ("design/execution-graph/README.md", "# design\n"),
        ("docs/architecture/local-checks.md", "# local\n"),
        ("AGENTS.md", "# agents\n"),
        (".agent/upstream-observations.md", "# observation\n"),
        ("scripts/README.md", "# scripts\n"),
    ],
)
def test_source_excluded_documentation_runs_local_links_only(tmp_path, relative, text):
    root = _repo(tmp_path / "repo")
    _commit(root, relative, text)
    report = _report(root)
    assert _statuses(report) == _only("local-links")
    assert report["layer_2_candidate"]["status"] == "applicable"
    assert report["layer_2_candidate"]["reason"] == "applicable_checks_present"
    assert report["increment"]["status"] == "unavailable"


def test_contract_schema_under_docs_keeps_repository_source_checks(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "docs/architecture/release/manifest.schema.json", "{}\n")
    report = _report(root)
    assert _statuses(report) == _only("pyright-contracts", "tests")
    assert _check(report, "tests")["reason"] == "repository_source_inputs"


def test_root_markdown_is_formatted_but_not_linted(tmp_path):
    # Ruff 0.16.10: format reads Markdown code blocks, check does not.
    root = _repo(tmp_path / "repo")
    _commit(root, "README.md", "# readme\n")
    report = _report(root)
    assert _statuses(report) == _only(
        "format-check", "pyright-contracts", "tests", "local-links"
    )
    assert _check(report, "lint")["reason"] == "no_check_inputs"


def test_notebook_and_nested_ruff_config_are_lint_and_format_inputs(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "examples/probe.ipynb", "{}\n")
    _commit(root, "src/ruff.toml", "line-length = 100\n")
    _commit(root, "src/pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    report = _report(root, base="HEAD~3")
    assert _statuses(report) == _only(
        "lint", "format-check", "pyright-contracts", "tests", "lock"
    )
    assert _check(report, "lock")["reason"] == "check_inputs_changed"


def test_nested_gitignore_is_a_ruff_and_tach_discovery_input(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "src/.gitignore", "generated.py\n")
    report = _report(root)
    assert _statuses(report) == _only(
        "lint", "format-check", "pyright-contracts", "tach", "tests"
    )


@pytest.mark.parametrize(
    "path",
    ["src/engineering_ci/hygiene.py", "src/engineering_ci/native_producer.py"],
)
def test_python_contract_change_runs_the_repository_source_checks(tmp_path, path):
    root = _repo(tmp_path / "repo")
    _commit(root, path, "VALUE = 1\n")
    report = _report(root)
    assert _statuses(report) == _only(*_SOURCE_PYTHON)
    assert _check(report, "pyright-contracts")["reason"] == "repository_source_inputs"
    assert {
        "job": "python-ci",
        "checks": ["pyright-contracts"],
        "planned": True,
    } in report["layer_3_planned_scope"]["invocations"]


def test_version_check_implementation_is_a_version_input(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "src/engineering_ci/release/version.py", "VALUE = 1\n")
    report = _report(root)
    assert _statuses(report) == _only(*_SOURCE_PYTHON, "version")


@pytest.mark.parametrize(
    ("path", "self_verification"),
    [
        ("tach.toml", True),
        ("src/engineering_ci/runtime/tach.domain.toml", False),
    ],
)
def test_tach_config_selects_the_graph_check(tmp_path, path, self_verification):
    root = _repo(tmp_path / "repo")
    _commit(root, path, "# Tach configuration change\n")
    report = _report(root)
    if self_verification:
        assert set(_statuses(report).values()) == {"applicable"}
        assert report["layer_2_candidate"]["reason"] == "self_verification_inputs"
        tach_check = next(
            check for check in ci_check_inputs.CI_CHECKS if check.name == "tach"
        )
        assert ci_check_inputs.matches_check(path, tach_check)
    else:
        assert _statuses(report) == _only("tach", "pyright-contracts", "tests")
        assert _check(report, "tach")["inputs"] == [path]


def test_vulture_whitelist_is_a_vulture_input(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "config/vulture_whitelist.py", "def _keep(name):\n    return name\n")
    report = _report(root)
    assert _statuses(report) == _only(*_SOURCE_PYTHON)


def test_workspace_member_pyproject_is_a_lock_input(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "tests/fixtures/python-app/pyproject.toml", "[project]\n")
    report = _report(root)
    assert _statuses(report) == _only(
        "lint", "format-check", "pyright-contracts", "tests", "lock"
    )


@pytest.mark.parametrize(
    "relative",
    [
        ".dagger/src/engineering_ci_module/repository.py",
        ".dagger/src/engineering_ci_module/main.py",
        ".dagger/src/engineering_ci_module/tooling.py",
        ".dagger/sdk/src/dagger/client/gen.py",
        "pyproject.toml",
        "uv.toml",
        ".dagger/uv.toml",
        ".github/workflows/ci.yml",
    ],
)
def test_shared_toolchain_change_escalates_to_every_check(tmp_path, relative):
    root = _repo(tmp_path / "repo")
    _commit(root, relative, "changed: true\n")
    report = _report(root)
    assert set(_statuses(report).values()) == {"applicable"}
    assert report["layer_2_candidate"]["reason"] == "toolchain_inputs"


@pytest.mark.parametrize(
    "relative",
    [
        "src/engineering_ci/ci_check_inputs.py",
        "src/engineering_ci/ci_applicability.py",
        "src/engineering_ci/cli/__init__.py",
        "src/engineering_ci/cli/dispatch.py",
        "src/engineering_ci/git_source.py",
        "src/engineering_ci/source_inventory.py",
        "src/engineering_ci/plan_contract.py",
        "src/engineering_ci/expected_checks.py",
        "src/engineering_ci/identity/wire.py",
        "src/engineering_ci/selection.py",
        "tests/test_ci_applicability.py",
    ],
)
def test_self_verification_inputs_cannot_cancel_their_own_checks(tmp_path, relative):
    root = _repo(tmp_path / "repo")
    _commit(root, relative, "# changed\n")
    report = _report(root)
    assert set(_statuses(report).values()) == {"applicable"}
    assert report["layer_2_candidate"]["reason"] == "self_verification_inputs"
    for check in report["layer_3_planned_scope"]["checks"]:
        assert check["reason"] == "self_verification_inputs"


def test_mixed_change_takes_the_union_of_applicable_checks(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "guides/common-tasks.md")
    _commit(root, "src/engineering_ci/hygiene.py", "VALUE = 1\n")
    _commit(root, "docs/architecture/release/manifest.schema.json", "{}\n")
    report = _report(root, base="HEAD~3")
    assert _statuses(report) == _only(*_SOURCE_PYTHON, "local-links")


def test_incomplete_change_set_escalates_and_never_skips(tmp_path):
    root = _repo(tmp_path / "repo")
    changes = _changes(root, base="missing-ref")
    assert changes.complete is False
    report = ci_applicability.build_report(changes, event="pull_request")
    assert set(_statuses(report).values()) == {"applicable"}
    assert report["layer_2_candidate"]["status"] == "escalated"
    assert report["layer_2_candidate"]["reason"] == "changeset_incomplete"
    assert _check(report, "lint")["reason"] == "changeset_incomplete"


def test_empty_change_set_is_explicitly_not_applicable(tmp_path):
    root = _repo(tmp_path / "repo")
    _git(root, "commit", "-q", "--allow-empty", "-m", "empty")
    report = _report(root)
    assert set(_statuses(report).values()) == {"not_applicable"}
    assert report["layer_2_candidate"]["reason"] == "no_changed_paths"


def test_explicit_full_verification_overrides_a_documentation_change(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "guides/common-tasks.md")
    report = _report(root, full=True, full_reason="release_workflow_call")
    assert set(_statuses(report).values()) == {"applicable"}
    assert report["layer_2_candidate"]["status"] == "escalated"
    assert _check(report, "tests")["reason"] == "release_workflow_call"
    assert report["layer_1_trigger"]["full_requested"] is True


def test_release_call_without_a_base_keeps_identity_unbound():
    report = ci_applicability.build_report(
        None,
        event="workflow_call",
        full=True,
        full_reason="explicit_caller_full",
        requested_base=None,
        requested_head="a" * 40,
    )
    assert set(_statuses(report).values()) == {"applicable"}
    candidate = report["layer_2_candidate"]
    assert candidate["snapshot"] is None
    assert candidate["complete"] is None
    assert candidate["head_commit"] is None
    assert candidate["requested_head"] == "a" * 40
    assert candidate["identity_status"] == "not_bound_to_change_set"
    assert report["layer_2_candidate"]["status"] == "escalated"


def test_report_separates_planned_scope_from_observed_execution(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "src/engineering_ci/selection.py")
    report = _report(root)
    assert "layer_3_execution" not in report
    assert report["layer_3_planned_scope"]["claim"] == "planned_scope_only"
    observation = report["execution_observation"]
    assert observation["status"] == "not_observed_in_this_report"
    assert observation["authority"] == ["#52", "#75", "#86"]


def test_previous_commit_is_recorded_without_claiming_reuse(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "src/engineering_ci/selection.py", "VALUE = 1\n")
    report = _report(root, previous_commit="a" * 40)
    increment = report["increment"]
    assert increment["status"] == "unavailable"
    assert increment["reason"] == "trusted_evidence_admission_unavailable"
    assert increment["owner"] == "#63"
    assert increment["previous_commit"] == "a" * 40


def test_git_path_identity_is_preserved(tmp_path):
    root = _repo(tmp_path / "repo")
    changes = _changes(root)
    literal = selection.ChangeSet(
        root=changes.root,
        base_ref=changes.base_ref,
        head_ref=changes.head_ref,
        base_commit=changes.base_commit,
        head_commit=changes.head_commit,
        tree=changes.tree,
        paths=("guides\\probe.txt",),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
    )
    checks, status, _ = ci_applicability.decide(literal)
    assert status == "applicable"
    by_name = {check["name"]: check for check in checks}
    # A literal backslash on POSIX is part of the filename, not a separator.
    assert by_name["tests"]["status"] == "applicable"
    assert by_name["pyright-contracts"]["status"] == "applicable"
    assert by_name["lint"]["status"] == "not_applicable"
    assert by_name["format-check"]["status"] == "not_applicable"


def test_local_link_inputs_are_the_paths_lychee_reads():
    assert ci_check_inputs.is_local_link_input("guides/common-tasks.md")
    assert ci_check_inputs.is_local_link_input("README.md")
    assert ci_check_inputs.is_local_link_input("lychee.toml")
    assert ci_check_inputs.is_local_link_input(".lycheeignore")
    assert ci_check_inputs.is_local_link_input(".ignore")
    assert ci_check_inputs.is_local_link_input("docs/.ignore")
    assert ci_check_inputs.is_local_link_input("docs/sub/.ignore")
    assert ci_check_inputs.is_local_link_input("guides/.ignore")
    assert ci_check_inputs.is_local_link_input(
        "docs/verification/python-static-adoption/README.md"
    )
    assert not ci_check_inputs.is_local_link_input(".lychee.toml")
    assert not ci_check_inputs.is_local_link_input("docs/lychee.toml")
    assert not ci_check_inputs.is_local_link_input("tests/.ignore")
    assert not ci_check_inputs.is_local_link_input(".dagger/.ignore")
    assert not ci_check_inputs.is_local_link_input("docs-other/.ignore")
    assert not ci_check_inputs.is_local_link_input("docs/foo.ignore")
    assert not ci_check_inputs.is_local_link_input("guides-other/probe.md")
    assert not ci_check_inputs.is_local_link_input("src/engineering_ci/selection.py")
    assert not ci_check_inputs.is_local_link_input(
        "docs/verification/python-static-adoption/repair-192-followup/dagger/positive-plain.txt"
    )
    targets = ci_check_inputs.local_link_scan_targets(
        ["README.md", "lychee.toml", ".lycheeignore", ".ignore", "docs/"]
    )
    assert "lychee.toml" not in targets
    assert ".lycheeignore" not in targets
    assert ".ignore" not in targets


@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("lychee.toml", 'include_fragments = "full"\n'),
        (".lycheeignore", "missing\\.md\n"),
        (".ignore", "docs/ignored.md\n"),
        ("docs/.ignore", "ignored.md\n"),
        ("docs/sub/.ignore", "ignored.md\n"),
    ],
)
def test_editing_lychee_config_selects_local_links(tmp_path, capsys, relative, content):
    root = _repo(tmp_path / "repo")
    _commit(root, relative, content)
    output = tmp_path / "github-output.txt"
    code = ci_applicability.main(
        [
            "--root",
            str(root),
            "--event",
            "pull_request",
            "--base",
            "HEAD^",
            "--head",
            "HEAD",
            "--github-output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert _check(report, "local-links")["status"] == "applicable"
    assert _check(report, "local-links")["reason"] == "check_inputs_changed"
    assert _check(report, "lint")["status"] == "not_applicable"
    assert _check(report, "format-check")["status"] == "not_applicable"
    lines = output.read_text(encoding="utf-8").splitlines()
    assert "local_links=true" in lines
    assert "lint=false" in lines


@pytest.mark.parametrize("relative", ["tests/.ignore", ".dagger/.ignore"])
def test_editing_unscanned_directory_ignore_does_not_select_local_links(
    tmp_path, capsys, relative
):
    root = _repo(tmp_path / "repo")
    _commit(root, relative, "ignored.md\n")
    output = tmp_path / "github-output.txt"
    code = ci_applicability.main(
        [
            "--root",
            str(root),
            "--event",
            "pull_request",
            "--base",
            "HEAD^",
            "--head",
            "HEAD",
            "--github-output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert _check(report, "local-links")["status"] == "not_applicable"
    assert "local_links=false" in output.read_text(encoding="utf-8").splitlines()


def test_editing_a_shell_script_does_not_select_local_links(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "scripts/check.sh", "echo ok\n")
    report = _report(root)
    assert _check(report, "local-links")["status"] == "not_applicable"


def test_deleting_a_non_document_rechecks_local_links(tmp_path):
    root = _repo(tmp_path / "repo")
    _commit(root, "scripts/check.sh", "echo ok\n")
    _git(root, "rm", "scripts/check.sh")
    _git(root, "commit", "-q", "-m", "delete scripts/check.sh")
    report = _report(root)
    assert _check(report, "local-links")["status"] == "applicable"
    assert _check(report, "local-links")["reason"] == "deleted_paths"
    assert _check(report, "lint")["status"] == "not_applicable"


def test_directory_prefix_does_not_match_a_sibling_name(tmp_path):
    root = _repo(tmp_path / "repo")
    changes = _changes(root)
    sibling = selection.ChangeSet(
        root=changes.root,
        base_ref=changes.base_ref,
        head_ref=changes.head_ref,
        base_commit=changes.base_commit,
        head_commit=changes.head_commit,
        tree=changes.tree,
        paths=("guides-other/probe.md",),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
    )
    checks, status, _ = ci_applicability.decide(sibling)
    assert status == "applicable"
    assert {check["name"] for check in checks if check["status"] == "applicable"} == {
        "format-check",
        "pyright-contracts",
        "tests",
    }


def test_ci_checks_match_native_definitions_and_workflow_jobs():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    applicability = _job_block(workflow, "change-applicability")
    check_names = {
        node.name
        for container in ast.parse(DAGGER_MAIN.read_text(encoding="utf-8")).body
        if isinstance(container, ast.ClassDef)
        for node in container.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if "check"
        in {
            decorator.id
            for decorator in node.decorator_list
            if isinstance(decorator, ast.Name)
        }
    }
    for check in ci_check_inputs.CI_CHECKS:
        assert check.dagger_check.replace("-", "_") in check_names, check.name
        assert f"  {check.job}:" in workflow, check.job
        assert (
            f"      {check.github_output}: ${{{{ steps.decide.outputs.{check.github_output} }}}}"
            in applicability
        )
        assert f"needs.change-applicability.outputs.{check.github_output}" in workflow


def _job_block(workflow, job):
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)",
        workflow,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, job
    return match.group(1)


def test_workflow_jobs_run_after_a_failed_decision_and_require_prior_steps():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    decision = _job_block(workflow, "change-applicability")
    assert (
        "name: ${{ steps.decide.outcome == 'success' && "
        "'ci-applicability' || 'ci-applicability-diagnostics' }}"
    ) in decision
    for job in ("python-ci", "sync-tool-tests", "version-metadata"):
        block = _job_block(workflow, job)
        assert "    if: ${{ !cancelled() }}" in block, job
        assert "success() && !cancelled()" in block, job
        assert "!= 'false'" in block, job
    telemetry = _job_block(workflow, "dagger-native-telemetry")
    assert "needs: [change-applicability]" not in telemetry
    assert "change-applicability.outputs.tests" not in telemetry


def _step_conditions(block):
    return re.findall(r"^        if: \$\{\{ (.+) \}\}$", block, re.MULTILINE)


def test_core_ci_exports_one_native_execution_and_gates_before_diagnostics():
    block = _job_block(WORKFLOW.read_text(encoding="utf-8"), "sync-tool-tests")
    assert "name: Run all core unit and process tests" in block
    assert block.count("api call repository-test-artifacts") == 1
    export = block.index("export --path core-evidence")
    gate = block.index("ci.py gate core-evidence")
    diagnostics = block.index("ci.py publish-ci core-evidence core-diagnostics")
    assert export < gate < diagnostics
    assert "--check=tests" not in block
    assert "steps.core_diagnostics.outcome == 'success'" in block
    assert "artifact_id: ${{ steps.core_artifact.outputs.artifact-id }}" in block
    assert "name: core-tests" in block


@pytest.mark.parametrize(
    ("path", "force_full"),
    [
        *((path, "true") for path in ci_check_inputs.SELF_VERIFICATION_FILES),
        *(
            (prefix + "main.py", "true")
            for prefix in ci_check_inputs.SELF_VERIFICATION_PREFIXES
        ),
        ("src/engineering_ci/selection.py.bak", "false"),
        ("src/engineering_ci/runtime/tach.domain.toml", "false"),
        ("guides/common-tasks.md", "false"),
    ],
)
def test_native_workflow_guard_and_classifier_outputs_are_independent(
    tmp_path, path, force_full
):
    root = _repo(tmp_path / "repo")
    _commit(root, path)
    workflow = WORKFLOW.read_text(encoding="utf-8")
    decision = _job_block(workflow, "change-applicability")
    assert "force_full: ${{ steps.guard.outputs.force_full }}" in decision
    guard_outputs = _run_workflow_guard(root, tmp_path, decision)
    assert guard_outputs == {
        "force_full": force_full,
        "full_reason": "self_verification_inputs" if force_full == "true" else "",
    }
    classifier_outputs = {
        check.github_output: "false" for check in ci_check_inputs.CI_CHECKS
    }
    outputs = {**classifier_outputs, **guard_outputs}
    for job, number_of_gates in (
        ("python-ci", 9),
        ("sync-tool-tests", 3),
        ("version-metadata", 3),
    ):
        conditions = [
            condition
            for condition in _step_conditions(_job_block(workflow, job))
            if "needs.change-applicability" in condition
        ]
        assert len(conditions) == number_of_gates
        for condition in conditions:
            assert _evaluate_condition(
                condition,
                cancelled=False,
                setup_ok=True,
                decision_ok=True,
                outputs=outputs,
            ) is (force_full == "true")


def _workflow_step_run(decision, step_id):
    match = re.search(
        rf"^        id: {step_id}\n[\s\S]*?^        run: \|\n((?:^ {{10}}[^\n]*\n|^\n)+)",
        decision,
        re.MULTILINE,
    )
    assert match is not None
    return dedent(match.group(1))


def _workflow_bash(root):
    if os.name == "nt":
        git_exec = Path(_git(root, "--exec-path").stdout.strip())
        return str(git_exec.parents[2] / "bin" / "bash.exe")
    return "bash"


def _run_workflow_guard(root, tmp_path, decision, *, base="HEAD^"):
    output = tmp_path / "guard-output.txt"
    subprocess.run(
        [_workflow_bash(root), "-c", _workflow_step_run(decision, "guard")],
        cwd=root,
        env={
            **os.environ,
            "EVENT_NAME": "pull_request",
            "PR_BASE_SHA": _git(root, "rev-parse", base).stdout.strip(),
            "HEAD_SHA": _git(root, "rev-parse", "HEAD").stdout.strip(),
            "PUSH_BEFORE_SHA": "",
            "FULL_INPUT": "",
            "COVERAGE_INPUT": "",
            "RUNNER_TEMP": tmp_path.as_posix(),
            "GITHUB_OUTPUT": output.as_posix(),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def _evaluate_condition(condition, *, cancelled, setup_ok, decision_ok, outputs=None):
    """Evaluate the workflow's own condition text for the documented truth table.

    GitHub evaluates the expressions natively; this helper only substitutes the
    exact tokens this workflow uses so the declared fallback semantics can be
    tested without starting a failing Workflow.
    """
    outputs = outputs or {}
    expr = condition.replace("${{", "").replace("}}", "").strip()
    expr = expr.replace("!cancelled()", "False" if cancelled else "True")
    expr = expr.replace("success()", "True" if setup_ok else "False")
    expr = expr.replace(
        "needs.change-applicability.result != 'success'",
        "True" if not decision_ok else "False",
    )

    def _replace_output(match):
        value = outputs.get(match.group(1))
        return "True" if value != "false" else "False"

    expr = re.sub(
        r"needs\.change-applicability\.outputs\.(\w+) != 'false'",
        _replace_output,
        expr,
    )
    expr = expr.replace("&&", " and ").replace("||", " or ")
    assert set(re.findall(r"[A-Za-z_]+", expr)) <= {
        "True",
        "False",
        "and",
        "or",
        "not",
    }, expr
    return bool(eval(expr, {"__builtins__": {}}, {}))


def test_job_fallback_truth_table():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    for job in ("python-ci", "sync-tool-tests", "version-metadata"):
        condition = _job_block(workflow, job).split("    if: ", 1)[1].splitlines()[0]
        assert _evaluate_condition(
            condition, cancelled=False, setup_ok=True, decision_ok=False
        )
        assert not _evaluate_condition(
            condition, cancelled=True, setup_ok=True, decision_ok=True
        )


@pytest.mark.parametrize(
    ("check", "output_name", "progress_logs"),
    [
        ("lint", "lint", False),
        ("pyright-contracts", "pyright_contracts", True),
        ("vulture", "vulture", True),
        ("deptry", "deptry", True),
        ("tach", "tach", True),
        ("local-links", "local_links", True),
    ],
)
def test_step_fallback_truth_table(check, output_name, progress_logs):
    workflow = WORKFLOW.read_text(encoding="utf-8")
    block = _job_block(workflow, "python-ci")
    progress = r" --progress=logs" if progress_logs else ""
    match = re.search(
        r"^        if: \$\{\{ (.+) \}\}\n"
        r"(?:        #.*\n)*"
        rf"        run: dagger check --engineering-ci --check={re.escape(check)}"
        rf"{progress}$",
        block,
        re.MULTILINE,
    )
    assert match is not None
    checkout, install = _step_conditions(block)[:2]
    other_outputs = dict.fromkeys(
        (
            "lint",
            "format_check",
            "pyright_contracts",
            "vulture",
            "deptry",
            "tach",
            "local_links",
        ),
        "false",
    )
    del other_outputs[output_name]
    scenarios = (
        (False, True, False, {output_name: "false"}, True),
        (False, True, True, {}, True),
        (False, True, True, {output_name: "true"}, True),
        (False, True, True, {output_name: "false"}, False),
        (False, True, True, {"force_full": "true", output_name: "false"}, True),
        (False, False, True, {output_name: "true"}, False),
        (True, True, True, {output_name: "true"}, False),
    )
    for cancelled, setup_ok, decision_ok, outputs, expected in scenarios:
        for condition in (checkout, install, match.group(1)):
            assert (
                _evaluate_condition(
                    condition,
                    cancelled=cancelled,
                    setup_ok=setup_ok,
                    decision_ok=decision_ok,
                    outputs={"force_full": "false", **other_outputs, **outputs},
                )
                is expected
            ), (check, condition, cancelled, setup_ok, decision_ok, outputs)


def test_version_metadata_runs_when_either_check_is_applicable():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    version_conditions = [
        condition
        for condition in _step_conditions(_job_block(workflow, "version-metadata"))
        if "outputs.version" in condition
    ]
    assert version_conditions
    assert len(set(version_conditions)) == 1
    condition = version_conditions[0]
    assert _evaluate_condition(
        condition,
        cancelled=False,
        setup_ok=True,
        decision_ok=True,
        outputs={"force_full": "false", "version": "false", "lock": "true"},
    )
    assert _evaluate_condition(
        condition,
        cancelled=False,
        setup_ok=True,
        decision_ok=True,
        outputs={"force_full": "false", "version": "true", "lock": "false"},
    )
    assert not _evaluate_condition(
        condition,
        cancelled=False,
        setup_ok=True,
        decision_ok=True,
        outputs={"force_full": "false", "version": "false", "lock": "false"},
    )
    assert _evaluate_condition(
        condition,
        cancelled=False,
        setup_ok=True,
        decision_ok=True,
        outputs={"version": "false", "lock": "false"},
    )


@pytest.mark.parametrize(
    ("path", "version", "lock"),
    [
        ("src/engineering_ci/release/version.py", True, False),
        ("packages/member/pyproject.toml", False, True),
        ("guides/common-tasks.md", False, False),
    ],
)
def test_plan_distinguishes_metadata_obligations_and_grouped_command(
    tmp_path, path, version, lock
):
    root = _repo(tmp_path / "repo")
    _commit(root, path)
    scope = _report(root)["layer_3_planned_scope"]
    obligations = {
        check["name"]: check["status"] == "applicable" for check in scope["checks"]
    }
    assert (obligations["version"], obligations["lock"]) == (version, lock)
    block = _job_block(WORKFLOW.read_text(encoding="utf-8"), "version-metadata")
    flags = re.findall(r"--check=([\w-]+)", block)
    assert flags == ["version", "lock"]
    assert [
        invocation
        for invocation in scope["invocations"]
        if invocation["job"] == "version-metadata"
    ] == [{"job": "version-metadata", "checks": flags, "planned": version or lock}]


def test_reusable_call_requires_explicit_full_intent():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "full_verification:" in workflow
    assert "default: true" in workflow
    assert "FULL_INPUT: ${{ inputs.full_verification }}" in workflow
    assert "COVERAGE_INPUT: ${{ inputs.coverage }}" in workflow
    assert "--config" not in workflow
    release = RELEASE.read_text(encoding="utf-8")
    core_tests = _job_block(release, "core-tests")
    assert "uses: ./.github/workflows/ci.yml" in core_tests
    assert "full_verification: true" in core_tests
    assert "needs: [candidate, core-tests, complete-ci, evidence]" in _job_block(
        release, "verified"
    )


def _dagger_source_excludes():
    tree = ast.parse(CONTRACT.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SOURCE_EXCLUDES"
            for target in node.targets
        ):
            values = set()
            for element in node.value.elts:
                if isinstance(element, ast.Constant) and isinstance(element.value, str):
                    values.add(element.value)
                elif isinstance(element, ast.Starred) and isinstance(
                    element.value, ast.Name
                ):
                    values.add(element.value.id)
            return values
    raise AssertionError("SOURCE_EXCLUDES not found")


def test_documentation_contract_stays_within_the_dagger_source_excludes():
    # The contract module is the single authority now; this guards an edit that
    # moves a documentation pattern without updating the source excludes.
    excludes = _dagger_source_excludes()
    assert "docs/**/*.md" in excludes
    assert "scripts/*.md" in excludes
    for prefix in ci_check_inputs.DOCUMENTATION_PREFIXES:
        assert prefix.rstrip("/") in excludes, prefix
    for path in ci_check_inputs.DOCUMENTATION_FILES:
        assert any(fnmatch.fnmatchcase(path, pattern) for pattern in excludes), path
    for prefix in ci_check_inputs.DOCUMENTATION_MARKDOWN_PREFIXES:
        assert any(
            pattern.startswith(prefix) and pattern.endswith("/**/*.md")
            for pattern in excludes
        ), prefix


def test_dagger_module_consumes_the_shared_source_contract():
    repository = DAGGER_REPOSITORY.read_text(encoding="utf-8")
    tooling = DAGGER_TOOLING.read_text(encoding="utf-8")
    assert "from engineering_ci.ci_check_inputs import" in repository
    assert "from engineering_ci.ci_check_inputs import SOURCE_NOISE" in tooling
    assert "LINK_SOURCE_EXCLUDES" in repository
    restored = {
        "guides",
        "design",
        "docs/**/*.md",
        "AGENTS.md",
        ".dagger/AGENTS.md",
        ".agent",
        "scripts/*.md",
    }
    assert restored.isdisjoint(ci_check_inputs.LINK_SOURCE_EXCLUDES)
    assert restored <= set(ci_check_inputs.SOURCE_EXCLUDES)
    assert "WORKSPACE_SCRATCH = [" not in repository
    assert "SOURCE_NOISE = [" not in tooling


def test_documentation_predicate_keeps_contract_inputs_applicable():
    for path in (
        "guides/common-tasks.md",
        "design/execution-graph/README.md",
        "docs/architecture/local-checks.md",
        "docs/verification/plan-result-sharing/README.md",
        ".agent/upstream-observations.md",
        "scripts/README.md",
        "AGENTS.md",
        ".dagger/AGENTS.md",
    ):
        assert ci_check_inputs.is_source_excluded_path(path), path
    for path in (
        "docs/architecture/release/manifest.schema.json",
        "docs/architecture/eci-review-result.schema.json",
        "docs/verification/review-experiment/validate.py",
        "README.md",
        "src/engineering_ci/selection.py",
        "scripts/check.sh",
        ".github/workflows/ci.yml",
        "guides\\probe.txt",
    ):
        assert not ci_check_inputs.is_source_excluded_path(path), path


def test_cli_writes_planned_scope_report_and_outputs(tmp_path, capsys):
    root = _repo(tmp_path / "repo")
    _commit(root, "guides/common-tasks.md")
    output = tmp_path / "report.json"
    github_output = tmp_path / "github-output.txt"
    summary = tmp_path / "summary.md"
    summary.write_text("existing\n", encoding="utf-8")
    code = ci_applicability.main(
        [
            "--root",
            str(root),
            "--event",
            "pull_request",
            "--base",
            "HEAD^",
            "--head",
            "HEAD",
            "--output",
            str(output),
            "--github-output",
            str(github_output),
            "--summary",
            str(summary),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kind"] == ci_applicability.KIND
    assert "layer_3_planned_scope" in report
    assert json.loads(output.read_text(encoding="utf-8")) == report
    lines = github_output.read_text(encoding="utf-8").splitlines()
    for name in (
        "lint",
        "format_check",
        "pyright_contracts",
        "vulture",
        "deptry",
        "tach",
        "tests",
        "version",
        "lock",
    ):
        assert f"{name}=false" in lines
    assert "local_links=true" in lines
    assert "candidate_status=applicable" in lines
    assert "applicability=recorded" in lines
    assert summary.read_text(encoding="utf-8").startswith("existing\n")
    assert "### CI applicability" in summary.read_text(encoding="utf-8")


def test_cli_requires_a_base_commit(tmp_path):
    root = _repo(tmp_path / "repo")
    code = ci_applicability.main(["--root", str(root), "--event", "pull_request"])
    assert code == 2


@pytest.mark.parametrize("resolvable", [False, True])
def test_cli_full_without_base_records_requested_head(tmp_path, resolvable):
    root = _repo(tmp_path / "repo")
    output = tmp_path / "report.json"
    commit = _git(root, "rev-parse", "HEAD").stdout.strip()
    target = commit if resolvable else "a" * 40
    code = ci_applicability.main(
        [
            "--root",
            str(root),
            "--event",
            "workflow_call",
            "--full",
            "--full-reason",
            "explicit_caller_full",
            "--head",
            target,
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    candidate = report["layer_2_candidate"]
    assert candidate["complete"] is None
    assert candidate["requested_base"] is None
    assert candidate["requested_head"] == target
    assert candidate["head_commit"] == (commit if resolvable else None)
    assert candidate["tree"] == (
        _git(root, "rev-parse", "HEAD^{tree}").stdout.strip() if resolvable else None
    )
    assert candidate["identity_status"] == (
        "target_resolved_without_comparison"
        if resolvable
        else "not_bound_to_change_set"
    )
    assert {check["status"] for check in report["layer_3_planned_scope"]["checks"]} == {
        "applicable"
    }


@pytest.mark.parametrize("new_ref", [False, True])
def test_cli_push_binds_before_and_after_even_if_full(tmp_path, new_ref):
    root = _repo(tmp_path / "repo")
    before = _git(root, "rev-parse", "HEAD").stdout.strip()
    _commit(root, "guides/first.md")
    _commit(root, "guides/second.md")
    after = _git(root, "rev-parse", "HEAD^").stdout.strip()
    before = "0" * 40 if new_ref else before
    output = tmp_path / "report.json"
    assert (
        ci_applicability.main(
            [
                "--root",
                str(root),
                "--event",
                "push",
                "--snapshot",
                "push",
                "--before",
                before,
                "--after",
                after,
                "--full",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    candidate = json.loads(output.read_text(encoding="utf-8"))["layer_2_candidate"]
    assert candidate["requested_base"] == before
    assert candidate["requested_head"] == candidate["head_commit"] == after
    assert (
        candidate["tree"] == _git(root, "rev-parse", f"{after}^{{tree}}").stdout.strip()
    )
    assert candidate["complete"] is (not new_ref)
    assert candidate["changed_paths"] == ([] if new_ref else ["guides/first.md"])


def test_cli_identifies_loaded_contract_and_historical_target_separately(tmp_path):
    root = _repo(tmp_path / "repo")
    relative = CONTRACT.relative_to(ROOT).as_posix()
    _commit(root, relative, "# historical contract\n")
    different = _git(root, "rev-parse", "HEAD").stdout.strip()
    _commit(root, relative, CONTRACT.read_text(encoding="utf-8"))
    same_contract = _git(root, "rev-parse", "HEAD").stdout.strip()
    _commit(root, "guides/revision.md")
    output = tmp_path / "report.json"
    for target, status, digest_matches in (
        (different, "loaded_contract_differs", False),
        (same_contract, "checkout_tree_differs", True),
        ("HEAD", "matches_checked_out_target", True),
    ):
        assert (
            ci_applicability.main(
                [
                    "--root",
                    str(root),
                    "--base",
                    "HEAD~3",
                    "--head",
                    target,
                    "--output",
                    str(output),
                ]
            )
            == 0
        )
        report = json.loads(output.read_text(encoding="utf-8"))
        contract = report["generator"]["contract"]
        binding = contract["target_binding"]
        assert binding["status"] == status
        assert (
            binding["target_source_sha256"] == contract["source_sha256"]
        ) is digest_matches
        assert (
            report["layer_2_candidate"]["head_commit"]
            == _git(root, "rev-parse", target).stdout.strip()
        )


@pytest.mark.parametrize(
    ("path", "invalid_input", "mode", "check_count"),
    [
        pytest.param("guides/common-tasks.md", None, "no_work", 1, id="doc-only"),
        pytest.param("src/pkg/core.py", None, "selected", 7, id="python"),
        pytest.param(
            "guides/common-tasks.md",
            "applicability",
            "no_work",
            1,
            id="app-path-missing",
        ),
        pytest.param("src/pkg/core.py", "plan", "selected", 7, id="plan-path-missing"),
        pytest.param(
            "src/pkg/core.py", "unreadable", "selected", 7, id="plan-unreadable"
        ),
    ],
)
def test_workflow_publishes_only_a_path_verified_decision(
    tmp_path, path, invalid_input, mode, check_count
):
    root = _repo(tmp_path / "repo")
    _commit(
        root,
        "ci-selection.toml",
        'schema_version = 1\nframework = "pytest"\nignored_prefixes = ["guides/"]\n'
        '[module_tests]\n"pkg.core" = ["tests.test_core"]\n',
    )
    _commit(
        root,
        "tach.toml",
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.core"\ndepends_on = []\n',
    )
    _commit(root, "tests/test_core.py", "def test_core():\n    assert True\n")
    _commit(root, path)
    workflow = WORKFLOW.read_text(encoding="utf-8")
    decision = _job_block(workflow, "change-applicability")
    guard = _run_workflow_guard(root, tmp_path, decision)
    assert guard["force_full"] == "false"
    assert (tmp_path / "applicability-changed-files.txt").read_bytes() == (
        path.encode() + b"\0"
    )

    bundle_dir = tmp_path / "ci-plan-bundle"
    app_file = tmp_path / "ci-applicability.json"
    plan_file = bundle_dir / "plan.json"
    candidate_out = tmp_path / "candidate-github-output.txt"
    candidate_summary = tmp_path / "candidate-applicability-summary.md"
    assert (
        dispatch.ci_applicability_main(
            [
                "--root",
                str(root),
                "--event",
                "pull_request",
                "--base",
                "HEAD^",
                "--head",
                "HEAD",
                "--output",
                str(app_file),
                "--plan-bundle-dir",
                str(bundle_dir),
                "--github-output",
                str(candidate_out),
                "--summary",
                str(candidate_summary),
            ]
        )
        == 0
    )
    manifest = json.loads(
        (bundle_dir / "plan-bundle-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["plan_mode"] == mode
    assert sum(manifest["checks"].values()) == check_count

    if invalid_input == "applicability":
        report = json.loads(app_file.read_text(encoding="utf-8"))
        report["layer_2_candidate"]["changed_paths"] = []
        app_file.write_text(json.dumps(report), encoding="utf-8")
    elif invalid_input == "plan":
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        plan["git"]["changed_paths"] = []
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
    elif invalid_input == "unreadable":
        plan_file.unlink()

    # Run the Workflow's actual guarding and publishing statements in Bash.
    _, producer, publish = _workflow_step_run(decision, "decide").partition(
        'uv run --locked --no-sync "${args[@]}"\n'
    )
    assert producer
    script = (
        'set -euo pipefail\ncandidate_out="$RUNNER_TEMP/candidate-github-output.txt"\n'
        'candidate_summary="$RUNNER_TEMP/candidate-applicability-summary.md"\n'
        + publish.replace("python3 - ", '"$TEST_PYTHON" - ', 1)
    )
    output = tmp_path / "github-output.txt"
    summary = tmp_path / "github-summary.md"
    completed = subprocess.run(
        [_workflow_bash(root), "-c", script],
        cwd=root,
        env={
            **os.environ,
            "RUNNER_TEMP": tmp_path.as_posix(),
            "GITHUB_OUTPUT": output.as_posix(),
            "GITHUB_STEP_SUMMARY": summary.as_posix(),
            "FORCE_FULL": guard["force_full"],
            "TEST_PYTHON": Path(sys.executable).as_posix(),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if invalid_input is None:
        assert completed.returncode == 0, completed.stderr
        assert output.read_bytes() == candidate_out.read_bytes()
        assert summary.read_bytes() == candidate_summary.read_bytes()
    else:
        assert completed.returncode == 1, completed.stderr
        reason = (
            "independent_diff_check_failed"
            if invalid_input == "unreadable"
            else "independent_git_diff_mismatch"
        )
        assert reason in completed.stderr


@pytest.mark.parametrize(
    ("scenario", "expected_rc", "expected_reason"),
    [
        pytest.param("force-full-valid", 0, None, id="force-full-valid"),
        pytest.param(
            "force-full-unavailable-plan",
            0,
            None,
            id="force-full-unavailable-plan",
        ),
        pytest.param(
            "force-full-ignored-no-work",
            1,
            "independent_force_full_mismatch",
            id="force-full-ignored-no-work",
        ),
        pytest.param(
            "force-full-dropped-check",
            1,
            "independent_force_full_mismatch",
            id="force-full-dropped-check",
        ),
        pytest.param(
            "force-full-tampered-output",
            1,
            "independent_force_full_mismatch",
            id="force-full-tampered-output",
        ),
        pytest.param(
            "non-full-phantom-app-path",
            1,
            "independent_git_diff_mismatch",
            id="non-full-phantom-app-path",
        ),
        pytest.param(
            "non-full-phantom-plan-path",
            1,
            "independent_git_diff_mismatch",
            id="non-full-phantom-plan-path",
        ),
        pytest.param(
            "non-full-spurious-truncated",
            1,
            "independent_git_diff_mismatch",
            id="non-full-spurious-truncated",
        ),
        pytest.param("empty-diff-valid", 0, None, id="empty-diff-valid"),
        pytest.param(
            "empty-diff-stale-baseline-plan",
            1,
            "independent_git_diff_mismatch",
            id="empty-diff-stale-baseline-plan",
        ),
    ],
)
def test_workflow_independent_verifier_enforces_force_full_and_exact_diff(
    tmp_path, scenario, expected_rc, expected_reason
):
    """R8.1 / R6.2: Workflow verifier rejects forced-full bypasses, phantom paths,
    and spurious truncation flags, while preserving legitimate full+unavailable Plan."""
    root = _repo(tmp_path / "repo")
    _commit(
        root,
        "ci-selection.toml",
        'schema_version = 1\nframework = "pytest"\nignored_prefixes = ["guides/"]\n'
        '[module_tests]\n"pkg.core" = ["tests.test_core"]\n',
    )
    _commit(
        root,
        "tach.toml",
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.core"\ndepends_on = []\n',
    )
    _commit(root, "tests/test_core.py", "def test_core():\n    assert True\n")
    is_force_full = scenario.startswith("force-full-")
    is_empty_diff = scenario.startswith("empty-diff-")
    changed = (
        "src/engineering_ci/check_contract.py" if is_force_full else "src/pkg/core.py"
    )
    _commit(root, changed)

    # Verify R6.2 sync: pyproject.toml, check_contract.py, tach.toml in SELF_VERIFICATION_FILES
    for required_guard_path in (
        "pyproject.toml",
        "src/engineering_ci/check_contract.py",
        "tach.toml",
    ):
        assert required_guard_path in ci_check_inputs.SELF_VERIFICATION_FILES

    workflow = WORKFLOW.read_text(encoding="utf-8")
    decision = _job_block(workflow, "change-applicability")
    guard_base = "HEAD" if is_empty_diff else "HEAD^"
    guard = _run_workflow_guard(root, tmp_path, decision, base=guard_base)
    assert guard["force_full"] == ("true" if is_force_full else "false")
    if is_empty_diff:
        assert (tmp_path / "applicability-changed-files.txt").read_bytes() == b""

    bundle_dir = tmp_path / "ci-plan-bundle"
    app_file = tmp_path / "ci-applicability.json"
    plan_file = bundle_dir / "plan.json"
    manifest_file = bundle_dir / "plan-bundle-manifest.json"
    candidate_out = tmp_path / "candidate-github-output.txt"
    candidate_summary = tmp_path / "candidate-applicability-summary.md"
    cli_base = "HEAD" if scenario == "empty-diff-valid" else "HEAD^"
    cli_args = [
        "--root",
        str(root),
        "--event",
        "pull_request",
        "--base",
        cli_base,
        "--head",
        "HEAD",
        "--output",
        str(app_file),
        "--plan-bundle-dir",
        str(bundle_dir),
        "--github-output",
        str(candidate_out),
        "--summary",
        str(candidate_summary),
    ]
    if is_force_full:
        cli_args.extend(["--full", "--full-reason", guard["full_reason"]])
    assert dispatch.ci_applicability_main(cli_args) == 0

    if scenario == "force-full-unavailable-plan":
        if plan_file.exists():
            plan_file.unlink()
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["plan_status"] = "unavailable"
        manifest["plan_sha256"] = None
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    elif scenario == "force-full-ignored-no-work":
        app = json.loads(app_file.read_text(encoding="utf-8"))
        app["layer_1_trigger"]["full_requested"] = False
        for item in app["layer_3_planned_scope"]["checks"]:
            item["status"] = "not_applicable"
        app_file.write_text(json.dumps(app), encoding="utf-8")
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["plan_mode"] = "no_work"
        manifest["checks"] = {k: False for k in manifest["checks"]}
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        out_lines = [
            "plan_mode=no_work"
            if line.startswith("plan_mode=")
            else line.replace("=true", "=false")
            for line in candidate_out.read_text(encoding="utf-8").splitlines()
        ]
        candidate_out.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    elif scenario == "force-full-dropped-check":
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["checks"]["tests"] = False
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    elif scenario == "force-full-tampered-output":
        candidate_out.write_text(
            candidate_out.read_text(encoding="utf-8").replace(
                "tests=true", "tests=false"
            ),
            encoding="utf-8",
        )
    elif scenario == "non-full-phantom-app-path":
        app = json.loads(app_file.read_text(encoding="utf-8"))
        app["layer_2_candidate"]["changed_paths"].append("src/pkg/phantom.py")
        app["layer_2_candidate"]["changed_path_count"] = 2
        app_file.write_text(json.dumps(app), encoding="utf-8")
    elif scenario == "non-full-phantom-plan-path":
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        plan["git"]["changed_paths"].append("src/pkg/phantom.py")
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
    elif scenario == "non-full-spurious-truncated":
        app = json.loads(app_file.read_text(encoding="utf-8"))
        app["layer_2_candidate"]["changed_paths_truncated"] = True
        app_file.write_text(json.dumps(app), encoding="utf-8")

    _, producer, publish = _workflow_step_run(decision, "decide").partition(
        'uv run --locked --no-sync "${args[@]}"\n'
    )
    assert producer
    script = (
        'set -euo pipefail\ncandidate_out="$RUNNER_TEMP/candidate-github-output.txt"\n'
        'candidate_summary="$RUNNER_TEMP/candidate-applicability-summary.md"\n'
        + publish.replace("python3 - ", '"$TEST_PYTHON" - ', 1)
    )
    output = tmp_path / "github-output.txt"
    summary = tmp_path / "github-summary.md"
    completed = subprocess.run(
        [_workflow_bash(root), "-c", script],
        cwd=root,
        env={
            **os.environ,
            "RUNNER_TEMP": tmp_path.as_posix(),
            "GITHUB_OUTPUT": output.as_posix(),
            "GITHUB_STEP_SUMMARY": summary.as_posix(),
            "FORCE_FULL": guard["force_full"],
            "TEST_PYTHON": Path(sys.executable).as_posix(),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == expected_rc, completed.stderr
    if expected_rc == 0:
        assert output.read_bytes() == candidate_out.read_bytes()
        assert summary.read_bytes() == candidate_summary.read_bytes()
    else:
        assert expected_reason is not None
        assert expected_reason in completed.stderr
        assert not output.exists()
        assert summary.read_text(encoding="utf-8").splitlines() == [
            f"Full CI fallback (`{expected_reason}`). The candidate plan was rejected."
        ]
