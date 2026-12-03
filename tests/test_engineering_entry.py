"""Probe the thin local engineering-ci entry's environment contract."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_hooks import _git_sh_env, git, make_directory_link
from test_native_hooks import _clean_uv_env, _create_test_venv

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts" / "engineering-ci.sh"

UV_LOCK = """\
version = 1

[[package]]
name = "lefthook"
version = "2.2.2"

[[package]]
name = "pytest"
version = "9.0.3"

[[package]]
name = "pytest-reportlog"
version = "1.0.0"

[[package]]
name = "ruff"
version = "0.16.10"
"""

FAKE_TOOL = """\
#!/bin/sh
here=$(dirname "$0")
if [ -x "$here/python" ]; then py="$here/python"; else py="$here/python.exe"; fi
exec "$py" -c 'import json, os, pathlib, sys
if "--version" in sys.argv:
    print(sys.argv[1] + " " + sys.argv[2])
    raise SystemExit(0)
print(json.dumps({
    "tool": sys.argv[1],
    "prefix": sys.prefix,
    "cwd": str(pathlib.Path.cwd()),
    "argv": sys.argv[3:],
    "env": {
        "PYTHONPATH": os.environ.get("PYTHONPATH"),
        "UV_NO_SYNC": os.environ.get("UV_NO_SYNC"),
        "UV_PYTHON_DOWNLOADS": os.environ.get("UV_PYTHON_DOWNLOADS"),
        "UV_NO_DEV": os.environ.get("UV_NO_DEV"),
        "UV_NO_GROUP": os.environ.get("UV_NO_GROUP"),
        "UV_PYTHON": os.environ.get("UV_PYTHON"),
    },
}))
' "__TOOL__" "__VERSION__" "$@"
"""

FAKE_PYTEST = """\
import json
import os
import pathlib
import sys

__version__ = "__VERSION__"


def main(argv):
    if "--version" in argv:
        print(f"pytest {__version__}")
        return 0
    print(json.dumps({
        "tool": "pytest",
        "prefix": sys.prefix,
        "cwd": str(pathlib.Path.cwd()),
        "argv": argv,
        "env": {key: os.environ.get(key) for key in (
            "PYTHONPATH", "UV_NO_SYNC", "UV_PYTHON_DOWNLOADS",
            "UV_NO_DEV", "UV_NO_GROUP", "UV_PYTHON",
            "ECI_BOUND_PYTHON", "ECI_BOUND_LEFTHOOK", "ECI_BOUND_WORKTREE_SH",
        )},
    }))
    return 0
"""

FAKE_CLI = """\
import json
import os
import pathlib
import sys

import engineering_ci

print(json.dumps({
    "tool": "cli",
    "prefix": sys.prefix,
    "marker": engineering_ci.MARKER,
    "cwd": str(pathlib.Path.cwd()),
    "argv": sys.argv[1:],
    "bound_python": os.environ.get("ECI_BOUND_PYTHON"),
    "bound_lefthook": os.environ.get("ECI_BOUND_LEFTHOOK"),
    "uv_working_dir": os.environ.get("UV_WORKING_DIR"),
}))
"""

LEFTHOOK_STUB = """\
#!/bin/sh
if [ "$1" = "version" ]; then
  printf '2.2.2\\n'
  exit 0
fi
printf 'lefthook-argv=%s\\n' "$*"
"""

UV_STUB = """\
#!/bin/sh
if [ "$1" = "cache" ] && [ "$2" = "dir" ]; then
  if [ -n "${UV_STUB_CACHE_LOG:-}" ]; then
    printf 'cache %s\n' "$*" >> "$UV_STUB_CACHE_LOG"
  fi
  if [ "${UV_STUB_CACHE_UNSTABLE:-}" = "1" ]; then
    count=$(cat "${UV_STUB_CACHE_COUNTER:?}" 2>/dev/null || printf '0')
    count=$((count + 1))
    printf '%s\\n' "$count" > "${UV_STUB_CACHE_COUNTER:?}"
    printf '/tmp/eci-cache-%s\\n' "$count"
  else
    printf '%s\\n' "${UV_STUB_CACHE_DIR:-/tmp/eci-cache}"
  fi
  exit 0
fi
{
  printf 'args=%s\\n' "$*"
  printf 'UV_PROJECT_ENVIRONMENT=%s\\n' "${UV_PROJECT_ENVIRONMENT:-}"
  printf 'UV_PROJECT=%s\\n' "${UV_PROJECT:-}"
  printf 'UV_CACHE_DIR=%s\\n' "${UV_CACHE_DIR:-}"
  printf 'UV_NO_CACHE=%s\\n' "${UV_NO_CACHE:-}"
  printf 'UV_NO_DEV=%s\\n' "${UV_NO_DEV:-}"
  printf 'UV_NO_GROUP=%s\\n' "${UV_NO_GROUP:-}"
  printf 'UV_PYTHON=%s\\n' "${UV_PYTHON:-}"
} >> "${UV_STUB_LOG:?}"
if [ "${UV_STUB_FAIL:-}" = "1" ]; then
  printf 'stub uv readiness failure\\n' >&2
  exit 1
