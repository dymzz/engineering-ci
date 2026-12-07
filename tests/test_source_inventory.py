import os

import pytest

from engineering_ci import selection, source_inventory
from engineering_ci._paths import SourcePathError


def test_inventory_keeps_absent_root_distinct_from_an_empty_checkout(tmp_path):
    empty = source_inventory.observe_members(tmp_path)
    missing = source_inventory.observe_members(tmp_path / "missing", ["file"])

    assert empty.status == "complete"
    assert empty.members == ()
    assert missing.status == "unavailable"
    assert missing.members[0].status == "unreadable"
    assert source_inventory.content_binding(missing)["unverified_paths"] == ["file"]
    with pytest.raises(SourcePathError, match="root_missing"):
        source_inventory.content_id(missing, version=2)


def test_binary_source_identity_frames_the_complete_member_set(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (first / "a").write_bytes(b"first\0b\0second")
    (second / "a").write_bytes(b"first")
    (second / "b").write_bytes(b"second")

    assert selection.directory_content_id(
        first, version=1
    ) == selection.directory_content_id(second, version=1)
    assert selection.directory_content_id(
        first, version=2
    ) != selection.directory_content_id(second, version=2)


def test_scan_failure_preserves_members_already_observed(tmp_path, monkeypatch):
    (tmp_path / "known").write_bytes(b"tracked")
    (tmp_path / "blocked").mkdir()
    real_scandir = os.scandir

    def scandir(path):
        if os.fspath(path) == os.fspath(tmp_path / "blocked"):
            raise PermissionError
        return real_scandir(path)

    monkeypatch.setattr(source_inventory.os, "scandir", scandir)
    observed = source_inventory.observe_members(tmp_path)

    assert observed.status == "partial"
    assert [(member.path, member.kind) for member in observed.members] == [
        ("blocked", "directory"),
        ("known", "file"),
    ]
    assert observed.issues == (("blocked", "directory_unreadable"),)


def test_subset_deletion_requires_a_proved_absence(tmp_path):
    (tmp_path / "known").write_bytes(b"tracked")
    binding = selection.worktree_content_binding(tmp_path, ["known", "removed"])
    paths = ("known", "removed")

    assert source_inventory.project_member_binding(binding, paths) is None
    projected = source_inventory.project_member_binding(
        binding, paths, proved_deleted=("removed",)
    )
    assert projected["paths"] == binding["paths"]
    assert projected["digest"] == binding["digest"]
    binding["unverified_paths"] = ["removed"]
    assert (
        source_inventory.project_member_binding(
            binding, paths, proved_deleted=("removed",)
        )
        is None
    )


def test_subset_rejects_unusable_observation_fields(tmp_path):
    (tmp_path / "known").write_bytes(b"tracked")
    binding = selection.worktree_content_binding(tmp_path, ["known"])
    binding["unverified_paths"] = 1
    assert source_inventory.project_member_binding(binding, ["known"]) is None
    binding["unverified_paths"] = []
    binding["link_bindings"] = {"known": {"components": []}}
    assert source_inventory.project_member_binding(binding, ["known"]) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash in a file name")
def test_source_members_preserve_posix_backslashes(tmp_path):
    (tmp_path / "a\\b").write_bytes(b"literal")
    (tmp_path / "a").mkdir()
    (tmp_path / "a/b").write_bytes(b"nested")
    binding = selection.worktree_content_binding(tmp_path, ["a\\b", "a/b"])
    projection = source_inventory.project_member_binding(binding, ["a\\b", "a/b"])

    assert projection["paths"]["a\\b"] != projection["paths"]["a/b"]


def test_sc02_protected_source_v1_requires_native_git_tree_v2_proof(tmp_path):
    """SC-02/03/04: Ambiguous NUL-framed v1 cannot emit strong proof without native Tree v2."""
    import subprocess

    from engineering_ci import dagger_plan, execution, hooks

    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_a, check=True)
    subprocess.run(
        ["git", "config", "user.email", "eci@example.invalid"], cwd=repo_a, check=True
    )
    subprocess.run(["git", "config", "user.name", "ECI Test"], cwd=repo_a, check=True)
    (repo_a / "a").write_bytes(b"first\0b\0second")
    subprocess.run(["git", "add", "a"], cwd=repo_a, check=True)
    subprocess.run(["git", "commit", "-qm", "tree a"], cwd=repo_a, check=True)
    tree_a = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=repo_a, text=True
    ).strip()

    dir_a = tmp_path / "export_a"
    dir_a.mkdir()
    (dir_a / "a").write_bytes(b"first\0b\0second")

    dir_b = tmp_path / "export_b"
    dir_b.mkdir()
    (dir_b / "a").write_bytes(b"first")
    (dir_b / "b").write_bytes(b"second")

    v1_digest = selection.directory_content_id(dir_a, version=1)
    assert v1_digest == selection.directory_content_id(dir_b, version=1)
    v2_digest_a = selection.directory_content_id(dir_a, version=2)
    assert v2_digest_a != selection.directory_content_id(dir_b, version=2)

    legacy_v1 = {
        "snapshot": "commit",
        "execution_tree": tree_a,
        "tree": tree_a,
        "source_tree_id": v1_digest,
    }
    current_v2 = {
        **legacy_v1,
        "source_tree_id": v2_digest_a,
        "source_tree_id_version": 2,
    }

    # 1. Legacy v1 without ODB is refused even on genuine dir_a, and refused on colliding dir_b.
    assert selection.protected_source_content_matches(dir_a, legacy_v1) is False
    assert selection.protected_source_content_matches(dir_b, legacy_v1) is False
    assert execution._verify_git_execution_binding(
        {"git": legacy_v1}, dir_a, execution_context="host"
    ) == (False, "source_tree_v1_proof_insufficient", tree_a)
    assert execution._verify_git_execution_binding(
        {"git": legacy_v1}, dir_b, execution_context="host"
    ) == (False, "source_tree_v1_proof_insufficient", tree_a)

    # 2. Legacy v1 WITH real Git ODB accepts genuine dir_a (v2 matches native Tree) and refuses colliding dir_b!
    assert (
        selection.protected_source_content_matches(dir_a, legacy_v1, git_root=repo_a)
        is True
    )
    assert (
        selection.protected_source_content_matches(dir_b, legacy_v1, git_root=repo_a)
        is False
    )

    # 3. Workflow tree materialization refuses legacy v1 without ODB even if authority callback approves.
    assert (
        execution._workflow_tree_materialization(
            legacy_v1, dir_b, tree_a, "shellcheck", lambda *_: True
        )
        is None
    )
    assert (
        execution._workflow_tree_materialization(
            current_v2, dir_a, tree_a, "shellcheck", lambda *_: True
        )
        == v2_digest_a
    )
    assert (
        execution._workflow_tree_materialization(
            current_v2, dir_b, tree_a, "shellcheck", lambda *_: True
        )
        is None
    )

    # 4. Hook dagger_plan.execute refuses colliding dir_b against repo_a under legacy v1!
    with pytest.raises(hooks.HookEventError, match="hook_dagger_source_unverified"):
        dagger_plan.execute(
            {"git": legacy_v1},
            source=dir_b,
            checkout=repo_a,
            destination=tmp_path / "out",
            module_ref=".",
            run_ref="run-1",
            attempt_ref="1",
        )

    # 5. Current v2 succeeds on genuine git-free dir_a and refuses colliding dir_b.
    assert selection.protected_source_content_matches(dir_a, current_v2) is True
    assert selection.protected_source_content_matches(dir_b, current_v2) is False
    assert execution._verify_git_execution_binding(
        {"git": current_v2}, dir_a, execution_context="host"
    ) == (True, None, tree_a)
    assert execution._verify_git_execution_binding(
        {"git": current_v2}, dir_b, execution_context="host"
    ) == (False, "source_tree_mismatch", tree_a)


