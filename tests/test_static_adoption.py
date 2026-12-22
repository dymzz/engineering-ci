"""Repository adoption gates for the P1 static checks."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

import pytest

from engineering_ci import ci_check_inputs, pytest_contracts

ROOT = Path(__file__).resolve().parents[1]


def _static():
    spec = importlib.util.spec_from_file_location(
        "python_static_adoption",
        ROOT / ".dagger/src/engineering_ci_module/python_static.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tach_map_original_stays_inside_src():
    """The pinned Tach 0.35.3 map is the production file graph, not test closure."""
    raw = json.loads(
        (ROOT / "docs/verification/tach-0.35.3/dependency-map.json").read_text(
            encoding="utf-8"
        )
    )

    def norm(path):
        return path.replace("\\", "/")

    keys = [norm(key) for key in raw]
    assert len(keys) == 62
    assert all(key.startswith("src/") for key in keys)
    assert {
        "tests/_git_repo.py",
        "tests/test_reconciliation.py",
        ".dagger/src/engineering_ci_module/main.py",
    }.isdisjoint(keys)
    graph = {
        norm(path): {norm(item) for item in imports} for path, imports in raw.items()
    }
    selection_path = "src/engineering_ci/selection.py"
    direct_importers = {
        path for path, imports in graph.items() if selection_path in imports
    }
    assert "src/engineering_ci/hook_checks.py" in direct_importers
    assert "src/engineering_ci/_io.py" in graph[selection_path] - direct_importers


def test_release_publishing_does_not_import_the_dagger_module():
    text = (ROOT / "src/engineering_ci/release/publishing.py").read_text(
        encoding="utf-8"
    )
    assert "sys.path.insert" not in text
    assert "engineering_ci_module" not in text
    assert "from pytest_ci import" not in text
    assert "from pytest_report import" not in text


def test_local_link_scan_targets_keep_slashed_directories_and_skip_absent_ones():
    listed = ci_check_inputs.local_link_scan_targets(
        ["README.md", "AGENTS.md", "docs/", "guides/"]
    )
    assert listed == ("README.md", "AGENTS.md", "docs", "guides")
    assert "design" not in ci_check_inputs.local_link_scan_targets(["README.md"])


def _load_pytest_ci():
    spec = importlib.util.spec_from_file_location(
        "pytest_ci_exit_gate",
        ROOT / ".dagger/src/engineering_ci_module/pytest_ci.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_recorded_exit_reader_matches_the_exported_gate(tmp_path):
    execution_exit_code = _load_pytest_ci().execution_exit_code
    directory = tmp_path / "pytest"
    directory.mkdir()
    (directory / "exit-code.txt").write_text("0\n", encoding="ascii")
    assert (
        pytest_contracts.recorded_pytest_exit_code(directory)
        == execution_exit_code(directory)
        == 0
    )
    (directory / "exit-code.txt").write_text("nope\n", encoding="ascii")
    with pytest.raises(ValueError, match="Invalid or missing"):
        pytest_contracts.recorded_pytest_exit_code(directory)
    with pytest.raises(ValueError, match="Invalid or missing"):
        execution_exit_code(directory)


def _deptry(*args):
    return subprocess.run(
        ["uvx", "--from", "deptry==0.25.1", "deptry", *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _prepare_weaver_scan(tmp_path, requirements):
    module = ROOT / ".dagger/src/engineering_ci_module"
    scan = tmp_path / "weaver"
    scan.mkdir(parents=True)
    shutil.copy(module / "weaver_runtime.py", scan / "weaver_runtime.py")
    shutil.copy(module / "weaver.py", scan / "weaver.py")
    (scan / "requirements.txt").write_text(requirements, encoding="utf-8")
    return scan


def test_weaver_requirements_deptry_accepts_the_pinned_file_and_rejects_a_gap(tmp_path):
    static = _static()
    policy = static.weaver_requirements_deptry_policy()
    requirements = (
        ROOT / ".dagger/src/engineering_ci_module/weaver-requirements.txt"
    ).read_text(encoding="utf-8")
    scan = _prepare_weaver_scan(tmp_path, requirements)
    clean = _deptry(
        str(scan),
        "--no-ansi",
        "--config",
        str(scan / "absent.toml"),
        "--requirements-files",
        str(scan / "requirements.txt"),
        "--known-first-party",
        policy["known_first_party"],
        "--package-module-name-map",
        policy["package_module_name_map"],
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr
    broken = _prepare_weaver_scan(tmp_path / "gap", "grpcio==1.76.0\n")
    failed = _deptry(
        str(broken),
        "--no-ansi",
        "--config",
        str(broken / "absent.toml"),
        "--requirements-files",
        str(broken / "requirements.txt"),
        "--known-first-party",
        policy["known_first_party"],
        "--package-module-name-map",
        policy["package_module_name_map"],
    )
    assert failed.returncode == 1
    assert "yaml" in failed.stdout + failed.stderr


def test_vulture_native_exit_distinguishes_unused_code():
    # Vulture skips paths whose components start with "test", including pytest's
    # tmp_path. Use a directory that is not a test path.
    with tempfile.TemporaryDirectory(prefix="eci-vulture-") as directory:
        root = Path(directory)
        unused = root / "sample.py"
        unused.write_text(
            "def called(unused_name):\n    return 1\n\ncalled(1)\n",
            encoding="utf-8",
        )
        used = root / "clean.py"
        used.write_text(
            "def called(used_name):\n    return used_name\n\ncalled(1)\n",
            encoding="utf-8",
        )
        unused_run = subprocess.run(
            [
                "uvx",
                "--from",
                "vulture==2.16",
                "vulture",
                "--min-confidence",
                "80",
                str(unused),
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        used_run = subprocess.run(
            [
                "uvx",
                "--from",
                "vulture==2.16",
                "vulture",
                "--min-confidence",
                "80",
                str(used),
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    assert unused_run.returncode == 3, unused_run.stdout + unused_run.stderr
    assert "unused_name" in unused_run.stdout
    assert used_run.returncode == 0


def test_deptry_maps_the_import_names_that_differ_from_package_names():
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dagger = tomllib.loads(
        (ROOT / ".dagger/pyproject.toml").read_text(encoding="utf-8")
    )
    assert root["tool"]["deptry"]["package_module_name_map"]["grpcio"] == "grpc"
    assert root["tool"]["deptry"]["per_rule_ignores"]["DEP004"] == ["pytest"]
    assert dagger["tool"]["deptry"]["package_module_name_map"]["dagger-io"] == "dagger"
    assert "weaver" in dagger["tool"]["deptry"]["known_first_party"]


def test_vulture_whitelist_keeps_only_the_expected_parameter_name():
    text = (ROOT / "config/vulture_whitelist.py").read_text(encoding="utf-8")
    assert "def _keep_expected_contract_parameter(weaver_rule)" in text
    assert "engineering_ci_module" not in text
