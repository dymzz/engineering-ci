"""Generic Git impact selection, plan identity and native unittest execution."""

import dataclasses
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _git_repo import git_stdout as run
from _git_repo import init_selection_app
from test_engineering_entry import _clean_entry_env, _entry, _fixture
from test_native_hooks import _create_test_venv

from engineering_ci import execution, plan_contract, pytest_tool, selection, weaver_tool

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/selection-app"
SELECTION_APP_CONSUMERS = {
    "tests.test_execution",
    "tests.test_expected_checks",
    "tests.test_hygiene",
    "tests.test_issue52_githubreceiver_e2e",
    "tests.test_plan_result",
    "tests.test_reconciliation",
    "tests.test_selection",
    "tests.test_terminal_expected",
}


@pytest.fixture
def repo(tmp_path):
    return init_selection_app(
        tmp_path,
        FIXTURE,
        email="selection@example.invalid",
        name="Selection Test",
    )


def config(repo):
    return selection.load_config(repo / "ci-selection.toml")


def changes(repo, base, *, head="HEAD", include_worktree=True, **kwargs):
    return selection.changeset(
        repo,
        base=base,
        head=head,
        include_worktree=include_worktree,
        **kwargs,
    )


def select(repo, base, *, full=False, include_worktree=True):
    return selection.select(
        changes(repo, base, include_worktree=include_worktree),
        config(repo),
        root=repo,
        full=full,
    )


@pytest.mark.parametrize(
    ("path", "expected", "escalation"),
    [
        (
            "src/engineering_ci/powershell_analysis.py",
            {
                "tests.test_script_analysis",
                "tests.test_unified_cli",
                "tests.test_manual_release",
                "tests.test_workflow_security_checks",
            },
            None,
        ),
        (
            "src/engineering_ci/local_actions_handoff.py",
            {"tests.test_local_actions_handoff", "tests.test_d_f02_interop"},
            None,
        ),
        (
            "tests/fixtures/selection-app/tach.toml",
            SELECTION_APP_CONSUMERS,
            None,
        ),
        (
            "tests/fixtures/selection-app/tests/test_pkg.py",
            SELECTION_APP_CONSUMERS | {"tests.fixtures.selection-app.tests.test_pkg"},
            None,
        ),
        (
            "tests/fixtures/weaver-cicd/.weaver.toml",
            {
                "tests.test_weaver",
                "tests.test_github_receiver",
                "tests.test_issue52_githubreceiver_e2e",
                "tests.test_selection",
                "tests.test_terminal_expected",
            },
            None,
        ),
        ("tests/test_selection.py", {"tests.test_selection"}, None),
        (
            "tests/test_dependency_security.py",
            {"tests.test_dependency_security", "tests.test_dependency_security_git"},
            None,
        ),
        (
            "tests/test_release_manifest.py",
            {
                "tests.test_release_verification",
                "tests.test_required_assessment_release",
                "tests.test_execution",
            },
            "Global configuration modified",
        ),
        ("tests/_git_repo.py", set(), "Unknown or unmapped path"),
        ("tests/test_reconciliation.py", set(), "Global configuration modified"),
        (
            "tests/test_security_policy.py",
            {
                "tests.test_workflow_security_checks",
                "tests.test_workflow_target_sources",
            },
            "Global configuration modified",
        ),
        (
            "tests/test_hooks.py",
            {
                "tests.test_native_hooks",
                "tests.test_engineering_entry",
                "tests.test_verify_report",
            },
            "Global configuration modified",
        ),
        ("src/engineering_ci/sources.py", set(), "lack registered test mappings"),
        ("src/engineering_ci/new_module.py", set(), "lack registered test mappings"),
        ("config/unclassified.toml", set(), "Unknown or unmapped path"),
        ("tach.toml", set(), "Global configuration modified"),
        ("tests/conftest.py", set(), "Global configuration modified"),
    ],
)
def test_repository_selection_adoption_uses_audited_edges(
    monkeypatch, path, expected, escalation
):
    monkeypatch.setattr(
        selection,
        "_impacted_test_paths",
        lambda root, changes, tests_dir, paths, *, pytest, src_root: (
            paths | {"tests/test_dependency_security_git.py"}
            if "tests/test_dependency_security.py" in paths
            else paths
        ),
    )
    changeset = selection.ChangeSet(
        root=ROOT,
        base_ref="base",
        head_ref="target",
        base_commit=None,
        head_commit=None,
        tree=None,
        paths=(path,),
        worktree_dirty=True,
        complete=True,
    )
    policy = config(ROOT)
    result = selection.select(changeset, policy, root=ROOT)

    if escalation is not None:
        assert result.status == "escalated"
        assert "tests.test_selection" in result.tests
        assert "tests.test_execution" in result.tests
        assert expected.issubset(result.tests)
        assert escalation in result.escalation_reason
    else:
        assert result.status == "targeted"
        assert not result.full_tests
        assert expected == set(result.tests)
        assert all(
            (ROOT / Path(*target.split("."))).with_suffix(".py").is_file()
            for target in result.tests
        )


@pytest.mark.parametrize(
    ("observed", "escalates"),
    [
        ({"tests/test_pkg.py", "tests/test_other.py"}, False),
        (
            {"tests/test_pkg.py", "tests/test_other.py", "tests/test_sub.py"},
            True,
        ),
        ({"tests/test_pkg.py", "tests/shared_setup.py"}, True),
        (None, True),
    ],
    ids=["covered", "new-consumer", "global-dependent", "unobserved"],
)
def test_exact_test_mapping_requires_coverage_of_current_dependents(
    repo, monkeypatch, observed, escalates
):
    path, base = repo
    (path / "tests/test_pkg.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    original = config(path)
    policy = dataclasses.replace(
        original,
        framework="pytest",
        verify_test_dependencies=True,
        escalation_files=original.escalation_files | {"tests/shared_setup.py"},
        non_code_rules=(
            *original.non_code_rules,
            selection.NonCodeRule(
                None, "tests/test_pkg.py", ("tests.test_other",), "Known consumer"
            ),
        ),
    )
    monkeypatch.setattr(
        selection, "_impacted_test_paths", lambda *args, **kwargs: observed
    )
    result = selection.select(changes(path, base), policy, root=path)
    assert result.status == ("escalated" if escalates else "targeted")
    if observed is None or "tests/shared_setup.py" in observed:
        assert result.tests == ("./tests",)
        assert result.full_tests
    elif escalates:
        assert "tests.test_sub" in result.tests
    else:
        assert set(result.tests) == {"tests.test_pkg", "tests.test_other"}


@pytest.mark.parametrize(
    ("registrar", "declaration", "changed", "needs_collection"),
    [
        ("conftest.py", "from test_provider import fixture", "conftest.py", True),
        (
            "tests/conftest.py",
            "pytest_plugins = ('test_provider',)",
            "tests/test_provider.py",
            True,
        ),
        (
            "tests/conftest.py",
            "pytest_plugins = 'test_provider'",
            "tests/test_independent.py",
            False,
        ),
        (
            "tests/test_registrar.py",
            "pytest_plugins = ['test_provider']",
            "tests/test_registrar.py",
            True,
        ),
        (
            "tests/conftest.py",
            "pytest_plugins = load_plugins()",
            "tests/test_independent.py",
            True,
        ),
        (
            "tests/conftest.py",
            "pytest_plugins = ['not_in_source']",
            "tests/test_provider.py",
            True,
        ),
        (
            "tests/conftest.py",
            "pytest_plugins = []\npytest_plugins.append('test_provider')",
            "tests/test_provider.py",
            True,
        ),
    ],
    ids=[
        "ancestor",
        "literal",
        "independent",
        "registrar",
        "computed",
        "unbound",
        "mutated",
    ],
)
def test_pytest_setup_scope(registrar, declaration, changed, needs_collection):
    files = {
        registrar: declaration.encode(),
        "tests/test_provider.py": b"",
        "tests/test_independent.py": b"",
    }
    assert selection._pytest_setup_is_impacted(files, {changed}) is needs_collection


@pytest.mark.parametrize(
    "registration",
    [
        "config",
        "hook",
        "environment",
        "object",
        "collect_file",
        "makemodule",
        "collection_wrapper",
    ],
)
def test_pytest_observes_registrations_before_execution(
    repo, monkeypatch, registration
):
    root, _ = repo
    (root / "tests" / "review_provider.py").write_text(
        "import pytest\n@pytest.fixture\ndef witness():\n    return 1\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_consumer.py").write_text(
        "from pathlib import Path\n"
        "def test_consumer(witness):\n"
        "    Path('ran').touch()\n"
        "    assert witness == 1\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_local_fixture.py").write_text(
        "from pathlib import Path\nimport pytest\n"
        "@pytest.fixture\ndef local_fx():\n    return 1\n"
        "def test_local(local_fx):\n    Path('ran').touch()\n    assert local_fx == 1\n",
        encoding="utf-8",
    )
    config = "\n[tool.pytest.ini_options]\npythonpath = ['tests']\n"
    if registration == "config":
        config += "addopts = '-p review_provider'\n"
    elif registration == "hook":
        (root / "tests" / "conftest.py").write_text(
            "def pytest_configure(config):\n"
            "    config.pluginmanager.import_plugin('review_provider')\n",
            encoding="utf-8",
        )
    elif registration == "object":
        (root / "tests" / "conftest.py").write_text(
            "from importlib import import_module\nclass Shared: pass\n"
            "def pytest_configure(config):\n"
            "    Shared.witness = staticmethod(import_module('review_provider').witness)\n"
            "    config.pluginmanager.register(Shared())\n",
            encoding="utf-8",
        )
    elif registration == "collect_file":
        (root / "tests" / "conftest.py").write_text(
            "def pytest_collect_file(file_path, parent):\n"
            "    if file_path.name == 'test_consumer.py':\n"
            "        parent.config.pluginmanager.import_plugin('review_provider')\n",
            encoding="utf-8",
        )
    elif registration == "makemodule":
        (root / "tests" / "conftest.py").write_text(
            "def pytest_pycollect_makemodule(module_path, parent):\n"
            "    if module_path.name == 'test_consumer.py':\n"
            "        parent.config.pluginmanager.import_plugin('review_provider')\n",
            encoding="utf-8",
        )
    elif registration == "collection_wrapper":
        (root / "tests" / "conftest.py").write_text(
            "import pytest\n"
            "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
            "def pytest_collection(session):\n"
            "    result = yield\n"
            "    session.config.pluginmanager.import_plugin('review_provider')\n"
            "    return result\n",
            encoding="utf-8",
        )
    else:
        monkeypatch.setenv("PYTEST_PLUGINS", "review_provider")
    with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write(config)
    captured = {}
    assert (
        selection.run_tests(
            ("./tests",),
            root=root,
            framework="pytest",
            capture=captured,
            observe_plugins=True,
        )
        == 0
    ), captured.get("stderr", captured)
    origins = captured["launch"]["record"]["startup_plugin_sources"]
    assert "tests/review_provider.py" in origins
    assert "tests/test_local_fixture.py" not in origins
    assert not (root / "ran").exists()


def test_select_commit_preview_from_other_checkout_preserves_precision(
    repo, monkeypatch, tmp_path
):
    root, _ = repo
    config = root / "ci-selection.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'framework = "unittest"',
            'framework = "pytest"\nverify_test_dependencies = true',
        )
        + "\n[commit]\nselect_tests = true\n",
        encoding="utf-8",
    )
    loop_marker = tmp_path / "runtestloop-entered"
    (root / "tests" / "conftest.py").write_text(
        "from pathlib import Path\n"
        "import pytest\n"
        "from _pytest.main import pytest_runtestloop as native_runtestloop\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_runtestloop(session):\n"
        f"    Path({str(loop_marker)!r}).touch()\n"
        "    return native_runtestloop(session)\n",
        encoding="utf-8",
    )
    run(root, "add", "-A")
    run(root, "commit", "-qm", "Enable pytest dependency verification")
    base = run(root, "rev-parse", "HEAD").strip()
    with (root / "tests" / "test_pkg.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# independent commit change\n")
    run(root, "add", "tests/test_pkg.py")
    run(root, "commit", "-qm", "Change independent test")
    target = run(root, "rev-parse", "HEAD").strip()
    run(root, "checkout", "-q", base)

    # Linux CI test containers do not pre-cache uvx/tach; mirror the adjacent test.
    native_run = subprocess.run

    def run_with_test_map(argv, *args, **kwargs):
        if argv[:2] == ["uvx", "--offline"]:
            return subprocess.CompletedProcess(argv, 0, b"{}", b"")
        return native_run(argv, *args, **kwargs)

    monkeypatch.setattr(selection.subprocess, "run", run_with_test_map)
    policy = selection.load_config(config)
    target_changes = selection.changeset(root, base=base, head=target, mode="commit")
    plan = selection.select(target_changes, policy, root=root)
    assert not loop_marker.exists()
    assert plan.status == "targeted"
    assert plan.tests == ("tests.test_pkg",)

    captured = {}
    assert (
        selection.run_tests(
            plan.tests,
            root=root,
            framework="pytest",
            expected_tree=target_changes.execution_tree,
            capture=captured,
        )
        == 4
    )
    assert captured["source_refusal"] == "checkout_tree_mismatch"


def test_pytest_collection_failure_and_early_exit_fall_back(repo, monkeypatch, capfd):
    root, _ = repo
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    config = root / "ci-selection.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'framework = "unittest"',
            'framework = "pytest"\nverify_test_dependencies = true',
        )
        + "\n[commit]\nselect_tests = true\n",
        encoding="utf-8",
    )
    pyproj = root / "pyproject.toml"
    pyproj.write_text(
        "[tool.pytest.ini_options]\npythonpath = ['tests', 'src']\n",
        encoding="utf-8",
    )
    tests = root / "tests"
    unit = tests / "unit"
    unit.mkdir()
    (tests / "conftest.py").write_text(
        "from importlib import import_module\n"
        "import pytest\n"
        "def pytest_collect_file(file_path, parent):\n"
        "    if file_path.name == 'test_review_consumer.py':\n"
        "        provider = import_module('test_review_provider')\n"
        "        if provider.VALUE != 1:\n"
        "            raise pytest.Collector.CollectError('fixture rejected')\n"
        "        parent.config.pluginmanager.import_plugin('test_review_provider')\n",
        encoding="utf-8",
    )
    provider = tests / "test_review_provider.py"
    provider_src = (
        "import pytest\nVALUE = 1\n"
        "@pytest.fixture\ndef shared_value():\n    return VALUE\n"
        "def test_provider():\n    assert True\n"
    )
    provider.write_text(provider_src, encoding="utf-8")
    (unit / "test_review_consumer.py").write_text(
        "def test_consumer(shared_value):\n    assert shared_value == 1\n",
        encoding="utf-8",
    )
    run(root, "add", "-A")
    run(root, "commit", "-qm", "Establish collection-phase fixture")
    base = run(root, "rev-parse", "HEAD").strip()

    native_run = subprocess.run

    def run_with_test_map(argv, *args, **kwargs):
        if argv[:2] == ["uvx", "--offline"]:
            return subprocess.CompletedProcess(argv, 0, b"{}", b"")
        return native_run(argv, *args, **kwargs)

    monkeypatch.setattr(selection.subprocess, "run", run_with_test_map)

    provider.write_text(
        provider_src.replace("VALUE = 1", "VALUE = 2"), encoding="utf-8"
    )
    for mode in ("worktree", "index", "commit"):
        if mode == "index":
            run(root, "add", "tests/test_review_provider.py")
        elif mode == "commit":
            run(root, "commit", "-qm", "Reject fixture during collection")
        mode_changes = selection.changeset(root, base=base, head="HEAD", mode=mode)
        plan = selection.select(mode_changes, selection.load_config(config), root=root)
        assert plan.status == "escalated"
        assert plan.tests == ("./tests",)
        assert (
            plan.escalation_reason
            == "Test dependency coverage unavailable for the candidate Source"
        )
        assert (
            selection.main(
                ["--root", str(root), "--base", base, "--mode", mode, "--run"]
            )
            == 2
        )
        assert "Interrupted: 1 error during collection" in capfd.readouterr().out

    # Both a wrapper's cleanup failure and an early successful exit leave
    # sources unset. Keep the latter in place for the Selection fallback check.
    for hook, expected_exit in (
        (
            (
                "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
                "def pytest_collection(session):\n"
                "    yield\n"
                "    pytest.exit('outer collection wrapper aborted', returncode=7)\n"
            ),
            7,
        ),
        (
            (
                "def pytest_collection_modifyitems(items):\n"
                "    pytest.exit('early stop', returncode=0)\n"
            ),
            0,
        ),
    ):
        (tests / "conftest.py").write_text("import pytest\n" + hook, encoding="utf-8")
        captured = {}
        assert (
            selection.run_tests(
                ("./tests",),
                root=root,
                framework="pytest",
                capture=captured,
                observe_plugins=True,
            )
            == expected_exit
        )
        assert captured["launch"]["record"]["startup_plugin_sources"] is None
    run(root, "add", "tests/conftest.py")
    run(root, "commit", "-qm", "Exit early during collection")
    early_base = run(root, "rev-parse", "HEAD").strip()
    provider.write_text(
        provider_src.replace("VALUE = 1", "VALUE = 3"), encoding="utf-8"
    )
    early_changes = selection.changeset(
        root, base=early_base, head="HEAD", mode="worktree"
    )
    early_plan = selection.select(
        early_changes, selection.load_config(config), root=root
    )
    assert early_plan.status == "escalated"
    assert early_plan.tests == ("./tests",)
    assert (
        early_plan.escalation_reason
        == "Test dependency coverage unavailable for the candidate Source"
    )


