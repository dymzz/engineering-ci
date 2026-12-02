"""Exercise ECI through Lefthook installed in isolated Git repositories."""

import json
import os
import shutil
import subprocess
import venv
from pathlib import Path

import pytest
from test_hooks import _copy_lefthook_command, _git_sh_env, git
from test_reconciliation import _attach_effective_profile_policy

from engineering_ci import (
    check_contract,
    cli,
    dagger_plan,
    expected_checks,
    git_source,
    hooks,
    selection,
)

ROOT = Path(__file__).resolve().parents[1]
LEFTHOOK = ("uv", "run", "--locked", "--no-sync", "lefthook")
INDEX_SELECTION = (
    'schema_version = 1\nchecks = ["hygiene"]\nstrict_modules = false\n'
    'ignored_files = ["ci-selection.toml", "ci-hygiene.toml", '
    '"ci-effective-profile.json", "tach.toml", "lefthook.yml"]\n'
)


@pytest.fixture
def hook_env():
    env = _git_sh_env()
    env.pop("LEFTHOOK", None)
    env.pop("LEFTHOOK_BIN", None)
    env.pop("LEFTHOOK_EXCLUDE", None)
    return env


def _diagnostic(result):
    return f"{result.args} exited {result.returncode}\n{result.stdout}\n{result.stderr}"


def _run(root, env, *args, exit_code=0, timeout=60):
    result = subprocess.run(
        args,
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )
    assert result.returncode == exit_code, _diagnostic(result)
    return result


def _init(root, env, *, config=None):
    root.mkdir()
    _run(root, env, "git", "init", "-q", "-b", "main", "--template=")
    git(root, "config", "user.email", "hooks@example.invalid", env=env)
    git(root, "config", "user.name", "Native Hook Fixture", env=env)
    git(root, "config", "core.autocrlf", "false", env=env)
    git(root, "config", "core.hooksPath", str(root / ".git/hooks"), env=env)
    if config is None:
        config = (ROOT / "lefthook.yml").read_text(encoding="utf-8")
    (root / "lefthook.yml").write_text(config, encoding="utf-8", newline="\n")
    _copy_lefthook_command(root)


def test_lefthook_fallback_preserves_empty_and_extra_arguments(tmp_path, hook_env):
    root = tmp_path / "argv"
    _init(
        root,
        hook_env,
        config=(
            "lefthook: sh scripts/lefthook-arguments.sh\n"
            "post-checkout:\n  jobs:\n    - name: sample\n      run: true\n"
        ),
    )
    _run(root, hook_env, *LEFTHOOK, "install", "post-checkout")
    stub_venv = tmp_path / "bound venv"
    site = _create_test_venv(stub_venv)
    dist = site / "lefthook-2.2.2.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: lefthook\nVersion: 2.2.2\n",
        encoding="utf-8",
    )
    venv_bin = stub_venv / ("Scripts" if os.name == "nt" else "bin")
    bound_lh = venv_bin / "lefthook"
    bound_lh.write_bytes(
        b'#!/bin/sh\nif [ "$1" = "version" ]; then printf "2.2.2\\n"; exit 0; fi\n'
        b'printf "<%s>\\n" "$@" >&2\n'
    )
    bound_lh.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_bytes(
        b'#!/bin/sh\nif [ "$1" = "cache" ] && [ "$2" = "dir" ]; then printf "/tmp/eci-stub-cache\\n"; exit 0; fi\n'
        b'if [ "$1" = "sync" ]; then exit 0; fi\n'
        b'printf "unexpected uv invocation: %s\\n" "$*" >&2\nexit 99\n'
    )
    uv.chmod(0o755)
    rogue_lh = bin_dir / "lefthook"
    rogue_lh.write_bytes(
        b'#!/bin/sh\nprintf "rogue PATH lefthook executed\\n" >&2\nexit 98\n'
    )
    rogue_lh.chmod(0o755)
    env = {
        **_clean_uv_env(hook_env, extra_path=bin_dir),
        "UV_PROJECT_ENVIRONMENT": str(stub_venv),
    }
    args = ("path with spaces *", "", "third", "fourth", "fifth")
    result = _run(
        root,
        env,
        "git",
        "hook",
        "run",
        "post-checkout",
        "--",
        *args,
    )
    forwarded = ("run", "post-checkout")
    assert result.stderr.splitlines() == [f"<{arg}>" for arg in (*forwarded, *args)]


def _source(root, module, checks):
    (root / "ci-hygiene.toml").write_bytes(
        f"schema_version = 1\nchecks = {json.dumps(checks)}\n".encode()
    )
    (root / "tach.toml").write_bytes(
        f'source_roots = ["src"]\n[[modules]]\npath = "{module}"\ndepends_on = []\n'.encode()
    )
    (root / "src").mkdir()
    return root / "src" / f"{module}.py"


def _approve_profiles(root, selection_config, approvals):
    config = root / "ci-selection.toml"
    blocks = []
    for filename, context, action, target, checks in approvals:
        profile = expected_checks.build_effective_profile(
            profile_ref=check_contract.profile_ref("eci/native-hook-fixture", "1.0.0"),
            profile_revision=filename,
            approval_source="governance-signed",
            effective_at="2026-11-16T00:00:00Z",
            evaluated_at="2026-11-16T00:00:00Z",
            context=context,
            action=action,
            target=target,
            declared_checks=list(checks),
            required_obligations=[
                {
                    "obligation_ref": f"req-{name}",
                    "check_names": [name],
                    "target_refs": [target],
                    "allow_inapplicable": name == "forwarding",
                }
                for name in checks
            ],
            domain_complete=True,
            authority_verified=True,
        )
        config.write_bytes(selection_config.encode())
        _attach_effective_profile_policy(config, profile)
        blocks.append(
            config.read_text(encoding="utf-8").split("[effective_profile]", 1)[1]
        )
        (root / filename).write_bytes(json.dumps(profile).encode())
    config.write_bytes(
        (
            selection_config
            + "".join(f"\n[[effective_profile]]{block}" for block in blocks)
        ).encode()
    )


def _invocations(root, env):
    return (
        Path(git(root, "rev-parse", "--absolute-git-dir", env=env))
        / "eci-hooks/invocations"
    )


def _new_invocation(directory, result, previous=()):
    new = set(directory.glob("*.json")).difference(previous)
    assert len(new) == 1, f"{new}\n{_diagnostic(result)}"
    return hooks.load_invocation_binding(new.pop())


def _artifact(binding, suffix):
    return json.loads(binding.invocation_path.with_suffix(suffix).read_bytes())


def _require_overlapping_jobs(directory, env):
    # A rendezvous in the actual Check Job processes detects serialization
    # without using elapsed time as evidence. The real checks still run.
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        """import os
import sys
import time
from pathlib import Path

if sys.argv[1:4] == ["hooks", "run", "pre-commit"]:
    from engineering_ci import hook_checks

    original = hook_checks.run_checks
    jobs = {"check-whitespace", "check-forwarding"}

    def run(root, binding, *, job_ref):
        if job_ref in jobs:
            attempt = Path(os.environ["ECI_TEST_JOB_RENDEZVOUS"]) / binding.invocation_path.stem
            attempt.mkdir(exist_ok=True)
            (attempt / (job_ref + ".entered")).touch()
            peer, = jobs - {job_ref}
            deadline = time.monotonic() + 15
            while not (attempt / (peer + ".entered")).is_file():
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"{peer} did not enter while {job_ref} was active")
                time.sleep(0.05)
            (attempt / (job_ref + ".overlapped")).touch()
        return original(root, binding, job_ref=job_ref)

    hook_checks.run_checks = run
""",
        encoding="utf-8",
        newline="\n",
    )
    env["ECI_TEST_JOB_RENDEZVOUS"] = str(directory)
    env["PYTHONPATH"] = os.pathsep.join((str(directory), env["PYTHONPATH"]))


@pytest.mark.parametrize(
    ("excluded", "whitespace_result", "exit_code"),
    [
        pytest.param(None, "matched", 0, id="overlapping-jobs"),
        pytest.param(None, "insufficient", 1, id="failed-job-still-reconciles"),
        pytest.param(
            "check-whitespace", "unknown", 1, id="skipped-job-still-reconciles"
        ),
        pytest.param("reconcile-index", "matched", 1, id="missing-final-receipt"),
    ],
)
def test_installed_lefthook_reconciles_independent_jobs(
    tmp_path, hook_env, excluded, whitespace_result, exit_code
):
    root = tmp_path / "repo"
    rendezvous = tmp_path / "overlap"
    _init(root, hook_env)
    checks = ("whitespace", "forwarding")
    source = _source(root, "initial", checks)
    source.write_bytes(
        b"VALUE = 1 \n" if whitespace_result == "insufficient" else b"VALUE = 1\n"
    )
    _approve_profiles(
        root,
        INDEX_SELECTION,
        [("ci-effective-profile.json", "index", "index", "HEAD", checks)],
    )
    # Stage the source and policy under test. The command script is fixture setup.
    git(
        root,
        "add",
        "ci-effective-profile.json",
        "ci-hygiene.toml",
        "ci-selection.toml",
        "lefthook.yml",
        "src",
        "tach.toml",
        env=hook_env,
    )
    _run(root, hook_env, *LEFTHOOK, "install", "pre-commit")
    if excluded:
        hook_env["LEFTHOOK_EXCLUDE"] = excluded
    if exit_code == 0:
        _require_overlapping_jobs(rendezvous, hook_env)

    commit = _run(
        root,
        hook_env,
        "git",
        "commit",
        "-m",
        "Check staged source",
        exit_code=exit_code,
    )
    binding = _new_invocation(_invocations(root, hook_env), commit)
    assert binding.hook == "pre-commit"
    jobs = {"check-whitespace", "check-forwarding"}
    if excluded == "check-whitespace":
        assert not binding.invocation_path.with_suffix(
            ".activation-check-whitespace"
        ).exists()
        assert not binding.invocation_path.with_suffix(
            ".execution-check-whitespace"
        ).exists()
        jobs.remove(excluded)
    for job in jobs:
        activation = _artifact(binding, f".activation-{job}")
        assert activation["invocation_ref"] == binding.invocation_ref
        execution = _artifact(binding, f".execution-{job}")
        assert execution["invocation_ref"] == binding.invocation_ref
        failed = job == "check-whitespace" and whitespace_result == "insufficient"
        report = execution["report"]
        assert report["exit_code"] == (1 if failed else 0)
        if job == "check-whitespace":
            assert report["checks"][0]["native_result"]["native_exit_code"] == (
                2 if failed else 0
            )
    if excluded == "reconcile-index":
        assert "hook_final_result_missing" in _diagnostic(commit)
        assert not binding.invocation_path.with_suffix(".receipt").exists()
    else:
        receipt = _artifact(binding, ".receipt")
        assert receipt["expected_invocation_ref"] == binding.invocation_ref
        assert receipt["trusted"] is False
        assert receipt["required"] is False
        assert receipt["evidence_admission"] == "not_evaluated"
        assert receipt["required_gate"] == "not_evaluated"
        assert all(
            entry["scheduler_ref"] is None and entry["effective_config_ref"] is None
            for entry in receipt["entries"]
        )
        assert {
            entry["name"]: (entry["binding_status"], entry["job_refs"])
            for entry in receipt["entries"]
        } == {
            "whitespace": (whitespace_result, ["check-whitespace"]),
            "forwarding": ("matched", ["check-forwarding"]),
        }
    if exit_code == 0:
        attempt = rendezvous / binding.invocation_path.stem
        assert {path.stem for path in attempt.glob("*.overlapped")} == jobs


def test_installed_lefthook_captures_linked_worktree_index_and_push_refs(
    tmp_path, hook_env
):
    root = tmp_path / "primary"
    linked = tmp_path / "linked worktree"
    remote = tmp_path / "remote repository.git"
    _init(root, hook_env)
    checks = ("whitespace",)
    source = _source(root, "sample", checks)
    source.write_bytes(b"VALUE = 1\n")
    _approve_profiles(
        root,
        INDEX_SELECTION + '\n[push]\nnew_ref_baseline = "refs/heads/baseline"\n'
        'effective_profiles = ["push-main.json", "push-topic.json"]\n',
        [
            ("ci-effective-profile.json", "index", "index", "HEAD", checks),
            ("push-main.json", "push", "update", "refs/heads/main", checks),
            ("push-topic.json", "push", "create", "refs/heads/topic", checks),
        ],
    )
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "Baseline", env=hook_env)
    baseline = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "branch", "baseline", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(remote), env=hook_env)
    git(root, "remote", "add", "origin", str(remote), env=hook_env)
    git(root, "push", "-q", "origin", "baseline:main", env=hook_env)

    source.write_bytes(b"VALUE = 2\n")
    git(root, "commit", "-qam", "Main target", env=hook_env)
    main = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "switch", "-qc", "topic", "baseline", env=hook_env)
    source.write_bytes(b"VALUE = 3\n")
    git(root, "commit", "-qam", "Topic target", env=hook_env)
    topic = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "worktree", "add", "-qb", "linked", str(linked), "baseline", env=hook_env)
    _run(root, hook_env, *LEFTHOOK, "install")

    linked_source = linked / source.relative_to(root)
    linked_source.write_bytes(b"VALUE = 4\n")
    git(linked, "add", "src/sample.py", env=hook_env)
    dirty_bytes = b"VALUE = 5 \n"
    linked_source.write_bytes(dirty_bytes)
    commit = _run(linked, hook_env, "git", "commit", "-m", "Linked Index")
    directory = _invocations(linked, hook_env)
    index = _new_invocation(directory, commit)
    receipt = _artifact(index, ".receipt")
    assert index.hook == "pre-commit"
    assert receipt["expected_invocation_ref"] == index.invocation_ref
    assert receipt["status"] == "matched"
    assert git(linked, "show", "HEAD:src/sample.py", env=hook_env) == "VALUE = 4"

    push = _run(linked, hook_env, "git", "push", "origin", "main:main", "topic:topic")
    binding = _new_invocation(directory, push, [index.invocation_path])
    assert binding.hook == "pre-push"
    assert binding.event["remote"]["name"]["value"] == "origin"
    outcome = _artifact(binding, ".receipt")
    prepared = _artifact(binding, ".plan")
    assert outcome["invocation_ref"] == binding.invocation_ref
    assert outcome["plan_ref"] == prepared["plan_ref"]
    expected = {"refs/heads/main": main, "refs/heads/topic": topic}
    assert {
        ref["remote_ref"]: ref["after"] for ref in binding.event["refs"]
    } == expected
    for native_ref, plan, receipt in zip(
        binding.event["refs"], prepared["plan"], outcome["receipts"], strict=True
    ):
        assert plan["git"]["base_commit"] == baseline
        assert plan["git"]["head_commit"] == native_ref["after"]
        assert receipt["status"] == "matched"
        assert receipt["expected_invocation_ref"] == binding.invocation_ref
        assert (
            git(remote, "rev-parse", native_ref["remote_ref"], env=hook_env)
            == native_ref["after"]
        )

    assert linked_source.read_bytes() == dirty_bytes
    assert not list(_invocations(root, hook_env).glob("*.json"))