fi
exit 0
"""


@pytest.fixture
def entry_env():
    return _clean_entry_env()


def _clean_entry_env():
    env = _clean_uv_env(_git_sh_env())
    for key in (
        "UV_CACHE_DIR",
        "UV_NO_CACHE",
        "UV_CONFIG_FILE",
        "UV_NO_CONFIG",
        "UV_NO_SYNC",
        "UV_PYTHON_DOWNLOADS",
        "UV_NO_DEV",
        "UV_NO_GROUP",
        "UV_PYTHON",
    ):
        env.pop(key, None)
    return env


def _venv_bin(venv: Path) -> Path:
    scripts = venv / "Scripts"
    return scripts if scripts.is_dir() else venv / "bin"


def _venv_site(venv: Path) -> Path:
    scripts = _venv_bin(venv)
    if scripts.name == "Scripts":
        return venv / "Lib" / "site-packages"
    candidates = sorted((venv / "lib").glob("python*/site-packages"))
    assert candidates, f"site-packages missing under {venv}"
    return candidates[0]


def _write_dist(venv: Path, name: str, version: str) -> None:
    dist = _venv_site(venv) / f"{name}-{version}.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8",
    )


def _write_tool_script(venv: Path, name: str, version: str) -> None:
    target = _venv_bin(venv) / name
    target.write_text(
        FAKE_TOOL.replace("__TOOL__", name).replace("__VERSION__", version),
        encoding="utf-8",
    )
    target.chmod(0o755)


def _write_pytest(venv: Path, version: str) -> None:
    site = _venv_site(venv)
    _write_dist(venv, "pytest", version)
    for package, code in (
        ("pytest", FAKE_PYTEST.replace("__VERSION__", version)),
        ("_pytest", ""),
    ):
        module = site / package / "__init__.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text(code, encoding="utf-8")
    (site / f"pytest-{version}.dist-info" / "RECORD").write_text(
        "pytest/__init__.py,,\n_pytest/__init__.py,,\n", encoding="utf-8"
    )


def _write_tools(venv: Path, *, lefthook: bool = False) -> None:
    _write_pytest(venv, "9.0.3")
    _write_dist(venv, "ruff", "0.16.10")
    _write_tool_script(venv, "ruff", "0.16.10")
    _write_dist(venv, "pytest-reportlog", "1.0.0")
    if lefthook:
        _write_dist(venv, "lefthook", "2.2.2")
        target = _venv_bin(venv) / "lefthook"
        target.write_text(LEFTHOOK_STUB, encoding="utf-8")
        target.chmod(0o755)


def _remove_tool(venv: Path, name: str) -> None:
    versions = {
        "pytest": "9.0.3",
        "pytest-reportlog": "1.0.0",
        "ruff": "0.16.10",
        "lefthook": "2.2.2",
    }
    dist = _venv_site(venv) / f"{name}-{versions[name]}.dist-info"
    if dist.is_dir():
        shutil.rmtree(dist)
    (_venv_bin(venv) / name).unlink(missing_ok=True)


def _init_repo(root: Path, env: dict[str, str]) -> None:
    root.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", "--template="],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
    )
    for key, value in (
        ("user.email", "entry@example.invalid"),
        ("user.name", "Entry Fixture"),
        ("core.autocrlf", "false"),
    ):
        git(root, "config", key, value, env=env)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\nversion = "0.0.0"\n'
        'requires-python = ">=3.14"\n'
        "\n"
        "[dependency-groups]\n"
        'dev = ["lefthook==2.2.2", "pytest==9.0.3", "ruff==0.16.10"]\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (root / "uv.lock").write_text(UV_LOCK, encoding="utf-8")
    (root / ".eci-source").write_text("engineering-ci\n", encoding="utf-8")
    (root / ".python-version").write_text("3.14\n", encoding="utf-8")
    package = root / "src" / "engineering_ci"
    (package / "cli").mkdir(parents=True)
    (package / "__init__.py").write_text('MARKER = "primary"\n', encoding="utf-8")
    (package.parent / "eci_retired_helper.py").write_text(
        "VALUE = 'primary'\n", encoding="utf-8"
    )
    (package / "cli" / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli" / "__main__.py").write_text(FAKE_CLI, encoding="utf-8")
    git(root, "add", "--all", env=env)
    git(root, "commit", "-qm", "baseline", env=env)


def _entry(root: Path, env: dict[str, str], *args: str):
    sh_bin = shutil.which("sh", path=env.get("PATH"))
    assert sh_bin, "POSIX sh executable not found"
    return subprocess.run(
        [sh_bin, str(ENTRY), *args],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )


def _json_output(result: subprocess.CompletedProcess) -> dict:
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, result.stdout + result.stderr
    return json.loads(lines[-1])


def _fixture(tmp_path: Path, env: dict[str, str]):
    primary = tmp_path / "primary repo"
    linked = tmp_path / "linked worktree"
    _init_repo(primary, env)
    _create_test_venv(primary / ".venv")
    _write_tools(primary / ".venv")
    git(
        primary,
        "worktree",
        "add",
        "-qb",
        "linked",
        str(linked),
        "HEAD",
        env=env,
    )
    (linked / "src" / "engineering_ci" / "__init__.py").write_text(
        'MARKER = "linked"\n', encoding="utf-8"
    )
    stub_bin = tmp_path / "stub bin"
    stub_bin.mkdir()
    uv_stub = stub_bin / "uv"
    uv_stub.write_text(UV_STUB, encoding="utf-8")
    uv_stub.chmod(0o755)
    dagger_stub = stub_bin / "dagger"
    dagger_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    dagger_stub.chmod(0o755)
    log = tmp_path / "uv.log"
    cache_log = tmp_path / "uv-cache.log"
    call_env = {
        **env,
        "PATH": os.pathsep.join([str(stub_bin), env.get("PATH", "")]),
        "UV_STUB_LOG": str(log),
        "UV_STUB_CACHE_LOG": str(cache_log),
    }
    return primary, linked, call_env, log


def _sync_lines(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines()


def _cache_log(env: dict[str, str]) -> Path:
    return Path(env["UV_STUB_CACHE_LOG"])


def _remove_stub_tool(env: dict[str, str], name: str) -> None:
    stub_bin = Path(env["PATH"].split(os.pathsep)[0])
    (stub_bin / name).unlink(missing_ok=True)


def _hide_tool(env: dict[str, str], name: str) -> None:
    kept: list[str] = []
    for entry in env["PATH"].split(os.pathsep):
        root = Path(entry)
        if (root / name).exists() or (root / f"{name}.exe").exists():
            continue
        kept.append(entry)
    env["PATH"] = os.pathsep.join(kept)


def _assert_sync_binding(lines: list[str], environment: Path, scope: str) -> None:
    assert "args=sync --project " in lines[0]
    assert "--check" in lines[0]
    assert "--no-python-downloads" in lines[0]
    assert "--python " in lines[0]
    assert scope in lines[0]
    assert f"UV_PROJECT_ENVIRONMENT={environment}" in lines[1]
    assert "UV_NO_DEV=" in lines[5]
    assert "UV_NO_GROUP=" in lines[6]
    assert "UV_PYTHON=" in lines[7]


def test_entry_binds_shared_environment_and_candidate_source(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    result = _entry(linked, env, "pytest", "-q", "tests/example.py")
    assert result.returncode == 0, result.stdout + result.stderr
    output = _json_output(result)
    assert Path(output["prefix"]).resolve() == (primary / ".venv").resolve()
    assert output["cwd"] == str(linked.resolve())
    assert output["argv"] == ["-q", "tests/example.py"]
    assert Path(output["env"]["PYTHONPATH"].split(os.pathsep)[-1]) == linked / "src"
    assert output["env"]["UV_NO_SYNC"] is None
    assert output["env"]["UV_PYTHON_DOWNLOADS"] is None
    assert output["env"]["ECI_BOUND_PYTHON"] is None
    assert output["env"]["ECI_BOUND_LEFTHOOK"] is None
    assert output["env"]["ECI_BOUND_WORKTREE_SH"] is None
    assert not (linked / ".venv").exists()
    lines = _sync_lines(log)
    _assert_sync_binding(lines, primary / ".venv", "--no-dev")
    assert _cache_log(env).exists()


def test_entry_default_ignores_linked_leftover_venv(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _create_test_venv(linked / ".venv", primary / "src")
    _write_tools(linked / ".venv")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    output = _json_output(result)
    assert Path(output["prefix"]).resolve() == (primary / ".venv").resolve()
    _assert_sync_binding(_sync_lines(log), primary / ".venv", "--no-dev")


def test_entry_refuses_wrong_project_name_for_bound_source(tmp_path, entry_env):
    _, linked, env, log = _fixture(tmp_path, entry_env)
    (linked / ".eci-source").unlink()
    manifest = linked / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(b'"engineering-ci"', b'"other-project"')
    )

    result = _entry(linked, env, "pytest", "-q", "tests/example.py")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "mismatched project.name" in result.stderr
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_explicit_environment_selection(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _create_test_venv(linked / ".venv", primary / "src")
    _write_tools(linked / ".venv")
    result = _entry(
        linked, env, "--environment", str(linked / ".venv"), "ruff", "--version"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ruff 0.16.10" in result.stdout
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_ignores_inherited_binding_tool_and_cache_overrides(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _create_test_venv(linked / ".venv", primary / "src")
    _write_tools(linked / ".venv")
    env.update(
        {
            "UV_PROJECT_ENVIRONMENT": str(linked / ".venv"),
            "PYTHONPATH": str(primary / "src"),
            "UV_CACHE_DIR": str(tmp_path / "inherited cache"),
            "UV_NO_CACHE": "1",
            "UV_WORKING_DIR": str(tmp_path / "other working dir"),
            "UV_NO_DEV": "1",
            "UV_NO_GROUP": "dev",
            "UV_PYTHON": str(tmp_path / "missing-python"),
            "UV_NO_SYNC": "1",
            "UV_PYTHON_DOWNLOADS": "never",
        }
    )
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    output = _json_output(result)
    assert Path(output["prefix"]).resolve() == (primary / ".venv").resolve()
    paths = [Path(entry) for entry in output["env"]["PYTHONPATH"].split(os.pathsep)]
    assert paths == [linked / "src"]
    assert output["env"]["UV_NO_SYNC"] is None
    assert output["env"]["UV_PYTHON_DOWNLOADS"] is None
    lines = _sync_lines(log)
    _assert_sync_binding(lines, primary / ".venv", "--no-dev")
    assert "UV_CACHE_DIR=" in lines[3]
    assert "UV_NO_CACHE=" in lines[4]
    assert "UV_NO_DEV=" in lines[5]
    assert "UV_NO_GROUP=" in lines[6]
    assert "UV_PYTHON=" in lines[7]


def test_entry_refuses_installed_project_in_source_test_environment(
    tmp_path, entry_env
):
    primary, linked, env, _log = _fixture(tmp_path, entry_env)
    site = _venv_site(primary / ".venv")
    export = site / "engineering_ci.pth"
    export.write_text(f"{primary / 'src'}\n", encoding="utf-8")
    installed = site / "engineering_ci-0.7.0.dist-info"
    installed.mkdir()
    (installed / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: engineering-ci\nVersion: 0.7.0\n",
        encoding="utf-8",
    )

    tested = _entry(linked, env, "pytest", "-q")
    assert tested.returncode == 4, tested.stdout + tested.stderr
    assert "still has engineering-ci installed" in tested.stderr
    assert "uv pip uninstall --python" in tested.stderr
    assert not tested.stdout

    verification = _entry(linked, env, "verify")
    assert verification.returncode == 1, verification.stdout + verification.stderr
    assert "already binds engineering_ci" in verification.stderr
    assert export.is_file()
    assert installed.is_dir()


def test_entry_refuses_dormant_editable_metadata_and_pth_only_independently(
    tmp_path, entry_env
):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _write_tools(primary / ".venv", lefthook=True)
    site = _venv_site(primary / ".venv")

    # 1. Dormant editable .dist-info after the referenced checkout was deleted:
    #    find_spec('engineering_ci') is None and uv sync --check returns 0, yet
    #    distribution metadata remains installed and must be refused pre-sync.
    removed = tmp_path / "removed worktree"
    installed = site / "engineering_ci-0.7.0.dist-info"
    installed.mkdir()
    (installed / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: engineering-ci\nVersion: 0.7.0\n",
        encoding="utf-8",
    )
    (installed / "direct_url.json").write_text(
        json.dumps({"url": removed.as_uri(), "dir_info": {"editable": True}}),
        encoding="utf-8",
    )

    for subcmd in (
        ("cli", "version", "show"),
        ("cli", "verify", "report", "--verify-dir", "x"),
        ("pytest", "--version"),
        ("ruff", "--version"),
    ):
        diag = _entry(linked, env, *subcmd)
        assert diag.returncode == 0, f"{subcmd}: {diag.stdout}{diag.stderr}"

    blocked_cli = _entry(linked, env, "cli", "select", "--list")
    assert blocked_cli.returncode == 1, blocked_cli.stdout + blocked_cli.stderr
    assert "still has engineering-ci installed" in blocked_cli.stderr
    assert "uv pip uninstall --python" in blocked_cli.stderr
    assert (
        "uv sync --locked --no-install-project --inexact --group dev"
        in blocked_cli.stderr
    )
    assert not log.exists()
    assert not _cache_log(env).exists()

    blocked_verify = _entry(linked, env, "verify", "--out", ".artifacts/verify")
    assert blocked_verify.returncode == 1, blocked_verify.stdout + blocked_verify.stderr
    assert "still has engineering-ci installed" in blocked_verify.stderr
    assert not log.exists()
    assert not _cache_log(env).exists()

    blocked_pytest = _entry(linked, env, "pytest", "-q")
    assert blocked_pytest.returncode == 4, blocked_pytest.stdout + blocked_pytest.stderr
    assert "still has engineering-ci installed" in blocked_pytest.stderr
    assert installed.is_dir()

    shutil.rmtree(installed)
    log.unlink(missing_ok=True)
    _cache_log(env).unlink(missing_ok=True)

    # 2. Active .pth-only binding without dist-info (checked from both linked and primary):
    export = site / "engineering_ci_legacy.pth"
    export.write_text(f"{primary / 'src'}\n", encoding="utf-8")

    pth_verify = _entry(primary, env, "verify", "--out", ".artifacts/verify")
    assert pth_verify.returncode == 1, pth_verify.stdout + pth_verify.stderr
    assert "already binds engineering_ci" in pth_verify.stderr
    assert not log.exists()
    assert not _cache_log(env).exists()

    pth_pytest_primary = _entry(primary, env, "pytest", "-q")
    assert pth_pytest_primary.returncode == 4, (
        pth_pytest_primary.stdout + pth_pytest_primary.stderr
    )
    assert "already binds engineering_ci at startup" in pth_pytest_primary.stderr

    pth_pytest_linked = _entry(linked, env, "pytest", "-q")
    assert pth_pytest_linked.returncode == 4, (
        pth_pytest_linked.stdout + pth_pytest_linked.stderr
    )
    assert (
        "selected environment adds another checkout at startup"
        in pth_pytest_linked.stderr
    )
    assert export.is_file()

    # 3. After removing the obsolete .pth, all source-dev entries pass cleanly.
    export.unlink()
    assert _entry(primary, env, "verify", "--out", ".artifacts/verify").returncode == 0
    assert _entry(primary, env, "pytest", "-q").returncode == 0
    assert _entry(linked, env, "pytest", "-q").returncode == 0


def test_entry_rejects_unstable_cache(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    env["UV_STUB_CACHE_UNSTABLE"] = "1"
    env["UV_STUB_CACHE_COUNTER"] = str(tmp_path / "cache-counter")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode != 0
    assert (
        "effective uv configuration disables or randomizes the cache" in result.stderr
    )
    assert not log.exists()


def test_entry_missing_environment_blocks_before_operation(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    missing = tmp_path / "missing environment"
    result = _entry(linked, env, "--environment", str(missing), "pytest", "-q")
    assert result.returncode != 0
    assert "environment is missing" in result.stderr
    assert (
        "uv sync --locked --no-install-project --inexact --group dev" in result.stderr
    )
    assert not (linked / ".venv").exists()
    assert not log.exists()


def test_entry_tool_version_mismatch_blocks_before_operation(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _write_pytest(primary / ".venv", "9.9.9")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode != 0
    assert "pytest version mismatch" in result.stderr
    assert "9.9.9" in result.stderr
    assert log.exists()


def test_entry_pytest_ignores_candidate_same_name_module(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    (linked / "src" / "pytest.py").write_text(
        'raise SystemExit("candidate pytest module must not run")\n',
        encoding="utf-8",
    )
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "pytest"
    _assert_sync_binding(_sync_lines(log), primary / ".venv", "--no-dev")


def test_entry_missing_installed_tool_does_not_fall_back_to_path(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    fallback = tmp_path / "fallback bin"
    fallback.mkdir()
    (fallback / "pytest").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (fallback / "pytest").chmod(0o755)
    env["PATH"] = os.pathsep.join([str(fallback), env["PATH"]])
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode != 0
    assert "pytest is not installed" in result.stderr
    assert log.exists()


def test_entry_same_name_pth_module_is_not_an_installed_tool(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    (primary / "src" / "pytest.py").write_text(
        'print("pytest 9.0.3")\n',
        encoding="utf-8",
    )
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode != 0
    assert "pytest is not installed" in result.stderr
    assert log.exists()


def test_entry_readiness_failure_blocks_before_operation(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    env["UV_STUB_FAIL"] = "1"
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 1
    assert "readiness failed" in result.stderr
    assert "stub uv readiness failure" in result.stderr
    assert log.exists()


def test_entry_runtime_cli_does_not_require_dev_tools(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _remove_tool(primary / ".venv", "ruff")
    result = _entry(linked, env, "cli", "version", "show")
    assert result.returncode == 0, result.stdout + result.stderr
    output = _json_output(result)
    assert output["marker"] == "linked"
    assert output["argv"] == ["version", "show"]
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_pytest_scope_does_not_require_ruff(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "ruff")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "pytest"
    lines = _sync_lines(log)
    assert "--no-dev" in lines[0]
    assert "--group dev" not in lines[0]


def test_entry_ruff_scope_does_not_require_pytest(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    result = _entry(linked, env, "ruff", "check", "src")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "ruff"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_direct_ruff_ignores_runtime_cache_and_candidate_import(
    tmp_path, entry_env
):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    (linked / "src" / "engineering_ci" / "__init__.py").write_text(
        'raise RuntimeError("runtime package unavailable")\n',
        encoding="utf-8",
    )
    result = _entry(linked, env, "ruff", "--version")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ruff 0.16.10" in result.stdout
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_direct_ruff_still_requires_installed_tool(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "ruff")
    result = _entry(linked, env, "ruff", "--version")
    assert result.returncode != 0
    assert "ruff is not available" in result.stderr
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_read_only_cli_uses_the_candidate_without_uv(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _remove_tool(primary / ".venv", "ruff")
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    for arguments in (
        ("cli",),
        ("cli", "--help"),
        ("cli", "ci-applicability", "--event", "pull_request", "--json"),
        ("cli", "policy", "digest", "--policy", "policy.json"),
        ("cli", "sources", "--json"),
        ("cli", "hygiene", "--json"),
        ("cli", "release", "status"),
        ("cli", "download"),
        ("cli", "dagger-telemetry", "capabilities"),
        ("cli", "dagger-telemetry", "receive", "--help"),
        ("cli", "execute", "--plan", "unused.json", "--help"),
        ("cli", "select", "--list"),
        ("cli", "select", "--json"),
        ("verify", "--help"),
        ("cli", "verify", "run", "--help"),
    ):
        result = _entry(linked, env, *arguments)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _json_output(result)["marker"] == "linked"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_select_run_keeps_runtime_readiness(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    env["UV_STUB_FAIL"] = "1"
    for run in ("--run", "--ru"):
        result = _entry(linked, env, "cli", "select", "--base", "HEAD", run)
        assert result.returncode != 0
        assert "locked environment readiness failed" in result.stderr
        assert not result.stdout
    assert "--no-dev" in _sync_lines(log)[0]


def test_entry_read_only_verify_report_does_not_require_dev_tools(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _remove_tool(primary / ".venv", "ruff")
    result = _entry(linked, env, "cli", "verify", "report", "--verify-dir", "x")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "cli"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_verify_report_scope_matches_cli_report(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _remove_tool(primary / ".venv", "ruff")
    result = _entry(linked, env, "verify", "report", "--verify-dir", "x")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "cli"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_version_scope_skips_lock_check(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    env["UV_STUB_FAIL"] = "1"
    result = _entry(linked, env, "cli", "version", "show")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["argv"] == ["version", "show"]
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_report_scope_skips_lock_check(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    env["UV_STUB_FAIL"] = "1"
    result = _entry(linked, env, "cli", "verify", "report", "--verify-dir", "x")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "cli"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_pytest_does_not_preflight_reportlog_ahead_of_native_opt_out(
    tmp_path, entry_env
):
    # Shell binds pytest tool identity only. Default-report applicability,
    # including PYTEST_ADDOPTS-native --eci-no-auto-report, belongs to
    # pytest_configure so legitimate opt-out is not rejected early.
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest-reportlog")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "pytest"
    assert "--no-dev" in _sync_lines(log)[0]

    env["PYTEST_ADDOPTS"] = "-q --eci-no-auto-report"
    opted = _entry(linked, env, "pytest")
    assert opted.returncode == 0, opted.stdout + opted.stderr
    assert _json_output(opted)["tool"] == "pytest"


def test_entry_pytest_help_and_version_skip_reportlog(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest-reportlog")
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    (linked / "src" / "engineering_ci" / "__init__.py").write_text(
        'raise RuntimeError("candidate package unavailable")\n',
        encoding="utf-8",
    )
    version = _entry(linked, env, "pytest", "--version")
    assert version.returncode == 0, version.stdout + version.stderr
    assert "pytest 9.0.3" in version.stdout
    help_result = _entry(linked, env, "pytest", "--help")
    assert help_result.returncode == 0, help_result.stdout + help_result.stderr
    assert _json_output(help_result)["tool"] == "pytest"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_pytest_no_auto_report_skips_reportlog(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest-reportlog")
    result = _entry(linked, env, "pytest", "-q", "--eci-no-auto-report")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "pytest"
    lines = _sync_lines(log)
    assert "--no-dev" in lines[0]


def test_entry_pytest_env_disable_skips_reportlog(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest-reportlog")
    env["ECI_PYTEST_NO_AUTO_REPORT"] = "1"
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["tool"] == "pytest"
    assert "--no-dev" in _sync_lines(log)[0]


def test_entry_full_verify_requires_bound_lefthook(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    result = _entry(linked, env, "verify", "--out", ".artifacts/verify")
    assert result.returncode != 0
    assert "lefthook is not available" in result.stderr
    assert not log.exists()

    _write_tools(primary / ".venv", lefthook=True)
    # Windows checkouts uploaded into Linux Dagger containers carry CRLF uv.lock.
    (linked / "uv.lock").write_bytes(UV_LOCK.replace("\n", "\r\n").encode("utf-8"))
    ready = _entry(
        linked,
        {**env, "UV_WORKING_DIR": str(tmp_path / "other working dir")},
        "verify",
        "--out",
        ".artifacts/verify",
    )
    assert ready.returncode == 0, ready.stdout + ready.stderr
    payload = _json_output(ready)
    assert payload["tool"] == "cli"
    assert (
        Path(payload["bound_python"]).resolve().parent
        == _venv_bin(primary / ".venv").resolve()
    )
    assert (
        Path(payload["bound_lefthook"]).resolve()
        == (_venv_bin(primary / ".venv") / "lefthook").resolve()
    )
    assert payload["uv_working_dir"] is None
    assert not log.exists()
    assert not _cache_log(env).exists()


@pytest.mark.skipif(os.name != "nt", reason="PowerShell wrapper is Windows-only")
@pytest.mark.parametrize("arguments", [("-h",), ("verify", "--out", "verify output")])
def test_powershell_wrapper_delegates_to_git_bash(tmp_path, entry_env, arguments):
    primary, linked, env, _log = _fixture(tmp_path, entry_env)
    if arguments[0] == "verify":
        _write_tools(primary / ".venv", lefthook=True)
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    assert powershell, "PowerShell executable not found"
    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-File",
            str(ROOT / "scripts/engineering-ci.ps1"),
            *arguments,
        ],
        cwd=linked,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if arguments == ("-h",):
        assert "Usage: engineering-ci.sh" in result.stdout
    else:
        assert _json_output(result)["argv"] == list(arguments)


def _cache_project(tmp_path: Path, *, uv_toml: str | None = None) -> Path:
    project = tmp_path / "cache project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "cache-probe"\nversion = "0.0.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if uv_toml is not None:
        (project / "uv.toml").write_text(uv_toml, encoding="utf-8")
    return project


def _run_cache_check(project: Path, env: dict[str, str]):
    sh_bin = shutil.which("sh", path=env.get("PATH"))
    assert sh_bin, "POSIX sh executable not found"
    return subprocess.run(
        [
            sh_bin,
            "-c",
            f'. "{ROOT / "scripts" / "eci-env.sh"}"; _eci_require_persistent_cache',
        ],
        cwd=project,
        env={**env, "ECI_PROJECT_ROOT": str(project)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )


def test_real_uv_cache_default_is_persistent(tmp_path, entry_env):
    project = _cache_project(tmp_path)
    result = _run_cache_check(project, entry_env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_uv_project_no_cache_is_rejected(tmp_path, entry_env):
    project = _cache_project(tmp_path, uv_toml="no-cache = true\n")
    result = _run_cache_check(project, entry_env)
    assert result.returncode != 0
    assert "randomizes the cache" in result.stderr


def test_real_uv_quoted_no_cache_is_rejected(tmp_path, entry_env):
    project = _cache_project(tmp_path, uv_toml='"no-cache" = true\n')
    result = _run_cache_check(project, entry_env)
    assert result.returncode != 0
    assert "randomizes the cache" in result.stderr


def test_real_uv_unrelated_no_cache_table_is_ignored(tmp_path, entry_env):
    project = _cache_project(tmp_path)
    (project / "pyproject.toml").write_text(
        (project / "pyproject.toml").read_text(encoding="utf-8")
        + "\n[tool.other]\nno-cache = true\n",
        encoding="utf-8",
    )
    result = _run_cache_check(project, entry_env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_uv_custom_cache_dir_is_accepted(tmp_path, entry_env):
    custom = tmp_path / "custom cache"
    project = _cache_project(tmp_path, uv_toml=f'cache-dir = "{custom.as_posix()}"\n')
    result = _run_cache_check(project, entry_env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_uv_uv_toml_overrides_stale_pyproject_no_cache(tmp_path, entry_env):
    project = _cache_project(tmp_path, uv_toml="no-cache = false\n")
    (project / "pyproject.toml").write_text(
        (project / "pyproject.toml").read_text(encoding="utf-8")
        + "\n[tool.uv]\nno-cache = true\n",
        encoding="utf-8",
    )
    result = _run_cache_check(project, entry_env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_uv_inherited_cache_overrides_are_ignored(tmp_path, entry_env):
    project = _cache_project(tmp_path)
    env = {
        **entry_env,
        "UV_NO_CACHE": "1",
        "UV_CACHE_DIR": str(tmp_path / "inherited cache"),
    }
    result = _run_cache_check(project, env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_pytest_diagnostic_uses_selected_environment(tmp_path, entry_env):
    _primary, linked, env, _log = _fixture(tmp_path, entry_env)
    shadow = tmp_path / "shadow pytest"
    shadow.mkdir()
    (shadow / "pytest.py").write_text(
        'raise RuntimeError("shadow pytest must not be imported")\n',
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(shadow)
    result = _entry(linked, env, "--environment", sys.prefix, "pytest", "--version")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pytest {pytest.__version__}" in result.stdout


def test_entry_version_and_report_diagnostics_do_not_require_uv(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    version = _entry(linked, env, "cli", "version", "show")
    assert version.returncode == 0, version.stdout + version.stderr
    assert _json_output(version)["argv"] == ["version", "show"]
    assert not log.exists()
    assert not _cache_log(env).exists()

    report = _entry(linked, env, "verify", "report", "--verify-dir", "x")
    assert report.returncode == 0, report.stdout + report.stderr
    assert _json_output(report)["tool"] == "cli"
    assert not log.exists()
    assert not _cache_log(env).exists()


def test_entry_uv_dependent_operation_still_requires_uv(tmp_path, entry_env):
    _primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    result = _entry(linked, env, "pytest", "-q")
    assert result.returncode != 0
    for arguments in (
        ("cli", "execute", "--plan", "unused.json"),
        ("cli", "dagger-telemetry", "receive"),
        ("cli", "cicd-telemetry", "--otlp-endpoint", "localhost:4317"),
    ):
        result = _entry(linked, env, *arguments)
        assert result.returncode != 0 and not result.stdout
    assert not log.exists()


def test_verify_can_diagnose_a_broken_candidate_lock(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _remove_tool(primary / ".venv", "pytest")
    _remove_tool(primary / ".venv", "ruff")
    _remove_tool(primary / ".venv", "pytest-reportlog")
    _write_tools(primary / ".venv", lefthook=True)
    _remove_stub_tool(env, "uv")
    _hide_tool(env, "uv")
    (linked / "uv.lock").write_text("broken = [", encoding="utf-8")
    result = _entry(linked, env, "verify", "--out", ".artifacts/verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _json_output(result)["argv"] == ["verify", "--out", ".artifacts/verify"]
    assert not log.exists()
    assert not _cache_log(env).exists()

    manifest = linked / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(b"lefthook==2.2.2", b"lefthook==9.9.9")
    )
    refused = _entry(linked, env, "cli", "verify", "--out", ".artifacts/verify")
    assert refused.returncode != 0
    assert "pyproject.toml requires 9.9.9" in refused.stderr
    assert not refused.stdout


def test_metadata_job_preserves_dagger_exit_and_diagnoses_candidate(
    tmp_path, entry_env
):
    _, linked, env, log = _fixture(tmp_path, entry_env)
    scripts = linked / "scripts"
    scripts.mkdir()
    for name in ("verify-metadata.sh", "eci-env.sh"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    helper = Path("src/engineering_ci/git_source.py")
    shutil.copyfile(ROOT / helper, linked / helper)
    (linked / ".dagger").mkdir()
    env["ECI_BOUND_PYTHON"] = str(tmp_path / "unrelated-interpreter")
    sh = shutil.which("sh", path=env["PATH"])
    assert sh
    args = [sh, str(scripts / "verify-metadata.sh")]
    success = subprocess.run(
        args, cwd=linked, env=env, capture_output=True, text=True, check=True
    )
    assert not success.stdout and not log.exists() and not _cache_log(env).exists()

    dagger = Path(env["PATH"].split(os.pathsep)[0]) / "dagger"
    dagger.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
    env["UV_STUB_FAIL"] = "1"
    result = subprocess.run(
        args, cwd=linked, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 17, result.stderr
    output = _json_output(result)
    assert output["marker"] == "linked" and output["argv"] == ["version", "check"]
    assert output["bound_python"] is None
    locks = [line for line in _sync_lines(log) if line.startswith("args=")]
    assert locks == [
        f"args=lock --project {path} --directory {path} --check --offline --no-python-downloads"
        for path in (linked, linked / ".dagger")
    ]


def test_entry_full_verify_requires_dagger(tmp_path, entry_env):
    primary, linked, env, log = _fixture(tmp_path, entry_env)
    _write_tools(primary / ".venv", lefthook=True)
    _remove_stub_tool(env, "dagger")
    _hide_tool(env, "dagger")
    result = _entry(linked, env, "verify", "--out", ".artifacts/verify")
    assert result.returncode != 0
    assert "dagger is not available" in result.stderr
    assert not log.exists()


def test_entry_accepts_symlinked_default_venv_and_rejects_different_env(
    tmp_path, entry_env
):
    """Symlinked/junctioned default .venv matches explicit selection; distinct envs are rejected."""
    repo = tmp_path / "symlink-repo"
    _init_repo(repo, entry_env)
    real_venv = tmp_path / "external-real-venv"
    _create_test_venv(real_venv)
    make_directory_link(repo / ".venv", real_venv)

    default_res = _entry(repo, entry_env, "cli", "version", "--help")
    assert default_res.returncode == 0, default_res.stdout + default_res.stderr
    default_payload = _json_output(default_res)
    assert Path(default_payload["prefix"]).resolve() == real_venv.resolve()

    explicit_res = _entry(
        repo, entry_env, "--environment", ".venv", "cli", "version", "--help"
    )
    assert explicit_res.returncode == 0, explicit_res.stdout + explicit_res.stderr
    explicit_payload = _json_output(explicit_res)
    assert Path(explicit_payload["prefix"]).resolve() == real_venv.resolve()

    # A genuinely different environment whose launcher runs another venv's sys.prefix is refused.
    mismatched = tmp_path / "mismatched-venv"
    bin_dir = mismatched / "bin"
    bin_dir.mkdir(parents=True)
    real_python = (
        real_venv / "Scripts" / "python.exe"
        if os.name == "nt"
        else real_venv / "bin" / "python"
    )
    fake_launcher = bin_dir / "python"
    fake_launcher.write_text(
        f'#!/bin/sh\nexec "{real_python.as_posix()}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    fake_launcher.chmod(0o755)
    refused = _entry(
        repo, entry_env, "--environment", str(mismatched), "cli", "version", "--help"
    )
    assert refused.returncode != 0
    assert "selected interpreter uses sys.prefix" in refused.stderr
