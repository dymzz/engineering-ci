"""Repository adoption gates for the P1 static checks."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

import pytest

from engineering_ci import ci_check_inputs, pytest_contracts

ROOT = Path(__file__).resolve().parents[1]


def test_library_does_not_import_the_dagger_module_or_vesryn():
    assert ci_check_inputs.library_boundary_violations(ROOT) == []


def test_recorded_exit_reader_matches_the_exported_gate(tmp_path):
    module_root = ROOT / ".dagger/src/engineering_ci_module"
    sys.path.insert(0, str(module_root))
    from pytest_ci import execution_exit_code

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


def test_repository_test_modules_are_analyzable():
    modules = ci_check_inputs.require_analyzable_test_modules(ROOT)
    assert "tests/test_static_adoption.py" in modules
    assert all("fixtures" not in Path(module).parts for module in modules)


def test_empty_test_scope_is_not_a_clean_scan(tmp_path):
    (tmp_path / "tests").mkdir()
    with pytest.raises(ValueError, match="empty"):
        ci_check_inputs.require_analyzable_test_modules(tmp_path)


def test_pylint_skip_file_is_not_a_complete_scan(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    marker = "pylint: " + "skip-file"
    (tests / "test_one.py").write_text("# " + marker + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="skip-file"):
        ci_check_inputs.require_analyzable_test_modules(tmp_path)


def test_weaver_runtime_imports_are_pinned_in_its_requirements_file():
    """The entrypoint is outside the module deptry root because its pins conflict.

    deptry ignores ``--requirements-files`` when a ``[project]`` table exists, and
    ``opentelemetry-proto==1.39.1`` cannot be solved next to engineering-ci's
    ``>=1.45.0`` range. This test is the declaration check for that one file.
    """
    source = (ROOT / ".dagger/src/engineering_ci_module/weaver_runtime.py").read_text(
        encoding="utf-8"
    )
    imported = {
        match.group(1).split(".", 1)[0]
        for match in re.finditer(
            r"(?m)^[ \t]*(?:import|from)\s+([A-Za-z_][\w.]*)", source
        )
    }
    stdlib = set(sys.stdlib_module_names)
    first_party = {"weaver"}
    third_party = imported - stdlib - first_party
    requirements = (
        ROOT / ".dagger/src/engineering_ci_module/weaver-requirements.txt"
    ).read_text(encoding="utf-8")
    module_to_package = {
        "yaml": "PyYAML",
        "grpc": "grpcio",
        "google": "protobuf",
        "opentelemetry": "opentelemetry-proto",
    }
    assert third_party == set(module_to_package)
    for package_name in module_to_package.values():
        assert package_name in requirements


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