def test_default_pre_push_uses_the_repository_profiles(tmp_path, hook_env):
    root = tmp_path / "repo"
    remote = tmp_path / "local remote.git"
    upstream = tmp_path / "upstream.git"
    _init(root, hook_env)
    source = root / "sample.py"
    source.write_bytes(b"VALUE = 1\n")
    (root / "tests").mkdir()
    (root / "tests/test_example.py").write_bytes(
        b"def test_example():\n    assert True\n"
    )
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "Baseline before the push policy", env=hook_env)
    baseline = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(remote), env=hook_env)
    git(root, "remote", "add", "origin", str(remote), env=hook_env)
    git(root, "push", "-q", "origin", "main", env=hook_env)

    cfg = selection.load_config(ROOT / "ci-selection.toml")
    for name in (
        "ci-selection.toml",
        "ci-hygiene.toml",
        ".github/zizmor.yml",
        *cfg.push.effective_profiles,
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "Adopt the repository push policy", env=hook_env)
    policy_base = git(root, "rev-parse", "HEAD", env=hook_env)
    source.write_bytes(b"VALUE = 2\n")
    git(root, "commit", "-qam", "Main update", env=hook_env)
    main = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "switch", "-qc", "feature/topic", policy_base, env=hook_env)
    source.write_bytes(b"VALUE = 3\n")
    git(root, "commit", "-qam", "Feature update", env=hook_env)
    topic = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "tag", "-a", "candidate", "-m", "Annotated candidate", env=hook_env)
    tag = git(root, "rev-parse", "refs/tags/candidate", env=hook_env)
    git(root, "switch", "-qc", "rejected", env=hook_env)
    source.write_bytes(b"VALUE = 4 \n")
    git(root, "commit", "-qam", "Commit with trailing whitespace", env=hook_env)
    git(root, "switch", "-q", "feature/topic", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(upstream), env=hook_env)
    git(root, "remote", "add", "upstream", str(upstream), env=hook_env)
    git(root, "push", "-qu", "upstream", "feature/topic", env=hook_env)
    git(root, "config", "push.default", "simple", env=hook_env)
    git(root, "config", "remote.pushDefault", "upstream", env=hook_env)
    assert git(root, "diff", "--name-only", "HEAD", "@{push}", env=hook_env) == ""
    _run(root, hook_env, *LEFTHOOK, "install")
    directory = _invocations(root, hook_env)

    def push(*refspecs, env=hook_env, exit_code=0):
        previous = set(directory.glob("*.json"))
        result = _run(
            root, env, "git", "push", "origin", *refspecs, exit_code=exit_code
        )
        return _new_invocation(directory, result, previous), result

    binding, _ = push("main:main", "feature/topic:feature/topic", "refs/tags/candidate")
    prepared = _artifact(binding, ".plan")
    receipts = _artifact(binding, ".receipt")["receipts"]
    assert prepared["dagger_module"] is None
    assert {
        plan["git"]["head_ref"]: (plan["git"]["ref_action"], plan["git"]["head_commit"])
        for plan in prepared["plan"]
    } == {
        "refs/heads/main": ("update", main),
        "refs/heads/feature/topic": ("create", topic),
        "refs/tags/candidate": ("create", topic),
    }
    for plan, receipt in zip(prepared["plan"], receipts, strict=True):
        assert plan["git"]["base_commit"] == baseline
        assert plan["expected_checks"]["authority_status"] == "verified"
        assert plan["selection"]["tests"] == []
        assert receipt["status"] == "matched"
        assert receipt["expected_invocation_ref"] == binding.invocation_ref
        assert receipt["trusted"] is False and receipt["required"] is False
    assert git(remote, "rev-parse", "refs/heads/main", env=hook_env) == main
    assert git(remote, "rev-parse", "refs/heads/feature/topic", env=hook_env) == topic
    assert git(remote, "rev-parse", "refs/tags/candidate", env=hook_env) == tag

    binding, _ = push("rejected:feature/topic", exit_code=1)
    receipt = _artifact(binding, ".receipt")["receipts"][0]
    assert receipt["entries"][0]["binding_status"] == "insufficient"
    report = _artifact(binding, ".execution-0")["report"]
    assert report["checks"][0]["native_result"]["native_exit_code"] == 2
    assert git(remote, "rev-parse", "refs/heads/feature/topic", env=hook_env) == topic

    binding, _ = push("+main:feature/topic", ":refs/tags/candidate")
    plans = _artifact(binding, ".plan")["plan"]
    assert {plan["git"]["ref_action"] for plan in plans} == {"force_update", "delete"}
    deleted = next(plan for plan in plans if plan["git"]["ref_action"] == "delete")
    assert deleted["git"]["non_check_obligations"] == ["ref_deletion"]
    assert deleted["git"]["execution_tree"] is None
    assert [r["status"] for r in _artifact(binding, ".receipt")["receipts"]] == [
        "matched",
        "matched",
    ]
    assert git(remote, "rev-parse", "refs/heads/feature/topic", env=hook_env) == main
    assert not git(remote, "tag", "--list", "candidate", env=hook_env)

    excluded = {**hook_env, "LEFTHOOK_EXCLUDE": "reconcile-push"}
    binding, result = push("main:next", env=excluded, exit_code=1)
    assert "hook_final_result_missing" in result.stderr
    assert not binding.invocation_path.with_suffix(".receipt").exists()
    assert not git(remote, "branch", "--list", "next", env=hook_env)


def test_repository_profiles_keep_forwarding_advisory_nonblocking(tmp_path, hook_env):
    """Index/Push: substantive→re-export stays advisory, displays findings, exits 0."""
    root = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    _init(root, hook_env)
    cfg = selection.load_config(ROOT / "ci-selection.toml")
    for name in (
        "ci-selection.toml",
        "ci-hygiene.toml",
        "ci-effective-profile.json",
        ".github/zizmor.yml",
        *cfg.push.effective_profiles,
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
    pkg = root / "src/pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_bytes(b"")
    (pkg / "other.py").write_bytes(b"VALUE = 1\n")
    (pkg / "sub.py").write_bytes(b"VALUE = 1\n")
    (root / "tests").mkdir()
    (root / "tests/test_example.py").write_bytes(
        b"def test_example():\n    assert True\n"
    )
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "Baseline with substantive module", env=hook_env)
    baseline = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(remote), env=hook_env)
    git(root, "remote", "add", "origin", str(remote), env=hook_env)
    git(root, "push", "-q", "origin", "main", env=hook_env)
    _run(root, hook_env, *LEFTHOOK, "install")
    directory = _invocations(root, hook_env)

    (pkg / "sub.py").write_bytes(b"VALUE = 2\n")
    git(root, "add", "src/pkg/sub.py", env=hook_env)
    ordinary = _run(root, hook_env, "git", "commit", "-m", "Ordinary substantive edit")
    ordinary_binding = _new_invocation(directory, ordinary)
    ordinary_receipt = _artifact(ordinary_binding, ".receipt")
    assert ordinary_receipt["status"] == "matched"
    assert (
        ordinary_receipt["trusted"] is False and ordinary_receipt["required"] is False
    )
    by_name = {entry["name"]: entry for entry in ordinary_receipt["entries"]}
    assert by_name["whitespace"]["binding_status"] == "matched"
    assert by_name["forwarding"]["binding_status"] == "matched"
    assert by_name["forwarding"]["native_status"] == "passed"

    (pkg / "sub.py").write_bytes(b"from .other import VALUE\n")
    git(root, "add", "src/pkg/sub.py", env=hook_env)
    advisory = _run(
        root, hook_env, "git", "commit", "-m", "Convert module to pure re-export"
    )
    advisory_text = _diagnostic(advisory)
    assert "src/pkg/sub.py" in advisory_text
    assert "pure re-export" in advisory_text
    assert "forwarding: advisory" in advisory_text
    adv_binding = _new_invocation(
        directory, advisory, [ordinary_binding.invocation_path]
    )
    adv_receipt = _artifact(adv_binding, ".receipt")
    assert adv_receipt["status"] == "matched"
    assert adv_receipt["trusted"] is False and adv_receipt["required"] is False
    adv_by = {entry["name"]: entry for entry in adv_receipt["entries"]}
    assert adv_by["forwarding"]["binding_status"] == "matched"
    assert adv_by["forwarding"]["native_status"] == "advisory"
    assert adv_by["forwarding"]["native_satisfaction"]["status"] == "satisfied"
    assert adv_by["forwarding"]["native_satisfaction"]["reason"] == "native_advisory"
    assert adv_by["forwarding"]["selected_results"][0]["status"] == "advisory"
    fwd_exec = _artifact(adv_binding, ".execution-check-forwarding")
    fwd_check = next(
        item for item in fwd_exec["report"]["checks"] if item["name"] == "forwarding"
    )
    assert fwd_check["status"] == "advisory"
    assert any("src/pkg/sub.py" in item for item in fwd_check["findings"])
    head = git(root, "rev-parse", "HEAD", env=hook_env)

    push = _run(root, hook_env, "git", "push", "origin", "main")
    push_text = _diagnostic(push)
    assert "src/pkg/sub.py" in push_text
    assert "pure re-export" in push_text
    push_binding = _new_invocation(
        directory, push, [ordinary_binding.invocation_path, adv_binding.invocation_path]
    )
    push_plan = _artifact(push_binding, ".plan")
    push_outcome = _artifact(push_binding, ".receipt")
    assert len(push_outcome["receipts"]) == 1
    push_receipt = push_outcome["receipts"][0]
    assert push_receipt["status"] == "matched"
    assert push_receipt["trusted"] is False and push_receipt["required"] is False
    assert push_plan["plan"][0]["git"]["base_commit"] == baseline
    assert push_plan["plan"][0]["git"]["head_commit"] == head
    push_by = {entry["name"]: entry for entry in push_receipt["entries"]}
    assert push_by["forwarding"]["binding_status"] == "matched"
    assert push_by["forwarding"]["native_status"] == "advisory"
    assert push_by["forwarding"]["native_satisfaction"]["reason"] == "native_advisory"
    assert push_by["forwarding"]["selected_results"][0]["status"] == "advisory"
    assert git(remote, "rev-parse", "refs/heads/main", env=hook_env) == head

    (pkg / "sub.py").write_bytes(b"VALUE = 3 \n")
    git(root, "add", "src/pkg/sub.py", env=hook_env)
    blocked = _run(
        root,
        hook_env,
        "git",
        "commit",
        "-m",
        "Trailing whitespace must still fail",
        exit_code=1,
    )
    blocked_binding = _new_invocation(
        directory,
        blocked,
        [
            ordinary_binding.invocation_path,
            adv_binding.invocation_path,
            push_binding.invocation_path,
        ],
    )
    blocked_receipt = _artifact(blocked_binding, ".receipt")
    blocked_by = {entry["name"]: entry for entry in blocked_receipt["entries"]}
    assert blocked_by["whitespace"]["binding_status"] == "insufficient"
    assert "whitespace" in _diagnostic(blocked)