def test_f01_single_read_protected_source_and_no_odb_inventory_refuses_v1(
    tmp_path, monkeypatch
):
    """F01 + F04: Protected Source checks read once on v2 and reject unproven legacy v1 in no-ODB inventory."""
    import hashlib
    import json

    from engineering_ci import execution

    mat_dir = tmp_path / "mat"
    mat_dir.mkdir()
    (mat_dir / "a.txt").write_bytes(b"hello\n")

    v1_digest = selection.directory_content_id(mat_dir, version=1)
    v2_digest = selection.directory_content_id(mat_dir, version=2)
    git_v1 = {
        "snapshot": "commit",
        "execution_tree": "1" * 40,
        "source_tree_id": v1_digest,
        "source_tree_id_version": 1,
    }
    git_v2 = {
        "snapshot": "commit",
        "execution_tree": "1" * 40,
        "source_tree_id": v2_digest,
        "source_tree_id_version": 2,
    }

    calls = []
    real_observe = source_inventory.observe_members

    def counting_observe(*args, **kwargs):
        calls.append(args[0])
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(source_inventory, "observe_members", counting_observe)

    assert execution._verify_protected_source_content(mat_dir, git_v2) == (True, None)
    assert len(calls) == 1

    calls.clear()
    assert (
        execution._inventory_for_snapshot({"git": git_v1}, mat_dir, "dagger_export")
        is None
    )
    assert len(calls) == 1

    calls.clear()
    inv_v2 = execution._inventory_for_snapshot(
        {"git": git_v2}, mat_dir, "dagger_export"
    )
    assert inv_v2 is not None and inv_v2.status == "complete"
    assert len(calls) == 1

    # F04: Shared canonical path-map digest helper matches canonical JSON SHA-256.
    sample = {"b": "2", "a": "1"}
    expected_sha = hashlib.sha256(
        json.dumps(sample, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert source_inventory.canonical_path_map_digest(sample) == expected_sha


def test_f02_logical_backslash_paths_stay_distinct_across_changeset_reconciliation_and_admission(
    tmp_path,
):
    """F02: POSIX literal backslash path `a\\b` is never silently rewritten into `a/b`."""
    import os
    import subprocess

    from engineering_ci import admission, reconciliation

    cs = selection.ref_changeset(
        tmp_path,
        {
            "remote_ref": "refs/heads/main",
            "before": "1" * 40,
            "after": "2" * 40,
            "tree": "3" * 40,
            "paths": ["a\\b", "a/b"],
            "deleted_paths": ["a\\b"],
        },
    )
    assert cs.paths == ("a\\b", "a/b")
    assert cs.deleted_paths == ("a\\b",)

    assert reconciliation._verified_deleted_paths(
        ["a\\b", "a/b"], "resolution_deleted_scope_invalid"
    ) == ["a\\b", "a/b"]

    # Admission keeps disjoint logical scopes `a\b` vs `a/b` distinct (no false overlap conflict).
    base_src = {
        "snapshot": "commit",
        "declared_target_tree": "3" * 40,
        "head_commit": "2" * 40,
        "index_tree": None,
        "binding_status": "content_digest",
        "scope_kind": "check_input_closure",
    }
    prereq_raw = {
        "check": {"check_id": "eci/a", "definition_version": 1, "rule_ref": "r1"},
        "source_ref": {
            **base_src,
            "verified_input_scope": ["a\\b"],
            "content_digest": "a" * 64,
        },
    }
    dep_disjoint = {
        "check": {"check_id": "eci/b", "definition_version": 1, "rule_ref": "r2"},
        "source_ref": {
            **base_src,
            "verified_input_scope": ["a/b"],
            "content_digest": "b" * 64,
        },
    }
    dep_same = {
        "check": {"check_id": "eci/b", "definition_version": 1, "rule_ref": "r2"},
        "source_ref": {
            **base_src,
            "verified_input_scope": ["a\\b"],
            "content_digest": "b" * 64,
        },
    }
    assert admission._prerequisite_source_mismatch(prereq_raw, dep_disjoint) is False
    assert admission._prerequisite_source_mismatch(prereq_raw, dep_same) is True

    if os.name != "nt":
        repo = tmp_path / "posix_backslash_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "user.email", "t@example.invalid"], cwd=repo, check=True
        )
        (repo / "a").mkdir()
        (repo / "a" / "b").write_bytes(b"nested\n")
        (repo / "a\\b").write_bytes(b"literal-backslash\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "--quiet", "-m", "both"], cwd=repo, check=True)
        base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
        (repo / "a\\b").unlink()
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "--quiet", "-m", "delete literal"], cwd=repo, check=True
        )
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
        observed = selection.changeset(repo, base=base, head=head, mode="commit")
        assert observed.deleted_paths == ("a\\b",)
        assert (repo / "a" / "b").is_file()


