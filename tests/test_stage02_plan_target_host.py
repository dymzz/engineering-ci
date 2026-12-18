"""Stage 02 (#184) contract, property and integration tests.

Covers all eight Stage 02 sub-packages and anti-review calibrations:
- K01 physical acyclicity (zero top-level and zero lazy cycle imports)
- IP01: Host source-bound pytest synthesis (bind_actual_invocation, post-overlay
  target binding, X02 implementation closure & source_kind preservation)
- IP02.C1: Single CI Plan producer & verifiable Plan Bundle handoff
- IP05 / IP05.C1-C4: TargetIntent/TargetBinding, PlanView Hypothesis matrix,
  ChangeSet explicit comparison_status, strict EffectiveProfile parser,
  anti-cycle authority, ODB+sel_cfg=None handoff, Tach reverse closure & same
  graph identity across select/plan, canonical tuple NodeKey & TopologicalSorter
- IP12.C1: Strict check definition/tool resolution, native_checks adapters, and
  Dagger deptry fail-closed classification
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engineering_ci import (
    check_contract,
    ci_check_inputs,
    cli,
    execution,
    expected_checks,
    git_source,
    native_checks,
    plan_contract,
    pytest_tool,
    selection,
)
from engineering_ci.cli import dispatch as cli_dispatch
from engineering_ci.dependency import contract as dependency_contract
from engineering_ci.planning import scope as planning_scope
from engineering_ci.planning import verification as planning_verification
from engineering_ci.planning import view as planning_view

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "engineering_ci"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "ECI Test")
    _git(repo, "config", "user.email", "eci@example.invalid")
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "pkg" / "app.py").write_text(
        "from pkg.core import VALUE\nRESULT = VALUE\n", encoding="utf-8"
    )
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_core.py").write_text(
        "def test_core(): assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "test_app.py").write_text(
        "def test_app(): assert True\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n',
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    return _git(repo, "rev-parse", "HEAD").strip()


# ---------------------------------------------------------------------------
# K01: Physical Acyclicity (Zero Top-Level & Zero Lazy Cycle Imports)
# ---------------------------------------------------------------------------


def _build_ast_import_graph(src_pkg_dir: Path) -> dict[str, set[str]]:
    """Build complete top-level + lazy AST import graph for all modules under src_pkg_dir."""
    pkg_name = src_pkg_dir.name
    mod_files: dict[str, Path] = {}
    for py_file in sorted(src_pkg_dir.rglob("*.py")):
        rel = py_file.relative_to(src_pkg_dir)
        parts = list(rel.with_suffix("").parts)
        if parts[-1] == "__init__":
            mod = ".".join([pkg_name, *parts[:-1]])
        else:
            mod = ".".join([pkg_name, *parts])
        mod_files[mod] = py_file

    known = set(mod_files)
    graph: dict[str, set[str]] = {mod: set() for mod in known}

    def _record(candidate: str, current: str) -> None:
        parts = candidate.split(".")
        for end in range(len(parts), 0, -1):
            prefix = ".".join(parts[:end])
            if prefix in known:
                if prefix != current:
                    graph[current].add(prefix)
                return

    for mod, py_file in mod_files.items():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        is_pkg = py_file.name == "__init__.py"
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _record(alias.name, mod)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
                    target_base = ".".join(
                        [*base, *([node.module] if node.module else [])]
                    )
                else:
                    target_base = node.module or ""
                if not target_base.startswith(pkg_name):
                    continue
                matched_alias = False
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full = f"{target_base}.{alias.name}"
                    if full in known:
                        if full != mod:
                            graph[mod].add(full)
                        matched_alias = True
                if not matched_alias:
                    _record(target_base, mod)
    return graph


def _transitive_reachable(graph: dict[str, set[str]], start: str) -> set[str]:
    seen: set[str] = set()
    stack = list(graph.get(start, ()))
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(graph.get(cur, ()))
    return seen


def _assert_k01_transitive_isolation(src_pkg_dir: Path, tach_data: dict) -> list[str]:
    """Check K01 transitive isolation across the FULL tach.toml and AST import graphs."""
    k01_lower = {
        "engineering_ci.hygiene",
        "engineering_ci.expected_checks",
        "engineering_ci.plan_contract",
        "engineering_ci.configuration.selection",
        "engineering_ci.dependency.contract",
        "engineering_ci.planning",
        "engineering_ci.planning.view",
        "engineering_ci.planning.scope",
        "engineering_ci.planning.projection",
        "engineering_ci.planning.verification",
    }
    k01_all = k01_lower | {"engineering_ci.selection"}
    tach_graph: dict[str, set[str]] = {
        mod["path"]: set(mod.get("depends_on", ())) for mod in tach_data["modules"]
    }
    ast_graph = _build_ast_import_graph(src_pkg_dir)
    violations: list[str] = []
    for label, graph in (("tach.toml", tach_graph), ("ast", ast_graph)):
        for node in sorted(k01_lower):
            if node not in graph:
                violations.append(f"{label}: missing K01 node {node}")
                continue
            reached = _transitive_reachable(graph, node)
            if "engineering_ci.selection" in reached:
                violations.append(
                    f"{label}: transitive reverse path {node} ->* engineering_ci.selection"
                )
        if "engineering_ci.expected_checks" in _transitive_reachable(
            graph, "engineering_ci.plan_contract"
        ):
            violations.append(
                f"{label}: transitive forbidden path plan_contract ->* expected_checks"
            )
        for node in sorted(k01_all):
            if node in _transitive_reachable(graph, node):
                violations.append(f"{label}: transitive cycle involving {node}")
    return violations


def test_k01_zero_top_level_or_lazy_cycle_imports(tmp_path):
    """R8.2 / K01: Verify full-graph transitive AST + tach.toml isolation and native Tach
    0.35.3 behavior on direct lazy reverse imports, undeclared/declared indirect helper
    cycles, and legitimate non-cycle helpers."""
    tach_text = (ROOT / "tach.toml").read_text(encoding="utf-8")
    tach_data = tomllib.loads(tach_text)
    assert _assert_k01_transitive_isolation(SRC, tach_data) == []

    # Verify locked native Tach when installed in this environment (dev/.venv & python-ci;
    # the isolated sync-tool-tests Dagger container runs pytest without the tach binary).
    tach_bin = shutil.which("tach") or str(
        Path(sys.executable).parent / ("tach.exe" if os.name == "nt" else "tach")
    )
    has_tach = Path(tach_bin).exists()
    if has_tach:
        native_ok = subprocess.run(
            [tach_bin, "check", "--exact"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert native_ok.returncode == 0, native_ok.stdout + native_ok.stderr

    # Isolated copy probes: direct lazy, undeclared indirect, declared indirect, good helper
    probe = tmp_path / "k01-probe"
    shutil.copytree(ROOT / "src", probe / "src")
    (probe / "tests").mkdir()
    (probe / ".dagger" / "src").mkdir(parents=True)
    shutil.copy2(ROOT / "pyproject.toml", probe / "pyproject.toml")
    (probe / "tach.toml").write_text(tach_text, encoding="utf-8")
    scope_file = probe / "src" / "engineering_ci" / "planning" / "scope.py"
    orig_scope = scope_file.read_text(encoding="utf-8")

    # 1. Direct lazy reverse import -> rejected by BOTH native Tach and transitive guard
    scope_file.write_text(
        orig_scope
        + "\ndef _lazy_cycle():\n    from engineering_ci import selection\n    return selection\n",
        encoding="utf-8",
    )
    if has_tach:
        r_lazy = subprocess.run(
            [tach_bin, "check", "--exact"],
            cwd=probe,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_lazy.returncode != 0
    assert any(
        "ast: transitive reverse path engineering_ci.planning.scope" in v
        for v in _assert_k01_transitive_isolation(
            probe / "src" / "engineering_ci", tach_data
        )
    )

    # 2. Undeclared indirect helper (planning.scope -> _probe_helper -> selection)
    helper_file = probe / "src" / "engineering_ci" / "_probe_helper.py"
    helper_file.write_text("from engineering_ci import selection\n", encoding="utf-8")
    scope_file.write_text(
        orig_scope + "\nfrom engineering_ci import _probe_helper\n", encoding="utf-8"
    )
    if has_tach:
        r_undec = subprocess.run(
            [tach_bin, "check", "--exact"],
            cwd=probe,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (
            r_undec.returncode != 0
        )  # locked Tach 0.35.3 natively rejects undeclared helper
    assert _assert_k01_transitive_isolation(probe / "src" / "engineering_ci", tach_data)

    # 3. Declared indirect cycle in tach.toml -> Tach passes without global forbid_circular,
    #    and transitive K01 guard MUST reject BOTH tach.toml and AST paths!
    declared_cycle_text = (
        tach_text.replace(
            'path = "engineering_ci.planning.scope"\ndepends_on = [',
            'path = "engineering_ci.planning.scope"\ndepends_on = ["engineering_ci._probe_helper", ',
        )
        + '\n[[modules]]\npath = "engineering_ci._probe_helper"\ndepends_on = ["engineering_ci.selection"]\n'
    )
    (probe / "tach.toml").write_text(declared_cycle_text, encoding="utf-8")
    if has_tach:
        r_dec = subprocess.run(
            [tach_bin, "check", "--exact"],
            cwd=probe,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (
            r_dec.returncode == 0
        )  # confirms Tach 0.35.3 gap without repo-wide forbid_circular
    dec_violations = _assert_k01_transitive_isolation(
        probe / "src" / "engineering_ci", tomllib.loads(declared_cycle_text)
    )
    assert any("tach.toml: transitive reverse path" in v for v in dec_violations)
    assert any("ast: transitive reverse path" in v for v in dec_violations)

    # 4. Legitimate non-cycle helper (planning.scope -> _probe_helper -> planning.view)
    #    passes BOTH native Tach AND transitive guard without manual K01 list edits!
    helper_file.write_text(
        "from engineering_ci.planning import view\n", encoding="utf-8"
    )
    good_helper_text = (
        tach_text.replace(
            'path = "engineering_ci.planning.scope"\ndepends_on = [',
            'path = "engineering_ci.planning.scope"\ndepends_on = ["engineering_ci._probe_helper", ',
        )
        + '\n[[modules]]\npath = "engineering_ci._probe_helper"\ndepends_on = ["engineering_ci.planning.view"]\n'
    )
    (probe / "tach.toml").write_text(good_helper_text, encoding="utf-8")
    if has_tach:
        r_good = subprocess.run(
            [tach_bin, "check", "--exact"],
            cwd=probe,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_good.returncode == 0, r_good.stdout + r_good.stderr
    assert (
        _assert_k01_transitive_isolation(
            probe / "src" / "engineering_ci", tomllib.loads(good_helper_text)
        )
        == []
    )


# ---------------------------------------------------------------------------
# M4-V01: ChangeSet Explicit Comparison Status & Ancestry Error Fail-Closed
# ---------------------------------------------------------------------------


def test_m4_v01_changeset_explicit_incomplete_status_never_lies(tmp_path):
    cs = git_source.ChangeSet(
        root=tmp_path,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit="a" * 40,
        head_commit="b" * 40,
        tree="c" * 40,
        paths=("src/pkg/core.py",),
        worktree_dirty=False,
        complete=False,
        error="diff_failed",
        snapshot="commit",
        deleted_paths=(),
        deleted_paths_resolved=False,
    )
    projected = planning_view.project_changeset(cs, root=tmp_path)
    assert projected["comparison_status"] == "incomplete"
    assert projected["comparison_reason"] == "diff_failed"
    assert projected["deleted_scope_status"] == "unknown"

    restored = planning_view.read_changeset({"git": projected}, tmp_path)
    assert restored.complete is False
    assert restored.error == "diff_failed"
    assert restored.deleted_paths_resolved is False


def test_m4_v01_push_ancestry_unexpected_exit_code_fails_closed(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    real_run = git_source.run_git_text

    def fake_run(root, *args, **kwargs):
        if args[:2] == ("merge-base", "--is-ancestor"):
            return subprocess.CompletedProcess(
                ["git", *args], 128, "", "fatal: corrupt"
            )
        return real_run(root, *args, **kwargs)

    monkeypatch.setattr(git_source, "run_git_text", fake_run)
    cs = git_source.changeset(
        repo, base=base, head=head, mode="push", before=base, after=head
    )
    assert cs.complete is False
    assert cs.error == "ancestry_check_failed"
    assert cs.baseline_status == "unknown"


# ---------------------------------------------------------------------------
# M4-V02 / IP01: TargetIntent/TargetBinding, bind_actual_invocation, X02
# ---------------------------------------------------------------------------


def test_m4_v02_target_intent_binding_overlay_and_alias_protection(tmp_path):
    base_dir = tmp_path / "base"
    overlay_dir = tmp_path / "overlay"
    live_dir = tmp_path / "live"
    for d in (base_dir, overlay_dir, live_dir):
        (d / "tests").mkdir(parents=True)
        (d / "tests" / "test_pkg.py").write_text(
            "def test_ok(): pass\n", encoding="utf-8"
        )
    # Overlay adds a legitimate generated test AND a colliding directory alias.
    (overlay_dir / "tests" / "test_gen.py").write_text(
        "def test_g(): pass\n", encoding="utf-8"
    )
    (overlay_dir / "tests.test_pkg").mkdir()
    # Live worktree has an ignored file NOT delivered into overlay.
    (live_dir / "tests" / "test_ignored.py").write_text(
        "def test_bad(): pass\n", encoding="utf-8"
    )

    intents = planning_scope.resolve_target_intents(
        ["tests.test_pkg", "tests/test_gen.py"],
        declared_outputs=["tests/test_gen.py"],
    )
    assert intents[1].generated_origin == {"path": "tests/test_gen.py", "kind": "file"}
    bindings = planning_scope.bind_test_targets(
        intents,
        planning_scope.pytest_source_lookup(overlay_dir, None),
        base_lookup=planning_scope.pytest_source_lookup(base_dir, None),
        live_lookup=planning_scope.pytest_source_lookup(live_dir, None),
        bound_source=True,
        overlaid=True,
        delivered_outputs=["tests/test_gen.py"],
    )
    assert [b.argument for b in bindings] == ["tests/test_pkg.py", "tests/test_gen.py"]
    assert bindings[1].generated_origin == {"path": "tests/test_gen.py", "kind": "file"}

    # Ignored live worktree file not present in overlay must fail closed.
    with pytest.raises(selection.SelectionError) as exc_info:
        planning_scope.bind_test_targets(
            ["tests/test_ignored.py"],
            planning_scope.pytest_source_lookup(overlay_dir, None),
            base_lookup=planning_scope.pytest_source_lookup(base_dir, None),
            live_lookup=planning_scope.pytest_source_lookup(live_dir, None),
            bound_source=True,
            overlaid=True,
        )
    assert exc_info.value.code == "pytest_target_source_mismatch"


def test_ip01_bind_actual_invocation_and_x02_implementation_closure(tmp_path):
    before_env = dict(os.environ)
    report_dir = tmp_path / "reports"
    invocation = pytest_tool.bind_actual_invocation(
        ["-q", "--", "tests/test_core.py"],
        python=sys.executable,
        root=tmp_path,
        candidate_source=tmp_path / "src",
        environment={"PATH": os.environ.get("PATH", "")},
        source_kind="materialized_git_tree",
        targets=("tests.test_core",),
        full_suite=False,
        junit_path=tmp_path / "junit.xml",
        report_directory=report_dir,
    )
    assert isinstance(invocation, pytest_tool.BoundPytestInvocation)
    assert invocation.cwd == tmp_path.resolve()
    assert invocation.source_kind == "materialized_git_tree"
    assert invocation.environment["ECI_PYTEST_REPORT_DIRECTORY"] == str(report_dir)
    assert invocation.argv[-3:] == ("-q", "--", "tests/test_core.py")
    assert dict(os.environ) == before_env

    impl_files = execution.test_source_implementation_files()
    assert "engineering_ci/planning/scope.py" in impl_files
    assert "engineering_ci/configuration/selection.py" in impl_files
    assert impl_files["engineering_ci/planning/scope.py"].is_file()


# ---------------------------------------------------------------------------
# M4-V03 / R8.4: Independent Hypothesis Property Matrix over PlanView Contract
# ---------------------------------------------------------------------------

# Explicit independent contract status literals (NOT imported from production constants!)
_ORACLE_VALID_STATUSES = (
    "selected",
    "targeted",
    "escalated",
    "not_applicable",
    "no_tests",
    "no_changes",
    "unknown",
)
_ORACLE_ACTIVE_STATUSES = frozenset({"selected", "unknown"})
_ORACLE_FW_CONFLICT_STATUSES = frozenset({"not_applicable", "no_tests", "no_changes"})

_VALID_SCOPE_ENTRY = st.fixed_dictionaries(
    {
        "name": st.sampled_from(["docs", "whitespace", "tach"]),
        "status": st.sampled_from(_ORACLE_VALID_STATUSES),
    }
)
_VALID_SCOPE_LIST = st.lists(
    _VALID_SCOPE_ENTRY, max_size=3, unique_by=lambda item: item["name"]
)
_CHECK_NAMES = st.lists(
    st.sampled_from(["docs", "whitespace", "tach"]), max_size=3, unique=True
)


@settings(max_examples=200, deadline=None)
@given(
    schema_version=st.sampled_from([1, 2]),
    framework=st.sampled_from(["pytest", "unittest"]),
    tests=st.sampled_from([(), ("tests/test_a.py",)]),
    sel_status=st.sampled_from([None, "targeted", "blocked"]),
    scope_mode=st.sampled_from(
        ["top_only", "nested_only", "both_equal", "both_differ", "none"]
    ),
    primary_scope=_VALID_SCOPE_LIST,
    fw_entry_status=st.sampled_from(
        [None, "selected", "unknown", "targeted", "not_applicable", "no_tests"]
    ),
    other_scope=_VALID_SCOPE_LIST,
    inject_bad=st.sampled_from(
        ["none", "none", "none", "duplicate", "unsupported_status"]
    ),
    legacy_checks=_CHECK_NAMES,
    expected_count=st.integers(min_value=0, max_value=2),
)
def test_m4_v03_plan_view_scope_presence_property_matrix(
    schema_version,
    framework,
    tests,
    sel_status,
    scope_mode,
    primary_scope,
    fw_entry_status,
    other_scope,
    inject_bad,
    legacy_checks,
    expected_count,
):
    """R8.4: Independent explicit-status Hypothesis oracle covering non-empty/empty
    tests, pytest/unittest, declared_checks, eligible_checks, framework run-once
    exclusion, duplicate/invalid/blocked+tests/framework-conflict errors, legacy
    fallback, and required_instances."""
    top_items = [dict(item) for item in primary_scope]
    if fw_entry_status is not None:
        top_items.append({"name": framework, "status": fw_entry_status})
    if inject_bad == "duplicate" and top_items:
        top_items.append(dict(top_items[0]))
    elif inject_bad == "unsupported_status":
        top_items.append({"name": "lint", "status": "invented_status"})

    has_top = scope_mode in {"top_only", "both_equal", "both_differ"}
    has_nested = scope_mode in {"nested_only", "both_equal", "both_differ"}
    top_scope = top_items if has_top else []
    if scope_mode in {"both_equal", "nested_only"}:
        nested_scope = [dict(item) for item in top_items]
    elif scope_mode == "both_differ":
        nested_scope = [dict(item) for item in other_scope]
    else:
        nested_scope = []

    sel: dict = {"tests": list(tests), "framework": framework, "prerequisites": []}
    if sel_status is not None:
        sel["status"] = sel_status
    if legacy_checks:
        sel["checks"] = list(legacy_checks)
    if has_nested:
        sel["check_scope"] = list(nested_scope)
    plan: dict = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": schema_version,
        "git": {"snapshot": "worktree", "changed_paths": []},
        "selection": sel,
    }
    if has_top:
        plan["check_scope"] = list(top_scope)
    expected_entries = [
        {"name": "docs", "instance_id": f"inst-{idx}"} for idx in range(expected_count)
    ]
    if expected_entries:
        plan["expected_checks"] = {"checks": expected_entries}

    def _oracle_list_error(items: list[dict]) -> str | None:
        seen: set[str] = set()
        for entry in items:
            if entry["status"] not in _ORACLE_VALID_STATUSES:
                return "check_scope_status_unsupported"
            if entry["name"] in seen:
                return "check_scope_duplicate"
            seen.add(entry["name"])
        return None

    expected_error: str | None = None
    if has_top:
        expected_error = _oracle_list_error(top_scope)
    if expected_error is None and has_nested:
        expected_error = _oracle_list_error(nested_scope)
    if expected_error is None and has_top and has_nested and top_scope != nested_scope:
        expected_error = "check_scope_conflict"
    if expected_error is None and sel_status == "blocked" and tests:
        expected_error = "blocked_plan_has_test_targets"
    if expected_error is None and tests and (has_top or has_nested):
        chosen_scope = top_scope if has_top else nested_scope
        if any(
            item["name"] == framework and item["status"] in _ORACLE_FW_CONFLICT_STATUSES
            for item in chosen_scope
        ):
            expected_error = "framework_scope_conflict"

    if expected_error is not None:
        with pytest.raises(planning_view.PlanViewError) as exc_info:
            planning_view.read_plan_view(plan)
        assert exc_info.value.code == expected_error
        return

    view = planning_view.read_plan_view(plan)
    assert view.declared_checks == tuple(legacy_checks)
    assert view.test_targets == tests
    assert view.framework == framework
    assert view.test_producer["name"] == framework
    assert view.test_producer["targets"] == list(tests)
    assert list(view.required_instances) == expected_entries

    if has_top:
        expected_source = "top_level"
        expected_explicit = True
        raw_scope = top_scope
    elif has_nested:
        expected_source = "nested_selection"
        expected_explicit = True
        raw_scope = nested_scope
    elif legacy_checks:
        expected_source = "legacy_checks"
        expected_explicit = False
        raw_scope = [{"name": name, "status": "unknown"} for name in legacy_checks]
    else:
        expected_source = "empty"
        expected_explicit = False
        raw_scope = []

    assert view.scope_source == expected_source
    assert view.has_explicit_scope is expected_explicit
    assert list(view.check_scope) == raw_scope
    oracle_active = [
        item for item in raw_scope if item["status"] in _ORACLE_ACTIVE_STATUSES
    ]
    assert view.scoped_active_check_names == frozenset(
        item["name"] for item in oracle_active
    )
    oracle_eligible = (
        [item for item in oracle_active if item["name"] != framework]
        if tests
        else oracle_active
    )
    assert list(view.eligible_checks) == oracle_eligible
    # Framework producer run-once invariant: when tests are scheduled, framework MUST NOT
    # also appear in eligible non-test checks (prevents double test execution in Host!)
    if tests:
        assert all(item["name"] != framework for item in view.eligible_checks)


def test_m4_v03_representative_consumers_enforce_framework_once_and_declared():
    """R8.4: Representative Host consumer honors PlanView framework-once exclusion &
    declared_checks, while strong plan_contract rejects conflicting scopes."""
    plan_with_fw = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "git": {"snapshot": "worktree", "changed_paths": ["src/a.py"]},
        "check_scope": [
            {"name": "pytest", "status": "selected", "inputs": ["tests/test_a.py"]},
            {"name": "whitespace", "status": "selected", "inputs": ["src/a.py"]},
        ],
        "selection": {
            "status": "targeted",
            "tests": ["tests/test_a.py"],
            "framework": "pytest",
            "checks": ["whitespace"],
            "prerequisites": [],
        },
    }
    view = planning_view.read_plan_view(plan_with_fw)
    assert view.declared_checks == ("whitespace",)
    assert [c["name"] for c in view.eligible_checks] == ["whitespace"]
    selected_host = execution._selected_checks(plan_with_fw)
    assert [c["name"] for c in selected_host] == ["whitespace"]


# ---------------------------------------------------------------------------
# M5-V02 / R8.5: Hypothesis Property Matrix over Tool/Witness Structures
# ---------------------------------------------------------------------------

_ORACLE_RESULT_STATUSES = (
    "passed",
    "failed",
    "advisory",
    "not_applicable",
    "not_executed",
    "unknown",
)
_ORACLE_ORIGINS = ("host", "dagger", "actions", "direct_tool", "unknown")


@settings(max_examples=150, deadline=None)
@given(
    status=st.sampled_from((*_ORACLE_RESULT_STATUSES, "bogus_status")),
    origin=st.sampled_from((*_ORACLE_ORIGINS, "rogue_origin")),
    exit_code=st.sampled_from([0, 1, None]),
    has_evidence=st.booleans(),
    tamper_digest=st.booleans(),
    access_id=st.sampled_from(["git/ls-files", "unknown/access"]),
    bad_metadata=st.booleans(),
)
def test_m5_v02_tool_witness_structure_property_matrix(
    status,
    origin,
    exit_code,
    has_evidence,
    tamper_digest,
    access_id,
    bad_metadata,
):
    """R8.5 / M5-V02: Independent Hypothesis property oracle over valid and invalid
    NativeResult validation and ObservedToolResolution contracts."""
    definition = check_contract.definition_for("docs")
    req = definition.tool_requirements[0]
    raw_obs = {
        "access_id": access_id,
        "executable": "/usr/bin/git",
        "exit_code": 0,
        "tool_version": "2.45.0",
        "artifact_sha256": "not-a-valid-sha" if bad_metadata else None,
    }
    resolved = check_contract.resolve_observed_tool(
        definition, raw_obs, requirement=req
    )
    if access_id == "unknown/access":
        assert resolved.status == "unknown_access"
        assert resolved.tool is None
    elif bad_metadata:
        assert resolved.status == "invalid_tool_metadata"
        assert resolved.tool is None
    else:
        assert resolved.status == "resolved"
        assert resolved.tool is not None
        assert resolved.tool["access_id"] == "git/ls-files"

    source_ref = check_contract.source_ref(
        snapshot="worktree",
        declared_target_tree="a" * 40,
        actual_execution_source=origin if origin in _ORACLE_ORIGINS else "host",
        verified_scope=["README.md"],
        scope_kind="check_input_closure",
        binding_status="content_digest",
        content_digest="b" * 64,
    )
    rule_ref = check_contract.rule_ref("engineering-ci.docs", version="1")
    valid_tool = check_contract.tool_ref("git/ls-files", version="2.45.0")
    evidence = {"probe": "ok"} if has_evidence else None
    is_valid_shape = (
        status in _ORACLE_RESULT_STATUSES
        and origin in _ORACLE_ORIGINS
        and origin != "direct_tool"  # direct_tool requires verified runtime tool_id
        and not (status == "passed" and exit_code not in (None, 0))
        and not (status == "failed" and exit_code == 0)
        and not (status == "not_executed" and exit_code is not None)
        and not (status == "not_applicable" and exit_code not in (None, 0))
        and not (status == "not_applicable" and exit_code == 0 and not has_evidence)
        and not (
            status in {"passed", "failed", "advisory"}
            and (exit_code is None or not has_evidence)
        )
    )
    if not is_valid_shape:
        with pytest.raises(check_contract.CheckContractError):
            nr = check_contract.native_result(
                definition,
                source=source_ref,
                status=status,
                result_origin=origin,
                result_instance="m5-v02-inst",
                native_exit_code=exit_code,
                rule_ref=rule_ref,
                input_refs=[{"kind": "changed_path", "path": "README.md"}],
                evidence=evidence,
                tool=valid_tool,
            )
            check_contract.validate_result(nr)
        return

    nr = check_contract.native_result(
        definition,
        source=source_ref,
        status=status,
        result_origin=origin,
        result_instance="m5-v02-inst",
        native_exit_code=exit_code,
        rule_ref=rule_ref,
        input_refs=[{"kind": "changed_path", "path": "README.md"}],
        evidence=evidence,
        tool=valid_tool,
    )
    if tamper_digest:
        tampered = {**nr, "result_id": "sha256:" + "0" * 64}
        with pytest.raises(check_contract.CheckContractError):
            check_contract.validate_result(tampered)
    else:
        assert check_contract.validate_result(nr) == nr


# ---------------------------------------------------------------------------
# M4-V04: EffectiveProfile Strict Parser, Anti-Cycle & ODB+sel_cfg=None Handoff
# ---------------------------------------------------------------------------


def _sample_profile(**overrides):
    base = {
        "profile_ref": {"name": "repo.default", "version": "1"},
        "profile_revision": "rev-1",
        "approval_source": "org-governance",
        "effective_at": "2026-01-01T00:00:00Z",
        "evaluated_at": "2026-01-02T00:00:00Z",
        "context": "commit",
        "action": "commit",
        "target": "HEAD",
        "required_obligations": [
            {
                "obligation_ref": "ob.docs",
                "kind": "check",
                "check_names": ["docs"],
            }
        ],
        "declared_checks": ["docs"],
        "domain_complete": True,
        "authority_verified": True,
    }
    base.update(overrides)
    return expected_checks.build_effective_profile(**base)


@pytest.mark.parametrize(
    ("field_overrides", "expected_code"),
    [
        ({"advisory_checks": [123]}, "effective_profile_obligations_invalid"),
        ({"advisory_checks": [{"name": ""}]}, "effective_profile_obligations_invalid"),
        (
            {
                "required_obligations": [
                    {
                        "obligation_ref": "ob.docs",
                        "kind": "check",
                        "check_names": ["docs"],
                        "allow_inapplicable": "yes",
                    }
                ]
            },
            "effective_profile_obligations_invalid",
        ),
        (
            {"allowed_inapplicability": [{"bad": "unhashable"}]},
            "effective_profile_obligations_invalid",
        ),
    ],
)
def test_m4_v04_parse_effective_profile_rejects_malformed_fields(
    field_overrides, expected_code
):
    profile = _sample_profile(**field_overrides)
    with pytest.raises(expected_checks.ExpectedError) as exc_info:
        expected_checks.validate_effective_profile(profile)
    assert exc_info.value.code == expected_code


def test_m4_v04_verify_profile_authority_anti_cycle_vs_independent_approval():
    sel_rule = {
        "name": "engineering-ci.selection",
        "version": "1",
        "sha256": "sha256:" + "1" * 64,
    }
    profile = _sample_profile(governed_rules={"selection_rule_ref": sel_rule})
    # Embedded self-claim without config_policy or independent_approval is NEVER proven.
    assert (
        planning_scope.verify_profile_authority(profile, selection_rule=sel_rule)
        is False
    )
    # Independent approval matching digest & metadata proves authority cleanly.
    independent = {
        "profile_ref": profile["profile_ref"],
        "profile_revision": profile["profile_revision"],
        "approval_source": profile["approval_source"],
        "approval_digest": profile["approval_binding"]["approval_digest"],
        "declared_checks": profile["declared_checks"],
        "effective_at": profile["effective_at"],
    }
    assert (
        planning_scope.verify_profile_authority(
            profile, selection_rule=sel_rule, independent_approval=independent
        )
        is True
    )


def test_m4_v04_odb_handoff_without_selection_config_never_claims_verified(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    multi_cs = selection.changeset_multi(
        repo, [("refs/heads/main", head, "refs/heads/main", base)]
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    sel = selection.select(multi_cs, cfg, root=repo)
    plan_payload = selection.plan(
        sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )

    def _resign_snapshot(candidate: dict) -> None:
        snap = candidate["selection"]["per_ref"][0]["source_snapshot_ref"]
        body = {k: v for k, v in snap.items() if k != "snapshot_digest"}
        snap["snapshot_digest"] = planning_scope._canon_digest(body)
        candidate["expected_checks"]["per_ref"][0]["source_snapshot_ref"] = json.loads(
            json.dumps(snap)
        )

    # Counterexample A: replace source_tree_id with a valid-length wrong digest.
    wrong_tree_id = json.loads(json.dumps(plan_payload))
    wrong_tree_id["selection"]["per_ref"][0]["source_snapshot_ref"][
        "source_tree_id"
    ] = "0" * 64
    _resign_snapshot(wrong_tree_id)

    # Counterexample B: append a non-existent test module to tests_modules.
    wrong_inventory = json.loads(json.dumps(plan_payload))
    bad_modules = list(
        wrong_inventory["selection"]["per_ref"][0]["source_snapshot_ref"][
            "tests_modules"
        ]
    )
    bad_modules.append("tests.test_phantom_missing")
    wrong_inventory["selection"]["per_ref"][0]["source_snapshot_ref"][
        "tests_modules"
    ] = bad_modules
    wrong_inventory["selection"]["per_ref"][0]["source_snapshot_ref"][
        "tests_digest"
    ] = planning_scope._canon_digest(bad_modules)
    _resign_snapshot(wrong_inventory)

    # Leave the ODB readable while removing both sources of the effective model.
    config_file = repo / "ci-selection.toml"
    raw_config = config_file.read_bytes()
    config_file.unlink()
    assert _git(repo, "cat-file", "-t", f"{head}^{{tree}}").strip() == "tree"

    calls = {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 0}
    orig_observe_tree = planning_scope.observe_tree_members
    orig_materialize = git_source.materialized_tree
    orig_observe_tach = planning_scope.observe_tach_impact_graph
    orig_compare = planning_verification._observe_ref_comparison

    def spy_observe_tree(*args, **kwargs):
        calls["tree_members"] += 1
        return orig_observe_tree(*args, **kwargs)

    def spy_materialize(*args, **kwargs):
        calls["materialize"] += 1
        return orig_materialize(*args, **kwargs)

    def spy_observe_tach(*args, **kwargs):
        calls["tach_map"] += 1
        return orig_observe_tach(*args, **kwargs)

    def spy_compare(*args, **kwargs):
        calls["compare"] += 1
        return orig_compare(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "observe_tree_members", spy_observe_tree)
    monkeypatch.setattr(git_source, "materialized_tree", spy_materialize)
    monkeypatch.setattr(planning_scope, "observe_tach_impact_graph", spy_observe_tach)
    monkeypatch.setattr(planning_verification, "_observe_ref_comparison", spy_compare)

    for source_plan in (plan_payload, wrong_tree_id, wrong_inventory):
        stripped = json.loads(json.dumps(source_plan))
        stripped["inputs"]["config"].pop("normalized", None)
        handoff = planning_verification.verify_per_ref_source_handoff(
            stripped, root=repo
        )
        assert handoff["status"] == "unknown"
        assert handoff["reason"] == "selection_config_unverifiable"
        assert handoff["origin"] == "git_odb"
        assert handoff["internal_snapshot_status"] == "consistent"
        assert handoff["axes"]["tree_membership"] == "unverified"
        assert handoff["axes"]["content_binding"] == "unverified"
        assert handoff["axes"]["inventory_status"] == "unverified"
        assert handoff["axes"]["config_binding"] == "unverifiable"
        assert handoff["axes"]["git_comparison"] == "unverifiable"
        assert handoff["axes"]["projection_replay"] == "unverifiable"
        # For a pytest-targeted ref without sel_cfg, verify_plan_projection's
        # _validate_per_ref already rejects at recompute_ref_projection because
        # target input_refs cannot be reconstructed without Selection config.
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="expected_per_ref_input_mismatch",
        ):
            planning_verification.verify_plan_projection(stripped, root=repo)

    # A non-delete ref with no changed paths (allow-empty commit) passes
    # _validate_per_ref even without sel_cfg, so BOTH verify_per_ref_source_handoff
    # and verify_plan_projection reach the missing-config ODB handoff branch for
    # the genuine plan and Counterexamples A & B.
    config_file.write_bytes(raw_config)
    _git(repo, "commit", "--allow-empty", "-qm", "empty non-delete ref")
    empty_diff_head = _git(repo, "rev-parse", "HEAD").strip()
    empty_diff_cs = selection.changeset_multi(
        repo,
        [("refs/heads/empty-diff", empty_diff_head, "refs/heads/empty-diff", head)],
    )
    empty_diff_plan = selection.plan(
        selection.select(empty_diff_cs, cfg, root=repo),
        config=cfg,
        config_path=config_file,
        root=repo,
    )
    empty_diff_wrong_tree = json.loads(json.dumps(empty_diff_plan))
    empty_diff_wrong_tree["selection"]["per_ref"][0]["source_snapshot_ref"][
        "source_tree_id"
    ] = "0" * 64
    _resign_snapshot(empty_diff_wrong_tree)
    empty_diff_wrong_inv = json.loads(json.dumps(empty_diff_plan))
    empty_diff_bad_mods = list(
        empty_diff_wrong_inv["selection"]["per_ref"][0]["source_snapshot_ref"][
            "tests_modules"
        ]
    )
    empty_diff_bad_mods.append("tests.test_phantom_missing")
    empty_diff_wrong_inv["selection"]["per_ref"][0]["source_snapshot_ref"][
        "tests_modules"
    ] = empty_diff_bad_mods
    empty_diff_wrong_inv["selection"]["per_ref"][0]["source_snapshot_ref"][
        "tests_digest"
    ] = planning_scope._canon_digest(empty_diff_bad_mods)
    _resign_snapshot(empty_diff_wrong_inv)

    config_file.unlink()
    calls = {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 0}
    for source_plan in (empty_diff_plan, empty_diff_wrong_tree, empty_diff_wrong_inv):
        stripped = json.loads(json.dumps(source_plan))
        stripped["inputs"]["config"].pop("normalized", None)
        handoff = planning_verification.verify_per_ref_source_handoff(
            stripped, root=repo
        )
        projected = planning_verification.verify_plan_projection(stripped, root=repo)
        assert projected["status"] == "unknown"
        assert projected["reason"] == "selection_config_unverifiable"
        assert projected["per_ref_handoff"] == handoff
        assert handoff["status"] == "unknown"
        assert handoff["reason"] == "selection_config_unverifiable"
        assert handoff["origin"] == "git_odb"
        assert handoff["internal_snapshot_status"] == "consistent"
        assert handoff["axes"]["tree_membership"] == "unverified"
        assert handoff["axes"]["content_binding"] == "unverified"
        assert handoff["axes"]["inventory_status"] == "unverified"
        assert handoff["axes"]["config_binding"] == "unverifiable"
        assert handoff["axes"]["git_comparison"] == "unverifiable"
        assert handoff["axes"]["projection_replay"] == "unverifiable"

    # Missing-config ODB path must not trigger tree scans, materialization, Tach or Git comparison.
    assert calls == {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 0}

    # Restoring config replays cleanly for the genuine plan and rejects both counterexamples.
    config_file.write_bytes(raw_config)
    full_handoff = planning_verification.verify_per_ref_source_handoff(
        plan_payload, root=repo
    )
    full_projected = planning_verification.verify_plan_projection(
        plan_payload, root=repo
    )
    assert full_handoff["status"] == "verified"
    assert full_projected["status"] == "verified"
    for axis in (
        "tree_membership",
        "content_binding",
        "config_binding",
        "inventory_status",
        "git_comparison",
        "projection_replay",
    ):
        assert full_handoff["axes"][axis] == "verified"
        assert full_projected["per_ref_handoff"]["axes"][axis] == "verified"
    snap = plan_payload["selection"]["per_ref"][0]["source_snapshot_ref"]
    assert snap["inventory_status"] == "complete"

    for bad_plan in (wrong_tree_id, wrong_inventory):
        with pytest.raises(planning_verification.PlanVerificationError):
            planning_verification.verify_per_ref_source_handoff(bad_plan, root=repo)
        with pytest.raises(planning_verification.PlanVerificationError):
            planning_verification.verify_plan_projection(bad_plan, root=repo)


def test_h01_multi_ref_proof_axes_profile_delete_empty_mixed_and_bundle(
    tmp_path, git_tree_export, monkeypatch
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    profile = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/main",
        targets=["refs/heads/main", "refs/heads/old"],
        declared_checks=["whitespace", "forwarding", "docs", "vulture", "tach"],
    )
    profile_path = repo / "ci-effective-profile.json"
    profile_bytes = (json.dumps(profile, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    profile_path.write_bytes(profile_bytes)
    _git(repo, "add", "ci-effective-profile.json")
    _git(repo, "commit", "-qm", "add profile")
    profile_base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    cfg_path = repo / "ci-selection.toml"
    raw_cfg = cfg_path.read_bytes()
    cfg = selection.load_config(cfg_path)
    no_odb = tmp_path / "no-odb"
    no_odb.mkdir()

    # H01.2: Genuine Effective Profile unavailability (event_external file removed) ->
    # git_comparison stays verified while projection_replay degrades to unverifiable.
    ext_prof_path = tmp_path / "h01-external-profile.json"
    ext_prof_path.write_bytes(profile_bytes)
    prof_cs = selection.changeset_multi(
        repo, [("refs/heads/main", head, "refs/heads/main", profile_base)]
    )
    prof_plan = selection.plan(
        selection.select(prof_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
        effective_profile_path=ext_prof_path,
    )
    ext_prof_path.unlink()
    prof_handoff = planning_verification.verify_per_ref_source_handoff(
        prof_plan, root=repo
    )
    prof_proj = planning_verification.verify_plan_projection(prof_plan, root=repo)
    assert prof_proj["status"] == "unknown"
    assert prof_proj["reason"] == "effective_profile_unavailable"
    for res in (prof_handoff, prof_proj["per_ref_handoff"]):
        assert res["status"] == "unknown"
        assert res["reason"] == "effective_profile_unavailable"
        assert res["axes"]["tree_membership"] == "verified"
        assert res["axes"]["content_binding"] == "verified"
        assert res["axes"]["config_binding"] == "verified"
        assert res["axes"]["inventory_status"] == "verified"
        assert res["axes"]["git_comparison"] == "verified"
        assert res["axes"]["projection_replay"] == "unverifiable"
    ext_prof_path.write_bytes(profile_bytes)
    prof_restored = planning_verification.verify_plan_projection(prof_plan, root=repo)
    assert prof_restored["status"] == "verified"
    assert prof_restored["per_ref_handoff"]["axes"]["projection_replay"] == "verified"

    # Repo-local ODB multi-ref remains verified even when working checkout deletes its copy.
    repo_prof_plan = selection.plan(
        selection.select(prof_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
        effective_profile_path=profile_path,
    )
    profile_path.unlink()
    repo_prof_ver = planning_verification.verify_plan_projection(
        repo_prof_plan, root=repo
    )
    assert repo_prof_ver["status"] == "verified"
    assert repo_prof_ver["per_ref_handoff"]["axes"]["projection_replay"] == "verified"
    profile_path.write_bytes(profile_bytes)

    # H01.3 / H01.4 / H01.6: delete-only under ODB (with/without config), non-ODB, and CI Bundle reader.
    delete_cs = selection.changeset_multi(
        repo, [("refs/heads/old", "0" * 40, "refs/heads/old", head)]
    )
    delete_plan = selection.plan(
        selection.select(delete_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
    )

    calls = {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 0}
    orig_observe_tree = planning_scope.observe_tree_members
    orig_materialize = git_source.materialized_tree
    orig_observe_tach = planning_scope.observe_tach_impact_graph
    orig_compare = planning_verification._observe_ref_comparison

    def spy_tree(*args, **kwargs):
        calls["tree_members"] += 1
        return orig_observe_tree(*args, **kwargs)

    def spy_mat(*args, **kwargs):
        calls["materialize"] += 1
        return orig_materialize(*args, **kwargs)

    def spy_tach(*args, **kwargs):
        calls["tach_map"] += 1
        return orig_observe_tach(*args, **kwargs)

    def spy_cmp(*args, **kwargs):
        calls["compare"] += 1
        return orig_compare(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "observe_tree_members", spy_tree)
    monkeypatch.setattr(git_source, "materialized_tree", spy_mat)
    monkeypatch.setattr(planning_scope, "observe_tach_impact_graph", spy_tach)
    monkeypatch.setattr(planning_verification, "_observe_ref_comparison", spy_cmp)

    # ODB delete-only with config: 4 source axes ref_deleted, real git_comparison & projection_replay verified.
    del_odb_handoff = planning_verification.verify_per_ref_source_handoff(
        delete_plan, root=repo
    )
    assert calls["compare"] == 1
    calls["compare"] = 0
    del_odb_proj = planning_verification.verify_plan_projection(delete_plan, root=repo)
    assert calls == {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 1}
    assert del_odb_proj["status"] == "verified"
    assert del_odb_proj["per_ref_handoff"] == del_odb_handoff
    for axis in (
        "tree_membership",
        "content_binding",
        "config_binding",
        "inventory_status",
    ):
        assert del_odb_handoff["axes"][axis] == "ref_deleted"
    assert del_odb_handoff["axes"]["git_comparison"] == "verified"
    assert del_odb_handoff["axes"]["projection_replay"] == "verified"

    # ODB delete-only without config: runs real Git comparison once, aggregate replay stays unverifiable.
    stripped_delete = json.loads(json.dumps(delete_plan))
    stripped_delete["inputs"]["config"].pop("normalized", None)
    cfg_path.unlink()
    calls["compare"] = 0
    del_nocfg_handoff = planning_verification.verify_per_ref_source_handoff(
        stripped_delete, root=repo
    )
    assert calls["compare"] == 1
    calls["compare"] = 0
    del_nocfg_proj = planning_verification.verify_plan_projection(
        stripped_delete, root=repo
    )
    assert calls == {"tree_members": 0, "materialize": 0, "tach_map": 0, "compare": 1}
    assert del_nocfg_proj["status"] == "unknown"
    assert del_nocfg_proj["reason"] == "selection_config_unverifiable"
    assert del_nocfg_proj["per_ref_handoff"] == del_nocfg_handoff
    assert del_nocfg_handoff["status"] == "unknown"
    assert del_nocfg_handoff["reason"] == "selection_config_unverifiable"
    for axis in (
        "tree_membership",
        "content_binding",
        "config_binding",
        "inventory_status",
    ):
        assert del_nocfg_handoff["axes"][axis] == "ref_deleted"
    assert del_nocfg_handoff["axes"]["git_comparison"] == "verified"
    assert del_nocfg_handoff["axes"]["projection_replay"] == "unverifiable"

    # Tampering raw_after on ODB delete-only without config is caught by _observe_ref_comparison.
    forged_del = json.loads(json.dumps(stripped_delete))
    forged_del["git"]["references"][0]["raw_after"] = head
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="expected_per_ref_comparison_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(forged_del, root=repo)

    # Non-ODB delete-only without config remains unknown (monotone with ODB without config).
    del_non_odb_nocfg_handoff = planning_verification.verify_per_ref_source_handoff(
        stripped_delete, root=no_odb
    )
    del_non_odb_nocfg_proj = planning_verification.verify_plan_projection(
        stripped_delete, root=no_odb
    )
    assert del_non_odb_nocfg_proj["status"] == "unknown"
    assert del_non_odb_nocfg_proj["reason"] == "selection_config_unverifiable"
    assert del_non_odb_nocfg_proj["per_ref_handoff"] == del_non_odb_nocfg_handoff
    assert del_non_odb_nocfg_handoff["origin"] == "ref_deleted_only"
    assert del_non_odb_nocfg_handoff["axes"]["git_comparison"] == "unverifiable"
    assert del_non_odb_nocfg_handoff["axes"]["projection_replay"] == "unverifiable"

    cfg_path.write_bytes(raw_cfg)

    # Non-ODB delete-only with config: source handoff preserves ref_deleted_only; plan projection degrades via L2759.
    del_non_odb_handoff = planning_verification.verify_per_ref_source_handoff(
        delete_plan, root=no_odb
    )
    del_non_odb_proj = planning_verification.verify_plan_projection(
        delete_plan, root=no_odb
    )
    assert del_non_odb_handoff["status"] == "verified"
    assert del_non_odb_handoff["origin"] == "ref_deleted_only"
    assert del_non_odb_handoff["internal_snapshot_status"] == "consistent"
    for axis in (
        "tree_membership",
        "content_binding",
        "config_binding",
        "inventory_status",
    ):
        assert del_non_odb_handoff["axes"][axis] == "ref_deleted"
    assert del_non_odb_handoff["axes"]["git_comparison"] == "unverifiable"
    assert del_non_odb_handoff["axes"]["projection_replay"] == "unverifiable"
    assert del_non_odb_proj["status"] == "unverifiable"
    assert del_non_odb_proj["reason"] == "per_ref_comparison_unverifiable"
    assert del_non_odb_proj["per_ref_handoff"] == del_non_odb_handoff

    # CI Bundle reader comparison on the delete-only multi-ref Plan (ODB vs non-ODB).
    bundle_dir = tmp_path / "delete-bundle"
    cli_dispatch.compose_ci_plan(
        repo,
        delete_cs,
        event="push",
        bundle_dir=bundle_dir,
        run_id="193",
        run_attempt="1",
    )
    bundle_odb = cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)
    assert bundle_odb["plan_verification"]["status"] == "verified"
    assert (
        bundle_odb["plan_verification"]["per_ref_handoff"]["axes"]["tree_membership"]
        == "ref_deleted"
    )
    assert (
        bundle_odb["plan_verification"]["per_ref_handoff"]["axes"]["git_comparison"]
        == "verified"
    )
    bundle_non_odb = cli_dispatch.read_ci_plan_bundle(bundle_dir, root=no_odb)
    assert bundle_non_odb["plan_verification"]["status"] == "unverifiable"
    assert (
        bundle_non_odb["plan_verification"]["reason"]
        == "per_ref_comparison_unverifiable"
    )
    assert bundle_non_odb["plan_verification"]["per_ref_handoff"] == del_non_odb_handoff

    # H01.5: Empty multi-ref obeys git_source multi_ref_incomplete contract.
    empty_cs = selection.changeset_multi(repo, [])
    assert empty_cs.complete is False
    assert empty_cs.error == "multi_ref_incomplete"
    empty_producer_plan = selection.plan(
        selection.select(empty_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
    )
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="expected_per_ref_source_unverifiable",
    ):
        planning_verification.verify_per_ref_source_handoff(
            empty_producer_plan, root=repo
        )
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="expected_per_ref_mismatch",
    ):
        planning_verification.verify_plan_projection(empty_producer_plan, root=repo)

    forged_empty = json.loads(json.dumps(empty_producer_plan))
    forged_empty["git"]["references"] = []
    forged_empty["selection"]["per_ref"] = []
    forged_empty["expected_checks"]["per_ref"] = []
    for target_root in (repo, no_odb):
        empty_handoff = planning_verification.verify_per_ref_source_handoff(
            forged_empty, root=target_root
        )
        empty_proj = planning_verification.verify_plan_projection(
            forged_empty, root=target_root
        )
        assert empty_handoff["status"] == "unknown"
        assert empty_handoff["reason"] == "multi_ref_incomplete"
        assert empty_handoff["origin"] is None
        assert empty_handoff["internal_snapshot_status"] == "not_applicable"
        for axis in (
            "tree_membership",
            "content_binding",
            "config_binding",
            "inventory_status",
            "git_comparison",
            "projection_replay",
        ):
            assert empty_handoff["axes"][axis] == "unverifiable"
        assert empty_proj["status"] == "unknown"
        assert empty_proj["reason"] == "multi_ref_incomplete"
        assert empty_proj["per_ref_handoff"] == empty_handoff

    # Mixed delete + non-delete ref & materialized Source partial proof preservation.
    mixed_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/main", head, "refs/heads/main", base),
            ("refs/heads/old", "0" * 40, "refs/heads/old", head),
        ],
    )
    mixed_plan = selection.plan(
        selection.select(mixed_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
    )
    mixed_odb = planning_verification.verify_plan_projection(mixed_plan, root=repo)
    assert mixed_odb["status"] == "verified"
    assert mixed_odb["per_ref_handoff"]["axes"]["tree_membership"] == "verified"
    assert mixed_odb["per_ref_handoff"]["axes"]["git_comparison"] == "verified"

    mixed_nocfg = json.loads(json.dumps(mixed_plan))
    mixed_nocfg["inputs"]["config"].pop("normalized", None)
    cfg_path.unlink()
    mixed_nocfg_handoff = planning_verification.verify_per_ref_source_handoff(
        mixed_nocfg, root=repo
    )
    cfg_path.write_bytes(raw_cfg)
    assert mixed_nocfg_handoff["status"] == "unknown"
    assert mixed_nocfg_handoff["reason"] == "selection_config_unverifiable"
    assert mixed_nocfg_handoff["verified_refs"] == [1]
    assert len(mixed_nocfg_handoff["missing_refs"]) == 1
    assert mixed_nocfg_handoff["axes"]["tree_membership"] == "unverified"
    assert mixed_nocfg_handoff["axes"]["content_binding"] == "unverified"
    assert mixed_nocfg_handoff["axes"]["inventory_status"] == "unverified"

    mat_tree = mixed_cs.references[0]["tree"]
    mat_dir = git_tree_export(repo, mat_tree, tmp_path / "mat_mixed", autocrlf="false")
    mixed_mat_handoff = planning_verification.verify_per_ref_source_handoff(
        mixed_plan, root=no_odb, materialized_sources={mat_tree: mat_dir}
    )
    mixed_mat_proj = planning_verification.verify_plan_projection(
        mixed_plan, root=no_odb, materialized_sources={mat_tree: mat_dir}
    )
    assert mixed_mat_handoff["status"] == "verified"
    assert mixed_mat_handoff["origin"] == "materialized_source_tree"
    assert mixed_mat_handoff["verified_refs"] == [0, 1]
    for axis in (
        "tree_membership",
        "content_binding",
        "config_binding",
        "inventory_status",
    ):
        assert mixed_mat_handoff["axes"][axis] == "verified"
    assert mixed_mat_handoff["axes"]["git_comparison"] == "unverifiable"
    assert mixed_mat_handoff["axes"]["projection_replay"] == "declared_changes"
    assert mixed_mat_proj["status"] == "unverifiable"
    assert mixed_mat_proj["reason"] == "per_ref_comparison_unverifiable"
    assert mixed_mat_proj["per_ref_handoff"] == mixed_mat_handoff


# ---------------------------------------------------------------------------
# M4-V05 / IP05.C4: Canonical Tuple NodeKey & graphlib.TopologicalSorter
# ---------------------------------------------------------------------------


def test_m4_v05_dag_contract_canonical_tuple_node_key_and_cycle_check():
    tests_key = dependency_contract.node_key({"kind": "tests"})
    check_key = dependency_contract.node_key({"kind": "check", "name": "tests"})
    assert tests_key == ("tests",)
    assert check_key == ("check", "tests")
    assert tests_key != check_key
    assert dependency_contract.consumer_ref_from_key(tests_key) == {"kind": "tests"}
    assert dependency_contract.consumer_ref_from_key(check_key) == {
        "kind": "check",
        "name": "tests",
    }

    # Acyclic ordering via graphlib.TopologicalSorter
    order = dependency_contract.check_cycles(
        [
            (("prerequisite_action", "build"), ("check", "docs")),
            (("check", "docs"), ("tests",)),
        ]
    )
    assert order.index(("prerequisite_action", "build")) < order.index(
        ("check", "docs")
    )
    assert order.index(("check", "docs")) < order.index(("tests",))

    # Cycle detection via graphlib.TopologicalSorter
    with pytest.raises(dependency_contract.DependencyContractError) as exc_info:
        dependency_contract.check_cycles(
            [
                (("check", "a"), ("check", "b")),
                (("check", "b"), ("check", "a")),
            ]
        )
    assert exc_info.value.code == "dependency_cycle_detected"

    # Data edge with requires_pass=False satisfies when output is verified
    satisfied, reason, closure = dependency_contract.evaluate_edge(
        {
            "dependency_kind": "data",
            "requires_pass": False,
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "output_ref": {"path": "generated.txt", "kind": "file"},
        },
        {"status": "failed", "exit_code": 1},
        artifact_root="/tmp/artifacts",
        verify_artifact_output_fn=lambda _root, out_ref: {
            "ok": True,
            "reason": None,
            "sha256": "a" * 64,
            "files": [out_ref["path"]],
            "file_digests": {out_ref["path"]: "a" * 64},
            "materialized_objects": [],
        },
    )
    assert satisfied is True
    assert reason is None
    assert closure is not None and closure["verified"] is True

    # pre_execution_pass edge with failed producer blocks consumer
    satisfied_pass, reason_pass, _ = dependency_contract.evaluate_edge(
        {
            "dependency_kind": "pre_execution_pass",
            "requires_pass": True,
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "output_ref": None,
        },
        {"status": "failed", "exit_code": 1},
    )
    assert satisfied_pass is False
    assert reason_pass == "pre_execution_prerequisite_failed"


@pytest.mark.parametrize(
    ("producer", "consumer", "kind", "output"),
    [
        ("check", "tests", "data", "out.txt"),
        ("prerequisite_action", "tests", "data", "../escape.txt"),
        ("check", "check", "pre_execution_pass", None),
    ],
    ids=["check-data", "escaping-output", "self-loop"],
)
def test_dependency_parser_rejects_invalid_config_edges(
    tmp_path, producer, consumer, kind, output
):
    raw = f"""
schema_version = 1
[[dependency_edges]]
producer_ref = {{ kind = "{producer}", name = "docs" }}
consumer_ref = {{ kind = "{consumer}"{', name = "docs"' if consumer == "check" else ""} }}
dependency_kind = "{kind}"
"""
    if output is not None:
        raw += f'output_ref = {{ kind = "file", path = "{output}" }}\n'
    with pytest.raises(
        dependency_contract.DependencyContractError, match="dependency_edges_invalid"
    ):
        dependency_contract.parse_edges(tomllib.loads(raw)["dependency_edges"])
    config = tmp_path / "ci-selection.toml"
    config.write_text(raw, encoding="utf-8")
    with pytest.raises(selection.SelectionError, match="dependency_edges_invalid"):
        selection.load_config(config)


# ---------------------------------------------------------------------------
# M4-V06 / IP05.C2 / IP02.C1: Tach Reverse Closure, Same Graph Identity & Plan Bundle
# ---------------------------------------------------------------------------


def test_m4_v06_tach_native_map_closure_and_shared_graph_identity(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    # Add a third module whose reverse edge is discovered via native tach map
    (repo / "src" / "pkg" / "extra.py").write_text(
        "from pkg.core import VALUE\n", encoding="utf-8"
    )
    (repo / "tests" / "test_extra.py").write_text(
        "def test_e(): assert True\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n'
        "[[modules]]\n"
        'path = "pkg.extra"\n'
        "depends_on = []\n",
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n'
        '"pkg.extra" = ["tests.test_extra"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add extra")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 99\n", encoding="utf-8")

    def fake_tach_runner(argv, cwd):
        tail = _tach_argv_tail(argv)
        if tail == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        assert tail == ["map", "--direction", "dependents", "-o", "-"]
        # Simulate Windows-style backslash output from real tach==0.35.3
        payload = {
            r"src\pkg\core.py": [r"src\pkg\app.py", r"src\pkg\extra.py"],
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head="HEAD", mode="worktree")
    sel = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_runner=fake_tach_runner
    )
    assert sel.impact_graph is not None
    assert sel.impact_graph.status == "native_tach"
    assert sel.impact_graph.tool_version == "0.35.3"
    assert sel.impact_graph.file_graph_digest is not None
    assert sel.impact_graph.native_stdout_sha256 is not None
    assert sel.tests == ("tests.test_app", "tests.test_core", "tests.test_extra")

    # Prove selection.plan() reuses sel.impact_graph WITHOUT re-observing tach.toml!
    observe_calls = []
    real_observe = planning_scope.observe_tach_impact_graph

    def spy_observe(*args, **kwargs):
        observe_calls.append((args, kwargs))
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "observe_tach_impact_graph", spy_observe)
    plan_payload = selection.plan(
        sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    assert observe_calls == []
    assert plan_payload["inputs"]["tach"]["graph_status"] == "native_tach"
    assert (
        plan_payload["inputs"]["tach"]["graph_digest"] == sel.impact_graph.graph_digest
    )
    assert (
        plan_payload["inputs"]["tach"]["file_graph_digest"]
        == sel.impact_graph.file_graph_digest
    )
    assert plan_payload["inputs"]["tach"]["tool_version"] == "0.35.3"
    assert plan_payload["generator"]["tach_sha256"] == sel.impact_graph.tach_sha256
    plan_contract.validate(plan_payload, root=repo, tach_runner=fake_tach_runner)


def test_ip02_c1_compose_and_read_ci_plan_bundle_and_tamper_refusal(tmp_path):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    bundle_dir = tmp_path / "bundle"
    gh_out = tmp_path / "github_output.txt"
    app_out = tmp_path / "ci-applicability.json"

    rc = cli.main(
        [
            "ci-applicability",
            "--root",
            str(repo),
            "--event",
            "pull_request",
            "--base",
            base,
            "--head",
            head,
            "--output",
            str(app_out),
            "--plan-bundle-dir",
            str(bundle_dir),
            "--run-id",
            "12345",
            "--run-attempt",
            "1",
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0
    gh_kv = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert gh_kv["plan_mode"] == "selected"
    assert gh_kv["plan_sha256"].startswith("sha256:")

    verified = cli_dispatch.read_ci_plan_bundle(
        bundle_dir, expected_plan_sha256=gh_kv["plan_sha256"], root=repo
    )
    assert verified["plan_mode"] == "selected"
    assert verified["plan_sha256"] == gh_kv["plan_sha256"]
    assert verified["plan"]["selection"]["tests"] == [
        "tests.test_app",
        "tests.test_core",
    ]
    assert verified["manifest"]["run_id"] == "12345"
    assert verified["manifest"]["run_attempt"] == "1"

    # Tampering plan.json must fail closed with digest mismatch.
    plan_file = bundle_dir / cli_dispatch.PLAN_FILENAME
    raw_sha = "sha256:" + hashlib.sha256(plan_file.read_bytes()).hexdigest()
    assert raw_sha == gh_kv["plan_sha256"]
    plan_file.write_text(plan_file.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(cli_dispatch.DispatchError) as exc_info:
        cli_dispatch.read_ci_plan_bundle(
            bundle_dir, expected_plan_sha256=gh_kv["plan_sha256"], root=repo
        )
    assert exc_info.value.code == "plan_bundle_digest_mismatch"

    # Verify ci.yml change-applicability exposes plan bundle outputs without --config.
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert (
        "plan_artifact_id: ${{ steps.decide.outcome == 'success' && "
        "steps.plan_bundle.outputs.artifact-id || '' }}"
    ) in workflow
    assert "plan_sha256: ${{ steps.decide.outputs.plan_sha256 }}" in workflow
    assert "plan_mode: ${{ steps.decide.outputs.plan_mode }}" in workflow
    assert "--plan-bundle-dir" in workflow
    assert "--config" not in workflow
    assert (
        "src/engineering_ci/cli/dispatch.py" in ci_check_inputs.SELF_VERIFICATION_FILES
    )


# ---------------------------------------------------------------------------
# M5-V02 / IP12.C1 / V8: Check Contract, Native Adapters & Deptry Fail-Closed
# ---------------------------------------------------------------------------


def test_m5_v02_check_definition_tool_resolution_and_native_adapters(tmp_path):
    # Reject bool/float/unregistered versions
    for bad_ver in (True, 1.0, 999):
        with pytest.raises(check_contract.CheckContractError):
            check_contract.parse_check_definition("docs", version=bad_ver)

    defn_v1 = check_contract.parse_check_definition("docs", version=1)
    assert defn_v1.check_id == "eci/hygiene/docs"
    defn = check_contract.parse_check_definition("docs")
    assert defn.tool_requirements

    # Explicit unknown access_id must NOT fall back to alternatives[0]
    resolution = check_contract.resolve_observed_tool(
        defn,
        {"access_id": "nonexistent_tool", "version": "1.0.0"},
        requirement=defn.tool_requirements[0],
    )
    assert resolution.status == "unknown_access"
    assert resolution.tool is None
    assert resolution.reason == "observed_tool_access_unknown"

    # Native check adapters
    cs = git_source.ChangeSet(
        root=tmp_path,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit="a" * 40,
        head_commit="b" * 40,
        tree="c" * 40,
        paths=("README.md", "docs/a.md"),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
        deleted_paths=("docs/old.md",),
        deleted_paths_resolved=True,
    )
    check_input = native_checks.resolve_native_check_input(
        "docs",
        cs,
        root=tmp_path,
        definition_version=1,
        require_registered=True,
    )
    assert check_input.check_id == "eci/hygiene/docs"
    assert check_input.changed_paths == ("README.md", "docs/a.md")
    reduced = native_checks.reduce_native_diagnostics(
        "docs",
        exit_code=1,
        findings=[{"code": f"W{i}", "message": f"msg {i}"} for i in range(4)],
    )
    assert reduced.outcome == "findings"
    assert len(reduced.findings) == 4
    reduced_malformed = native_checks.reduce_native_diagnostics(
        "docs",
        exit_code=0,
        findings=[],
        malformed=True,
        reason="docs_report_malformed",
    )
    assert reduced_malformed.outcome == "failure"
    assert reduced_malformed.malformed is True
    assert reduced_malformed.reason == "docs_report_malformed"
    # N1: POSIX signal termination return codes remain first-class native facts.
    reduced_signal = native_checks.reduce_native_diagnostics(
        "docs",
        exit_code=-15,
        findings=[],
        failure_reason="docs_terminated",
    )
    assert reduced_signal.outcome == "failure"
    assert reduced_signal.exit_code == -15
    assert reduced_signal.reason == "docs_terminated"
    with pytest.raises(ValueError, match="native_exit_code_invalid"):
        native_checks.reduce_native_diagnostics("docs", exit_code=True)  # type: ignore[arg-type]


def test_ip12_c1_execution_native_results_preserves_facts_on_unknown_access_id():
    defn = check_contract.parse_check_definition("docs")
    assert defn.tool_requirements
    source = check_contract.source_ref("commit", head_commit="a" * 40)
    rule = {"name": "docs", "version": "1", "sha256": "sha256:" + "1" * 64}
    results = execution._native_results(
        defn,
        {
            "status": "failed",
            "exit_code": 1,
            "access_id": "nonexistent_tool",
            "tool_version": "9.9.9",
            "reason": "broken_link",
        },
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="run-1",
        index=0,
    )
    assert len(results) == 1
    result = results[0]
    assert result["status"] == "failed"
    assert result["native_exit_code"] == 1
    assert result["tool"] is None
    assert result["evidence"]["tool_resolution_error"] == "observed_tool_access_unknown"
    assert result["evidence"]["observed_access_id"] == "nonexistent_tool"


def test_m4_v03_verify_report_records_plan_check_scope_conflict():
    from engineering_ci import verify_report

    conflicts: list[dict] = []
    plan_payload = {
        "check_scope": [{"name": "docs", "status": "selected", "mode": "changed"}],
        "selection": {
            "checks": ["docs"],
            "check_scope": [{"name": "docs", "status": "selected", "mode": "full"}],
        },
    }
    verify_report._verify_plan_report_correspondence(
        plan_payload,
        {},
        internal_conflicts=conflicts,
    )
    assert any(item.get("reason") == "plan_check_scope_conflict" for item in conflicts)


def test_v8_dagger_deptry_malformed_and_empty_fail_closed():
    mod_path = ROOT / ".dagger" / "src" / "engineering_ci_module" / "python_static.py"
    spec = importlib.util.spec_from_file_location("_test_python_static_v8", mod_path)
    assert spec is not None and spec.loader is not None
    ps = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ps
    try:
        spec.loader.exec_module(ps)
    finally:
        sys.modules.pop(spec.name, None)

    # 1. Malformed JSON / non-list payload with exit 0 -> must fail closed, never pass!
    bad_payload = {"unexpected": "object"}
    findings_bad, lim_bad, _ = ps._deptry_facts(bad_payload)
    assert findings_bad == []
    assert any("JSON list" in item for item in lim_bad)
    assert ps._classify_deptry(0, findings_bad, bad_payload, lim_bad) == (
        "failure",
        "deptry_report_unavailable",
    )

    # 2. rc=0 with non-empty findings -> contradictory, fail closed!
    valid_finding = [
        {
            "error": {"code": "DEP001", "message": "missing"},
            "module": "foo",
            "location": {"file": "a.py", "line": 1},
        }
    ]
    findings_rc0, lim_rc0, _ = ps._deptry_facts(valid_finding)
    assert len(findings_rc0) == 1
    assert ps._classify_deptry(0, findings_rc0, valid_finding, lim_rc0) == (
        "failure",
        "deptry_report_unavailable",
    )

    # 3. rc=1 with [] (empty findings) -> fail closed!
    empty_payload: list = []
    findings_empty, lim_empty, _ = ps._deptry_facts(empty_payload)
    assert ps._classify_deptry(1, findings_empty, empty_payload, lim_empty) == (
        "failure",
        "deptry_report_unavailable",
    )

    # 4. Non-dict element in JSON list -> fail closed!
    nd_payload = ["not-a-dict"]
    findings_nd, lim_nd, _ = ps._deptry_facts(nd_payload)
    assert findings_nd == []
    assert lim_nd
    assert ps._classify_deptry(1, findings_nd, nd_payload, lim_nd) == (
        "failure",
        "deptry_report_unavailable",
    )

    # 5. Missing report (None) with rc=1 -> execution error (fail closed)!
    assert ps._classify_deptry(1, [], None, []) == (
        "failure",
        "deptry_execution_error",
    )


# ---------------------------------------------------------------------------
# Multi-Ref R1-R2: Single Evaluation Reuse Across select() and plan()
# ---------------------------------------------------------------------------


def test_r1_r2_multi_ref_select_then_plan_does_not_reselect_refs(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref1")
    head1 = _git(repo, "rev-parse", "HEAD").strip()

    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/a", head1, "refs/heads/a", base),
            ("refs/heads/b", head1, "refs/heads/b", base),
        ],
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    sel = selection.select(multi_cs, cfg, root=repo)
    assert len(sel.per_ref_selections) == 2

    select_calls = []
    real_select = planning_scope.select

    def spy_select(*args, **kwargs):
        select_calls.append((args, kwargs))
        return real_select(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "select", spy_select)
    plan_payload = selection.plan(
        sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    # plan() must reuse sel.per_ref_selections with ZERO extra select() calls!
    assert select_calls == []
    assert len(plan_payload["selection"]["per_ref"]) == 2
    assert len(plan_payload["expected_checks"]["per_ref"]) == 2
    plan_contract.validate(plan_payload, root=repo)


# ---------------------------------------------------------------------------
# PR #193 Review-Closure Counterexamples: Groups A, B, C, E, F, F06 & P3
# ---------------------------------------------------------------------------


def _tach_argv_tail(argv: list[str] | tuple[str, ...]) -> list[str]:
    """Accept either bare ``tach`` or locked ``uvx --from tach==0.35.3 tach`` argv."""
    items = [str(part) for part in argv]
    if items and Path(items[0]).name in {"uvx", "uvx.exe"}:
        assert items[1:4] == [
            "--from",
            f"tach=={planning_scope.LOCKED_TACH_VERSION}",
            "tach",
        ]
        return items[4:]
    return items[1:]


def _make_tach_runner(file_map_by_marker: dict[str, dict[str, list[str]]]):
    """Fake tach runner reading the materialized cwd to prove Tree vs live checkout."""

    def runner(argv, cwd):
        tail = _tach_argv_tail(argv)
        if tail == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        assert tail == ["map", "--direction", "dependents", "-o", "-"]
        marker = (Path(cwd) / "marker.txt").read_text(encoding="utf-8").strip()
        payload = file_map_by_marker[marker]
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    return runner


@pytest.mark.parametrize(
    ("map_exits", "decision", "graph"),
    [
        ((17, 0), "escalated", "native_tach_failed"),
        ((17, 18), "escalated", "native_tach_failed"),
        ((0, 0), "targeted", "native_tach"),
    ],
    ids=["failure-then-success", "failure-then-failure", "stable-success"],
)
def test_per_ref_snapshot_keeps_the_decision_graph(
    tmp_path, git_tree_export, map_exits, decision, graph
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src/pkg/core.py").write_text("VALUE = 8\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref change")
    head = _git(repo, "rev-parse", "HEAD").strip()
    changes = selection.changeset_multi(
        repo, [("refs/heads/main", head, "refs/heads/main", base)]
    )
    cfg_path = repo / "ci-selection.toml"
    cfg = selection.load_config(cfg_path)
    maps = []

    def runner(argv, cwd):
        if _tach_argv_tail(argv) == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        code = map_exits[len(maps)]
        maps.append(code)
        return subprocess.CompletedProcess(
            argv, code, '{"src/pkg/core.py":["src/pkg/app.py"]}', ""
        )

    chosen = selection.select(
        changes, cfg, root=repo, use_native_tach=True, tach_runner=runner
    )
    plan = selection.plan(
        chosen,
        config=cfg,
        config_path=cfg_path,
        root=repo,
        use_native_tach=True,
        tach_runner=runner,
    )
    ref = plan["selection"]["per_ref"][0]
    assert ref["status"] == decision
    assert ref["source_snapshot_ref"]["tach_graph_status"] == graph
    if decision == "escalated":
        assert ref["escalation_reason"].endswith("tach_map_exit_17")
    assert maps == [map_exits[0]]

    maps.clear()
    assert (
        planning_verification.verify_plan_projection(
            plan, root=repo, tach_runner=runner
        )["status"]
        == "verified"
    )
    assert maps == [map_exits[0]]

    maps.clear()
    plan["git"]["repo_root"] = str(tmp_path / "no-odb")
    tree = changes.references[0]["tree"]
    exported = git_tree_export(repo, tree, tmp_path / "export", autocrlf="false")
    handoff = planning_verification.verify_per_ref_source_handoff(
        plan, materialized_sources={tree: exported}, tach_runner=runner
    )
    assert handoff["axes"]["projection_replay"] == "declared_changes"
    assert maps == [map_exits[0]]


def test_group_a_native_tach_observes_git_tree_not_live_worktree_and_binds_file_graph(
    tmp_path,
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "extra.py").write_text(
        "from pkg.core import VALUE\n", encoding="utf-8"
    )
    (repo / "tests" / "test_extra.py").write_text(
        "def test_extra(): assert True\n", encoding="utf-8"
    )
    (repo / "marker.txt").write_text("commit_v1\n", encoding="utf-8")
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n'
        "[[modules]]\n"
        'path = "pkg.extra"\n'
        "depends_on = []\n",
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n'
        '"pkg.extra" = ["tests.test_extra"]\n'
        "[[non_code_rules]]\n"
        'exact = "résource.txt"\n'
        'tests = ["tests.test_core"]\n'
        'reason = "core fixture"\n'
        "[[dependency_edges]]\n"
        'producer_ref = {kind = "check", name = "whitespace"}\n'
        'consumer_ref = {kind = "tests"}\n'
        'dependency_kind = "pre_execution_pass"\n'
        "[prerequisite_actions.prepare]\n"
        'type = "command"\nargv = ["python", "-c", "print(1)"]\n'
        "[[dependency_edges]]\n"
        'producer_ref = {kind = "prerequisite_action", name = "prepare"}\n'
        'consumer_ref = {kind = "tests"}\n'
        'dependency_kind = "data"\nrequires_pass = false\n'
        'output_ref = {kind = "file", path = "tests/generated.txt"}\n'
        "[[dependency_edges]]\n"
        'producer_ref = {kind = "prerequisite_action", name = "prepare"}\n'
        'consumer_ref = {kind = "execution_report", name = "artifacts"}\n'
        'dependency_kind = "data"\nrequires_pass = false\n'
        'output_ref = {kind = "file", path = "tests/report.txt"}\n',
        encoding="utf-8",
    )
    override = repo / "hygiene-override.toml"
    override.write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "setup v1")
    base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "résource.txt").write_text("fixture\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    # Mutate live worktree drastically (uncommitted!) to prove commit snapshot
    # runs native tach on materialized Git Tree, NOT live worktree.
    (repo / "marker.txt").write_text("live_mutated\n", encoding="utf-8")
    (repo / "tests" / "test_live_only.py").write_text(
        "def test_live(): assert True\n", encoding="utf-8"
    )

    runner = _make_tach_runner(
        {
            "commit_v1": {
                "src/pkg/core.py": ["src/pkg/app.py", "src/pkg/extra.py"],
            },
            "live_mutated": {
                "src/pkg/core.py": [],
            },
        }
    )

    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    sel = selection.select(cs, cfg, root=repo, use_native_tach=True, tach_runner=runner)
    assert sel.impact_graph is not None
    assert sel.impact_graph.status == "native_tach"
    assert sel.impact_graph.source_origin == "git_materialized_tree"
    assert sel.impact_graph.tree == cs.execution_tree
    assert sel.tests == ("tests.test_app", "tests.test_core", "tests.test_extra")

    plan_payload = selection.plan(
        sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        hygiene_config_path=override,
        use_native_tach=True,
        tach_runner=runner,
    )
    # Inventory must come from GitMembers of commit tree (not test_live_only!).
    assert "tests.test_live_only" not in plan_payload["inputs"]["tach"]["all_tests"]
    assert plan_payload["inputs"]["tach"]["graph_status"] == "native_tach"
    assert plan_payload["inputs"]["tach"]["source_origin"] == "git_materialized_tree"
    plan_contract.validate(plan_payload, root=repo, tach_runner=runner)
    unproven = planning_verification.verify_plan_projection(plan_payload)
    assert unproven["status"] == "unverifiable"
    assert unproven["tach_graph_verification"]["status"] == "unverifiable"
    proven = planning_verification.verify_plan_projection(
        plan_payload, root=repo, tach_runner=runner
    )
    assert proven["status"] == "verified"
    assert proven["tach_graph_verification"]["status"] == "verified"

    scope_only = json.loads(json.dumps(plan_payload))
    del scope_only["expected_checks"]
    assert (
        planning_verification.verify_plan_projection(
            scope_only,
            root=repo,
            tach_runner=runner,
        )["status"]
        == "verified"
    )
    for kind in ("pre_execution_pass", "data"):
        omitted = json.loads(json.dumps(plan_payload))
        edges = omitted["dependency_contract"]["edges"]
        missing = next(
            e
            for e in edges
            if e["consumer_ref"]["kind"] == "tests" and e["dependency_kind"] == kind
        )
        edges.remove(missing)
        with pytest.raises(
            plan_contract.PlanError, match="dependency_activation_mismatch"
        ):
            plan_contract.validate(omitted, root=repo, tach_runner=runner)
        if kind == "pre_execution_pass":
            omitted["selection"]["escalated"] = True
            with pytest.raises(
                plan_contract.PlanError, match="tach_selection_mismatch"
            ):
                plan_contract.validate(omitted, root=repo, tach_runner=runner)

    rebound = json.loads(json.dumps(plan_payload))
    rebound["selection"]["src_root"] = "alternate"
    with pytest.raises(
        plan_contract.PlanError, match="decision_consumer_config_mismatch"
    ):
        plan_contract.validate(rebound, root=repo, tach_runner=runner)
    partial_config = json.loads(json.dumps(plan_payload))
    del partial_config["inputs"]["config"]["normalized"]
    assert (
        planning_verification.verify_plan_projection(
            partial_config, root=repo, tach_runner=runner
        )["status"]
        == "verified"
    )
    for field, value in (
        ("src_root", "alternate"),
        ("tests_dir", "other"),
        ("framework", "unittest"),
        ("coverage_required", True),
        ("code_prefixes", ["other/"]),
        ("source_prefixes", ["other/"]),
        ("weaver_prefixes", {"weaver_semantic_conventions": ["other/"]}),
    ):
        mismatched = {
            **partial_config,
            "selection": {**partial_config["selection"], field: value},
        }
        with pytest.raises(
            plan_contract.PlanError, match="decision_consumer_config_mismatch"
        ):
            plan_contract.validate(mismatched, root=repo, tach_runner=runner)

    incomplete_changes = replace(cs, paths=("src/pkg/core.py",))
    incomplete_selection = selection.select(
        incomplete_changes,
        cfg,
        root=repo,
        tach_graph=sel.impact_graph,
        use_native_tach=True,
        tach_runner=runner,
    )
    incomplete = selection.plan(
        incomplete_selection,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        hygiene_config_path=override,
        use_native_tach=True,
        tach_runner=runner,
    )
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="comparison_scope_mismatch",
    ):
        planning_verification.verify_plan_projection(
            incomplete, root=repo, tach_runner=runner
        )
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(incomplete, root=repo, tach_runner=runner)
    rejected_exec = execution.execute(incomplete, root=repo)
    assert rejected_exec["status"] == "not_executed"
    assert rejected_exec["reason"] == "comparison_scope_mismatch"

    # Independent single-Source verifier refuses a forged native graph that stays
    # internally digest-consistent but does not match Source re-observation.
    tampered_single = json.loads(json.dumps(plan_payload))
    fake_modules = ["pkg.forged"]
    fake_reverse = {"pkg.forged": []}
    fake_file_reverse = {"src/pkg/forged.py": []}
    tach_in = tampered_single["inputs"]["tach"]
    tach_in["modules"] = fake_modules
    tach_in["reverse"] = fake_reverse
    tach_in["file_reverse"] = fake_file_reverse
    tach_in["module_graph_digest"] = planning_scope.tach_graph_digest(
        fake_modules, fake_reverse
    )
    tach_in["file_graph_digest"] = planning_scope.tach_file_graph_digest(
        fake_file_reverse
    )
    tach_in["graph_digest"] = planning_scope.effective_tach_graph_digest(
        status="native_tach",
        modules=fake_modules,
        reverse=fake_reverse,
        file_reverse=fake_file_reverse,
        source_roots=tach_in.get("source_roots") or (),
        exclude=tach_in.get("exclude") or (),
        tach_sha256=tach_in.get("sha256"),
        tool_version=tach_in.get("tool_version"),
    )
    with pytest.raises(
        (planning_verification.PlanVerificationError, plan_contract.PlanError),
        match="tach_graph_digest_mismatch|tach_graph_observation_mismatch",
    ):
        planning_verification.validate_plan(
            tampered_single, root=repo, tach_runner=runner
        )

    # Same module graph with two distinct file graphs MUST yield distinct digests!
    file_rev_a = {"src/pkg/core.py": ["src/pkg/app.py"]}
    file_rev_b = {
        "src/pkg/core.py": ["src/pkg/app.py", "tests/test_extra.py"],
    }
    mods = ("pkg.app", "pkg.core", "pkg.extra")
    mod_rev = {"pkg.core": ["pkg.app"]}
    assert planning_scope.tach_file_graph_digest(
        file_rev_a
    ) != planning_scope.tach_file_graph_digest(file_rev_b)
    assert planning_scope.effective_tach_graph_digest(
        status="native_tach",
        modules=mods,
        reverse=mod_rev,
        file_reverse=file_rev_a,
    ) != planning_scope.effective_tach_graph_digest(
        status="native_tach",
        modules=mods,
        reverse=mod_rev,
        file_reverse=file_rev_b,
    )

    # Tampering file_reverse in Plan must fail validation!
    tampered = json.loads(json.dumps(plan_payload))
    tampered["inputs"]["tach"]["file_reverse"]["src/pkg/core.py"] = []
    with pytest.raises(plan_contract.PlanError, match="inputs_invalid"):
        plan_contract.validate(tampered, root=repo, tach_runner=runner)


def test_group_a_native_tach_fail_closed_config_path_and_exact_direct_test_dependents(
    tmp_path,
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "src" / "pkg" / "extra.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "helpers.py").write_text("H = 1\n", encoding="utf-8")
    (repo / "tests" / "test_extra.py").write_text(
        "def test_extra(): assert True\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n'
        "[[modules]]\n"
        'path = "pkg.extra"\n'
        "depends_on = []\n",
        encoding="utf-8",
    )
    (repo / "custom-tach.toml").write_text(
        (repo / "tach.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n'
        '"pkg.extra" = ["tests.test_extra"]\n'
        "[[non_code_rules]]\n"
        'exact = "src/pkg/core.py"\n'
        'tests = ["tests.test_core"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "setup")
    base = _git(repo, "rev-parse", "HEAD").strip()

    # 1. Native failure / invalid JSON must fail closed (NEVER downgrade to declared_toml)
    def failing_runner(argv, cwd):
        if _tach_argv_tail(argv) == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        return subprocess.CompletedProcess(argv, 1, "not-json", "tach map error")

    cfg = selection.load_config(repo / "ci-selection.toml")
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 10\n", encoding="utf-8")
    cs = selection.changeset(repo, base=base, head="HEAD", mode="worktree")
    sel_fail = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_runner=failing_runner
    )
    assert sel_fail.impact_graph is not None
    assert sel_fail.impact_graph.status == "native_tach_failed"
    assert sel_fail.escalated is True

    # 2. Non-standard tach_rel_path must fail closed when use_native_cli=True
    obs_bad_path = planning_scope.observe_tach_impact_graph(
        repo,
        "custom-tach.toml",
        src_root="src",
        use_native_cli=True,
        runner=failing_runner,
    )
    assert obs_bad_path.status == "native_tach_failed"
    assert obs_bad_path.reason == "tach_native_config_path_unsupported"

    # 3. Exact rule on Python file STILL traverses native file_reverse dependents!
    def exact_dep_runner(argv, cwd):
        if _tach_argv_tail(argv) == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "src/pkg/core.py": ["src/pkg/extra.py"],
                    "tests/test_core.py": ["tests/test_app.py"],
                    "tests/helpers.py": ["tests/test_extra.py"],
                }
            ),
            "",
        )

    sel_exact = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_runner=exact_dep_runner
    )
    assert sel_exact.escalated is False
    assert "tests.test_core" in sel_exact.tests
    assert "tests.test_extra" in sel_exact.tests

    # 4. Direct test file & tests/helpers.py also follow native file_reverse dependents!
    cs_direct = git_source.ChangeSet(
        root=repo,
        base_ref="HEAD",
        head_ref="HEAD",
        base_commit=base,
        head_commit=base,
        tree=None,
        paths=("tests/test_core.py",),
        worktree_dirty=True,
        complete=True,
        snapshot="worktree",
    )
    sel_direct = selection.select(
        cs_direct, cfg, root=repo, use_native_tach=True, tach_runner=exact_dep_runner
    )
    assert sel_direct.escalated is False
    assert sel_direct.tests == ("tests.test_app", "tests.test_core")

    cs_helper = git_source.ChangeSet(
        root=repo,
        base_ref="HEAD",
        head_ref="HEAD",
        base_commit=base,
        head_commit=base,
        tree=None,
        paths=("tests/helpers.py",),
        worktree_dirty=True,
        complete=True,
        snapshot="worktree",
    )
    sel_helper = selection.select(
        cs_helper, cfg, root=repo, use_native_tach=True, tach_runner=exact_dep_runner
    )
    assert sel_helper.escalated is False
    assert sel_helper.tests == ("tests.test_extra",)

    # 5. Uncovered native dependent must conservatively escalate!
    def uncovered_runner(argv, cwd):
        if _tach_argv_tail(argv) == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"src/pkg/core.py": ["src/pkg/unmapped.py"]}),
            "",
        )

    sel_uncovered = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_runner=uncovered_runner
    )
    assert sel_uncovered.escalated is True
    assert "unmapped.py" in (sel_uncovered.escalation_reason or "")

    # A test file absent from the native map is not a complete import closure.
    sel_uncovered_test = selection.select(
        cs_direct,
        cfg,
        root=repo,
        use_native_tach=True,
        tach_runner=uncovered_runner,
    )
    assert sel_uncovered_test.escalated is True
    assert "test imports" in (sel_uncovered_test.escalation_reason or "")


def test_group_a_multi_ref_distinct_trees_independent_odb_and_materialized_replay(
    tmp_path,
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "extra.py").write_text("E = 1\n", encoding="utf-8")
    (repo / "tests" / "test_extra.py").write_text(
        "def test_extra(): assert True\n", encoding="utf-8"
    )
    (repo / "marker.txt").write_text("base\n", encoding="utf-8")
    (repo / "retired.txt").write_text("tracked by Git only\n", encoding="utf-8")
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n'
        "[[modules]]\n"
        'path = "pkg.extra"\n'
        "depends_on = []\n",
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'ignored_files = ["marker.txt", "retired.txt"]\n'
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n'
        '"pkg.extra" = ["tests.test_extra"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base2")
    base = _git(repo, "rev-parse", "HEAD").strip()

    # Branch A: tree_a changes core.py (file_reverse -> app only)
    _git(repo, "checkout", "-qb", "branch_a", base)
    (repo / "marker.txt").write_text("tree_a\n", encoding="utf-8")
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 11\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "branch a")
    head_a = _git(repo, "rev-parse", "HEAD").strip()

    # Branch B: tree_b changes core.py (file_reverse -> app + extra!)
    _git(repo, "checkout", "-qb", "branch_b", base)
    (repo / "marker.txt").write_text("tree_b\n", encoding="utf-8")
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 22\n", encoding="utf-8")
    (repo / "src" / "pkg" / "extra.py").write_text("E = 2\n", encoding="utf-8")
    (repo / "retired.txt").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "branch b")
    head_b = _git(repo, "rev-parse", "HEAD").strip()

    runner = _make_tach_runner(
        {
            "tree_a": {"src/pkg/core.py": ["src/pkg/app.py"]},
            "tree_b": {"src/pkg/core.py": ["src/pkg/app.py", "src/pkg/extra.py"]},
        }
    )

    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/branch_a", head_a, "refs/heads/branch_a", base),
            ("refs/heads/branch_b", head_b, "refs/heads/branch_b", base),
        ],
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    sel = selection.select(
        multi_cs, cfg, root=repo, use_native_tach=True, tach_runner=runner
    )
    plan_payload = selection.plan(
        sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
        tach_runner=runner,
    )
    per_ref = plan_payload["selection"]["per_ref"]
    assert per_ref[0]["tests"] == ["tests.test_app", "tests.test_core"]
    assert per_ref[1]["tests"] == [
        "tests.test_app",
        "tests.test_core",
        "tests.test_extra",
    ]
    snap0 = per_ref[0]["source_snapshot_ref"]
    snap1 = per_ref[1]["source_snapshot_ref"]
    assert snap0["tach_graph_status"] == "native_tach"
    assert snap1["tach_graph_status"] == "native_tach"
    assert snap0["tach_file_graph_digest"] != snap1["tach_file_graph_digest"]
    assert snap0["tach_graph_digest"] != snap1["tach_graph_digest"]

    # Independent ODB verification passes with the real native runner
    ver = planning_verification.verify_plan_projection(
        plan_payload, root=repo, tach_runner=runner
    )
    assert ver["status"] == "verified"
    assert ver["per_ref_handoff"]["axes"]["git_comparison"] == "verified"
    partial = json.loads(json.dumps(plan_payload))
    del partial["inputs"]["config"]["normalized"]
    verified_refs = planning_verification.verify_plan_projection(
        partial, root=repo, tach_runner=runner
    )
    assert verified_refs["per_ref_handoff"]["status"] == "verified"
    partial["selection"]["src_root"] = "other"
    with pytest.raises(
        plan_contract.PlanError, match="decision_consumer_config_mismatch"
    ):
        plan_contract.validate(partial, root=repo, tach_runner=runner)

    # Independent ODB verifier must NOT trust tampered producer selection/graph!
    tampered = json.loads(json.dumps(plan_payload))
    tampered["selection"]["per_ref"][1]["tests"] = ["tests.test_core"]
    with pytest.raises(planning_verification.PlanVerificationError):
        planning_verification.validate_plan(tampered, root=repo, tach_runner=runner)

    verifiers = (
        planning_verification.verify_per_ref_source_handoff,
        planning_verification.verify_plan_projection,
    )
    # A producer can generate a coherent decision from an incomplete declaration.
    # Read the actual before/after records instead of endorsing that decision.
    for field, omitted in (
        ("paths", "src/pkg/core.py"),
        ("deleted_paths", "retired.txt"),
    ):
        first, second = multi_cs.references
        assert omitted in second[field]
        narrowed = {
            **second,
            field: [path for path in second[field] if path != omitted],
        }
        incomplete = replace(
            multi_cs,
            references=(first, narrowed),
            **{field: tuple(sorted(set(first[field]) | set(narrowed[field])))},
        )
        projected = selection.plan(
            selection.select(
                incomplete, cfg, root=repo, use_native_tach=True, tach_runner=runner
            ),
            config=cfg,
            config_path=repo / "ci-selection.toml",
            root=repo,
            use_native_tach=True,
            tach_runner=runner,
        )
        for verify in verifiers:
            with pytest.raises(
                planning_verification.PlanVerificationError,
                match="expected_per_ref_comparison_mismatch",
            ):
                verify(projected, root=repo, tach_runner=runner)

    # Older Plans omit the origin. All multi-ref aggregates still have to match.
    for origin in ("automatic", None, "explicit", "unsupported"):
        aggregate = json.loads(json.dumps(plan_payload))
        if origin is None:
            del aggregate["selection"]["decision_origin"]
            legacy = planning_verification.verify_plan_projection(
                aggregate, root=repo, tach_runner=runner
            )
            assert legacy["status"] == "verified"
        else:
            aggregate["selection"]["decision_origin"] = origin
        aggregate["selection"]["tests"].remove("tests.test_extra")
        for verify in verifiers:
            with pytest.raises(
                planning_verification.PlanVerificationError,
                match=(
                    "decision_origin_unsupported"
                    if origin == "unsupported"
                    else "tach_selection_mismatch"
                ),
            ):
                verify(aggregate, root=repo, tach_runner=runner)

    narrowed_paths = json.loads(json.dumps(plan_payload))
    narrowed_paths["git"]["changed_paths"].remove("src/pkg/extra.py")
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="expected_multi_comparison_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(
            narrowed_paths, root=repo, tach_runner=runner
        )
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="expected_source_scope_mismatch",
    ):
        planning_verification.verify_plan_projection(
            narrowed_paths, root=repo, tach_runner=runner
        )

    # Materialized non-ODB replay independently verifies native Tach per ref
    mat_a = tmp_path / "mat_a"
    mat_b = tmp_path / "mat_b"
    with (
        git_source.materialized_tree(repo, multi_cs.references[0]["tree"]) as (
            tmp_a,
            _env_a,
        ),
        git_source.materialized_tree(repo, multi_cs.references[1]["tree"]) as (
            tmp_b,
            _env_b,
        ),
    ):
        import shutil

        shutil.copytree(tmp_a, mat_a)
        shutil.copytree(tmp_b, mat_b)
    non_odb_plan = json.loads(json.dumps(plan_payload))
    non_odb_plan["git"]["repo_root"] = str(tmp_path / "no-such-odb")
    materialized = {
        multi_cs.references[0]["tree"]: mat_a,
        multi_cs.references[1]["tree"]: mat_b,
    }
    mat_handoff = planning_verification.verify_per_ref_source_handoff(
        non_odb_plan,
        materialized_sources=materialized,
        tach_runner=runner,
    )
    assert mat_handoff["status"] == "verified"
    assert mat_handoff["origin"] == "materialized_source_tree"
    assert mat_handoff["axes"]["git_comparison"] == "unverifiable"
    assert (
        planning_verification.verify_plan_projection(
            non_odb_plan, materialized_sources=materialized, tach_runner=runner
        )["status"]
        == "unverifiable"
    )

    # Tampering a materialized file breaks native replay
    (mat_b / "marker.txt").write_text("tree_a\n", encoding="utf-8")
    with pytest.raises(planning_verification.PlanVerificationError):
        planning_verification.verify_per_ref_source_handoff(
            non_odb_plan,
            materialized_sources={
                multi_cs.references[0]["tree"]: mat_a,
                multi_cs.references[1]["tree"]: mat_b,
            },
            tach_runner=runner,
        )


def test_group_b_select_config_a_then_plan_config_b_reevaluates_and_consistent_aggregate(
    tmp_path,
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 7\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "core change")
    head = _git(repo, "rev-parse", "HEAD").strip()

    # Config A: maps pkg.core -> tests.test_core
    cfg_a = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    sel_a = selection.select(cs, cfg_a, root=repo)
    assert sel_a.escalated is False
    assert sel_a.tests == ("tests.test_app", "tests.test_core")

    # Config B (legitimate distinct config on disk): escalates on src/pkg/core.py!
    cfg_b_path = repo / "ci-selection-b.toml"
    cfg_b_path.write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        'escalation_files = ["src/pkg/core.py"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n',
        encoding="utf-8",
    )
    cfg_b = selection.load_config(cfg_b_path)
    plan_b = selection.plan(sel_a, config=cfg_b, config_path=cfg_b_path, root=repo)
    # plan() MUST NOT blindly reuse sel_a; it must re-evaluate under cfg_b!
    assert plan_b["selection"]["escalated"] is True
    assert plan_b["selection"]["status"] == "escalated"
    assert "src/pkg/core.py" in (plan_b["selection"]["escalation_reason"] or "")
    assert plan_b["check_scope"][0]["status"] == "escalated"
    plan_contract.validate(plan_b, root=repo)


def test_group_b_multi_ref_heterogeneous_blocked_and_delete_consistent_aggregate(
    tmp_path,
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 100\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "targeted ref")
    head1 = _git(repo, "rev-parse", "HEAD").strip()

    # Ref 2 changes ci-selection.toml so config_source_binding becomes mismatched -> blocked!
    _git(repo, "checkout", "-qb", "divergent", base)
    (repo / "ci-selection.toml").write_text(
        (repo / "ci-selection.toml").read_text(encoding="utf-8") + "\n# divergent\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "divergent config")
    head2 = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")

    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/main", head1, "refs/heads/main", base),
            ("refs/heads/divergent", head2, "refs/heads/divergent", base),
            ("refs/heads/deleted", "0" * 40, "refs/heads/deleted", base),
        ],
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    sel = selection.select(multi_cs, cfg, root=repo)
    plan_payload = selection.plan(
        sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    per_ref = plan_payload["selection"]["per_ref"]
    assert per_ref[0]["status"] == "targeted"
    assert per_ref[0]["full_tests"] is False
    assert per_ref[1]["status"] == "blocked"
    assert per_ref[2]["status"] == "not_applicable"
    # Aggregate MUST reflect the blocked ref (escalated=True), never stale preview!
    assert plan_payload["selection"]["status"] == "escalated"
    assert plan_payload["selection"]["escalated"] is True
    assert "config_source_mismatch" in (
        plan_payload["selection"]["escalation_reason"] or ""
    )
    plan_contract.validate(plan_payload, root=repo)


def test_group_c_read_changeset_explicit_facts_and_consumer_path(tmp_path):
    from engineering_ci import hygiene as hygiene_mod

    hyg_cfg = hygiene_mod._parse_config_bytes(b"schema_version = 1\n")
    # 1. Contradictory comparison_status="complete" + comparison_reason="git_diff_failed"
    contradictory = {
        "git": {
            "snapshot": "commit",
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "changed_paths": [],
            "comparison_status": "complete",
            "comparison_reason": "git_diff_failed",
        }
    }
    cs_bad = execution._changeset_from_plan(contradictory, tmp_path)
    assert cs_bad.complete is False
    assert cs_bad.error == "git_diff_failed"
    scopes_bad = hygiene_mod.check_applicability(cs_bad, hyg_cfg, root=tmp_path)
    assert all(item["status"] == "unknown" for item in scopes_bad.values())

    # 2. Missing comparison_status MUST NOT infer complete=True from field presence
    missing_status = {
        "git": {
            "snapshot": "commit",
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "changed_paths": [],
        }
    }
    cs_missing = execution._changeset_from_plan(missing_status, tmp_path)
    assert cs_missing.complete is False
    assert cs_missing.error == "plan_git_comparison_status_missing"
    # Historical Plan schema 1 is still read by the same changeset reader.
    # It may treat baseline + changed_paths as complete. Current plans may not.
    historical_v1 = {
        "schema_version": 1,
        "git": {
            "snapshot": "commit",
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "changed_paths": ["src/pkg/core.py"],
        },
    }
    cs_v1 = execution._changeset_from_plan(historical_v1, tmp_path)
    assert cs_v1.complete is True
    assert cs_v1.error is None
    scopes_missing = hygiene_mod.check_applicability(cs_missing, hyg_cfg, root=tmp_path)
    assert all(item["status"] == "unknown" for item in scopes_missing.values())

    # 3. Genuine empty complete comparison remains complete=True -> not_applicable
    genuine_empty = {
        "git": {
            "snapshot": "commit",
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "changed_paths": [],
            "comparison_status": "complete",
            "comparison_reason": None,
        }
    }
    cs_ok = execution._changeset_from_plan(genuine_empty, tmp_path)
    assert cs_ok.complete is True
    assert cs_ok.error is None
    scopes_ok = hygiene_mod.check_applicability(cs_ok, hyg_cfg, root=tmp_path)
    assert all(item["status"] == "not_applicable" for item in scopes_ok.values())

    # 4. _pre_execution_check_item consumes PlanView and rejects check_scope_conflict
    conflicting_plan = {
        "schema_version": 2,
        "check_scope": [{"name": "docs", "status": "selected"}],
        "selection": {
            "checks": ["docs"],
            "check_scope": [{"name": "docs", "status": "not_applicable"}],
        },
    }
    with pytest.raises(execution.ExecutionError, match="check_scope_conflict"):
        execution._pre_execution_check_item(conflicting_plan, "docs")


def test_p3_single_profile_parse_and_single_odb_replay_in_verify_plan_projection(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 15\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    # 1. derive_expected_checks parses EffectiveProfile ONCE (not twice!)
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    cfg = selection.load_config(repo / "ci-selection.toml")
    sel = selection.select(cs, cfg, root=repo)
    scope = planning_scope.check_scope(
        sel, cfg, repo, config_path=repo / "ci-selection.toml"
    )
    prof = _sample_profile(context="commit", action="commit", target=head)
    parse_calls = 0
    real_parse = planning_scope.parse_effective_profile

    def spy_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "parse_effective_profile", spy_parse)
    expected_checks.derive_expected_checks(
        cs,
        scope,
        config_path=repo / "ci-selection.toml",
        effective_profile=prof,
        selection_config=cfg,
        root=repo,
    )
    assert parse_calls == 1

    # 2. verify_plan_projection runs per-ref ODB replay ONCE (not twice!)
    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/a", head, "refs/heads/a", base),
            ("refs/heads/b", head, "refs/heads/b", base),
        ],
    )
    multi_sel = selection.select(multi_cs, cfg, root=repo)
    multi_plan = selection.plan(
        multi_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    replay_calls = 0
    real_per_ref = planning_scope.per_ref_selections_and_scopes

    def spy_per_ref(*args, **kwargs):
        nonlocal replay_calls
        replay_calls += 1
        return real_per_ref(*args, **kwargs)

    monkeypatch.setattr(planning_scope, "per_ref_selections_and_scopes", spy_per_ref)
    result = planning_verification.verify_plan_projection(multi_plan, root=repo)
    assert result["status"] == "verified"
    assert replay_calls == 1


@pytest.mark.parametrize(
    ("mode", "native", "origin", "decision_status", "graph_status", "map_calls"),
    [
        ("targeted", True, "automatic", "verified", "verified", 1),
        ("targeted", False, "automatic", "unverifiable", "not_applicable", 0),
        ("full", True, "automatic", "verified", "not_applicable", 0),
        ("no-work", True, "automatic", "verified", "not_applicable", 0),
        ("targeted", True, None, "unverifiable", "verified", 1),
        ("targeted", True, "explicit", "unverifiable", "not_applicable", 0),
    ],
)
def test_plan_proof_reports_only_observed_graph(
    tmp_path, mode, native, origin, decision_status, graph_status, map_calls
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src/pkg/core.py").write_text("VALUE = 15\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Change core")
    if mode == "no-work":
        base = _git(repo, "rev-parse", "HEAD").strip()
    cfg_path = repo / "ci-selection.toml"
    cfg = selection.load_config(cfg_path)
    changes = selection.changeset(repo, base=base, mode="commit")
    calls = []

    def runner(argv, _cwd):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"src/pkg/core.py": ["tests/test_core.py"]}), ""
        )

    chosen = selection.select(
        changes,
        cfg,
        root=repo,
        full=mode == "full",
        use_native_tach=native,
        tach_runner=runner,
    )
    plan = selection.plan(
        chosen,
        config=cfg,
        config_path=cfg_path,
        root=repo,
        use_native_tach=native,
        tach_runner=runner,
    )
    assert plan["inputs"]["tach"]["graph_status"] == (
        "native_tach" if native else "declared_toml"
    )
    if origin is None:
        del plan["selection"]["decision_origin"]
    else:
        plan["selection"]["decision_origin"] = origin
    calls.clear()
    proof = planning_verification.verify_plan_projection(
        plan, root=repo, tach_runner=runner
    )
    assert proof["status"] == decision_status
    assert proof["tach_graph_verification"]["status"] == graph_status
    assert len(calls) == map_calls
    if mode != "targeted":
        assert proof["tach_graph_verification"]["reason"] == "decision_graph_not_used"
    if origin is None:
        assert proof["reason"] == "graph_only"


def test_native_map_rejects_distinct_raw_paths_that_normalize_together():
    merged = planning_scope._normalize_native_tach_map(
        json.dumps({r"src\pkg\core.py": [r"src\pkg\app.py"]})
    )
    assert merged == {"src/pkg/core.py": ("src/pkg/app.py",)}
    collided = planning_scope._normalize_native_tach_map(
        json.dumps(
            {
                "src/pkg/core.py": [r"src\pkg\app.py"],
                r"src\pkg\core.py": ["src/pkg/extra.py"],
            }
        )
    )
    assert collided is None
    key_versus_dependent = planning_scope._normalize_native_tach_map(
        json.dumps({"src/pkg/core.py": [r"src\pkg\core.py"]})
    )
    assert key_versus_dependent is None


def test_live_tach_refuses_observation_during_custom_inventory_change(tmp_path):
    source = tmp_path / "code"
    tests = tmp_path / "quality"
    source.mkdir()
    tests.mkdir()
    (source / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tach.toml").write_text(
        'source_roots = ["code"]\n[[modules]]\npath = "app"\n',
        encoding="utf-8",
    )

    def runner(argv, cwd):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "tach 0.35.3\n", "")
        assert cwd == tmp_path
        (tests / "test_new.py").write_text("import app\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    graph = planning_scope.observe_tach_impact_graph(
        tmp_path, tests_dir="quality", use_native_cli=True, runner=runner
    )
    assert graph.status == "native_tach_failed"
    assert graph.reason == "tach_source_not_stable"
    assert graph.native_exit_code == 0
    assert graph.source_content_id is None


@pytest.mark.parametrize("before_map", [True, False])
def test_live_plan_replays_test_discovery_with_the_graph(
    tmp_path, monkeypatch, before_map
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "quality" / "ignored").mkdir(parents=True)
    (repo / "quality/test_seed.py").write_text(
        "def test_seed(): assert True\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src", "quality"]\nexclude = ["quality/ignored"]\n'
        '[[modules]]\npath = "pkg"\n',
        encoding="utf-8",
    )
    config_path = repo / "ci-selection.toml"
    config_path.write_text(
        'schema_version = 1\nframework = "pytest"\ntests_dir = "quality"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "configure custom inventory")
    (repo / "unmapped.txt").write_text("unknown input\n", encoding="utf-8")
    changes = selection.changeset(repo, base="HEAD", mode="worktree")
    cfg = selection.load_config(config_path)
    relative = (
        "quality/test_added.py" if before_map else "quality/ignored/test_added.py"
    )
    observe = planning_scope.resolve_impact
    maps = []

    def add_test():
        (repo / relative).write_text(
            "def test_added(): assert True\n", encoding="utf-8"
        )

    def add_before_map(*args, **kwargs):
        add_test()
        return observe(*args, **kwargs)

    def runner(argv, cwd):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "tach 0.35.3\n", "")
        maps.append(cwd)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    if before_map:
        monkeypatch.setattr(planning_scope, "resolve_impact", add_before_map)
    chosen = selection.select(
        changes, cfg, root=repo, use_native_tach=True, tach_runner=runner
    )
    if not before_map:
        add_test()
    value = selection.plan(
        chosen,
        config=cfg,
        config_path=config_path,
        root=repo,
        use_native_tach=True,
        tach_runner=runner,
    )
    assert value["selection"]["escalated"]
    assert value["selection"]["tests"] == list(value["inputs"]["tach"]["all_tests"])
    assert value["selection"]["tests"] == sorted(
        (
            "quality.test_seed",
            relative.removesuffix(".py").replace("/", "."),
        )
    )
    assert len(maps) == (1 if before_map else 2)


def test_failed_native_reobservation_does_not_restore_prior_success(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, mode="worktree")

    def runner(argv, cwd):
        if _tach_argv_tail(argv) == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"src/pkg/core.py": ["src/pkg/app.py"]}), ""
        )

    chosen = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_runner=runner
    )
    assert chosen.impact_graph is not None
    assert chosen.impact_graph.status == "native_tach"
    assert chosen.escalated is False

    real_observe = planning_scope.observe_tach_impact_graph

    def fail_reobserve(*args, **kwargs):
        observed = real_observe(*args, **kwargs)
        return replace(
            observed,
            status="native_tach_failed",
            native_tach_status="failed",
            reason="tach_map_exit_1",
            graph_digest=None,
        )

    monkeypatch.setattr(planning_scope, "observe_tach_impact_graph", fail_reobserve)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
    payload = selection.plan(
        chosen,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
        tach_runner=runner,
    )
    assert payload["inputs"]["tach"]["graph_status"] == "native_tach_failed"
    assert payload["selection"]["escalated"] is True


def test_group_e_plan_bundle_schema_first_and_strict_reader_cross_validation(tmp_path):
    from engineering_ci.identity import wire as identity_wire
    from engineering_ci.identity.wire_types import (
        ci_plan_bundle_manifest_v1_schema as manifest_wire_types,
    )

    # 1. Schema-first single field authority matches generated TypedDict
    schema_doc = identity_wire.bundled_schema_document(
        cli_dispatch.CI_PLAN_BUNDLE_KIND, cli_dispatch.CI_PLAN_BUNDLE_VERSION
    )
    assert set(schema_doc["properties"].keys()) == set(
        manifest_wire_types.CiPlanBundleManifestV1Wire.__annotations__.keys()
    )

    # 2. Compose valid selected bundle and test ALL tamper counterexamples
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 55\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "core change")
    head = _git(repo, "rev-parse", "HEAD").strip()
    head_tree = _git(repo, "rev-parse", f"{head}^{{tree}}").strip()

    bundle_dir = tmp_path / "bundle"
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    composed = cli_dispatch.compose_ci_plan(
        repo,
        cs,
        event="pull_request",
        bundle_dir=bundle_dir,
        run_id="999",
        run_attempt="2",
    )
    assert composed["plan_mode"] == "selected"
    assert composed["manifest"]["job_mapping"]

    # Valid read with full independent expected context succeeds
    verified = cli_dispatch.read_ci_plan_bundle(
        bundle_dir,
        expected_plan_sha256=composed["plan_sha256"],
        expected_applicability_sha256=composed["applicability_sha256"],
        expected_manifest_sha256=composed["manifest_sha256"],
        expected_plan_mode="selected",
        expected_event="pull_request",
        expected_head_sha=head,
        expected_base_sha=base,
        expected_tree=head_tree,
        expected_run_id="999",
        expected_run_attempt="2",
        root=repo,
    )
    assert verified["plan_mode"] == "selected"

    # Independent expected context mismatch fails closed
    with pytest.raises(cli_dispatch.DispatchError, match="plan_bundle_run_mismatch"):
        cli_dispatch.read_ci_plan_bundle(
            bundle_dir, expected_run_id="wrong-run", root=repo
        )
    with pytest.raises(
        cli_dispatch.DispatchError, match="plan_bundle_candidate_mismatch"
    ):
        cli_dispatch.read_ci_plan_bundle(
            bundle_dir, expected_head_sha="f" * 40, root=repo
        )

    manifest_path = bundle_dir / cli_dispatch.MANIFEST_FILENAME
    orig_manifest_text = manifest_path.read_text(encoding="utf-8")

    # Counterexample A: valid plan.json & applicability bytes, tampered plan_mode
    tampered = json.loads(orig_manifest_text)
    tampered["plan_mode"] = "full"
    manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(cli_dispatch.DispatchError, match="plan_bundle_mode_mismatch"):
        cli_dispatch.read_ci_plan_bundle(
            bundle_dir, expected_plan_sha256=composed["plan_sha256"], root=repo
        )

    # Counterexample B: selected with null plan_file & plan_sha256 (no expected_plan_sha256!)
    tampered = json.loads(orig_manifest_text)
    tampered["plan_status"] = "unavailable_no_config"
    tampered["plan_file"] = None
    tampered["plan_sha256"] = None
    tampered.pop("selection_summary", None)
    manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(
        cli_dispatch.DispatchError, match="plan_bundle_selected_requires_plan"
    ):
        cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)

    # Counterexample C: tampered manifest candidate/checks/job_mapping
    for field_name, bad_val, expected_err in (
        (
            "candidate",
            {**json.loads(orig_manifest_text)["candidate"], "head_commit": "0" * 40},
            "plan_bundle_candidate_mismatch",
        ),
        (
            "checks",
            {**json.loads(orig_manifest_text)["checks"], "tests": False},
            "plan_bundle_checks_mismatch",
        ),
        (
            "job_mapping",
            [],
            "plan_bundle_job_mapping_mismatch",
        ),
    ):
        tampered = json.loads(orig_manifest_text)
        tampered[field_name] = bad_val
        manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(cli_dispatch.DispatchError, match=expected_err):
            cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)

    # Counterexample D: strict schema_version rejection (bool/float/v2)
    for bad_ver in (True, 1.0, 2):
        tampered = json.loads(orig_manifest_text)
        tampered["schema_version"] = bad_ver
        manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(
            cli_dispatch.DispatchError, match="plan_bundle_schema_unsupported"
        ):
            cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)

    # 3. Legitimate full without plan (workflow_call with changes=None) succeeds
    no_cs_dir = tmp_path / "bundle_full_no_cs"
    full_bundle = cli_dispatch.compose_ci_plan(
        repo,
        None,
        event="workflow_call",
        full=True,
        full_reason="explicit_caller_full",
        bundle_dir=no_cs_dir,
    )
    assert full_bundle["plan_mode"] == "full"
    assert full_bundle["plan"] is None
    read_full = cli_dispatch.read_ci_plan_bundle(
        no_cs_dir, expected_plan_mode="full", expected_event="workflow_call"
    )
    assert read_full["plan"] is None

    # 4. Legitimate no_work for docs-only change (source-excluded & ignored by selection)
    (repo / "ci-selection.toml").write_text(
        'ignored_prefixes = ["guides/"]\n'
        + (repo / "ci-selection.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _git(repo, "add", "ci-selection.toml")
    _git(repo, "commit", "-qm", "ignore guides")
    cfg_head = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "guides").mkdir(exist_ok=True)
    (repo / "guides" / "note.md").write_text("# doc\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "doc only")
    doc_head = _git(repo, "rev-parse", "HEAD").strip()
    doc_cs = selection.changeset(repo, base=cfg_head, head=doc_head, mode="commit")
    doc_dir = tmp_path / "bundle_no_work"
    doc_bundle = cli_dispatch.compose_ci_plan(
        repo, doc_cs, event="pull_request", bundle_dir=doc_dir
    )
    assert doc_bundle["plan_mode"] == "no_work"
    read_doc = cli_dispatch.read_ci_plan_bundle(
        doc_dir, expected_plan_mode="no_work", root=repo
    )
    assert read_doc["plan_mode"] == "no_work"

    # 4b. Tests no_work does NOT mean all non-test jobs have no work!
    non_test_app = json.loads(json.dumps(doc_bundle["applicability"]))
    for chk in non_test_app["layer_3_planned_scope"]["checks"]:
        if chk["name"] == "lint":
            chk["status"] = "applicable"
            chk["reason"] = "check_inputs_changed"
    for inv in non_test_app["layer_3_planned_scope"]["invocations"]:
        if inv["job"] == "python-ci" and inv["checks"] == ["lint"]:
            inv["planned"] = True
    non_test_dir = tmp_path / "bundle_tests_no_work_lint_applicable"
    non_test_bundle = cli_dispatch.compose_ci_plan(
        repo,
        doc_cs,
        event="pull_request",
        bundle_dir=non_test_dir,
        applicability_report=non_test_app,
    )
    assert non_test_bundle["plan_mode"] == "no_work"
    assert non_test_bundle["manifest"]["checks"]["tests"] is False
    assert non_test_bundle["manifest"]["checks"]["lint"] is True
    read_non_test = cli_dispatch.read_ci_plan_bundle(
        non_test_dir, expected_plan_mode="no_work", root=repo
    )
    assert read_non_test["manifest"]["checks"]["lint"] is True

    # 5. Self-verification contract paths synced 1:1 with ci.yml id: guard
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for required_path in (
        "tests/test_stage02_plan_target_host.py",
        "src/engineering_ci/identity/schemas/ci_plan_bundle_manifest.v1.schema.json",
        "src/engineering_ci/identity/wire_types/ci_plan_bundle_manifest_v1_schema.py",
    ):
        assert required_path in ci_check_inputs.SELF_VERIFICATION_FILES
        assert required_path in workflow

    # 6. Applicability reader rejects bool/string coercions and ambiguous checks
    good_app = json.loads(
        (bundle_dir / cli_dispatch.APPLICABILITY_FILENAME).read_text()
    )
    event, full_requested, _candidate, checks_map, _jobs = (
        cli_dispatch._extract_applicability_facts(good_app)
    )
    assert isinstance(event, str) and event
    assert full_requested is False
    assert all(isinstance(value, bool) for value in checks_map.values())

    for mutate, _label in (
        (lambda doc: doc.__setitem__("schema_version", True), "schema_bool"),
        (
            lambda doc: doc["layer_1_trigger"].__setitem__("full_requested", "false"),
            "full_string",
        ),
        (
            lambda doc: doc["layer_3_planned_scope"]["checks"].append(
                dict(doc["layer_3_planned_scope"]["checks"][0])
            ),
            "duplicate_check",
        ),
        (
            lambda doc: doc["layer_3_planned_scope"]["checks"].__setitem__(
                0, {**doc["layer_3_planned_scope"]["checks"][0], "status": "maybe"}
            ),
            "unknown_status",
        ),
        (
            lambda doc: doc["layer_3_planned_scope"]["invocations"].__setitem__(
                0,
                {
                    **doc["layer_3_planned_scope"]["invocations"][0],
                    "planned": not doc["layer_3_planned_scope"]["invocations"][0][
                        "planned"
                    ],
                },
            ),
            "planned_disagrees_with_check_status",
        ),
        (
            lambda doc: (
                doc["layer_3_planned_scope"].__setitem__(
                    "checks",
                    [
                        item
                        for item in doc["layer_3_planned_scope"]["checks"]
                        if item.get("name") != "tests"
                    ],
                ),
                doc["layer_3_planned_scope"].__setitem__(
                    "invocations",
                    [
                        item
                        for item in doc["layer_3_planned_scope"]["invocations"]
                        if item.get("job") != "sync-tool-tests"
                    ],
                ),
            ),
            "missing_catalog_check",
        ),
    ):
        bad = json.loads(json.dumps(good_app))
        mutate(bad)
        with pytest.raises(
            cli_dispatch.DispatchError, match="plan_bundle_applicability_invalid"
        ):
            cli_dispatch._extract_applicability_facts(bad)


def test_group_f_docs_multi_requirement_unknown_access_preserves_sibling_facts():
    defn = check_contract.parse_check_definition("docs")
    source = check_contract.source_ref("commit", head_commit="a" * 40)
    rule = {"name": "docs", "version": "1", "sha256": "sha256:" + "1" * 64}

    # Case 1: inventory valid, links has explicit unknown access_id
    res_links_bad = execution._native_results(
        defn,
        {
            "status": "failed",
            "exit_code": 2,
            "executable": "lychee",
            "links_access_id": "bogus_links",
            "reason": "lychee_findings",
            "inventory": {
                "tool": "git",
                "exit_code": 0,
                "stdout": "README.md\0",
                "stderr": "",
            },
        },
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="run-multi-1",
        index=0,
    )
    assert len(res_links_bad) == 2
    inv_res, links_res = res_links_bad
    assert inv_res["status"] == "passed"
    assert inv_res["tool"] is not None
    assert inv_res["tool"]["access_id"] == "git/ls-files"
    assert links_res["status"] == "failed"
    assert links_res["native_exit_code"] == 2
    assert links_res["tool"] is None
    assert (
        links_res["evidence"]["tool_resolution_error"] == "observed_tool_access_unknown"
    )
    assert links_res["evidence"]["observed_access_id"] == "bogus_links"

    # Case 2: inventory has explicit unknown access_id, links valid -> sibling preserved!
    res_inv_bad = execution._native_results(
        defn,
        {
            "status": "passed",
            "exit_code": 0,
            "executable": "lychee",
            "stdout": "0 errors\n",
            "stderr": "",
            "inventory": {
                "tool": "git",
                "access_id": "bogus_inventory",
                "exit_code": 0,
                "stdout": "README.md\0",
                "stderr": "",
            },
        },
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="run-multi-2",
        index=1,
    )
    assert len(res_inv_bad) == 2
    inv_res2, links_res2 = res_inv_bad
    assert inv_res2["status"] == "passed"
    assert inv_res2["native_exit_code"] == 0
    assert inv_res2["tool"] is None
    assert (
        inv_res2["evidence"]["tool_resolution_error"] == "observed_tool_access_unknown"
    )
    assert inv_res2["evidence"]["observed_access_id"] == "bogus_inventory"
    assert links_res2["status"] == "passed"
    assert links_res2["tool"] is not None
    assert links_res2["tool"]["access_id"] == "lychee/docs"


def test_group_f_real_hygiene_and_workflow_adapters_consume_shared_native_checks(
    tmp_path, monkeypatch
):
    from engineering_ci import hygiene as hygiene_mod
    from engineering_ci import workflow_analysis

    # 1. Verify rc0 + advisory opt-in works cleanly (no blanket forbid_findings_on_zero)
    rc0_adv = native_checks.reduce_native_diagnostics(
        "forwarding",
        exit_code=0,
        findings=[{"path": "src/pkg/mod.py", "message": "pure re-export"}],
        advisory_on_zero=True,
    )
    assert rc0_adv.outcome == "advisory"
    assert rc0_adv.advisory is True
    assert rc0_adv.malformed is False

    # 2. Spy on native_checks.reduce_native_diagnostics across real hygiene.run()
    #    and workflow_analysis.script_report()!
    reduced_calls: list[str] = []
    real_reduce = native_checks.reduce_native_diagnostics

    def spy_reduce(check_name, **kwargs):
        reduced_calls.append(check_name)
        return real_reduce(check_name, **kwargs)

    monkeypatch.setattr(native_checks, "reduce_native_diagnostics", spy_reduce)

    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 88\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "code change")
    head = _git(repo, "rev-parse", "HEAD").strip()
    cs = selection.changeset(repo, base=base, head=head, mode="commit")

    def fake_hyg_runner(argv, cwd, data=None):
        if argv[0] == "git":
            return hygiene_mod._run(argv, cwd, data)
        if argv[0] == "vulture":
            return subprocess.CompletedProcess(argv, 3, "unused var\n", "")
        if argv[0] == "tach":
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")
        return subprocess.CompletedProcess(argv, 127, "", "not found")

    hyg_cfg = hygiene_mod._parse_config_bytes(
        b'schema_version = 1\nchecks = ["vulture", "tach"]\n'
    )
    hyg_report = hygiene_mod.run(cs, hyg_cfg, root=repo, runner=fake_hyg_runner)
    by_name = {c["name"]: c for c in hyg_report["checks"]}
    assert by_name["vulture"]["status"] == "advisory"
    assert by_name["vulture"]["reason"] == "vulture_findings"
    assert by_name["tach"]["status"] == "passed"
    assert "vulture" in reduced_calls
    assert "tach" in reduced_calls

    # 3. workflow_analysis real classifiers consume native_checks.reduce_native_diagnostics
    al_report = workflow_analysis.script_report(
        workflow_analysis.actionlint_policy([".github/workflows/ci.yml"]),
        exit_code=0,
        stdout="",
    )
    assert al_report["outcome"] == "clean"
    sc_report = workflow_analysis.script_report(
        workflow_analysis.shellcheck_policy(["scripts/a.sh"]),
        exit_code=1,
        stdout=json.dumps(
            {
                "comments": [
                    {
                        "file": "scripts/a.sh",
                        "line": 1,
                        "column": 1,
                        "level": "warning",
                        "code": 2086,
                        "message": "quote",
                    }
                ]
            }
        ),
    )
    assert sc_report["outcome"] == "findings"
    zz_report = workflow_analysis.script_report(
        workflow_analysis.zizmor_policy([".github/workflows/ci.yml"]),
        exit_code=0,
        stdout="[]",
    )
    assert zz_report["outcome"] == "clean"
    assert "actionlint" in reduced_calls
    assert "shellcheck" in reduced_calls
    assert "zizmor" in reduced_calls

    # 4. Unified check_contract version authority rejects bool/float in validate_result
    for bad_ver in (True, 1.0):
        with pytest.raises(check_contract.CheckContractError):
            check_contract.validate_result(
                {
                    "kind": check_contract.RESULT_KIND,
                    "schema_version": bad_ver,
                    "check": {"check_id": "eci/hygiene/docs", "definition_version": 1},
                }
            )
        with pytest.raises(check_contract.CheckContractError):
            check_contract.validate_definition(
                {"check_id": "eci/hygiene/docs", "definition_version": bad_ver}
            )


def _find_real_tach_cmd() -> list[str] | None:
    import shutil

    candidates: list[list[str]] = []
    if shutil.which("tach"):
        candidates.append(["tach"])
    if shutil.which("uvx"):
        candidates.append(["uvx", "--offline", "--from", "tach==0.35.3", "tach"])
    for cmd in candidates:
        try:
            probe = subprocess.run(
                [*cmd, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if (
            probe.returncode == 0
            and probe.stdout.strip() == f"tach {planning_scope.LOCKED_TACH_VERSION}"
        ):
            return cmd
    return None


@pytest.mark.parametrize(
    ("exact", "outcome"),
    [("true", "native_tach"), ('"invalid"', "native_tach_failed")],
    ids=["valid-config", "rejected-config"],
)
def test_native_map_requires_the_declared_pyproject_to_parse(tmp_path, exact, outcome):
    tach_cmd = _find_real_tach_cmd()
    if tach_cmd is None:
        pytest.skip("locked Tach is unavailable")
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/core.py").write_text("VALUE = 8\n", encoding="utf-8")
    (tmp_path / "src/pkg/app.py").write_text(
        "from pkg.core import VALUE\nRESULT = VALUE + 1\n", encoding="utf-8"
    )
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.tach]\nsource_roots = ["src"]\nexact = {exact}\n'
        '[[tool.tach.modules]]\npath = "pkg.core"\ndepends_on = []\n'
        '[[tool.tach.modules]]\npath = "pkg.app"\ndepends_on = ["pkg.core"]\n',
        encoding="utf-8",
    )
    if native_checks.tach_map_argv(tach_cmd, "pyproject.toml") is None:
        pytest.skip("the installed Tach runtime has no adjacent Python interpreter")
    graph = planning_scope.observe_tach_impact_graph(
        tmp_path, "pyproject.toml", use_native_cli=True, tach_executable=tach_cmd
    )
    assert graph.status == outcome, (graph.native_argv, graph.native_stderr)
    if outcome == "native_tach":
        assert graph.file_reverse["src/pkg/core.py"] == ("src/pkg/app.py",)
        assert graph.native_exit_code == 0
    else:
        assert graph.graph_digest is None
        assert graph.reason == "tach_native_config_parse_failed"
        assert graph.native_exit_code == native_checks.TACH_CONFIG_EXIT


def test_group_a_real_locked_tach_0353_on_git_tree_vs_live_worktree(tmp_path):
    """Execute real locked tach==0.35.3 against a materialized Git Tree differing from live checkout."""
    tach_cmd = _find_real_tach_cmd()
    if tach_cmd is None:
        pytest.skip("real tach CLI not installed in this environment")

    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    # In committed tree, extra.py genuinely imports pkg.core (even though tach.toml
    # declares depends_on = [] for pkg.extra). Real tach map discovers this import!
    (repo / "src" / "pkg" / "extra.py").write_text(
        "from pkg.core import VALUE\nEXTRA = VALUE + 1\n", encoding="utf-8"
    )
    (repo / "tests" / "test_extra.py").write_text(
        "def test_extra(): assert True\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        "[[modules]]\n"
        'path = "pkg.core"\n'
        "depends_on = []\n"
        "[[modules]]\n"
        'path = "pkg.app"\n'
        'depends_on = ["pkg.core"]\n'
        "[[modules]]\n"
        'path = "pkg.extra"\n'
        "depends_on = []\n",
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'framework = "pytest"\n'
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        "strict_modules = true\n"
        'checks = ["hygiene"]\n'
        "[module_tests]\n"
        '"pkg.core" = ["tests.test_core"]\n'
        '"pkg.app" = ["tests.test_app"]\n'
        '"pkg.extra" = ["tests.test_extra"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "real tach v1")
    base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update core")
    head = _git(repo, "rev-parse", "HEAD").strip()

    # Mutate live worktree to remove extra.py's import and add a live-only test!
    (repo / "src" / "pkg" / "extra.py").write_text("EXTRA = 0\n", encoding="utf-8")
    (repo / "tests" / "test_live_only.py").write_text(
        "def test_live(): assert True\n", encoding="utf-8"
    )

    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    sel = selection.select(
        cs, cfg, root=repo, use_native_tach=True, tach_executable=tach_cmd
    )
    assert sel.impact_graph is not None
    assert sel.impact_graph.status == "native_tach"
    assert sel.impact_graph.source_origin == "git_materialized_tree"
    assert sel.impact_graph.tool_version is not None
    assert sel.impact_graph.tool_version.startswith("0.35.")
    assert sel.impact_graph.file_graph_digest is not None
    assert sel.impact_graph.native_stdout_sha256 is not None
    # Real tach map against the materialized Git Tree discovers src/pkg/extra.py!
    assert "src/pkg/extra.py" in sel.impact_graph.file_reverse.get(
        "src/pkg/core.py", ()
    )
    assert sel.tests == ("tests.test_app", "tests.test_core", "tests.test_extra")

    plan_payload = selection.plan(
        sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
        tach_executable=tach_cmd,
    )
    assert "tests.test_live_only" not in plan_payload["inputs"]["tach"]["all_tests"]
    assert plan_payload["inputs"]["tach"]["graph_status"] == "native_tach"
    assert plan_payload["inputs"]["tach"]["file_graph_digest"] == (
        sel.impact_graph.file_graph_digest
    )
    plan_contract.validate(plan_payload, root=repo, tach_executable=tach_cmd)


def test_a3_n01_tach_version_probe_facts_and_consumer_semantics(tmp_path):
    """A3-N01: version probe preserves argv/exit/stderr/version without breaking verifier semantics."""
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "pkg" / "core.py").write_text("VALUE = 99\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "update core for a3-n01")
    head = _git(repo, "rev-parse", "HEAD").strip()
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}").strip()

    expected_version_argv = (*planning_scope.LOCKED_TACH_ARGV, "--version")
    expected_map_argv = tuple(
        native_checks.tach_map_argv(planning_scope.LOCKED_TACH_ARGV, "tach.toml") or ()
    )
    valid_map_bytes = json.dumps({"src/pkg/core.py": ["src/pkg/app.py"]}).encode(
        "utf-8"
    )
    lock_tail = "error: Could not acquire lock\n"
    long_lock_stderr = (b"x" * 1200) + lock_tail.encode("utf-8")

    # 1. Real nonexistent executable (real subprocess launch, no runner double)
    missing_bin = "definitely-missing-tach-binary-a3n01"
    obs_missing = planning_scope.observe_tach_impact_graph(
        repo,
        "tach.toml",
        tree=tree,
        use_native_cli=True,
        tach_executable=missing_bin,
    )
    assert obs_missing.status == "native_tach_failed"
    assert obs_missing.native_tach_status == "unavailable"
    assert obs_missing.reason == "tach_cli_unavailable"
    assert obs_missing.tool_version is None
    assert obs_missing.native_argv == (missing_bin, "--version")
    assert obs_missing.native_exit_code is None
    assert obs_missing.native_stdout_sha256 is None
    assert obs_missing.native_stderr

    # 2-5. Controlled probe failure modes: each invokes probe once and never starts Map
    def _make_probe_failure_runner(mode: str, calls: list[list[str]]):
        def _runner(argv: list[str], cwd: Path):
            calls.append(list(argv))
            if mode == "oserror":
                raise OSError("exec format error: simulated launch failure")
            if mode == "rc2":
                return subprocess.CompletedProcess(
                    argv, 2, stdout=b"", stderr=long_lock_stderr
                )
            if mode == "unparseable":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=b"tach dev-snapshot\n",
                    stderr=b"note: no semver\n",
                )
            if mode == "wrong_version":
                return subprocess.CompletedProcess(
                    argv, 0, stdout="tach 0.34.0\n", stderr=""
                )
            raise AssertionError(f"unexpected mode: {mode}")

        return _runner

    probe_cases = [
        ("oserror", "unavailable", "tach_cli_error", None, None, "exec format error"),
        ("rc2", "unavailable", "tach_version_probe_exit_2", None, 2, lock_tail),
        (
            "unparseable",
            "version_mismatch",
            "tach_version_unparseable",
            None,
            0,
            "note: no semver\n",
        ),
        (
            "wrong_version",
            "version_mismatch",
            "tach_version_mismatch",
            "0.34.0",
            0,
            None,
        ),
    ]
    for (
        mode,
        exp_native_status,
        exp_reason,
        exp_ver,
        exp_rc,
        exp_err_sub,
    ) in probe_cases:
        calls: list[list[str]] = []
        obs = planning_scope.observe_tach_impact_graph(
            repo,
            "tach.toml",
            tree=tree,
            use_native_cli=True,
            runner=_make_probe_failure_runner(mode, calls),
        )
        assert calls == [list(expected_version_argv)]
        assert obs.status == "native_tach_failed"
        assert obs.native_tach_status == exp_native_status
        assert obs.reason == exp_reason
        assert obs.tool_version == exp_ver
        assert obs.native_argv == expected_version_argv
        assert obs.native_exit_code == exp_rc
        assert obs.native_stdout_sha256 is None
        if exp_err_sub is None:
            assert obs.native_stderr is None
        else:
            assert obs.native_stderr is not None
            assert len(obs.native_stderr) <= 1024
            assert exp_err_sub in obs.native_stderr
            if mode == "rc2":
                assert len(obs.native_stderr) == 1024
                assert obs.native_stderr.endswith(lock_tail)

    # 6. Locked version success (bytes payload): exactly 1 probe + 1 Map, Map facts preserved
    good_calls: list[list[str]] = []

    def _good_runner(argv: list[str], cwd: Path):
        good_calls.append(list(argv))
        if "--version" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=f"tach {planning_scope.LOCKED_TACH_VERSION}\n".encode(),
                stderr=b"",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=valid_map_bytes, stderr=b"")

    obs_ok = planning_scope.observe_tach_impact_graph(
        repo, "tach.toml", tree=tree, use_native_cli=True, runner=_good_runner
    )
    assert good_calls == [list(expected_version_argv), list(expected_map_argv)]
    assert obs_ok.status == "native_tach"
    assert obs_ok.native_tach_status == "observed"
    assert obs_ok.tool_version == planning_scope.LOCKED_TACH_VERSION
    assert obs_ok.native_argv == expected_map_argv
    assert obs_ok.native_exit_code == 0
    assert obs_ok.native_stdout_sha256 is not None
    assert obs_ok.file_graph_digest is not None

    # 7. Plan failure projection preserves exact probe stage facts without running Map
    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    plan_fail_calls: list[list[str]] = []
    sel_fail = selection.select(
        cs,
        cfg,
        root=repo,
        use_native_tach=True,
        tach_runner=_make_probe_failure_runner("rc2", plan_fail_calls),
    )
    failed_plan = selection.plan(
        sel_fail,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
        tach_runner=_make_probe_failure_runner("rc2", plan_fail_calls),
    )
    assert plan_fail_calls == [list(expected_version_argv)]
    tach_in_fail = failed_plan["inputs"]["tach"]
    assert tach_in_fail["graph_status"] == "native_tach_failed"
    assert tach_in_fail["native_tach_status"] == "unavailable"
    assert tach_in_fail["reason"] == "tach_version_probe_exit_2"
    assert tach_in_fail["tool_version"] is None
    assert tach_in_fail["native_argv"] == list(expected_version_argv)
    assert tach_in_fail["native_exit_code"] == 2
    assert tach_in_fail["native_stderr"].endswith(lock_tail)

    # 8. Consumer verification on a genuine valid native Plan + CI Plan Bundle
    bundle_dir = tmp_path / "ci-plan-bundle"
    good_calls.clear()
    composed = cli_dispatch.compose_ci_plan(
        repo,
        cs,
        event="pull_request",
        requested_base=base,
        requested_head=head,
        bundle_dir=bundle_dir,
        run_id="a3-n01-run",
        run_attempt="1",
        use_native_tach=True,
        tach_runner=_good_runner,
    )
    valid_plan = composed["plan"]
    assert valid_plan is not None
    assert valid_plan["inputs"]["tach"]["graph_status"] == "native_tach"

    # 8a. Locked runner verifies both verify_plan_projection and read_ci_plan_bundle
    good_calls.clear()
    ver_ok = planning_verification.verify_plan_projection(
        valid_plan, root=repo, tach_runner=_good_runner
    )
    assert good_calls == [list(expected_version_argv), list(expected_map_argv)]
    assert ver_ok["status"] == "verified"
    assert ver_ok["tach_graph_verification"] == {"status": "verified", "reason": None}

    good_calls.clear()
    bundle_ok = cli_dispatch.read_ci_plan_bundle(
        bundle_dir,
        expected_event="pull_request",
        expected_base_sha=base,
        expected_head_sha=head,
        expected_tree=tree,
        expected_run_id="a3-n01-run",
        expected_run_attempt="1",
        verify_plan=True,
        root=repo,
        tach_runner=_good_runner,
    )
    assert good_calls == [list(expected_version_argv), list(expected_map_argv)]
    assert bundle_ok["plan_verification"]["status"] == "verified"
    assert bundle_ok["plan_verification"]["tach_graph_verification"] == {
        "status": "verified",
        "reason": None,
    }

    # 8b. All probe failures project to unverifiable (never tach_graph_observation_mismatch)
    ver_missing = planning_verification.verify_plan_projection(
        valid_plan, root=repo, tach_executable=missing_bin
    )
    assert ver_missing["status"] == "unverifiable"
    assert ver_missing["reason"] == "tach_cli_unavailable"
    assert ver_missing["tach_graph_verification"] == {
        "status": "unverifiable",
        "reason": "tach_cli_unavailable",
    }
    bundle_missing = cli_dispatch.read_ci_plan_bundle(
        bundle_dir,
        expected_event="pull_request",
        expected_base_sha=base,
        expected_head_sha=head,
        expected_tree=tree,
        verify_plan=True,
        root=repo,
        tach_executable=missing_bin,
    )
    assert bundle_missing["plan_verification"]["status"] == "unverifiable"
    assert bundle_missing["plan_verification"]["reason"] == "tach_cli_unavailable"
    assert bundle_missing["plan_verification"]["tach_graph_verification"] == {
        "status": "unverifiable",
        "reason": "tach_cli_unavailable",
    }

    for mode, _exp_ns, exp_reason, _exp_ver, _exp_rc, _exp_err in probe_cases:
        v_calls: list[list[str]] = []
        ver_probe = planning_verification.verify_plan_projection(
            valid_plan,
            root=repo,
            tach_runner=_make_probe_failure_runner(mode, v_calls),
        )
        assert v_calls == [list(expected_version_argv)]
        assert ver_probe["status"] == "unverifiable"
        assert ver_probe["reason"] == exp_reason
        assert ver_probe["tach_graph_verification"] == {
            "status": "unverifiable",
            "reason": exp_reason,
        }

        b_calls: list[list[str]] = []
        bundle_probe = cli_dispatch.read_ci_plan_bundle(
            bundle_dir,
            expected_event="pull_request",
            expected_base_sha=base,
            expected_head_sha=head,
            expected_tree=tree,
            verify_plan=True,
            root=repo,
            tach_runner=_make_probe_failure_runner(mode, b_calls),
        )
        assert b_calls == [list(expected_version_argv)]
        assert bundle_probe["plan_verification"]["status"] == "unverifiable"
        assert bundle_probe["plan_verification"]["reason"] == exp_reason
        assert bundle_probe["plan_verification"]["tach_graph_verification"] == {
            "status": "unverifiable",
            "reason": exp_reason,
        }

    # 8c. Actual Map failures and graph mismatches MUST STILL raise fail-closed errors
    def _map_fail_runner(map_kind: str):
        def _runner(argv: list[str], cwd: Path):
            if "--version" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=f"tach {planning_scope.LOCKED_TACH_VERSION}\n",
                    stderr="",
                )
            if map_kind == "exit1":
                return subprocess.CompletedProcess(
                    argv, 1, stdout=b"", stderr=b"map failed"
                )
            if map_kind == "invalid_json":
                return subprocess.CompletedProcess(
                    argv, 0, stdout=b"{not-json", stderr=b""
                )
            if map_kind == "different_graph":
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"src/pkg/core.py": []}).encode("utf-8"),
                    stderr=b"",
                )
            raise AssertionError(map_kind)

        return _runner

    for map_kind, expected_exc in (
        ("exit1", "tach_graph_observation_mismatch"),
        ("invalid_json", "tach_graph_observation_mismatch"),
        ("different_graph", "tach_graph_digest_mismatch"),
    ):
        with pytest.raises(
            planning_verification.PlanVerificationError, match=expected_exc
        ):
            planning_verification.verify_plan_projection(
                valid_plan, root=repo, tach_runner=_map_fail_runner(map_kind)
            )
        with pytest.raises(cli_dispatch.DispatchError, match=expected_exc):
            cli_dispatch.read_ci_plan_bundle(
                bundle_dir,
                expected_event="pull_request",
                expected_base_sha=base,
                expected_head_sha=head,
                expected_tree=tree,
                verify_plan=True,
                root=repo,
                tach_runner=_map_fail_runner(map_kind),
            )


def _init_dual_module_ab_base(
    repo: Path,
    *,
    include_obsolete: bool = False,
    include_hygiene: bool = False,
    checks: tuple[str, ...] = (),
    extra_top_toml: str = "",
    extra_selection_toml: str = "",
    commit_message: str = "base",
) -> tuple[str, str]:
    """Initialize the shared 7-blob pkg.a/pkg.b Git base repo without second commit."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "ECI Test")
    _git(repo, "config", "user.email", "eci@example.invalid")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (repo / "src" / "pkg" / "b.py").write_text(
        "B = 1\n", encoding="utf-8", newline="\n"
    )
    if include_obsolete:
        (repo / "src" / "pkg" / "obsolete.py").write_text(
            "OLD = 1\n", encoding="utf-8", newline="\n"
        )
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from pkg.b import B\ndef test_b():\n    assert B == 1\n",
        encoding="utf-8",
        newline="\n",
    )
    tach_text = (
        'source_roots = ["src"]\n'
        '[[modules]]\npath = "pkg.a"\ndepends_on = []\n'
        '[[modules]]\npath = "pkg.b"\ndepends_on = []\n'
    )
    if include_obsolete:
        tach_text += '[[modules]]\npath = "pkg.obsolete"\ndepends_on = []\n'
    (repo / "tach.toml").write_text(tach_text, encoding="utf-8", newline="\n")
    if include_hygiene:
        (repo / "ci-hygiene.toml").write_text(
            'schema_version = 1\nchecks = ["whitespace"]\n',
            encoding="utf-8",
            newline="\n",
        )
    sel_text = (
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\n'
        f"checks = {json.dumps(list(checks))}\n"
        f"{extra_top_toml}"
        "[module_tests]\n"
        '"pkg.a" = ["tests.test_a"]\n'
        '"pkg.b" = ["tests.test_b"]\n'
    )
    if include_obsolete:
        sel_text += '"pkg.obsolete" = ["tests.test_a"]\n'
    if extra_selection_toml:
        sel_text += extra_selection_toml
    (repo / "ci-selection.toml").write_text(sel_text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", commit_message)
    base = _git(repo, "rev-parse", "HEAD").strip()
    return base, sel_text


def _init_dual_module_ab_repo(
    repo: Path,
    *,
    include_obsolete: bool = False,
    checks: tuple[str, ...] = (),
    extra_top_toml: str = "",
    extra_selection_toml: str = "",
) -> tuple[str, str, str]:
    """Initialize a real Git repo with independent pkg.a/pkg.b where head breaks test_b."""
    base, _ = _init_dual_module_ab_base(
        repo,
        include_obsolete=include_obsolete,
        include_hygiene=True,
        checks=checks,
        extra_top_toml=extra_top_toml,
        extra_selection_toml=extra_selection_toml,
        commit_message="base",
    )

    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # comment\n", encoding="utf-8", newline="\n"
    )
    (repo / "src" / "pkg" / "b.py").write_text(
        "B = 999\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change a and break b")
    head = _git(repo, "rev-parse", "HEAD").strip()
    head_tree = _git(repo, "rev-parse", f"{head}^{{tree}}").strip()
    return base, head, head_tree


def _write_pinned_plan_bundle(
    bundle_dir: Path, template_bundle: Path, plan_doc: dict
) -> Path:
    """Clone a composed bundle manifest and pin ``plan_doc`` bytes/SHA-256."""
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    shutil.copytree(template_bundle, bundle_dir)
    raw = json.dumps(plan_doc, sort_keys=True, indent=2).encode("utf-8")
    (bundle_dir / "plan.json").write_bytes(raw)
    manifest_path = bundle_dir / "plan-bundle-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["plan_sha256"] = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    manifest["selection_summary"] = cli_dispatch._selection_summary_from_plan(plan_doc)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return bundle_dir


def test_f03_r8_single_source_strong_verification_index_unborn_origin_deleted(
    tmp_path, monkeypatch
):
    """F03-R8: strong single-Source comparison, alternate/unborn index, origin/status & deleted scope."""
    repo = tmp_path / "repo"
    base, head, head_tree = _init_dual_module_ab_repo(repo, include_obsolete=True)

    cfg = selection.load_config(repo / "ci-selection.toml")
    real_cs = selection.changeset(repo, base=base, head=head, mode="commit")
    full_sel = selection.select(real_cs, cfg, root=repo)
    full_plan = selection.plan(
        full_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    assert full_plan["selection"]["tests"] == ["tests.test_a", "tests.test_b"]
    full_exec = execution.execute(full_plan, root=repo)
    assert full_exec["status"] == "failed"
    assert full_exec["exit_code"] == 1

    # 2. Omitted-path counterexample: internally consistent shrunk Plan MUST be rejected
    # before launching any native pytest invocation across validate, verify, Host, Dagger-ODB, Bundle
    shrunk_cs = replace(real_cs, paths=("src/pkg/a.py",))
    shrunk_sel = selection.select(shrunk_cs, cfg, root=repo)
    shrunk_plan = selection.plan(
        shrunk_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    assert shrunk_plan["selection"]["tests"] == ["tests.test_a"]

    pytest_launched = []
    real_run_tests = selection.run_tests

    def _spy_run_tests(*args, **kwargs):
        pytest_launched.append(args)
        return real_run_tests(*args, **kwargs)

    monkeypatch.setattr(selection, "run_tests", _spy_run_tests)
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(shrunk_plan, root=repo)
    with pytest.raises(
        planning_verification.PlanVerificationError, match="comparison_scope_mismatch"
    ):
        planning_verification.verify_plan_projection(shrunk_plan, root=repo)
    # Dagger ODB path calls execution.validate_plan(scoped_plan, root=directory)
    with pytest.raises(execution.ExecutionError, match="comparison_scope_mismatch"):
        execution.validate_plan(shrunk_plan, root=repo)
    # Non-ODB validate_plan(root=None) stays structural and does not crash
    assert execution.validate_plan(shrunk_plan) is shrunk_plan

    rejected_host = execution.execute(shrunk_plan, root=repo)
    assert rejected_host["status"] == "not_executed"
    assert rejected_host["reason"] == "comparison_scope_mismatch"
    assert pytest_launched == []

    # Bundle producer (compose_ci_plan) rejects shrunk ChangeSet directly
    bundle_dir = tmp_path / "shrunk-bundle"
    with pytest.raises(cli_dispatch.DispatchError, match="comparison_scope_mismatch"):
        cli_dispatch.compose_ci_plan(
            repo,
            shrunk_cs,
            event="pull_request",
            requested_base=base,
            requested_head=head,
            bundle_dir=bundle_dir,
            run_id="r8-run",
            run_attempt="1",
            use_native_tach=False,
        )
    # Bundle reader (read_ci_plan_bundle) also rejects a digest-pinned shrunk Plan on disk
    valid_bundle = tmp_path / "shrunk-on-disk-bundle"
    cli_dispatch.compose_ci_plan(
        repo,
        real_cs,
        event="pull_request",
        requested_base=base,
        requested_head=head,
        bundle_dir=valid_bundle,
        run_id="r8-run",
        run_attempt="1",
        use_native_tach=False,
    )
    shrunk_raw = json.dumps(shrunk_plan, sort_keys=True, indent=2).encode("utf-8")
    (valid_bundle / "plan.json").write_bytes(shrunk_raw)
    sb_manifest_p = valid_bundle / "plan-bundle-manifest.json"
    sb_manifest = json.loads(sb_manifest_p.read_text(encoding="utf-8"))
    sb_manifest["plan_sha256"] = f"sha256:{hashlib.sha256(shrunk_raw).hexdigest()}"
    sb_manifest["selection_summary"] = cli_dispatch._selection_summary_from_plan(
        shrunk_plan
    )
    sb_manifest_p.write_text(json.dumps(sb_manifest, indent=2), encoding="utf-8")
    with pytest.raises(cli_dispatch.DispatchError, match="comparison_scope_mismatch"):
        cli_dispatch.read_ci_plan_bundle(
            valid_bundle,
            expected_event="pull_request",
            expected_base_sha=base,
            expected_head_sha=head,
            expected_tree=head_tree,
            verify_plan=True,
            root=repo,
        )
    monkeypatch.setattr(selection, "run_tests", real_run_tests)

    # 3. Origin & comparison_status downgrade attempts
    forged_origin = json.loads(json.dumps(full_plan))
    forged_origin["selection"]["decision_origin"] = "forged"
    with pytest.raises(plan_contract.PlanError, match="decision_origin_unsupported"):
        plan_contract.validate(forged_origin, root=repo)

    # Shrunk plan cannot escape comparison check by deleting decision_origin or setting explicit
    for mutated_origin in (None, "explicit"):
        evade = json.loads(json.dumps(shrunk_plan))
        if mutated_origin is None:
            del evade["selection"]["decision_origin"]
        else:
            evade["selection"]["decision_origin"] = mutated_origin
        with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
            plan_contract.validate(evade, root=repo)

    # Shrunk non-escalated plan cannot escape by downgrading comparison_status to incomplete
    evade_incomplete = json.loads(json.dumps(shrunk_plan))
    evade_incomplete["git"]["comparison_status"] = "incomplete"
    evade_incomplete["git"]["comparison_reason"] = "simulated"
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(evade_incomplete, root=repo)
    evade_exec = execution.execute(evade_incomplete, root=repo)
    assert evade_exec["status"] == "not_executed"
    assert evade_exec["reason"] == "comparison_scope_mismatch"

    # Legitimate escalated incomplete plan (real producer) stays unverifiable (not rejected)
    esc_incomplete = selection.plan(
        selection.select(
            replace(real_cs, complete=False, error="baseline_unknown"),
            cfg,
            root=repo,
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    esc_proof = planning_verification.verify_plan_projection(esc_incomplete, root=repo)
    assert esc_proof["status"] == "unverifiable"
    assert esc_proof["reason"] == "changeset_incomplete"

    # Legitimate explicit standalone selection with honest git comparison passes execution
    explicit_sel = planning_scope.Selection(
        changeset=real_cs,
        tests=("tests.test_a",),
        checks=(),
        escalated=False,
        status="targeted",
        config_digest=None,
    )
    explicit_plan = selection.plan(
        explicit_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    assert explicit_plan["selection"]["decision_origin"] == "explicit"
    explicit_proof = planning_verification.verify_plan_projection(
        explicit_plan, root=repo
    )
    assert explicit_proof["status"] == "unverifiable"
    assert explicit_proof["reason"] == "explicit_selection_unbound"
    explicit_exec = execution.execute(explicit_plan, root=repo)
    assert explicit_exec["status"] == "passed"

    # Bundle reader rejects missing, explicit, or unknown origin on plan_mode="selected"
    sel_bundle = tmp_path / "selected-bundle"
    cli_dispatch.compose_ci_plan(
        repo,
        real_cs,
        event="pull_request",
        requested_base=base,
        requested_head=head,
        bundle_dir=sel_bundle,
        run_id="r8-sel",
        run_attempt="1",
        use_native_tach=False,
    )
    manifest_p = sel_bundle / "plan-bundle-manifest.json"
    plan_p = sel_bundle / "plan.json"
    orig_manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    orig_plan_obj = json.loads(plan_p.read_text(encoding="utf-8"))
    assert orig_manifest["plan_mode"] == "selected"
    for bad_origin in (None, "explicit", "unknown_origin"):
        mutated = json.loads(json.dumps(orig_plan_obj))
        if bad_origin is None:
            del mutated["selection"]["decision_origin"]
        else:
            mutated["selection"]["decision_origin"] = bad_origin
        raw_mut = json.dumps(mutated, sort_keys=True, indent=2).encode("utf-8")
        plan_p.write_bytes(raw_mut)
        mut_manifest = json.loads(json.dumps(orig_manifest))
        mut_manifest["plan_sha256"] = f"sha256:{hashlib.sha256(raw_mut).hexdigest()}"
        manifest_p.write_text(json.dumps(mut_manifest, indent=2), encoding="utf-8")
        with pytest.raises(
            cli_dispatch.DispatchError,
            match="plan_bundle_automatic_selection_required|decision_origin_unsupported",
        ):
            cli_dispatch.read_ci_plan_bundle(sel_bundle, verify_plan=False)

    # 4. Alternate Index: two valid distinct Index Trees on the same clean worktree
    alt_repo = tmp_path / "alt_repo"
    alt_repo.mkdir()
    _git(alt_repo, "init", "-q", "-b", "main")
    _git(alt_repo, "config", "user.name", "ECI Test")
    _git(alt_repo, "config", "user.email", "eci@example.invalid")
    _git(alt_repo, "config", "core.autocrlf", "false")
    (alt_repo / ".gitignore").write_text(
        "tests/test_alt.py\n", encoding="utf-8", newline="\n"
    )
    (alt_repo / "src" / "pkg").mkdir(parents=True)
    (alt_repo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (alt_repo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (alt_repo / "tests").mkdir(parents=True)
    (alt_repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8",
        newline="\n",
    )
    (alt_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (alt_repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (alt_repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(alt_repo, "add", "-A")
    _git(alt_repo, "commit", "-qm", "alt base")
    alt_base = _git(alt_repo, "rev-parse", "HEAD").strip()

    # Create ignored test_alt.py on disk; default index ignores it, alt index tracks it with -f
    (alt_repo / "tests" / "test_alt.py").write_text(
        "def test_alt():\n    assert True\n", encoding="utf-8", newline="\n"
    )
    alt_index = tmp_path / "alt.index"
    alt_index.write_bytes((alt_repo / ".git" / "index").read_bytes())
    alt_env = {**os.environ, "GIT_INDEX_FILE": str(alt_index)}
    subprocess.run(
        ["git", "add", "-f", "tests/test_alt.py"], cwd=alt_repo, env=alt_env, check=True
    )

    alt_cfg = selection.load_config(alt_repo / "ci-selection.toml")
    default_cs = selection.changeset(alt_repo, base=alt_base, mode="index")
    alt_cs = selection.changeset(
        alt_repo, base=alt_base, mode="index", index_file=alt_index
    )
    assert default_cs.index_tree != alt_cs.index_tree
    assert default_cs.paths == ()
    assert alt_cs.paths == ("tests/test_alt.py",)

    def _simple_tach_runner(argv, _cwd):
        if "--version" in argv:
            return subprocess.CompletedProcess(
                argv, 0, f"tach {planning_scope.LOCKED_TACH_VERSION}\n", ""
            )
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    default_plan = selection.plan(
        selection.select(
            default_cs,
            alt_cfg,
            root=alt_repo,
            use_native_tach=True,
            tach_runner=_simple_tach_runner,
        ),
        config=alt_cfg,
        config_path=alt_repo / "ci-selection.toml",
        root=alt_repo,
        use_native_tach=True,
        tach_runner=_simple_tach_runner,
    )
    alt_plan = selection.plan(
        selection.select(
            alt_cs,
            alt_cfg,
            root=alt_repo,
            use_native_tach=True,
            tach_runner=_simple_tach_runner,
        ),
        config=alt_cfg,
        config_path=alt_repo / "ci-selection.toml",
        root=alt_repo,
        use_native_tach=True,
        tach_runner=_simple_tach_runner,
    )
    assert (
        planning_verification.verify_plan_projection(
            default_plan, root=alt_repo, tach_runner=_simple_tach_runner
        )["status"]
        == "verified"
    )
    assert (
        planning_verification.verify_plan_projection(
            alt_plan, root=alt_repo, tach_runner=_simple_tach_runner
        )["status"]
        == "verified"
    )
    alt_exec = execution.execute(alt_plan, root=alt_repo)
    assert alt_exec["status"] == "passed"

    # Real contradiction on alternate index is rejected
    bad_alt_cs = replace(alt_cs, paths=())
    bad_alt_plan = selection.plan(
        selection.select(bad_alt_cs, alt_cfg, root=alt_repo),
        config=alt_cfg,
        config_path=alt_repo / "ci-selection.toml",
        root=alt_repo,
    )
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(bad_alt_plan, root=alt_repo)

    # 5. Unborn Index: valid base_tree without commits verifies and executes; contradiction rejected
    unborn_repo = tmp_path / "unborn_repo"
    unborn_repo.mkdir()
    _git(unborn_repo, "init", "-q", "-b", "main")
    _git(unborn_repo, "config", "user.name", "ECI Test")
    _git(unborn_repo, "config", "user.email", "eci@example.invalid")
    _git(unborn_repo, "config", "core.autocrlf", "false")
    (unborn_repo / "src" / "pkg").mkdir(parents=True)
    (unborn_repo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (unborn_repo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (unborn_repo / "tests").mkdir(parents=True)
    (unborn_repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8",
        newline="\n",
    )
    (unborn_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (unborn_repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (unborn_repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(unborn_repo, "add", "-A")
    unborn_cfg = selection.load_config(unborn_repo / "ci-selection.toml")
    unborn_cs = selection.changeset(unborn_repo, base="HEAD", mode="index")
    assert unborn_cs.baseline_status == "unborn"
    assert unborn_cs.base_commit is None
    assert unborn_cs.base_tree is not None
    unborn_plan = selection.plan(
        selection.select(
            unborn_cs,
            unborn_cfg,
            root=unborn_repo,
            use_native_tach=True,
            tach_runner=_simple_tach_runner,
        ),
        config=unborn_cfg,
        config_path=unborn_repo / "ci-selection.toml",
        root=unborn_repo,
        use_native_tach=True,
        tach_runner=_simple_tach_runner,
    )
    assert (
        planning_verification.verify_plan_projection(
            unborn_plan, root=unborn_repo, tach_runner=_simple_tach_runner
        )["status"]
        == "verified"
    )
    assert execution.execute(unborn_plan, root=unborn_repo)["status"] == "passed"

    bad_unborn_cs = replace(unborn_cs, paths=("src/pkg/a.py",))
    bad_unborn_plan = selection.plan(
        selection.select(bad_unborn_cs, unborn_cfg, root=unborn_repo),
        config=unborn_cfg,
        config_path=unborn_repo / "ci-selection.toml",
        root=unborn_repo,
    )
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(bad_unborn_plan, root=unborn_repo)

    # 6. Deletion scope: real deleted_paths contradiction raises; unknown deletion scope -> unverifiable
    (repo / "src" / "pkg" / "b.py").write_text("B = 1\n", encoding="utf-8")
    (repo / "src" / "pkg" / "obsolete.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "delete obsolete")
    del_head = _git(repo, "rev-parse", "HEAD").strip()
    del_cs = selection.changeset(repo, base=head, head=del_head, mode="commit")
    assert del_cs.deleted_paths == ("src/pkg/obsolete.py",)
    del_plan = selection.plan(
        selection.select(
            del_cs,
            cfg,
            root=repo,
            use_native_tach=True,
            tach_runner=_simple_tach_runner,
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
        tach_runner=_simple_tach_runner,
    )
    assert (
        planning_verification.verify_plan_projection(
            del_plan, root=repo, tach_runner=_simple_tach_runner
        )["status"]
        == "verified"
    )
    # Contradicting resolved deleted_paths raises comparison_scope_mismatch
    contradict_del = json.loads(json.dumps(del_plan))
    contradict_del["git"]["deleted_paths"] = []
    with pytest.raises(plan_contract.PlanError, match="comparison_scope_mismatch"):
        plan_contract.validate(contradict_del, root=repo)
    # Unknown deletion scope (deleted_scope_status="unknown", deleted_paths omitted)
    # still replays full decision against observed comparison while keeping unverifiable proof
    unknown_del = json.loads(json.dumps(del_plan))
    unknown_del["git"]["deleted_scope_status"] = "unknown"
    del unknown_del["git"]["deleted_paths"]
    unknown_del_proof = planning_verification.verify_plan_projection(
        unknown_del, root=repo, tach_runner=_simple_tach_runner
    )
    assert unknown_del_proof["status"] == "unverifiable"
    assert unknown_del_proof["reason"] == "deleted_paths_unverifiable"


def test_f03_r9_multi_ref_cli_per_ref_materialized_execution_and_prerequisites(
    tmp_path,
):
    """F03-R9: direct select --mode multi --run executes each Ref in its own materialized Tree."""

    def _run_cli(args: list[str], *, stdin_text: str | None = None):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        return subprocess.run(
            [sys.executable, "-P", "-m", "engineering_ci.cli", *args],
            cwd=ROOT,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _parse_summary(stderr: str) -> list[dict]:
        for line in reversed(stderr.splitlines()):
            if line.startswith("multi_ref_summary: "):
                return json.loads(line.removeprefix("multi_ref_summary: "))
        raise AssertionError(f"missing multi_ref_summary in stderr:\n{stderr}")

    # 1. Two Refs, different Trees, same test_a.py: Ref A fails, Ref B passes, checkout on B
    repo = tmp_path / "multi_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "ECI Test")
    _git(repo, "config", "user.email", "eci@example.invalid")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A == 1\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "-qb", "ref_a", base)
    (repo / "src" / "pkg" / "a.py").write_text("A = 999\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref a breaks test_a")
    head_a = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "-qb", "ref_b", base)
    (repo / "src" / "pkg" / "a.py").write_text("A = 1  # passing\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref b passes test_a")
    head_b = _git(repo, "rev-parse", "HEAD").strip()

    # Current checkout is ref_b (passing); both orders must fail and emit 2 separate JUnit XMLs
    for idx_ord, refs_arg in enumerate(
        (f"{base}:{head_a},{base}:{head_b}", f"{base}:{head_b},{base}:{head_a}")
    ):
        junit_target = tmp_path / f"junit_ord_{idx_ord}" / "report.xml"
        proc = _run_cli(
            [
                "select",
                "--root",
                str(repo),
                "--mode",
                "multi",
                "--refs",
                refs_arg,
                "--junit",
                str(junit_target),
                "--run",
            ]
        )
        assert proc.returncode == 1, proc.stderr
        summary = _parse_summary(proc.stderr)
        assert len(summary) == 2
        by_after = {item["after"]: item for item in summary}
        assert by_after[head_a]["exit_code"] == 1
        assert by_after[head_a]["executed"] is True
        assert by_after[head_b]["exit_code"] == 0
        assert by_after[head_b]["executed"] is True
        assert by_after[head_a]["tree"] != by_after[head_b]["tree"]
        assert by_after[head_a]["junit_path"] != by_after[head_b]["junit_path"]
        assert Path(by_after[head_a]["junit_path"]).is_file()
        assert Path(by_after[head_b]["junit_path"]).is_file()
        assert 'failures="1"' in Path(by_after[head_a]["junit_path"]).read_text(
            encoding="utf-8"
        )
        assert 'failures="0"' in Path(by_after[head_b]["junit_path"]).read_text(
            encoding="utf-8"
        )

    # 2. Same target Tree, two different baselines: both preserved with distinct JUnit XMLs
    junit_same = tmp_path / "junit_same_tree"
    proc_same = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_b},{head_a}:{head_b}",
            "--junit",
            str(junit_same),
            "--run",
        ]
    )
    assert proc_same.returncode == 0, proc_same.stderr
    same_summary = _parse_summary(proc_same.stderr)
    assert len(same_summary) == 2
    assert same_summary[0]["tree"] == same_summary[1]["tree"]
    assert same_summary[0]["before"] != same_summary[1]["before"]
    assert same_summary[0]["junit_path"] != same_summary[1]["junit_path"]

    # 3. Delete-only, unexecutable ref, empty no_changes (--allow-empty), mixed delete + pass
    zero = "0" * 40
    proc_del = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--stdin",
            "--allow-empty",
            "--run",
        ],
        stdin_text=f"(delete) {zero} refs/heads/old {head_b}\n",
    )
    assert proc_del.returncode == 3

    proc_bad = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{'f' * 40}",
            "--allow-empty",
            "--run",
        ]
    )
    assert proc_bad.returncode == 4

    proc_empty_refuse = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{head_b}:{head_b}",
            "--run",
        ]
    )
    assert proc_empty_refuse.returncode == 3

    proc_empty_allow = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{head_b}:{head_b}",
            "--allow-empty",
            "--run",
        ]
    )
    assert proc_empty_allow.returncode == 0

    proc_mixed = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--stdin",
            "--run",
        ],
        stdin_text=(
            f"(delete) {zero} refs/heads/gone {base}\n"
            f"refs/heads/ref_b {head_b} refs/heads/ref_b {base}\n"
        ),
    )
    assert proc_mixed.returncode == 0, proc_mixed.stderr
    mixed_summary = _parse_summary(proc_mixed.stderr)
    assert mixed_summary[0]["status"] == "ref_deleted"
    assert mixed_summary[0]["executed"] is False
    assert mixed_summary[1]["executed"] is True
    assert mixed_summary[1]["exit_code"] == 0

    # 4. --json, --list, and single-ref --run remain intact
    proc_json = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_a},{base}:{head_b}",
            "--json",
        ]
    )
    assert proc_json.returncode == 0
    assert json.loads(proc_json.stdout)["git"]["snapshot"] == "multi"
    proc_list = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_a},{base}:{head_b}",
            "--list",
        ]
    )
    assert proc_list.returncode == 0
    assert "tests.test_a" in proc_list.stdout
    proc_single = _run_cli(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "commit",
            "--base",
            base,
            "--head",
            head_b,
            "--run",
        ]
    )
    assert proc_single.returncode == 0

    # 5. unittest framework also executes in each Ref's materialized Tree (not checkout)
    ut_repo = tmp_path / "ut_repo"
    ut_repo.mkdir()
    _git(ut_repo, "init", "-q", "-b", "main")
    _git(ut_repo, "config", "user.name", "ECI Test")
    _git(ut_repo, "config", "user.email", "eci@example.invalid")
    _git(ut_repo, "config", "core.autocrlf", "false")
    (ut_repo / "src" / "pkg").mkdir(parents=True)
    (ut_repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (ut_repo / "src" / "pkg" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (ut_repo / "tests").mkdir(parents=True)
    (ut_repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (ut_repo / "tests" / "test_a.py").write_text(
        "import unittest\nfrom pkg.a import A\n"
        "class T(unittest.TestCase):\n    def test_a(self): self.assertEqual(A, 1)\n",
        encoding="utf-8",
    )
    (ut_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
    )
    (ut_repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "unittest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n',
        encoding="utf-8",
    )
    _git(ut_repo, "add", "-A")
    _git(ut_repo, "commit", "-qm", "ut base")
    ut_base = _git(ut_repo, "rev-parse", "HEAD").strip()

    _git(ut_repo, "checkout", "-qb", "ut_fail", ut_base)
    (ut_repo / "src" / "pkg" / "a.py").write_text("A = 2\n", encoding="utf-8")
    _git(ut_repo, "add", "-A")
    _git(ut_repo, "commit", "-qm", "ut fail")
    ut_fail = _git(ut_repo, "rev-parse", "HEAD").strip()

    _git(ut_repo, "checkout", "-qb", "ut_pass", ut_base)
    (ut_repo / "src" / "pkg" / "a.py").write_text("A = 1  # ok\n", encoding="utf-8")
    _git(ut_repo, "add", "-A")
    _git(ut_repo, "commit", "-qm", "ut pass")
    ut_pass = _git(ut_repo, "rev-parse", "HEAD").strip()

    proc_ut = _run_cli(
        [
            "select",
            "--root",
            str(ut_repo),
            "--mode",
            "multi",
            "--refs",
            f"{ut_base}:{ut_fail},{ut_base}:{ut_pass}",
            "--run",
        ]
    )
    assert proc_ut.returncode == 1, proc_ut.stderr

    # 6. Active DATA/PASS prerequisites execute via plan_executor and fail closed if omitted
    dep_repo = tmp_path / "dep_repo"
    dep_repo.mkdir()
    _git(dep_repo, "init", "-q", "-b", "main")
    _git(dep_repo, "config", "user.name", "ECI Test")
    _git(dep_repo, "config", "user.email", "eci@example.invalid")
    _git(dep_repo, "config", "core.autocrlf", "false")
    (dep_repo / "src" / "pkg").mkdir(parents=True)
    (dep_repo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (dep_repo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (dep_repo / "tests").mkdir(parents=True)
    (dep_repo / "tests" / "test_data.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def test_generated_data():\n"
        "    view = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR'])\n"
        "    assert (view / 'generated' / 'out.txt').read_text(encoding='utf-8') == 'ok\\n'\n",
        encoding="utf-8",
        newline="\n",
    )
    (dep_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (dep_repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
        newline="\n",
    )
    writer = (
        "import os; from pathlib import Path; "
        "p = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated' / 'out.txt'; "
        "p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b'ok\\n')"
    )
    data_sha = hashlib.sha256(b"ok\n").hexdigest()
    dep_cfg_ok = (
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_data"]\n'
        "[prerequisite_actions.gen_data]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', writer])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "gen_data" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "data"\n'
        "requires_pass = true\n"
        f'output_ref = {{ kind = "file", path = "generated/out.txt", sha256 = "{data_sha}" }}\n'
    )
    (dep_repo / "ci-selection.toml").write_text(
        dep_cfg_ok, encoding="utf-8", newline="\n"
    )
    _git(dep_repo, "add", "-A")
    _git(dep_repo, "commit", "-qm", "dep base")
    dep_base = _git(dep_repo, "rev-parse", "HEAD").strip()

    _git(dep_repo, "checkout", "-qb", "dep_ok", dep_base)
    (dep_repo / "src" / "pkg" / "a.py").write_text(
        "A = 2\n", encoding="utf-8", newline="\n"
    )
    _git(dep_repo, "add", "-A")
    _git(dep_repo, "commit", "-qm", "dep ok")
    dep_ok = _git(dep_repo, "rev-parse", "HEAD").strip()

    _git(dep_repo, "checkout", "-qb", "dep_fail", dep_base)
    dep_cfg_fail = (
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_data"]\n'
        "[prerequisite_actions.gate_fail]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(7)'])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "gate_fail" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n"
    )
    (dep_repo / "ci-selection.toml").write_text(
        dep_cfg_fail, encoding="utf-8", newline="\n"
    )
    (dep_repo / "src" / "pkg" / "a.py").write_text(
        "A = 3\n", encoding="utf-8", newline="\n"
    )
    _git(dep_repo, "add", "-A")
    _git(dep_repo, "commit", "-qm", "dep pass gate fails")
    dep_fail = _git(dep_repo, "rev-parse", "HEAD").strip()

    # Passing DATA prerequisite ref runs end-to-end through cli select --mode multi --run
    proc_dep_ok = _run_cli(
        [
            "select",
            "--root",
            str(dep_repo),
            "--mode",
            "multi",
            "--refs",
            f"{dep_base}:{dep_ok}",
            "--run",
        ]
    )
    assert proc_dep_ok.returncode == 0, proc_dep_ok.stderr
    dep_ok_summary = _parse_summary(proc_dep_ok.stderr)
    assert dep_ok_summary[0]["executed"] is True
    assert dep_ok_summary[0]["prerequisites_executed"] is True
    assert dep_ok_summary[0]["tests_executed"] is True
    assert dep_ok_summary[0]["tests_status"] == "passed"
    assert dep_ok_summary[0]["execution_ref"] is not None
    assert dep_ok_summary[0]["pytest_report_directory"] is None

    # Failing PASS prerequisite ref blocks pytest execution and records real facts
    proc_dep_fail = _run_cli(
        [
            "select",
            "--root",
            str(dep_repo),
            "--mode",
            "multi",
            "--refs",
            f"{dep_base}:{dep_ok},{dep_base}:{dep_fail}",
            "--run",
        ]
    )
    assert proc_dep_fail.returncode != 0
    dep_fail_summary = _parse_summary(proc_dep_fail.stderr)
    assert dep_fail_summary[0]["tests_executed"] is True
    assert dep_fail_summary[0]["tests_status"] == "passed"
    assert dep_fail_summary[1]["prerequisites_executed"] is True
    assert dep_fail_summary[1]["executed"] is True
    assert dep_fail_summary[1]["tests_executed"] is False
    assert dep_fail_summary[1]["tests_status"] == "not_executed"
    assert dep_fail_summary[1]["tests_exit_code"] is None
    assert dep_fail_summary[1]["junit_path"] is None
    assert dep_fail_summary[1]["pytest_report_directory"] is None
    assert dep_fail_summary[1]["execution_ref"] is not None

    # Calling selection.main directly without plan_executor refuses active prerequisites fail-closed
    assert (
        selection.main(
            [
                "--root",
                str(dep_repo),
                "--mode",
                "multi",
                "--refs",
                f"{dep_base}:{dep_ok}",
                "--run",
            ]
        )
        == 4
    )


def test_f03_r8_r1_r2_self_declared_incomplete_bypass_and_invalid_enum_types(
    tmp_path, monkeypatch
):
    """F03-R8-R1 & F03-R8-R2: untrusted self-declared comparison flags cannot cancel
    independent observation or truncate escalated inventory, and unhashable enum
    values map to contract errors instead of TypeError."""
    repo = tmp_path / "repo"
    base, head, head_tree = _init_dual_module_ab_repo(repo)

    cfg = selection.load_config(repo / "ci-selection.toml")
    real_cs = selection.changeset(repo, base=base, head=head, mode="commit")
    real_sel = selection.select(real_cs, cfg, root=repo)
    full_plan = selection.plan(
        real_sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    shrunk_cs = replace(real_cs, paths=("src/pkg/a.py",))
    shrunk_plan = selection.plan(
        selection.select(shrunk_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert shrunk_plan["selection"]["tests"] == ["tests.test_a"]
    trunc_esc_plan = selection.plan(
        replace(
            real_sel,
            tests=("tests.test_a",),
            escalated=True,
            status="escalated",
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    trunc_no_base_plan = selection.plan(
        replace(
            real_sel,
            changeset=replace(
                real_cs, base_commit=None, complete=False, error="shallow"
            ),
            tests=("tests.test_a",),
            escalated=True,
            full_tests=True,
            status="escalated",
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )

    # Complete automatic Plan executes both tests and catches test_b failure
    full_exec = execution.execute(full_plan, root=repo)
    assert full_exec["status"] == "failed"
    assert full_exec["tests"]["exit_code"] == 1

    # Spy run_tests to guarantee ZERO native invocations launch for any evasion variant
    launched = []
    real_run_tests = selection.run_tests

    def _spy_run_tests(*a, **kw):
        launched.append(a[0])
        return real_run_tests(*a, **kw)

    monkeypatch.setattr(selection, "run_tests", _spy_run_tests)

    def _variant(base_plan, mutate):
        doc = json.loads(json.dumps(base_plan))
        mutate(doc)
        return doc

    evasion_variants = [
        (
            "incomplete+escalated_shrunk_paths",
            _variant(
                shrunk_plan,
                lambda d: (
                    d["git"].update(
                        {"comparison_status": "incomplete", "comparison_reason": "sim"}
                    ),
                    d["selection"].update({"escalated": True, "status": "escalated"}),
                ),
            ),
            "comparison_scope_mismatch",
        ),
        (
            "incomplete+full_tests_shrunk_paths",
            _variant(
                shrunk_plan,
                lambda d: (
                    d["git"].update(
                        {"comparison_status": "incomplete", "comparison_reason": "sim"}
                    ),
                    d["selection"].update(
                        {"full_tests": True, "escalated": True, "status": "escalated"}
                    ),
                ),
            ),
            "comparison_scope_mismatch",
        ),
        (
            "incomplete+escalated_honest_paths_truncated_tests",
            _variant(
                trunc_esc_plan,
                lambda d: d["git"].update(
                    {"comparison_status": "incomplete", "comparison_reason": "sim"}
                ),
            ),
            "tach_selection_mismatch",
        ),
        (
            "incomplete+full_tests_no_base_truncated_tests",
            trunc_no_base_plan,
            "tach_selection_mismatch",
        ),
        (
            "deleted_comparison_status",
            _variant(shrunk_plan, lambda d: d["git"].pop("comparison_status", None)),
            "comparison_scope_mismatch",
        ),
        (
            "complete+nonempty_comparison_reason",
            _variant(
                shrunk_plan,
                lambda d: d["git"].update({"comparison_reason": "forced_error"}),
            ),
            "comparison_scope_mismatch",
        ),
        (
            "complete+unknown_baseline_status",
            _variant(
                shrunk_plan,
                lambda d: (
                    d["git"].update({"baseline_status": "unknown"}),
                    d.pop("expected_checks", None),
                ),
            ),
            "comparison_scope_mismatch",
        ),
        (
            "dropped_base_commit_targeted_tests",
            _variant(
                shrunk_plan,
                lambda d: (
                    d["git"].update({"base_commit": None}),
                    d.pop("expected_checks", None),
                ),
            ),
            "comparison_scope_mismatch",
        ),
    ]
    template_bundle = tmp_path / "r8-r1-template-bundle"
    cli_dispatch.compose_ci_plan(
        repo,
        real_cs,
        event="pull_request",
        requested_base=base,
        requested_head=head,
        bundle_dir=template_bundle,
        run_id="r8-r1-run",
        run_attempt="1",
        use_native_tach=False,
    )
    for idx_v, (label, bad_plan, expected_code) in enumerate(evasion_variants):
        with pytest.raises(plan_contract.PlanError, match=expected_code):
            plan_contract.validate(bad_plan, root=repo)
        with pytest.raises(
            planning_verification.PlanVerificationError, match=expected_code
        ):
            planning_verification.verify_plan_projection(bad_plan, root=repo)
        rep = execution.execute(bad_plan, root=repo)
        assert rep["status"] == "not_executed", (label, rep)
        assert rep["reason"] == expected_code, (label, rep)
        v_bundle = _write_pinned_plan_bundle(
            tmp_path / f"r8-r1-bundle-{idx_v}", template_bundle, bad_plan
        )
        with pytest.raises(cli_dispatch.DispatchError):
            cli_dispatch.read_ci_plan_bundle(
                v_bundle,
                expected_event="pull_request",
                expected_base_sha=base,
                expected_head_sha=head,
                expected_tree=head_tree,
                verify_plan=True,
                root=repo,
            )
    assert launched == []

    # Legitimate complete escalated Plan (real full inventory) stays unverifiable and catches test_b
    monkeypatch.setattr(selection, "run_tests", real_run_tests)
    legit_esc = selection.plan(
        replace(
            real_sel,
            changeset=replace(
                real_cs, base_commit=None, complete=False, error="shallow_clone"
            ),
            escalated=True,
            full_tests=True,
            status="escalated",
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    esc_proof = planning_verification.verify_plan_projection(legit_esc, root=repo)
    assert esc_proof["status"] == "unverifiable"
    assert esc_proof["reason"] == "changeset_incomplete"
    esc_exec = execution.execute(legit_esc, root=repo)
    assert esc_exec["status"] == "failed"
    assert esc_exec["tests"]["exit_code"] == 1

    # Non-ODB directory (no .git) keeps unverifiable boundary without false refusal
    no_odb = tmp_path / "no_odb"
    no_odb.mkdir()
    no_odb_proof = planning_verification.verify_plan_projection(full_plan, root=no_odb)
    assert no_odb_proof["status"] == "unverifiable"
    assert no_odb_proof["reason"] == "comparison_scope_unreadable"

    # F03-R8-R2: unhashable / non-string enum fields raise contract errors, never TypeError
    for bad_val in ([], {"k": "v"}, 123, True):
        bad_origin = _variant(
            full_plan,
            lambda d, v=bad_val: d["selection"].update({"decision_origin": v}),
        )
        with pytest.raises(
            plan_contract.PlanError, match="decision_origin_unsupported"
        ):
            plan_contract.validate(bad_origin)
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="decision_origin_unsupported",
        ):
            planning_verification.verify_plan_projection(bad_origin)

        bad_comp = _variant(
            full_plan, lambda d, v=bad_val: d["git"].update({"comparison_status": v})
        )
        with pytest.raises(
            plan_contract.PlanError, match="plan_git_comparison_status_unsupported"
        ):
            plan_contract.validate(bad_comp)

        bad_del_scope = _variant(
            full_plan, lambda d, v=bad_val: d["git"].update({"deleted_scope_status": v})
        )
        with pytest.raises(plan_contract.PlanError, match="git_deleted_paths_invalid"):
            plan_contract.validate(bad_del_scope)

    # Also verify verify_per_ref_source_handoff handles unhashable decision_origin cleanly
    for bad_val in ([], {"k": "v"}, 123):
        bad_multi = {
            "git": {"snapshot": "multi", "references": []},
            "expected_checks": {"per_ref": []},
            "selection": {"decision_origin": bad_val, "per_ref": []},
        }
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="decision_origin_unsupported",
        ):
            planning_verification.verify_per_ref_source_handoff(bad_multi)


def _init_managed_eci_pytest_repo(
    mrepo: Path,
    *,
    selection_toml: str,
    test_a_source: str = "from pkg.a import A\ndef test_a():\n    assert A == 1\n",
) -> str:
    """Initialize a managed ECI pytest Git repo with real uv.lock and _eci_pytest_report."""
    mrepo.mkdir(parents=True, exist_ok=True)
    _git(mrepo, "init", "-q", "-b", "main")
    _git(mrepo, "config", "user.name", "ECI Test")
    _git(mrepo, "config", "user.email", "eci@example.invalid")
    _git(mrepo, "config", "core.autocrlf", "false")
    (mrepo / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\nversion = "0.1.0"\n',
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "uv.lock").write_bytes((ROOT / "uv.lock").read_bytes())
    (mrepo / "src" / "engineering_ci").mkdir(parents=True)
    (mrepo / "src" / "engineering_ci" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (mrepo / "src" / "pkg").mkdir(parents=True)
    (mrepo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (mrepo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (mrepo / "tests").mkdir(parents=True)
    (mrepo / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (mrepo / "tests" / "conftest.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "TESTS_DIR = Path(__file__).resolve().parent\n"
        "if str(TESTS_DIR) not in sys.path:\n    sys.path.insert(0, str(TESTS_DIR))\n"
        'pytest_plugins = ("_eci_pytest_report",)\n',
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "tests" / "_eci_pytest_report.py").write_text(
        (ROOT / "tests" / "_eci_pytest_report.py").read_text(encoding="utf-8"),
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "tests" / "test_a.py").write_text(
        test_a_source, encoding="utf-8", newline="\n"
    )
    (mrepo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "ci-selection.toml").write_text(
        selection_toml, encoding="utf-8", newline="\n"
    )
    _git(mrepo, "add", "-A")
    _git(mrepo, "commit", "-qm", "managed base")
    return _git(mrepo, "rev-parse", "HEAD").strip()


def test_f03_r9_r1_r2_t02_per_ref_baseline_execution_facts_reports_and_single_eval(
    tmp_path, monkeypatch
):
    """F03-R9-R1, F03-R9-R2, T02-R9: per-Ref target config baselines independent of
    checkout, truthful execution facts, persistent managed pytest reports, non-colliding
    explicit report dirs, stale JUnit isolation, and single Scope/Activation eval."""
    zero = "0" * 40

    def _run_cli(args: list[str], *, stdin_text: str | None = None, extra_env=None):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-P", "-m", "engineering_ci.cli", *args],
            cwd=ROOT,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _parse_summary(stderr: str) -> list[dict]:
        for line in reversed(stderr.splitlines()):
            if line.startswith("multi_ref_summary: "):
                return json.loads(line.removeprefix("multi_ref_summary: "))
        raise AssertionError(f"missing multi_ref_summary in stderr:\n{stderr}")

    # --- Part 1: F03-R9-R1 per-Ref baseline policy independent of checkout ---
    r1 = tmp_path / "r9_r1_repo"
    base_a, base_sel = _init_dual_module_ab_base(
        r1, include_hygiene=False, commit_message="base_a"
    )

    # Create base_b distinct from base_a
    _git(r1, "checkout", "-qb", "base_b_branch", base_a)
    (r1 / "src" / "pkg" / "b.py").write_text(
        "B = 1  # base_b\n", encoding="utf-8", newline="\n"
    )
    _git(r1, "add", "-A")
    _git(r1, "commit", "-qm", "base_b")
    base_b = _git(r1, "rev-parse", "HEAD").strip()

    # New Ref A: own target policy sets baseline = base_a, breaks test_a
    _git(r1, "checkout", "-qb", "new_ref_a", base_a)
    (r1 / "src" / "pkg" / "a.py").write_text(
        "A = 999\n", encoding="utf-8", newline="\n"
    )
    (r1 / "ci-selection.toml").write_text(
        base_sel + f'\n[push]\nnew_ref_baseline = "{base_a}"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(r1, "add", "-A")
    _git(r1, "commit", "-qm", "new ref a fails test_a")
    head_a = _git(r1, "rev-parse", "HEAD").strip()

    # New Ref B: own target policy sets baseline = base_b, passes test_b
    _git(r1, "checkout", "-qb", "new_ref_b", base_b)
    (r1 / "src" / "pkg" / "b.py").write_text(
        "B = 1  # ref_b pass\n", encoding="utf-8", newline="\n"
    )
    (r1 / "ci-selection.toml").write_text(
        base_sel + f'\n[push]\nnew_ref_baseline = "{base_b}"\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(r1, "add", "-A")
    _git(r1, "commit", "-qm", "new ref b passes test_b")
    head_b = _git(r1, "rev-parse", "HEAD").strip()

    # New Ref C: missing/broken config, no explicit baseline -> must fail closed (exit 4)
    _git(r1, "checkout", "-qb", "new_ref_badcfg", base_a)
    (r1 / "ci-selection.toml").write_text(
        "broken = [\n", encoding="utf-8", newline="\n"
    )
    _git(r1, "add", "-A")
    _git(r1, "commit", "-qm", "bad config ref")
    head_badcfg = _git(r1, "rev-parse", "HEAD").strip()

    # Poison live checkout ci-selection.toml so its baseline equals head_a (would hide A's failure!)
    _git(r1, "checkout", "-q", "new_ref_b")
    (r1 / "ci-selection.toml").write_text(
        base_sel + f'\n[push]\nnew_ref_baseline = "{head_a}"\n',
        encoding="utf-8",
        newline="\n",
    )

    stdin_two_new = (
        f"refs/heads/new_ref_a {head_a} refs/heads/new_ref_a {zero}\n"
        f"refs/heads/new_ref_b {head_b} refs/heads/new_ref_b {zero}\n"
    )
    proc_new = _run_cli(
        ["select", "--root", str(r1), "--mode", "multi", "--stdin", "--run"],
        stdin_text=stdin_two_new,
    )
    assert proc_new.returncode == 1, proc_new.stderr
    s_new = _parse_summary(proc_new.stderr)
    assert s_new[0]["before"] == base_a
    assert s_new[0]["tests_executed"] is True
    assert s_new[0]["tests_status"] == "failed"
    assert s_new[0]["exit_code"] == 1
    assert s_new[1]["before"] == base_b
    assert s_new[1]["tests_executed"] is True
    assert s_new[1]["tests_status"] == "passed"
    assert s_new[1]["exit_code"] == 0

    # Explicit --new-ref-baseline override keeps top priority
    proc_override = _run_cli(
        [
            "select",
            "--root",
            str(r1),
            "--mode",
            "multi",
            "--stdin",
            "--new-ref-baseline",
            head_b,
            "--allow-empty",
            "--run",
        ],
        stdin_text=f"refs/heads/new_ref_b {head_b} refs/heads/new_ref_b {zero}\n",
    )
    assert proc_override.returncode == 0, proc_override.stderr
    s_ov = _parse_summary(proc_override.stderr)
    assert s_ov[0]["before"] == head_b
    assert s_ov[0]["status"] == "no_changes"
    assert s_ov[0]["tests_executed"] is False

    # Normal update uses real event before regardless of target [push] policy
    proc_upd = _run_cli(
        [
            "select",
            "--root",
            str(r1),
            "--mode",
            "multi",
            "--stdin",
            "--run",
        ],
        stdin_text=f"refs/heads/new_ref_b {head_b} refs/heads/new_ref_b {base_a}\n",
    )
    assert proc_upd.returncode == 0, proc_upd.stderr
    assert _parse_summary(proc_upd.stderr)[0]["before"] == base_a

    # Missing or invalid checkout ci-selection.toml does NOT reject independent valid target Refs
    (r1 / "ci-selection.toml").write_text(
        "not valid toml = [\n", encoding="utf-8", newline="\n"
    )
    proc_bad_co = _run_cli(
        ["select", "--root", str(r1), "--mode", "multi", "--stdin", "--run"],
        stdin_text=f"refs/heads/new_ref_b {head_b} refs/heads/new_ref_b {zero}\n",
    )
    assert proc_bad_co.returncode == 0, proc_bad_co.stderr
    assert _parse_summary(proc_bad_co.stderr)[0]["tests_status"] == "passed"

    (r1 / "ci-selection.toml").unlink()
    proc_no_co = _run_cli(
        ["select", "--root", str(r1), "--mode", "multi", "--stdin", "--run"],
        stdin_text=f"refs/heads/new_ref_b {head_b} refs/heads/new_ref_b {zero}\n",
    )
    assert proc_no_co.returncode == 0, proc_no_co.stderr

    # Target new Ref with broken config and no explicit baseline fails closed (exit 4)
    proc_target_bad = _run_cli(
        ["select", "--root", str(r1), "--mode", "multi", "--stdin", "--run"],
        stdin_text=f"refs/heads/bad {head_badcfg} refs/heads/bad {zero}\n",
    )
    assert proc_target_bad.returncode == 4, proc_target_bad.stderr
    s_tb = _parse_summary(proc_target_bad.stderr)
    assert s_tb[0]["executed"] is False
    assert s_tb[0]["tests_executed"] is False
    assert s_tb[0]["exit_code"] == 4

    # --- Part 2: F03-R9-R2 managed pytest persistence, explicit dir multi-ref, stale JUnit & refusal facts ---
    mrepo = tmp_path / "managed_repo"
    writer = (
        "import os; from pathlib import Path; "
        "p = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'gen' / 'v.txt'; "
        "p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b'ok\\n')"
    )
    gen_sha = hashlib.sha256(b"ok\n").hexdigest()
    managed_data_cfg = (
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n'
        "[prerequisite_actions.gen_v]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', writer])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "gen_v" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "data"\n'
        "requires_pass = true\n"
        f'output_ref = {{ kind = "file", path = "gen/v.txt", sha256 = "{gen_sha}" }}\n'
    )
    m_base = _init_managed_eci_pytest_repo(
        mrepo,
        selection_toml=managed_data_cfg,
        test_a_source=(
            "import os\nfrom pathlib import Path\nfrom pkg.a import A\n"
            "def test_a():\n"
            "    assert A == 1\n"
            "    art = os.environ.get('ENGINEERING_CI_ARTIFACT_DIR')\n"
            "    if art:\n"
            "        assert (Path(art) / 'gen' / 'v.txt').read_text(encoding='utf-8') == 'ok\\n'\n"
        ),
    )

    _git(mrepo, "checkout", "-qb", "m_ref1", m_base)
    (mrepo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ref1\n", encoding="utf-8", newline="\n"
    )
    _git(mrepo, "add", "-A")
    _git(mrepo, "commit", "-qm", "m ref1")
    m_head1 = _git(mrepo, "rev-parse", "HEAD").strip()

    _git(mrepo, "checkout", "-qb", "m_ref2", m_base)
    (mrepo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ref2\n", encoding="utf-8", newline="\n"
    )
    _git(mrepo, "add", "-A")
    _git(mrepo, "commit", "-qm", "m ref2")
    m_head2 = _git(mrepo, "rev-parse", "HEAD").strip()

    # 2a. Managed pytest WITHOUT explicit --junit or ECI_PYTEST_REPORT_DIRECTORY (DATA prereq path):
    #     native report MUST survive temporary mat_root cleanup under outer mrepo/.artifacts/pytest/
    proc_mp = _run_cli(
        [
            "select",
            "--root",
            str(mrepo),
            "--mode",
            "multi",
            "--refs",
            f"{m_base}:{m_head1},{m_base}:{m_head2}",
            "--run",
        ]
    )
    assert proc_mp.returncode == 0, proc_mp.stderr
    mp_sum = _parse_summary(proc_mp.stderr)
    assert len(mp_sum) == 2
    for row in mp_sum:
        assert row["executed"] is True
        assert row["prerequisites_executed"] is True
        assert row["tests_executed"] is True
        assert row["execution_ref"] is not None
        rdir = Path(row["pytest_report_directory"])
        assert rdir.is_dir() and rdir.is_relative_to(mrepo.resolve())
        for fname in (
            "metadata.json",
            "pytest-reportlog.jsonl",
            "junit.xml",
            "summary.json",
        ):
            assert (rdir / fname).is_file(), (rdir, fname)
    assert mp_sum[0]["pytest_report_directory"] != mp_sum[1]["pytest_report_directory"]

    # 2b. Managed pytest WITH explicit ECI_PYTEST_REPORT_DIRECTORY across 2 Refs:
    #     no exist_ok=False collision; both produce distinct intact subdirs
    explicit_rdir = tmp_path / "explicit_pytest_reports"
    proc_exp = _run_cli(
        [
            "select",
            "--root",
            str(mrepo),
            "--mode",
            "multi",
            "--refs",
            f"{m_base}:{m_head1},{m_base}:{m_head2}",
            "--run",
        ],
        extra_env={"ECI_PYTEST_REPORT_DIRECTORY": str(explicit_rdir)},
    )
    assert proc_exp.returncode == 0, proc_exp.stderr
    exp_sum = _parse_summary(proc_exp.stderr)
    d0 = Path(exp_sum[0]["pytest_report_directory"])
    d1 = Path(exp_sum[1]["pytest_report_directory"])
    assert (
        d0 != d1
        and d0.is_relative_to(explicit_rdir.resolve())
        and d1.is_relative_to(explicit_rdir.resolve())
    )
    assert (d0 / "summary.json").is_file() and (d1 / "summary.json").is_file()

    # 2c. Repeat same Ref with same --junit path: Run 1 writes XML, Run 2 fails PASS prereq ->
    #     Run 2 MUST NOT attribute Run 1's stale XML!
    stale_repo = tmp_path / "stale_junit_repo"
    stale_repo.mkdir()
    _git(stale_repo, "init", "-q", "-b", "main")
    _git(stale_repo, "config", "user.name", "ECI Test")
    _git(stale_repo, "config", "user.email", "eci@example.invalid")
    _git(stale_repo, "config", "core.autocrlf", "false")
    (stale_repo / "src" / "pkg").mkdir(parents=True)
    (stale_repo / "src" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (stale_repo / "src" / "pkg" / "a.py").write_text(
        "A = 1\n", encoding="utf-8", newline="\n"
    )
    (stale_repo / "tests").mkdir(parents=True)
    (stale_repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8",
        newline="\n",
    )
    (stale_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg.a"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (stale_repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n',
        encoding="utf-8",
        newline="\n",
    )
    gate_flag = tmp_path / "pass_gate.flag"
    gate_flag.write_text("ok", encoding="utf-8")
    gate_code = f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(gate_flag)!r}).exists() else 9)"
    (stale_repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n'
        "[prerequisite_actions.toggle_gate]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', gate_code])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "toggle_gate" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(stale_repo, "add", "-A")
    _git(stale_repo, "commit", "-qm", "stale base")
    s_base = _git(stale_repo, "rev-parse", "HEAD").strip()
    (stale_repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # run\n", encoding="utf-8", newline="\n"
    )
    _git(stale_repo, "add", "-A")
    _git(stale_repo, "commit", "-qm", "stale head")
    s_head = _git(stale_repo, "rev-parse", "HEAD").strip()

    shared_junit = tmp_path / "shared_junits" / "run.xml"
    run1 = _run_cli(
        [
            "select",
            "--root",
            str(stale_repo),
            "--mode",
            "multi",
            "--refs",
            f"{s_base}:{s_head}",
            "--junit",
            str(shared_junit),
            "--run",
        ]
    )
    assert run1.returncode == 0, run1.stderr
    run1_row = _parse_summary(run1.stderr)[0]
    assert run1_row["tests_executed"] is True
    assert run1_row["junit_path"] is not None and Path(run1_row["junit_path"]).is_file()

    # Now fail PASS gate on identical ref & --junit target -> stale XML exists on disk but MUST NOT be attributed
    gate_flag.unlink()
    run2 = _run_cli(
        [
            "select",
            "--root",
            str(stale_repo),
            "--mode",
            "multi",
            "--refs",
            f"{s_base}:{s_head}",
            "--junit",
            str(shared_junit),
            "--run",
        ]
    )
    assert run2.returncode != 0
    run2_row = _parse_summary(run2.stderr)[0]
    assert run2_row["prerequisites_executed"] is True
    assert run2_row["tests_executed"] is False
    assert run2_row["tests_status"] == "not_executed"
    assert run2_row["junit_path"] is None

    # 2d. Plan rejected before execution + direct run_tests source_refusal -> executed=False, tests_executed=False
    def _reject_executor(
        ref_plan,
        *,
        root,
        junit_path=None,
        report_root=None,
        pytest_report_directory=None,
    ):
        return execution.plan_rejection(
            execution.ExecutionError("comparison_scope_mismatch")
        )

    import io

    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    rc_rej = selection.main(
        [
            "--root",
            str(stale_repo),
            "--mode",
            "multi",
            "--refs",
            f"{s_base}:{s_head}",
            "--junit",
            str(shared_junit),
            "--run",
        ],
        plan_executor=_reject_executor,
    )
    assert rc_rej == 2
    rej_row = _parse_summary(buf.getvalue())[0]
    assert rej_row["executed"] is False
    assert rej_row["tests_executed"] is False
    assert rej_row["prerequisites_executed"] is False
    assert rej_row["execution_ref"] is None
    assert rej_row["junit_path"] is None
    assert rej_row["status"] == "comparison_scope_mismatch"

    # Direct run_tests source_refusal
    def _refuse_run_tests(*a, **kw):
        cap = kw.get("capture")
        if cap is not None:
            cap["source_refusal"] = "simulated_source_refusal"
        return 4

    buf2 = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf2)
    monkeypatch.setattr(selection, "run_tests", _refuse_run_tests)
    # Invoke directly with --refs on ref_b (no prerequisites -> direct run_tests branch)
    rc_direct_refusal = selection.main(
        [
            "--root",
            str(r1),
            "--mode",
            "multi",
            "--refs",
            f"{base_b}:{head_b}",
            "--run",
        ]
    )
    assert rc_direct_refusal == 4
    sref_row = _parse_summary(buf2.getvalue())[0]
    assert sref_row["executed"] is False
    assert sref_row["tests_executed"] is False
    assert sref_row["tests_status"] == "not_executed"
    assert sref_row["status"] == "simulated_source_refusal"
    assert sref_row["junit_path"] is None
    monkeypatch.undo()

    # --- Part 3: T02-R9 single Scope & Activation evaluation per Ref production ---
    act_calls = []
    preview_scope_calls = []
    eval_scope_calls = []
    real_activate = dependency_contract.activate_edges
    real_active_checks = planning_scope._active_check_names
    real_evaluate_scope = planning_scope.evaluate_scope

    def _spy_activate(*a, **kw):
        act_calls.append(1)
        return real_activate(*a, **kw)

    def _spy_active_checks(*a, **kw):
        preview_scope_calls.append(1)
        return real_active_checks(*a, **kw)

    def _spy_evaluate_scope(*a, **kw):
        eval_scope_calls.append(1)
        return real_evaluate_scope(*a, **kw)

    monkeypatch.setattr(dependency_contract, "activate_edges", _spy_activate)
    monkeypatch.setattr(planning_scope, "_active_check_names", _spy_active_checks)
    monkeypatch.setattr(planning_scope, "evaluate_scope", _spy_evaluate_scope)

    # Multi-ref --run with 1 Ref containing DATA/PASS edge: 0 preview checks, 1 evaluate_scope, 1 activate_edges
    def _noop_exec(
        ref_plan,
        *,
        root,
        junit_path=None,
        report_root=None,
        pytest_report_directory=None,
    ):
        return {
            "status": "passed",
            "exit_code": 0,
            "execution_identity": {"execution_ref": "execution:spy"},
            "prerequisites": [{"name": "gen_v", "status": "passed"}],
            "checks": [],
            "tests": {"status": "passed", "exit_code": 0, "observation": {}},
        }

    rc_t02 = selection.main(
        [
            "--root",
            str(mrepo),
            "--mode",
            "multi",
            "--refs",
            f"{m_base}:{m_head1}",
            "--run",
        ],
        plan_executor=_noop_exec,
    )
    assert rc_t02 == 0
    assert len(preview_scope_calls) == 0
    assert len(eval_scope_calls) == 1
    assert len(act_calls) == 1

    # Single-ref --run with DATA/PASS edge: also 0 preview checks, 1 evaluate_scope, 1 activate_edges
    act_calls.clear()
    preview_scope_calls.clear()
    eval_scope_calls.clear()
    rc_t02_single = selection.main(
        [
            "--root",
            str(mrepo),
            "--mode",
            "commit",
            "--base",
            m_base,
            "--head",
            m_head1,
            "--run",
        ],
        plan_executor=_noop_exec,
    )
    assert rc_t02_single == 0
    assert len(preview_scope_calls) == 0
    assert len(eval_scope_calls) == 1
    assert len(act_calls) == 1

    # Standalone selection.select() preserves default preview activation (1 preview check + 1 activate_edges)
    act_calls.clear()
    preview_scope_calls.clear()
    m_cfg = selection.load_config(mrepo / "ci-selection.toml")
    m_cs = selection.changeset(mrepo, base=m_base, head=m_head1, mode="commit")
    standalone_sel = selection.select(m_cs, m_cfg, root=mrepo)
    assert "gen_v" in standalone_sel.prerequisites
    assert len(preview_scope_calls) == 1
    assert len(act_calls) == 1


def test_f03_r8_r1_deep_verification_shallow_edges_states_deleted_graph_and_multi(
    tmp_path, monkeypatch
):
    """F03-R8-R1 (§2.1–§2.6, §2.8): shallow-clone PASS/CheckScope verification,
    honest-path status-flag gaps, unknown deletion full replay, unbound/unavailable
    Tach graph obligations, and mixed multi-ref per-Ref fact preservation."""
    pass_toml = (
        "[prerequisite_actions.toggle_gate]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "toggle_gate" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n"
    )
    repo = tmp_path / "full-repo"
    base, head, head_tree = _init_dual_module_ab_repo(
        repo, include_obsolete=True, extra_selection_toml=pass_toml
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    assert cfg.prerequisites == {}
    assert len(cfg.dependency_edges) == 1

    real_cs = selection.changeset(repo, base=base, head=head, mode="commit")
    real_sel = selection.select(real_cs, cfg, root=repo)
    full_plan = selection.plan(
        real_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    assert full_plan["selection"]["tests"] == ["tests.test_a", "tests.test_b"]
    assert full_plan["selection"]["prerequisites"] == ["toggle_gate"]
    assert len(full_plan["dependency_contract"]["edges"]) == 1

    template_bundle = tmp_path / "template-bundle"
    cli_dispatch.compose_ci_plan(
        repo,
        real_cs,
        event="pull_request",
        requested_base=base,
        requested_head=head,
        bundle_dir=template_bundle,
        run_id="r8-r1-deep",
        run_attempt="1",
        use_native_tach=False,
    )

    # Real shallow clone: baseline commit is missing (merge-base exits 128),
    # while HEAD tree, Config and test inventory are locally readable.
    shallow = tmp_path / "shallow-clone"
    _git(tmp_path, "clone", "--depth", "1", repo.as_uri(), str(shallow))
    mb_probe = subprocess.run(
        ["git", "merge-base", base, head],
        cwd=shallow,
        capture_output=True,
        text=True,
        check=False,
    )
    assert mb_probe.returncode != 0
    assert (
        subprocess.run(
            ["git", "cat-file", "-e", head_tree],
            cwd=shallow,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )

    launched = []
    real_run_tests = selection.run_tests

    def _spy_run_tests(*a, **kw):
        launched.append(a[0])
        return real_run_tests(*a, **kw)

    monkeypatch.setattr(selection, "run_tests", _spy_run_tests)

    def _clone(doc):
        return json.loads(json.dumps(doc))

    def _assert_rejected(
        bad_doc, target_root, expected_code, *, check_bundle=True, tag="case"
    ):
        with pytest.raises(plan_contract.PlanError, match=expected_code):
            plan_contract.validate(bad_doc, root=target_root)
        with pytest.raises(
            planning_verification.PlanVerificationError, match=expected_code
        ):
            planning_verification.verify_plan_projection(bad_doc, root=target_root)
        rep = execution.execute(bad_doc, root=target_root)
        assert rep["status"] == "not_executed", (tag, rep)
        assert rep["reason"] in expected_code.split("|"), (tag, rep)
        if check_bundle:
            bdir = _write_pinned_plan_bundle(
                tmp_path / f"bundle-{tag}", template_bundle, bad_doc
            )
            with pytest.raises(cli_dispatch.DispatchError):
                cli_dispatch.read_ci_plan_bundle(
                    bdir,
                    expected_event="pull_request",
                    expected_base_sha=base,
                    expected_head_sha=head,
                    expected_tree=head_tree,
                    verify_plan=True,
                    root=target_root,
                )

    # --- A (§2.1 + §2.2): Shallow clone with readable Target Tree + PASS Config ---
    esc_complete = selection.plan(
        selection.select(real_cs, cfg, root=repo, full=True),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    esc_incomplete = selection.plan(
        selection.select(
            replace(real_cs, base_commit=None, complete=False, error="shallow"),
            cfg,
            root=repo,
        ),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    # A1: Valid complete escalated Plan in shallow clone keeps unverifiable boundary
    sh_proof_c = planning_verification.verify_plan_projection(
        esc_complete, root=shallow
    )
    assert sh_proof_c["status"] == "unverifiable"
    assert sh_proof_c["reason"] == "comparison_scope_unreadable"
    sh_proof_i = planning_verification.verify_plan_projection(
        esc_incomplete, root=shallow
    )
    assert sh_proof_i["status"] == "unverifiable"
    assert sh_proof_i["reason"] == "changeset_incomplete"

    # A2: Truncated tests on escalated Plan in shallow clone (declared.complete=True AND False)
    for label, base_esc in (("comp", esc_complete), ("incomp", esc_incomplete)):
        trunc = _clone(base_esc)
        trunc["selection"]["tests"] = ["tests.test_a"]
        trunc["check_scope"][0]["inputs"] = ["tests.test_a"]
        trunc.pop("expected_checks", None)
        _assert_rejected(
            trunc,
            shallow,
            "tach_selection_mismatch",
            check_bundle=False,
            tag=f"shallow-trunc-{label}",
        )

    # A3: Full tests preserved, but required PASS edge / prerequisite_actions stripped
    # (legacy cfg.prerequisites is empty, so only full dependency replay catches this!)
    for label, base_esc in (("comp", esc_complete), ("incomp", esc_incomplete)):
        no_edge = _clone(base_esc)
        no_edge["selection"]["prerequisites"] = []
        no_edge["dependency_contract"]["edges"] = []
        no_edge["dependency_contract"]["prerequisites"] = []
        no_edge["dependency_contract"]["required_actions"] = []
        no_edge["dependency_contract"]["prerequisite_actions"] = []
        no_edge["prerequisite_actions"] = {}
        no_edge.pop("expected_checks", None)
        _assert_rejected(
            no_edge,
            shallow,
            "dependency_activation_mismatch",
            check_bundle=False,
            tag=f"shallow-noedge-{label}",
        )

    # A4: Full tests + PASS edge preserved, but CheckScope tampered in shallow clone
    bad_scope = _clone(esc_incomplete)
    for item in bad_scope["check_scope"]:
        if item["name"] == "whitespace":
            item["status"] = "not_applicable"
            item["inputs"] = []
    bad_scope.pop("expected_checks", None)
    _assert_rejected(
        bad_scope,
        shallow,
        "decision_check_scope_mismatch",
        check_bundle=False,
        tag="shallow-bad-scope",
    )

    # A5: Targeted Plan with declared.complete=True in shallow clone still rejects stripped PASS edge
    targeted_no_edge = _clone(full_plan)
    targeted_no_edge["selection"]["prerequisites"] = []
    targeted_no_edge["dependency_contract"]["edges"] = []
    targeted_no_edge["dependency_contract"]["prerequisites"] = []
    targeted_no_edge["dependency_contract"]["required_actions"] = []
    targeted_no_edge["dependency_contract"]["prerequisite_actions"] = []
    targeted_no_edge["prerequisite_actions"] = {}
    targeted_no_edge.pop("expected_checks", None)
    _assert_rejected(
        targeted_no_edge,
        shallow,
        "dependency_activation_mismatch",
        check_bundle=False,
        tag="shallow-targeted-noedge",
    )

    # --- B (§2.3): Honest full changed_paths (A+B), shrunk tests, status/flag combinations ---
    # Also forge check_scope[0] to match the shrunk tests/status so rejection cannot rely on check_scope mismatch alone.
    native_full_plan = selection.plan(
        selection.select(real_cs, cfg, root=repo, use_native_tach=True),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
    )
    for status_val in ("escalated", "unknown", "targeted", "blocked"):
        for comp_status in ("incomplete", "complete"):
            base_for_state = (
                native_full_plan if comp_status == "complete" else full_plan
            )
            bad_state = _clone(base_for_state)
            bad_state["selection"]["tests"] = ["tests.test_a"]
            bad_state["selection"]["status"] = status_val
            bad_state["selection"]["escalated"] = False
            bad_state["selection"]["full_tests"] = False
            cs_status = status_val if status_val != "blocked" else "targeted"
            bad_state["check_scope"][0]["status"] = cs_status
            bad_state["check_scope"][0]["inputs"] = ["tests.test_a"]
            bad_state["git"]["comparison_status"] = comp_status
            if comp_status == "incomplete":
                bad_state["git"]["comparison_reason"] = "sim_incomplete"
            bad_state.pop("expected_checks", None)
            expected_state_err = (
                "blocked_plan_has_test_targets"
                if status_val == "blocked"
                else "comparison_scope_mismatch|tach_selection_mismatch|decision_check_scope_mismatch"
            )
            _assert_rejected(
                bad_state,
                repo,
                expected_state_err,
                check_bundle=False,
                tag=f"state-{status_val}-{comp_status}",
            )
            # Also verify via digest-pinned Bundle reader
            bad_bundle_doc = _clone(base_for_state)
            bad_bundle_doc["selection"]["tests"] = ["tests.test_a"]
            bad_bundle_doc["selection"]["status"] = status_val
            bad_bundle_doc["selection"]["escalated"] = False
            bad_bundle_doc["selection"]["full_tests"] = False
            bad_bundle_doc["check_scope"][0]["status"] = cs_status
            bad_bundle_doc["check_scope"][0]["inputs"] = ["tests.test_a"]
            bad_bundle_doc["git"]["comparison_status"] = comp_status
            if comp_status == "incomplete":
                bad_bundle_doc["git"]["comparison_reason"] = "sim_incomplete"
            bdir = _write_pinned_plan_bundle(
                tmp_path / f"bundle-state-{status_val}-{comp_status}",
                template_bundle,
                bad_bundle_doc,
            )
            with pytest.raises(cli_dispatch.DispatchError):
                cli_dispatch.read_ci_plan_bundle(
                    bdir,
                    expected_event="pull_request",
                    expected_base_sha=base,
                    expected_head_sha=head,
                    expected_tree=head_tree,
                    verify_plan=True,
                    root=repo,
                )

    # --- C (§2.4): Actual deletion readable, Plan omits deleted_paths (unknown) ---
    (repo / "src" / "pkg" / "obsolete.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "delete obsolete")
    del_head = _git(repo, "rev-parse", "HEAD").strip()
    del_cs = selection.changeset(repo, base=head, head=del_head, mode="commit")
    assert del_cs.deleted_paths == ("src/pkg/obsolete.py",)
    del_plan = selection.plan(
        selection.select(del_cs, cfg, root=repo, use_native_tach=True),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
    )
    # C1: Valid Plan with unknown deletion scope keeps unverifiable / deleted_paths_unverifiable
    del_unknown = _clone(del_plan)
    del_unknown["git"]["deleted_scope_status"] = "unknown"
    del_unknown["git"].pop("deleted_paths", None)
    del_proof = planning_verification.verify_plan_projection(del_unknown, root=repo)
    assert del_proof["status"] == "unverifiable"
    assert del_proof["reason"] == "deleted_paths_unverifiable"
    # C2: Tampered Plan with unknown deletion scope & stripped PASS edge MUST be rejected!
    del_no_edge = _clone(del_unknown)
    del_no_edge["selection"]["prerequisites"] = []
    del_no_edge["dependency_contract"]["edges"] = []
    del_no_edge["dependency_contract"]["prerequisites"] = []
    del_no_edge["dependency_contract"]["required_actions"] = []
    del_no_edge["dependency_contract"]["prerequisite_actions"] = []
    del_no_edge["prerequisite_actions"] = {}
    del_no_edge.pop("expected_checks", None)
    _assert_rejected(
        del_no_edge,
        repo,
        "dependency_activation_mismatch",
        check_bundle=False,
        tag="del-unknown-noedge",
    )
    # C3: Tampered Plan with unknown deletion scope & shrunk tests MUST be rejected!
    del_shrunk = _clone(del_unknown)
    del_shrunk["selection"]["tests"] = []
    del_shrunk.pop("expected_checks", None)
    _assert_rejected(
        del_shrunk,
        repo,
        "tach_selection_mismatch",
        check_bundle=False,
        tag="del-unknown-shrunk",
    )

    # --- D (§2.5): Unbound / unavailable Tach graph still verifies CheckScope & PASS edges ---
    # Use a real native-tach bound Plan on base..head
    native_sel = selection.select(real_cs, cfg, root=repo, use_native_tach=True)
    native_plan = selection.plan(
        native_sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        use_native_tach=True,
    )
    assert native_plan["inputs"]["tach"]["graph_status"] == "native_tach"
    # D1: Valid Plan with unavailable Tach binary (A3-N01) stays unverifiable (not false-rejected)
    unavail_proof = planning_verification.verify_plan_projection(
        native_plan, root=repo, tach_executable="nonexistent-tach-r8-bin"
    )
    assert unavail_proof["status"] == "unverifiable"
    assert unavail_proof["reason"] == "tach_cli_unavailable"
    # D2: Same Plan with stripped PASS edge MUST be rejected even when Tach is unavailable!
    unavail_no_edge = _clone(native_plan)
    unavail_no_edge["selection"]["prerequisites"] = []
    unavail_no_edge["dependency_contract"]["edges"] = []
    unavail_no_edge["dependency_contract"]["prerequisites"] = []
    unavail_no_edge["dependency_contract"]["required_actions"] = []
    unavail_no_edge["dependency_contract"]["prerequisite_actions"] = []
    unavail_no_edge["prerequisite_actions"] = {}
    unavail_no_edge.pop("expected_checks", None)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="dependency_activation_mismatch",
    ):
        planning_verification.verify_plan_projection(
            unavail_no_edge, root=repo, tach_executable="nonexistent-tach-r8-bin"
        )
    # D3: Unbound graph (inputs.tach removed -> native_graph_not_bound): valid stays unverifiable,
    # stripped PASS edge is rejected!
    unbound_valid = _clone(native_plan)
    unbound_valid["inputs"].pop("tach", None)
    unbound_proof = planning_verification.verify_plan_projection(
        unbound_valid, root=repo
    )
    assert unbound_proof["status"] == "unverifiable"
    assert unbound_proof["reason"] == "native_graph_not_bound"
    unbound_no_edge = _clone(unavail_no_edge)
    unbound_no_edge["inputs"].pop("tach", None)
    _assert_rejected(
        unbound_no_edge,
        repo,
        "dependency_activation_mismatch",
        check_bundle=False,
        tag="unbound-noedge",
    )

    # --- E (§2.6): Multi-ref mixed complete/incomplete refs & omitted deleted_paths ---
    _git(repo, "checkout", "-qb", "extra_ref", base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # extra\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "extra ref commit")
    head_extra = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")

    zero = "0" * 40
    mixed_cs = selection.changeset_multi(
        repo,
        [
            {
                "before": base,
                "after": head,
                "local_ref": "refs/heads/main",
                "remote_ref": "refs/heads/main",
            },
            {
                "before": zero,
                "after": head_extra,
                "local_ref": "refs/heads/extra_ref",
                "remote_ref": "refs/heads/extra_ref",
            },
        ],
    )
    assert mixed_cs.references[0]["complete"] is True
    assert mixed_cs.references[1]["complete"] is False
    mixed_sel = selection.select(mixed_cs, cfg, root=repo)
    mixed_plan = selection.plan(
        mixed_sel, config=cfg, config_path=repo / "ci-selection.toml", root=repo
    )
    # E1: Valid mixed multi-ref keeps per-Ref facts and unverifiable git_comparison
    mixed_handoff = planning_verification.verify_per_ref_source_handoff(
        mixed_plan, root=repo
    )
    assert mixed_handoff["status"] == "unknown"
    assert mixed_handoff["reason"] == "per_ref_comparison_unverifiable"
    assert mixed_handoff["axes"]["git_comparison"] == "unverifiable"
    mixed_proj = planning_verification.verify_plan_projection(mixed_plan, root=repo)
    assert mixed_proj["status"] == "unknown"
    assert mixed_proj["reason"] == "per_ref_comparison_unverifiable"

    # E2: Internally consistent shrunk Ref A Plan (built via real producer from shrunk Ref A paths)
    # where Ref A omits deleted_paths OR claims complete=False MUST raise expected_per_ref_comparison_mismatch!
    shrunk_ref0 = {**mixed_cs.references[0], "paths": ("src/pkg/a.py",)}
    shrunk_mixed_cs = replace(
        mixed_cs,
        paths=("src/pkg/a.py",),
        references=(shrunk_ref0, mixed_cs.references[1]),
    )
    shrunk_mixed_plan = selection.plan(
        selection.select(shrunk_mixed_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    for mode in ("omit_deleted", "false_incomplete"):
        tampered_multi = _clone(shrunk_mixed_plan)
        ref0 = tampered_multi["git"]["references"][0]
        sel0 = tampered_multi["selection"]["per_ref"][0]
        if mode == "omit_deleted":
            ref0.pop("deleted_paths", None)
        else:
            ref0["complete"] = False
            sel0["escalated"] = False
            sel0["full_tests"] = False
        # Re-sign internal per-Ref snapshot digests so the Plan is internally self-consistent
        # and only independent _observe_ref_comparison catches the contradiction.
        snap0 = sel0["source_snapshot_ref"]
        snap0["selection_digest"] = planning_scope.selection_entry_digest(
            sel0,
            ref=ref0,
            sources_identity=tampered_multi.get("inputs", {}).get("sources"),
        )
        snap0["snapshot_digest"] = planning_scope._canon_digest(
            {k: v for k, v in snap0.items() if k != "snapshot_digest"}
        )
        tampered_multi["expected_checks"]["per_ref"][0]["source_snapshot_ref"] = dict(
            snap0
        )
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="expected_per_ref_comparison_mismatch",
        ):
            planning_verification.verify_per_ref_source_handoff(
                tampered_multi, root=repo
            )
        with pytest.raises(
            plan_contract.PlanError,
            match="expected_per_ref_comparison_mismatch",
        ):
            plan_contract.validate(tampered_multi, root=repo)

    # E3: Mixed Ref A (complete) + Ref B (incomplete), aggregate strips mandatory PASS edge
    # MUST raise dependency_activation_mismatch even when Ref B lacks baseline!
    mixed_no_edge = _clone(mixed_plan)
    mixed_no_edge["selection"]["prerequisites"] = []
    mixed_no_edge["dependency_contract"]["edges"] = []
    mixed_no_edge["dependency_contract"]["prerequisites"] = []
    mixed_no_edge["dependency_contract"]["required_actions"] = []
    mixed_no_edge["dependency_contract"]["prerequisite_actions"] = []
    mixed_no_edge["prerequisite_actions"] = {}
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="dependency_activation_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(mixed_no_edge, root=repo)
    with pytest.raises(
        plan_contract.PlanError,
        match="dependency_activation_mismatch",
    ):
        plan_contract.validate(mixed_no_edge, root=repo)

    # Guarantee ZERO pytest invocations launched during all rejected cases above
    assert launched == []


def test_f03_r9_r2_report_ownership_source_checkout_and_unknown_launch(
    tmp_path, monkeypatch, capsys
):
    """F03-R9-R2 (§3.1–§3.4): stale report directory is never attributed to a new run,
    non-Git report_root never overwrites source_checkout, and unknown/refused launch
    states project uniformly across plan_executor and direct run_tests branches."""
    mrepo = tmp_path / "managed-r9-r2"
    base = _init_managed_eci_pytest_repo(
        mrepo,
        selection_toml=(
            'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
            'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
            '[module_tests]\n"pkg.a" = ["tests.test_a"]\n'
        ),
    )

    (mrepo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # direct\n", encoding="utf-8", newline="\n"
    )
    _git(mrepo, "add", "-A")
    _git(mrepo, "commit", "-qm", "head direct")
    head_direct = _git(mrepo, "rev-parse", "HEAD").strip()
    head_direct_tree = _git(mrepo, "rev-parse", f"{head_direct}^{{tree}}").strip()

    # --- 1 (§3.1): Pre-existing explicit report_directory must NEVER be attributed to 2nd run ---
    explicit_dir = tmp_path / "shared-explicit-report"
    cap1: dict = {}
    rc1 = selection.run_tests(
        ["tests.test_a"],
        root=mrepo,
        framework="pytest",
        src_root="src",
        expected_tree=head_direct_tree,
        source_checkout=mrepo,
        report_root=mrepo,
        report_directory=explicit_dir,
        capture=cap1,
    )
    assert rc1 == 0
    assert cap1.get("pytest_report_directory") == str(explicit_dir.resolve())
    sum_sha1 = hashlib.sha256((explicit_dir / "summary.json").read_bytes()).hexdigest()
    meta_sha1 = hashlib.sha256(
        (explicit_dir / "metadata.json").read_bytes()
    ).hexdigest()

    # Second run targeting the SAME pre-existing directory: plugin disables reporting (exist_ok=False)
    cap2: dict = {}
    rc2 = selection.run_tests(
        ["tests.test_a"],
        root=mrepo,
        framework="pytest",
        src_root="src",
        expected_tree=head_direct_tree,
        source_checkout=mrepo,
        report_root=mrepo,
        report_directory=explicit_dir,
        capture=cap2,
    )
    assert rc2 == 0
    assert "ECI pytest report disabled" in (
        cap2.get("stderr", "") + cap2.get("stdout", "")
    )
    assert cap2.get("pytest_report_directory") is None
    assert (
        hashlib.sha256((explicit_dir / "summary.json").read_bytes()).hexdigest()
        == sum_sha1
    )
    assert (
        hashlib.sha256((explicit_dir / "metadata.json").read_bytes()).hexdigest()
        == meta_sha1
    )

    # Also verify via public execution.execute(..., pytest_report_directory=explicit_dir)
    cfg_direct = selection.load_config(mrepo / "ci-selection.toml")
    cs_direct = selection.changeset(mrepo, base=base, head=head_direct, mode="commit")
    plan_direct = selection.plan(
        selection.select(cs_direct, cfg_direct, root=mrepo),
        config=cfg_direct,
        config_path=mrepo / "ci-selection.toml",
        root=mrepo,
    )
    rep_existing = execution.execute(
        plan_direct,
        root=mrepo,
        pytest_report_directory=explicit_dir,
    )
    assert rep_existing["status"] == "passed"
    assert rep_existing["tests"]["observation"].get("pytest_report_directory") is None

    # --- 2 (§3.2): Non-Git report_root stays decoupled from source_checkout ---
    non_git_reports = tmp_path / "external-non-git-reports"
    non_git_reports.mkdir()
    assert not (non_git_reports / ".git").exists()
    seen_calls: list[dict] = []
    real_run_tests = selection.run_tests

    def _spy_run_tests(*args, **kwargs):
        seen_calls.append(
            {
                "source_checkout": kwargs.get("source_checkout"),
                "report_root": kwargs.get("report_root"),
            }
        )
        return real_run_tests(*args, **kwargs)

    monkeypatch.setattr(selection, "run_tests", _spy_run_tests)
    rep_ext = execution.execute(
        plan_direct,
        root=mrepo,
        report_root=non_git_reports,
    )
    monkeypatch.setattr(selection, "run_tests", real_run_tests)
    assert rep_ext["status"] == "passed"
    assert len(seen_calls) == 1
    assert seen_calls[0]["source_checkout"] == mrepo.resolve()
    assert seen_calls[0]["report_root"] == non_git_reports
    ext_rdir_str = rep_ext["tests"]["observation"].get("pytest_report_directory")
    assert ext_rdir_str is not None
    ext_rdir = Path(ext_rdir_str)
    assert ext_rdir.is_relative_to(non_git_reports.resolve())
    assert (ext_rdir / "summary.json").is_file()
    assert (ext_rdir / "metadata.json").is_file()

    # --- 3 (§3.3): Unified unknown / refused launch semantics across BOTH CLI branches ---
    _git(mrepo, "checkout", "-qb", "with_pass", base)
    (mrepo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = true\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n'
        "[prerequisite_actions.ok_gate]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "ok_gate" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n",
        encoding="utf-8",
        newline="\n",
    )
    (mrepo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # with pass\n", encoding="utf-8", newline="\n"
    )
    _git(mrepo, "add", "-A")
    _git(mrepo, "commit", "-qm", "head pass")
    head_pass = _git(mrepo, "rev-parse", "HEAD").strip()
    _git(mrepo, "checkout", "-q", "main")

    # 3a: unknown completion (state=ready, pytest_completion_unobserved)
    def _fake_run_pytest_unknown(*args, capture=None, **kwargs):
        if capture is not None:
            capture.update(
                stdout="",
                stderr="",
                argv=["pytest"],
                executable="python",
                execution_source=str(kwargs.get("root", "")),
                launch={
                    "status": "unknown",
                    "reason": "pytest_completion_unobserved",
                    "outer_exit_code": 0,
                    "record": {"state": "ready"},
                },
            )
        return 4

    monkeypatch.setattr(selection, "run_pytest", _fake_run_pytest_unknown)
    capsys.readouterr()
    rc_unk = cli.main(
        [
            "select",
            "--root",
            str(mrepo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_direct},{base}:{head_pass}",
            "--run",
            "--junit",
            str(tmp_path / "unk.xml"),
        ]
    )

    def _parse_multi_summary(err_text: str) -> list[dict]:
        for line in reversed(err_text.splitlines()):
            if line.startswith("multi_ref_summary: "):
                return json.loads(line.split("multi_ref_summary: ", 1)[1])
        raise AssertionError(f"missing multi_ref_summary in stderr: {err_text!r}")

    unk_err = capsys.readouterr().err
    assert rc_unk != 0
    unk_summary = _parse_multi_summary(unk_err)
    assert len(unk_summary) == 2
    # Direct branch: unknown -> tests_executed=None, executed=None, no reports attributed
    assert unk_summary[0]["tests_status"] == "unknown"
    assert unk_summary[0]["tests_executed"] is None
    assert unk_summary[0]["executed"] is None
    assert unk_summary[0]["junit_path"] is None
    assert unk_summary[0]["pytest_report_directory"] is None
    assert unk_summary[0]["exit_code"] != 0
    # Plan-executor branch: PASS prereq ran (executed=True), tests are unknown (tests_executed=None!)
    assert unk_summary[1]["prerequisites_executed"] is True
    assert unk_summary[1]["tests_status"] == "unknown"
    assert unk_summary[1]["tests_executed"] is None
    assert unk_summary[1]["executed"] is True
    assert unk_summary[1]["execution_ref"] is not None
    assert unk_summary[1]["junit_path"] is None
    assert unk_summary[1]["pytest_report_directory"] is None
    assert unk_summary[1]["exit_code"] != 0

    # 3b: launcher refused (status=refused) across BOTH branches -> tests_executed=False
    def _fake_run_pytest_refused(*args, capture=None, **kwargs):
        if capture is not None:
            capture.update(
                stdout="",
                stderr="pytest startup refused: simulated\n",
                argv=["pytest"],
                executable="python",
                execution_source=str(kwargs.get("root", "")),
                tool_refusal="pytest startup refused: simulated",
                launch={
                    "status": "refused",
                    "reason": "pytest startup refused: simulated",
                    "outer_exit_code": 4,
                    "record": {
                        "state": "refused",
                        "reason": "pytest startup refused: simulated",
                    },
                },
            )
        return 4

    monkeypatch.setattr(selection, "run_pytest", _fake_run_pytest_refused)
    capsys.readouterr()
    rc_ref = cli.main(
        [
            "select",
            "--root",
            str(mrepo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_direct},{base}:{head_pass}",
            "--run",
            "--junit",
            str(tmp_path / "refused.xml"),
        ]
    )
    ref_err = capsys.readouterr().err
    assert rc_ref != 0
    ref_summary = _parse_multi_summary(ref_err)
    assert ref_summary[0]["tests_status"] == "not_executed"
    assert ref_summary[0]["tests_executed"] is False
    assert ref_summary[0]["executed"] is False
    assert ref_summary[0]["junit_path"] is None
    assert ref_summary[1]["prerequisites_executed"] is True
    assert ref_summary[1]["tests_status"] == "not_executed"
    assert ref_summary[1]["tests_executed"] is False
    assert ref_summary[1]["executed"] is True
    assert ref_summary[1]["junit_path"] is None


def test_r7_1_single_cli_native_completion_refuses_premature_exit0(tmp_path):
    """R7.1: single `select --run` MUST observe launch.json completion just like multi;
    a premature process exit 0 before pytest launch cannot spoof success."""
    repo = tmp_path / "r7-1-repo"
    base, head, _ = _init_dual_module_ab_repo(repo)
    # Fix b.py on a passing branch so normal single --run exits 0
    _git(repo, "checkout", "-qb", "pass_branch", base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ok\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "passing change")
    pass_head = _git(repo, "rev-parse", "HEAD").strip()

    # Normal single --run on passing change exits 0; failing change exits 1
    assert (
        selection.main(
            [
                "--root",
                str(repo),
                "--mode",
                "commit",
                "--base",
                base,
                "--head",
                pass_head,
                "--run",
            ]
        )
        == 0
    )
    _git(repo, "checkout", "-q", head)
    assert (
        selection.main(
            [
                "--root",
                str(repo),
                "--mode",
                "commit",
                "--base",
                base,
                "--head",
                head,
                "--run",
            ]
        )
        == 1
    )
    _git(repo, "checkout", "-q", pass_head)

    # Premature exit 0 via sitecustomize before launcher writes launch.json:
    # BOTH single --run and multi --run MUST refuse with exit 4 (never 0!).
    early_exit_dir = tmp_path / "early_exit_site"
    early_exit_dir.mkdir()
    (early_exit_dir / "sitecustomize.py").write_text(
        "import os, sys\n"
        "if os.environ.get('ECI_FORCE_PREMATURE_EXIT0') == '1' and any('pytest_tool.py' in a for a in sys.argv):\n"
        "    os._exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(early_exit_dir),
            str(ROOT / "src"),
            *([existing_pp] if existing_pp else []),
        ]
    )
    env["ECI_FORCE_PREMATURE_EXIT0"] = "1"
    single_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "engineering_ci.cli",
            "select",
            "--root",
            str(repo),
            "--mode",
            "commit",
            "--base",
            base,
            "--head",
            pass_head,
            "--run",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert single_proc.returncode == 4, (single_proc.stdout, single_proc.stderr)
    assert "pytest completion unverified" in single_proc.stderr

    multi_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "engineering_ci.cli",
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{pass_head}",
            "--run",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert multi_proc.returncode == 4, (multi_proc.stdout, multi_proc.stderr)


def test_r7_2_r7_3_r5_1_multi_ref_executed_isolation_effective_profile_and_committed_domain(
    tmp_path, capsys
):
    """R7.2, R7.3, R5.1: pre-execution refused checks do not mark Ref executed, bad
    Hygiene/Sources on Ref B stays isolated while peers A/C run, --effective-profile is
    honored (never silently dropped) on --run, and committed DATA/PASS Plans do not
    early-exit 0 under --allow-empty."""
    pass_toml = (
        "[prerequisite_actions.prep_docs]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "prep_docs" }\n'
        'consumer_ref = { kind = "check", name = "whitespace" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n"
    )
    repo = tmp_path / "r7-2-repo"
    base, _, _ = _init_dual_module_ab_repo(
        repo,
        extra_top_toml='ignored_files = ["README.md"]\n',
        extra_selection_toml=pass_toml,
    )

    # Branch A (valid passing a.py)
    _git(repo, "checkout", "-qb", "ref_a", base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ref_a\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref_a")
    head_a = _git(repo, "rev-parse", "HEAD").strip()

    # Branch B1 (corrupted ci-hygiene.toml -> domain failure isolated per Ref!)
    _git(repo, "checkout", "-qb", "ref_b_hyg", base)
    (repo / "ci-hygiene.toml").write_text(
        "not = [valid toml\n", encoding="utf-8", newline="\n"
    )
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ref_b_hyg\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref_b_hyg")
    head_b_hyg = _git(repo, "rev-parse", "HEAD").strip()

    # Branch C (valid passing a.py)
    _git(repo, "checkout", "-qb", "ref_c", base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # ref_c\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref_c")
    head_c = _git(repo, "rev-parse", "HEAD").strip()

    def _parse_summary(err: str) -> list[dict]:
        for line in reversed(err.splitlines()):
            if line.startswith("multi_ref_summary: "):
                return json.loads(line.split("multi_ref_summary: ", 1)[1])
        raise AssertionError(f"missing multi_ref_summary in {err!r}")

    # R7.2a: A-B-C and C-B-A orderings isolate Ref B hygiene failure while peers A/C pass
    for order_refs in (
        f"{base}:{head_a},{base}:{head_b_hyg},{base}:{head_c}",
        f"{base}:{head_c},{base}:{head_b_hyg},{base}:{head_a}",
    ):
        capsys.readouterr()
        rc = cli.main(
            [
                "select",
                "--root",
                str(repo),
                "--mode",
                "multi",
                "--refs",
                order_refs,
                "--run",
            ]
        )
        err = capsys.readouterr().err
        assert rc != 0
        summary = _parse_summary(err)
        assert len(summary) == 3
        assert summary[0]["executed"] is True and summary[0]["exit_code"] == 0
        assert summary[1]["executed"] is False and summary[1]["tests_executed"] is False
        assert summary[1]["exit_code"] == 4
        assert summary[2]["executed"] is True and summary[2]["exit_code"] == 0

    # R7.2b: Pre-execution failed check (execution_started=False, status="failed")
    # MUST NOT count as checks_executed=True -> executed stays False (or None on unknown tests)!
    assert (
        selection._item_actually_executed(
            {
                "name": "source",
                "status": "failed",
                "reason": "sources_config_invalid",
                "execution_started": False,
                "execution_kind": "not_started",
            }
        )
        is False
    )
    assert (
        selection._item_actually_executed(
            {
                "name": "whitespace",
                "status": "passed",
                "exit_code": 0,
                "execution_started": True,
            }
        )
        is True
    )

    # R5.1: Docs-only change (0 tests selected!) WITH active DATA/PASS edge on whitespace:
    # single `--run --allow-empty` MUST dispatch plan_executor instead of early-exiting 0!
    _git(repo, "checkout", "-qb", "docs_only", base)
    (repo / "README.md").write_text("docs change\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "docs only change")
    head_docs = _git(repo, "rev-parse", "HEAD").strip()

    dispatched: list[dict] = []

    def _sentinel_exec(plan_doc, **kwargs):
        dispatched.append(plan_doc)
        return {"status": "failed", "exit_code": 7}

    rc_docs = selection.main(
        [
            "--root",
            str(repo),
            "--mode",
            "commit",
            "--base",
            base,
            "--head",
            head_docs,
            "--run",
            "--allow-empty",
        ],
        plan_executor=_sentinel_exec,
    )
    assert rc_docs == 7
    assert len(dispatched) == 1
    assert dispatched[0]["selection"]["tests"] == []
    assert dispatched[0]["selection"]["prerequisites"] == ["prep_docs"]

    # R7.3: --effective-profile on single --run and multi --run is honored (not silently ignored):
    # passing an invalid EffectiveProfile MUST reject (non-zero), never silently succeed!
    bad_profile = tmp_path / "bad-profile.json"
    bad_profile.write_text('{"schema_version": 999}\n', encoding="utf-8")
    with pytest.raises(SystemExit) as exc_single:
        selection.main(
            [
                "--root",
                str(repo),
                "--mode",
                "commit",
                "--base",
                base,
                "--head",
                head_a,
                "--effective-profile",
                str(bad_profile),
                "--run",
            ],
            plan_executor=execution.execute,
        )
    assert exc_single.value.code == 1

    capsys.readouterr()
    rc_multi_prof = cli.main(
        [
            "select",
            "--root",
            str(repo),
            "--mode",
            "multi",
            "--refs",
            f"{base}:{head_a}",
            "--effective-profile",
            str(bad_profile),
            "--run",
        ]
    )
    multi_prof_err = capsys.readouterr().err
    assert rc_multi_prof == 4
    mp_summary = _parse_summary(multi_prof_err)
    assert mp_summary[0]["executed"] is False
    assert mp_summary[0]["exit_code"] == 4


def test_r7_4_r7_5_ip12_malformed_tool_metadata_preserves_siblings_and_single_witness_validation(
    monkeypatch,
):
    """R7.4: malformed metadata or asset mismatch on a known access_id preserves raw
    native facts and legal sibling NativeResults while failing closed on satisfaction.
    R7.5: evaluate_expected_satisfaction validates each result and expected once."""
    docs_def = check_contract.definition_for("docs")
    source = check_contract.source_ref(
        "commit",
        declared_target_tree="a" * 40,
        actual_execution_source="a" * 40,
        verified_scope=["README.md"],
        scope_kind="check_input_closure",
        binding_status="content_digest",
        content_digest="c" * 64,
    )
    rule = check_contract.rule_ref(
        "engineering-ci.hygiene", 1, path="ci-hygiene.toml", digest="b" * 64
    )

    # R7.4a: docs check with valid sibling inventory + malformed links metadata (bad artifact_sha256)
    item_bad_links = {
        "name": "docs",
        "status": "passed",
        "exit_code": 0,
        "executable": "lychee",
        "access_id": "lychee/docs",
        "artifact_sha256": "not-a-valid-sha256",
        "stdout": "ok",
        "stderr": "",
        "inventory": {
            "tool": "git",
            "executable": "git",
            "exit_code": 0,
            "access_id": "git/ls-files",
            "stdout": "README.md\n",
            "stderr": "",
        },
    }
    res_pair_a = execution._native_results(
        docs_def,
        item_bad_links,
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="r7-4-a",
        index=0,
    )
    assert len(res_pair_a) == 2
    inv_res, links_res = res_pair_a
    assert inv_res["tool"] is not None  # legal sibling preserved!
    assert links_res["tool"] is None  # malformed tool never substituted
    assert links_res["native_exit_code"] == 0  # raw native exit preserved!
    assert (
        links_res["evidence"]["tool_resolution_error"] == "tool_artifact_sha256_invalid"
    )
    assert (
        links_res["evidence"]["observed_tool_metadata"]["artifact_sha256"]
        == "not-a-valid-sha256"
    )
    # Satisfaction MUST fail closed because links witness has tool=None
    sat_a = check_contract.evaluate_check_satisfaction(docs_def, res_pair_a)
    assert sat_a["status"] == "unsatisfied"

    # R7.4b: reverse direction — known inventory access with mismatched tool_id, valid sibling links!
    item_bad_inv = {
        "name": "docs",
        "status": "passed",
        "exit_code": 0,
        "executable": "lychee",
        "access_id": "lychee/docs",
        "stdout": "ok",
        "stderr": "",
        "inventory": {
            "tool": "git",
            "executable": "git",
            "exit_code": 0,
            "access_id": "git/ls-files",
            "tool_id": "wrong-inventory-tool",
            "tool_id_source": "eci_pinned_asset",
            "stdout": "README.md\n",
            "stderr": "",
        },
    }
    res_pair_b = execution._native_results(
        docs_def,
        item_bad_inv,
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="r7-4-b",
        index=0,
    )
    assert len(res_pair_b) == 2
    inv_bad, links_ok = res_pair_b
    assert inv_bad["tool"] is None
    assert inv_bad["native_exit_code"] == 0
    assert inv_bad["evidence"]["tool_resolution_error"] == "result_tool_mismatch"
    assert links_ok["tool"] is not None  # legal sibling preserved!
    sat_b = check_contract.evaluate_check_satisfaction(docs_def, res_pair_b)
    assert sat_b["status"] == "unsatisfied"

    # Strict direct native_result & validate_result remain strict on bad ToolRef
    with pytest.raises(check_contract.CheckContractError):
        check_contract.native_result(
            docs_def,
            source=source,
            status="passed",
            native_exit_code=0,
            result_origin="host",
            result_instance="strict-test",
            rule_ref=rule,
            tool={
                "access_id": "git/ls-files",
                "tool_id": "wrong-inventory-tool",
                "tool_id_source": "eci_pinned_asset",
                "authority": "eci_local_entry",
            },
            evidence={"stdout": "x"},
        )

    # R7.5: evaluate_expected_satisfaction validates each result ONCE and expected ONCE
    good_item = {
        "name": "docs",
        "status": "passed",
        "exit_code": 0,
        "executable": "lychee",
        "access_id": "lychee/docs",
        "stdout": "ok",
        "stderr": "",
        "inventory": {
            "tool": "git",
            "executable": "git",
            "exit_code": 0,
            "access_id": "git/ls-files",
            "stdout": "README.md\n",
            "stderr": "",
        },
    }
    good_pair = execution._native_results(
        docs_def,
        good_item,
        name="docs",
        source=source,
        rule=rule,
        baseline=None,
        origin="host",
        run_instance="r7-5",
        index=0,
    )
    expected_inst = {
        "check_id": docs_def.check_id,
        "definition_version": docs_def.definition_version,
        "rule_ref": rule,
        "source_ref": source,
    }
    val_res_calls = 0
    val_exp_calls = 0
    digest_calls = 0
    real_val_res = check_contract.validate_result
    real_val_exp = check_contract.validate_expected_instance
    real_digest = check_contract._digest

    def _spy_val_res(r):
        nonlocal val_res_calls
        val_res_calls += 1
        return real_val_res(r)

    def _spy_val_exp(e):
        nonlocal val_exp_calls
        val_exp_calls += 1
        return real_val_exp(e)

    def _spy_digest(p):
        nonlocal digest_calls
        digest_calls += 1
        return real_digest(p)

    monkeypatch.setattr(check_contract, "validate_result", _spy_val_res)
    monkeypatch.setattr(check_contract, "validate_expected_instance", _spy_val_exp)
    monkeypatch.setattr(check_contract, "_digest", _spy_digest)
    sat_good = check_contract.evaluate_expected_satisfaction(good_pair, expected_inst)
    assert sat_good["status"] == "satisfied"
    assert val_res_calls == 2  # exactly 1 per result (was 8 before R7.5!)
    assert val_exp_calls == 1  # exactly 1 per expected (was 4 before R7.5!)
    assert digest_calls == 4  # exactly 2 per result (content_id + result_id; was 16!)

    # Independent subsequent call with mutated result STILL rejects strictly
    tampered_pair = [good_pair[0], {**good_pair[1], "status": "failed"}]
    with pytest.raises(check_contract.CheckContractError):
        check_contract.evaluate_expected_satisfaction(tampered_pair, expected_inst)


def test_r1_r2_raw_event_target_tree_rules_identity_reuse_profile_and_blocked_prereqs(
    tmp_path, git_tree_export
):
    """R1.1, R1.2, R2.1, R2.2, R2.3: raw event vs comparison baseline + deleted_scope_status,
    per-Ref target-tree workflow rules, complete comparison identity in _selection_matches_inputs,
    per-Ref profile-only actionlint + Host omitted guard, and blocked Ref prerequisite clearing
    + per-Ref config_binding axis distinction."""
    repo = tmp_path / "r1-r2-repo"
    _, _, _ = _init_dual_module_ab_repo(
        repo,
        checks=("actionlint",),
        extra_top_toml='ignored_files = ["ci-effective-profile.json"]\n',
        extra_selection_toml=(
            "[prerequisites]\n"
            'prep_a = ["tests.test_a"]\n'
            "[prerequisite_actions.prep_a]\n"
            'type = "command"\n'
            f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
        ),
    )
    # Add baseline workflow, actionlint config, and repo-local EffectiveProfile
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\non: [push]\njobs:\n  ok:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / ".github" / "actionlint.yaml").write_text(
        "self-hosted-runner:\n  labels: [base-runner]\n",
        encoding="utf-8",
        newline="\n",
    )
    prof_path = repo / "ci-effective-profile.json"
    prof_v1 = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_a",
        targets=["refs/heads/ref_a", "refs/heads/ref_b", "refs/heads/ref_del"],
        declared_checks=["whitespace", "actionlint"],
    )
    prof_path.write_text(
        json.dumps(prof_v1, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add workflow, actionlint config, and profile")
    wf_base = _git(repo, "rev-parse", "HEAD").strip()

    # --- R1.1: raw event endpoints vs comparison baseline + deleted_scope_status ---
    _git(repo, "checkout", "-qb", "create_branch", wf_base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # created\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "create branch commit")
    create_head = _git(repo, "rev-parse", "HEAD").strip()
    cfg = selection.load_config(repo / "ci-selection.toml")

    zero = "0" * 40
    create_cs = selection.changeset(
        repo,
        base=zero,
        mode="push",
        before=zero,
        after=create_head,
        local_ref="refs/heads/create_branch",
        remote_ref="refs/heads/create_branch",
        new_ref_baseline=wf_base,
    )
    assert create_cs.raw_before == zero
    assert create_cs.raw_after == create_head
    assert create_cs.base_commit == wf_base
    assert create_cs.ref_action == "create"
    assert create_cs.baseline_status == "policy"
    create_plan = selection.plan(
        selection.select(create_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert create_plan["git"]["raw_before"] == zero
    assert create_plan["git"]["base_commit"] == wf_base
    assert (
        planning_verification.verify_plan_projection(create_plan, root=repo)["status"]
        == "unverifiable"
    )  # native_graph_not_bound, NOT rejected
    # Forging ref_action or force_push on a push Plan MUST be rejected
    forged_action = json.loads(json.dumps(create_plan))
    forged_action["git"]["ref_action"] = "update"
    forged_action["git"]["raw_before"] = wf_base
    forged_action["git"]["baseline_status"] = "resolved"
    forged_action["git"]["force_push"] = True
    forged_action.pop("expected_checks", None)
    with pytest.raises(
        planning_verification.PlanVerificationError, match="comparison_scope_mismatch"
    ):
        planning_verification.verify_plan_projection(forged_action, root=repo)

    # R1.1 deleted_scope_status: v2 Plan missing or invalid status NEVER infers resolved=True
    for bad_del_git in (
        {
            "schema_version": 2,
            "git": {
                "snapshot": "commit",
                "base_commit": wf_base,
                "head_commit": create_head,
                "changed_paths": [],
                "deleted_paths": [],
                "comparison_status": "complete",
            },
        },
        {
            "schema_version": 2,
            "git": {
                "snapshot": "commit",
                "base_commit": wf_base,
                "head_commit": create_head,
                "changed_paths": [],
                "deleted_paths": [],
                "comparison_status": "complete",
                "deleted_scope_status": "bogus",
            },
        },
        {
            "schema_version": 2,
            "git": {
                "snapshot": "commit",
                "base_commit": wf_base,
                "head_commit": create_head,
                "changed_paths": [],
                "deleted_paths": [],
                "comparison_status": "complete",
                "deleted_scope_status": "unknown",
            },
        },
    ):
        assert (
            planning_view.read_changeset(bad_del_git, repo).deleted_paths_resolved
            is False
        )
    assert (
        planning_view.read_changeset(
            {
                "schema_version": 2,
                "git": {
                    "snapshot": "commit",
                    "base_commit": wf_base,
                    "head_commit": create_head,
                    "changed_paths": [],
                    "deleted_paths": [],
                    "comparison_status": "complete",
                    "deleted_scope_status": "resolved",
                },
            },
            repo,
        ).deleted_paths_resolved
        is True
    )
    assert (
        planning_view.read_changeset(
            {
                "schema_version": 1,
                "git": {
                    "snapshot": "commit",
                    "base_commit": wf_base,
                    "head_commit": create_head,
                    "changed_paths": [],
                    "deleted_paths": [],
                },
            },
            repo,
        ).deleted_paths_resolved
        is True
    )

    # --- R2.1: same tree + same paths but DIFFERENT base_commit MUST NOT reuse selection ---
    _git(repo, "checkout", "-q", wf_base)
    _git(repo, "commit", "--allow-empty", "-qm", "empty-1")
    empty_a = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "commit", "--allow-empty", "-qm", "empty-2")
    empty_b = _git(repo, "rev-parse", "HEAD").strip()
    cs_same_tree_1 = selection.changeset(
        repo, base=wf_base, head=empty_b, mode="commit"
    )
    cs_same_tree_2 = selection.changeset(
        repo, base=empty_a, head=empty_b, mode="commit"
    )
    assert cs_same_tree_1.tree == cs_same_tree_2.tree
    assert cs_same_tree_1.paths == cs_same_tree_2.paths == ()
    assert cs_same_tree_1.base_commit != cs_same_tree_2.base_commit
    sel_1 = selection.select(cs_same_tree_1, cfg, root=repo)
    assert planning_scope._selection_matches_inputs(
        sel_1, changes=cs_same_tree_1, config=cfg, full=False
    )
    assert not planning_scope._selection_matches_inputs(
        sel_1, changes=cs_same_tree_2, config=cfg, full=False
    )
    dec_2 = planning_scope.evaluate_scope(
        cs_same_tree_2, cfg, repo, selection_result=sel_1
    )
    assert dec_2.selection.changeset.base_commit == empty_a

    # --- R1.2 + R2.2: two Refs with DIFFERENT .github/actionlint.yaml bytes & profile-only on Ref A ---
    _git(repo, "checkout", "-qb", "ref_a_branch", wf_base)
    (repo / ".github" / "actionlint.yaml").write_text(
        "self-hosted-runner:\n  labels: [ref-a-only]\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / ".github" / "workflows" / "only_a.yml").write_text(
        "name: only-a\non: [push]\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo a\n",
        encoding="utf-8",
        newline="\n",
    )
    prof_v2 = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_a",
        targets=["refs/heads/ref_a", "refs/heads/ref_b"],
        declared_checks=["whitespace", "actionlint"],
        profile_revision="rev-2",
    )
    prof_path.write_text(
        json.dumps(prof_v2, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref A actionlint config + extra workflow + profile")
    ref_a_head = _git(repo, "rev-parse", "HEAD").strip()

    # Ref A2: profile-only change (NO workflow/config edit, ONLY ci-effective-profile.json!)
    _git(repo, "checkout", "-qb", "ref_prof_only", wf_base)
    prof_only_data = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_a",
        targets=["refs/heads/ref_a", "refs/heads/ref_b"],
        declared_checks=["whitespace", "actionlint"],
    )
    prof_path.write_text(
        json.dumps(prof_only_data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "ci-effective-profile.json")
    _git(repo, "commit", "-qm", "ref A profile-only change")
    ref_prof_only_head = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "-qb", "ref_b_branch", wf_base)
    (repo / ".github" / "actionlint.yaml").write_text(
        "self-hosted-runner:\n  labels: [ref-b-only]\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref B distinct actionlint config")
    ref_b_head = _git(repo, "rev-parse", "HEAD").strip()

    # Ref B2: untouched workflow & untouched profile (only src/pkg/a.py)
    _git(repo, "checkout", "-qb", "ref_b_code_only", wf_base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # code only\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref B code only")
    ref_b_code_head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", wf_base)

    # R1.2: Ref A and Ref B MUST bind DISTINCT actionlint rule_ref digests from their own target trees
    ab_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/ref_a", ref_a_head, "refs/heads/ref_a", wf_base),
            ("refs/heads/ref_b", ref_b_head, "refs/heads/ref_b", wf_base),
        ],
    )
    ab_plan = selection.plan(
        selection.select(ab_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=prof_path,
    )
    ref_a_al_scope = next(
        s
        for s in ab_plan["selection"]["per_ref"][0]["check_scope"]
        if s["name"] == "actionlint"
    )
    ref_b_al_scope = next(
        s
        for s in ab_plan["selection"]["per_ref"][1]["check_scope"]
        if s["name"] == "actionlint"
    )
    # Ref A sees only_a.yml from Ref A's target tree even though checkout is at wf_base!
    assert ".github/workflows/only_a.yml" in ref_a_al_scope["inputs"]
    assert ".github/workflows/only_a.yml" not in ref_b_al_scope["inputs"]
    ref_a_al_exp = next(
        c
        for c in ab_plan["expected_checks"]["per_ref"][0]["checks"]
        if c["name"] == "actionlint"
    )
    ref_b_al_exp = next(
        c
        for c in ab_plan["expected_checks"]["per_ref"][1]["checks"]
        if c["name"] == "actionlint"
    )
    assert ref_a_al_exp["rule_ref"]["sha256"] != ref_b_al_exp["rule_ref"]["sha256"]
    assert (
        planning_verification.verify_plan_projection(ab_plan, root=repo)["status"]
        == "verified"
    )

    # Cross-Ref rule digest spoofing MUST fail independent verification!
    spoof_rule = json.loads(json.dumps(ab_plan))
    for item in spoof_rule["expected_checks"]["per_ref"][1]["checks"]:
        if item["name"] == "actionlint":
            item["rule_ref"] = dict(ref_a_al_exp["rule_ref"])
    with pytest.raises(planning_verification.PlanVerificationError):
        planning_verification.verify_plan_projection(spoof_rule, root=repo)

    # R2.2: Profile-only on Ref A triggers Ref A actionlint WITHOUT broadcasting to Ref B!
    prof_only_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/ref_a", ref_prof_only_head, "refs/heads/ref_a", wf_base),
            ("refs/heads/ref_b", ref_b_code_head, "refs/heads/ref_b", wf_base),
        ],
    )
    prof_only_plan = selection.plan(
        selection.select(prof_only_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=prof_path,
    )
    a_al = next(
        s
        for s in prof_only_plan["selection"]["per_ref"][0]["check_scope"]
        if s["name"] == "actionlint"
    )
    b_al = next(
        s
        for s in prof_only_plan["selection"]["per_ref"][1]["check_scope"]
        if s["name"] == "actionlint"
    )
    assert a_al["status"] == "selected"
    assert ".github/workflows/ci.yml" in a_al["inputs"]
    assert b_al["status"] == "not_applicable"
    assert (
        planning_verification.verify_plan_projection(prof_only_plan, root=repo)[
            "status"
        ]
        == "verified"
    )

    # R2.2 Host omitted guard catches omitted actionlint on single-ref profile-only Plan!
    single_prof_cs = selection.changeset(
        repo,
        base=wf_base,
        before=wf_base,
        after=ref_prof_only_head,
        mode="push",
        local_ref="refs/heads/ref_a",
        remote_ref="refs/heads/ref_a",
    )
    single_prof_plan = selection.plan(
        selection.select(single_prof_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=prof_path,
    )
    omitted_prof = execution.omitted_workflow_script_checks(
        single_prof_plan, [], root=repo
    )
    assert [item["name"] for item in omitted_prof] == ["actionlint"]
    # Control: code-only Plan without profile change does NOT trigger false omitted actionlint
    single_code_cs = selection.changeset(
        repo,
        base=wf_base,
        before=wf_base,
        after=ref_b_code_head,
        mode="push",
        local_ref="refs/heads/ref_b",
        remote_ref="refs/heads/ref_b",
    )
    single_code_plan = selection.plan(
        selection.select(single_code_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=prof_path,
    )
    assert (
        execution.omitted_workflow_script_checks(single_code_plan, [], root=repo) == []
    )

    # --- R2.3: A valid / B config-blocked / C deleted -> B clears stale prereq & axis="mismatch" ---
    _git(repo, "checkout", "-qb", "ref_blocked_cfg", wf_base)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # blocked\n", encoding="utf-8", newline="\n"
    )
    (repo / "ci-selection.toml").write_text(
        (repo / "ci-selection.toml").read_text(encoding="utf-8") + "\n# drifted\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref B drifted config + a.py")
    ref_blocked_head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", wf_base)

    abc_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/ref_a", ref_b_code_head, "refs/heads/ref_a", wf_base),
            ("refs/heads/ref_b", ref_blocked_head, "refs/heads/ref_b", wf_base),
            ("refs/heads/ref_del", zero, "refs/heads/ref_del", wf_base),
        ],
    )
    abc_plan = selection.plan(
        selection.select(abc_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert abc_plan["selection"]["per_ref"][0]["status"] == "targeted"
    assert abc_plan["selection"]["per_ref"][0]["prerequisites"] == ["prep_a"]
    assert abc_plan["selection"]["per_ref"][1]["status"] == "blocked"
    assert (
        abc_plan["selection"]["per_ref"][1]["prerequisites"] == []
    )  # NO stale base prereq!
    assert abc_plan["selection"]["per_ref"][2]["status"] == "not_applicable"
    assert abc_plan["selection"]["per_ref"][2]["prerequisites"] == []
    abc_handoff = planning_verification.verify_per_ref_source_handoff(
        abc_plan, root=repo
    )
    assert abc_handoff["per_ref_config_binding"] == [
        "actual",
        "mismatch",
        "ref_deleted",
    ]
    assert abc_handoff["axes"]["config_binding"] == "mismatch"


def test_r3_independent_policies_non_odb_model_tamper_and_aggregate_tach_graph(
    tmp_path, git_tree_export
):
    """R3.1: missing unrelated policy never masks tampered peer policy or verifiable check_scope;
    R3.2 (§225.2): non-ODB materialized replay catches wire normalized strict_modules tamper across
    all four strong facades; R3.3 (§225.3): aggregate inputs.tach phantom+rehash is rejected."""
    repo = tmp_path / "r3-repo"
    _, _, _ = _init_dual_module_ab_repo(repo)
    (repo / "ci-sources.toml").write_text(
        'schema_version = 1\nmanifest = "sources/manifest.json"\nacquired_roots = ["sources"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "sources").mkdir()
    (repo / "sources" / "manifest.json").write_text(
        '{"schema_version": 1, "entries": []}\n',
        encoding="utf-8",
        newline="\n",
    )
    prof_path = repo / "ci-effective-profile.json"
    prof = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/main",
        declared_checks=["whitespace", "source"],
    )
    prof_path.write_text(
        json.dumps(prof, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add sources and profile")
    pol_base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 1  # r3\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "touch a.py")
    pol_head = _git(repo, "rev-parse", "HEAD").strip()

    cfg_path = repo / "ci-selection.toml"
    cfg = selection.load_config(cfg_path)
    single_cs = selection.changeset(
        repo,
        base=pol_base,
        before=pol_base,
        after=pol_head,
        mode="push",
        local_ref="refs/heads/main",
        remote_ref="refs/heads/main",
    )
    single_plan = selection.plan(
        selection.select(single_cs, cfg, root=repo, use_native_tach=True),
        config=cfg,
        config_path=cfg_path,
        root=repo,
        effective_profile_path=prof_path,
        use_native_tach=True,
    )

    # --- R3.1: missing hygiene MUST NOT mask tampered sources or tampered source check_scope ---
    missing_hyg = json.loads(json.dumps(single_plan))
    missing_hyg["inputs"]["hygiene"]["path"] = "missing-hygiene.toml"
    missing_hyg["inputs"]["hygiene"]["effective_check_config_ref"]["path"] = (
        "missing-hygiene.toml"
    )
    missing_hyg.pop("expected_checks", None)
    # Valid control with only hygiene missing stays unverifiable
    res_missing_hyg = planning_verification.verify_plan_projection(
        missing_hyg, root=repo
    )
    assert res_missing_hyg["status"] == "unverifiable"
    assert res_missing_hyg["reason"] == "decision_config_unavailable"

    # Tamper sources scope while hygiene is missing -> MUST still reject!
    bad_src_scope = json.loads(json.dumps(missing_hyg))
    for item in bad_src_scope["check_scope"]:
        if item["name"] == "source":
            item["status"] = "selected"
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="decision_check_scope_mismatch",
    ):
        planning_verification.verify_plan_projection(bad_src_scope, root=repo)

    # Tamper effective_profile while hygiene is missing -> MUST still reject!
    bad_prof = json.loads(json.dumps(missing_hyg))
    bad_prof["inputs"]["effective_profile"]["profile_sha256"] = "0" * 64
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(bad_prof, root=repo)

    # Swapped order: missing sources MUST NOT mask tampered whitespace check_scope!
    missing_src = json.loads(json.dumps(single_plan))
    missing_src["inputs"]["sources"]["path"] = "missing-sources.toml"
    missing_src["inputs"]["sources"]["effective_check_config_ref"]["path"] = (
        "missing-sources.toml"
    )
    missing_src.pop("expected_checks", None)
    assert (
        planning_verification.verify_plan_projection(missing_src, root=repo)["status"]
        == "unverifiable"
    )
    bad_ws_scope = json.loads(json.dumps(missing_src))
    for item in bad_ws_scope["check_scope"]:
        if item["name"] == "whitespace":
            item["status"] = "not_applicable"
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="decision_check_scope_mismatch",
    ):
        planning_verification.verify_plan_projection(bad_ws_scope, root=repo)

    # --- R3.2 (§225.2): Non-ODB wire normalized strict_modules=false + recomputed effective_config_ref ---
    _git(repo, "checkout", "-qb", "r3_ref2", pol_base)
    (repo / "src" / "pkg" / "b.py").write_text(
        "B = 1  # r3_ref2\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "touch b.py")
    pol_head_2 = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", pol_head)

    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/one", pol_head, "refs/heads/one", pol_base),
            ("refs/heads/two", pol_head_2, "refs/heads/two", pol_base),
        ],
    )
    multi_plan = selection.plan(
        selection.select(multi_cs, cfg, root=repo),
        config=cfg,
        config_path=cfg_path,
        root=repo,
    )
    tree_1 = multi_plan["git"]["references"][0]["tree"]
    tree_2 = multi_plan["git"]["references"][1]["tree"]
    mats = {
        tree_1: git_tree_export(repo, tree_1, tmp_path / "r3_mat_1", autocrlf="false"),
        tree_2: git_tree_export(repo, tree_2, tmp_path / "r3_mat_2", autocrlf="false"),
    }
    no_odb = tmp_path / "r3_no_odb"
    no_odb.mkdir()
    # Point repo_root to unavailable path so original disk locator cannot be read
    detached = json.loads(json.dumps(multi_plan))
    detached["git"]["repo_root"] = str(tmp_path / "nonexistent-original-checkout")
    detached["inputs"]["config"]["path"] = "ci-selection.toml"
    detached["inputs"]["hygiene"]["path"] = "ci-hygiene.toml"
    detached["inputs"]["sources"]["path"] = "ci-sources.toml"

    # Control: honest detached non-ODB verifies source handoff & keeps overall unverifiable
    ok_handoff = planning_verification.verify_per_ref_source_handoff(
        detached, root=no_odb, materialized_sources=mats
    )
    assert ok_handoff["origin"] == "materialized_source_tree"
    assert ok_handoff["axes"]["config_binding"] == "verified"
    ok_proj = planning_verification.verify_plan_projection(
        detached, root=no_odb, materialized_sources=mats
    )
    assert ok_proj["status"] == "unverifiable"

    # §225.2 Attack: flip strict_modules=false in wire normalized + recompute effective_config_ref!
    from engineering_ci.configuration import selection as sel_cfg_mod

    tampered_non_odb = json.loads(json.dumps(detached))
    cfg_wire = tampered_non_odb["inputs"]["config"]
    assert cfg_wire["normalized"]["strict_modules"] is True
    cfg_wire["normalized"]["strict_modules"] = False
    recomputed_ref = sel_cfg_mod._config_ref_digest(
        cfg_wire["sha256"], cfg_wire["normalized"]
    )
    cfg_wire["effective_config_ref"]["sha256"] = f"sha256:{recomputed_ref}"

    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="config_identity_file_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(
            tampered_non_odb, root=no_odb, materialized_sources=mats
        )
    with pytest.raises(plan_contract.PlanError, match="config_identity_file_mismatch"):
        plan_contract.validate(tampered_non_odb, root=no_odb, materialized_sources=mats)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="config_identity_file_mismatch",
    ):
        planning_verification.verify_plan_projection(
            tampered_non_odb, root=no_odb, materialized_sources=mats
        )
    with pytest.raises(
        expected_checks.ExpectedError, match="config_identity_file_mismatch"
    ):
        expected_checks.validate_projection(
            tampered_non_odb["expected_checks"],
            tampered_non_odb["git"],
            tampered_non_odb["check_scope"],
            plan=tampered_non_odb,
            root=no_odb,
            materialized_sources=mats,
        )

    # --- R3.3 (§225.3): Aggregate inputs.tach phantom module + rehashed digest rejected! ---
    honest_odb = planning_verification.verify_plan_projection(multi_plan, root=repo)
    assert honest_odb["status"] == "verified"
    assert honest_odb["tach_graph_verification"]["status"] == "verified"

    phantom_tach = json.loads(json.dumps(multi_plan))
    phantom_tach["inputs"]["tach"]["modules"] = [
        *phantom_tach["inputs"]["tach"]["modules"],
        "pkg.phantom",
    ]
    phantom_tach["inputs"]["tach"]["reverse"]["pkg.phantom"] = []
    phantom_tach["inputs"]["tach"]["graph_digest"] = planning_scope.tach_graph_digest(
        phantom_tach["inputs"]["tach"]["modules"],
        phantom_tach["inputs"]["tach"]["reverse"],
    )
    with pytest.raises(
        planning_verification.PlanVerificationError, match="tach_graph_digest_mismatch"
    ):
        planning_verification.verify_per_ref_source_handoff(phantom_tach, root=repo)
    with pytest.raises(plan_contract.PlanError, match="tach_graph_digest_mismatch"):
        plan_contract.validate(phantom_tach, root=repo)
    with pytest.raises(
        planning_verification.PlanVerificationError, match="tach_graph_digest_mismatch"
    ):
        planning_verification.verify_plan_projection(phantom_tach, root=repo)


def test_r4_r5_2_r6_1_target_intent_overlay_provenance_prereq_and_plan_view(tmp_path):
    """R4.1: partial target decision accepts valid node/file/package/custom/typed-Directory
    targets and rejects nonexistent targets even with unrelated DATA edges;
    R4.2: Host overlay preserves typed Directory provenance and prevents base package hijack
    with stale generated_origin cleared on fallback; R5.2: shared prerequisite matcher parity;
    R6.1: PlanView rejects duplicate scope, unsupported status, and framework scope conflicts."""
    # --- R4.1 + R4.2 on a real Git repo with package, custom file, and Directory producer ---
    gen_script = (
        "import os; from pathlib import Path; "
        "root = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']); "
        "(root / 'tests' / 'gen').mkdir(parents=True, exist_ok=True); "
        "(root / 'tests' / 'gen' / 'test_dir_gen.py').write_text("
        "'def test_from_dir():\\n    assert True\\n', encoding='utf-8')"
    )
    extra_toml = (
        "[prerequisites]\n"
        'base_p = ["tests/test_a.py::test_a"]\n'
        "[prerequisite_actions.base_p]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
        "[prerequisite_actions.gen_dir]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', gen_script])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "gen_dir" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "data"\n'
        "requires_pass = true\n"
        'output_ref = { kind = "directory", path = "tests/gen" }\n'
    )
    repo = tmp_path / "r4-repo"
    base, _, _ = _init_dual_module_ab_repo(repo, extra_selection_toml=extra_toml)
    (repo / "tests" / "pkg").mkdir(parents=True)
    (repo / "tests" / "pkg" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (repo / "tests" / "pkg" / "test_in_pkg.py").write_text(
        "def test_in_pkg():\n    assert True\n", encoding="utf-8", newline="\n"
    )
    (repo / "tests" / "custom_checks.py").write_text(
        "def test_custom():\n    assert True\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add package and custom test file")
    head = _git(repo, "rev-parse", "HEAD").strip()

    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    base_plan = selection.plan(
        selection.select(cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )

    # Create shallow clone so _verify_partial_target_decision runs on targeted Plans
    shallow = tmp_path / "r4-shallow"
    _git(tmp_path, "clone", "--depth", "1", repo.as_uri(), str(shallow))

    def _set_targeted_plan(
        plan_doc: dict[str, object], target: str, prereqs: list[str]
    ) -> None:
        ordered = sorted(prereqs)
        plan_doc["selection"]["tests"] = [target]
        plan_doc["selection"]["status"] = "targeted"
        plan_doc["selection"]["escalated"] = False
        plan_doc["selection"]["full_tests"] = False
        plan_doc["selection"]["prerequisites"] = ordered
        plan_doc["check_scope"][0]["status"] = "targeted"
        plan_doc["check_scope"][0]["inputs"] = [target]
        dep = plan_doc["dependency_contract"]
        dep["prerequisites"] = ordered
        dep["required_actions"] = ordered
        dep["prerequisite_actions"] = ordered
        dep["edges"] = [
            edge
            for edge in dep["edges"]
            if edge.get("producer_ref", {}).get("name") in ordered
        ]
        plan_doc["prerequisite_actions"] = {
            name: val
            for name, val in plan_doc["prerequisite_actions"].items()
            if name in ordered
        }
        plan_doc.pop("expected_checks", None)

    for valid_target in (
        "tests/test_a.py",
        "tests/test_a.py::test_a",
        "tests/pkg",
        "tests/custom_checks.py",
        "tests/gen/test_dir_gen.py",
    ):
        cand = json.loads(json.dumps(base_plan))
        expected_prereqs = ["gen_dir"]
        if valid_target in {"tests/test_a.py", "tests/test_a.py::test_a"}:
            expected_prereqs = ["base_p", "gen_dir"]
        _set_targeted_plan(cand, valid_target, expected_prereqs)
        proof = planning_verification.verify_plan_projection(cand, root=shallow)
        assert proof["status"] == "unverifiable", (valid_target, proof)

    # Nonexistent target MUST be rejected even when a DATA edge exists for docs (or tests)!
    bad_target_plan = json.loads(json.dumps(base_plan))
    _set_targeted_plan(bad_target_plan, "tests/never_existed.py", ["gen_dir"])
    with pytest.raises(
        planning_verification.PlanVerificationError, match="tach_selection_mismatch"
    ):
        planning_verification.verify_plan_projection(bad_target_plan, root=shallow)

    # R4.2a: Real Host execution with typed Directory producer retains generated_origin
    # on bound_targets AND in NativeResult.input_refs!
    dir_plan = json.loads(json.dumps(base_plan))
    _set_targeted_plan(dir_plan, "tests/gen/test_dir_gen.py", ["gen_dir"])
    exec_rep = execution.execute(dir_plan, root=repo)
    assert exec_rep["tests"]["status"] == "passed", exec_rep
    bound_t = exec_rep["tests"]["observation"]["bound_targets"]
    assert len(bound_t) == 1
    assert bound_t[0]["generated_origin"]["kind"] == "directory"
    assert bound_t[0]["generated_origin"]["path"] == "tests/gen"
    assert bound_t[0]["generated_origin"]["producer_ref"] == {
        "kind": "prerequisite_action",
        "name": "gen_dir",
    }
    nr_inputs = exec_rep["tests"]["native_results"][0]["input_refs"]
    bound_refs = [r for r in nr_inputs if r.get("kind") == "bound_test_target"]
    assert len(bound_refs) == 1
    assert bound_refs[0]["generated_origin"]["kind"] == "directory"

    # R4.2b: Base package tests/pkg/__init__.py MUST NOT be hijacked by dotted overlay
    # file `tests.pkg`, and stale generated_origin MUST be cleared on fallback to base!
    base_members = {
        "tests/pkg": "directory",
        "tests/pkg/__init__.py": "file",
        "tests/pkg/test_in_pkg.py": "file",
    }
    overlaid_members = {
        **base_members,
        "tests.pkg": "file",
    }
    stale_intent = planning_scope.TargetIntent(
        raw_target="tests.pkg",
        intent_kind="generated",
        logical_path="tests.pkg",
        node_id=None,
        generated_origin={"kind": "file", "path": "tests.pkg"},
    )
    bound_pkg = planning_scope.bind_test_targets(
        [stale_intent],
        overlaid_members.get,
        base_lookup=base_members.get,
        bound_source=True,
        overlaid=True,
        delivered_outputs=[{"kind": "file", "path": "tests.pkg"}],
    )
    assert bound_pkg[0].kind == "directory"
    assert bound_pkg[0].resolved_path == "tests/pkg"
    assert bound_pkg[0].argument == "./tests/pkg"
    assert bound_pkg[0].generated_origin is None  # cleared on fallback to base!

    # --- R5.2: shared pure match_base_prerequisites parity ---
    lookup = planning_scope.pytest_source_lookup(repo, None)
    for tlist, esc, full_flag in (
        (("tests/test_a.py",), False, False),
        (("tests/test_a.py::test_a",), False, False),
        (("tests/test_b.py",), False, False),
        ((), False, False),
        ((), True, False),
        ((), False, True),
    ):
        assert planning_scope.match_base_prerequisites(
            cfg, tlist, escalated=esc, full_tests=full_flag, source_lookup=lookup
        ) == planning_verification._base_prerequisites_for_declared_tests(
            cfg, tlist, escalated=esc, full_tests=full_flag, source=repo
        )

    # --- R6.1: PlanView rejects duplicate scope, unsupported status, blocked+tests,
    # and contradictory non-active framework scope ---
    for bad_plan, expected_code in (
        (
            {
                "kind": plan_contract.PLAN_KIND,
                "schema_version": 2,
                "git": {"snapshot": "worktree", "changed_paths": []},
                "check_scope": [
                    {"name": "docs", "status": "selected"},
                    {"name": "docs", "status": "not_applicable"},
                ],
                "selection": {"tests": [], "framework": "pytest", "prerequisites": []},
            },
            "check_scope_duplicate",
        ),
        (
            {
                "kind": plan_contract.PLAN_KIND,
                "schema_version": 2,
                "git": {"snapshot": "worktree", "changed_paths": []},
                "check_scope": [{"name": "docs", "status": "invented_status"}],
                "selection": {"tests": [], "framework": "pytest", "prerequisites": []},
            },
            "check_scope_status_unsupported",
        ),
        (
            {
                "kind": plan_contract.PLAN_KIND,
                "schema_version": 2,
                "git": {"snapshot": "worktree", "changed_paths": []},
                "check_scope": [{"name": "pytest", "status": "not_applicable"}],
                "selection": {
                    "tests": ["tests.test_a"],
                    "framework": "pytest",
                    "prerequisites": [],
                },
            },
            "framework_scope_conflict",
        ),
        (
            {
                "kind": plan_contract.PLAN_KIND,
                "schema_version": 2,
                "git": {"snapshot": "worktree", "changed_paths": []},
                "selection": {
                    "status": "blocked",
                    "tests": ["tests.test_a"],
                    "framework": "pytest",
                    "prerequisites": [],
                },
            },
            "blocked_plan_has_test_targets",
        ),
    ):
        with pytest.raises(planning_view.PlanViewError) as exc_info:
            planning_view.read_plan_view(bad_plan)
        assert exc_info.value.code == expected_code


def test_r8_5_r8_6_r5_3_r6_2_r7_6_consumer_boundaries_and_static_helper(
    tmp_path, monkeypatch
):
    """R8.6 (E24): missing/empty/invalid root fails closed with source_resolution_root_missing
    while explicit cwd '.' passes root binding; R7.6: missing executable vs real exit 127;
    R5.3: producer failure vs missing-output separation & shared DATA output + peer;
    R6.2: CI Bundle exact pin & disk vs loaded module identity distinction;
    R8.5 (§148): static helper module without manual [module_tests] registration."""
    # --- E24: resolve_check_source_and_artifacts root handling ---
    repo = tmp_path / "e24-repo"
    base, head, _ = _init_dual_module_ab_repo(repo)
    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base, head=head, mode="commit")
    real_plan = selection.plan(
        selection.select(cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    no_root_plan = json.loads(json.dumps(real_plan))
    no_root_plan["git"].pop("repo_root", None)
    for bad_root in (None, "", "   ", tmp_path / "absent-dir", repo / "tach.toml"):
        with pytest.raises(
            execution.ExecutionError, match="source_resolution_root_missing"
        ):
            execution.build_source_resolution(no_root_plan, "whitespace", root=bad_root)
    # Explicit cwd "." MUST succeed past root validation and emit a valid source_receipt_ref!
    monkeypatch.chdir(repo)
    res_cwd = execution.build_source_resolution(no_root_plan, "whitespace", root=".")
    assert res_cwd["source_receipt_ref"]["name"] == "independent-source-resolution"

    # --- R7.6: missing executable (execution_started=False) vs real exit 127 (started=True) ---
    r76_extra = (
        "[prerequisite_actions.missing_bin]\n"
        'type = "command"\n'
        'argv = ["definitely_missing_eci_binary_xyz_999"]\n'
        "[prerequisite_actions.exit_127_bin]\n"
        'type = "command"\n'
        f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(127)'])}\n"
        "[[dependency_edges]]\n"
        'producer_ref = { kind = "prerequisite_action", name = "missing_bin" }\n'
        'consumer_ref = { kind = "tests" }\n'
        'dependency_kind = "pre_execution_pass"\n'
        "requires_pass = true\n"
    )
    r76_repo = tmp_path / "r76-repo"
    b76, h76, _ = _init_dual_module_ab_repo(r76_repo, extra_selection_toml=r76_extra)
    c76 = selection.load_config(r76_repo / "ci-selection.toml")
    cs76 = selection.changeset(r76_repo, base=b76, head=h76, mode="commit")
    p76 = selection.plan(
        selection.select(cs76, c76, root=r76_repo),
        config=c76,
        config_path=r76_repo / "ci-selection.toml",
        root=r76_repo,
    )
    rep_missing = execution.execute(p76, root=r76_repo)
    p76_missing = next(
        item for item in rep_missing["prerequisites"] if item["name"] == "missing_bin"
    )
    assert p76_missing["status"] == "not_executed"
    assert p76_missing["reason"] == "executable_missing"
    assert p76_missing["execution_started"] is False
    assert p76_missing["exit_code"] is None
    assert "missing executable" in (p76_missing.get("stderr") or "")
    assert rep_missing["tests"]["status"] == "not_executed"
    assert rep_missing["tests"].get("blocked_by")
    assert rep_missing["status"] == "blocked"
    # Now real exit 127 from real Python process (started=True, status="failed", exit=127)
    r76_exit_repo = tmp_path / "r76-exit-repo"
    exit_127_script = 'import sys; sys.stderr.write("real127"); sys.exit(127)'
    b76e, h76e, _ = _init_dual_module_ab_repo(
        r76_exit_repo,
        extra_selection_toml=(
            "[prerequisite_actions.exit_127_bin]\n"
            'type = "command"\n'
            f"argv = {json.dumps([sys.executable, '-c', exit_127_script])}\n"
            "[[dependency_edges]]\n"
            'producer_ref = { kind = "prerequisite_action", name = "exit_127_bin" }\n'
            'consumer_ref = { kind = "tests" }\n'
            'dependency_kind = "pre_execution_pass"\n'
            "requires_pass = true\n"
        ),
    )
    c76e = selection.load_config(r76_exit_repo / "ci-selection.toml")
    cs76e = selection.changeset(r76_exit_repo, base=b76e, head=h76e, mode="commit")
    p76e = selection.plan(
        selection.select(cs76e, c76e, root=r76_exit_repo),
        config=c76e,
        config_path=r76_exit_repo / "ci-selection.toml",
        root=r76_exit_repo,
    )
    rep_real127 = execution.execute(p76e, root=r76_exit_repo)
    p76_real = next(
        item for item in rep_real127["prerequisites"] if item["name"] == "exit_127_bin"
    )
    assert p76_real["status"] == "failed"
    assert p76_real["execution_started"] is True
    assert p76_real["exit_code"] == 127
    assert "real127" in (p76_real.get("stderr") or "")
    assert rep_real127["tests"]["status"] == "not_executed"
    assert rep_real127["tests"].get("blocked_by")
    assert rep_real127["status"] == "failed"

    # Also verify internal TypeError inside a 2-arg runner is NOT swallowed by retry
    def _boom_runner(argv, root):
        raise TypeError("internal runner bug")

    with pytest.raises(TypeError, match="internal runner bug"):
        execution._run_command(["echo", "hi"], r76_exit_repo, runner=_boom_runner)

    # --- R5.3: producer exit 0 with missing DATA output vs producer exit 1 + peer isolation ---
    r53_repo = tmp_path / "r53-repo"
    b53, h53, _ = _init_dual_module_ab_repo(
        r53_repo,
        extra_selection_toml=(
            "[prerequisite_actions.no_emit]\n"
            'type = "command"\n'
            f"argv = {json.dumps([sys.executable, '-c', 'import sys; sys.exit(0)'])}\n"
            "[[dependency_edges]]\n"
            'producer_ref = { kind = "prerequisite_action", name = "no_emit" }\n'
            'consumer_ref = { kind = "tests" }\n'
            'dependency_kind = "data"\n'
            "requires_pass = true\n"
            'output_ref = { kind = "file", path = "tests/never_written.py" }\n'
        ),
    )
    c53 = selection.load_config(r53_repo / "ci-selection.toml")
    cs53 = selection.changeset(r53_repo, base=b53, head=h53, mode="commit")
    p53 = selection.plan(
        selection.select(cs53, c53, root=r53_repo),
        config=c53,
        config_path=r53_repo / "ci-selection.toml",
        root=r53_repo,
    )
    rep53 = execution.execute(p53, root=r53_repo)
    p53_rec = next(item for item in rep53["prerequisites"] if item["name"] == "no_emit")
    # Producer exited 0 cleanly (started=True), yet missing DATA output blocked tests & left peer whitespace passed!
    assert p53_rec["execution_started"] is True
    assert p53_rec["exit_code"] == 0
    assert p53_rec["status"] == "passed"
    assert rep53["tests"]["status"] == "not_executed"
    assert rep53["tests"].get("blocked_by")
    assert rep53["status"] == "blocked"
    assert rep53["checks"][0]["name"] == "whitespace"
    assert rep53["checks"][0]["status"] == "passed"

    # --- R6.2: Bundle reader exact pin & disk vs loaded module identity distinction ---
    bundle_dir = tmp_path / "r62-bundle"
    cli_dispatch.compose_ci_plan(repo, cs, event="push", bundle_dir=bundle_dir)
    read_ok = cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)
    assert read_ok["plan"]["kind"] == plan_contract.PLAN_KIND
    # Tampering pinned plan bytes on disk MUST be rejected by exact SHA-256 pin
    plan_file = bundle_dir / cli_dispatch.PLAN_FILENAME
    plan_file.write_text(plan_file.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(cli_dispatch.DispatchError):
        cli_dispatch.read_ci_plan_bundle(bundle_dir, root=repo)

    # --- R8.5 (§148): New static helper module WITHOUT manual [module_tests] mapping ---
    helper_repo = tmp_path / "r85-static-helper"
    helper_repo.mkdir()
    _git(helper_repo, "init", "-q", "-b", "main")
    _git(helper_repo, "config", "user.name", "ECI Test")
    _git(helper_repo, "config", "user.email", "eci@example.invalid")
    _git(helper_repo, "config", "core.autocrlf", "false")
    (helper_repo / "src" / "pkg").mkdir(parents=True)
    (helper_repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (helper_repo / "src" / "pkg" / "helper.py").write_text("H = 1\n", encoding="utf-8")
    (helper_repo / "src" / "pkg" / "a.py").write_text(
        "from pkg.helper import H\nA = H\n", encoding="utf-8"
    )
    (helper_repo / "src" / "pkg" / "b.py").write_text("B = 1\n", encoding="utf-8")
    (helper_repo / "src" / "pkg" / "orphan.py").write_text("O = 1\n", encoding="utf-8")
    (helper_repo / "tests").mkdir()
    (helper_repo / "tests" / "test_a.py").write_text(
        "from pkg.a import A\ndef test_a():\n    assert A >= 1\n", encoding="utf-8"
    )
    (helper_repo / "tests" / "test_b.py").write_text(
        "from pkg.b import B\ndef test_b():\n    assert B == 1\n", encoding="utf-8"
    )
    (helper_repo / "tach.toml").write_text(
        'source_roots = ["src"]\n'
        '[[modules]]\npath = "pkg.helper"\ndepends_on = []\n'
        '[[modules]]\npath = "pkg.a"\ndepends_on = ["pkg.helper"]\n'
        '[[modules]]\npath = "pkg.b"\ndepends_on = []\n',
        encoding="utf-8",
    )
    # Note: pkg.helper is NOT manually registered in [module_tests]!
    (helper_repo / "ci-selection.toml").write_text(
        'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
        'tests_dir = "tests"\nsrc_root = "src"\nstrict_modules = false\nchecks = []\n'
        '[module_tests]\n"pkg.a" = ["tests.test_a"]\n"pkg.b" = ["tests.test_b"]\n',
        encoding="utf-8",
    )
    _git(helper_repo, "add", "-A")
    _git(helper_repo, "commit", "-qm", "base")
    h_base = _git(helper_repo, "rev-parse", "HEAD").strip()

    # Touch ONLY pkg/helper.py -> locked native tach map follows pkg.helper -> pkg.a -> tests.test_a!
    (helper_repo / "src" / "pkg" / "helper.py").write_text("H = 2\n", encoding="utf-8")
    _git(helper_repo, "add", "-A")
    _git(helper_repo, "commit", "-qm", "touch helper")
    h_helper = _git(helper_repo, "rev-parse", "HEAD").strip()
    h_cfg = selection.load_config(helper_repo / "ci-selection.toml")
    cs_helper = selection.changeset(
        helper_repo, base=h_base, head=h_helper, mode="commit"
    )
    sel_helper = selection.select(
        cs_helper, h_cfg, root=helper_repo, use_native_tach=True
    )
    assert sel_helper.impact_graph is not None
    assert sel_helper.impact_graph.status == "native_tach"
    assert sel_helper.escalated is False
    assert sel_helper.tests == ("tests.test_a",)

    # Control: touching unmapped standalone pkg/orphan.py conservatively escalates!
    _git(helper_repo, "checkout", "-qb", "orphan_branch", h_base)
    (helper_repo / "src" / "pkg" / "orphan.py").write_text("O = 2\n", encoding="utf-8")
    _git(helper_repo, "add", "-A")
    _git(helper_repo, "commit", "-qm", "touch orphan")
    h_orphan = _git(helper_repo, "rev-parse", "HEAD").strip()
    cs_orphan = selection.changeset(
        helper_repo, base=h_base, head=h_orphan, mode="commit"
    )
    sel_orphan = selection.select(
        cs_orphan, h_cfg, root=helper_repo, use_native_tach=True
    )
    assert sel_orphan.escalated is True
    assert set(sel_orphan.tests) == {"tests.test_a", "tests.test_b"}


def test_round231_r1_2_r2_2_per_ref_effective_profile_cli_abs_path_and_workflow_traversal(
    tmp_path,
):
    """Review 6404500217 counterexamples CE1, CE2, CE3:

    - CE1: multi-ref repo-local EffectiveProfile binds each non-delete Ref's OWN
      target-tree profile (both A/B and B/A order, ODB and materialized non-ODB),
      rejecting stale checkout projections with effective_profile_input_mismatch,
      while preserving shared event_external profiles.
    - CE2: selection.main --mode multi --stdin --run --effective-profile resolves
      an absolute path inside the original repo checkout identically to a relative
      path (per-Ref materialized target tree, never stale checkout).
    - CE3: workflow_config_digests_from_tree refuses non-canonical traversal paths
      like 'foo/../.github/actionlint.yaml' instead of falling back to checkout
      base bytes as repo_target_tree/verified.
    """
    import hashlib
    import io
    from types import SimpleNamespace

    from engineering_ci import workflow_analysis
    from engineering_ci.planning import scope as planning_scope
    from engineering_ci.planning import verification as planning_verification

    repo = tmp_path / "r231_repo"
    _init_dual_module_ab_repo(
        repo,
        checks=("whitespace", "docs", "actionlint"),
        extra_top_toml='ignored_files = ["ci-effective-profile.json"]\n',
    )
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\non: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo ok\n",
        encoding="utf-8",
        newline="\n",
    )
    base_al_cfg = "self-hosted-runner:\n  labels: [base-only]\n"
    (repo / ".github" / "actionlint.yaml").write_text(
        base_al_cfg, encoding="utf-8", newline="\n"
    )
    prof_path = repo / "ci-effective-profile.json"
    prof_base = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/*",
        targets=["refs/heads/ref_a", "refs/heads/ref_b"],
        profile_revision="rev-base",
        required_obligations=[
            {
                "obligation_ref": "ob.ws",
                "kind": "check",
                "check_names": ["whitespace"],
            }
        ],
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(prof_base, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base with rev-base profile and actionlint.yaml")
    base_head = _git(repo, "rev-parse", "HEAD").strip()

    # Ref A: updates repo-local ci-effective-profile.json to rev-a-new (+ docs & actionlint)
    _git(repo, "checkout", "-qb", "ref_a", base_head)
    prof_a_new = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/*",
        targets=["refs/heads/ref_a", "refs/heads/ref_b"],
        profile_revision="rev-a-new",
        required_obligations=[
            {
                "obligation_ref": "ob.ws",
                "kind": "check",
                "check_names": ["whitespace"],
            },
            {
                "obligation_ref": "ob.docs",
                "kind": "check",
                "check_names": ["docs"],
            },
        ],
        declared_checks=["whitespace", "docs", "actionlint", "pytest"],
    )
    prof_path.write_text(
        json.dumps(prof_a_new, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "ci-effective-profile.json")
    _git(repo, "commit", "-qm", "ref A updates repo-local profile to rev-a-new")
    ref_a_head = _git(repo, "rev-parse", "HEAD").strip()

    # Ref B: code-only change, keeps rev-base profile
    _git(repo, "checkout", "-qb", "ref_b", base_head)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 42  # ref b code only\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "src/pkg/a.py")
    _git(repo, "commit", "-qm", "ref B code only keeps rev-base")
    ref_b_head = _git(repo, "rev-parse", "HEAD").strip()

    # Ref A_missing: deletes ci-effective-profile.json in its target tree
    _git(repo, "checkout", "-qb", "ref_a_missing", base_head)
    prof_path.unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref A deletes repo-local profile")
    ref_a_missing_head = _git(repo, "rev-parse", "HEAD").strip()

    # Target tree for CE3: distinct .github/actionlint.yaml bytes vs checkout base
    _git(repo, "checkout", "-qb", "ref_al_target", base_head)
    target_al_cfg = "self-hosted-runner:\n  labels: [target-only]\n"
    (repo / ".github" / "actionlint.yaml").write_text(
        target_al_cfg, encoding="utf-8", newline="\n"
    )
    _git(repo, "add", ".github/actionlint.yaml")
    _git(repo, "commit", "-qm", "target actionlint.yaml")
    al_target_head = _git(repo, "rev-parse", "HEAD").strip()
    al_target_tree = _git(repo, "rev-parse", f"{al_target_head}^{{tree}}").strip()

    # Keep checkout at base_head (rev-base & base_al_cfg)!
    _git(repo, "checkout", "-q", base_head)
    cfg = selection.load_config(repo / "ci-selection.toml")

    # --- CE1: both A/B and B/A order bind each Ref's own target-tree EffectiveProfile ---
    for order, a_idx, b_idx in (
        (
            [
                ("refs/heads/ref_a", ref_a_head, "refs/heads/ref_a", base_head),
                ("refs/heads/ref_b", ref_b_head, "refs/heads/ref_b", base_head),
            ],
            0,
            1,
        ),
        (
            [
                ("refs/heads/ref_b", ref_b_head, "refs/heads/ref_b", base_head),
                ("refs/heads/ref_a", ref_a_head, "refs/heads/ref_a", base_head),
            ],
            1,
            0,
        ),
    ):
        cs = selection.changeset_multi(repo, order)
        ab_plan = selection.plan(
            selection.select(cs, cfg, root=repo),
            config=cfg,
            config_path=repo / "ci-selection.toml",
            root=repo,
            effective_profile_path="ci-effective-profile.json",
        )
        assert ab_plan["inputs"]["effective_profile"]["policy_scope"] == (
            "repo_target_tree"
        )
        proj_a = ab_plan["expected_checks"]["per_ref"][a_idx]
        proj_b = ab_plan["expected_checks"]["per_ref"][b_idx]
        assert proj_a["profile_revision"] == "rev-a-new"
        assert proj_a["profile_sha256"] == prof_a_new["profile_sha256"]
        assert proj_a["profile_binding"]["status"] == "verified"
        assert "docs" in {c["name"] for c in proj_a["checks"]}
        assert proj_b["profile_revision"] == "rev-base"
        assert proj_b["profile_sha256"] == prof_base["profile_sha256"]
        assert proj_b["profile_binding"]["status"] == "verified"
        assert "docs" not in {c["name"] for c in proj_b["checks"]}
        assert (
            planning_verification.verify_plan_projection(ab_plan, root=repo)["status"]
            == "verified"
        )
        assert (
            planning_verification.verify_per_ref_source_handoff(ab_plan, root=repo)[
                "status"
            ]
            == "verified"
        )

        # Tamper Ref A back to stale checkout rev-base (even stripping profile_binding):
        # BOTH verify_plan_projection and verify_per_ref_source_handoff MUST reject!
        stale_plan = json.loads(json.dumps(ab_plan))
        stale_a = stale_plan["expected_checks"]["per_ref"][a_idx]
        stale_a.pop("profile_binding", None)
        stale_a["profile_revision"] = "rev-base"
        stale_a["profile_sha256"] = prof_base["profile_sha256"]
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="effective_profile_input_mismatch",
        ):
            planning_verification.verify_plan_projection(stale_plan, root=repo)
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="effective_profile_input_mismatch",
        ):
            planning_verification.verify_per_ref_source_handoff(stale_plan, root=repo)

        # Non-ODB materialized_sources path: honest passes, stale rev-base rejected!
        non_odb_root = tmp_path / f"non_odb_{a_idx}"
        non_odb_root.mkdir(exist_ok=True)
        (non_odb_root / "ci-selection.toml").write_bytes(
            (repo / "ci-selection.toml").read_bytes()
        )
        detached_plan = json.loads(json.dumps(ab_plan))
        detached_plan["git"]["root"] = str(non_odb_root)
        detached_stale = json.loads(json.dumps(stale_plan))
        detached_stale["git"]["root"] = str(non_odb_root)
        tree_a = cs.references[a_idx]["tree"]
        tree_b = cs.references[b_idx]["tree"]
        with (
            git_source.materialized_tree(repo, tree_a) as (mat_a, _),
            git_source.materialized_tree(repo, tree_b) as (mat_b, _),
        ):
            mats = {a_idx: mat_a, b_idx: mat_b}
            handoff_ok = planning_verification.verify_per_ref_source_handoff(
                detached_plan, root=non_odb_root, materialized_sources=mats
            )
            assert handoff_ok["status"] == "verified"
            with pytest.raises(
                planning_verification.PlanVerificationError,
                match="effective_profile_input_mismatch",
            ):
                planning_verification.verify_per_ref_source_handoff(
                    detached_stale, root=non_odb_root, materialized_sources=mats
                )

    # CE1 missing-in-target-tree: Ref A deleted ci-effective-profile.json -> unknown, stale rejected
    miss_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/ref_a", ref_a_missing_head, "refs/heads/ref_a", base_head),
            ("refs/heads/ref_b", ref_b_head, "refs/heads/ref_b", base_head),
        ],
    )
    miss_plan = selection.plan(
        selection.select(miss_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path="ci-effective-profile.json",
    )
    assert miss_plan["expected_checks"]["per_ref"][0]["status"] == "unknown"
    assert (
        miss_plan["expected_checks"]["per_ref"][0]["profile_binding"]["status"]
        == "missing"
    )
    assert (
        planning_verification.verify_plan_projection(miss_plan, root=repo)["status"]
        == "verified"
    )
    fake_miss = json.loads(json.dumps(miss_plan))
    fake_miss["expected_checks"]["per_ref"][0].pop("profile_binding", None)
    fake_miss["expected_checks"]["per_ref"][0]["status"] = "partial"
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(fake_miss, root=repo)

    # CE1 control: external event_external profile IS legitimately shared across Refs
    ext_prof_path = tmp_path / "event-external-profile.json"
    ext_prof_path.write_text(
        json.dumps(prof_base, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    ext_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/ref_a", ref_a_head, "refs/heads/ref_a", base_head),
            ("refs/heads/ref_b", ref_b_head, "refs/heads/ref_b", base_head),
        ],
    )
    ext_plan = selection.plan(
        selection.select(ext_cs, cfg, root=repo),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=ext_prof_path,
    )
    assert ext_plan["inputs"]["effective_profile"]["policy_scope"] == "event_external"
    assert "profile_binding" not in ext_plan["expected_checks"]["per_ref"][0]
    assert "profile_binding" not in ext_plan["expected_checks"]["per_ref"][1]

    # --- CE2: selection.main --mode multi --stdin --run --effective-profile (rel vs abs) ---
    stdin_payload = (
        f"refs/heads/ref_a {ref_a_head} refs/heads/ref_a {base_head}\n"
        f"refs/heads/ref_b {ref_b_head} refs/heads/ref_b {base_head}\n"
    )

    def _run_cli_with_profile(prof_arg: str) -> tuple[int, list[dict]]:
        captured: list[dict] = []

        def _capture_exec(ref_plan, *, root, junit_path=None):
            al_status = next(
                s["status"]
                for s in ref_plan["check_scope"]
                if s["name"] == "actionlint"
            )
            captured.append(
                {
                    "profile_revision": ref_plan["inputs"]["effective_profile"][
                        "profile_revision"
                    ],
                    "profile_sha256": ref_plan["inputs"]["effective_profile"][
                        "profile_sha256"
                    ],
                    "actionlint_status": al_status,
                    "expected_names": [
                        c["name"] for c in ref_plan["expected_checks"]["checks"]
                    ],
                }
            )
            if al_status == "selected":
                return {
                    "status": "blocked",
                    "exit_code": 5,
                    "prerequisites": [],
                    "checks": [
                        {
                            "name": "actionlint",
                            "status": "not_executed",
                            "executed": False,
                            "exit_code": None,
                        }
                    ],
                    "tests": {"status": "not_executed", "exit_code": None},
                }
            return {
                "status": "passed",
                "exit_code": 0,
                "prerequisites": [],
                "checks": [
                    {
                        "name": "whitespace",
                        "status": "passed",
                        "executed": True,
                        "exit_code": 0,
                    }
                ],
                "tests": {"status": "passed", "exit_code": 0},
            }

        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin_payload)
        try:
            rc = selection.main(
                [
                    "--root",
                    str(repo),
                    "--config",
                    str(repo / "ci-selection.toml"),
                    "--mode",
                    "multi",
                    "--stdin",
                    "--run",
                    "--allow-empty",
                    "--effective-profile",
                    prof_arg,
                ],
                plan_executor=_capture_exec,
            )
        finally:
            sys.stdin = old_stdin
        return rc, captured

    rc_rel, cap_rel = _run_cli_with_profile("ci-effective-profile.json")
    rc_abs, cap_abs = _run_cli_with_profile(str(repo / "ci-effective-profile.json"))
    assert rc_rel == rc_abs == 5
    assert cap_rel == cap_abs
    assert cap_abs[0]["profile_revision"] == "rev-a-new"
    assert cap_abs[0]["profile_sha256"] == prof_a_new["profile_sha256"]
    assert cap_abs[0]["actionlint_status"] == "selected"
    assert "docs" in cap_abs[0]["expected_names"]
    assert cap_abs[1]["profile_revision"] == "rev-base"
    assert cap_abs[1]["profile_sha256"] == prof_base["profile_sha256"]
    assert cap_abs[1]["actionlint_status"] == "not_applicable"
    assert "docs" not in cap_abs[1]["expected_names"]

    # CE2 control: external profile path stays shared across both Refs
    rc_ext, cap_ext = _run_cli_with_profile(str(ext_prof_path))
    assert rc_ext == 0
    assert [c["profile_revision"] for c in cap_ext] == ["rev-base", "rev-base"]

    # --- CE3: workflow_config_digests_from_tree refuses traversal fallback to checkout ---
    base_sha = hashlib.sha256(base_al_cfg.encode("utf-8")).hexdigest()
    target_sha = hashlib.sha256(target_al_cfg.encode("utf-8")).hexdigest()
    assert base_sha != target_sha

    for good_cfg in (".github/actionlint.yaml", "./.github/actionlint.yaml"):
        d = planning_scope.workflow_config_digests_from_tree(
            repo,
            al_target_tree,
            SimpleNamespace(
                actionlint_config=good_cfg, shellcheck_config="", zizmor_config=""
            ),
        )
        entry = d[good_cfg]
        assert entry["status"] == "verified"
        assert entry["policy_scope"] == "repo_target_tree"
        assert entry["sha256"] == target_sha

    trav = planning_scope.workflow_config_digests_from_tree(
        repo,
        al_target_tree,
        SimpleNamespace(
            actionlint_config="foo/../.github/actionlint.yaml",
            shellcheck_config="",
            zizmor_config="",
        ),
    )
    trav_entry = trav["foo/../.github/actionlint.yaml"]
    assert trav_entry["status"] == "outside_root"
    assert trav_entry["reason"] == "workflow_config_outside_root"
    assert trav_entry.get("policy_scope") != "repo_target_tree"
    assert trav_entry.get("sha256") is None

    ext_al_path = tmp_path / "outside-actionlint.yaml"
    ext_al_path.write_text("self-hosted-runner:\n  labels: [ext]\n", encoding="utf-8")
    ext_al = planning_scope.workflow_config_digests_from_tree(
        repo,
        al_target_tree,
        SimpleNamespace(
            actionlint_config=str(ext_al_path),
            shellcheck_config="",
            zizmor_config="",
        ),
    )
    ext_entry = next(iter(ext_al.values()))
    assert ext_entry["status"] == "outside_root"
    assert ext_entry["reason"] == "workflow_config_outside_root"

    # Single-ref Plan on al_target_head + verify_plan_projection binds target tree
    al_single_cs = selection.changeset(
        repo,
        base=base_head,
        before=base_head,
        after=al_target_head,
        mode="push",
        local_ref="refs/heads/ref_a",
        remote_ref="refs/heads/ref_a",
    )
    al_single_plan = selection.plan(
        selection.select(al_single_cs, cfg, root=repo, use_native_tach=True),
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path="ci-effective-profile.json",
        use_native_tach=True,
    )
    assert (
        al_single_plan["inputs"]["config"]["workflow_config_digests"][
            ".github/actionlint.yaml"
        ]["sha256"]
        == target_sha
    )
    assert (
        planning_verification.verify_plan_projection(al_single_plan, root=repo)[
            "status"
        ]
        == "verified"
    )

    # Native actionlint contract via run_workflow_script_suite: clean + finding + traversal refusal
    seen_argvs: list[list[str]] = []

    def _clean_runner(argv, cwd):
        seen_argvs.append(list(argv))
        if "-version" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{workflow_analysis.ACTIONLINT_VERSION}\n", stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    def _finding_runner(argv, cwd):
        seen_argvs.append(list(argv))
        if "-version" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{workflow_analysis.ACTIONLINT_VERSION}\n", stderr=""
            )
        finding = json.dumps(
            [
                {
                    "message": "unknown runner label",
                    "filepath": ".github/workflows/ci.yml",
                    "line": 4,
                    "column": 14,
                    "kind": "runner-label",
                }
            ]
        )
        return subprocess.CompletedProcess(argv, 1, stdout=finding, stderr="")

    sel_al = {
        "actionlint": {
            "name": "actionlint",
            "status": "selected",
            "inputs": [".github/workflows/ci.yml"],
        }
    }
    res_clean = workflow_analysis.run_workflow_script_suite(
        sel_al,
        root=repo,
        actionlint_config=".github/actionlint.yaml",
        shellcheck_inline=False,
        runner=_clean_runner,
    )["actionlint"]
    assert res_clean["status"] == "passed"
    assert any(
        arg == "-config-file=.github/actionlint.yaml"
        for argv in seen_argvs
        for arg in argv
    )

    res_find = workflow_analysis.run_workflow_script_suite(
        sel_al,
        root=repo,
        actionlint_config=".github/actionlint.yaml",
        shellcheck_inline=False,
        runner=_finding_runner,
    )["actionlint"]
    assert res_find["status"] == "failed"
    assert len(res_find["findings"]) == 1

    trav_calls_before = len(seen_argvs)
    res_trav = workflow_analysis.run_workflow_script_suite(
        sel_al,
        root=repo,
        actionlint_config="foo/../.github/actionlint.yaml",
        shellcheck_inline=False,
        runner=_clean_runner,
    )["actionlint"]
    assert res_trav["status"] == "not_executed"
    assert res_trav["reason"] == "workflow_config_outside_root"
    assert res_trav["execution_started"] is False
    assert len(seen_argvs) == trav_calls_before


def test_round232_p2_repo_effective_profile_checkout_independence(tmp_path, capsys):
    """Review 6406173121 P2 counterexamples:

    1. Commit target tree == HEAD^{tree} missing Profile while worktree has an
       untracked Profile -> select --json MUST fail closed (effective_profile_missing),
       NEVER binding worktree-only bytes as repo_target_tree.
    2. Index tree staged-deleted Profile while worktree still has the file ->
       select --mode index --json MUST fail closed (effective_profile_missing),
       and when Index stages a different revision than worktree, Index binds the
       staged revision.
    3. Multi-ref fixed refs (Ref A = ref-a-policy targeting refs/heads/ref_a,
       Ref B = ref-b-policy targeting refs/heads/ref_b) produce identical verified
       plans regardless of whether checkout is on base_no_prof (file missing),
       ref_a, or ref_b, for both relative and absolute repo-local paths.
    4. Controls: worktree mode reads worktree Profile; external shared Profile
       works across multi-ref and degrades to effective_profile_unavailable when removed.
    """
    import io

    from engineering_ci.planning import verification as planning_verification

    repo = tmp_path / "r232_repo"
    _init_dual_module_ab_repo(
        repo,
        checks=("whitespace", "docs"),
        extra_top_toml='ignored_files = ["ci-effective-profile.json"]\n',
    )
    base_no_prof = _git(repo, "rev-parse", "HEAD").strip()

    # Commit 1 (still NO ci-effective-profile.json in tree)
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 2\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "src/pkg/a.py")
    _git(repo, "commit", "-qm", "commit without profile")
    commit_no_prof = _git(repo, "rev-parse", "HEAD").strip()

    # 1. Commit mode: target tree == HEAD^{tree} lacks Profile, worktree has untracked file -> MUST reject!
    prof_path = repo / "ci-effective-profile.json"
    wt_only_prof = _sample_profile(
        context="commit",
        action="commit",
        target="HEAD",
        profile_revision="worktree-only",
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(wt_only_prof, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(SystemExit) as exc_commit:
        selection.main(
            [
                "--root",
                str(repo),
                "--mode",
                "commit",
                "--base",
                base_no_prof,
                "--head",
                commit_no_prof,
                "--effective-profile",
                "ci-effective-profile.json",
                "--json",
            ]
        )
    assert exc_commit.value.code == 1
    assert "effective_profile_missing" in capsys.readouterr().err

    # Control: worktree mode DOES read working-tree Profile
    wt_prof_valid = _sample_profile(
        context="worktree",
        action="worktree",
        target="HEAD",
        profile_revision="worktree-valid",
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(wt_prof_valid, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rc_wt = selection.main(
        [
            "--root",
            str(repo),
            "--mode",
            "worktree",
            "--effective-profile",
            "ci-effective-profile.json",
            "--json",
        ]
    )
    assert rc_wt == 0
    wt_plan = json.loads(capsys.readouterr().out)
    assert (
        wt_plan["inputs"]["effective_profile"]["profile_revision"] == "worktree-valid"
    )

    # 2. Index mode: staged delete while worktree keeps file -> MUST reject!
    #    And staged revision differing from dirty worktree -> MUST bind staged revision!
    idx_before_prof = _sample_profile(
        context="index",
        action="index",
        target="HEAD",
        profile_revision="before-staged-delete",
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(idx_before_prof, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "ci-effective-profile.json")
    _git(repo, "commit", "-qm", "add index profile")

    # Stage deletion (--cached) in Index while worktree keeps file intact (ignored so
    # index_untracked_inputs does not mask the staged-delete Index tree itself!) ->
    # MUST fail closed with effective_profile_missing for BOTH --base HEAD and default base!
    (repo / ".gitignore").write_text(
        "ci-effective-profile.json\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore untracked profile for staged-delete test")
    _git(repo, "rm", "--cached", "-q", "ci-effective-profile.json")
    assert prof_path.is_file()
    for extra_base in (["--base", "HEAD"], []):
        with pytest.raises(SystemExit) as exc_idx_del:
            selection.main(
                [
                    "--root",
                    str(repo),
                    "--mode",
                    "index",
                    *extra_base,
                    "--effective-profile",
                    "ci-effective-profile.json",
                    "--json",
                ]
            )
        assert exc_idx_del.value.code == 1
        assert "effective_profile_missing" in capsys.readouterr().err

    # Stage rev-staged in Index -> clean Index binds rev-staged & verifies!
    idx_staged_prof = _sample_profile(
        context="index",
        action="index",
        target="HEAD",
        profile_revision="rev-staged",
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(idx_staged_prof, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "-f", "ci-effective-profile.json")
    rc_idx_ok = selection.main(
        [
            "--root",
            str(repo),
            "--mode",
            "index",
            "--base",
            "HEAD",
            "--effective-profile",
            "ci-effective-profile.json",
            "--json",
        ]
    )
    assert rc_idx_ok == 0
    idx_plan = json.loads(capsys.readouterr().out)
    assert idx_plan["inputs"]["effective_profile"]["profile_revision"] == "rev-staged"
    assert (
        planning_verification.verify_plan_projection(idx_plan, root=repo)["status"]
        == "verified"
    )
    # Even if worktree is overwritten with rev-dirty-wt, plan() against the Index ChangeSet
    # MUST still bind rev-staged from index_tree (never rev-dirty-wt from checkout)!
    idx_cs = selection.changeset(repo, base="HEAD", mode="index")
    idx_dirty_prof = _sample_profile(
        context="index",
        action="index",
        target="HEAD",
        profile_revision="rev-dirty-wt",
        declared_checks=["whitespace", "docs", "pytest"],
    )
    prof_path.write_text(
        json.dumps(idx_dirty_prof, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    idx_cfg = selection.load_config(repo / "ci-selection.toml")
    idx_plan_dirty_wt = selection.plan(
        selection.select(idx_cs, idx_cfg, root=repo),
        config=idx_cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path="ci-effective-profile.json",
    )
    assert (
        idx_plan_dirty_wt["inputs"]["effective_profile"]["profile_revision"]
        == "rev-staged"
    )
    assert (
        idx_plan_dirty_wt["inputs"]["effective_profile"]["sha256"]
        == (idx_plan["inputs"]["effective_profile"]["sha256"])
    )
    _git(repo, "reset", "--hard", "-q", base_no_prof)
    assert not prof_path.exists()

    # 3. Multi-ref fixed refs with distinct single-branch target profiles:
    #    switching checkout across base_no_prof (missing file!), ref_a, ref_b ->
    #    ALL succeed and verify identically!
    _git(repo, "checkout", "-qb", "ref_a", base_no_prof)
    prof_a = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_a",
        profile_revision="ref-a-policy",
        required_obligations=[
            {"obligation_ref": "ob.ws", "kind": "check", "check_names": ["whitespace"]}
        ],
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(prof_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 10\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref A adds ref-a-policy")
    ref_a_head = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "-qb", "ref_b", base_no_prof)
    prof_b = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_b",
        profile_revision="ref-b-policy",
        required_obligations=[
            {"obligation_ref": "ob.docs", "kind": "check", "check_names": ["docs"]}
        ],
        declared_checks=["whitespace", "docs", "pytest"],
    )
    prof_path.write_text(
        json.dumps(prof_b, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "pkg" / "b.py").write_text(
        "B = 20\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref B adds ref-b-policy")
    ref_b_head = _git(repo, "rev-parse", "HEAD").strip()

    stdin_text = (
        f"refs/heads/ref_a {ref_a_head} refs/heads/ref_a {base_no_prof}\n"
        f"refs/heads/ref_b {ref_b_head} refs/heads/ref_b {base_no_prof}\n"
    )
    observed_plans: list[dict] = []
    for checkout_rev in (base_no_prof, ref_a_head, ref_b_head):
        _git(repo, "checkout", "-q", checkout_rev)
        if checkout_rev == base_no_prof:
            assert not prof_path.exists()
        for prof_arg in ("ci-effective-profile.json", str(prof_path)):
            old_stdin = sys.stdin
            sys.stdin = io.StringIO(stdin_text)
            try:
                rc_m = selection.main(
                    [
                        "--root",
                        str(repo),
                        "--mode",
                        "multi",
                        "--stdin",
                        "--effective-profile",
                        prof_arg,
                        "--json",
                    ]
                )
            finally:
                sys.stdin = old_stdin
            assert rc_m == 0
            plan_m = json.loads(capsys.readouterr().out)
            per_ref = plan_m["expected_checks"]["per_ref"]
            assert [p["profile_revision"] for p in per_ref] == [
                "ref-a-policy",
                "ref-b-policy",
            ]
            assert [p["profile_binding"]["status"] for p in per_ref] == [
                "verified",
                "verified",
            ]
            ver = planning_verification.verify_plan_projection(plan_m, root=repo)
            assert ver["status"] == "verified"
            assert ver["per_ref_handoff"]["axes"]["projection_replay"] == "verified"
            observed_plans.append(plan_m)

    # All 6 runs (3 checkouts x rel/abs path) MUST produce identical per_ref & inputs.effective_profile!
    for other in observed_plans[1:]:
        assert (
            other["inputs"]["effective_profile"]
            == observed_plans[0]["inputs"]["effective_profile"]
        )
        assert (
            other["expected_checks"]["per_ref"]
            == observed_plans[0]["expected_checks"]["per_ref"]
        )

    # 4. Control: shared external profile works when checkout lacks repo profile,
    #    and degrades to effective_profile_unavailable if removed.
    _git(repo, "checkout", "-q", base_no_prof)
    ext_shared = tmp_path / "shared-external-profile.json"
    ext_data = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/*",
        targets=["refs/heads/ref_a", "refs/heads/ref_b"],
        profile_revision="ext-shared",
        declared_checks=["whitespace", "pytest"],
    )
    ext_shared.write_text(
        json.dumps(ext_data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin_text)
    try:
        rc_ext = selection.main(
            [
                "--root",
                str(repo),
                "--mode",
                "multi",
                "--stdin",
                "--effective-profile",
                str(ext_shared),
                "--json",
            ]
        )
    finally:
        sys.stdin = old_stdin
    assert rc_ext == 0
    ext_plan = json.loads(capsys.readouterr().out)
    assert ext_plan["inputs"]["effective_profile"]["policy_scope"] == "event_external"
    assert (
        planning_verification.verify_plan_projection(ext_plan, root=repo)["status"]
        == "verified"
    )
    ext_shared.unlink()
    ext_unavail = planning_verification.verify_plan_projection(ext_plan, root=repo)
    assert ext_unavail["status"] == "unknown"
    assert ext_unavail["reason"] == "effective_profile_unavailable"
    assert ext_unavail["per_ref_handoff"]["axes"]["git_comparison"] == "verified"
    assert ext_unavail["per_ref_handoff"]["axes"]["projection_replay"] == "unverifiable"


def test_round233_p2_multi_ref_delete_effective_profile_binding(tmp_path, capsys):
    """A5 P2 counterexamples for multi-ref delete-only & mixed update+delete EffectiveProfile:

    1. Delete-only multi-ref with update-only or wrong-Ref disk Profile MUST reject the
       entire Plan (effective_profile_event_mismatch).
    2. Delete-only multi-ref with valid delete disk Profile succeeds & verifies, rejects
       tampering (legacy ref_deleted binding / update-only forgery even with root=None /
       disk modification), and degrades honestly to effective_profile_unavailable when
       the disk file is removed.
    3. Delete-only multi-ref with partial-coverage disk Profile verifies covered Ref 1
       while failing closed on uncovered Ref 2 (status=unknown, effective_profile_event_mismatch).
    4. Mixed update + delete multi-ref: delete Ref NEVER inherits update Ref's Profile;
       fails closed (status=unknown) when disk Profile is update-only or missing, verifies
       when disk Profile covers delete + target Ref, degrades to effective_profile_unavailable
       when verified disk Profile is removed, and rejects forged inheritance on all facades.
    5. Single-ref push delete retains valid disk/event Profile semantics and rejects mismatch.
    """
    import io

    from engineering_ci.planning import verification as planning_verification

    repo = tmp_path / "r233_del_repo"
    _init_dual_module_ab_repo(
        repo,
        checks=("whitespace", "docs"),
        extra_top_toml='ignored_files = ["ci-effective-profile.json"]\n',
    )
    base_head = _git(repo, "rev-parse", "HEAD").strip()
    zero = "0" * 40
    prof_path = repo / "ci-effective-profile.json"

    # Branch ref_a: valid target-tree update-only Profile targeting ONLY refs/heads/ref_a
    _git(repo, "checkout", "-qb", "ref_a", base_head)
    prof_update_a = _sample_profile(
        context="push",
        action="update",
        target="refs/heads/ref_a",
        profile_revision="ref-a-update-only",
        required_obligations=[
            {"obligation_ref": "ob.ws", "kind": "check", "check_names": ["whitespace"]}
        ],
        declared_checks=["whitespace", "pytest"],
    )
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "pkg" / "a.py").write_text(
        "A = 7\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ref A update-only profile")
    ref_a_head = _git(repo, "rev-parse", "HEAD").strip()

    # Two old branches to delete
    _git(repo, "checkout", "-qb", "old1", base_head)
    old1_head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-qb", "old2", base_head)
    old2_head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", base_head)

    def _run_multi_json(stdin_text: str) -> tuple[int, str, str]:
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin_text)
        try:
            try:
                rc = selection.main(
                    [
                        "--root",
                        str(repo),
                        "--mode",
                        "multi",
                        "--stdin",
                        "--effective-profile",
                        "ci-effective-profile.json",
                        "--json",
                    ]
                )
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else 1
        finally:
            sys.stdin = old_stdin
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    del_only_stdin = (
        f"refs/heads/old1 {zero} refs/heads/old1 {old1_head}\n"
        f"refs/heads/old2 {zero} refs/heads/old2 {old2_head}\n"
    )
    mixed_stdin = (
        f"refs/heads/ref_a {ref_a_head} refs/heads/ref_a {base_head}\n"
        f"refs/heads/old1 {zero} refs/heads/old1 {old1_head}\n"
    )

    # 1. Delete-only multi-ref with update-only disk Profile -> MUST reject entire Plan!
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rc, _, err = _run_multi_json(del_only_stdin)
    assert rc == 1
    assert "effective_profile_event_mismatch" in err

    # Delete-only multi-ref with delete Profile targeting WRONG Ref -> MUST reject!
    prof_del_other = _sample_profile(
        context="push",
        action="delete",
        target="refs/heads/other",
        profile_revision="del-other-only",
        required_obligations=[],
        declared_checks=[],
    )
    prof_path.write_text(
        json.dumps(prof_del_other, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rc, _, err = _run_multi_json(del_only_stdin)
    assert rc == 1
    assert "effective_profile_event_mismatch" in err

    # 2. Delete-only multi-ref with valid delete disk Profile covering both old1 & old2
    prof_del_all = _sample_profile(
        context="push",
        action="delete",
        target="refs/heads/*",
        targets=["refs/heads/old1", "refs/heads/old2"],
        profile_revision="del-all-valid",
        required_obligations=[],
        declared_checks=[],
    )
    del_all_bytes = (json.dumps(prof_del_all, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    prof_path.write_bytes(del_all_bytes)
    rc, out, err = _run_multi_json(del_only_stdin)
    assert rc == 0, err
    del_plan = json.loads(out)
    for pr in del_plan["expected_checks"]["per_ref"]:
        assert pr["profile_revision"] == "del-all-valid"
        assert pr["profile_binding"]["status"] == "verified"
        assert pr["profile_binding"]["binding_source"] == "ref_deleted_disk"
    assert (
        planning_verification.verify_plan_projection(del_plan, root=repo)["status"]
        == "verified"
    )
    assert (
        planning_verification.verify_per_ref_source_handoff(del_plan, root=repo)[
            "status"
        ]
        == "verified"
    )

    # Forged delete-only Plan using legacy status="ref_deleted" binding -> REJECTED everywhere!
    forged_legacy = json.loads(json.dumps(del_plan))
    forged_legacy["expected_checks"]["per_ref"][0]["profile_binding"] = {
        "status": "ref_deleted",
        "policy_scope": "repo_target_tree",
        "path": "ci-effective-profile.json",
    }
    with pytest.raises(
        plan_contract.PlanError, match="effective_profile_input_mismatch"
    ):
        plan_contract.validate(forged_legacy)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(forged_legacy, root=repo)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(forged_legacy, root=repo)

    # Forged delete-only Plan embedding update-only Profile -> REJECTED even structure-only (root=None)!
    forged_upd = json.loads(json.dumps(del_plan))
    forged_upd["expected_checks"]["effective_profile"] = prof_update_a
    forged_upd["inputs"]["effective_profile"]["effective_profile_ref"]["sha256"] = (
        prof_update_a["profile_sha256"]
    )
    forged_upd["inputs"]["effective_profile"]["profile_sha256"] = prof_update_a[
        "profile_sha256"
    ]
    forged_upd["inputs"]["effective_profile"]["profile_revision"] = "ref-a-update-only"
    forged_upd["generator"]["effective_profile_sha256"] = prof_update_a[
        "profile_sha256"
    ]
    with pytest.raises(
        plan_contract.PlanError, match="effective_profile_event_mismatch"
    ):
        plan_contract.validate(forged_upd)

    # Disk tampered to update-only -> REJECTED with effective_profile_input_mismatch!
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(del_plan, root=repo)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(del_plan, root=repo)

    # Disk removed -> degrades honestly to effective_profile_unavailable!
    prof_path.unlink()
    del_unavail = planning_verification.verify_plan_projection(del_plan, root=repo)
    del_ho_unavail = planning_verification.verify_per_ref_source_handoff(
        del_plan, root=repo
    )
    assert del_unavail["status"] == "unknown"
    assert del_unavail["reason"] == "effective_profile_unavailable"
    for res in (del_ho_unavail, del_unavail["per_ref_handoff"]):
        assert res["status"] == "unknown"
        assert res["reason"] == "effective_profile_unavailable"
        assert res["axes"]["git_comparison"] == "verified"
        assert res["axes"]["projection_replay"] == "unverifiable"
    prof_path.write_bytes(del_all_bytes)
    assert (
        planning_verification.verify_plan_projection(del_plan, root=repo)["status"]
        == "verified"
    )

    # 3. Delete-only partial coverage (covers old1 only, NOT old2) -> old1 verified, old2 unknown!
    prof_del_old1 = _sample_profile(
        context="push",
        action="delete",
        target="refs/heads/old1",
        profile_revision="del-old1-only",
        required_obligations=[],
        declared_checks=[],
    )
    prof_path.write_text(
        json.dumps(prof_del_old1, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rc, out, err = _run_multi_json(del_only_stdin)
    assert rc == 0, err
    part_del_plan = json.loads(out)
    assert part_del_plan["expected_checks"]["status"] != "complete"
    pr0, pr1 = part_del_plan["expected_checks"]["per_ref"]
    assert pr0["profile_binding"]["status"] == "verified"
    assert pr0["profile_revision"] == "del-old1-only"
    assert pr1["status"] == "unknown"
    assert pr1["profile_binding"]["status"] == "invalid"
    assert pr1["profile_binding"]["reason"] == "effective_profile_event_mismatch"
    assert (
        planning_verification.verify_plan_projection(part_del_plan, root=repo)["status"]
        == "verified"
    )

    # 4a. Mixed update + delete with update-only disk Profile -> delete Ref fails closed (never inherits)!
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rc, out, err = _run_multi_json(mixed_stdin)
    assert rc == 0, err
    mixed_bad_disk = json.loads(out)
    assert mixed_bad_disk["expected_checks"]["status"] != "complete"
    m_upd, m_del = mixed_bad_disk["expected_checks"]["per_ref"]
    assert m_upd["profile_binding"]["status"] == "verified"
    assert m_upd["profile_revision"] == "ref-a-update-only"
    assert m_del["status"] == "unknown"
    assert m_del["profile_binding"]["status"] == "invalid"
    assert m_del["profile_binding"]["binding_source"] == "ref_deleted_disk"
    assert m_del["profile_binding"]["reason"] == "effective_profile_event_mismatch"
    assert "profile_revision" not in m_del
    assert (
        planning_verification.verify_plan_projection(mixed_bad_disk, root=repo)[
            "status"
        ]
        == "verified"
    )
    # Forging mixed Plan so delete Ref inherits update Ref's Profile -> REJECTED!
    forged_mixed = json.loads(json.dumps(mixed_bad_disk))
    forged_mixed["expected_checks"]["per_ref"][1].pop("profile_binding", None)
    forged_mixed["expected_checks"]["per_ref"][1]["status"] = "partial"
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(forged_mixed, root=repo)
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_per_ref_source_handoff(forged_mixed, root=repo)

    # 4b. Mixed update + delete with checkout MISSING disk file -> update Ref verified, delete Ref unknown/missing!
    prof_path.unlink()
    rc, out, err = _run_multi_json(mixed_stdin)
    assert rc == 0, err
    mixed_missing = json.loads(out)
    m_upd_m, m_del_m = mixed_missing["expected_checks"]["per_ref"]
    assert m_upd_m["profile_binding"]["status"] == "verified"
    assert m_del_m["status"] == "unknown"
    assert m_del_m["profile_binding"]["status"] == "missing"
    assert m_del_m["profile_binding"]["binding_source"] == "ref_deleted_disk"
    assert (
        planning_verification.verify_plan_projection(mixed_missing, root=repo)["status"]
        == "verified"
    )

    # 4c. Mixed update + delete with valid delete disk Profile -> BOTH verified; disk removed -> unavailable!
    del_old1_bytes = (
        json.dumps(prof_del_old1, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    prof_path.write_bytes(del_old1_bytes)
    rc, out, err = _run_multi_json(mixed_stdin)
    assert rc == 0, err
    mixed_ok = json.loads(out)
    m_upd_ok, m_del_ok = mixed_ok["expected_checks"]["per_ref"]
    assert m_upd_ok["profile_revision"] == "ref-a-update-only"
    assert m_upd_ok["profile_binding"]["status"] == "verified"
    assert m_del_ok["profile_revision"] == "del-old1-only"
    assert m_del_ok["profile_binding"]["status"] == "verified"
    assert m_del_ok["profile_binding"]["binding_source"] == "ref_deleted_disk"
    assert (
        planning_verification.verify_plan_projection(mixed_ok, root=repo)["status"]
        == "verified"
    )
    assert (
        planning_verification.verify_per_ref_source_handoff(mixed_ok, root=repo)[
            "status"
        ]
        == "verified"
    )
    delete_first_stdin = "".join(reversed(mixed_stdin.splitlines(keepends=True)))
    rc, out, err = _run_multi_json(delete_first_stdin)
    assert rc == 0, err
    mixed_delete_first = json.loads(out)
    assert (
        planning_verification.verify_plan_projection(mixed_delete_first, root=repo)[
            "status"
        ]
        == "verified"
    )
    # Remove disk Profile -> mixed Plan degrades honestly to effective_profile_unavailable!
    prof_path.unlink()
    for mixed_plan in (mixed_ok, mixed_delete_first):
        mixed_unavail = planning_verification.verify_plan_projection(
            mixed_plan, root=repo
        )
        assert mixed_unavail["status"] == "unknown"
        assert mixed_unavail["reason"] == "effective_profile_unavailable"
        assert mixed_unavail["per_ref_handoff"]["axes"]["git_comparison"] == "verified"
        assert (
            mixed_unavail["per_ref_handoff"]["axes"]["projection_replay"]
            == "unverifiable"
        )
    wrong_digest = json.loads(json.dumps(mixed_delete_first))
    wrong_digest["inputs"]["effective_profile"]["sha256"] = "a" * 64
    with pytest.raises(
        planning_verification.PlanVerificationError,
        match="effective_profile_input_mismatch",
    ):
        planning_verification.verify_plan_projection(wrong_digest, root=repo)
    # Tamper disk Profile to update-only -> REJECTED!
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    for mixed_plan in (mixed_ok, mixed_delete_first):
        with pytest.raises(
            planning_verification.PlanVerificationError,
            match="effective_profile_input_mismatch",
        ):
            planning_verification.verify_plan_projection(mixed_plan, root=repo)

    # 5. Single-ref push delete controls: valid delete disk Profile passes; update-only rejects!
    cfg_r = selection.load_config(repo / "ci-selection.toml")
    sd_cs = selection.changeset(
        repo,
        base=old1_head,
        before=old1_head,
        after=zero,
        mode="push",
        local_ref="refs/heads/old1",
        remote_ref="refs/heads/old1",
    )
    prof_path.write_bytes(del_old1_bytes)
    sd_plan = selection.plan(
        selection.select(sd_cs, cfg_r, root=repo),
        config=cfg_r,
        config_path=repo / "ci-selection.toml",
        root=repo,
        effective_profile_path=prof_path,
    )
    assert sd_plan["inputs"]["effective_profile"]["profile_revision"] == "del-old1-only"
    assert (
        planning_verification.verify_plan_projection(sd_plan, root=repo)["status"]
        == "verified"
    )
    prof_path.write_text(
        json.dumps(prof_update_a, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        expected_checks.ExpectedError, match="effective_profile_event_mismatch"
    ):
        selection.plan(
            selection.select(sd_cs, cfg_r, root=repo),
            config=cfg_r,
            config_path=repo / "ci-selection.toml",
            root=repo,
            effective_profile_path=prof_path,
        )