def test_installed_lefthook_uses_pinned_dagger_module(tmp_path, hook_env):
    pin = os.environ.get("ECI_TEST_DAGGER_MODULE")
    if not pin:
        pytest.skip(
            "Set ECI_TEST_DAGGER_MODULE to a published ECI module commit to exercise Dagger"
        )

    root = tmp_path / "consumer"
    assert dagger_plan.module_reference(pin, root=root) == pin
    config = (
        (ROOT / "lefthook.yml")
        .read_text(encoding="utf-8")
        .replace("--dagger-module .", f"--dagger-module {pin}")
    )
    _init(root, hook_env, config=config)
    for relative in ("pyproject.toml", "uv.lock", "tests/test_example.py"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            (ROOT / "tests/fixtures/python-app" / relative)
            .read_bytes()
            .replace(b"\r\n", b"\n")
        )
    (root / "dagger-module.toml").write_bytes(
        b'name = "consumer"\nsource = ".dagger"\nengineVersion = "v1.0.0-beta.16"\n'
    )
    (root / "dagger.toml").write_bytes(
        b'[modules.consumer]\nsource = "."\nentrypoint = true\n'
    )
    source = _source(root, "example", ("whitespace",))
    source.write_bytes(b"ANSWER = 42\n")
    _approve_profiles(
        root,
        'schema_version = 1\nframework = "pytest"\nstrict_modules = false\ncoverage_required = false\n'
        'escalation_files = ["pyproject.toml"]\n'
        'ignored_files = ["ci-selection.toml", "ci-effective-profile.json", "lefthook.yml", "dagger.toml", "dagger-module.toml", "uv.lock"]\n',
        [
            (
                "ci-effective-profile.json",
                "index",
                "index",
                "HEAD",
                ("pytest", "whitespace"),
            )
        ],
    )
    git(root, "add", "--all", env=hook_env)
    _run(root, hook_env, *LEFTHOOK, "install", "pre-commit")
    directory = _invocations(root, hook_env)

    def commit_case(message, *, git_exit, native_exit, whitespace, base_tree=None):
        previous = set(directory.glob("*.json"))
        commit = _run(
            root,
            hook_env,
            "git",
            "commit",
            "-m",
            message,
            exit_code=git_exit,
            timeout=300,
        )
        binding = _new_invocation(directory, commit, previous)
        prepared = _artifact(binding, ".plan")
        receipt = _artifact(binding, ".receipt")
        bundle = binding.invocation_path.with_suffix(".dagger")
        report = json.loads((bundle / "report.json").read_bytes())
        assert prepared["dagger_module"] == pin
        assert dagger_plan.source_bound(prepared["plan"], report)
        for key in ("run_ref", "attempt_ref"):
            assert report["execution_identity"][key] == prepared[key]
        native = next(
            check["native_result"]
            for check in report["checks"]
            if check["name"] == "whitespace"
        )
        assert (
            report["exit_code"]
            == int((bundle / "exit-code.txt").read_bytes())
            == native["native_exit_code"]
            == native_exit
        )
        comparison = next(
            ref
            for ref in native["input_refs"]
            if ref["kind"] == "git_whitespace_comparison"
        )
        assert comparison["target_tree"] == prepared["plan"]["git"]["index_tree"]
        if base_tree is not None:
            assert comparison["base_tree"] == base_tree
        assert receipt["expected_invocation_ref"] == binding.invocation_ref
        assert {
            entry["name"]: entry["binding_status"] for entry in receipt["entries"]
        } == {
            "pytest": "matched",
            "whitespace": whitespace,
        }

    commit_case(
        "First native Dagger check", git_exit=0, native_exit=0, whitespace="matched"
    )
    head = git(root, "rev-parse", "HEAD", env=hook_env)
    baseline = git(root, "rev-parse", "HEAD^{tree}", env=hook_env)
    source.write_bytes(b"ANSWER = 43 \n")
    test = root / "tests/test_example.py"
    with test.open("ab") as stream:
        stream.write(b"\n\ndef test_subtraction():\n    assert 2 - 1 == 1\n")
    git(root, "add", "src/example.py", "tests/test_example.py", env=hook_env)
    source.write_bytes(b"ANSWER = 43\n")
    commit_case(
        "Native Dagger rejects staged whitespace",
        git_exit=1,
        native_exit=2,
        whitespace="insufficient",
        base_tree=baseline,
    )
    assert git(root, "rev-parse", "HEAD", env=hook_env) == head
    assert source.read_bytes() == b"ANSWER = 43\n"


def test_pre_push_and_pre_commit_reconcile_deleted_paths(tmp_path, hook_env):
    root = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    _init(root, hook_env)
    checks = ("whitespace",)
    keep = _source(root, "keep", checks)
    keep.write_bytes(b"VALUE = 1\n")
    (root / "tach.toml").write_bytes(
        b'source_roots = ["src"]\n'
        + b"".join(
            f'[[modules]]\npath = "{name}"\ndepends_on = []\n'.encode()
            for name in (
                "keep",
                "obsoleted",
                "pure_deleted",
                "upstream_deleted",
                "deleted_upstream_mod",
            )
        )
    )
    mixed_deleted = root / "src/obsoleted.py"
    mixed_deleted.write_bytes(b"LEGACY = 1\n")
    pure_deleted = root / "src/pure_deleted.py"
    pure_deleted.write_bytes(b"GONE = 1\n")
    upstream_only = root / "src/upstream_deleted.py"
    upstream_only.write_bytes(b"UPSTREAM = 1\n")
    _approve_profiles(
        root,
        INDEX_SELECTION + "\n[push]\n"
        "select_tests = false\n"
        'effective_profiles = ["push-update.json", "push-force.json"]\n',
        [
            ("ci-effective-profile.json", "index", "index", "HEAD", checks),
            ("push-update.json", "push", "update", "refs/heads/*", checks),
            ("push-force.json", "push", "force_update", "refs/heads/*", checks),
        ],
    )
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "baseline", env=hook_env)
    baseline = git(root, "rev-parse", "HEAD", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(remote), env=hook_env)
    git(root, "remote", "add", "origin", str(remote), env=hook_env)

    # Seed remote `feature` with an upstream-only file so force-pushing a
    # rebased history that never had it exercises deletions across force_update.
    git(root, "switch", "-qc", "feature", baseline, env=hook_env)
    remote_extra = root / "src/deleted_upstream_mod.py"
    remote_extra.write_bytes(b"EXTRA = 1\n")
    git(root, "add", "src/deleted_upstream_mod.py", env=hook_env)
    git(root, "commit", "-qm", "remote extra file", env=hook_env)
    git(root, "push", "-q", "origin", "main", "feature", env=hook_env)
    git(root, "switch", "-q", "main", env=hook_env)

    _run(root, hook_env, *LEFTHOOK, "install")
    directory = _invocations(root, hook_env)

    def push(*refspecs):
        previous = set(directory.glob("*.json"))
        result = _run(root, hook_env, "git", "push", "origin", *refspecs)
        return _new_invocation(directory, result, previous)

    # 1. Mixed commit & push (file deleted + existing file modified).
    git(root, "rm", "-q", "src/obsoleted.py", env=hook_env)
    keep.write_bytes(b"VALUE = 2\n")
    git(root, "add", "src/keep.py", env=hook_env)
    previous = set(directory.glob("*.json"))
    commit_mixed = _run(root, hook_env, "git", "commit", "-m", "delete and modify")
    index_binding = _new_invocation(directory, commit_mixed, previous)
    assert _artifact(index_binding, ".receipt")["status"] == "matched"
    push_mixed = push("main:main")
    mixed_receipt = _artifact(push_mixed, ".receipt")["receipts"][0]
    assert mixed_receipt["status"] == "matched"
    mixed_oid = git(root, "rev-parse", "HEAD", env=hook_env)
    assert git(remote, "rev-parse", "refs/heads/main", env=hook_env) == mixed_oid

    # 2. Pure-deletion commit & push (no modified/added live files).
    git(root, "rm", "-q", "src/pure_deleted.py", env=hook_env)
    previous = set(directory.glob("*.json"))
    commit_pure = _run(root, hook_env, "git", "commit", "-m", "pure deletion")
    pure_index = _new_invocation(directory, commit_pure, previous)
    assert _artifact(pure_index, ".receipt")["status"] == "matched"
    push_pure = push("main:main")
    pure_receipt = _artifact(push_pure, ".receipt")["receipts"][0]
    assert pure_receipt["status"] == "matched"
    pure_oid = git(root, "rev-parse", "HEAD", env=hook_env)
    assert git(remote, "rev-parse", "refs/heads/main", env=hook_env) == pure_oid

    # 3. Force-push replacing upstream branch that contains extra deleted files.
    git(root, "rm", "-q", "src/upstream_deleted.py", env=hook_env)
    keep.write_bytes(b"VALUE = 3\n")
    git(root, "add", "src/keep.py", env=hook_env)
    _run(root, hook_env, "git", "commit", "-m", "force update target")
    rebased_oid = git(root, "rev-parse", "HEAD", env=hook_env)
    push_force = push("+main:feature")
    force_plan = _artifact(push_force, ".plan")["plan"][0]
    assert force_plan["git"]["ref_action"] == "force_update"
    assert set(force_plan["git"]["deleted_paths"]) == {
        "src/deleted_upstream_mod.py",
        "src/obsoleted.py",
        "src/pure_deleted.py",
        "src/upstream_deleted.py",
    }
    force_receipt = _artifact(push_force, ".receipt")["receipts"][0]
    assert force_receipt["status"] == "matched"
    assert git(remote, "rev-parse", "refs/heads/feature", env=hook_env) == rebased_oid


def _create_test_venv(path, *pth_entries):
    venv.create(path, with_pip=False)
    if os.name == "nt":
        site_packages = path / "Lib" / "site-packages"
    else:
        candidates = sorted((path / "lib").glob("python*/site-packages"))
        assert candidates, f"site-packages missing under {path}"
        site_packages = candidates[0]
    if pth_entries:
        (site_packages / "engineering_ci_test.pth").write_text(
            "\n".join(str(entry) for entry in pth_entries) + "\n",
            encoding="utf-8",
        )
    return site_packages


def _install_stub_lefthook(venv_path, *, version="2.2.2"):
    site_packages = (
        venv_path / "Lib" / "site-packages"
        if os.name == "nt"
        else next((venv_path / "lib").glob("python*/site-packages"))
    )
    dist = site_packages / f"lefthook-{version}.dist-info"
    dist.mkdir(exist_ok=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: lefthook\nVersion: {version}\n",
        encoding="utf-8",
    )
    bin_dir = venv_path / ("Scripts" if os.name == "nt" else "bin")
    tool = bin_dir / "lefthook"
    tool.write_bytes(
        f'#!/bin/sh\nif [ "$1" = "version" ]; then printf "{version}\\n"; exit 0; fi\n'.encode()
        + b'printf "LEFTHOOK_BIN=%s\\n" "$0"\n'
        b'printf "CWD=%s\\n" "$(pwd -P)"\n'
        b'printf "UV_PROJECT_ENVIRONMENT=%s\\n" "${UV_PROJECT_ENVIRONMENT:-}"\n'
        b'printf "UV_PROJECT=%s\\n" "${UV_PROJECT:-}"\n'
        b'printf "UV_WORKING_DIR=%s\\n" "${UV_WORKING_DIR:-}"\n'
        b'printf "UV_CACHE_DIR=%s\\n" "${UV_CACHE_DIR:-}"\n'
        b'printf "ECI_BOUND_PYTHON=%s\\n" "${ECI_BOUND_PYTHON:-}"\n'
        b'printf "ECI_BOUND_LEFTHOOK=%s\\n" "${ECI_BOUND_LEFTHOOK:-}"\n'
        b'printf "PYTHONPATH=%s\\n" "${PYTHONPATH:-}"\n'
        b'if [ -n "${ECI_BOUND_PYTHON:-}" ] && [ -f "$ECI_BOUND_PYTHON" ]; then\n'
        b'  marker=$("$ECI_BOUND_PYTHON" -P -c "import engineering_ci; print(engineering_ci.MARKER)" </dev/null)\n'
        b'  printf "MARKER=%s\\n" "$marker"\n'
        b"fi\n"
        b'if [ "$2" = "pre-push" ]; then\n'
        b'  printf "STDIN=%s\\n" "$(cat)"\n'
        b"fi\n"
    )
    tool.chmod(0o755)
    return tool


def _clean_uv_env(hook_env, *, extra_path=None):
    env = {
        key: value
        for key, value in hook_env.items()
        if key.upper()
        not in {
            "UV_PROJECT",
            "UV_PROJECT_ENVIRONMENT",
            "UV_WORKING_DIR",
            "UV_CACHE_DIR",
            "UV_NO_CACHE",
            "UV_CONFIG_FILE",
            "UV_NO_CONFIG",
            "PYTHONPATH",
            "VIRTUAL_ENV",
            "UV_NO_SYNC",
            "UV_PYTHON_DOWNLOADS",
            "ECI_BOUND_PYTHON",
            "ECI_BOUND_LEFTHOOK",
            "ECI_BOUND_ENV",
            "ECI_BOUND_PROJECT",
            "ECI_BOUND_WORKTREE",
            "ECI_BOUND_WORKTREE_SH",
        }
    }
    if extra_path is not None:
        env["PATH"] = os.pathsep.join([str(extra_path), env.get("PATH", "")])
    return env


