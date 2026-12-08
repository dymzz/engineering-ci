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
import graphlib
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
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


def test_k01_zero_top_level_or_lazy_cycle_imports():
    """Verify AST-level K01 physical cut across all lower planning/contract files."""
    checked_files = [
        SRC / "hygiene.py",
        SRC / "expected_checks.py",
        SRC / "plan_contract.py",
        SRC / "configuration" / "selection.py",
        SRC / "dependency" / "contract.py",
        SRC / "planning" / "__init__.py",
        SRC / "planning" / "view.py",
        SRC / "planning" / "scope.py",
        SRC / "planning" / "projection.py",
        SRC / "planning" / "verification.py",
    ]
    forbidden: list[tuple[str, int, str]] = []
    for path in checked_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if (
                        alias.name == "engineering_ci.selection"
                        or alias.name.endswith(".selection")
                    ) and "configuration.selection" not in alias.name:
                        forbidden.append((path.name, node.lineno, alias.name))
                    if (
                        path.name == "plan_contract.py"
                        and "expected_checks" in alias.name
                    ):
                        forbidden.append((path.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for alias in node.names:
                    if alias.name == "selection" and "configuration" not in mod:
                        forbidden.append(
                            (path.name, node.lineno, f"from {mod} import {alias.name}")
                        )
                    if mod.endswith("selection") and "configuration" not in mod:
                        forbidden.append(
                            (path.name, node.lineno, f"from {mod} import {alias.name}")
                        )
                    if path.name == "plan_contract.py" and (
                        alias.name == "expected_checks" or "expected_checks" in mod
                    ):
                        forbidden.append(
                            (path.name, node.lineno, f"from {mod} import {alias.name}")
                        )
    assert forbidden == [], f"K01 forbidden cycle imports found: {forbidden}"

    # Verify the K01 subgraph declared in tach.toml is strictly acyclic.
    tach_data = tomllib.loads((ROOT / "tach.toml").read_text(encoding="utf-8"))
    k01_nodes = {
        "engineering_ci.hygiene",
        "engineering_ci.expected_checks",
        "engineering_ci.plan_contract",
        "engineering_ci.selection",
        "engineering_ci.configuration.selection",
        "engineering_ci.dependency.contract",
        "engineering_ci.planning.view",
        "engineering_ci.planning.scope",
        "engineering_ci.planning.projection",
        "engineering_ci.planning.verification",
    }
    deps = {
        mod["path"]: [d for d in mod.get("depends_on", []) if d in k01_nodes]
        for mod in tach_data["modules"]
        if mod["path"] in k01_nodes
    }
    assert set(deps) == k01_nodes
    # Raises CycleError if any cycle remains.
    ordered = list(graphlib.TopologicalSorter(deps).static_order())
    assert len(ordered) == len(k01_nodes)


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
# M4-V03: Hypothesis Property Matrix over PlanView Scope Presence Rules
# ---------------------------------------------------------------------------

_SCOPE_ENTRY = st.fixed_dictionaries(
    {
        "name": st.sampled_from(["docs", "whitespace", "tach", "pytest"]),
        "status": st.sampled_from(["selected", "not_applicable", "unknown"]),
    }
)
_SCOPE_LIST = st.lists(_SCOPE_ENTRY, max_size=3)
_CHECK_NAMES = st.lists(
    st.sampled_from(["docs", "whitespace", "tach"]), max_size=3, unique=True
)


@settings(max_examples=80, deadline=None)
@given(
    has_top=st.booleans(),
    top_scope=_SCOPE_LIST,
    has_nested=st.booleans(),
    nested_scope=_SCOPE_LIST,
    legacy_checks=_CHECK_NAMES,
)
def test_m4_v03_plan_view_scope_presence_property_matrix(
    has_top, top_scope, has_nested, nested_scope, legacy_checks
):
    sel: dict = {"tests": [], "framework": "pytest", "prerequisites": []}
    if legacy_checks:
        sel["checks"] = list(legacy_checks)
    if has_nested:
        sel["check_scope"] = list(nested_scope)
    plan: dict = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "git": {"snapshot": "worktree", "changed_paths": []},
        "selection": sel,
    }
    if has_top:
        plan["check_scope"] = list(top_scope)

    if has_top and has_nested and top_scope != nested_scope:
        with pytest.raises(planning_view.PlanViewError) as exc_info:
            planning_view.read_plan_view(plan)
        assert exc_info.value.code == "check_scope_conflict"
        return

    view = planning_view.read_plan_view(plan)
    if has_top:
        assert view.scope_source == "top_level"
        assert view.has_explicit_scope is True
        expected_eligible = [
            item for item in top_scope if item["status"] in {"selected", "unknown"}
        ]
        assert list(view.eligible_checks) == expected_eligible
    elif has_nested:
        assert view.scope_source == "nested_selection"
        assert view.has_explicit_scope is True
        expected_eligible = [
            item for item in nested_scope if item["status"] in {"selected", "unknown"}
        ]
        assert list(view.eligible_checks) == expected_eligible
    elif legacy_checks:
        assert view.scope_source == "legacy_checks"
        assert view.has_explicit_scope is False
        assert all(item["status"] == "unknown" for item in view.eligible_checks)
        assert [item["name"] for item in view.eligible_checks] == legacy_checks
    else:
        assert view.scope_source == "empty"
        assert view.eligible_checks == ()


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


def test_m4_v04_odb_handoff_without_selection_config_never_claims_verified(tmp_path):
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
    # Strip normalized config so sel_cfg cannot be reconstructed while ODB is readable.
    stripped = json.loads(json.dumps(plan_payload))
    stripped["inputs"]["config"].pop("normalized", None)
    handoff = planning_verification.verify_per_ref_source_handoff(stripped, root=repo)
    assert handoff["status"] == "unknown"
    assert handoff["reason"] == "selection_config_unverifiable"
    assert handoff["axes"]["config_binding"] == "unverifiable"
    assert handoff["axes"]["projection_replay"] == "unverifiable"

    # Full plan verifies cleanly with explicit axes and complete inventory_status.
    full_handoff = planning_verification.verify_per_ref_source_handoff(
        plan_payload, root=repo
    )
    assert full_handoff["status"] == "verified"
    assert full_handoff["axes"]["projection_replay"] == "verified"
    snap = plan_payload["selection"]["per_ref"][0]["source_snapshot_ref"]
    assert snap["inventory_status"] == "complete"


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
        assert argv[1:] == ["map", "--direction", "dependents", "-o", "-"]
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
    assert plan_payload["generator"]["tach_sha256"] == sel.impact_graph.tach_sha256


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
    assert "plan_artifact_id: ${{ steps.plan_bundle.outputs.artifact-id }}" in workflow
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