@pytest.mark.parametrize(
    ("directory", "consumer"),
    [
        pytest.param("tests", "witness_consumer_test.py", id="suffix"),
        pytest.param("tests/unit", "test_witness_consumer.py", id="nested-import"),
        pytest.param(
            "tests",
            "witness_consumer_TEST.py",
            marks=pytest.mark.skipif(
                os.name != "nt", reason="Windows pytest glob behavior"
            ),
            id="windows-case",
        ),
    ],
)
def test_select_run_covers_shared_test_consumers(
    repo, monkeypatch, directory, consumer, capfd
):
    path, _ = repo
    config_path = path / "ci-selection.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'framework = "unittest"',
            'framework = "pytest"\nverify_test_dependencies = true',
        ),
        encoding="utf-8",
    )
    tests = path / directory
    tests.mkdir(exist_ok=True)
    provider = tests / "test_witness_provider.py"
    provider.write_text(
        "value = 1\ndef test_provider():\n    assert value > 0\n", encoding="utf-8"
    )
    (tests / consumer).write_text(
        "from test_witness_provider import value\ndef test_consumer():\n    assert value == 1\n",
        encoding="utf-8",
    )
    run(path, "add", "-A")
    run(path, "commit", "-qm", "Commit the shared test relationship")
    base = run(path, "rev-parse", "HEAD").strip()
    provider.write_text(
        provider.read_text(encoding="utf-8").replace("value = 1", "value = 2"),
        encoding="utf-8",
    )

    # The native map sees the root test edge but omits the nested bare import.
    mapping = (
        {f"{directory}/{provider.name}": [f"{directory}/{consumer}"]}
        if directory == "tests"
        else {}
    )
    native_run = subprocess.run

    def run_with_test_map(argv, *args, **kwargs):
        if argv[:2] == ["uvx", "--offline"]:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(mapping).encode(), b""
            )
        return native_run(argv, *args, **kwargs)

    monkeypatch.setattr(selection.subprocess, "run", run_with_test_map)
    assert selection.main(["--root", str(path), "--base", base, "--run"]) == 1
    result = capfd.readouterr().out.replace("\\", "/")
    assert f"{directory}/{consumer}::test_consumer" in result
    assert "assert 2 == 1" in result


def test_plan_validator_accepts_all_actual_selector_scope_states(repo):
    path, base = repo
    original = changes(path, base)
    observed = set()
    for paths, complete, full in (
        (("src/pkg/sub.py",), True, False),
        (("README.md",), True, False),
        ((), True, False),
        (("pyproject.toml",), True, False),
        ((), False, False),
        (("README.md",), True, True),
    ):
        actual = selection.select(
            dataclasses.replace(original, paths=paths, complete=complete),
            config(path),
            root=path,
            full=full,
        )
        value = selection.plan(
            actual,
            config=config(path),
            config_path=path / "ci-selection.toml",
            root=path,
        )
        execution.validate_plan(value)
        observed.update(item["status"] for item in value["check_scope"])
    assert observed == {
        "selected",
        "unknown",
        "not_applicable",
        "targeted",
        "escalated",
        "no_tests",
        "no_changes",
    }


def test_dynamic_discovery_uses_configured_tests_directory(repo):
    path, _ = repo
    result = select(path, "HEAD")
    assert result.tests == ()
    assert result.status == "no_changes"
    assert result.escalated is False


def test_empty_change_set_is_not_a_pass(repo):
    path, base = repo
    result = select(path, base)
    assert result.status == "no_changes"
    assert result.tests == ()
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    assert plan["selection"]["status"] == "no_changes"
    assert plan["selection"]["tests"] == []