def test_f02_r1_logical_member_identity_across_projection_classification_and_selection(
    tmp_path,
):
    """F02-R1: Logical Git identity is preserved across projection, _module_for, and workflow classification."""
    from pathlib import Path

    from engineering_ci import (
        admission,
        execution,
        workflow_analysis,
    )

    sha_slash = "1" * 64
    sha_backslash = "2" * 64

    # 1. Single-member Windows subset projection cannot substitute `a/b` digest for `a\b`.
    slash_only_binding = {
        "algorithm": "sha256-paths",
        "digest": source_inventory.canonical_path_map_digest({"a/b": sha_slash}),
        "paths": {"a/b": sha_slash},
    }
    assert source_inventory.project_member_binding(slash_only_binding, ["a\\b"]) is None
    assert execution._subset_digest_from_binding(slash_only_binding, ["a\\b"]) is None

    # Legitimate host PurePath locator still projects `a/b`.
    host_proj = source_inventory.project_member_binding(
        slash_only_binding, [Path("a") / "b"]
    )
    assert host_proj is not None and host_proj["paths"] == {"a/b": sha_slash}

    # Admission refuses `verified_input_scope=["a\b"]` backed only by `{"a/b": sha_slash}`.
    forged_result = {
        "source_ref": {
            "verified_input_scope": ["a\\b"],
            "content_digest": slash_only_binding["digest"],
        },
        "evidence": {"source_content_binding": slash_only_binding},
    }
    assert admission._verified_path_digests(forged_result) == ("invalid", None)

    # Distinct logical members `a/b` and `a\b` project independently even on Windows.
    both_binding = {
        "algorithm": "sha256-paths",
        "digest": source_inventory.canonical_path_map_digest(
            {"a/b": sha_slash, "a\\b": sha_backslash}
        ),
        "paths": {"a/b": sha_slash, "a\\b": sha_backslash},
    }
    bs_proj = source_inventory.project_member_binding(both_binding, ["a\\b"])
    assert bs_proj is not None and bs_proj["paths"] == {"a\\b": sha_backslash}
    both_proj = source_inventory.project_member_binding(both_binding, ["a\\b", "a/b"])
    assert both_proj is not None and both_proj["paths"] == {
        "a/b": sha_slash,
        "a\\b": sha_backslash,
    }

    # Proved deletion of baseline `a\b` while `a/b` survives keeps both identities distinct.
    del_proj = source_inventory.project_member_binding(
        slash_only_binding, ["a\\b", "a/b"], proved_deleted=("a\\b",)
    )
    assert del_proj is not None and del_proj["paths"] == {
        "a/b": sha_slash,
        "a\\b": None,
    }

    # On Windows, observing literal `a\b` against a tree containing `a/b` fails closed.
    if os.name == "nt":
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "b").write_bytes(b"nested\n")
        obs = source_inventory.observe_members(tmp_path, ["a\\b"])
        assert obs.status == "partial"
        assert obs.members[0].path == "a\\b"
        assert obs.members[0].status == "unmaterialized"
        assert obs.members[0].reason == "git_path_not_representable"

    # 2. _module_for and selection.select() do not rewrite literal backslashes into modules.
    modules = ("engineering_ci", "engineering_ci.selection")
    assert (
        selection._module_for("src/engineering_ci\\selection.py", modules, "src")
        is None
    )
    assert (
        selection._module_for("src/engineering_ci/sub\\mod.py", modules, "src") is None
    )
    assert (
        selection._module_for("src/engineering_ci/selection.py", modules, "src")
        == "engineering_ci.selection"
    )
    assert (
        selection._module_for("src/engineering_ci/selection.py", modules, "src\\")
        == "engineering_ci.selection"
    )

    repo = tmp_path / "sel_repo"
    repo.mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_selection.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    (repo / "tach.toml").write_text(
        '[[modules]]\npath = "engineering_ci.selection"\ndepends_on = []\n',
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        'framework = "pytest"\n'
        'checks = ["actionlint", "shellcheck", "zizmor"]\n'
        "[module_tests]\n"
        '"engineering_ci.selection" = ["tests/test_selection.py"]\n'
        "[check_scope]\n"
        'workflow_prefixes = [".github/workflows/"]\n'
        'shell_prefixes = ["scripts/"]\n',
        encoding="utf-8",
    )
    cfg = selection.load_config(repo / "ci-selection.toml")
    cs_mod = selection.ChangeSet(
        root=repo,
        base_ref="base",
        head_ref="head",
        base_commit="1" * 40,
        head_commit="2" * 40,
        tree="3" * 40,
        paths=("src/engineering_ci\\selection.py",),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
        deleted_paths=(),
        deleted_paths_resolved=True,
    )
    sel_mod = selection.select(cs_mod, cfg, root=repo)
    assert sel_mod.escalated is True
    assert "src/engineering_ci\\selection.py" in sel_mod.escalation_reason

    # Deleted baseline `a\b` retains its exact literal identity in selection.
    cs_del = selection.ChangeSet(
        root=repo,
        base_ref="base",
        head_ref="head",
        base_commit="1" * 40,
        head_commit="2" * 40,
        tree="3" * 40,
        paths=("a\\b",),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
        deleted_paths=("a\\b",),
        deleted_paths_resolved=True,
    )
    sel_del = selection.select(cs_del, cfg, root=repo)
    assert sel_del.escalated is True
    assert "a\\b" in sel_del.escalation_reason
    assert "a/b" not in sel_del.escalation_reason

    # 3. Workflow/shell classifiers & workflow_script_check_scopes preserve logical paths.
    assert workflow_analysis.is_workflow_file(".github/workflows\\ci.yml") is False
    assert workflow_analysis.is_workflow_file(".github/workflows/ci.yml") is True
    assert (
        workflow_analysis.is_workflow_file(
            ".github/workflows/ci.yml", (".github\\workflows\\",)
        )
        is True
    )
    assert workflow_analysis.is_workflow_config(".github\\actionlint.yaml") is False
    assert workflow_analysis.is_workflow_config(".github/actionlint.yaml") is True
    assert workflow_analysis.is_zizmor_config(".github\\zizmor.yml") is False
    assert workflow_analysis.is_shellcheck_config("cfg\\sc.rc", "cfg/sc.rc") is False
    assert workflow_analysis.is_shellcheck_config("cfg/sc.rc", "cfg\\sc.rc") is True
    assert (
        workflow_analysis.is_shell_file("scripts\\eci-env.sh", ("scripts/",)) is False
    )
    assert workflow_analysis.is_shell_file("scripts/eci-env.sh", ("scripts/",)) is True

    cs_wf = selection.ChangeSet(
        root=repo,
        base_ref="base",
        head_ref="head",
        base_commit="1" * 40,
        head_commit="2" * 40,
        tree="3" * 40,
        paths=(
            ".github/workflows\\ci.yml",
            "scripts\\eci-env.sh",
            ".github\\actionlint.yaml",
            ".github\\zizmor.yml",
        ),
        worktree_dirty=False,
        complete=True,
        snapshot="commit",
        deleted_paths=(),
        deleted_paths_resolved=True,
    )
    wf_scopes = {
        row["name"]: row
        for row in selection.workflow_script_check_scopes(cs_wf, cfg, repo)
    }
    assert wf_scopes["actionlint"]["status"] == "not_applicable"
    assert wf_scopes["shellcheck"]["status"] == "not_applicable"
    assert wf_scopes["zizmor"]["status"] == "not_applicable"