def test_lefthook_arguments_reuses_primary_venv_and_binds_linked_worktree_src(
    tmp_path, hook_env
):
    primary = tmp_path / "primary repo"
    linked = tmp_path / "linked worktree"
    _init(primary, hook_env)
    (primary / "src/engineering_ci/cli").mkdir(parents=True)
    (primary / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "primary"\n')
    (primary / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    (primary / "pyproject.toml").write_text(
        "[project]\nname='engineering-ci'\n", encoding="utf-8"
    )
    (primary / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    git(primary, "add", "--all", env=hook_env)
    git(primary, "commit", "-qm", "baseline", env=hook_env)
    primary_site = _create_test_venv(primary / ".venv")
    _install_stub_lefthook(primary / ".venv")

    git(primary, "worktree", "add", "-qb", "linked", str(linked), "HEAD", env=hook_env)
    (linked / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "linked"\n')

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_stub = bin_dir / "uv"
    uv_stub.write_bytes(
        b"#!/bin/sh\n"
        b'if [ "${1:-}" = "cache" ] && [ "${2:-}" = "dir" ]; then\n'
        b'  printf "/tmp/eci-stub-cache\\n"\n'
        b"  exit 0\n"
        b"fi\n"
        b'if [ "${1:-}" = "sync" ]; then\n'
        b'  if [ "${UV_STUB_FAIL_SYNC_CHECK:-}" = "1" ]; then\n'
        b'    printf "stub sync check failed (UV_PROJECT=%s)\\n" "${UV_PROJECT:-}" >&2\n'
        b"    exit 1\n"
        b"  fi\n"
        b"  exit 0\n"
        b"fi\n"
        b'printf "unexpected uv invocation in hook: %s\\n" "$*" >&2\n'
        b"exit 99\n"
    )
    uv_stub.chmod(0o755)
    rogue_lefthook = bin_dir / "lefthook"
    rogue_lefthook.write_bytes(
        b'#!/bin/sh\nprintf "rogue PATH lefthook executed\\n" >&2\nexit 98\n'
    )
    rogue_lefthook.chmod(0o755)
    base_env = _clean_uv_env(hook_env, extra_path=bin_dir)

    def invoke(cwd, env, *args, stdin_text=None):
        sh_bin = shutil.which("sh", path=env.get("PATH"))
        assert sh_bin, "POSIX sh executable not found in hook PATH"
        result = subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", *args],
            cwd=cwd,
            env=env,
            input=stdin_text,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, _diagnostic(result)
        return dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )

    # 1. Fresh linked worktree without .venv defaults to primary/.venv, binds linked/src, preserves pre-push stdin.
    push_stdin = "refs/heads/main aaaa refs/heads/main bbbb\n"
    fresh = invoke(
        linked,
        base_env,
        "run",
        "pre-push",
        "origin",
        "https://example.invalid/repo.git",
        stdin_text=push_stdin,
    )
    assert (
        Path(fresh["UV_PROJECT_ENVIRONMENT"]).resolve() == (primary / ".venv").resolve()
    )
    assert Path(fresh["PYTHONPATH"]).resolve() == (linked / "src").resolve()
    assert fresh["MARKER"] == "linked"
    assert fresh["STDIN"].startswith("ECI-PRE-PUSH:")
    assert push_stdin.strip() in fresh["STDIN"]
    assert not (linked / ".venv").exists()

    # 2. A leftover linked/.venv (even populated) is NOT silently preferred over the default unified primary/.venv.
    linked_site = _create_test_venv(linked / ".venv")
    _install_stub_lefthook(linked / ".venv")
    stale_leftover = invoke(linked, base_env, "run", "pre-commit")
    assert (
        Path(stale_leftover["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (primary / ".venv").resolve()
    )
    assert Path(stale_leftover["PYTHONPATH"]).resolve() == (linked / "src").resolve()
    assert stale_leftover["MARKER"] == "linked"

    # 3. Explicit UV_PROJECT_ENVIRONMENT=linked/.venv respects explicit isolated selection and binds linked/src.
    explicit_local = invoke(
        linked,
        {**base_env, "UV_PROJECT_ENVIRONMENT": str(linked / ".venv")},
        "run",
        "pre-commit",
    )
    assert (
        Path(explicit_local["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (linked / ".venv").resolve()
    )
    assert Path(explicit_local["PYTHONPATH"]).resolve() == (linked / "src").resolve()
    assert explicit_local["MARKER"] == "linked"

    # 4. Explicit non-primary shared UV_PROJECT_ENVIRONMENT still binds linked/src independently.
    external_venv = tmp_path / "external shared venv"
    _create_test_venv(external_venv)
    _install_stub_lefthook(external_venv)
    explicit_external = invoke(
        linked,
        {**base_env, "UV_PROJECT_ENVIRONMENT": str(external_venv)},
        "run",
        "pre-commit",
    )
    assert (
        Path(explicit_external["UV_PROJECT_ENVIRONMENT"]).resolve()
        == external_venv.resolve()
    )
    assert Path(explicit_external["PYTHONPATH"]).resolve() == (linked / "src").resolve()
    assert explicit_external["MARKER"] == "linked"

    # 5. Explicit UV_PROJECT keeps UV_PROJECT_ENVIRONMENT unset while still binding linked/src independently.
    explicit_project = invoke(
        linked, {**base_env, "UV_PROJECT": str(primary)}, "run", "pre-commit"
    )
    assert explicit_project["UV_PROJECT_ENVIRONMENT"] == ""
    assert Path(explicit_project["PYTHONPATH"]).resolve() == (linked / "src").resolve()

    # 6. Pre-existing PYTHONPATH is preserved behind linked/src using platform path separator.
    extra_py = str((tmp_path / "extra_py").resolve())
    with_pypath = invoke(
        linked, {**base_env, "PYTHONPATH": extra_py}, "run", "pre-commit"
    )
    entries = with_pypath["PYTHONPATH"].split(os.pathsep)
    assert Path(entries[0]).resolve() == (linked / "src").resolve()
    assert Path(entries[1]).resolve() == Path(extra_py).resolve()
    assert with_pypath["MARKER"] == "linked"

    # 7. --separate-git-dir layout: strict registered_worktree stays False without core.worktree,
    #    while shared_git_common_dir proves the weaker common-dir relation for CLI diagnostics;
    #    the shell wrapper only auto-resolves primary/.venv once core.worktree is explicitly configured.
    sep_git = tmp_path / "separate.git"
    sep_primary = tmp_path / "separate primary"
    sep_linked = tmp_path / "separate linked"
    _run(
        tmp_path,
        hook_env,
        "git",
        "init",
        "-q",
        "-b",
        "main",
        "--template=",
        "--separate-git-dir",
        str(sep_git),
        str(sep_primary),
    )
    git(sep_primary, "config", "user.email", "hooks@example.invalid", env=hook_env)
    git(sep_primary, "config", "user.name", "Separate Git Dir", env=hook_env)
    _copy_lefthook_command(sep_primary)
    (sep_primary / "src/engineering_ci/cli").mkdir(parents=True)
    (sep_primary / "src/engineering_ci/__init__.py").write_bytes(
        b'MARKER = "sep-primary"\n'
    )
    (sep_primary / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    (sep_primary / "pyproject.toml").write_text(
        "[project]\nname='engineering-ci'\n", encoding="utf-8"
    )
    (sep_primary / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    git(sep_primary, "add", "--all", env=hook_env)
    git(sep_primary, "commit", "-qm", "sep baseline", env=hook_env)
    _create_test_venv(sep_primary / ".venv")
    _install_stub_lefthook(sep_primary / ".venv")
    git(
        sep_primary,
        "worktree",
        "add",
        "-qb",
        "sep-wt",
        str(sep_linked),
        "HEAD",
        env=hook_env,
    )
    (sep_linked / "src/engineering_ci/__init__.py").write_bytes(
        b'MARKER = "sep-linked"\n'
    )
    assert not git_source.registered_worktree(
        sep_primary.resolve(), sep_linked.resolve()
    )
    assert git_source.shared_git_common_dir(sep_primary.resolve(), sep_linked.resolve())
    assert git_source.registered_worktree(primary.resolve(), linked.resolve())
    # Without core.worktree, Git stores no back-pointer from sep.git to sep_primary,
    # so managed ECI Hook refuses ambiguously unresolvable linked worktrees (even when
    # a leftover local .venv exists) until UV_PROJECT_ENVIRONMENT or core.worktree is set.
    sh_bin_sep = shutil.which("sh", path=base_env.get("PATH"))
    assert sh_bin_sep
    _create_test_venv(sep_linked / ".venv")
    _install_stub_lefthook(sep_linked / ".venv")
    sep_ambiguous = subprocess.run(
        [sh_bin_sep, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=sep_linked,
        env=base_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert sep_ambiguous.returncode == 2
    assert (
        "cannot resolve the primary checkout for linked worktree"
        in sep_ambiguous.stderr
    )
    assert not sep_ambiguous.stdout
    # Explicit UV_PROJECT_ENVIRONMENT succeeds cleanly on the unconfigured --separate-git-dir layout.
    sep_explicit = invoke(
        sep_linked,
        {**base_env, "UV_PROJECT_ENVIRONMENT": str(sep_linked / ".venv")},
        "run",
        "pre-commit",
    )
    assert (
        Path(sep_explicit["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (sep_linked / ".venv").resolve()
    )
    assert Path(sep_explicit["PYTHONPATH"]).resolve() == (sep_linked / "src").resolve()
    assert sep_explicit["MARKER"] == "sep-linked"
    shutil.rmtree(sep_linked / ".venv")
    # With core.worktree configured on sep.git, the primary checkout .venv resolves automatically.
    _run(
        tmp_path,
        hook_env,
        "git",
        f"--git-dir={sep_git}",
        "config",
        "core.worktree",
        str(sep_primary),
    )
    sep_out = invoke(sep_linked, base_env, "run", "pre-commit")
    assert (
        Path(sep_out["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (sep_primary / ".venv").resolve()
    )
    assert Path(sep_out["PYTHONPATH"]).resolve() == (sep_linked / "src").resolve()
    assert sep_out["MARKER"] == "sep-linked"

    # 8. Bare repo linked worktree refuses implicit local .venv in managed ECI checkouts
    #    until UV_PROJECT_ENVIRONMENT is explicitly selected.
    bare_repo = tmp_path / "bare.git"
    bare_wt = tmp_path / "bare linked"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(bare_repo), env=hook_env)
    git(primary, "push", "-q", str(bare_repo), "main", env=hook_env)
    git(
        bare_repo,
        "worktree",
        "add",
        "-qb",
        "bare-wt",
        str(bare_wt),
        "main",
        env=hook_env,
    )
    _create_test_venv(bare_wt / ".venv")
    _install_stub_lefthook(bare_wt / ".venv")
    bare_ambiguous = subprocess.run(
        [sh_bin_sep, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=bare_wt,
        env=base_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert bare_ambiguous.returncode == 2
    assert (
        "cannot resolve the primary checkout for linked worktree"
        in bare_ambiguous.stderr
    )
    assert not bare_ambiguous.stdout
    bare_explicit = invoke(
        bare_wt,
        {**base_env, "UV_PROJECT_ENVIRONMENT": str(bare_wt / ".venv")},
        "run",
        "pre-commit",
    )
    assert (
        Path(bare_explicit["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (bare_wt / ".venv").resolve()
    )
    assert Path(bare_explicit["PYTHONPATH"]).resolve() == (bare_wt / "src").resolve()

    # 9. Consumer linked worktree (no src/engineering_ci/cli) defaults to primary/.venv without setting PYTHONPATH.
    consumer = tmp_path / "consumer primary"
    consumer_linked = tmp_path / "consumer linked"
    _init(consumer, hook_env)
    (consumer / "app.py").write_bytes(b"VALUE = 1\n")
    git(consumer, "add", "--all", env=hook_env)
    git(consumer, "commit", "-qm", "consumer baseline", env=hook_env)
    _create_test_venv(consumer / ".venv", primary / "src")
    _install_stub_lefthook(consumer / ".venv")
    git(
        consumer,
        "worktree",
        "add",
        "-qb",
        "consumer-wt",
        str(consumer_linked),
        "HEAD",
        env=hook_env,
    )
    consumer_out = invoke(consumer_linked, base_env, "run", "pre-commit")
    assert (
        Path(consumer_out["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (consumer / ".venv").resolve()
    )
    assert consumer_out["PYTHONPATH"] == ""
    assert consumer_out["MARKER"] == "primary"

    # 10. Runtime check & diagnostic report the active project's uv.lock (respecting explicit UV_PROJECT).
    (linked / "pyproject.toml").write_text(
        "[project]\nname='linked-cwd'\n", encoding="utf-8"
    )
    (linked / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    managed_project = tmp_path / "explicit managed project"
    managed_project.mkdir()
    (managed_project / "pyproject.toml").write_text(
        "[project]\nname='managed-project'\n", encoding="utf-8"
    )
    (managed_project / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    sh_bin = shutil.which("sh", path=base_env.get("PATH"))
    assert sh_bin
    for env_override, expected_lock, expected_env in (
        ({}, linked / "uv.lock", primary / ".venv"),
        (
            {"UV_PROJECT": str(managed_project)},
            managed_project / "uv.lock",
            managed_project / ".venv",
        ),
        (
            {
                "UV_PROJECT": str(managed_project),
                "UV_PROJECT_ENVIRONMENT": str(external_venv),
            },
            managed_project / "uv.lock",
            external_venv,
        ),
    ):
        failed = subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=linked,
            env={**base_env, **env_override, "UV_STUB_FAIL_SYNC_CHECK": "1"},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert failed.returncode == 1
        diag_line = next(
            line
            for line in failed.stderr.splitlines()
            if line.startswith("engineering-ci hook: ")
        )
        lock_and_env = diag_line.split("does not satisfy ", 1)[1]
        reported_lock, reported_env = lock_and_env.rsplit(": ", 1)
        assert Path(reported_lock).resolve() == expected_lock.resolve()
        assert Path(reported_env).resolve() == expected_env.resolve()
        expected_no_install = (
            expected_lock.parent / "src/engineering_ci/cli/__init__.py"
        ).is_file()
        failed_lines = failed.stderr.splitlines()
        assert (
            "  uv sync --locked --no-install-project --inexact --group dev"
            in failed_lines
        ) is expected_no_install
        assert (
            "  UV_PROJECT_ENVIRONMENT=<path> uv sync --locked"
            " --no-install-project --group dev" in failed_lines
        ) is expected_no_install

    consumer_override = subprocess.run(
        [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=consumer_linked,
        env={
            **base_env,
            "UV_PROJECT": str(linked),
            "UV_STUB_FAIL_SYNC_CHECK": "1",
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert consumer_override.returncode == 1
    override_lines = consumer_override.stderr.splitlines()
    override_diag = next(
        line
        for line in consumer_override.stderr.splitlines()
        if line.startswith("engineering-ci hook: ")
    )
    override_lock, _ = override_diag.split("does not satisfy ", 1)[1].rsplit(": ", 1)
    assert Path(override_lock).resolve() == (linked / "uv.lock").resolve()
    assert (
        "  uv sync --locked --no-install-project --inexact --group dev"
        in override_lines
    )
    assert (
        "  UV_PROJECT_ENVIRONMENT=<path> uv sync --locked"
        " --no-install-project --group dev" in override_lines
    )

    # 11. F12 cross-repo scope: inherited ECI session vars propagate across `cd` into independent consumer repos
    #     until explicitly cleared or re-targeted (matching guides/common-tasks.md).
    inherited_in_consumer = invoke(
        consumer_linked,
        {
            **base_env,
            "UV_PROJECT_ENVIRONMENT": str(primary / ".venv"),
            "PYTHONPATH": str(linked / "src"),
        },
        "run",
        "pre-commit",
    )
    assert (
        Path(inherited_in_consumer["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (primary / ".venv").resolve()
    )
    assert (
        Path(inherited_in_consumer["PYTHONPATH"]).resolve()
        == (linked / "src").resolve()
    )
    assert inherited_in_consumer["MARKER"] == "linked"
    cleared_in_consumer = invoke(consumer_linked, base_env, "run", "pre-commit")
    assert (
        Path(cleared_in_consumer["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (consumer / ".venv").resolve()
    )
    assert cleared_in_consumer["PYTHONPATH"] == ""
    assert cleared_in_consumer["MARKER"] == "primary"

    # 12. Shared Hook composition check refuses dormant editable metadata and active .pth bindings pre-uv/lefthook.
    dormant_dist = primary_site / "engineering_ci-0.7.0.dist-info"
    dormant_dist.mkdir()
    (dormant_dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: engineering-ci\nVersion: 0.7.0\n",
        encoding="utf-8",
    )
    (dormant_dist / "direct_url.json").write_text(
        json.dumps(
            {
                "url": (tmp_path / "deleted-worktree").as_uri(),
                "dir_info": {"editable": True},
            }
        ),
        encoding="utf-8",
    )
    dormant_refused = subprocess.run(
        [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=linked,
        env=base_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert dormant_refused.returncode == 1
    assert "still has engineering-ci installed" in dormant_refused.stderr
    assert "uv pip uninstall --python" in dormant_refused.stderr
    assert not dormant_refused.stdout
    assert dormant_dist.is_dir()
    shutil.rmtree(dormant_dist)

    active_pth = primary_site / "engineering_ci_legacy.pth"
    active_pth.write_text(f"{primary / 'src'}\n", encoding="utf-8")
    pth_refused = subprocess.run(
        [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=linked,
        env=base_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert pth_refused.returncode == 1
    assert "already binds engineering_ci" in pth_refused.stderr
    assert "uv pip uninstall --python" in pth_refused.stderr
    assert not pth_refused.stdout
    assert active_pth.is_file()
    active_pth.unlink()

    restored = invoke(linked, base_env, "run", "pre-commit")
    assert restored["MARKER"] == "linked"
    assert linked_site.is_dir()

    # 13. F06/E2-R: Hook resolves UV_PROJECT via upward pyproject.toml discovery and
    #     relative UV_PROJECT_ENVIRONMENT against the discovered project root (matching uv),
    #     never silently skipping composition checks or allowing invalid UV_PROJECT targets.
    active_pth.write_text(f"{primary / 'src'}\n", encoding="utf-8")
    for override_label, override_env in (
        (
            "relative-env",
            {
                **base_env,
                "UV_PROJECT": str(primary),
                "UV_PROJECT_ENVIRONMENT": ".venv",
            },
        ),
        (
            "project-subdir",
            {**base_env, "UV_PROJECT": str(primary / "src")},
        ),
        (
            "project-subdir-relative-env",
            {
                **base_env,
                "UV_PROJECT": str(primary / "src"),
                "UV_PROJECT_ENVIRONMENT": ".venv",
            },
        ),
    ):
        refused_override = subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=linked,
            env=override_env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert refused_override.returncode == 1, (
            override_label,
            refused_override.stdout,
            refused_override.stderr,
        )
        assert "already binds engineering_ci" in refused_override.stderr
        assert not refused_override.stdout
    active_pth.unlink()

    clean_rel = invoke(
        linked,
        {
            **base_env,
            "UV_PROJECT": str(primary),
            "UV_PROJECT_ENVIRONMENT": ".venv",
        },
        "run",
        "pre-commit",
    )
    assert (
        Path(clean_rel["UV_PROJECT_ENVIRONMENT"]).resolve()
        == (primary / ".venv").resolve()
    )
    assert clean_rel["MARKER"] == "linked"

    clean_subdir = invoke(
        linked,
        {**base_env, "UV_PROJECT": str(primary / "src")},
        "run",
        "pre-commit",
    )
    assert clean_subdir["UV_PROJECT_ENVIRONMENT"] == ""
    assert Path(clean_subdir["PYTHONPATH"]).resolve() == (linked / "src").resolve()

    non_project_dir = tmp_path / "no-pyproject-dir"
    non_project_dir.mkdir()
    for invalid_env, expected_diag in (
        (
            {**base_env, "UV_PROJECT": str(tmp_path / "missing-project")},
            "does not exist",
        ),
        (
            {**base_env, "UV_PROJECT": str(non_project_dir)},
            "does not resolve to a uv project",
        ),
        (
            {
                **base_env,
                "UV_PROJECT_ENVIRONMENT": str(tmp_path / "missing-hook-venv"),
            },
            "is missing or does not satisfy",
        ),
    ):
        invalid_res = subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=linked,
            env=invalid_env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert invalid_res.returncode == 1, (
            expected_diag,
            invalid_res.stdout,
            invalid_res.stderr,
        )
        assert expected_diag in invalid_res.stderr
        assert not invalid_res.stdout

    # 14. F06/E2-R direct binding: ignores inherited UV_WORKING_DIR/UV_CACHE_DIR,
    #     binds the exact venv lefthook binary, and refuses missing venv lefthook
    #     without falling back to a rogue PATH lefthook.
    other_working_dir = tmp_path / "other working dir"
    other_working_dir.mkdir()
    direct_out = invoke(
        linked,
        {
            **base_env,
            "UV_WORKING_DIR": str(other_working_dir),
            "UV_CACHE_DIR": str(tmp_path / "inherited-cache"),
        },
        "run",
        "pre-commit",
    )
    assert direct_out["UV_WORKING_DIR"] == ""
    assert direct_out["UV_CACHE_DIR"] == ""
    assert (
        Path(direct_out["ECI_BOUND_LEFTHOOK"])
        .resolve()
        .is_relative_to((primary / ".venv").resolve())
    )
    assert (
        Path(direct_out["ECI_BOUND_PYTHON"])
        .resolve()
        .is_relative_to((primary / ".venv").resolve())
    )
    assert direct_out["MARKER"] == "linked"
    assert not (other_working_dir / ".venv").exists()

    no_lh_venv = tmp_path / "no-lefthook-venv"
    _create_test_venv(no_lh_venv)
    missing_lh = subprocess.run(
        [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
        cwd=linked,
        env={**base_env, "UV_PROJECT_ENVIRONMENT": str(no_lh_venv)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert missing_lh.returncode == 1
    assert "lefthook is not available" in missing_lh.stderr
    assert "rogue PATH lefthook" not in missing_lh.stderr
    assert not missing_lh.stdout

    # 15. R2a: Managed ECI checkout refuses missing uv.lock without launching lefthook,
    #     while an independent unlocked consumer repository keeps its unlocked path.
    saved_lock = (linked / "uv.lock").read_bytes()
    (linked / "uv.lock").unlink()
    try:
        missing_lock_eci = subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=linked,
            env=base_env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
        assert missing_lock_eci.returncode == 1
        assert (
            "project metadata (pyproject.toml and uv.lock) is missing"
            in missing_lock_eci.stderr
        )
        assert not missing_lock_eci.stdout
    finally:
        (linked / "uv.lock").write_bytes(saved_lock)
    unlocked_consumer = invoke(consumer_linked, base_env, "run", "pre-commit")
    assert unlocked_consumer["MARKER"] == "primary"


def test_hook_python_version_compatibility_uses_native_uv_not_grep_equality(
    tmp_path, hook_env
):
    """R1: Independent consumer requires-python ranges use native uv check, not grep equality."""
    consumer = tmp_path / "consumer-range"
    _init(consumer, hook_env)
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "consumer-range"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n'
        "dependencies = []\n",
        encoding="utf-8",
    )
    clean_env = _clean_uv_env(hook_env)
    _run(consumer, clean_env, "uv", "lock", "--offline")
    lock_before = (consumer / "uv.lock").read_bytes()
    _create_test_venv(consumer / ".venv")
    sh_bin = shutil.which("sh", path=clean_env.get("PATH"))
    assert sh_bin, "POSIX sh executable not found"
    compatible = _run(
        consumer,
        clean_env,
        sh_bin,
        "-c",
        (
            ". scripts/eci-env.sh && eci_entry_resolve hook && "
            "_eci_validate_interpreter && _eci_sync_check hook && printf 'COMPAT_OK\\n'"
        ),
    )
    assert "COMPAT_OK" in compatible.stdout
    assert (consumer / "uv.lock").read_bytes() == lock_before

    # Incompatible requires-python ("<3.13" on Python 3.14) is rejected natively by uv sync --check
    # without altering uv.lock or creating another environment.
    (consumer / "pyproject.toml").write_text(
        '[project]\nname = "consumer-range"\nversion = "0.1.0"\n'
        'requires-python = "<3.13"\n'
        "dependencies = []\n",
        encoding="utf-8",
    )
    incompatible = subprocess.run(
        [
            sh_bin,
            "-c",
            (
                ". scripts/eci-env.sh && eci_entry_resolve hook && "
                "_eci_validate_interpreter && _eci_sync_check hook && printf 'SHOULD_NOT_RUN\\n'"
            ),
        ],
        cwd=consumer,
        env=clean_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert incompatible.returncode != 0
    assert "SHOULD_NOT_RUN" not in incompatible.stdout
    assert (consumer / "uv.lock").read_bytes() == lock_before


def test_hook_managed_checkout_pins_project_root_against_parent_project(
    tmp_path, hook_env
):
    """R2a-R: Managed ECI checkout never silently falls back to a parent project's lock."""
    parent = tmp_path / "parent-project"
    parent.mkdir()
    (parent / "pyproject.toml").write_text(
        '[project]\nname = "parent-project"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = []\n',
        encoding="utf-8",
    )
    (parent / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    _create_test_venv(parent / ".venv")
    parent_marker = tmp_path / "parent-tool-ran.flag"
    _install_stub_lefthook(parent / ".venv")
    parent_lh = (
        parent / ".venv" / ("Scripts" if os.name == "nt" else "bin") / "lefthook"
    )
    parent_lh.write_bytes(
        b'#!/bin/sh\nif [ "$1" = "version" ]; then printf "2.2.2\\n"; exit 0; fi\n'
        + f'printf "parent\\n" > "{parent_marker.as_posix()}"\n'.encode()
        + b'printf "PROJECT=%s\\n" "$ECI_PROJECT_ROOT"\n'
        b'printf "TOOL=parent\\n"\n'
    )
    parent_lh.chmod(0o755)

    child_eci = parent / "nested-eci"
    _init(child_eci, hook_env)
    (child_eci / ".eci-source").write_text("engineering-ci\n", encoding="utf-8")
    (child_eci / "src/engineering_ci/cli").mkdir(parents=True)
    (child_eci / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "child"\n')
    (child_eci / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    child_pyproject = '[project]\nname = "engineering-ci"\nversion = "0.1.0"\n'
    child_lock = 'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n'
    (child_eci / "pyproject.toml").write_text(child_pyproject, encoding="utf-8")
    (child_eci / "uv.lock").write_text(child_lock, encoding="utf-8")
    _create_test_venv(child_eci / ".venv")
    child_marker = tmp_path / "child-tool-ran.flag"
    _install_stub_lefthook(child_eci / ".venv")
    child_lh = (
        child_eci / ".venv" / ("Scripts" if os.name == "nt" else "bin") / "lefthook"
    )
    child_lh.write_bytes(
        b'#!/bin/sh\nif [ "$1" = "version" ]; then printf "2.2.2\\n"; exit 0; fi\n'
        + f'printf "child\\n" > "{child_marker.as_posix()}"\n'.encode()
        + b'printf "TOOL=child\\n"\n'
    )
    child_lh.chmod(0o755)

    child_consumer = parent / "nested-consumer"
    _init(child_consumer, hook_env)
    (child_consumer / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    uv_stub = bin_dir / "uv"
    uv_stub.write_bytes(
        b"#!/bin/sh\n"
        b'if [ "$1" = "cache" ] && [ "$2" = "dir" ]; then printf "/tmp/eci-stub-cache\\n"; exit 0; fi\n'
        b'if [ "$1" = "sync" ]; then exit 0; fi\n'
        b"exit 99\n"
    )
    uv_stub.chmod(0o755)
    base_env = _clean_uv_env(hook_env, extra_path=bin_dir)
    sh_bin = shutil.which("sh", path=base_env.get("PATH"))
    assert sh_bin

    def run_hook(cwd, extra_env=None):
        parent_marker.unlink(missing_ok=True)
        child_marker.unlink(missing_ok=True)
        env = {**base_env, **(extra_env or {})}
        return subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=cwd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )

    # 1. Managed ECI with both pyproject.toml and uv.lock succeeds using its own root.
    ok = run_hook(child_eci)
    assert ok.returncode == 0, _diagnostic(ok)
    assert child_marker.exists() and not parent_marker.exists()

    # 2-4. Missing manifest only, missing lock only, and missing both all refuse without
    #      falling back to the parent project or launching any tool.
    for remove_manifest, remove_lock in ((True, False), (False, True), (True, True)):
        if remove_manifest:
            (child_eci / "pyproject.toml").unlink(missing_ok=True)
        if remove_lock:
            (child_eci / "uv.lock").unlink(missing_ok=True)
        refused = run_hook(child_eci)
        assert refused.returncode == 1, (
            remove_manifest,
            remove_lock,
            _diagnostic(refused),
        )
        assert (
            "project metadata (pyproject.toml and uv.lock) is missing" in refused.stderr
        )
        assert not child_marker.exists() and not parent_marker.exists()
        (child_eci / "pyproject.toml").write_text(child_pyproject, encoding="utf-8")
        (child_eci / "uv.lock").write_text(child_lock, encoding="utf-8")

    # 5. An explicit dependency project keeps the candidate Source binding.
    explicit_parent = run_hook(child_eci, {"UV_PROJECT": str(parent)})
    assert explicit_parent.returncode == 0, _diagnostic(explicit_parent)
    assert parent_marker.exists() and not child_marker.exists()
    (child_eci / "pyproject.toml").unlink()
    broken_source = run_hook(child_eci, {"UV_PROJECT": str(parent)})
    assert broken_source.returncode == 1, _diagnostic(broken_source)
    assert "missing required pyproject.toml" in broken_source.stderr
    assert not child_marker.exists() and not parent_marker.exists()

    # 6. Independent consumer checkout preserves upward parent project discovery.
    consumer_res = run_hook(child_consumer)
    assert consumer_res.returncode == 0, _diagnostic(consumer_res)
    assert parent_marker.exists() and not child_marker.exists()

    # 7. A real independent project can contain src/engineering_ci without
    # requiring ECI's lock or composition checks.
    (child_consumer / "pyproject.toml").write_text(
        '[project]\nname = "independent-project"\n', encoding="utf-8"
    )
    (child_consumer / "src" / "engineering_ci" / "__init__.py").touch()
    same_name = run_hook(
        child_consumer, {"UV_PROJECT_ENVIRONMENT": str(parent / ".venv")}
    )
    assert same_name.returncode == 0, _diagnostic(same_name)
    assert parent_marker.exists() and not child_marker.exists()


def test_hook_exec_rebinds_on_same_worktree_env_switch_and_incomplete_binding(
    tmp_path, hook_env
):
    """F01: Same-worktree env switch or incomplete binding never reuses stale Hook tools."""
    repo = tmp_path / "repo"
    _init(repo, hook_env)
    (repo / "src/engineering_ci/cli").mkdir(parents=True)
    (repo / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "repo"\n')
    (repo / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )

    venv_a = tmp_path / "venv-a"
    venv_b = tmp_path / "venv-b"
    venv_broken = tmp_path / "venv-broken"
    _create_test_venv(venv_a)
    _create_test_venv(venv_b)
    _install_stub_lefthook(venv_a)
    _install_stub_lefthook(venv_b)
    venv_broken.mkdir()

    sync_log = tmp_path / "uv-sync.log"
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    uv_stub = bin_dir / "uv"
    uv_stub.write_bytes(
        b"#!/bin/sh\n"
        b'if [ "$1" = "cache" ] && [ "$2" = "dir" ]; then printf "/tmp/eci-stub-cache\\n"; exit 0; fi\n'
        + f'if [ "$1" = "sync" ]; then printf "sync\\n" >> "{sync_log.as_posix()}"; exit 0; fi\n'.encode()
        + b"exit 99\n"
    )
    uv_stub.chmod(0o755)
    base_env = _clean_uv_env(hook_env, extra_path=bin_dir)
    sh_bin = shutil.which("sh", path=base_env.get("PATH"))
    assert sh_bin

    def run_sh(script, extra_env=None):
        sync_log.unlink(missing_ok=True)
        return subprocess.run(
            [sh_bin, "-c", script],
            cwd=repo,
            env={**base_env, **(extra_env or {})},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )

    # 1. Normal internal Hook reuse: _configure_worktree_uv_env runs once; eci-hook-exec.sh
    #    reuses venv-a directly with zero additional uv sync checks.
    reused = run_sh(
        ". scripts/eci-env.sh && _configure_worktree_uv_env && "
        'sh scripts/eci-hook-exec.sh python -P -c "import pathlib, sys; print(pathlib.Path(sys.prefix).resolve())"',
        {"UV_PROJECT_ENVIRONMENT": str(venv_a)},
    )
    assert reused.returncode == 0, _diagnostic(reused)
    assert Path(reused.stdout.strip()).resolve() == venv_a.resolve()
    assert len(sync_log.read_text(encoding="utf-8").splitlines()) == 1

    # 2. Same worktree, inheriting A's full ECI_BOUND_* while explicitly selecting B:
    #    must re-run preflight and execute with venv-b (never stale venv-a).
    switched = run_sh(
        ". scripts/eci-env.sh && _configure_worktree_uv_env && "
        f'UV_PROJECT_ENVIRONMENT="{venv_b.as_posix()}" '
        'sh scripts/eci-hook-exec.sh python -P -c "import pathlib, sys; print(pathlib.Path(sys.prefix).resolve())"',
        {"UV_PROJECT_ENVIRONMENT": str(venv_a)},
    )
    assert switched.returncode == 0, _diagnostic(switched)
    assert Path(switched.stdout.strip()).resolve() == venv_b.resolve()
    assert len(sync_log.read_text(encoding="utf-8").splitlines()) == 2

    # 3. Same worktree, inheriting A while explicitly selecting broken/unready env:
    #    preflight must fail before starting any tool.
    marker = tmp_path / "broken-ran.flag"
    broken = run_sh(
        ". scripts/eci-env.sh && _configure_worktree_uv_env && "
        f'UV_PROJECT_ENVIRONMENT="{venv_broken.as_posix()}" '
        f'sh scripts/eci-hook-exec.sh python -P -c "from pathlib import Path; Path({str(marker)!r}).touch()"',
        {"UV_PROJECT_ENVIRONMENT": str(venv_a)},
    )
    assert broken.returncode == 1, _diagnostic(broken)
    assert not marker.exists()

    # 4. Incomplete inherited binding (missing ECI_BOUND_HOOK_PREFLIGHT / ECI_BOUND_LEFTHOOK):
    #    must re-bind to the actual selected environment B.
    py_a = (
        venv_a
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    incomplete = run_sh(
        'sh scripts/eci-hook-exec.sh python -P -c "import pathlib, sys; print(pathlib.Path(sys.prefix).resolve())"',
        {
            "ECI_BOUND_WORKTREE_SH": repo.resolve().as_posix(),
            "ECI_BOUND_PYTHON": str(py_a),
            "UV_PROJECT_ENVIRONMENT": str(venv_b),
        },
    )
    assert incomplete.returncode == 0, _diagnostic(incomplete)
    assert Path(incomplete.stdout.strip()).resolve() == venv_b.resolve()
    assert len(sync_log.read_text(encoding="utf-8").splitlines()) == 1


def test_hook_refuses_deleted_candidate_module_without_fallback_to_primary(
    tmp_path, hook_env
):
    """F03 (Hook): Deleting candidate module files refuses preflight and strips stale primary src."""
    primary = tmp_path / "primary"
    linked = tmp_path / "linked"
    _init(primary, hook_env)
    (primary / "src/engineering_ci/cli").mkdir(parents=True)
    (primary / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "primary"\n')
    (primary / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    (primary / "src/engineering_ci/retired_helper.py").write_bytes(b"VALUE = 1\n")
    (primary / ".eci-source").write_text("engineering-ci\n", encoding="utf-8")
    (primary / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (primary / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    git(primary, "add", "--all", env=hook_env)
    git(primary, "commit", "-qm", "baseline", env=hook_env)
    git(
        primary,
        "worktree",
        "add",
        "-qb",
        "candidate-branch",
        str(linked),
        "HEAD",
        env=hook_env,
    )
    (linked / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "linked"\n')
    (linked / "src/engineering_ci/retired_helper.py").unlink()

    _create_test_venv(primary / ".venv")
    _install_stub_lefthook(primary / ".venv")
    launch_marker = tmp_path / "lefthook-launched.flag"
    lh_path = primary / ".venv" / ("Scripts" if os.name == "nt" else "bin") / "lefthook"
    lh_path.write_bytes(
        b'#!/bin/sh\nif [ "$1" = "version" ]; then printf "2.2.2\\n"; exit 0; fi\n'
        + f'printf "ran\\n" > "{launch_marker.as_posix()}"\n'.encode()
        + b'printf "PYTHONPATH=%s\\n" "${PYTHONPATH:-}"\n'
        + b'"$ECI_BOUND_PYTHON" -P -c "import importlib.util, pathlib, engineering_ci, external_support; '
        b"print('ORIGIN=' + str(pathlib.Path(engineering_ci.__file__).resolve())); "
        b"print('RETIRED=' + str(importlib.util.find_spec('engineering_ci.retired_helper') is not None)); "
        b"print('EXTERNAL=' + external_support.VALUE)\"\n"
    )
    lh_path.chmod(0o755)

    extra_py = tmp_path / "extra-consumer-lib"
    (extra_py / "engineering_ci").mkdir(parents=True)
    (extra_py / "external_support.py").write_text(
        "VALUE = 'external'\n", encoding="utf-8"
    )
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    uv_stub = bin_dir / "uv"
    uv_stub.write_bytes(
        b"#!/bin/sh\n"
        b'if [ "$1" = "cache" ] && [ "$2" = "dir" ]; then printf "/tmp/eci-stub-cache\\n"; exit 0; fi\n'
        b'if [ "$1" = "sync" ]; then exit 0; fi\n'
        b"exit 99\n"
    )
    uv_stub.chmod(0o755)
    base_env = _clean_uv_env(hook_env, extra_path=bin_dir)
    sh_bin = shutil.which("sh", path=base_env.get("PATH"))
    assert sh_bin

    stale_pypath = os.pathsep.join([str(primary / "src"), str(extra_py)])

    def run_hook():
        launch_marker.unlink(missing_ok=True)
        return subprocess.run(
            [sh_bin, "scripts/lefthook-arguments.sh", "run", "pre-commit"],
            cwd=linked,
            env={**base_env, "PYTHONPATH": stale_pypath},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )

    # 1. Healthy linked checkout strips stale primary/src, preserves extra_py,
    #    imports linked/src, and cannot fall back to primary's retired_helper.
    healthy = run_hook()
    assert healthy.returncode == 0, _diagnostic(healthy)
    assert launch_marker.exists()
    out = dict(
        line.split("=", 1) for line in healthy.stdout.splitlines() if "=" in line
    )
    assert (
        Path(out["ORIGIN"]).resolve()
        == (linked / "src/engineering_ci/__init__.py").resolve()
    )
    assert out["RETIRED"] == "False"
    assert out["EXTERNAL"] == "external"
    entries = [Path(item).resolve() for item in out["PYTHONPATH"].split(os.pathsep)]
    assert entries == [(linked / "src").resolve(), extra_py.resolve()]

    # The committed declaration still applies when the working copy loses it
    # and the candidate declares a new name.
    (linked / ".eci-source").unlink()
    manifest = linked / "pyproject.toml"
    original_manifest = manifest.read_bytes()
    manifest.write_bytes(
        original_manifest.replace(b'"engineering-ci"', b'"other-project"')
    )
    wrong_name = run_hook()
    assert wrong_name.returncode == 1, _diagnostic(wrong_name)
    assert "mismatched project.name" in wrong_name.stderr
    assert not launch_marker.exists()
    manifest.write_bytes(original_manifest)

    # 2. Deleting linked engineering_ci/__init__.py refuses before launching Lefthook.
    (linked / "src/engineering_ci/__init__.py").unlink()
    missing_pkg = run_hook()
    assert missing_pkg.returncode == 1, _diagnostic(missing_pkg)
    assert "candidate source binding" in missing_pkg.stderr
    assert not launch_marker.exists()
    (linked / "src/engineering_ci/__init__.py").write_bytes(b'MARKER = "linked"\n')

    # 3. Deleting linked engineering_ci/cli/__init__.py refuses before launching Lefthook.
    (linked / "src/engineering_ci/cli/__init__.py").unlink()
    missing_cli = run_hook()
    assert missing_cli.returncode == 1, _diagnostic(missing_cli)
    assert "candidate source binding" in missing_cli.stderr
    assert not launch_marker.exists()


def test_linked_worktree_hooks_succeed_without_local_venv_or_uv_env(tmp_path, hook_env):
    """Joint native uv acceptance: shared venv, candidate Hook & CLI/Verify, and dependency drift."""
    root = tmp_path / "primary"
    linked = tmp_path / "linked candidate"
    remote = tmp_path / "remote.git"
    base_yml = (ROOT / "lefthook.yml").read_text(encoding="utf-8")
    fast_verify_yml = (
        base_yml.split("\nverify:\n", 1)[0]
        + "\nverify:\n  jobs:\n    - name: smoke\n      run: printf 'verify-ok\\n'\n"
    )
    _init(root, hook_env, config=fast_verify_yml)
    for relative in (
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".eci-source",
        "README.md",
    ):
        (root / relative).write_bytes((ROOT / relative).read_bytes())
    shutil.copytree(
        ROOT / "src" / "engineering_ci",
        root / "src" / "engineering_ci",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        dirs_exist_ok=True,
    )
    (root / "src" / "engineering_ci" / "retired_helper.py").write_bytes(
        b'VALUE = "primary"\n'
    )
    shutil.copyfile(
        ROOT / "scripts" / "engineering-ci.sh",
        root / "scripts" / "engineering-ci.sh",
    )
    checks = ("whitespace",)
    (root / "ci-hygiene.toml").write_bytes(
        b'schema_version = 1\nchecks = ["whitespace"]\n'
    )
    _approve_profiles(
        root,
        INDEX_SELECTION
        + "\n[commit]\nselect_tests = false\n"
        + '\n[push]\nselect_tests = false\nnew_ref_baseline = "refs/heads/baseline"\n'
        + 'effective_profiles = ["push-topic.json"]\n',
        [
            ("ci-effective-profile.json", "index", "index", "HEAD", checks),
            ("push-topic.json", "push", "create", "refs/heads/topic", checks),
        ],
    )
    git(root, "add", "--all", env=hook_env)
    git(root, "commit", "-qm", "baseline", env=hook_env)
    git(root, "branch", "baseline", env=hook_env)
    git(root, "init", "--bare", "-q", "--template=", str(remote), env=hook_env)
    git(root, "remote", "add", "origin", str(remote), env=hook_env)

    # Sync a real native uv environment into primary/.venv (editable install pointing at primary/src).
    clean_env = _clean_uv_env(hook_env)
    sync_primary = subprocess.run(
        ["uv", "sync", "--locked", "--group", "dev", "--offline"],
        cwd=root,
        env=clean_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if sync_primary.returncode != 0:
        _run(root, clean_env, "uv", "sync", "--locked", "--group", "dev", timeout=120)
    _run(root, clean_env, *LEFTHOOK, "install")

    git(root, "worktree", "add", "-qb", "topic", str(linked), "baseline", env=clean_env)
    assert not (linked / ".venv").exists()
    git(linked, "rm", "-q", "src/engineering_ci/retired_helper.py", env=clean_env)

    # Make linked worktree's candidate CLI/Verify and Hook implementation distinguishable from primary.
    verify_py = linked / "src" / "engineering_ci" / "cli" / "verify.py"
    verify_text = verify_py.read_text(encoding="utf-8")
    verify_anchor = "Measure an explicit Lefthook verify invocation"
    assert verify_anchor in verify_text
    verify_exec_anchor = "def _verify(out):\n"
    assert verify_exec_anchor in verify_text
    verify_py.write_text(
        verify_text.replace(
            verify_anchor,
            f"CANDIDATE_VERIFY_LINKED_MARKER: {verify_anchor}",
            1,
        ).replace(
            verify_exec_anchor,
            verify_exec_anchor
            + '    print(f"CANDIDATE_VERIFY_SOURCE={Path(__file__).resolve()}", file=sys.stderr)\n',
            1,
        ),
        encoding="utf-8",
        newline="\n",
    )
    assert "CANDIDATE_VERIFY_LINKED_MARKER" in verify_py.read_text(encoding="utf-8")

    hook_checks_py = linked / "src" / "engineering_ci" / "hook_checks.py"
    hc_text = hook_checks_py.read_text(encoding="utf-8")
    marker_anchor = "def print_result(outcome, invocation_ref):\n"
    assert marker_anchor in hc_text
    hook_checks_py.write_text(
        hc_text.replace(
            marker_anchor,
            marker_anchor
            + '    print(f"CANDIDATE_HOOK_SOURCE={Path(__file__).resolve()}", file=sys.stderr)\n',
            1,
        ),
        encoding="utf-8",
        newline="\n",
    )
    git(
        linked,
        "add",
        "src/engineering_ci/cli/verify.py",
        "src/engineering_ci/hook_checks.py",
        env=clean_env,
    )

    directory = _invocations(linked, clean_env)
    primary_python = (
        root / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else root / ".venv" / "bin" / "python"
    )
    shared_only_env = {**clean_env, "UV_PROJECT_ENVIRONMENT": str(root / ".venv")}

    # 0. Pre-migration refusal on legacy editable primary/.venv:
    #    installed engineering-ci CLI still flags cross-worktree cwd, while
    #    Hook (`git commit`) and thin source entry refuse before executing.
    refused_legacy_cli = _run(
        linked,
        shared_only_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "engineering-ci",
        "verify",
        "--help",
        exit_code=2,
    )
    assert "is registered worktree" in refused_legacy_cli.stderr
    assert "refusing to execute another checkout's CLI" in refused_legacy_cli.stderr
    assert "PYTHONPATH=" in refused_legacy_cli.stderr

    refused_commit = _run(
        linked,
        clean_env,
        "git",
        "commit",
        "-m",
        "must refuse pre-migration hook",
        exit_code=1,
    )
    assert "already binds engineering_ci" in refused_commit.stderr
    assert "uv pip uninstall --python" in refused_commit.stderr
    assert not list(directory.glob("*.json")) if directory.exists() else True

    # F06/E2-R real uv refusal: relative UV_PROJECT_ENVIRONMENT and subdir UV_PROJECT
    # both resolve to primary/.venv and refuse before any hook invocation starts.
    for override_env in (
        {**clean_env, "UV_PROJECT": str(root), "UV_PROJECT_ENVIRONMENT": ".venv"},
        {**clean_env, "UV_PROJECT": str(root / "src")},
    ):
        refused_override_commit = _run(
            linked,
            override_env,
            "git",
            "commit",
            "-m",
            "must refuse pre-migration hook with explicit UV_PROJECT override",
            exit_code=1,
        )
        assert "already binds engineering_ci" in refused_override_commit.stderr
        assert not list(directory.glob("*.json")) if directory.exists() else True

    sh_bin = shutil.which("sh", path=clean_env.get("PATH"))
    assert sh_bin, "POSIX sh executable not found"
    refused_entry = _run(
        linked,
        clean_env,
        sh_bin,
        "scripts/engineering-ci.sh",
        "cli",
        "select",
        "--list",
        exit_code=1,
    )
    assert "already binds engineering_ci" in refused_entry.stderr
    assert "uv pip uninstall --python" in refused_entry.stderr

    # Explicit migration: uninstall editable engineering-ci, sync dependencies only.
    _run(
        root,
        clean_env,
        "uv",
        "pip",
        "uninstall",
        "--python",
        str(primary_python),
        "engineering-ci",
    )
    migrated_sync = subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            "--offline",
        ],
        cwd=root,
        env=clean_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if migrated_sync.returncode != 0:
        _run(
            root,
            clean_env,
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            timeout=120,
        )
    _run(
        root,
        clean_env,
        str(primary_python),
        "-I",
        "-c",
        (
            "import importlib.metadata as m, importlib.util; "
            "assert importlib.util.find_spec('engineering_ci') is None; "
            "assert not [d for d in m.distributions() if (d.name or '').lower() == 'engineering-ci']"
        ),
    )
    retired_missing = _run(
        linked,
        {**shared_only_env, "PYTHONPATH": str(linked / "src")},
        str(primary_python),
        "-P",
        "-c",
        "import engineering_ci.retired_helper",
        exit_code=1,
    )
    assert "ModuleNotFoundError" in retired_missing.stderr

    # F06/E2-R real uv post-migration positive check: relative UV_PROJECT_ENVIRONMENT,
    # subdir UV_PROJECT, and inherited UV_WORKING_DIR all bind primary/.venv (sys.prefix),
    # linked/src, exact bound lefthook, linked cwd, and no retired helper.
    other_working_dir = tmp_path / "other uv working dir"
    other_working_dir.mkdir()
    (other_working_dir / "pyproject.toml").write_text(
        '[project]\nname = "other-project"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    for override_env in (
        {**clean_env, "UV_PROJECT": str(root), "UV_PROJECT_ENVIRONMENT": ".venv"},
        {**clean_env, "UV_PROJECT": str(root / "src")},
        {
            **clean_env,
            "UV_WORKING_DIR": str(other_working_dir),
            "UV_CACHE_DIR": str(tmp_path / "inherited-uv-cache"),
            "UV_NO_CACHE": "1",
        },
    ):
        hook_probe = _run(
            linked,
            override_env,
            sh_bin,
            "-c",
            (
                ". scripts/eci-env.sh && _configure_worktree_uv_env && "
                '"$ECI_BOUND_PYTHON" -P -c '
                "'import importlib.util, json, os, pathlib, sys, engineering_ci; "
                "print(json.dumps({"
                '"prefix": str(pathlib.Path(sys.prefix).resolve()), '
                '"cwd": str(pathlib.Path.cwd().resolve()), '
                '"pkg": str(pathlib.Path(engineering_ci.__file__).resolve()), '
                '"lefthook": str(pathlib.Path(os.environ["ECI_BOUND_LEFTHOOK"]).resolve()), '
                '"uv_working_dir": os.environ.get("UV_WORKING_DIR"), '
                '"uv_cache_dir": os.environ.get("UV_CACHE_DIR"), '
                '"retired": importlib.util.find_spec("engineering_ci.retired_helper") is not None'
                "}))'"
            ),
        )
        probe_data = json.loads(hook_probe.stdout.strip().splitlines()[-1])
        assert Path(probe_data["prefix"]).resolve() == (root / ".venv").resolve()
        assert Path(probe_data["cwd"]).resolve() == linked.resolve()
        assert (
            Path(probe_data["pkg"]).resolve()
            == (linked / "src" / "engineering_ci" / "__init__.py").resolve()
        )
        assert (
            Path(probe_data["lefthook"])
            .resolve()
            .is_relative_to((root / ".venv").resolve())
        )
        assert probe_data["uv_working_dir"] is None
        assert probe_data["uv_cache_dir"] is None
        assert probe_data["retired"] is False
        assert not (other_working_dir / ".venv").exists()

    # 1. Real pre-commit & pre-push in linked worktree with NO local .venv and NO uv/PYTHONPATH overrides.
    expected_hook_source = str(hook_checks_py.resolve())
    commit = _run(linked, clean_env, "git", "commit", "-m", "candidate hook and verify")
    assert expected_hook_source in _diagnostic(commit)
    index = _new_invocation(directory, commit)
    assert _artifact(index, ".receipt")["status"] == "matched"
    assert not (linked / ".venv").exists()

    push = _run(linked, clean_env, "git", "push", "origin", "topic:topic")
    assert expected_hook_source in _diagnostic(push)
    binding = _new_invocation(directory, push, [index.invocation_path])
    assert _artifact(binding, ".receipt")["receipts"][0]["status"] == "matched"
    assert not (linked / ".venv").exists()

    # 2. Direct CLI / Verify against the SAME migrated shared primary/.venv.
    # Passing primary/src in PYTHONPATH from linked diagnoses the registered worktree mismatch.
    refused_cli = _run(
        linked,
        {**shared_only_env, "PYTHONPATH": str(root / "src")},
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--help",
        exit_code=2,
    )
    assert "is registered worktree" in refused_cli.stderr
    assert "refusing to execute another checkout's CLI" in refused_cli.stderr
    assert "PYTHONPATH=" in refused_cli.stderr

    # Distinct diagnostic wording when two checkouts share --git-common-dir without worktree registration.
    sep_git = tmp_path / "cli_sep.git"
    sep_primary = tmp_path / "cli_sep_primary"
    sep_linked = tmp_path / "cli_sep_linked"
    _run(
        tmp_path,
        hook_env,
        "git",
        "init",
        "-q",
        "-b",
        "main",
        "--template=",
        "--separate-git-dir",
        str(sep_git),
        str(sep_primary),
    )
    git(sep_primary, "config", "user.email", "hooks@example.invalid", env=hook_env)
    git(sep_primary, "config", "user.name", "Sep Guard Test", env=hook_env)
    (sep_primary / "src/engineering_ci/cli").mkdir(parents=True)
    (sep_primary / "src/engineering_ci/cli/__init__.py").write_bytes(b"")
    (sep_primary / "pyproject.toml").write_text(
        "[project]\nname='engineering-ci'\n", encoding="utf-8"
    )
    (sep_primary / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
        encoding="utf-8",
    )
    git(sep_primary, "add", "--all", env=hook_env)
    git(sep_primary, "commit", "-qm", "sep", env=hook_env)
    git(
        sep_primary,
        "worktree",
        "add",
        "-qb",
        "sep-wt",
        str(sep_linked),
        "HEAD",
        env=hook_env,
    )
    assert not git_source.registered_worktree(
        sep_primary.resolve(), sep_linked.resolve()
    )
    assert git_source.shared_git_common_dir(sep_primary.resolve(), sep_linked.resolve())
    guard_out = subprocess.run(
        [
            "python"
            if os.name != "nt"
            else str(root / ".venv" / "Scripts" / "python.exe"),
            "-P",
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from engineering_ci import cli, git_source; "
                "p, l = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(); "
                "assert not git_source.registered_worktree(p, l); "
                "assert git_source.shared_git_common_dir(p, l); "
                "print('COMMON_DIR_PROVEN')"
            ),
            str(sep_primary),
            str(sep_linked),
        ],
        cwd=linked,
        env={**clean_env, "PYTHONPATH": str(linked / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "COMMON_DIR_PROVEN" in guard_out.stdout
    # Directly verify cli._check_worktree_source_binding distinguishes shared_git_common_dir wording.
    orig_file = cli.__file__
    orig_cwd = Path.cwd()
    try:
        cli.__file__ = str(
            sep_primary / "src" / "engineering_ci" / "cli" / "__init__.py"
        )
        os.chdir(sep_linked)
        msg = cli._check_worktree_source_binding()
        assert msg is not None and "shares Git common directory" in msg
    finally:
        os.chdir(orig_cwd)
        cli.__file__ = orig_file

    # With PYTHONPATH bound to linked/src, both `engineering-ci` and `python -P -m engineering_ci.cli`
    # execute the actual linked candidate verify implementation and produce a real verify-timing.json receipt.
    shared_candidate_env = {**shared_only_env, "PYTHONPATH": str(linked / "src")}
    expected_verify_source = str(verify_py.resolve())
    verify_out_dir = linked / ".artifacts" / "verify-cli"
    direct_cli = _run(
        linked,
        shared_candidate_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--out",
        str(verify_out_dir),
    )
    assert expected_verify_source in direct_cli.stderr
    receipt_file = Path(direct_cli.stdout.strip().splitlines()[-1])
    assert receipt_file.name == "verify-timing.json" and receipt_file.is_file()
    assert json.loads(receipt_file.read_text(encoding="utf-8"))["native_exit_code"] == 0

    direct_module = _run(
        linked,
        shared_candidate_env,
        sh_bin,
        "scripts/engineering-ci.sh",
        "cli",
        "verify",
        "--help",
    )
    assert "CANDIDATE_VERIFY_LINKED_MARKER" in direct_module.stdout

    # Switching from one ECI worktree to another without updating PYTHONPATH refuses to execute stale src.
    linked_other = tmp_path / "linked other"
    git(
        root,
        "worktree",
        "add",
        "-qb",
        "linked-other-branch",
        str(linked_other),
        "HEAD",
        env=hook_env,
    )
    stale_switch = _run(
        linked_other,
        shared_candidate_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--help",
        exit_code=2,
    )
    assert "is registered worktree" in stale_switch.stderr
    assert str((linked_other / "src").resolve()) in stale_switch.stderr
    rebound_switch = _run(
        linked_other,
        {**shared_only_env, "PYTHONPATH": str(linked_other / "src")},
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--help",
    )
    assert "Verify" in rebound_switch.stdout or "--out" in rebound_switch.stdout

    # Without PYTHONPATH after migration, primary/.venv does not silently import primary's CLI.
    no_pythonpath_cli = _run(
        linked,
        shared_only_env,
        str(primary_python),
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--help",
        exit_code=1,
    )
    assert "No module named 'engineering_ci'" in no_pythonpath_cli.stderr

    # Primary checkout itself executes primary's unmodified CLI when bound to root/src.
    primary_cli = _run(
        root,
        {**clean_env, "PYTHONPATH": str(root / "src")},
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "verify",
        "--help",
    )
    assert "CANDIDATE_VERIFY_LINKED_MARKER" not in primary_cli.stdout

    # 3. Missing shared environment fails closed with accurate --inexact diagnostics and creates no empty .venv.
    missing_env = tmp_path / "missing_shared_venv"
    blocked_missing = _run(
        linked,
        {**clean_env, "UV_PROJECT_ENVIRONMENT": str(missing_env)},
        "git",
        "commit",
        "--allow-empty",
        "-m",
        "must fail with missing env",
        exit_code=1,
    )
    assert (
        "uv sync --locked --no-install-project --inexact --group dev"
        in blocked_missing.stderr
    )
    assert "--no-install-project --inexact --group dev" in blocked_missing.stderr
    assert not missing_env.exists()

    # 4. Lifecycle dependency check & --inexact semantics on the SAME native primary/.venv:
    #    (a) Missing unused dev tool (`ruff`) does NOT block a README/whitespace-only commit;
    #    (b) Missing runtime dependency (`protobuf`) IS blocked by native
    #        `uv sync --locked --check --no-install-project --no-dev --inexact --offline`;
    #    (c) Restoring with `uv sync --locked --no-install-project --inexact --group dev` preserves
    #        compatible superset packages WITHOUT reinstalling engineering-ci, then unblocks commit.
    _run(
        root,
        clean_env,
        "uv",
        "pip",
        "uninstall",
        "--python",
        str(primary_python),
        "ruff",
    )
    sample_note = linked / "README.md"
    sample_note.write_bytes(sample_note.read_bytes() + b"\nLinked worktree doc edit.\n")
    git(linked, "add", "README.md", env=clean_env)
    readme_commit = _run(
        linked, clean_env, "git", "commit", "-m", "readme allowed without ruff"
    )
    readme_binding = _new_invocation(
        directory, readme_commit, [index.invocation_path, binding.invocation_path]
    )
    assert _artifact(readme_binding, ".receipt")["status"] == "matched"
    assert not (linked / ".venv").exists()

    _run(
        root,
        clean_env,
        "uv",
        "pip",
        "uninstall",
        "--python",
        str(primary_python),
        "protobuf",
    )
    # Top-level import of engineering_ci from linked/src still succeeds when runtime `protobuf` is absent.
    _run(
        linked,
        shared_candidate_env,
        str(primary_python),
        "-P",
        "-c",
        "import engineering_ci",
    )
    sample_note.write_bytes(sample_note.read_bytes() + b"Needs runtime env.\n")
    git(linked, "add", "README.md", env=clean_env)
    blocked_runtime = _run(
        linked,
        clean_env,
        "git",
        "commit",
        "-m",
        "blocked by missing runtime dep",
        exit_code=1,
    )
    runtime_diag = _diagnostic(blocked_runtime)
    assert "protobuf" in runtime_diag
    assert "uv sync --locked --no-install-project --inexact --group dev" in runtime_diag
    assert "--no-install-project --inexact --group dev" in runtime_diag
    assert not (linked / ".venv").exists()

    # Drop a superset package marker into primary/.venv site-packages and restore via --no-install-project --inexact.
    site_packages = (
        root / ".venv" / "Lib" / "site-packages"
        if os.name == "nt"
        else next((root / ".venv" / "lib").glob("python*/site-packages"))
    )
    superset_dist = site_packages / "superset_branch_pkg-0.1.0.dist-info"
    superset_dist.mkdir()
    (superset_dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: superset-branch-pkg\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (superset_dist / "RECORD").write_text("", encoding="utf-8")

    resync = subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            "--offline",
        ],
        cwd=linked,
        env=shared_only_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if resync.returncode != 0:
        _run(
            linked,
            shared_only_env,
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            timeout=120,
        )

    def _assert_shared_venv_intact():
        assert superset_dist.is_dir()
        _run(
            root,
            clean_env,
            str(primary_python),
            "-I",
            "-c",
            (
                "import importlib.metadata as m, importlib.util; "
                "assert importlib.util.find_spec('engineering_ci') is None; "
                "assert not [d for d in m.distributions() if (d.name or '').lower() == 'engineering-ci']"
            ),
        )

    _assert_shared_venv_intact()

    # Documented non-hook commands from common-tasks.md / cli-reference.md in the linked worktree
    # run cleanly with `--no-sync` without installing engineering-ci or overwriting superset deps.
    for rel in (".dagger/pyproject.toml", ".dagger/uv.lock", "scripts/release.py"):
        dest = linked / rel
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes((ROOT / rel).read_bytes())

    lefthook_ver = _run(
        linked,
        shared_only_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "lefthook",
        "version",
    )
    assert "2.2.2" in lefthook_ver.stdout
    module_version = _run(
        linked,
        shared_candidate_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "engineering_ci.cli",
        "version",
        "show",
    )
    entry_version = _run(
        linked,
        clean_env,
        sh_bin,
        "scripts/engineering-ci.sh",
        "cli",
        "version",
        "show",
    )
    assert module_version.stdout.strip()
    assert module_version.stdout.strip() == entry_version.stdout.strip()
    _run(
        linked,
        shared_only_env,
        "uv",
        "run",
        "--locked",
        "--no-sync",
        "python",
        "scripts/release.py",
        "--help",
    )
    _assert_shared_venv_intact()

    admitted_drift = _run(
        linked, clean_env, "git", "commit", "-m", "admitted after inexact uv sync"
    )
    assert expected_hook_source in _diagnostic(admitted_drift)
    drift_binding = _new_invocation(
        directory,
        admitted_drift,
        [
            index.invocation_path,
            binding.invocation_path,
            readme_binding.invocation_path,
        ],
    )
    assert _artifact(drift_binding, ".receipt")["status"] == "matched"
    assert not (linked / ".venv").exists()

    # 5. F06/E2-R real native Hook counterexamples on the SAME migrated primary/.venv:
    #    (a) Inherited UV_WORKING_DIR=B + UV_CACHE_DIR + UV_NO_CACHE still runs real commit in linked
    #        against primary/.venv without creating B/.venv or linked/.venv;
    #    (b) Project uv.toml with no-cache=true is refused by the shared persistent cache contract;
    #    (c) Removing lefthook from primary/.venv while runtime deps stay satisfied (uv sync --check --no-dev exit 0)
    #        refuses commit without executing a rogue PATH lefthook marker; restoring dev deps unblocks commit.
    sample_note.write_bytes(sample_note.read_bytes() + b"Direct binding check.\n")
    git(linked, "add", "README.md", env=clean_env)
    override_commit = _run(
        linked,
        {
            **clean_env,
            "UV_WORKING_DIR": str(other_working_dir),
            "UV_CACHE_DIR": str(tmp_path / "rogue-cache-dir"),
            "UV_NO_CACHE": "1",
        },
        "git",
        "commit",
        "-m",
        "commit ignores inherited UV_WORKING_DIR and UV_CACHE_DIR",
    )
    assert expected_hook_source in _diagnostic(override_commit)
    override_binding = _new_invocation(
        directory,
        override_commit,
        [
            index.invocation_path,
            binding.invocation_path,
            readme_binding.invocation_path,
            drift_binding.invocation_path,
        ],
    )
    assert _artifact(override_binding, ".receipt")["status"] == "matched"
    assert not (other_working_dir / ".venv").exists()
    assert not (linked / ".venv").exists()

    sample_note.write_bytes(sample_note.read_bytes() + b"Cache policy check.\n")
    git(linked, "add", "README.md", env=clean_env)
    (linked / "uv.toml").write_text("no-cache = true\n", encoding="utf-8")
    try:
        nocache_commit = _run(
            linked,
            clean_env,
            "git",
            "commit",
            "-m",
            "blocked by persistent cache contract",
            exit_code=1,
        )
        assert "no stable cache directory" in nocache_commit.stderr
    finally:
        (linked / "uv.toml").unlink(missing_ok=True)

    _run(
        root,
        clean_env,
        "uv",
        "pip",
        "uninstall",
        "--python",
        str(primary_python),
        "lefthook",
    )
    # Confirm runtime-only check still exits 0 even though lefthook is absent.
    _run(
        linked,
        shared_only_env,
        "uv",
        "sync",
        "--project",
        str(linked),
        "--directory",
        str(linked),
        "--python",
        str(primary_python),
        "--no-python-downloads",
        "--locked",
        "--check",
        "--no-install-project",
        "--no-dev",
        "--inexact",
        "--offline",
    )
    rogue_bin = tmp_path / "rogue-path-bin"
    rogue_bin.mkdir()
    rogue_marker = tmp_path / "rogue-lefthook-ran.flag"
    rogue_lh = rogue_bin / "lefthook"
    rogue_lh.write_text(
        f'#!/bin/sh\nprintf "ran\\n" > "{rogue_marker.as_posix()}"\nexit 0\n',
        encoding="utf-8",
        newline="\n",
    )
    rogue_lh.chmod(0o755)
    if os.name == "nt":
        (rogue_bin / "lefthook.cmd").write_text(
            f'@echo ran>"{rogue_marker}"\r\n@exit /b 0\r\n', encoding="utf-8"
        )
    blocked_no_lh = _run(
        linked,
        {
            **clean_env,
            "PATH": os.pathsep.join([str(rogue_bin), clean_env.get("PATH", "")]),
        },
        "git",
        "commit",
        "-m",
        "must refuse missing bound lefthook",
        exit_code=1,
    )
    assert "lefthook is not available" in blocked_no_lh.stderr
    assert not rogue_marker.exists()

    restore_lh = subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            "--offline",
        ],
        cwd=linked,
        env=shared_only_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if restore_lh.returncode != 0:
        _run(
            linked,
            shared_only_env,
            "uv",
            "sync",
            "--locked",
            "--no-install-project",
            "--inexact",
            "--group",
            "dev",
            timeout=120,
        )
    restored_commit = _run(
        linked,
        clean_env,
        "git",
        "commit",
        "-m",
        "admitted after restoring bound lefthook",
    )
    assert expected_hook_source in _diagnostic(restored_commit)
    restored_binding = _new_invocation(
        directory,
        restored_commit,
        [
            index.invocation_path,
            binding.invocation_path,
            readme_binding.invocation_path,
            drift_binding.invocation_path,
            override_binding.invocation_path,
        ],
    )
    assert _artifact(restored_binding, ".receipt")["status"] == "matched"
    assert not (linked / ".venv").exists()