def test_tach_reverse_closure_selects_dependent_tests(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = select(path, base)
    assert result.status == "targeted" and result.escalated is False
    assert result.tests == ("tests.test_other", "tests.test_pkg", "tests.test_sub")
    assert "tests.test_pkg" in result.reasons
    assert any("pkg.sub" in item for item in result.reasons["tests.test_sub"])
    assert result.prerequisites == frozenset({"identity_commit", "wheel_smoke"})


def test_leaf_module_only_selects_its_own_tests(repo):
    path, base = repo
    (path / "src/pkg/other.py").write_text("# changed\n", encoding="utf-8")
    result = select(path, base)
    assert result.tests == ("tests.test_other",)
    assert result.prerequisites == frozenset({"wheel_smoke"})


def test_non_code_rules_are_configurable_and_ordered(repo):
    path, base = repo
    (path / "data").mkdir()
    (path / "data/input.json").write_text("{}\n", encoding="utf-8")
    result = select(path, base)
    assert result.tests == ("tests.test_pkg",)
    assert "data input" in result.reasons["tests.test_pkg"][0]


def test_ignored_paths_do_not_claim_test_coverage(repo):
    path, base = repo
    (path / "docs/guide.md").write_text("# changed\n", encoding="utf-8")
    result = select(path, base)
    assert result.status == "no_tests"
    assert result.tests == ()
    assert result.escalated is False


def test_config_and_workflow_escalation_is_conservative(repo):
    path, base = repo
    (path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\n', encoding="utf-8"
    )
    result = select(path, base)
    assert result.status == "escalated" and result.escalated is True
    assert "pyproject.toml" in result.escalation_reason
    assert result.tests == (
        "tests.test_other",
        "tests.test_pkg",
        "tests.test_sub",
    )


def test_unknown_path_escalates_instead_of_zero_tests(repo):
    path, base = repo
    (path / "unknown.bin").write_bytes(b"x")
    result = select(path, base)
    assert result.escalated is True
    assert "unknown.bin" in result.escalation_reason
    assert result.tests


@pytest.mark.parametrize("mapped", [False, True])
def test_deleted_test_file_escalates(repo, mapped):
    path, base = repo
    if mapped:
        with (path / "ci-selection.toml").open("a", encoding="utf-8") as stream:
            stream.write(
                '\n[[non_code_rules]]\nprefix = "tests/"\n'
                'tests = ["tests.test_other"]\nreason = "shared test fixture"\n'
            )
    (path / "tests/test_pkg.py").unlink()
    result = select(path, base)
    assert result.escalated is True
    assert "deleted" in result.escalation_reason.lower()


def test_unmapped_module_escalates(repo):
    path, _ = repo
    (path / "tach.toml").write_text(
        Path(path / "tach.toml").read_text(encoding="utf-8")
        + '\n[[modules]]\npath = "pkg.new"\ndepends_on = []\n',
        encoding="utf-8",
    )
    run(path, "add", "tach.toml")
    run(path, "commit", "-q", "-m", "declare module")
    base = run(path, "rev-parse", "HEAD").strip()
    (path / "src/pkg/new.py").write_text("VALUE = 1\n", encoding="utf-8")
    result = select(path, base)
    assert result.escalated is True
    assert "pkg.new" in result.escalation_reason


def test_force_full_selects_every_discovered_module(repo):
    path, base = repo
    result = select(path, base, full=True)
    assert result.status == "escalated"
    assert result.tests == (
        "tests.test_other",
        "tests.test_pkg",
        "tests.test_sub",
    )
    assert result.prerequisites == frozenset({"identity_commit", "wheel_smoke"})


def test_full_selection_explicitly_marks_tests_only(repo):
    path, base = repo
    result = select(path, base, full=True)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    assert plan["selection"]["full_tests"] is True
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert scope["unittest"]["status"] == "escalated"
    assert scope["docs"]["status"] == "not_applicable"
    assert scope["tach"]["status"] == "not_applicable"
    assert scope["vulture"]["status"] == "not_applicable"


def test_plan_records_git_config_and_tach_identity(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 3\n", encoding="utf-8")
    result = select(path, base)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    assert plan["schema_version"] == 2
    assert plan["kind"] == "engineering-ci-selection-plan"
    assert plan["git"]["base_commit"] is not None
    assert plan["git"]["head_commit"] == base
    assert plan["git"]["worktree_dirty"] is True
    assert "src/pkg/sub.py" in plan["git"]["changed_paths"]
    assert plan["generator"]["config_sha256"]
    assert plan["generator"]["tach_sha256"]
    assert plan["selection"]["tests"] == list(result.tests)
    assert plan["selection"]["prerequisites"] == ["identity_commit", "wheel_smoke"]
    assert plan["prerequisite_actions"] == {}


def test_plan_emits_content_binding_and_source_tree_id(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 4\n", encoding="utf-8")
    dirty = select(path, base)
    dirty_plan = selection.plan(
        dirty,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    assert dirty_plan["git"]["snapshot"] == "worktree"
    assert dirty_plan["git"]["execution_tree"] is None
    assert dirty_plan["git"]["content_binding"]["digest"]
    assert "src/pkg/sub.py" in dirty_plan["git"]["content_binding"]["paths"]

    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "committed")
    head = run(path, "rev-parse", "HEAD").strip()
    committed = changes(path, base, mode="commit", head=head)
    commit_plan = selection.plan(
        selection.select(committed, config(path), root=path),
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    assert commit_plan["git"]["execution_tree"]
    assert commit_plan["git"]["source_tree_id"]
    assert commit_plan["git"]["source_tree_id_version"] == 2
    assert commit_plan["git"]["source_tree_id"] == selection.tree_content_id(
        path, commit_plan["git"]["execution_tree"], version=2
    )


def test_directory_content_id_matches_tree_content_id(repo, tmp_path):
    path, _ = repo
    tree = run(path, "rev-parse", "HEAD^{tree}").strip()
    expected = selection.tree_content_id(path, tree)
    export = tmp_path / "tree"
    export.mkdir()
    env = {
        **os.environ,
        "GIT_DIR": str(path / ".git"),
        "GIT_INDEX_FILE": str(tmp_path / "index"),
        "GIT_WORK_TREE": str(export),
    }
    subprocess.run(["git", "read-tree", tree], cwd=path, env=env, check=True)
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "checkout-index", "-a", "-f"],
        cwd=export,
        env=env,
        check=True,
    )
    assert selection.directory_content_id(export) == expected


def test_directory_content_id_detects_tampering(repo, tmp_path):
    path, _ = repo
    tree = run(path, "rev-parse", "HEAD^{tree}").strip()
    expected = selection.tree_content_id(path, tree)
    export = tmp_path / "tree"
    export.mkdir()
    env = {
        **os.environ,
        "GIT_DIR": str(path / ".git"),
        "GIT_INDEX_FILE": str(tmp_path / "index"),
        "GIT_WORK_TREE": str(export),
    }
    subprocess.run(["git", "read-tree", tree], cwd=path, env=env, check=True)
    subprocess.run(
        ["git", "checkout-index", "-a", "-f"], cwd=export, env=env, check=True
    )
    (export / "src/pkg/sub.py").write_text("VALUE = tampered\n", encoding="utf-8")
    assert selection.directory_content_id(export) != expected


@pytest.mark.parametrize("bad_image", [False, True])
def test_selection_preserves_explicit_native_producer_inputs(tmp_path, bad_image):
    image = (
        "python:latest" if bad_image else "example.invalid/python@sha256:" + "a" * 64
    )
    path = tmp_path / "ci-selection.toml"
    path.write_text(
        "schema_version = 1\n[prerequisite_actions.build]\n"
        'type = "dagger_command"\nargv = ["python", "build.py"]\n'
        f'image = "{image}"\nplatform = "linux/amd64"\ncache = "source"\n',
        encoding="utf-8",
    )
    if bad_image:
        with pytest.raises(
            selection.SelectionError, match="dagger_command_parameters_invalid"
        ):
            selection.load_config(path)
    else:
        spec = selection.load_config(path).prerequisite_actions["build"]
        assert spec == {
            "type": "dagger_command",
            "argv": ["python", "build.py"],
            "image": image,
            "platform": "linux/amd64",
            "cache": "source",
        }


def test_plan_includes_typed_prerequisite_actions(repo):
    path, base = repo
    config_path = path / "ci-selection.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f"""
[prerequisite_actions.identity_commit]
type = "git_commit_present"
commit = "{base}"

[prerequisite_actions.wheel_smoke]
type = "command"
argv = ["python", "-c", "raise SystemExit(0)"]
""",
        encoding="utf-8",
    )
    (path / "src/pkg/sub.py").write_text("VALUE = 3\n", encoding="utf-8")
    result = select(path, base)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=config_path,
        root=path,
    )
    assert plan["prerequisite_actions"]["identity_commit"] == {
        "type": "git_commit_present",
        "commit": base,
    }
    assert plan["prerequisite_actions"]["wheel_smoke"]["type"] == "command"
    assert plan["prerequisite_actions"]["wheel_smoke"]["argv"][0] == "python"


@pytest.mark.parametrize("mode", ["targeted", "full", "escalated"])
def test_dependency_contract_records_actual_selection_without_inventing_actions(
    repo, mode
):
    path, base = repo
    changed = path / ("pyproject.toml" if mode == "escalated" else "src/pkg/other.py")
    changed.write_text(
        changed.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8"
    )
    selected = select(path, base, full=mode == "full")
    value = selection.plan(
        selected, config=config(path), config_path=path / "ci-selection.toml", root=path
    )
    execution.validate_plan(value)
    edges = value["dependency_contract"]["edges"]
    assert {edge["producer_ref"]["name"] for edge in edges} == set(
        value["selection"]["prerequisites"]
    )
    assert {edge["selection"]["selected_by"] for edge in edges} == {mode}
    assert all(
        edge["resolution"] == "unresolved"
        and edge["unresolved_reason"] == "action_parameters_missing"
        for edge in edges
    )


def test_changeset_includes_renames_and_untracked_paths(repo):
    path, base = repo
    run(path, "mv", "src/pkg/other.py", "src/pkg/renamed.py")
    (path / "untracked.txt").write_text("x\n", encoding="utf-8")
    changed = changes(path, base)
    assert any(item.endswith("renamed.py") for item in changed.paths)
    assert any(item.endswith("other.py") for item in changed.paths)
    assert "untracked.txt" in changed.paths
    assert changed.worktree_dirty is True


def test_paths_preserve_leading_spaces_from_git_reports(repo):
    path, base = repo
    run(path, "mv", "src/pkg/other.py", "src/pkg/ leading.py")
    changed = changes(path, base)
    assert "src/pkg/ leading.py" in changed.paths
    assert "src/pkg/other.py" in changed.paths


def test_paths_preserve_spaces_across_rename_and_deletion(repo):
    path, base = repo
    run(path, "mv", "docs/guide.md", "docs/space name.md")
    renamed = changes(path, base)
    assert "docs/space name.md" in renamed.paths
    assert "docs/guide.md" in renamed.paths
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "rename document with spaces")
    base = run(path, "rev-parse", "HEAD").strip()
    (path / "docs/space name.md").unlink()
    deleted = changes(path, base)
    assert "docs/space name.md" in deleted.paths
    result = selection.select(deleted, config(path), root=path)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert scope["docs"]["recheck_all"] is True
    assert "docs/space name.md" in scope["docs"]["inputs"]


def test_missing_base_escalates_instead_of_assuming_no_changes(repo):
    path, _ = repo
    result = selection.select(
        selection.changeset(path, base="does-not-exist"),
        config(path),
        root=path,
    )
    assert result.escalated is True
    assert result.tests


def test_unittest_runner_executes_selected_modules(repo):
    path, _ = repo
    result = selection.run_tests(("tests.test_pkg",), root=path)
    assert result == 0


def test_unittest_runner_propagates_failure(repo):
    path, _ = repo
    (path / "tests/test_pkg.py").write_text(
        "import unittest\n\n\nclass F(unittest.TestCase):\n"
        "    def test_fail(self):\n        self.fail('nope')\n",
        encoding="utf-8",
    )
    assert selection.run_tests(("tests.test_pkg",), root=path) != 0


def test_pytest_runner_accepts_multiple_targets_in_one_execution(repo):
    path, _ = repo
    capture = {}
    result = selection.run_tests(
        ("tests.test_pkg::PackageTests::test_ok", "tests/test_sub.py"),
        root=path,
        framework="pytest",
        capture=capture,
    )
    assert result == 0
    assert capture["argv"][-3:] == [
        "--",
        "tests/test_pkg.py::PackageTests::test_ok",
        "tests/test_sub.py",
    ]


def test_pytest_runner_uses_installed_console_script_not_candidate_module(repo):
    path, _ = repo
    marker = path / "real-pytest-ran"
    (path / "tests" / "test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_ok():\n"
        "    Path('real-pytest-ran').write_text('ok', encoding='utf-8')\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (path / "src" / "pytest.py").write_text(
        "raise SystemExit('candidate pytest module must not run')\n",
        encoding="utf-8",
    )
    capture = {}
    result = selection.run_tests(
        ("tests/test_pkg.py",),
        root=path,
        framework="pytest",
        capture=capture,
    )
    assert result == 0, capture
    assert marker.is_file()
    assert "-X" in capture["argv"] and "utf8" in capture["argv"]
    assert Path(capture["argv"][4]).name == "pytest_tool.py"
    assert Path(capture["tool"]) == Path(pytest.__file__).resolve()
    assert capture["tool_version"] == pytest.__version__


def test_pytest_runner_ignores_shadowing_pythonpath_for_tool_identity(repo, tmp_path):
    path, _ = repo
    marker = path / "real-pytest-ran"
    (path / "tests" / "test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_ok():\n"
        "    Path('real-pytest-ran').write_text('ok', encoding='utf-8')\n"
        "    assert True\n",
        encoding="utf-8",
    )
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "pytest.py").write_text(
        "raise SystemExit('external pytest module must not run')\n",
        encoding="utf-8",
    )
    relative = path / "relative-src"
    relative.mkdir()
    (relative / "pytest.py").write_text(
        "raise SystemExit('relative pytest module must not run')\n",
        encoding="utf-8",
    )
    env_pythonpath = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [str(shadow), "relative-src", str(path / "src")]
    )
    try:
        # Different process cwd than pytest cwd so relative PYTHONPATH would
        # otherwise resolve against the wrong tree for tool import.
        capture = {}
        result = selection.run_tests(
            ("tests/test_pkg.py",),
            root=path,
            framework="pytest",
            capture=capture,
        )
    finally:
        if env_pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = env_pythonpath
    assert result == 0, capture
    assert marker.is_file()


def _copy_distributions(site: Path, names: list[str]) -> None:
    for name in names:
        dist = importlib.metadata.distribution(name)
        for package_file in dist.files:
            if ".." in package_file.parts or package_file.suffix == ".pyc":
                continue
            destination = site / package_file
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dist.locate_file(package_file), destination)


@pytest.fixture
def installed_pytest(tmp_path):
    venv = tmp_path / "selected environment"
    site = _create_test_venv(venv)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    projects = ["pytest", "iniconfig", "packaging", "pluggy", "pygments"]
    if os.name == "nt":
        projects.append("colorama")
    _copy_distributions(site, projects)
    return python, site


def test_pytest_runner_refuses_preloaded_tool_in_sys_modules(repo, installed_pytest):
    root, _ = repo
    python, site = installed_pytest
    marker = root / "real-pytest-started"
    shadow = root / "outside-preloaded"
    shadow.mkdir()
    (shadow / "pytest.py").write_text(
        f"__version__ = {pytest.__version__!r}\ndef main(args): return 0\n",
        encoding="utf-8",
    )
    (site / "sitecustomize.py").write_text(
        f"import sys\nsys.path.insert(0, {str(shadow)!r})\nimport pytest\n",
        encoding="utf-8",
    )
    (root / "tests/test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_ok():\n"
        "    Path('real-pytest-started').touch()\n"
        "    assert True\n",
        encoding="utf-8",
    )
    capture = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=capture,
        )
        == 4
    ), capture
    assert "preloaded from outside" in capture["tool_refusal"]
    assert not marker.exists()


def test_pytest_runner_preserves_external_dependencies_with_scoped_tool_loading(
    tmp_path, monkeypatch
):
    root = tmp_path / "consumer repo"
    shutil.copytree(FIXTURE, root)
    run(root, "init", "-q", "-b", "main")
    run(root, "config", "user.email", "selection@example.invalid")
    run(root, "config", "user.name", "Selection Test")
    run(root, "add", "-A")
    run(root, "commit", "-q", "-m", "base")

    venv = tmp_path / "consumer venv"
    site = _create_test_venv(venv)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    base_projects = ["pytest", "iniconfig", "packaging", "pygments"]
    if os.name == "nt":
        base_projects.append("colorama")
    _copy_distributions(site, base_projects)

    external = tmp_path / "external deps"
    _copy_distributions(external, ["pluggy"])
    marker = root / "external-dep-ok"
    (root / "tests/test_pkg.py").write_text(
        "from pathlib import Path\n"
        "import pluggy\n\n"
        "def test_external_pluggy():\n"
        "    Path('external-dep-ok').write_text(pluggy.__file__, encoding='utf-8')\n"
        f"    assert Path(pluggy.__file__).resolve().is_relative_to(Path({str(external)!r}).resolve())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(external))

    # 1. External PYTHONPATH as the sole pluggy source (pluggy absent from venv).
    sole = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=sole,
        )
        == 0
    ), sole
    assert (
        Path(marker.read_text(encoding="utf-8"))
        .resolve()
        .is_relative_to(external.resolve())
    )
    marker.unlink()

    # 2. Same-version pluggy installed in venv too: external PYTHONPATH wins natively.
    _copy_distributions(site, ["pluggy"])
    precedence = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=precedence,
        )
        == 0
    ), precedence
    marker.unlink()

    # 3. Explicit consumer pytest/_pytest name shadows alongside legitimate external pluggy.
    (external / "pytest.py").write_text(
        "raise SystemExit('consumer shadow pytest must not run')\n",
        encoding="utf-8",
    )
    (external / "_pytest.py").write_text(
        "raise SystemExit('consumer shadow _pytest must not run')\n",
        encoding="utf-8",
    )
    shadowed = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=shadowed,
        )
        == 0
    ), shadowed
    marker.unlink()

    # 4. Native test failures still exit 1 cleanly when using external dependencies.
    (root / "tests/test_fail.py").write_text(
        "def test_failure():\n    assert False\n", encoding="utf-8"
    )
    failed = {}
    assert (
        selection.run_tests(
            ["tests/test_fail.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=failed,
        )
        == 1
    ), failed

    # 5. Startup-only .pth shadow is still refused even when legitimate external PYTHONPATH is set.
    pth_shadow = tmp_path / "startup pth shadow"
    pth_shadow.mkdir()
    (pth_shadow / "pytest.py").write_text(
        f"__version__ = {pytest.__version__!r}\ndef main(args): return 0\n",
        encoding="utf-8",
    )
    (site / "shadow.pth").write_text(
        f"import sys; sys.path.insert(0, {str(pth_shadow)!r})\n", encoding="utf-8"
    )
    refused = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=refused,
        )
        == 4
    ), refused
    assert "not owned by the selected pytest distribution" in refused["tool_refusal"]
    assert not marker.exists()


def _consumer_repo_with_venv(tmp_path, projects):
    root = tmp_path / "consumer repo"
    shutil.copytree(FIXTURE, root)
    run(root, "init", "-q", "-b", "main")
    run(root, "config", "user.email", "selection@example.invalid")
    run(root, "config", "user.name", "Selection Test")
    run(root, "add", "-A")
    run(root, "commit", "-q", "-m", "base")
    venv = tmp_path / "consumer venv"
    site = _create_test_venv(venv)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    if os.name == "nt":
        projects = [*projects, "colorama"]
    _copy_distributions(site, projects)
    return root, site, python


_ORIGIN_PROBE = (
    "from pathlib import Path\n"
    "import {module}\n\n"
    "def test_origin():\n"
    "    Path('origin.txt').write_text(str(Path({module}.__file__).resolve()), "
    "encoding='utf-8')\n"
)


def _origin(root: Path) -> Path:
    origin = root / "origin.txt"
    try:
        return Path(origin.read_text(encoding="utf-8"))
    finally:
        origin.unlink()


@pytest.mark.parametrize("mode", ["consumer", "source"])
def test_pytest_runner_restores_native_cwd_before_tool_load(
    tmp_path, monkeypatch, mode
):
    """Native ``python -m pytest`` puts the cwd first before pytest imports."""
    root, site, python = _consumer_repo_with_venv(
        tmp_path, ["pytest", "iniconfig", "packaging", "pygments"]
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    (root / "tests/test_pkg.py").write_text(
        _ORIGIN_PROBE.format(module="pluggy"), encoding="utf-8"
    )
    # A cwd shadow of the tool itself must not choose pytest.
    (root / "pytest.py").write_text(
        "raise SystemExit('cwd pytest shadow must not run')\n", encoding="utf-8"
    )
    extra = {}
    if mode == "source":
        (root / "uv.lock").write_text(
            f'version = 1\n\n[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n',
            encoding="utf-8",
        )
        extra = {"lock_path": root / "uv.lock", "source_checkout": root}

    def launch():
        capture = {}
        code = pytest_tool.run_pytest(
            ["-q", "tests/test_pkg.py"],
            python=python,
            root=root,
            candidate_source=root / "src",
            environment=dict(os.environ),
            capture=capture,
            **extra,
        )
        return code, capture

    # 1. The cwd is the only pluggy provider.
    _copy_distributions(root, ["pluggy"])
    code, capture = launch()
    assert code == 0, capture
    assert _origin(root).is_relative_to(root.resolve())
    assert Path(capture["tool"]).is_relative_to(site.resolve())

    # 2. A same-version installed pluggy does not displace the native cwd entry.
    _copy_distributions(site, ["pluggy"])
    code, capture = launch()
    assert code == 0, capture
    assert _origin(root).is_relative_to(root.resolve())


@pytest.mark.parametrize("mode", ["consumer", "source"])
def test_pytest_runner_keeps_explicit_safe_path_without_cwd(
    tmp_path, monkeypatch, mode
):
    root, site, python = _consumer_repo_with_venv(
        tmp_path, ["pytest", "iniconfig", "packaging", "pluggy", "pygments"]
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    (site / "probe_mod.py").write_text("SOURCE = 'installed'\n", encoding="utf-8")
    (root / "probe_mod.py").write_text("SOURCE = 'cwd'\n", encoding="utf-8")
    (root / "tests/test_pkg.py").write_text(
        _ORIGIN_PROBE.format(module="probe_mod"), encoding="utf-8"
    )
    monkeypatch.setenv("PYTEST_ADDOPTS", "--import-mode=importlib")
    extra = {}
    if mode == "source":
        (root / "uv.lock").write_text(
            f'version = 1\n\n[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n',
            encoding="utf-8",
        )
        extra = {"lock_path": root / "uv.lock", "source_checkout": root}

    def launch():
        capture = {}
        code = pytest_tool.run_pytest(
            ["-q", "tests/test_pkg.py"],
            python=python,
            root=root,
            candidate_source=root / "src",
            environment=dict(os.environ),
            capture=capture,
            **extra,
        )
        return code, capture

    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    code, capture = launch()
    assert code == 0, capture
    assert _origin(root) == (root / "probe_mod.py").resolve()

    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    code, capture = launch()
    assert code == 0, capture
    assert _origin(root) == (site / "probe_mod.py").resolve()


@pytest.mark.parametrize("mode", ["consumer", "source"])
def test_pytest_runner_preserves_empty_pythonpath_segments_under_safe_path(
    tmp_path, monkeypatch, mode
):
    """Non-empty PYTHONPATH empty segments resolve cwd/sub-cwd even under PYTHONSAFEPATH=1."""
    root, site, python = _consumer_repo_with_venv(
        tmp_path, ["pytest", "iniconfig", "packaging", "pygments"]
    )
    extra = tmp_path / "extra"
    extra.mkdir()
    sub = root / "subcwd"
    sub.mkdir()
    _copy_distributions(root, ["pluggy"])
    (root / "pytest.py").write_text(
        "raise SystemExit('cwd pytest shadow must not run')\n", encoding="utf-8"
    )
    (extra / "pytest.py").write_text(
        "raise SystemExit('extra pytest shadow must not run')\n", encoding="utf-8"
    )
    (root / "cwd_unique.py").write_text("VALUE = 'parent'\n", encoding="utf-8")
    (sub / "cwd_unique.py").write_text("VALUE = 'subcwd'\n", encoding="utf-8")
    (extra / "extra_only.py").write_text("VALUE = 'extra'\n", encoding="utf-8")
    (root / "tests/test_empty_segment.py").write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "import cwd_unique\n"
        "import extra_only\n"
        "import pluggy\n"
        "import pytest\n\n"
        "def test_empty_segment_semantics():\n"
        f"    assert Path(pluggy.__file__).resolve().is_relative_to(Path({str(root.resolve())!r}))\n"
        f"    assert Path(pytest.__file__).resolve().is_relative_to(Path({str(site.resolve())!r}))\n"
        "    assert cwd_unique.VALUE == 'parent'\n"
        "    assert extra_only.VALUE == 'extra'\n"
        "    assert '' in os.environ['PYTHONPATH'].split(os.pathsep)\n"
        "    child = subprocess.check_output(\n"
        "        [sys.executable, '-P', '-c',\n"
        "         'import cwd_unique, extra_only; print(cwd_unique.VALUE, extra_only.VALUE)'],\n"
        "        cwd='subcwd',\n"
        "        text=True,\n"
        "    )\n"
        "    assert child.strip() == 'subcwd extra'\n",
        encoding="utf-8",
    )
    (root / "tests/test_no_cwd.py").write_text(
        "import importlib.util\n"
        "import subprocess\n"
        "import sys\n\n"
        "def test_unset_or_empty_pythonpath_has_no_cwd():\n"
        "    assert importlib.util.find_spec('cwd_unique') is None\n"
        "    child = subprocess.check_output(\n"
        "        [sys.executable, '-P', '-c',\n"
        "         'import importlib.util; print(importlib.util.find_spec(\"cwd_unique\") is None)'],\n"
        "        cwd='subcwd',\n"
        "        text=True,\n"
        "    )\n"
        "    assert child.strip() == 'True'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--import-mode=importlib")
    extra_kwargs = {}
    if mode == "source":
        (root / "uv.lock").write_text(
            f'version = 1\n\n[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n',
            encoding="utf-8",
        )
        extra_kwargs = {"lock_path": root / "uv.lock", "source_checkout": root}

    def launch(target, pythonpath):
        env = dict(os.environ)
        if pythonpath is None:
            env.pop("PYTHONPATH", None)
        else:
            env["PYTHONPATH"] = pythonpath
        capture = {}
        code = pytest_tool.run_pytest(
            ["-q", target],
            python=python,
            root=root,
            candidate_source=root / "src",
            environment=env,
            capture=capture,
            **extra_kwargs,
        )
        return code, capture

    for pythonpath in (f"{extra}{os.pathsep}", f"{os.pathsep}{extra}"):
        code, capture = launch("tests/test_empty_segment.py", pythonpath)
        assert code == 0, (pythonpath, capture)
        assert Path(capture["tool"]).is_relative_to(site.resolve())

    # Contrast: unset and empty-string PYTHONPATH add no cwd under PYTHONSAFEPATH=1.
    _copy_distributions(site, ["pluggy"])
    for pythonpath in (None, ""):
        code, capture = launch("tests/test_no_cwd.py", pythonpath)
        assert code == 0, (pythonpath, capture)
        assert Path(capture["tool"]).is_relative_to(site.resolve())


def test_pytest_runner_refuses_same_version_startup_shadow(repo, installed_pytest):
    root, _ = repo
    python, site = installed_pytest
    marker = root / "real-pytest-started"
    (root / "tests/test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_fails():\n"
        "    Path('real-pytest-started').touch()\n"
        "    assert False\n",
        encoding="utf-8",
    )
    kwargs = {"root": root, "framework": "pytest", "python": python}
    targets = ["tests/test_pkg.py"]
    assert selection.run_tests(targets, **kwargs) == 1
    assert marker.is_file()
    marker.unlink()
    shadow = root / "outside-venv"
    shadow.mkdir()
    (shadow / "pytest.py").write_text(
        f"__version__ = {pytest.__version__!r}\ndef main(args): return 0\n",
        encoding="utf-8",
    )
    (site / "shadow.pth").write_text(
        f"import sys; sys.path.insert(0, {str(shadow)!r})\n", encoding="utf-8"
    )
    capture = {}
    assert selection.run_tests(targets, capture=capture, **kwargs) == 4, capture
    assert capture["tool_refusal"]
    assert not marker.exists()


def test_pytest_runner_external_input_precedes_same_named_installed_module(
    repo, installed_pytest, monkeypatch
):
    root, _ = repo
    python, site = installed_pytest
    external = root / "external support"
    external.mkdir()
    (external / "consumer_support.py").write_text("VALUE = '外部'\n", encoding="utf-8")
    (site / "consumer_support.py").write_text("VALUE = 'installed'\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", external.name)
    (root / "tests/test_pkg.py").write_text(
        "import subprocess\nimport sys\nimport consumer_support\n\n"
        "def test_external_precedence():\n"
        "    assert consumer_support.VALUE == '外部'\n"
        "    result = subprocess.check_output([sys.executable, '-X', 'utf8', '-c',\n"
        "        'import consumer_support; print(consumer_support.VALUE)'],\n"
        "        encoding='utf-8')\n"
        "    assert result.strip() == '外部'\n",
        encoding="utf-8",
    )
    capture = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=root,
            framework="pytest",
            python=python,
            capture=capture,
        )
        == 0
    ), capture


def test_pytest_runner_preserves_consumer_sitecustomize(repo, monkeypatch):
    root, _ = repo
    startup = root / "startup support"
    startup.mkdir()
    (root / "src" / "consumer_startup_value.py").write_text(
        "VALUE = 'native-startup'\n", encoding="utf-8"
    )
    (startup / "sitecustomize.py").write_text(
        "import os\n"
        "from consumer_startup_value import VALUE\n"
        "os.environ['CONSUMER_STARTUP_MARKER'] = VALUE\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CONSUMER_STARTUP_MARKER", raising=False)
    monkeypatch.setenv("PYTHONPATH", startup.name)
    (root / "tests" / "test_pkg.py").write_text(
        "import os\n\n"
        "def test_native_startup():\n"
        "    assert os.environ['CONSUMER_STARTUP_MARKER'] == 'native-startup'\n",
        encoding="utf-8",
    )
    capture = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"], root=root, framework="pytest", capture=capture
        )
        == 0
    ), capture


def test_pytest_runner_preserves_relative_pythonpath_for_explicit_child_cwd(
    repo, monkeypatch
):
    root, _ = repo
    for cwd, value in ((root, "parent"), (root / "child", "child")):
        fixtures = cwd / "fixtures"
        fixtures.mkdir(parents=True)
        (fixtures / "cwd_reference.py").write_text(
            f"VALUE = {value!r}\n", encoding="utf-8"
        )
    monkeypatch.setenv("PYTHONPATH", "fixtures")
    (root / "tests" / "test_pkg.py").write_text(
        "import os\nimport subprocess\nimport sys\n\nimport cwd_reference\n\n"
        "def test_native_relative_path():\n"
        "    assert cwd_reference.VALUE == 'parent'\n"
        "    child = subprocess.check_output([sys.executable, '-c',\n"
        "        'import cwd_reference; print(cwd_reference.VALUE)'],\n"
        "        cwd='child', text=True)\n"
        "    assert child.strip() == 'child'\n"
        "    assert os.environ['PYTHONPATH'].split(os.pathsep)[-1] == 'fixtures'\n",
        encoding="utf-8",
    )
    capture = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"], root=root, framework="pytest", capture=capture
        )
        == 0
    ), capture


def test_pytest_binds_relative_candidate_source_when_child_changes_directory(
    tmp_path, installed_pytest
):
    _, linked, env, _ = _fixture(tmp_path, _clean_entry_env())
    python, _ = installed_pytest
    env.pop("PYTHONPATH", None)
    env["ECI_PYTEST_SESSION_PYTHONPATH"] = "fixtures"
    fixtures = linked / "child/fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "cwd_reference.py").write_text("VALUE = 'child'\n", encoding="utf-8")
    wrong_package = linked / "child/src/engineering_ci"
    wrong_package.mkdir(parents=True)
    (wrong_package / "__init__.py").write_text(
        'MARKER = "wrong child"\n', encoding="utf-8"
    )
    (linked / "test_source.py").write_text(
        "import subprocess\nimport sys\nimport engineering_ci\n\n"
        "def test_source():\n"
        "    assert engineering_ci.MARKER == 'linked'\n"
        "    output = subprocess.check_output([sys.executable, '-P', '-c',\n"
        "        'import engineering_ci, cwd_reference; "
        "print(engineering_ci.MARKER, cwd_reference.VALUE)'], cwd='child', text=True)\n"
        "    assert output.strip() == 'linked child'\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            str(python),
            "-X",
            "utf8",
            "-P",
            str(ROOT / "src/engineering_ci/pytest_tool.py"),
            "src",
            "uv.lock",
            "",
            ".",
            "test_source.py",
            "-q",
        ],
        cwd=linked,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_direct_entry_filters_stale_paths_and_binds_child_to_linked_source(
    tmp_path, installed_pytest
):
    primary, linked, env, _ = _fixture(tmp_path, _clean_entry_env())
    python, site = installed_pytest
    editable = site / "primary_editable.pth"
    original_pth = f"{primary / 'src'}\n"
    editable.write_text(original_pth, encoding="utf-8")
    (site / "sitecustomize.py").write_text("SITE_MARKER = 'native'\n", encoding="utf-8")
    (linked / "src" / "eci_retired_helper.py").unlink()
    stale = primary / "old test helpers"
    first = tmp_path / "preferred external"
    second = tmp_path / "second external"
    for directory, value in ((stale, "stale"), (first, "first"), (second, "second")):
        directory.mkdir()
        (directory / "consumer_support.py").write_text(
            f"VALUE = {value!r}\n", encoding="utf-8"
        )
    env["PYTHONPATH"] = os.pathsep.join(map(str, (stale, first, second)))
    (linked / "test_source.py").write_text(
        "import importlib.util\nimport os\nimport subprocess\nimport sys\n"
        "from pathlib import Path\n\n"
        "import consumer_support\nimport engineering_ci\n\n"
        "def test_linked_source():\n"
        "    assert engineering_ci.MARKER == 'linked'\n"
        "    assert consumer_support.VALUE == 'first'\n"
        "    assert importlib.util.find_spec('eci_retired_helper') is None\n"
        "    paths = os.environ['PYTHONPATH'].split(os.pathsep)\n"
        "    assert [Path(path).name for path in paths] == "
        "['src', 'preferred external', 'second external']\n"
        "    actual = subprocess.check_output([sys.executable, '-c',\n"
        "        'import consumer_support, engineering_ci; "
        "import importlib.util, sitecustomize; "
        "print(engineering_ci.MARKER, consumer_support.VALUE, "
        'sitecustomize.SITE_MARKER, importlib.util.find_spec("eci_retired_helper"))\'], '
        "text=True)\n"
        "    assert actual.strip() == 'linked first native None'\n"
        "    missing = subprocess.run([sys.executable, '-c', 'import eci_retired_helper'], "
        "capture_output=True, text=True)\n"
        "    assert missing.returncode == 1, missing\n"
        "    assert 'ModuleNotFoundError' in missing.stderr\n"
        f"    primary = Path({str(primary)!r})\n"
        "    child_env = {**os.environ, 'PYTHONPATH': os.pathsep.join([\n"
        "        str(primary / 'src'), os.environ['PYTHONPATH']])}\n"
        "    explicit = subprocess.run([sys.executable, '-c',\n"
        "        'import eci_retired_helper, engineering_ci; print(engineering_ci.MARKER)'],\n"
        "        cwd=primary, env=child_env, capture_output=True, text=True)\n"
        "    assert explicit.returncode == 0, explicit.stderr\n"
        "    assert explicit.stdout.strip() == 'primary'\n",
        encoding="utf-8",
    )
    arguments = (
        "--environment",
        str(python.parent.parent),
        "pytest",
        "-q",
        "test_source.py",
    )
    refused = _entry(linked, env, *arguments)
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "selected environment adds another checkout at startup" in refused.stderr
    assert editable.read_text(encoding="utf-8") == original_pth
    editable.unlink()
    result = _entry(
        linked,
        env,
        *arguments,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not editable.exists()


def test_pytest_runner_keeps_independent_consumer_worktree_input(
    repo, tmp_path, monkeypatch
):
    primary, _ = repo
    linked = tmp_path / "consumer worktree"
    run(primary, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    reference = primary / "references"
    reference.mkdir()
    (reference / "comparison.py").write_text("VALUE = 'primary'\n", encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    (external / "comparison.py").write_text("VALUE = 'external'\n", encoding="utf-8")
    (external / "support.py").write_text("VALUE = 'external'\n", encoding="utf-8")
    (linked / "src" / "engineering_ci").mkdir()
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(map(str, (reference, external))))
    (linked / "tests" / "test_pkg.py").write_text(
        "import comparison\nimport support\n\n"
        "def test_consumer():\n"
        "    assert comparison.VALUE == 'primary'\n"
        "    assert support.VALUE == 'external'\n",
        encoding="utf-8",
    )
    capture = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"], root=linked, framework="pytest", capture=capture
        )
        == 0
    ), capture
    assert not (linked / "uv.lock").exists()


@pytest.mark.parametrize(
    ("lock", "diagnostic"),
    [
        (None, "cannot read required uv.lock"),
        ("version = 1\n", "required pytest version is missing"),
        ('[[package]]\nname = "pytest"\nversion = "0.0.0"\n', "version mismatch"),
        (f'[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n', None),
    ],
    ids=["missing-lock", "missing-package", "wrong-version", "locked-version"],
)
def test_pytest_runner_requires_applicable_lock(repo, lock, diagnostic):
    root, _ = repo
    (root / "src" / "engineering_ci").mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\n', encoding="utf-8"
    )
    if lock is not None:
        (root / "uv.lock").write_text(lock, encoding="utf-8")
    (root / "tests" / "test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_start():\n"
        "    Path('test-started').touch()\n",
        encoding="utf-8",
    )
    capture = {}
    exit_code = selection.run_tests(
        ["tests/test_pkg.py"], root=root, framework="pytest", capture=capture
    )
    if diagnostic is None:
        assert exit_code == 0, capture
        assert (root / "test-started").is_file()
        assert capture["tool_version"] == pytest.__version__
    else:
        assert exit_code == 4, capture
        assert diagnostic in capture["tool_refusal"]
        assert not (root / "test-started").exists()
        assert "tool_version" not in capture


@pytest.mark.parametrize("managed_eci", [False, True], ids=["consumer", "eci-locked"])
def test_pytest_runner_preserves_native_sys_argv(repo, managed_eci):
    """F02: Public pytest launcher must preserve native sys.argv without internal args."""
    root, _ = repo
    if managed_eci:
        (root / "src" / "engineering_ci").mkdir()
        (root / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\n', encoding="utf-8"
        )
        (root / "uv.lock").write_text(
            f'[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n',
            encoding="utf-8",
        )
    (root / "tests" / "conftest.py").write_text(
        "import json, sys\nfrom pathlib import Path\n\n"
        "Path('conftest-argv.json').write_text(json.dumps(sys.argv), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_pkg.py").write_text(
        "import json, sys\nfrom pathlib import Path\n\n"
        "def test_native_argv():\n"
        "    Path('test-argv.json').write_text(json.dumps(sys.argv), encoding='utf-8')\n"
        "    assert sys.argv[1:] == ['-q', '--', 'tests/test_pkg.py']\n",
        encoding="utf-8",
    )

    native = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--", "tests/test_pkg.py"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert native.returncode == 0, native.stdout + native.stderr
    native_test_argv = json.loads((root / "test-argv.json").read_text(encoding="utf-8"))
    (root / "conftest-argv.json").unlink()
    (root / "test-argv.json").unlink()

    capture = {}
    exit_code = selection.run_tests(
        ["tests/test_pkg.py"], root=root, framework="pytest", capture=capture
    )
    assert exit_code == 0, capture
    assert capture["tool_version"] == pytest.__version__
    launcher_conftest_argv = json.loads(
        (root / "conftest-argv.json").read_text(encoding="utf-8")
    )
    launcher_test_argv = json.loads(
        (root / "test-argv.json").read_text(encoding="utf-8")
    )
    assert launcher_conftest_argv[1:] == native_test_argv[1:]
    assert launcher_test_argv[1:] == native_test_argv[1:]
    assert Path(launcher_test_argv[0]).resolve() == Path(native_test_argv[0]).resolve()


def test_pytest_runner_refuses_missing_or_corrupt_manifest_on_managed_target(
    repo, tmp_path, capsys
):
    """F03 (Select/Execute): Missing or corrupt manifest never cancels ECI lock enforcement."""
    root, _ = repo
    (root / "src" / "engineering_ci").mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\n', encoding="utf-8"
    )
    run(root, "add", "pyproject.toml")
    run(root, "commit", "-qm", "managed checkout")
    base = run(root, "rev-parse", "HEAD").strip()
    (root / "uv.lock").write_text(
        '[[package]]\nname = "pytest"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    (root / "tests" / "test_pkg.py").write_text(
        "from pathlib import Path\n\n"
        "def test_start():\n"
        "    Path('test-started').touch()\n",
        encoding="utf-8",
    )

    def run_select():
        (root / "test-started").unlink(missing_ok=True)
        capture = {}
        rc = selection.run_tests(
            ["tests/test_pkg.py"], root=root, framework="pytest", capture=capture
        )
        return rc, capture

    # 1. Valid ECI manifest with wrong lock refuses before starting tests.
    rc, capture = run_select()
    assert rc == 4 and "version mismatch" in capture["tool_refusal"]
    assert not (root / "test-started").exists()

    # 2. Deleted manifest while ECI source & lock remain refuses instead of cancelling lock check.
    (root / "pyproject.toml").unlink()
    rc, capture = run_select()
    assert rc == 4 and "missing required pyproject.toml" in capture["tool_refusal"]
    assert not (root / "test-started").exists()

    # 3. Manifest missing [project].name on ECI target also refuses before pytest starts.
    (root / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n", encoding="utf-8"
    )
    rc, capture = run_select()
    assert rc == 4 and "missing [project].name" in capture["tool_refusal"]
    assert not (root / "test-started").exists()

    # 4. Corrupt TOML manifest refuses cleanly via tool_refusal before pytest starts.
    (root / "pyproject.toml").write_text("[project\nname = broken\n", encoding="utf-8")
    rc, capture = run_select()
    assert rc == 4 and "cannot read pyproject.toml" in capture["tool_refusal"]
    assert not (root / "test-started").exists()

    # 5. The committed identity remains bound when the candidate name changes.
    renamed = '[project]\nname = "selection-fixture"\n'
    (root / "pyproject.toml").write_text(renamed, encoding="utf-8")
    rc, capture = run_select()
    assert rc == 4 and "mismatched project.name" in capture["tool_refusal"]
    assert not (root / "test-started").exists()

    (root / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\nstrict_modules = false\n',
        encoding="utf-8",
    )
    capsys.readouterr()
    assert selection.main(["--root", str(root), "--base", base, "--full", "--run"]) == 4
    assert "mismatched project.name" in capsys.readouterr().err
    assert not (root / "test-started").exists()

    # A materialized view validates the view's manifest with the bound identity.
    materialized = tmp_path / "materialized source"
    (materialized / "tests").mkdir(parents=True)
    shutil.copyfile(
        root / "tests" / "test_pkg.py", materialized / "tests" / "test_pkg.py"
    )
    (materialized / "pyproject.toml").write_text(renamed, encoding="utf-8")
    staged = {}
    assert (
        selection.run_tests(
            ["tests/test_pkg.py"],
            root=materialized,
            framework="pytest",
            capture=staged,
            source_checkout=root,
        )
        == 4
    )
    assert "mismatched project.name" in staged["tool_refusal"]
    assert not (materialized / "test-started").exists()

    # Execute propagates either metadata error without starting tests.
    value = {
        "schema_version": 1,
        "kind": "engineering-ci-selection-plan",
        "generator": {"name": "engineering-ci", "version": "0.7.0"},
        "git": {"snapshot": "worktree", "base_commit": base, "head_commit": base},
        "selection": {
            "tests": ["tests/test_pkg.py"],
            "framework": "pytest",
            "src_root": "src",
            "tests_dir": "tests",
        },
        "check_scope": [],
    }
    for refusal in ("mismatched project.name", "missing required pyproject.toml"):
        report = execution.execute(value, root=root)
        assert report["status"] == "blocked", report
        assert report["exit_code"] == 5, report
        assert report["tests"]["status"] == "not_executed"
        assert refusal in report["tests"]["tool_refusal"]
        assert "exit_code" not in report["tests"]
        assert "observation" not in report["tests"]
        assert not (root / "test-started").exists()
        (root / "pyproject.toml").unlink(missing_ok=True)


def test_pytest_runner_preserves_external_pythonpath_and_native_roots(repo, tmp_path):
    path, _ = repo
    support = path / "support"
    support.mkdir()
    (support / "support_lib.py").write_text("VALUE = 7\n", encoding="utf-8")
    external = tmp_path / "consumer_lib"
    external.mkdir()
    (external / "consumer_lib.py").write_text("VALUE = 11\n", encoding="utf-8")
    (path / "pyproject.toml").write_text(
        (path / "pyproject.toml").read_text(encoding="utf-8")
        + "\n[tool.pytest.ini_options]\n"
        'pythonpath = ["src", "support"]\n',
        encoding="utf-8",
    )
    (path / "tests" / "test_pkg.py").write_text(
        "import consumer_lib\nimport support_lib\nimport subprocess\n"
        "import sys\n\n"
        "def test_ok():\n"
        "    assert support_lib.VALUE == 7\n"
        "    assert consumer_lib.VALUE == 11\n"
        "    child = subprocess.run(\n"
        "        [sys.executable, '-c', 'import pkg; print(pkg.__file__)'],\n"
        "        capture_output=True, text=True, check=False,\n"
        "    )\n"
        "    assert child.returncode == 0, child.stderr\n"
        "    assert 'pkg' in child.stdout\n",
        encoding="utf-8",
    )
    env_pythonpath = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = str(external)
    try:
        result = selection.run_tests(
            ("tests/test_pkg.py",),
            root=path,
            framework="pytest",
        )
    finally:
        if env_pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = env_pythonpath
    assert result == 0


def test_pytest_runner_accepts_source_path_with_spaces(tmp_path):
    root = tmp_path / "repo with spaces"
    shutil.copytree(FIXTURE, root)
    run(root, "init", "-q", "-b", "main")
    run(root, "config", "user.email", "selection@example.invalid")
    run(root, "config", "user.name", "Selection Test")
    (root / "tests" / "test_pkg.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    capture = {}
    result = selection.run_tests(
        ("tests/test_pkg.py",),
        root=root,
        framework="pytest",
        capture=capture,
    )
    assert result == 0, capture
    assert Path(capture["execution_source"]) == root.resolve()
    assert str(root / "src") in capture["argv"]


def test_pytest_runner_tool_refusal_for_missing_tool(repo, tmp_path):
    path, _ = repo
    venv = tmp_path / "empty environment"
    _create_test_venv(venv)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    capture = {}
    result = selection.run_tests(
        ("tests/test_pkg.py",),
        root=path,
        framework="pytest",
        python=python,
        capture=capture,
    )
    assert result == 4
    assert "pytest is not installed" in capture["tool_refusal"]
    assert "tool" not in capture


def test_pytest_runner_tool_refusal_for_unlaunchable_python(repo, tmp_path):
    path, _ = repo
    capture = {}
    result = selection.run_tests(
        ("tests/test_pkg.py",),
        root=path,
        framework="pytest",
        python=tmp_path / "missing-python",
        capture=capture,
    )
    assert result == 4
    assert "not launchable" in capture["tool_refusal"]
    assert "tool" not in capture


@pytest.mark.parametrize(
    ("record", "read_error", "reason"),
    [
        (None, None, "pytest_launch_record_missing"),
        ("{", None, "pytest_launch_record_invalid"),
        (None, "unreadable", "pytest_launch_record_unavailable"),
    ],
)
def test_pytest_launch_evidence_failure_preserves_outer_exit(
    record, read_error, reason
):
    observed = pytest_tool.observe_launch(record, 4, read_error=read_error)
    assert observed["outer_exit_code"] == 4
    assert observed["reason"] == reason
    assert pytest_tool.launch_test_result(observed) == {
        "status": "unknown",
        "reason": reason,
        "exit_code": None,
    }


def test_pytest_runner_propagates_failure_from_one_target(repo):
    path, _ = repo
    (path / "tests/test_sub.py").write_text(
        "import unittest\n\n\nclass F(unittest.TestCase):\n"
        "    def test_fail(self):\n        self.fail('nope')\n",
        encoding="utf-8",
    )
    result = selection.run_tests(
        ("tests/test_pkg.py", "tests.test_sub"),
        root=path,
        framework="pytest",
    )
    assert result == 1


@pytest.mark.parametrize("name", ["tests.test_pkg", "test_root"])
def test_pytest_runner_keeps_a_literal_target_when_module_fallback_is_needed(
    repo, name
):
    path, _ = repo
    literal = path / name
    literal.mkdir()
    (literal / "test_literal.py").write_text(
        "def test_literal_failure():\n    assert False\n", encoding="utf-8"
    )
    (path / "src" / "native_target_module.py").write_text(
        "def test_imported_module():\n    assert True\n", encoding="utf-8"
    )
    if name == "test_root":
        (path / "test_root.py").write_text(
            "def test_colliding_file(): pass\n", encoding="utf-8"
        )
    capture = {}
    assert (
        selection.run_tests(
            (name, "native_target_module::test_imported_module"),
            root=path,
            framework="pytest",
            capture=capture,
        )
        == 1
    )
    assert capture["argv"][-4:] == [
        "--pyargs",
        "--",
        f"./{name}",
        "native_target_module::test_imported_module",
    ]
    assert f"{name}/test_literal.py::test_literal_failure" in capture["stdout"].replace(
        "\\", "/"
    )
    assert "1 failed, 1 passed" in capture["stdout"]


@pytest.mark.parametrize("origin", ["module", "non_code"])
def test_configured_pytest_target_and_prerequisite_keep_file_identity(repo, origin):
    path, _ = repo
    literal = path / "tests.test_pkg"
    literal.mkdir()
    (literal / "test_wrong.py").write_text("def test_wrong(): pass\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-qm", "track a literal collision")
    base = run(path, "rev-parse", "HEAD").strip()
    alias = "tests.test_pkg::PackageTests::test_ok"
    if origin == "module":
        changed = path / "src/pkg/sub.py"
    else:
        changed = path / "data/input.txt"
        changed.parent.mkdir(exist_ok=True)
    changed.write_text("# changed\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-qm", "change a configured input")
    policy = dataclasses.replace(
        config(path),
        framework="pytest",
        strict_modules=False,
        module_tests={"pkg.sub": (alias,)},
        non_code_rules=(
            selection.NonCodeRule(None, "data/input.txt", (alias,), "fixture"),
        ),
        prerequisites={
            "alias": ("tests.test_pkg",),
            "file": ("tests/test_pkg.py",),
            "node": ("./tests/test_pkg.py::PackageTests",),
            "different_node": ("tests/test_pkg.py::PackageTests::other",),
            "literal": ("./tests.test_pkg",),
        },
    )
    chosen = selection.select(changes(path, base, mode="commit"), policy, root=path)
    assert chosen.tests == ("tests/test_pkg.py::PackageTests::test_ok",)
    assert chosen.base_prerequisites == {"alias", "file", "node"}


def test_bound_pytest_target_ignores_local_alias_but_refuses_ignored_explicit_path(
    repo,
):
    path, _ = repo
    (path / ".gitignore").write_text(
        "/tests.test_pkg/\n/tests/test_wrong.py\n/tests/_eci_pytest_scope.py\n",
        encoding="utf-8",
    )
    (path / "tests/test_pkg.py").write_text(
        "def test_bound_failure():\n    assert False, 'expected bound failure'\n",
        encoding="utf-8",
    )
    run(path, "add", "-A")
    run(path, "commit", "-qm", "bind the test Source")
    tree = run(path, "rev-parse", "HEAD^{tree}").strip()
    kwargs = {"root": path, "framework": "pytest", "expected_tree": tree}
    before = {}
    assert selection.run_tests(("tests.test_pkg",), capture=before, **kwargs) == 1

    literal = path / "tests.test_pkg"
    literal.mkdir()
    (literal / "test_wrong.py").write_text("def test_wrong(): pass\n", encoding="utf-8")
    (path / "tests/test_wrong.py").write_text(
        "def test_ignored_child(): assert False\n", encoding="utf-8"
    )
    (path / "tests/_eci_pytest_scope.py").touch()
    assert not run(path, "status", "--porcelain")
    after = {}
    assert selection.run_tests(("tests.test_pkg",), capture=after, **kwargs) == 1
    assert before["argv"][8:] == after["argv"][8:]
    assert after["argv"][-1] == "tests/test_pkg.py"
    assert "test_bound_failure" in after["stdout"]
    assert after["execution_source_kind"] == "materialized_git_tree"
    directory = {}
    assert (
        selection.run_tests(("./tests",), capture=directory, full_suite=True, **kwargs)
        == 1
    )
    assert "test_ignored_child" not in directory["stdout"]
    assert "--full-suite" not in directory["argv"]
    refused = {}
    assert selection.run_tests(("./tests.test_pkg",), capture=refused, **kwargs) == 4
    assert refused == {"source_refusal": "pytest_target_source_mismatch"}


def test_immutable_pytest_consumer_keeps_verified_generated_output(repo, tmp_path):
    path, _ = repo
    (path / ".gitignore").write_text("/tests/test_overlay.py\n", encoding="utf-8")
    (path / "tests/test_pkg.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "def test_generated():\n"
        "    file = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated.txt'\n"
        "    assert file.read_text() == 'producer output'\n",
        encoding="utf-8",
    )
    run(path, "add", "-A")
    run(path, "commit", "-qm", "bind the generated-output consumer")
    tree = run(path, "rev-parse", "HEAD^{tree}").strip()
    producer = tmp_path / "generated-producer"
    producer.mkdir()
    (producer / "generated.txt").write_text("producer output", encoding="utf-8")
    (producer / "tests.test_pkg").mkdir()
    (producer / "tests.test_pkg/test_alias.py").write_text(
        "def test_wrong_alias(): assert False\n", encoding="utf-8"
    )
    (producer / "tests").mkdir()
    (producer / "tests/test_overlay.py").write_text(
        "def test_generated_target(): pass\n", encoding="utf-8"
    )
    (path / "tests/test_overlay.py").write_text(
        "def test_wrong_ignored_source(): assert False\n", encoding="utf-8"
    )
    assert not run(path, "status", "--porcelain")
    capture = {}
    result = selection.run_tests(
        ("tests.test_pkg", "tests/test_overlay.py"),
        root=path,
        framework="pytest",
        expected_tree=tree,
        capture=capture,
        source_overlay=lambda source: execution._test_consumer_view(
            source,
            artifacts=[
                (producer, "generated.txt", "file"),
                (producer, "tests.test_pkg/test_alias.py", "file"),
                (producer, "tests/test_overlay.py", "file"),
            ],
        ),
    )
    assert result == 0
    assert capture["argv"][-2:] == ["tests/test_pkg.py", "tests/test_overlay.py"]
    assert "2 passed" in capture["stdout"]
    assert capture["execution_source_kind"] == "materialized_git_tree_with_generated"
    assert not (path / "generated.txt").exists()


@pytest.mark.parametrize("destination", [None, "explicit reports", "disabled"])
def test_bound_pytest_keeps_reports_after_source_cleanup(
    repo, monkeypatch, destination
):
    root, _ = repo
    candidate = root / "src/engineering_ci"
    candidate.mkdir()
    (candidate / "__init__.py").touch()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\n', encoding="utf-8"
    )
    (root / "uv.lock").write_text(
        f'[[package]]\nname = "pytest"\nversion = "{pytest.__version__}"\n'
        f'[[package]]\nname = "pytest-reportlog"\nversion = "{importlib.metadata.version("pytest-reportlog")}"\n',
        encoding="utf-8",
    )
    for file in ("conftest.py", "_eci_pytest_report.py", "_eci_pytest_scope.py"):
        shutil.copyfile(ROOT / "tests" / file, root / "tests" / file)
    (root / "tests/test_pkg.py").write_text(
        "def test_native_failure(): assert False\n", encoding="utf-8"
    )
    run(root, "add", "-A")
    run(root, "commit", "-qm", "bind the report producer")
    tree = run(root, "rev-parse", "HEAD^{tree}").strip()
    monkeypatch.delenv("ECI_PYTEST_REPORT_DIRECTORY", raising=False)
    monkeypatch.delenv("ECI_PYTEST_NO_AUTO_REPORT", raising=False)
    if destination == "disabled":
        monkeypatch.setenv("ECI_PYTEST_NO_AUTO_REPORT", "1")
    elif destination:
        monkeypatch.setenv("ECI_PYTEST_REPORT_DIRECTORY", destination)

    native = {}
    assert (
        selection.run_tests(
            ["tests.test_pkg"],
            root=root,
            expected_tree=tree,
            framework="pytest",
            capture=native,
        )
        == 1
    ), native
    assert not Path(native["execution_source"]).exists()
    if destination == "disabled":
        assert "pytest_report_directory" not in native
        assert not (root / ".artifacts/pytest").exists()
        return
    report_dir = Path(native["pytest_report_directory"])
    if destination:
        assert report_dir == root / destination
    else:
        assert report_dir.parent == root / ".artifacts/pytest"
    assert {file.name for file in report_dir.iterdir()} == {
        "metadata.json",
        "summary.json",
        "pytest-reportlog.jsonl",
        "junit.xml",
    }
    summary = json.loads((report_dir / "summary.json").read_bytes())
    assert summary["exitstatus"] == 1 and summary["report_sealed"]
    assert "test_native_failure" in (report_dir / "junit.xml").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("mode", ["worktree", "commit"])
def test_pytest_discovery_preserves_paths_that_cannot_use_dotted_names(repo, mode):
    path, _ = repo
    collision = path / "tests.test_pkg"
    collision.mkdir()
    (collision / "test_literal.py").write_text("# collision\n", encoding="utf-8")
    extended = path / "tests" / "fixture.v1" / "test_extra.py"
    extended.parent.mkdir()
    extended.write_text("# fixture\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-qm", "track both forms")
    base = run(path, "rev-parse", "HEAD").strip()
    extended.write_text("# changed fixture\n", encoding="utf-8")
    with (path / "tests/test_pkg.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# changed module\n")
    if mode == "commit":
        run(path, "add", "-A")
        run(path, "commit", "-qm", "modify discovered files")
    policy = dataclasses.replace(
        config(path),
        framework="pytest",
        prerequisites={"legacy": ("tests.test_pkg",)},
    )
    scope = changes(path, base, mode=mode)
    targeted = selection.select(scope, policy, root=path)
    assert set(targeted.tests) == {
        "tests/test_pkg.py",
        "tests/fixture.v1/test_extra.py",
    }
    assert targeted.base_prerequisites == {"legacy"}
    full = selection.select(scope, policy, root=path, full=True)
    assert set(targeted.tests) <= set(full.tests)
    assert "tests.test_pkg" not in full.tests


def test_select_rejects_tach_validation_without_json(capsys):
    with pytest.raises(SystemExit) as raised:
        selection.main(["--run", "--validate-tach"])
    assert raised.value.code == 2
    assert "--validate-tach requires --json" in capsys.readouterr().err


def test_pytest_runner_writes_junit_and_preserves_exit(repo, tmp_path):
    path, _ = repo
    output = tmp_path / "junit.xml"
    assert (
        selection.run_tests(
            ("tests/test_pkg.py", "tests/test_sub.py"),
            root=path,
            framework="pytest",
            junit_path=output,
        )
        == 0
    )
    assert "testsuite" in output.read_text(encoding="utf-8")
    (path / "tests/test_sub.py").write_text(
        "import unittest\n\n\nclass F(unittest.TestCase):\n"
        "    def test_fail(self):\n        self.fail('nope')\n",
        encoding="utf-8",
    )
    failing = tmp_path / "failing.xml"
    assert (
        selection.run_tests(
            ("tests/test_pkg.py", "tests/test_sub.py"),
            root=path,
            framework="pytest",
            junit_path=failing,
        )
        != 0
    )
    assert failing.is_file()


def test_check_scope_separates_documents_from_business_tests(repo):
    path, base = repo
    (path / "docs/guide.md").write_text("# changed\n", encoding="utf-8")
    result = select(path, base)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert scope["unittest"]["status"] == "no_tests"
    assert scope["docs"]["status"] == "selected"
    assert "docs/guide.md" in scope["docs"]["inputs"]
    assert scope["tach"]["status"] == "not_applicable"


def test_weaver_scope_is_explicit_and_changes_with_its_inputs(repo):
    path, base = repo
    (path / "telemetry").mkdir()
    (path / "telemetry/capture.json").write_text("{}")
    sel_text = (path / "ci-selection.toml").read_text(encoding="utf-8")
    (path / "ci-selection.toml").write_text(
        sel_text.replace(
            'checks = ["hygiene", "tach", "vulture"]',
            'checks = ["weaver_registry", "weaver_live"]',
        ),
        encoding="utf-8",
    )
    cfg = selection.load_config(path / "ci-selection.toml")
    changes = selection.changeset(path, base=base)
    chosen = selection.select(changes, cfg, root=path)
    value = selection.plan(
        chosen, config=cfg, config_path=path / "ci-selection.toml", root=path
    )
    scope = {item["name"]: item for item in value["check_scope"]}
    assert scope["weaver_registry"]["status"] == "selected"
    assert scope["weaver_live"]["inputs"] == ["telemetry/capture.json"]
    assert "weaver_terminal" not in scope


def test_weaver_terminal_requires_post_completion_plan(repo):
    path, base = repo
    (path / "telemetry").mkdir()
    (path / "telemetry/capture.json").write_text("{}")
    (path / "telemetry/expected.json").write_text("{}")
    sel_text = (path / "ci-selection.toml").read_text(encoding="utf-8")
    (path / "ci-selection.toml").write_text(
        sel_text.replace(
            'checks = ["hygiene", "tach", "vulture"]',
            'checks = ["weaver_registry", "weaver_live", "weaver_terminal"]',
        ),
        encoding="utf-8",
    )
    cfg = selection.load_config(path / "ci-selection.toml")
    capture_plan = selection.plan(
        selection.select(selection.changeset(path, base=base), cfg, root=path),
        config=cfg,
        config_path=path / "ci-selection.toml",
        root=path,
    )
    capture_scope = {item["name"]: item for item in capture_plan["check_scope"]}
    assert capture_scope["weaver_live"]["status"] == "selected"
    assert capture_scope["weaver_terminal"]["status"] == "not_applicable"
    assert capture_scope["weaver_terminal"]["reason"] == "requires post-completion plan"
    assert capture_scope["weaver_terminal"]["inputs"] == []


def test_post_completion_plan_binds_terminal_inputs(tmp_path):
    fixture = ROOT / "tests/fixtures/weaver-cicd"
    if not fixture.is_dir():
        pytest.skip("weaver-cicd fixture unavailable")
    root = tmp_path / "src"
    shutil.copytree(fixture, root)
    plan = selection.post_completion_plan(
        root=root,
        config_path=root / "ci-selection.toml",
        weaver_config="ci-weaver.toml",
        run_id="controlled-42/1",
        attempt=1,
        result="success",
    )
    assert plan["phase"] == selection.POST_COMPLETION_PHASE
    assert plan["check_scope"][0]["name"] == "weaver_terminal"
    assert plan["check_scope"][0]["status"] == "selected"
    binding = plan["post_completion"]
    assert binding["run_id"] == "controlled-42/1"
    assert binding["otlp"]["path"] == "capture.json"
    assert binding["expectations"]["path"] == "expected.json"
    assert binding["registry"]["sha256"]
    assert binding["advice_policies"]["files"]["cicd-error-type.rego"]
    assert binding["sha256"]
    # Plan closure and Dagger download share engineering_ci.weaver_tool.
    assert binding["weaver_tool"] == weaver_tool.RECORD
    gate = selection.validate_post_completion_binding(plan, root)
    assert gate["ok"] and gate["input_closure_verified"] == "verified"
    assert gate["plan_closure_digest"] == binding["sha256"]

    blocked = dict(plan)
    blocked["phase"] = None
    gate = selection.validate_post_completion_binding(blocked, root)
    assert not gate["ok"] and gate["reason"] == "post_completion_phase_required"

    missing = dict(plan)
    missing["post_completion"] = dict(plan["post_completion"])
    del missing["post_completion"]["otlp"]
    gate = selection.validate_post_completion_binding(missing, root)
    assert not gate["ok"] and gate["reason"] == "post_completion_binding_incomplete"

    drifted = dict(plan)
    drifted["post_completion"] = dict(plan["post_completion"])
    (root / "advice-policies/cicd-error-type.rego").write_text(
        (root / "advice-policies/cicd-error-type.rego").read_text() + "\n# drift\n"
    )
    gate = selection.validate_post_completion_binding(drifted, root)
    assert not gate["ok"]
    assert gate["reason"] == "post_completion_closure_digest_mismatch"


def test_directory_content_id_uses_platform_independent_path_order(tmp_path):
    import hashlib

    files = {"Z.txt": b"upper", "a-b.txt": b"dash", "a/child.txt": b"child"}
    for name, data in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    expected = hashlib.sha256()
    for name in sorted(files):
        expected.update(name.encode() + b"\0" + files[name] + b"\0")
    assert selection.directory_content_id(tmp_path) == expected.hexdigest()


def test_incomplete_weaver_scope_remains_unknown(repo):
    path, _ = repo
    sel_text = (path / "ci-selection.toml").read_text(encoding="utf-8")
    (path / "ci-selection.toml").write_text(
        sel_text.replace(
            'checks = ["hygiene", "tach", "vulture"]',
            'checks = ["weaver_terminal"]',
        ),
        encoding="utf-8",
    )
    cfg = selection.load_config(path / "ci-selection.toml")
    chosen = selection.select(
        selection.changeset(path, base="missing-base"), cfg, root=path
    )
    value = selection.plan(
        chosen, config=cfg, config_path=path / "ci-selection.toml", root=path
    )
    scope = {item["name"]: item for item in value["check_scope"]}
    assert scope["weaver_terminal"]["status"] == "unknown"


def test_check_scope_rechecks_all_documents_after_deletion(repo):
    path, base = repo
    (path / "docs/guide.md").unlink()
    result = select(path, base)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert scope["docs"]["status"] == "selected"
    assert scope["docs"]["recheck_all"] is True


def test_check_scope_marks_code_checks_for_code_changes(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 5\n", encoding="utf-8")
    result = select(path, base)
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert scope["unittest"]["status"] == "targeted"
    assert scope["tach"]["status"] == "selected"
    assert scope["vulture"]["status"] == "selected"
    assert scope["docs"]["status"] == "not_applicable"


def test_incomplete_git_scope_is_unknown_not_not_applicable(repo):
    path, _ = repo
    result = selection.select(
        selection.changeset(path, base="missing-base"),
        config(path),
        root=path,
    )
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in plan["check_scope"]}
    assert result.escalated is True
    for name in ("docs", "tach", "vulture", "source"):
        assert scope[name]["status"] == "unknown"
    assert plan["selection"]["tach_graph_validation"]["status"] == "not_executed"


def test_tach_validation_is_bound_to_config_and_tree(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 20\n", encoding="utf-8")
    result = select(path, base)
    tree = result.changeset.execution_tree or result.changeset.tree
    valid = {
        "status": "passed",
        "exit_code": 0,
        "tach_sha256": selection._digest(path / "tach.toml"),
        "source_tree": tree,
    }
    plan = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
        tach_validation=valid,
    )
    assert plan["selection"]["tach_graph_validation"]["status"] == "passed"
    stale = selection.plan(
        result,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
        tach_validation={**valid, "source_tree": "0" * 40},
    )
    assert stale["selection"]["tach_graph_validation"] == {
        "status": "untrusted",
        "reason": "source_tree_mismatch",
    }


def test_escalation_without_discovered_tests_refuses_success(repo):
    path, base = repo
    shutil.rmtree(path / "tests")
    (path / "unknown.bin").write_bytes(b"x")
    result = select(path, base)
    assert result.status == "escalated"
    assert result.tests == ()
    assert selection.run_tests((), root=path) != 0
    assert (
        selection.main(
            [
                "--root",
                str(path),
                "--base",
                base,
                "--run",
                "--config",
                str(path / "ci-selection.toml"),
            ]
        )
        != 0
    )


def test_index_snapshot_excludes_unstaged_worktree_changes(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 6\n", encoding="utf-8")
    run(path, "add", "src/pkg/sub.py")
    (path / "src/pkg/other.py").write_text("VALUE = 7\n", encoding="utf-8")
    index = changes(path, base, mode="index")
    assert "src/pkg/sub.py" in index.paths
    assert "src/pkg/other.py" not in index.paths
    assert index.snapshot == "index"
    worktree = changes(path, base, mode="worktree")
    assert {"src/pkg/sub.py", "src/pkg/other.py"} <= set(worktree.paths)


def test_changeset_index_file_reads_alternate_index(repo, tmp_path):
    path, base = repo
    (path / "docs/new.md").write_text("# new\n", encoding="utf-8")
    index = tmp_path / "index-b"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    subprocess.run(
        ["git", "read-tree", "HEAD"], cwd=path, env=env, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "add", "docs/new.md"],
        cwd=path,
        env=env,
        check=True,
        capture_output=True,
    )
    external_tree = subprocess.run(
        ["git", "write-tree"],
        cwd=path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    default_tree = run(path, "write-tree").strip()
    assert external_tree != default_tree
    changeset = selection.changeset(path, base=base, mode="index", index_file=index)
    assert changeset.index_tree == external_tree
    assert "docs/new.md" in changeset.paths


def test_changeset_index_file_refuses_worktree_mismatch(repo, tmp_path):
    path, base = repo
    (path / "docs/indexed.md").write_text("# indexed\n", encoding="utf-8")
    index = tmp_path / "index-b"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    subprocess.run(
        ["git", "read-tree", "HEAD"], cwd=path, env=env, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "add", "docs/indexed.md"],
        cwd=path,
        env=env,
        check=True,
        capture_output=True,
    )
    (path / "docs/indexed.md").write_text("# worktree\n", encoding="utf-8")
    changeset = selection.changeset(path, base=base, mode="index", index_file=index)
    assert changeset.source_refusal == "index_worktree_mismatch"
    assert changeset.complete is False
    with pytest.raises(selection.SelectionError, match="index_worktree_mismatch"):
        selection.select(changeset, config(path), root=path)


def test_changeset_index_write_tree_failure_is_explicit(repo, tmp_path):
    path, base = repo
    missing = tmp_path / "missing" / "index"
    changeset = selection.changeset(path, base=base, mode="index", index_file=missing)
    assert changeset.index_tree is None
    assert changeset.source_refusal == "index_tree_unavailable"


def test_index_source_refusal_rejects_git_query_failure(repo, monkeypatch):
    path, _ = repo
    tree = run(path, "write-tree").strip()
    real = selection._git

    def fake(root, *args, env=None):
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(args, 2, "", "git failure")
        return real(root, *args, env=env)

    monkeypatch.setattr(selection, "_git", fake)
    assert selection.index_source_refusal(path, tree) == "index_git_check_failed"


def test_select_run_refuses_index_worktree_mismatch(repo, tmp_path):
    path, base = repo
    (path / "docs/indexed.md").write_text("# indexed\n", encoding="utf-8")
    index = tmp_path / "index-b"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    subprocess.run(
        ["git", "read-tree", "HEAD"], cwd=path, env=env, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "add", "docs/indexed.md"],
        cwd=path,
        env=env,
        check=True,
        capture_output=True,
    )
    (path / "docs/indexed.md").write_text("# worktree\n", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        selection.main(
            [
                "--root",
                str(path),
                "--config",
                "ci-selection.toml",
                "--base",
                base,
                "--mode",
                "index",
                "--index-file",
                str(index),
                "--run",
            ]
        )
    assert raised.value.code == 4


def test_index_source_refusal_allows_eol_checkout_representation(repo):
    path, _ = repo
    run(path, "config", "core.autocrlf", "false")
    (path / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    (path / "input.txt").write_text("one\ntwo\n", encoding="utf-8")
    run(path, "add", ".gitattributes", "input.txt")
    run(path, "commit", "-q", "-m", "attributes")
    tree = run(path, "write-tree").strip()
    (path / "input.txt").write_bytes(b"one\r\ntwo\r\n")
    assert (
        subprocess.run(["git", "diff", "--quiet"], cwd=path, check=False).returncode
        == 0
    )
    assert selection.index_source_refusal(path, tree) is None


@pytest.mark.parametrize(
    ("flag", "expected_reason"),
    [
        pytest.param(
            "--skip-worktree",
            "index_skip_worktree_bytes_mismatch",
            id="skip-worktree",
        ),
        pytest.param(
            "--assume-unchanged",
            "index_assume_unchanged_bytes_mismatch",
            id="assume-unchanged",
        ),
    ],
)
def test_index_source_refusal_rejects_worktree_metadata_bytes(
    repo, flag, expected_reason
):
    path, _ = repo
    tree = run(path, "write-tree").strip()
    run(path, "update-index", flag, "src/pkg/sub.py")
    (path / "src/pkg/sub.py").write_text("VALUE = 99\n", encoding="utf-8")
    assert (
        subprocess.run(["git", "diff", "--quiet"], cwd=path, check=False).returncode
        == 0
    )
    assert selection.index_source_refusal(path, tree) == expected_reason


def test_push_snapshot_uses_before_after_commits(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 8\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "first")
    first = run(path, "rev-parse", "HEAD").strip()
    (path / "src/pkg/other.py").write_text("VALUE = 9\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "second")
    second = run(path, "rev-parse", "HEAD").strip()
    pushed = changes(path, base=base, mode="push", before=first, after=second)
    assert pushed.snapshot == "push"
    assert pushed.base_commit == first
    assert pushed.head_commit == second
    assert pushed.paths == ("src/pkg/other.py",)


def test_push_policy_disables_test_selection_only_for_push(repo):
    path, base = repo
    config_path = path / "ci-selection.toml"
    with config_path.open("ab") as stream:
        stream.write(b"\n[push]\nselect_tests = false\n")
    cfg = config(path)
    restored = selection.config_from_identity(
        selection.config_identity(config_path, cfg)
    )
    assert restored.push.select_tests is False
    (path / "src/pkg/sub.py").write_bytes(b"VALUE = 8\n")
    run(path, "add", "src/pkg/sub.py")
    run(path, "commit", "-qm", "Change mapped source")
    head = run(path, "rev-parse", "HEAD").strip()
    pushed = changes(path, base=base, mode="push", before=base, after=head)

    assert selection.select(pushed, restored, root=path).status == "no_tests"
    assert (
        "tests.test_sub"
        in selection.select(pushed, restored, root=path, full=True).tests
    )
    committed = selection.changeset(path, base=base, head=head, mode="commit")
    assert "tests.test_sub" in selection.select(committed, restored, root=path).tests


def test_commit_policy_disables_index_test_selection_only(repo):
    path, base = repo
    config_path = path / "ci-selection.toml"
    with config_path.open("ab") as stream:
        stream.write(b"\n[commit]\nselect_tests = false\n")
    (path / "src/pkg/sub.py").write_bytes(b"VALUE = 8\n")
    run(path, "add", "ci-selection.toml", "src/pkg/sub.py")
    cfg = config(path)
    restored = selection.config_from_identity(
        selection.config_identity(config_path, cfg)
    )
    assert restored.commit.select_tests is False
    indexed = selection.changeset(path, base=base, mode="index")
    assert indexed.snapshot == "index"
    assert indexed.source_refusal is None
    selected = selection.select(indexed, restored, root=path)
    assert selected.status == "no_tests"
    assert selected.tests == ()
    assert (
        "tests.test_sub"
        in selection.select(indexed, restored, root=path, full=True).tests
    )
    run(path, "commit", "-qm", "Change mapped source")
    head = run(path, "rev-parse", "HEAD").strip()
    committed = selection.changeset(path, base=base, head=head, mode="commit")
    assert "tests.test_sub" in selection.select(committed, restored, root=path).tests
    pushed = changes(path, base=base, mode="push", before=base, after=head)
    assert "tests.test_sub" in selection.select(pushed, restored, root=path).tests


def test_commit_policy_normalize_omits_default_and_binds_false(repo):
    path, _base = repo
    config_path = path / "ci-selection.toml"
    base_text = config_path.read_text(encoding="utf-8")

    undeclared = config(path)
    undeclared_norm = selection._normalize_config(undeclared)
    assert "commit" not in undeclared_norm
    undeclared_identity = selection.config_identity(config_path, undeclared)
    assert (
        selection.verify_config_identity_matches_file(
            undeclared_identity, root=path
        ).commit.select_tests
        is True
    )

    config_path.write_text(
        base_text + "\n[commit]\nselect_tests = true\n", encoding="utf-8"
    )
    explicit_true = config(path)
    true_norm = selection._normalize_config(explicit_true)
    assert "commit" not in true_norm
    assert true_norm == undeclared_norm
    true_identity = selection.config_identity(config_path, explicit_true)
    assert (
        selection.verify_config_identity_matches_file(
            true_identity, root=path
        ).commit.select_tests
        is True
    )

    config_path.write_text(
        base_text + "\n[commit]\nselect_tests = false\n", encoding="utf-8"
    )
    disabled = config(path)
    disabled_norm = selection._normalize_config(disabled)
    assert disabled_norm["commit"] == {"select_tests": False}
    disabled_identity = selection.config_identity(config_path, disabled)
    restored_false = selection.verify_config_identity_matches_file(
        disabled_identity, root=path
    )
    assert restored_false.commit.select_tests is False
    assert disabled_identity["normalized"] != undeclared_identity["normalized"]
    assert (
        disabled_identity["effective_config_ref"]
        != undeclared_identity["effective_config_ref"]
    )


def test_pr_merge_snapshot_records_merge_tree(repo):
    path, base = repo
    run(path, "checkout", "-q", "-b", "feature")
    (path / "src/pkg/sub.py").write_text("VALUE = 10\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "feature")
    feature = run(path, "rev-parse", "HEAD").strip()
    merged = changes(path, base=base, head=feature, mode="pr")
    if not merged.complete:
        pytest.skip("git merge-tree is unavailable")
    assert merged.snapshot == "pr_merge"
    assert merged.merge_tree
    assert "src/pkg/sub.py" in merged.paths


def test_execution_refuses_a_different_tree(repo):
    path, _ = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 11\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "target")
    target = run(path, "rev-parse", "HEAD").strip()
    tree = run(path, "rev-parse", f"{target}^{{tree}}").strip()
    (path / "src/pkg/sub.py").write_text("VALUE = 12\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "newer")
    assert selection.run_tests(("tests.test_pkg",), root=path, expected_tree=tree) == 4


def test_multi_ref_union_refuses_single_execution(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 21\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "first")
    first = run(path, "rev-parse", "HEAD").strip()
    (path / "src/pkg/other.py").write_text("VALUE = 22\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "second")
    second = run(path, "rev-parse", "HEAD").strip()
    multi = selection.changeset_multi(path, [(base, first), (first, second)])
    assert multi.snapshot == "multi"
    assert multi.execution_tree is None
    assert multi.paths == ("src/pkg/other.py", "src/pkg/sub.py")
    assert len(multi.references) == 2
    plan = {
        "schema_version": 1,
        "kind": selection.PLAN_KIND,
        "generator": {},
        "git": {"snapshot": "multi"},
        "selection": {"tests": ["tests.test_pkg"], "framework": "unittest"},
    }
    report = execution.execute(plan, root=path)
    assert report["status"] == "not_executed"
    assert report["reason"] == "multi_ref_requires_per_ref_execution"


def test_overlapping_rules_prioritize_exact_and_do_not_shadow(repo):
    path, base = repo
    config_path = path / "ci-selection.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[[non_code_rules]]\nexact = "data/input.json"\n'
        'tests = ["tests.test_sub"]\nreason = "exact data input"\n',
        encoding="utf-8",
    )
    run(path, "add", "ci-selection.toml")
    run(path, "commit", "-q", "-m", "exact rule")
    base = run(path, "rev-parse", "HEAD").strip()
    (path / "data").mkdir()
    (path / "data/input.json").write_text("{}\n", encoding="utf-8")
    result = select(path, base)
    assert result.tests == ("tests.test_sub",)


@pytest.mark.parametrize(
    ("framework", "stem"),
    [
        ("unittest", "test_nested"),
        ("pytest", "nested_test"),
        pytest.param(
            "pytest",
            "TEST_nested",
            marks=pytest.mark.skipif(
                os.name != "nt", reason="Windows pytest glob behavior"
            ),
        ),
    ],
)
def test_nested_test_discovery_and_direct_mapping(repo, framework, stem):
    path, base = repo
    policy = dataclasses.replace(config(path), framework=framework)
    nested = path / "tests/unit"
    nested.mkdir(parents=True)
    (nested / f"{stem}.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n"
        "    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    run(path, "add", "tests")
    run(path, "commit", "-qm", "Add nested test")
    target = f"tests.unit.{stem}"
    for mode in ("worktree", "commit"):
        candidate = changes(path, base, mode=mode)
        assert target in selection.select(candidate, policy, root=path, full=True).tests
        assert selection.select(candidate, policy, root=path).tests == (target,)


def test_pr_merge_uses_base_tip_not_merge_base(repo):
    path, _ = repo
    run(path, "checkout", "-q", "-b", "feature")
    (path / "src/pkg/sub.py").write_text("VALUE = 30\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "feature")
    feature = run(path, "rev-parse", "HEAD").strip()
    run(path, "checkout", "-q", "main")
    (path / "src/pkg/other.py").write_text("VALUE = 31\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "main moves")
    base_tip = run(path, "rev-parse", "HEAD").strip()
    merged = changes(path, base=base_tip, head=feature, mode="pr")
    if not merged.complete:
        pytest.skip("git merge-tree is unavailable")
    assert merged.base_tip == base_tip
    assert merged.base_commit != base_tip
    assert merged.merge_tree != run(path, "rev-parse", f"{feature}^{{tree}}").strip()
    assert merged.paths == ("src/pkg/sub.py",)


def test_cli_prints_plan_and_rejects_run_with_json(repo, capsys):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 4\n", encoding="utf-8")
    assert (
        selection.main(
            [
                "--root",
                str(path),
                "--base",
                base,
                "--json",
                "--config",
                str(path / "ci-selection.toml"),
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "engineering-ci-selection-plan"
    assert "tests.test_sub" in payload["selection"]["tests"]

    with pytest.raises(SystemExit) as error:
        selection.main(
            [
                "--root",
                str(path),
                "--base",
                base,
                "--json",
                "--run",
            ]
        )
    assert error.value.code == 2


def test_cli_run_without_tests_is_not_success(repo):
    path, base = repo
    assert (
        selection.main(
            [
                "--root",
                str(path),
                "--base",
                base,
                "--run",
                "--config",
                str(path / "ci-selection.toml"),
            ]
        )
        == 3
    )


def test_dependency_edges_config_activates_prerequisites_and_emits_v2_graph(repo):
    path, base = repo
    selection_toml = path / "ci-selection.toml"
    selection_toml.write_text(
        selection_toml.read_text(encoding="utf-8")
        + "\n[prerequisite_actions.gen_docs]\n"
        + 'type = "command"\n'
        + 'argv = ["python", "-c", "pass"]\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "check", name = "docs" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "execution_report", name = "artifacts" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "check", name = "tach" }\n'
        + 'consumer_ref = { kind = "tests" }\n'
        + 'dependency_kind = "pre_execution_pass"\n',
        encoding="utf-8",
    )
    run(path, "add", "ci-selection.toml")
    run(path, "commit", "-q", "-m", "configure dependency edges")
    base = run(path, "rev-parse", "HEAD").strip()

    # Document-only change activates gen_docs -> docs + execution_report/artifacts, not tach -> tests.
    (path / "docs/guide.md").write_text("# Updated\n", encoding="utf-8")
    doc_sel = select(path, base)
    assert doc_sel.prerequisites == frozenset({"gen_docs"})
    doc_plan = selection.plan(
        doc_sel, config=config(path), config_path=selection_toml, root=path
    )
    execution.validate_plan(doc_plan)
    doc_contract = doc_plan["dependency_contract"]
    assert doc_contract["schema_version"] == 2
    assert {
        (e["producer_ref"]["name"], e["consumer_ref"]["kind"])
        for e in doc_contract["edges"]
    } == {("gen_docs", "check"), ("gen_docs", "execution_report")}

    # Code change activates tach -> tests + [prerequisites] policy_only edges, without gen_docs.
    run(path, "checkout", "--", "docs/guide.md")
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    code_sel = select(path, base)
    assert "gen_docs" not in code_sel.prerequisites
    assert "identity_commit" in code_sel.prerequisites
    code_plan = selection.plan(
        code_sel, config=config(path), config_path=selection_toml, root=path
    )
    execution.validate_plan(code_plan)
    code_contract = code_plan["dependency_contract"]
    assert code_contract["schema_version"] == 2
    assert any(
        e["producer_ref"] == {"kind": "check", "name": "tach"}
        and e["consumer_ref"] == {"kind": "tests"}
        and e["dependency_kind"] == "pre_execution_pass"
        for e in code_contract["edges"]
    )
    assert any(
        e["producer_ref"] == {"kind": "prerequisite_action", "name": "identity_commit"}
        and e["dependency_kind"] == "policy_only"
        for e in code_contract["edges"]
    )


def test_dependency_edges_preserve_unresolved_action_and_reject_invalid(repo):
    path, base = repo
    selection_toml = path / "ci-selection.toml"
    base_text = selection_toml.read_text(encoding="utf-8")
    selection_toml.write_text(
        base_text
        + "\n[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "missing_gen" }\n'
        + 'consumer_ref = { kind = "check", name = "docs" }\n'
        + 'dependency_kind = "data"\n'
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n',
        encoding="utf-8",
    )
    (path / "docs/guide.md").write_text("# Dirty doc\n", encoding="utf-8")
    sel = select(path, base)
    value = selection.plan(
        sel, config=config(path), config_path=selection_toml, root=path
    )
    execution.validate_plan(value)
    edge = value["dependency_contract"]["edges"][0]
    assert edge["resolution"] == "unresolved"
    assert edge["unresolved_reason"] == "action_parameters_missing"

    for bad_snippet in (
        (
            'producer_ref = { kind = "check", name = "tach" }\n'
            'consumer_ref = { kind = "tests" }\n'
            'dependency_kind = "data"\n'
            'output_ref = { kind = "file", path = "out.txt" }\n'
        ),
        (
            'producer_ref = { kind = "prerequisite_action", name = "gen" }\n'
            'consumer_ref = { kind = "tests" }\n'
            'dependency_kind = "data"\n'
            'output_ref = { kind = "file", path = "../escape.txt" }\n'
        ),
        (
            'producer_ref = { kind = "check", name = "docs" }\n'
            'consumer_ref = { kind = "check", name = "docs" }\n'
            'dependency_kind = "pre_execution_pass"\n'
        ),
    ):
        selection_toml.write_text(
            base_text + "\n[[dependency_edges]]\n" + bad_snippet,
            encoding="utf-8",
        )
        with pytest.raises(selection.SelectionError, match="dependency_edges_invalid"):
            selection.load_config(selection_toml)


def test_plan_recomputes_dependency_prerequisites_from_final_scope(repo, tmp_path):
    path, base = repo
    hygiene_toml = path / "ci-hygiene.toml"
    hygiene_toml.write_text(
        ('schema_version = 1\nchecks = ["whitespace", "docs", "tach", "vulture"]\n'),
        encoding="utf-8",
    )
    selection_toml = path / "ci-selection.toml"
    selection_toml.write_text(
        selection_toml.read_text(encoding="utf-8")
        + "\n[prerequisite_actions.gen_docs]\n"
        + 'type = "command"\n'
        + 'argv = ["python", "-c", "pass"]\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "check", name = "docs" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "execution_report", name = "artifacts" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n',
        encoding="utf-8",
    )
    run(path, "add", "ci-hygiene.toml", "ci-selection.toml")
    run(path, "commit", "-q", "-m", "configure dependency prerequisite scope test")
    base = run(path, "rev-parse", "HEAD").strip()

    # Repo default enables docs -> select() activates dependency-only gen_docs alongside test-mapped identity_commit.
    (path / "docs/guide.md").write_text("# Updated\n", encoding="utf-8")
    (path / "src/pkg/sub.py").write_text("VALUE = 3\n", encoding="utf-8")
    cfg = config(path)
    sel = select(path, base)
    assert {"gen_docs", "identity_commit", "wheel_smoke"} <= sel.prerequisites
    assert sel.base_prerequisites == frozenset({"identity_commit", "wheel_smoke"})

    # External policy disables docs -> gen_docs must be retracted while test-mapped prerequisites stay.
    ext_off = tmp_path / "ext-hygiene-off.toml"
    ext_off.write_text(
        'schema_version = 1\nchecks = ["whitespace", "tach", "vulture"]\n',
        encoding="utf-8",
    )
    plan_off = selection.plan(
        sel,
        config=cfg,
        config_path=selection_toml,
        root=path,
        hygiene_config_path=ext_off,
    )
    execution.validate_plan(plan_off)
    assert plan_off["selection"]["prerequisites"] == ["identity_commit", "wheel_smoke"]
    assert "gen_docs" not in {
        edge["producer_ref"]["name"]
        for edge in plan_off["dependency_contract"]["edges"]
    }

    # Reverse: repo default disables docs -> select() excludes gen_docs; external policy enables docs -> plan() activates it.
    hygiene_toml.write_text(
        'schema_version = 1\nchecks = ["whitespace", "tach", "vulture"]\n',
        encoding="utf-8",
    )
    run(path, "add", "ci-hygiene.toml")
    run(path, "commit", "-q", "-m", "disable docs in repo default")
    base2 = run(path, "rev-parse", "HEAD").strip()
    sel_off = select(path, base2)
    assert "gen_docs" not in sel_off.prerequisites
    assert sel_off.base_prerequisites == frozenset({"identity_commit", "wheel_smoke"})

    ext_on = tmp_path / "ext-hygiene-on.toml"
    ext_on.write_text(
        'schema_version = 1\nchecks = ["whitespace", "docs", "tach", "vulture"]\n',
        encoding="utf-8",
    )
    plan_on = selection.plan(
        sel_off,
        config=cfg,
        config_path=selection_toml,
        root=path,
        hygiene_config_path=ext_on,
    )
    execution.validate_plan(plan_on)
    assert plan_on["selection"]["prerequisites"] == [
        "gen_docs",
        "identity_commit",
        "wheel_smoke",
    ]
    assert plan_on["dependency_contract"]["schema_version"] == 2
    assert {
        (edge["producer_ref"]["name"], edge["consumer_ref"]["kind"])
        for edge in plan_on["dependency_contract"]["edges"]
        if edge["dependency_kind"] == "data"
    } == {("gen_docs", "check"), ("gen_docs", "execution_report")}


def test_linked_worktree_tree_content_id_and_worktree_tree_refusal(repo, tmp_path):
    path, base = repo
    linked = tmp_path / "linked-wt"
    run(
        path,
        "-c",
        "core.autocrlf=false",
        "worktree",
        "add",
        "-q",
        "-b",
        "wt-branch",
        str(linked),
        base,
    )
    try:
        tree = run(linked, "rev-parse", "HEAD^{tree}").strip()
        assert selection._resolve_git_dir(linked) is not None
        assert selection.tree_content_id(
            linked, tree
        ) == selection.directory_content_id(linked)
        assert selection.worktree_tree_refusal(linked, tree) is None

        (linked / "src/pkg/sub.py").write_text("VALUE = 99\n", encoding="utf-8")
        assert selection.worktree_tree_refusal(linked, tree) == "worktree_tree_mismatch"
        run(linked, "update-index", "--skip-worktree", "src/pkg/sub.py")
        assert (
            selection.worktree_tree_refusal(linked, tree)
            == "checkout_skip_worktree_bytes_mismatch"
        )
        assert (
            selection.run_tests(("tests.test_pkg",), root=linked, expected_tree=tree)
            == 4
        )
        tach_result = selection._tach_check(
            linked,
            config(linked),
            selection.changeset(linked, base=base, head="HEAD", mode="commit"),
        )
        assert tach_result["status"] == "refused"
        assert tach_result["reason"] == "checkout_skip_worktree_bytes_mismatch"
        run(linked, "update-index", "--no-skip-worktree", "src/pkg/sub.py")
        run(linked, "checkout", "--", "src/pkg/sub.py")

        run(linked, "update-index", "--assume-unchanged", "src/pkg/sub.py")
        (linked / "src/pkg/sub.py").write_text("VALUE = 100\n", encoding="utf-8")
        assert (
            selection.worktree_tree_refusal(linked, tree)
            == "checkout_assume_unchanged_bytes_mismatch"
        )
    finally:
        run(linked, "update-index", "--no-assume-unchanged", "src/pkg/sub.py")
        run(path, "worktree", "remove", "--force", str(linked))


def test_push_ref_classification_new_delete_force_missing_and_non_commit(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "second")
    second = run(path, "rev-parse", "HEAD").strip()

    # New ref without controlled policy baseline never assumes origin/main merge-base
    new_unknown = selection.changeset(
        path,
        base=selection.ZERO_OID,
        mode="push",
        before=selection.ZERO_OID,
        after=second,
        remote_ref="refs/heads/feature",
    )
    assert new_unknown.ref_action == "create"
    assert new_unknown.baseline_status == "unknown"
    assert new_unknown.complete is False
    assert new_unknown.error == "new_ref_baseline_unknown"

    # Explicit controlled baseline allows scoped diff
    new_policy = selection.changeset(
        path,
        base=selection.ZERO_OID,
        mode="push",
        before=selection.ZERO_OID,
        after=second,
        remote_ref="refs/heads/feature",
        new_ref_baseline=base,
    )
    assert new_policy.ref_action == "create"
    assert new_policy.baseline_status == "policy"
    assert new_policy.complete is True
    assert new_policy.paths == ("src/pkg/sub.py",)

    # Controlled [push] policy in ci-selection.toml resolves new_ref_baseline per target pattern
    policy_path = path / "ci-selection.toml"
    original_policy = policy_path.read_bytes()
    policy_path.write_bytes(
        original_policy
        + f'\n[push]\nnew_ref_baseline = "{base}"\n[push.target_baselines]\n"refs/heads/*" = "{base}"\n'.encode(),
    )
    push_cfg = selection.load_config(path / "ci-selection.toml")
    cfg_policy = selection.changeset(
        path,
        base=selection.ZERO_OID,
        mode="push",
        before=selection.ZERO_OID,
        after=second,
        remote_ref="refs/heads/feature",
        config=push_cfg,
    )
    assert cfg_policy.ref_action == "create"
    assert cfg_policy.baseline_status == "policy"
    assert cfg_policy.complete is True
    assert cfg_policy.paths == ("src/pkg/sub.py",)
    policy_path.write_bytes(original_policy)

    # Deleting remote ref marks content checks not_applicable and preserves ref_deletion obligation
    deleted_cs = selection.changeset(
        path,
        base=base,
        mode="push",
        before=base,
        after=selection.ZERO_OID,
        remote_ref="refs/heads/old",
    )
    assert deleted_cs.ref_action == "delete"
    assert deleted_cs.complete is True
    assert deleted_cs.non_check_obligations == ("ref_deletion",)
    deleted_sel = selection.select(deleted_cs, config(path), root=path)
    assert deleted_sel.status == "not_applicable"
    deleted_plan = selection.plan(
        deleted_sel,
        config=config(path),
        config_path=path / "ci-selection.toml",
        root=path,
    )
    scope = {item["name"]: item for item in deleted_plan["check_scope"]}
    assert scope["docs"]["status"] == "not_applicable"
    assert scope["docs"]["reason"] == "remote_ref_deleted"
    assert any(
        ob["kind"] == "ref_deletion"
        for ob in deleted_plan["expected_checks"].get("non_check_obligations", [])
    )

    # Non-fast-forward force push with available old OID computes exact diff
    run(path, "checkout", "-q", "-b", "alt", base)
    (path / "src/pkg/other.py").write_text("VALUE = 3\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "alt")
    alt = run(path, "rev-parse", "HEAD").strip()
    force_cs = selection.changeset(
        path, base=second, mode="push", before=second, after=alt
    )
    assert force_cs.ref_action == "force_update"
    assert force_cs.force_push is True
    assert force_cs.complete is True
    assert set(force_cs.paths) == {"src/pkg/other.py", "src/pkg/sub.py"}

    # Missing old OID stays incomplete without fake pass
    missing_old = selection.changeset(
        path, base="f" * 40, mode="push", before="f" * 40, after=alt
    )
    assert missing_old.complete is False
    assert missing_old.error == "old_object_unavailable"
    assert missing_old.baseline_status == "old_object_unavailable"

    # Non-commit object (tree/blob OID) is classified explicitly
    tree_oid = run(path, "rev-parse", f"{alt}^{{tree}}").strip()
    non_commit = selection.changeset(
        path, base=base, mode="push", before=base, after=tree_oid
    )
    assert non_commit.complete is False
    assert non_commit.error == "non_commit_object"
    assert non_commit.object_type == "tree"


def test_pre_push_stdin_and_plan_records_hygiene_and_sources_inputs(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 5\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "c1")
    c1 = run(path, "rev-parse", "HEAD").strip()

    parsed = selection.parse_pre_push_stdin(
        f"refs/heads/main {c1} refs/heads/main {base}\n"
        f"refs/heads/del {selection.ZERO_OID} refs/heads/del {base}\n"
    )
    multi = selection.changeset_multi(path, parsed)
    assert multi.snapshot == "multi"
    assert multi.base_commit is None
    assert multi.head_commit is None
    assert len(multi.references) == 2

    (path / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace", "forwarding", "docs", "vulture", "tach"]\n'
        "[tach]\nexternal = true\n",
        encoding="utf-8",
    )
    sel = select(path, base)
    p = selection.plan(
        sel, config=config(path), config_path=path / "ci-selection.toml", root=path
    )
    assert "hygiene" in p["inputs"]
    assert p["inputs"]["hygiene"]["path"] == "ci-hygiene.toml"
    scope = {item["name"]: item for item in p["check_scope"]}
    assert "whitespace" in scope
    assert "forwarding" in scope
    assert "tach_external" in scope


def test_p1_2_multi_ref_independent_per_ref_selection_and_scope(repo):
    path, base = repo
    (path / "src/pkg/other.py").write_text("# leaf change\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "targeted-src")
    src_commit = run(path, "rev-parse", "HEAD").strip()

    run(path, "checkout", "-q", base)
    (path / "docs/readme.md").write_text("# doc only\n", encoding="utf-8")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "docs-only")
    docs_commit = run(path, "rev-parse", "HEAD").strip()

    run(path, "checkout", "-q", base)
    (path / "pyproject.toml").write_text(
        (path / "pyproject.toml").read_text(encoding="utf-8") + "\n# escalate\n",
        encoding="utf-8",
    )
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "escalated")
    esc_commit = run(path, "rev-parse", "HEAD").strip()

    multi = selection.changeset_multi(
        path,
        [
            ("refs/heads/src", src_commit, "refs/heads/src", base),
            ("refs/heads/docs", docs_commit, "refs/heads/docs", base),
            ("refs/heads/esc", esc_commit, "refs/heads/esc", base),
        ],
    )
    cfg = config(path)
    sel = selection.select(multi, cfg, root=path)
    assert sel.escalated is True
    assert sel.status == "escalated"
    per_ref_sel = {entry["remote_ref"]: entry for entry in sel.per_ref}
    assert per_ref_sel["refs/heads/src"]["status"] == "targeted"
    assert per_ref_sel["refs/heads/src"]["tests"] == ["tests.test_other"]
    assert per_ref_sel["refs/heads/docs"]["status"] == "no_tests"
    assert per_ref_sel["refs/heads/docs"]["tests"] == []
    assert per_ref_sel["refs/heads/esc"]["status"] == "escalated"
    assert set(per_ref_sel["refs/heads/esc"]["tests"]) == {
        "tests.test_other",
        "tests.test_pkg",
        "tests.test_sub",
    }

    p = selection.plan(
        sel, config=cfg, config_path=path / "ci-selection.toml", root=path
    )
    plan_contract.validate(p)
    exp_per_ref = {
        entry["remote_ref"]: entry for entry in p["expected_checks"]["per_ref"]
    }
    assert (
        next(
            c
            for c in exp_per_ref["refs/heads/src"]["checks"]
            if c["name"] == "unittest"
        )["applicability"]["status"]
        == "targeted"
    )
    assert (
        next(
            c
            for c in exp_per_ref["refs/heads/docs"]["checks"]
            if c["name"] == "unittest"
        )["applicability"]["status"]
        == "no_tests"
    )
    assert (
        next(
            c
            for c in exp_per_ref["refs/heads/esc"]["checks"]
            if c["name"] == "unittest"
        )["applicability"]["status"]
        == "escalated"
    )

    tampered = json.loads(json.dumps(p))
    tampered["selection"]["per_ref"][1]["status"] = "targeted"
    with pytest.raises(plan_contract.PlanError) as raised:
        plan_contract.validate(tampered)
    assert raised.value.code == "expected_per_ref_selection_mismatch"


def test_p1_3_source_check_applicability_with_custom_sources_toml(repo):
    path, _ = repo
    (path / "custom").mkdir(parents=True, exist_ok=True)
    (path / "vendor/src").mkdir(parents=True, exist_ok=True)
    (path / "ci-sources.toml").write_text(
        """schema_version = 1
manifest = "custom/lock.toml"
acquired_roots = ["vendor/src"]
""",
        encoding="utf-8",
    )
    run(path, "add", "ci-sources.toml")
    run(path, "commit", "-q", "-m", "add custom ci-sources.toml")
    base2 = run(path, "rev-parse", "HEAD").strip()

    # Modifying custom acquired_root outside default source_prefixes triggers `source` check
    (path / "vendor/src/lib.py").write_text("X = 1\n", encoding="utf-8")
    run(path, "add", "vendor/src/lib.py")
    run(path, "commit", "-q", "-m", "touch acquired root")
    src_commit = run(path, "rev-parse", "HEAD").strip()

    # Modifying custom manifest also triggers `source` check, while docs does not
    run(path, "checkout", "-q", base2)
    (path / "custom/lock.toml").write_text("pin = 1\n", encoding="utf-8")
    run(path, "add", "custom/lock.toml")
    run(path, "commit", "-q", "-m", "touch manifest")
    lock_commit = run(path, "rev-parse", "HEAD").strip()

    run(path, "checkout", "-q", base2)
    (path / "docs/plain.md").write_text("plain\n", encoding="utf-8")
    run(path, "add", "docs/plain.md")
    run(path, "commit", "-q", "-m", "docs only")
    docs_commit = run(path, "rev-parse", "HEAD").strip()

    cfg = config(path)
    single_sel = selection.select(
        selection.changeset(path, base=base2, head=src_commit), cfg, root=path
    )
    single_plan = selection.plan(
        single_sel, config=cfg, config_path=path / "ci-selection.toml", root=path
    )
    plan_contract.validate(single_plan)
    single_scope = {c["name"]: c for c in single_plan["check_scope"]}
    single_exp = {c["name"]: c for c in single_plan["expected_checks"]["checks"]}
    assert single_scope["source"]["status"] == "selected"
    assert single_exp["source"]["applicability"]["status"] == "selected"

    multi = selection.changeset_multi(
        path,
        [
            ("refs/heads/lock", lock_commit, "refs/heads/lock", base2),
            ("refs/heads/docs", docs_commit, "refs/heads/docs", base2),
        ],
    )
    multi_sel = selection.select(multi, cfg, root=path)
    multi_plan = selection.plan(
        multi_sel, config=cfg, config_path=path / "ci-selection.toml", root=path
    )
    plan_contract.validate(multi_plan)
    per_ref = {e["remote_ref"]: e for e in multi_plan["expected_checks"]["per_ref"]}
    assert (
        next(c for c in per_ref["refs/heads/lock"]["checks"] if c["name"] == "source")[
            "applicability"
        ]["status"]
        == "selected"
    )
    assert (
        next(c for c in per_ref["refs/heads/docs"]["checks"] if c["name"] == "source")[
            "applicability"
        ]["status"]
        == "not_applicable"
    )