def test_r1_same_tree_observation_converges_selection_and_per_ref_snapshot_and_fails_closed(
    tmp_path, monkeypatch
):
    """R1: One Git tree observation serves Selection, pytest target discovery, and per-ref snapshot."""
    import subprocess

    from engineering_ci import git_source

    repo = tmp_path / "r1_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "eci@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "ECI Test"], cwd=repo, check=True)

    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "sub.v1").mkdir(parents=True)
    (repo / "tests" / "test_pkg.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )
    (repo / "tests" / "sub.v1" / "test_dotted.py").write_text(
        "def test_dot(): pass\n", encoding="utf-8"
    )
    (repo / "tests" / "test_clash.py").write_text(
        "def test_clash(): pass\n", encoding="utf-8"
    )
    # Path colliding with dotted label `tests.test_clash` forces path-form pytest target.
    (repo / "tests.test_clash").write_text("shadow\n", encoding="utf-8")
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "pkg"\ndepends_on = []\n',
        encoding="utf-8",
    )
    (repo / "ci-selection.toml").write_text(
        "schema_version = 1\n"
        'tach = "tach.toml"\n'
        'tests_dir = "tests"\n'
        'src_root = "src"\n'
        'framework = "pytest"\n'
        'checks = ["tach"]\n'
        "[module_tests]\n"
        '"pkg" = ["tests/test_pkg.py"]\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base_commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()

    (repo / "src" / "pkg" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "update"], cwd=repo, check=True)
    head_commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    head_tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True
    ).strip()

    # Add an untracked worktree-only test file to prove ODB tree observation never falls back to live worktree.
    (repo / "tests" / "test_live_only.py").write_text(
        "def test_live(): pass\n", encoding="utf-8"
    )

    cfg = selection.load_config(repo / "ci-selection.toml")
    cs = selection.changeset(repo, base=base_commit, head=head_commit, mode="commit")

    observed_calls: list[tuple[str | None, bool]] = []
    real_observe = git_source.observe_git_members

    def counting_observe(locator, paths=(), *, include_trees=False):
        observed_calls.append((locator.tree, include_trees))
        return real_observe(locator, paths=paths, include_trees=include_trees)

    monkeypatch.setattr(git_source, "observe_git_members", counting_observe)

    # 1. Single-tree select -> plan observes the immutable tree ONCE across BOTH select and plan
    # (including pytest target discovery and git.source_tree_id).
    full_sel = selection.select(cs, cfg, root=repo, full=True)
    assert full_sel.tests == (
        "tests.test_pkg",
        "tests/sub.v1/test_dotted.py",
        "tests/test_clash.py",
    )
    assert "tests.test_live_only" not in full_sel.tests
    built_plan = selection.plan(
        full_sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert observed_calls == [(head_tree, True)]
    expected_head_id = selection.tree_content_id(repo, head_tree, version=2)
    assert built_plan["git"]["source_tree_id"] == expected_head_id

    # 2. Multi-ref select -> plan shares one GitMembers observation per distinct tree across
    # selection, per_ref_selections_and_scopes, and _ref_source_snapshot.
    (repo / "src" / "pkg" / "mod.py").write_text("VALUE = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/pkg/mod.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "alt"], cwd=repo, check=True)
    alt_commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    alt_tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True
    ).strip()
    assert alt_tree != head_tree

    observed_calls.clear()
    multi_cs = selection.changeset_multi(
        repo,
        [
            ("refs/heads/main", head_commit, "refs/heads/main", base_commit),
            ("refs/heads/release", head_commit, "refs/heads/release", base_commit),
            ("refs/heads/alt", alt_commit, "refs/heads/alt", base_commit),
        ],
    )
    multi_sel = selection.select(multi_cs, cfg, root=repo, full=True)
    multi_plan = selection.plan(
        multi_sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert observed_calls == [(head_tree, True), (alt_tree, True)]
    per_ref_entries = multi_plan["selection"]["per_ref"]
    assert len(per_ref_entries) == 3
    snap = per_ref_entries[0]["source_snapshot_ref"]
    assert snap["source_origin"] == "git_target_tree"
    assert snap["tests_modules"] == list(full_sel.tests)
    assert per_ref_entries[0]["tests"] == list(full_sel.tests)
    assert snap["source_tree_id"] == expected_head_id
    assert (
        per_ref_entries[1]["source_snapshot_ref"]["source_tree_id"] == expected_head_id
    )
    assert per_ref_entries[2]["source_snapshot_ref"]["source_tree_id"] == (
        selection.tree_content_id(repo, alt_tree, version=2)
    )

    # 2b. verify_per_ref_source_snapshot enforces strict wire version (rejects bool/float 1.0).
    plan_ref0 = multi_plan["git"]["references"][0]
    assert (
        selection.verify_per_ref_source_snapshot(
            per_ref_entries[0], plan_ref=plan_ref0, inputs=multi_plan["inputs"]
        )
        is None
    )
    for bad_version in (True, 1.0, "1", 2):
        tampered_snap = {**snap, "schema_version": bad_version}
        tampered_snap["snapshot_digest"] = (
            f"sha256:{selection._json_sha256({k: v for k, v in tampered_snap.items() if k != 'snapshot_digest'})}"
        )
        with pytest.raises(
            selection.SelectionError, match="expected_per_ref_source_unverifiable"
        ):
            selection.verify_per_ref_source_snapshot(
                {**per_ref_entries[0], "source_snapshot_ref": tampered_snap},
                plan_ref=plan_ref0,
                inputs=multi_plan["inputs"],
            )

    ref_record = {
        "source_ref": "refs/heads/main",
        "remote_ref": "refs/heads/main",
        "local_ref": "refs/heads/main",
        "before": base_commit,
        "after": head_commit,
        "tree": head_tree,
        "ref_action": "update",
        "paths": ["src/pkg/mod.py"],
        "deleted_paths": [],
        "complete": True,
    }

    # 3. Failed/partial tree observation fails closed and NEVER falls back to live worktree discovery.
    for failure_status, reason in (
        ("partial", "git_member_object_format_mismatch"),
        ("unavailable", "git_ls-tree_128"),
    ):
        monkeypatch.setattr(
            git_source,
            "observe_git_members",
            lambda locator, paths=(), *, include_trees=False, _s=failure_status, _r=reason: (
                git_source.GitMembers(locator, (), _s, _r)
            ),
        )
        with pytest.raises(
            selection.SelectionError, match="pytest_target_tree_unavailable"
        ):
            selection.select(cs, cfg, root=repo, full=True)

        blocked_entries, blocked_scopes = selection.per_ref_selections_and_scopes(
            [ref_record],
            cfg,
            repo,
            full=True,
            content_version=2,
        )
        assert blocked_entries[0]["status"] == "blocked"
        assert blocked_entries[0]["tests"] == []
        assert blocked_entries[0]["config_source_binding"]["status"] == "unverifiable"
        assert (
            blocked_entries[0]["source_snapshot_ref"]["source_origin"] == "unverifiable"
        )
        assert blocked_entries[0]["source_snapshot_ref"]["tests_modules"] == []
        assert all(item["status"] == "blocked" for item in blocked_scopes[0])
