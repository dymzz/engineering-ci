"""Generic repository hygiene checks with explicit native outcomes."""

import dataclasses
import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from _git_repo import FakeRunner, init_selection_app
from _git_repo import git_stdout as run

from engineering_ci import hygiene, selection

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/selection-app"


@pytest.fixture
def repo(tmp_path):
    return init_selection_app(
        tmp_path,
        FIXTURE,
        email="hygiene@example.invalid",
        name="Hygiene Test",
    )


def config(repo, checks=()):
    value = hygiene.load_config(repo / "ci-hygiene.toml")
    if checks:
        value = dataclasses.replace(value, checks=checks)
    return value


def changes(repo, base):
    return selection.changeset(repo, base=base, head="HEAD")


def report(repo, base, *, checks=(), runner=None):
    return hygiene.run(
        changes(repo, base),
        config(repo, checks),
        root=repo,
        runner=runner or FakeRunner(),
    )


def by_name(report_value):
    return {item["name"]: item for item in report_value["checks"]}


def test_whitespace_failure_is_reported_from_git(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2   \n", encoding="utf-8")
    result = report(path, base, checks=("whitespace",))
    assert result["status"] == "failed"
    assert by_name(result)["whitespace"]["reason"] == "whitespace_errors"


def test_whitespace_git_failure_preserves_native_diagnostic(repo):
    path, _ = repo
    tree = run(path, "write-tree").strip()

    result = hygiene.check_git_whitespace(path, base="missing-base-tree", tree=tree)

    assert result["status"] == "failed"
    assert result["reason"] == "git_diff_failed"
    assert result["exit_code"] == 128
    assert "missing-base-tree" in result["stderr"]


def test_clean_whitespace_passes(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = report(path, base, checks=("whitespace",))
    assert result["status"] == "passed"
    assert by_name(result)["whitespace"]["exit_code"] == 0


@pytest.mark.parametrize(
    ("scope", "exit_code", "missing", "status", "reason"),
    [
        pytest.param("code", 0, (), "not_applicable", "no_documents", id="no-docs"),
        pytest.param("docs", 0, (), "passed", None, id="native-pass"),
        pytest.param(
            "docs", 0, ("lychee",), "failed", "tool_unavailable", id="missing"
        ),
        pytest.param("docs", 2, (), "failed", "lychee_findings", id="broken-links"),
    ],
)
def test_docs_native_scope_matrix(repo, scope, exit_code, missing, status, reason):
    path, base = repo
    if scope == "code":
        (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    else:
        (path / "docs/guide.md").write_text("# changed\n", encoding="utf-8")
    fake = FakeRunner(
        code=exit_code, missing=missing, stderr="native successful-tool diagnostic"
    )
    result = report(path, base, checks=("docs",), runner=fake)
    entry = by_name(result)["docs"]
    assert result["status"] == entry["status"] == status
    tools = [call for call in fake.calls if call[0][0] != "git"]
    if scope == "code":
        assert tools == []
        return
    assert entry["reason"] == reason
    assert entry["exit_code"] == (127 if missing else exit_code)
    if status == "passed":
        assert entry["stderr"] == "native successful-tool diagnostic"
    assert len(tools) == 1
    argv, data = tools[0]
    assert Path(argv[0]).stem == "lychee"
    # Lychee takes explicit inputs; stdin is not an accepted invocation.
    assert data is None
    assert "docs/guide.md" in argv


def _require_pinned_lychee():
    """Skip when the pinned binary is absent. A different version is not a pass."""
    if shutil.which("lychee") is None:
        pytest.skip("lychee is not installed in this process")
    version = subprocess.run(
        ["lychee", "--version"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    reported = f"{version.stdout}{version.stderr}"
    if "0.24.2" not in reported:
        pytest.fail(f"expected lychee 0.24.2, got {reported.strip()}")


def _deleted_link_target(repo, relative, content, link):
    _require_pinned_lychee()
    path, base = repo
    target = path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    guide = path / "docs" / "guide.md"
    guide.write_bytes(guide.read_bytes() + b"\n" + link + b"\n")
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "link the topic")
    linked = run(path, "rev-parse", "HEAD").strip()
    present = hygiene.run(
        selection.changeset(path, base=base, head=linked, mode="commit"),
        config(path, checks=("docs",)),
        root=path,
        runner=hygiene._run,
    )
    assert by_name(present)["docs"]["status"] == "passed"
    assert by_name(present)["docs"]["exit_code"] == 0
    target.unlink()
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "remove the topic")
    removed = hygiene.run(
        selection.changeset(path, base=linked, head="HEAD", mode="commit"),
        config(path, checks=("docs",)),
        root=path,
        runner=hygiene._run,
    )
    citing_before = run(path, "rev-parse", f"{linked}:docs/guide.md").strip()
    citing_after = run(path, "rev-parse", "HEAD:docs/guide.md").strip()
    assert citing_before == citing_after
    assert removed["git"]["changed_paths"] == [relative.replace("\\", "/")]
    return by_name(removed)["docs"]


def test_deleted_link_target_is_rejected_by_native_lychee(repo):
    """An unchanged citing document fails when its document target is deleted.

    The fake exit above only classifies a supplied code. This runs the host
    docs entry and Lychee 0.24.2 on the deletion commit.
    """
    docs = _deleted_link_target(
        repo,
        "docs/assets/topic.md",
        b"# topic\n",
        b"[topic](assets/topic.md)",
    )
    assert docs["status"] == "failed"
    assert docs["reason"] == "lychee_findings"
    assert docs["exit_code"] not in (0, None)
    assert "assets/topic.md" in docs["stdout"] or "assets/topic.md" in docs["stderr"]


def test_deleted_nondocument_link_target_is_rejected_by_native_lychee(repo):
    """Deleting a non-document resource still rechecks the unchanged citation."""
    docs = _deleted_link_target(
        repo,
        "docs/assets/topic.png",
        b"png\n",
        b"[asset](assets/topic.png)",
    )
    assert docs["status"] == "failed"
    assert docs["reason"] == "lychee_findings"
    assert docs["exit_code"] not in (0, None)
    assert "assets/topic.png" in docs["stdout"] or "assets/topic.png" in docs["stderr"]


@pytest.mark.parametrize(
    ("runner_code", "stdout", "expected_status", "expected"),
    [
        pytest.param(
            3,
            "dead.py:1: unused variable 'x'",
            "passed",
            {
                "status": "advisory",
                "exit_code": 3,
                "reason": "vulture_findings",
                "stdout": "dead.py:1: unused variable 'x'",
            },
            id="advisory-with-output",
        ),
        pytest.param(
            1,
            "",
            "failed",
            {"reason": "vulture_failed", "stdout": ""},
            id="execution-error",
        ),
    ],
)
def test_vulture_outcome_follows_native_exit(
    repo, runner_code, stdout, expected_status, expected
):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = report(
        path,
        base,
        checks=("vulture",),
        runner=FakeRunner(code=runner_code, stdout=stdout),
    )
    assert result["status"] == expected_status
    entry = by_name(result)["vulture"]
    for key, value in expected.items():
        assert entry[key] == value


def test_tach_requires_its_config(repo):
    path, base = repo
    (path / "tach.toml").unlink()
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = report(path, base, checks=("tach",))
    assert result["status"] == "failed"
    assert by_name(result)["tach"]["reason"] == "tach_config_missing"


def test_tach_failure_propagates(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = report(path, base, checks=("tach",), runner=FakeRunner(code=1))
    assert result["status"] == "failed"
    assert by_name(result)["tach"]["reason"] == "tach_check_failed"


@pytest.mark.parametrize(
    ("declared", "keep_default", "reason"),
    [
        ("tach.toml", True, None),
        ("pyproject.toml", False, None),
        ("pyproject.toml", True, "tach_native_config_path_mismatch"),
        (".tach.toml", True, "tach_native_config_path_unsupported"),
    ],
)
def test_tach_checks_use_the_discoverable_config(repo, declared, keep_default, reason):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    if declared == "pyproject.toml":
        (path / declared).write_text(
            "[tool.tach]\nsource_roots = ['src']\n", encoding="utf-8"
        )
    elif declared == ".tach.toml":
        shutil.copyfile(path / "tach.toml", path / declared)
    if not keep_default:
        (path / "tach.toml").unlink()
    value = dataclasses.replace(
        config(path, ("tach",)),
        tach=dataclasses.replace(config(path).tach, path=declared, external=True),
    )
    fake = FakeRunner()
    result = hygiene.run(changes(path, base), value, root=path, runner=fake)
    tools = [call[0] for call in fake.calls if call[0][0] != "git"]
    checks = by_name(result)
    if reason is not None:
        assert result["status"] == "failed"
        assert tools == []
        for name in ("tach", "tach_external"):
            assert checks[name]["reason"] == reason
            assert checks[name]["exit_code"] is None
            assert not checks[name]["execution_started"]
        return
    assert result["status"] == "passed"
    assert tools == [("tach", "check"), ("tach", "check-external")]
    for name in ("tach", "tach_external"):
        assert checks[name]["status"] == "passed"
        assert checks[name]["native_check_input"]["tool_config_ref"] == {
            "path": declared,
            "sha256": hashlib.sha256((path / declared).read_bytes()).hexdigest(),
        }


def test_tach_external_failure_is_independent_of_tach_check(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    value = dataclasses.replace(
        config(path, ("tach",)),
        tach=dataclasses.replace(config(path).tach, external=True),
    )

    def runner(argv, root, data=None):
        if argv[0] == "git":
            return hygiene._run(argv, root, data)
        if argv[1:] == ["check-external"]:
            return subprocess.CompletedProcess(argv, 1, "", "external failed")
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = hygiene.run(changes(path, base), value, root=path, runner=runner)
    assert result["status"] == "failed"
    assert by_name(result)["tach"]["status"] == "passed"
    assert by_name(result)["tach_external"]["reason"] == "tach_external_failed"


def test_forwarding_module_is_reported_without_failing(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")
    result = report(path, base, checks=("forwarding",))
    assert result["status"] == "passed"
    assert by_name(result)["forwarding"]["status"] == "advisory"
    assert any(
        "src/pkg/sub.py" in item for item in by_name(result)["forwarding"]["findings"]
    )


def test_forwarding_new_module_is_not_a_failure(repo):
    path, base = repo
    (path / "src/pkg/new.py").write_text("from .other import VALUE\n", encoding="utf-8")
    result = report(path, base, checks=("forwarding",))
    assert result["status"] == "passed"
    assert by_name(result)["forwarding"]["status"] == "passed"
    assert by_name(result)["forwarding"]["reason"] is None


def test_forwarding_without_base_commit_is_blocked(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")
    value = changes(path, base)
    value = dataclasses.replace(value, base_commit=None)
    result = hygiene.run(
        value, config(path, ("forwarding",)), root=path, runner=FakeRunner()
    )
    assert result["status"] == "blocked"
    check = by_name(result)["forwarding"]
    assert check["reason"] == "base_commit_missing"
    assert check["status"] == "not_executed"
    assert check["execution_started"] is False
    assert check["observation"]["probes"] == []
    assert result["git"]["base_commit"] is None


def test_forwarding_unavailable_base_odb_fails(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")
    value = changes(path, base)
    missing = "0123456789abcdef0123456789abcdef01234567"
    value = dataclasses.replace(value, base_commit=missing)
    result = hygiene.run(
        value, config(path, ("forwarding",)), root=path, runner=FakeRunner()
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["reason"] == "base_odb_unavailable"
    assert check["exit_code"] is None
    assert check["observation"]["probes"][-1]["exit_code"] != 0
    assert check["executable"] == "git"
    assert result["git"]["base_commit"] == missing


def test_forwarding_unreadable_base_tree_fails(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")

    def runner(argv, root, data=None):
        if argv[:3] == ["git", "rev-parse", "--verify"] and argv[-1].endswith(
            "^{tree}"
        ):
            return subprocess.CompletedProcess(
                argv, 128, "", "fatal: not a valid object name"
            )
        if argv[0] == "git":
            return hygiene._run(argv, root, data)
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = hygiene.run(
        changes(path, base), config(path, ("forwarding",)), root=path, runner=runner
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["reason"] == "base_tree_unavailable"
    assert check["exit_code"] is None
    assert check["observation"]["probes"][-1]["exit_code"] == 128
    assert check["executable"] == "git"
    assert result["git"]["base_commit"] == base


def test_forwarding_base_content_unavailable_propagates_native_failure(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")
    blob = run(path, "rev-parse", f"{base}:src/pkg/sub.py").strip()

    def runner(argv, root, data=None):
        if argv == ["git", "cat-file", "-p", blob]:
            return subprocess.CompletedProcess(
                argv, 128, "", "fatal: blob exists but content unreadable"
            )
        if argv[0] == "git":
            return hygiene._run(argv, root, data)
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = hygiene.run(
        changes(path, base), config(path, ("forwarding",)), root=path, runner=runner
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["reason"] == "base_content_unavailable"
    assert check["exit_code"] is None
    probe = check["observation"]["probes"][-1]
    assert probe["exit_code"] == 128
    assert "unreadable" in probe["stderr"]
    assert check["executable"] == "git"


def _ls_tree_blob(repo, tree, path):
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "-z", tree],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    for record in listing.split("\0"):
        if not record:
            continue
        meta, _separator, name = record.partition("\t")
        if name != path:
            continue
        _mode, kind, oid = meta.split(" ")
        assert kind == "blob"
        return oid
    raise AssertionError(path)


def _drop_loose_blob(repo, oid):
    loose = Path(repo) / ".git" / "objects" / oid[:2] / oid[2:]
    assert loose.is_file()
    os.chmod(loose, stat.S_IWRITE)
    loose.unlink()
    missing = subprocess.run(
        ["git", "cat-file", "-e", oid],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert missing.returncode != 0


def test_forwarding_tree_entry_with_missing_blob_is_not_a_new_path(repo):
    """Commit, tree and ls-tree entry stay; deleting the blob must not pass.

    ``git cat-file -e <tree>:<path>`` exits 1 and ``git show`` exits 128 in this
    state. Those exits do not mean the path is absent.
    """
    path, base = repo
    relative = "src/pkg/sub.py"
    (path / relative).write_text("from .other import VALUE\n", encoding="utf-8")
    tree = run(path, "rev-parse", "--verify", f"{base}^{{commit}}^{{tree}}").strip()
    blob = _ls_tree_blob(path, tree, relative)
    _drop_loose_blob(path, blob)
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "-z", tree, "--", relative],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    assert listed.split("\t", 1)[1].split("\0", 1)[0] == relative
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{tree}:{relative}"],
        cwd=path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    shown = subprocess.run(
        ["git", "show", f"{tree}:{relative}"],
        cwd=path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert exists.returncode == 1
    assert shown.returncode == 128
    result = hygiene.run(
        changes(path, base),
        config(path, ("forwarding",)),
        root=path,
        runner=FakeRunner(),
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["status"] == "failed"
    assert check["reason"] == "base_content_unavailable"
    assert check["exit_code"] is None
    assert check["observation"]["probes"][-1]["exit_code"] == exists.returncode
    assert check["executable"] == "git"
    assert result["git"]["base_commit"] == base


def test_forwarding_tree_oid_base_is_not_a_commit(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")
    tree = run(path, "rev-parse", "--verify", f"{base}^{{tree}}").strip()
    peeled = subprocess.run(
        ["git", "rev-parse", "--verify", f"{tree}^{{commit}}"],
        cwd=path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert peeled.returncode != 0
    value = dataclasses.replace(changes(path, base), base_commit=tree)
    result = hygiene.run(
        value, config(path, ("forwarding",)), root=path, runner=FakeRunner()
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["reason"] == "base_not_commit"
    assert check["exit_code"] is None
    assert check["observation"]["probes"][-2]["exit_code"] == peeled.returncode
    assert check["executable"] == "git"
    assert result["git"]["base_commit"] == tree


def test_forwarding_tree_query_failure_is_explicit(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("from .other import VALUE\n", encoding="utf-8")

    def runner(argv, root, data=None):
        if argv[:4] == ["git", "ls-tree", "-r", "-z"]:
            return subprocess.CompletedProcess(
                argv, 128, "", "fatal: not a tree object"
            )
        if argv[0] == "git":
            return hygiene._run(argv, root, data)
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = hygiene.run(
        changes(path, base), config(path, ("forwarding",)), root=path, runner=runner
    )
    check = by_name(result)["forwarding"]
    assert result["status"] == "failed"
    assert check["reason"] == "base_tree_unavailable"
    assert check["exit_code"] is None
    probe = check["observation"]["probes"][-1]
    assert probe["exit_code"] == 128
    assert "not a tree object" in probe["stderr"]
    assert check["executable"] == "git"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("from .other import VALUE\n__all__ = ['VALUE']\n", True),
        ("from .other import VALUE\n__all__: list[str] = ['VALUE']\n", True),
        ("from .other import VALUE\n__all__ = __all__ = ['VALUE']\n", True),
        ("from .other import VALUE\n__all__ = ALIAS = ['VALUE']\n", False),
        ("from .other import VALUE\n__all__ += ['VALUE']\n", False),
        ("import other\n__all__ = ['other']\n", False),
        ("from .other import VALUE\nVALUE = 1\n", False),
    ],
)
def test_pure_reexport_retains_original_export_list_semantics(content, expected):
    assert hygiene._pure_reexport(content) is expected


@pytest.mark.parametrize(
    "export_list", ["__all__ = ['VALUE']", "__all__: list[str] = ['VALUE']"]
)
def test_forwarding_with_export_list_reports_original_advisory(repo, export_list):
    path, base = repo
    (path / "src/pkg/sub.py").write_text(
        f"from .other import VALUE\n{export_list}\n", encoding="utf-8"
    )
    result = report(path, base, checks=("forwarding",))
    assert by_name(result)["forwarding"]["status"] == "advisory"
    assert "src/pkg/sub.py" in by_name(result)["forwarding"]["findings"][0]


@pytest.mark.parametrize(
    ("previous", "expected"),
    [
        ("", "passed"),
        ("# no statements\n", "passed"),
        ('"""A module docstring."""\n', "advisory"),
        ("from .other import VALUE\n__all__ = ['VALUE']\n", "passed"),
        ("VALUE = 1\n", "advisory"),
    ],
)
def test_forwarding_compares_original_base_substance(repo, previous, expected):
    path, _ = repo
    source = path / "src/pkg/sub.py"
    source.write_text(previous, encoding="utf-8")
    run(path, "add", "--", "src/pkg/sub.py")
    run(path, "commit", "--allow-empty", "-qm", "set comparison base")
    base = run(path, "rev-parse", "HEAD").strip()
    source.write_text("from .other import VALUE\n", encoding="utf-8")
    result = report(path, base, checks=("forwarding",))
    assert by_name(result)["forwarding"]["status"] == expected


def test_forwarding_excludes_package_initializers_from_scope_and_execution(repo):
    path, _ = repo
    initializer = path / "src/pkg/__init__.py"
    initializer.write_text("VALUE = 1\n", encoding="utf-8")
    run(path, "add", "--", "src/pkg/__init__.py")
    run(path, "commit", "-qm", "set package initializer base")
    base = run(path, "rev-parse", "HEAD").strip()
    initializer.write_text("from .other import VALUE\n", encoding="utf-8")
    change = changes(path, base)
    value = config(path, ("forwarding",))
    scope = hygiene.check_applicability(change, value, root=path)["forwarding"]
    assert scope["status"] == "not_applicable"
    assert scope["inputs"] == []
    result = hygiene.run(change, value, root=path, runner=FakeRunner())
    assert by_name(result)["forwarding"]["status"] == "not_applicable"


def test_report_records_git_identity_and_changes(repo):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = report(path, base, checks=("whitespace",))
    assert result["git"]["base_commit"]
    assert result["git"]["head_commit"] == base
    assert "src/pkg/sub.py" in result["git"]["changed_paths"]


def test_cli_outputs_json_and_preserves_failure(repo, capsys):
    path, base = repo
    (path / "src/pkg/sub.py").write_text("VALUE = 2   \n", encoding="utf-8")
    assert (
        hygiene.main(
            [
                "--root",
                str(path),
                "--base",
                base,
                "--config",
                str(path / "ci-hygiene.toml"),
                "--json",
            ]
        )
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "engineering-ci-hygiene-report"
    assert payload["status"] == "failed"


def test_omitted_checks_respects_tach_external_flag_without_silent_expansion(tmp_path):
    default_cfg = tmp_path / "default.toml"
    default_cfg.write_text("schema_version = 1\n", encoding="utf-8")
    loaded_default = hygiene.load_config(default_cfg)
    assert hygiene.effective_checks(loaded_default) == hygiene._DEFAULT_CHECKS
    assert "tach_external" not in hygiene.effective_checks(loaded_default)

    ext_cfg = tmp_path / "external.toml"
    ext_cfg.write_text(
        "schema_version = 1\n[tach]\nexternal = true\n", encoding="utf-8"
    )
    loaded_ext = hygiene.load_config(ext_cfg)
    assert loaded_ext.checks.count("tach_external") == 1
    assert hygiene.effective_checks(loaded_ext).count("tach_external") == 1


def test_shared_applicability_and_config_identity(repo):
    path, base = repo
    cfg_path = path / "ci-hygiene.toml"
    cfg = hygiene.load_config(cfg_path)
    identity = hygiene.config_identity(cfg_path, cfg, root=path)
    assert identity["path"] == "ci-hygiene.toml"
    assert identity["schema_version"] == 1
    assert identity["effective_check_config_ref"]["name"] == "engineering-ci.hygiene"

    (path / "docs/archive").mkdir(parents=True, exist_ok=True)
    (path / "docs/archive/old.md").write_text("# ignored\n", encoding="utf-8")
    (path / "requirements-dev.txt").write_text("pytest\n", encoding="utf-8")
    app_cfg = dataclasses.replace(cfg, checks=(*cfg.checks, "tach_external"))
    app = hygiene.check_applicability(
        changes(path, base),
        app_cfg,
        root=path,
        code_prefixes=("src/", "scripts/", "tests/"),
    )
    assert app["docs"]["status"] == "not_applicable"
    assert app["tach"]["status"] == "not_applicable"
    assert app["tach_external"]["status"] == "selected"
    assert app["tach_external"]["inputs"] == ["requirements-dev.txt"]
