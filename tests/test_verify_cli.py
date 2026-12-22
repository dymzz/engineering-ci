"""The timing receipt covers one native verify invocation."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import venv
from pathlib import Path

import pytest
from test_hooks import make_directory_link

from engineering_ci import verify_report
from engineering_ci.cli import main, verify


def _make_fake_popen(handler):
    class _FakePopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            self.cmd = cmd
            self.stdout = stdout
            self.stderr = stderr
            self._rc = None
            self._finished = False
            self.terminated = False
            self.killed = False

        def wait(self, timeout=None):
            if not self._finished:
                self._finished = True
                self._rc = handler(self.cmd, stdout=self.stdout, stderr=self.stderr)
            return self._rc

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

    return _FakePopen


def _check_output_from_map(outputs):
    """Accept subprocess kwargs; unit tests only assert the command tuple."""

    def _check_output(cmd, **_kwargs):
        return outputs[tuple(cmd)]

    return _check_output


def _force_unmanaged_lefthook(monkeypatch):
    """Keep mocked verify tests off the managed-environment bind path."""
    monkeypatch.setattr(verify, "_managed_verify_root", lambda: None)


@pytest.mark.parametrize(
    ("exit_code", "end", "completed"),
    [(0, 50, 50), (1, 50, 50), (0, 20, None)],
)
def test_verify_preserves_native_output_and_completion(
    tmp_path, monkeypatch, exit_code, end, completed
):
    ticks = iter((30, end))
    monkeypatch.setattr(verify, "time_ns", lambda: next(ticks))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    config = b'{"verify":{}}\n'
    outputs = {
        ("lefthook", "version"): b"2.2.2\n",
        ("lefthook", "dump", "--format", "json"): config,
    }
    monkeypatch.setattr(
        verify.subprocess, "check_output", _check_output_from_map(outputs)
    )
    native_outputs = {"stdout": b"raw \xff\r\n", "stderr": b"diagnostic\n"}

    def run_git(command, **kwargs):
        assert command[0] == "git"
        return subprocess.CompletedProcess(command, 0, b"a" * 40 + b"\n")

    def popen_handler(command, *, stdout, stderr):
        assert command == ("lefthook", "run", "verify", "--no-auto-install")
        assert not list(tmp_path.glob("*/verify-timing.json"))
        stdout.write(native_outputs["stdout"])
        stderr.write(native_outputs["stderr"])
        return exit_code

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_handler))
    assert main(["verify", "--out", str(tmp_path)]) == exit_code
    (path,) = tmp_path.glob("*/verify-timing.json")
    receipt = json.loads(path.read_bytes())
    assert receipt["invocation_id"] == path.parent.name
    assert receipt["observed_git_head"] == "a" * 40
    assert (
        receipt["observed_lefthook_config_sha256"] == hashlib.sha256(config).hexdigest()
    )
    assert receipt["lefthook_version"] == "2.2.2"
    assert receipt["started_at_ns"] == 30
    assert receipt["completed_at_ns"] == completed
    assert receipt["time_source_verified"] is False
    assert receipt["native_exit_code"] == exit_code
    for stream, data in native_outputs.items():
        ref = receipt["native_outputs"][stream]
        assert (path.parent / ref["path"]).read_bytes() == data
        assert ref["sha256"] == hashlib.sha256(data).hexdigest()


def test_interrupted_verify_has_no_completed_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    outputs = {
        ("lefthook", "version"): b"2.2.2\n",
        ("lefthook", "dump", "--format", "json"): b'{"verify":{}}\n',
    }
    monkeypatch.setattr(
        verify.subprocess, "check_output", _check_output_from_map(outputs)
    )

    def run_git(command, **kwargs):
        assert command[0] == "git"
        return subprocess.CompletedProcess(command, 1, b"")

    def popen_interrupt(command, *, stdout, stderr):
        stdout.write(b"partial output\n")
        raise KeyboardInterrupt

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_interrupt))
    assert main(["verify", "--out", str(tmp_path)]) == 130
    (stdout,) = tmp_path.glob("*/lefthook.stdout")
    assert stdout.read_bytes() == b"partial output\n"
    assert not list(tmp_path.glob("*/verify-timing.json"))
    err = capsys.readouterr().err
    assert str(stdout.parent) in err


@pytest.mark.parametrize("linked_python", [False, True])
def test_verify_prefers_sibling_lefthook_over_global_path(
    tmp_path, monkeypatch, linked_python
):
    fake_bin = tmp_path / "venv"
    fake_bin.mkdir()
    fake_python = fake_bin / ("python.exe" if os.name == "nt" else "python")
    sibling = fake_bin / ("lefthook.exe" if os.name == "nt" else "lefthook")
    sibling.write_bytes(b"")
    global_bin = tmp_path / "global"
    global_bin.mkdir()
    if linked_python:
        base_python = global_bin / fake_python.name
        base_python.touch()
        try:
            fake_python.symlink_to(base_python)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows requires privilege to create file symlinks")
            raise
    else:
        fake_python.touch()
    global_lh = global_bin / ("lefthook.exe" if os.name == "nt" else "lefthook")
    global_lh.write_bytes(b"")
    monkeypatch.setattr(verify.sys, "executable", str(fake_python))
    monkeypatch.setenv("PATH", str(global_bin))
    monkeypatch.delenv("ECI_BOUND_LEFTHOOK", raising=False)
    assert verify._lefthook_binary() == str(sibling)

    bound = tmp_path / "bound" / ("lefthook.exe" if os.name == "nt" else "lefthook")
    bound.parent.mkdir()
    bound.write_bytes(b"")
    monkeypatch.setenv("ECI_BOUND_LEFTHOOK", str(bound))
    monkeypatch.delenv("ECI_BOUND_PYTHON", raising=False)
    # Unpaired ECI_BOUND_LEFTHOOK cannot prove environment ownership and must be ignored.
    assert verify._lefthook_binary() == str(sibling)

    # Matching paired ECI_BOUND_PYTHON + ECI_BOUND_LEFTHOOK is accepted.
    monkeypatch.setenv("ECI_BOUND_PYTHON", str(fake_python))
    assert verify._lefthook_binary() == str(bound)

    # Stale ECI_BOUND_LEFTHOOK from a different parent interpreter A must not hijack Verify B.
    monkeypatch.setenv("ECI_BOUND_PYTHON", str(tmp_path / "other-venv-a" / "python"))
    assert verify._lefthook_binary() == str(sibling)

    monkeypatch.setenv("ECI_BOUND_PYTHON", str(fake_python))
    monkeypatch.setenv("ECI_BOUND_LEFTHOOK", str(tmp_path / "missing-lefthook"))
    with pytest.raises(FileNotFoundError, match="bound lefthook executable not found"):
        verify._lefthook_binary()


def test_verify_distinguishes_real_venvs_sharing_base_python_and_accepts_alias(
    tmp_path,
):
    """R3-R: Two real venvs sharing one base Python stay distinct while same-venv aliases match."""
    repo_root = Path(__file__).resolve().parents[1]
    venv_a = tmp_path / "venv-a"
    venv_b = tmp_path / "venv-b"
    venv.create(venv_a, with_pip=False)
    venv.create(venv_b, with_pip=False)
    alias_b = tmp_path / "venv-b-alias"
    make_directory_link(alias_b, venv_b)

    bin_sub = "Scripts" if os.name == "nt" else "bin"
    py_name = "python.exe" if os.name == "nt" else "python"
    lh_name = "lefthook.exe" if os.name == "nt" else "lefthook"
    py_a = venv_a / bin_sub / py_name
    py_b = venv_b / bin_sub / py_name
    py_alias_b = alias_b / bin_sub / py_name
    lh_a = venv_a / bin_sub / lh_name
    lh_b = venv_b / bin_sub / lh_name
    lh_a.write_bytes(b"stub-a")
    lh_b.write_bytes(b"stub-b")

    base_env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"ECI_BOUND_PYTHON", "ECI_BOUND_LEFTHOOK"}
    }
    base_env["PYTHONPATH"] = str(repo_root / "src")

    def resolve_from(python_path, extra_env=None):
        result = subprocess.run(
            [
                str(python_path),
                "-P",
                "-c",
                "from engineering_ci.cli import verify; print(verify._lefthook_binary())",
            ],
            env={**base_env, **(extra_env or {})},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return Path(result.stdout.strip()).resolve()

    # 1. Clean B selects B's lefthook.
    assert resolve_from(py_b) == lh_b.resolve()
    # 2. Inherited A binding must NOT be adopted by B even when A and B symlink the same base Python.
    assert (
        resolve_from(
            py_b,
            {"ECI_BOUND_PYTHON": str(py_a), "ECI_BOUND_LEFTHOOK": str(lh_a)},
        )
        == lh_b.resolve()
    )
    # 3. Same-venv B binding is accepted.
    assert (
        resolve_from(
            py_b,
            {"ECI_BOUND_PYTHON": str(py_b), "ECI_BOUND_LEFTHOOK": str(lh_b)},
        )
        == lh_b.resolve()
    )
    # 4. Directory-symlink alias of B is recognized as the same environment.
    assert (
        resolve_from(
            py_b,
            {"ECI_BOUND_PYTHON": str(py_alias_b), "ECI_BOUND_LEFTHOOK": str(lh_b)},
        )
        == lh_b.resolve()
    )
    # 5. Unpaired inherited A Lefthook without ECI_BOUND_PYTHON must NOT hijack B.
    assert resolve_from(py_b, {"ECI_BOUND_LEFTHOOK": str(lh_a)}) == lh_b.resolve()


@pytest.mark.parametrize("paired_binding", [False, True])
def test_managed_verify_refuses_foreign_lefthook(tmp_path, monkeypatch, paired_binding):
    repo = tmp_path / "managed"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "engineering-ci"\n', encoding="utf-8"
    )
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        verify, "__file__", str(repo / "src/engineering_ci/cli/verify.py")
    )
    # tmp_path may sit under a real worktree when host TEMP is unusable; keep
    # managed binding scoped to the fake repo instead of the enclosing checkout.
    monkeypatch.setattr(
        verify.tool_environment.git_source,
        "enclosing_git_checkout",
        lambda _path: None,
    )

    prefix = tmp_path / "selected"
    bin_dir = prefix / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    (prefix / "pyvenv.cfg").touch()
    interpreter = bin_dir / ("python.exe" if os.name == "nt" else "python")
    monkeypatch.setattr(sys, "executable", str(interpreter))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(prefix))

    foreign_bin = tmp_path / "foreign"
    foreign_bin.mkdir()
    foreign_lefthook = foreign_bin / ("lefthook.exe" if os.name == "nt" else "lefthook")
    foreign_lefthook.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(foreign_bin))
    monkeypatch.setenv("ECI_BOUND_LEFTHOOK", str(foreign_lefthook))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("ECI_PYTEST_SESSION_PYTHONPATH", raising=False)
    if paired_binding:
        monkeypatch.setenv("ECI_BOUND_PYTHON", str(interpreter))
    else:
        monkeypatch.delenv("ECI_BOUND_PYTHON", raising=False)

    def refuse_tool_probe(command, **kwargs):
        if command[0] == str(interpreter) and command[-1] == "check-environment":
            return b""
        pytest.fail(f"Verify tried to execute a tool: {command!r}")

    monkeypatch.setattr(verify.subprocess, "check_output", refuse_tool_probe)
    out = tmp_path / "output"
    assert main(["verify", "--out", str(out)]) == 1
    (receipt,) = out.glob("*/verify-status.json")
    status = json.loads(receipt.read_bytes())
    assert status["status"] == "preflight_failed"
    assert status["native_started"] is False
    assert "lefthook is not available" in status["error"]["message"]


def test_verify_uses_lock_without_an_exact_manifest_pin(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[dependency-groups]\ndev = ["lefthook>=2"]\n', encoding="utf-8"
    )
    lock = tmp_path / "uv.lock"
    lock.write_text(
        '[[package]]\nversion = "2.2.1"\nname = "lefthook"\n', encoding="utf-8"
    )

    assert verify._required_lefthook(tmp_path) == ("2.2.1", "uv.lock")

    lock.write_text("broken = [", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot read the Lefthook pin"):
        verify._required_lefthook(tmp_path)


def test_verify_rejects_config_without_verify_hook(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    outputs = {
        ("lefthook", "version"): b"2.2.2\n",
        ("lefthook", "dump", "--format", "json"): b'{"pre-commit":{}}\n',
    }
    monkeypatch.setattr(
        verify.subprocess, "check_output", _check_output_from_map(outputs)
    )
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n"),
    )
    assert main(["verify", "--out", str(tmp_path)]) == 1
    assert not list(tmp_path.glob("*/verify-timing.json"))
    (status_path,) = tmp_path.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "preflight_failed"
    assert "declared_verify_jobs" not in status_data
    source = verify_report.build_verify_report(verify_dir=status_path.parent)[
        "sources"
    ][0]
    assert source["core_test_delivery_obligation"] == "undeclared"
    assert status_data["native_started"] is False
    assert status_data["native_exit_code"] is None
    assert status_data["time_source_verified"] is False
    assert status_data["stages"]["cli_preflight"]["elapsed_seconds"] >= 0
    assert "no 'verify' hook" in status_data["error"]["message"]
    assert "no 'verify' hook" in capsys.readouterr().err


def test_repository_verify_declares_the_pyright_check(tmp_path):
    root = Path(__file__).resolve().parents[1]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    shutil.copyfile(root / "lefthook.yml", tmp_path / "lefthook.yml")
    config = json.loads(
        subprocess.check_output(
            [verify._lefthook_binary(), "dump", "--format", "json"], cwd=tmp_path
        )
    )
    jobs = {entry["name"]: entry["run"] for entry in config["verify"]["jobs"]}
    expected = {
        "pyright-contracts": (
            "dagger check --engineering-ci --check=pyright-contracts --progress=logs"
        ),
        "vulture": "dagger check --engineering-ci --check=vulture --progress=logs",
        "deptry": "dagger check --engineering-ci --check=deptry --progress=logs",
        "tach": "dagger check --engineering-ci --check=tach --progress=logs",
        "local-links": (
            "dagger check --engineering-ci --check=local-links --progress=logs"
        ),
    }
    for name, run in expected.items():
        assert jobs[name] == run


@pytest.mark.parametrize("job_exit", [0, 2])
def test_verify_runs_real_lefthook_in_isolated_repo(tmp_path, monkeypatch, job_exit):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "verify@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Verify Test"], cwd=repo, check=True)
    python = sys.executable.replace("\\", "/")
    (repo / "job.py").write_text(
        f"import sys\nsys.stdout.write('sample-out\\n')\nsys.stderr.write('sample-err\\n')\nsys.exit({job_exit})\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "lefthook.yml").write_text(
        f'min_version: "2.2.2"\nverify:\n  jobs:\n    - name: sample\n      run: >-\n        "{python}" job.py\n',
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "add", "lefthook.yml", "job.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    dumped = subprocess.check_output(
        [verify._lefthook_binary(), "dump", "--format", "json"], cwd=repo
    )
    out = tmp_path / "artifacts"
    monkeypatch.chdir(repo)

    rc = main(["verify", "--out", str(out)])
    if job_exit == 0:
        assert rc == 0
    else:
        assert rc != 0

    (receipt_path,) = out.glob("*/verify-timing.json")
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["observed_git_head"] == head
    assert (
        receipt["observed_lefthook_config_sha256"] == hashlib.sha256(dumped).hexdigest()
    )
    assert receipt["lefthook_version"] == "2.2.2"
    assert receipt["completed_at_ns"] >= receipt["started_at_ns"]
    assert receipt["time_source_verified"] is False
    assert receipt["native_exit_code"] == rc
    for stream in ("stdout", "stderr"):
        ref = receipt["native_outputs"][stream]
        raw = (receipt_path.parent / ref["path"]).read_bytes()
        assert ref["sha256"] == hashlib.sha256(raw).hexdigest()
    combined = (receipt_path.parent / "lefthook.stdout").read_bytes() + (
        receipt_path.parent / "lefthook.stderr"
    ).read_bytes()
    assert b"sample-out" in combined
    assert b"sample-err" in combined


def test_verify_core_tests_script_handles_spaced_output_path_in_real_lefthook(
    tmp_path, monkeypatch
):
    """Real Lefthook verify -> core-tests preserves spaced output paths on Windows/POSIX."""
    repo_root = Path(__file__).resolve().parents[1]
    repo = tmp_path / "linked worktree"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "verify@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Verify Test"], cwd=repo, check=True)
    (repo / "scripts").mkdir()
    shutil.copyfile(
        repo_root / "scripts" / "verify-core-tests.sh",
        repo / "scripts" / "verify-core-tests.sh",
    )
    (repo / "lefthook.yml").write_text(
        'min_version: "2.2.2"\n'
        "verify:\n"
        "  jobs:\n"
        "    - name: core-tests\n"
        "      run: sh scripts/verify-core-tests.sh\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        ["git", "add", "lefthook.yml", "scripts/verify-core-tests.sh"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    other_dir = tmp_path / "other project"
    other_dir.mkdir()
    dagger_log = tmp_path / "dagger-path.txt"
    gate_log = tmp_path / "gate-info.json"
    ci_gate_py = (
        "import json, os, pathlib, sys\n"
        "target = pathlib.Path(sys.argv[2])\n"
        "assert sys.argv[1] == 'gate'\n"
        "assert (target / 'report.json').is_file()\n"
        f"pathlib.Path({gate_log.as_posix()!r}).write_text(json.dumps({{\n"
        "    'target': str(target),\n"
        "    'executable': str(pathlib.Path(sys.executable).resolve()),\n"
        "    'prefix': str(pathlib.Path(sys.prefix).resolve()),\n"
        "    'cwd': str(pathlib.Path.cwd().resolve()),\n"
        "}), encoding='utf-8')\n"
    )
    ci_gate_src = tmp_path / "ci_gate_template.py"
    ci_gate_src.write_text(ci_gate_py, encoding="utf-8", newline="\n")
    dagger_stub = bin_dir / "dagger"
    dagger_stub.write_text(
        "#!/bin/sh\n"
        'out=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--path" ]; then\n'
        '    out="$2"\n'
        "    break\n"
        "  fi\n"
        "  shift\n"
        "done\n"
        'mkdir -p "$out"\n'
        f'printf "%s" "$out" > "{dagger_log.as_posix()}"\n'
        'printf "0\\n" > "$out/exit-code.txt"\n'
        'printf \'{"schema_version":1,"exit_code":0,"counts":{"tests":1,"passed":1,"failures":0,"errors":0,"skipped":0}}\\n\' > "$out/report.json"\n'
        f'cp "{ci_gate_src.as_posix()}" "$out/ci.py"\n',
        encoding="utf-8",
        newline="\n",
    )
    dagger_stub.chmod(0o755)
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        'printf "unexpected uv call in verify-core-tests.sh: %s\\n" "$*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
        newline="\n",
    )
    uv_stub.chmod(0o755)

    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")])
    )
    monkeypatch.setenv("UV_WORKING_DIR", str(other_dir))
    # R3: Stale ECI_BOUND_PYTHON / ECI_BOUND_LEFTHOOK from an unrelated parent session A
    # must be overwritten by this Verify's own interpreter and sibling lefthook.
    stale_dir = tmp_path / "stale-parent-venv"
    stale_dir.mkdir()
    stale_py = stale_dir / ("python.exe" if os.name == "nt" else "python")
    stale_py.write_bytes(b"")
    stale_lh = stale_dir / ("lefthook.exe" if os.name == "nt" else "lefthook")
    stale_lh.write_bytes(b"")
    monkeypatch.setenv("ECI_BOUND_PYTHON", str(stale_py))
    monkeypatch.setenv("ECI_BOUND_LEFTHOOK", str(stale_lh))
    monkeypatch.chdir(repo)

    out = repo / ".artifacts" / "verify"
    rc = main(["verify", "--out", str(out)])
    assert rc == 0
    (receipt_path,) = out.glob("*/verify-timing.json")
    expected_core = (receipt_path.parent / "core-tests").resolve()
    assert " " in str(expected_core)
    assert Path(dagger_log.read_text(encoding="utf-8")).resolve() == expected_core
    gate_info = json.loads(gate_log.read_text(encoding="utf-8"))
    assert Path(gate_info["target"]).resolve() == expected_core
    assert Path(gate_info["executable"]).resolve() == Path(sys.executable).resolve()
    assert Path(gate_info["prefix"]).resolve() == Path(sys.prefix).resolve()
    assert Path(gate_info["cwd"]).resolve() == repo.resolve()
    assert not (other_dir / ".venv").exists()
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["native_exit_code"] == 0
    assert receipt["child_references"]["job"] == "core-tests"


def test_real_subprocess_signal_interrupts_verify_without_receipt(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "verify@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Verify Test"], cwd=repo, check=True)
    python = sys.executable.replace("\\", "/")
    marker = repo / "started.flag"
    (repo / "job.py").write_text(
        f"""\
from pathlib import Path
import sys
import time

sys.stdout.write("partial-real-out\\n")
sys.stdout.flush()
Path({marker.as_posix()!r}).write_text("ready", encoding="utf-8")
time.sleep(30)
""",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "lefthook.yml").write_text(
        f'min_version: "2.2.2"\nverify:\n  jobs:\n    - name: sample\n      run: >-\n        "{python}" job.py\n',
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "add", "lefthook.yml", "job.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    out = tmp_path / "artifacts"
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = (
        f"{src_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else src_root
    )
    popen_kwargs = {}
    sig = signal.SIGINT
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        sig = signal.CTRL_BREAK_EVENT

    proc = subprocess.Popen(
        [sys.executable, "-m", "engineering_ci.cli", "verify", "--out", str(out)],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_kwargs,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not marker.is_file():
            if proc.poll() is not None:
                raise AssertionError(
                    f"verify exited early with {proc.returncode}: "
                    f"{proc.stderr.read().decode('utf-8', 'replace')}"
                )
            if time.monotonic() >= deadline:
                raise TimeoutError("real lefthook verify job did not start in time")
            time.sleep(0.05)
        proc.send_signal(sig)
        stdout_bytes, stderr_bytes = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 130, stderr_bytes.decode("utf-8", "replace")
    (stdout_log,) = out.glob("*/lefthook.stdout")
    (stderr_log,) = out.glob("*/lefthook.stderr")
    assert stdout_log.parent == stderr_log.parent
    assert not list(out.glob("*/verify-timing.json"))
    (status_path,) = out.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "interrupted"
    assert status_data["native_started"] is True
    assert status_data["outer_exit_code"] == 130
    assert status_data["native_exit_source"] in {
        "observed_before_terminate",
        "observed_after_terminate",
        "unobserved_after_terminate",
    }
    if status_data["native_exit_source"] == "unobserved_after_terminate":
        assert status_data["native_exit_code"] is None
    else:
        assert isinstance(status_data["native_exit_code"], int)
    assert status_data["time_source_verified"] is False
    assert status_data["elapsed_seconds"] >= 0
    err_text = stderr_bytes.decode("utf-8", "replace")
    assert "verify interrupted; partial outputs in" in err_text
    assert str(stdout_log.parent) in err_text
    assert not stdout_bytes.strip()
    assert marker.is_file()


def test_verify_monotonic_stages_boundaries_and_clock_backward_jump(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd, **_kwargs: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"parallel":false,"jobs":[{"name":"lint","run":"echo ok"}]}}\n'
        ),
    )
    _force_unmanaged_lefthook(monkeypatch)

    def run_git(cmd, **kwargs):
        assert cmd[0] == "git"
        return subprocess.CompletedProcess(cmd, 0, b"b" * 40 + b"\n")

    def popen_handler(cmd, *, stdout, stderr):
        stdout.write(
            b"summary: (done in 0.12 seconds)\n\xe2\x9c\x93 lint (0.12 seconds)\n"
        )
        return 0

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_handler))
    timestamps = iter([500, 100])
    monkeypatch.setattr(verify, "time_ns", lambda: next(timestamps))

    assert main(["verify", "--out", str(tmp_path)]) == 0
    (timing_path,) = tmp_path.glob("*/verify-timing.json")
    data = json.loads(timing_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 2
    assert data["timing_clock"] == "monotonic_perf_counter"
    assert data["time_source_verified"] is False
    assert data["started_at_ns"] == 500
    assert data["completed_at_ns"] is None
    assert data["clock_diagnostics"]["wall_clock_regression_observed"] is True
    assert data["clock_diagnostics"]["utc_elapsed_ns"] is None
    assert data["elapsed_seconds"] >= 0
    assert set(data["stages"]) == {
        "cli_preflight",
        "lefthook_native",
        "report_preparation",
    }
    for stage in data["stages"].values():
        assert stage["elapsed_seconds"] >= 0
    assert data["timing_boundaries"]["post_seal_io_excluded"] is True
    assert data["timing_boundaries"]["outer_launcher_startup_excluded"] is True
    assert not list(tmp_path.glob("*/verify-status.json"))


@pytest.mark.parametrize(
    ("seal_error", "report_status"),
    [("disk full", "verified"), ("replace failed", "missing")],
)
def test_verify_seal_failure_records_status_without_timing_receipt(
    tmp_path, monkeypatch, capsys, seal_error, report_status
):
    from test_pytest_report import report as producer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"core-tests"}]}}\n'
        ),
    )

    def run_git(cmd, **kwargs):
        assert cmd[0] == "git"
        return subprocess.CompletedProcess(cmd, 0, b"c" * 40 + b"\n")

    report_bytes = json.dumps(
        producer.summarize_pytest("", 0, "report unavailable")
    ).encode("utf-8")

    def popen_handler(cmd, *, stdout, stderr):
        stdout.write(b"summary: (done in 0.05 seconds)\n")
        export = Path(stdout.name).parent / "core-tests"
        export.mkdir()
        (export / "exit-code.txt").write_bytes(b"0\n")
        (export / "report.json").write_bytes(report_bytes)
        return 0

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_handler))
    original_native_output = verify._native_output
    hashed_children = []

    def track_native_output(path):
        if path.parent.name == "core-tests":
            hashed_children.append(path.name)
        return original_native_output(path)

    monkeypatch.setattr(verify, "_native_output", track_native_output)

    if report_status == "verified":
        original_write = verify._write_json_atomic

        def fail_on_receipt(path, payload):
            if path.name == "verify-timing.json":
                raise OSError(seal_error)
            return original_write(path, payload)

        monkeypatch.setattr(verify, "_write_json_atomic", fail_on_receipt)
    else:
        original_replace = verify.Path.replace

        def fail_timing_replace(self, target):
            if Path(target).name == "verify-timing.json":
                os.unlink(Path(target).parent / "core-tests" / "report.json")
                raise OSError(seal_error)
            return original_replace(self, target)

        monkeypatch.setattr(verify.Path, "replace", fail_timing_replace)
        monkeypatch.setattr(
            verify.Path,
            "unlink",
            lambda *a, **k: (_ for _ in ()).throw(OSError("unlink failed")),
        )

    assert main(["verify", "--out", str(tmp_path)]) == 1
    assert not list(tmp_path.glob("*/verify-timing.json"))
    (status_path,) = tmp_path.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "seal_failed"
    assert status_data["native_started"] is True
    assert status_data["native_exit_code"] == 0
    assert status_data["outer_exit_code"] == 1
    assert status_data["declared_verify_jobs"] == ["core-tests"]
    assert {
        ref["path"]: ref["sha256"]
        for ref in status_data["child_references"]["references"]
    } == {
        "core-tests/exit-code.txt": hashlib.sha256(b"0\n").hexdigest(),
        "core-tests/report.json": hashlib.sha256(report_bytes).hexdigest(),
    }
    assert sorted(hashed_children) == ["exit-code.txt", "report.json"]
    source = verify_report.build_verify_report(verify_dir=status_path.parent)[
        "sources"
    ][0]
    assert source["core_test_delivery_obligation"] == "required"
    child = source["child_references"]
    assert child["files"]["core-tests/report.json"]["status"] == report_status
    assert child["verification"] == (
        "verified" if report_status == "verified" else "file_verification_failed"
    )
    assert child["native_exit_code"] == 0
    assert source["evidence_complete"] is False
    assert status_data["time_source_verified"] is False
    assert status_data["elapsed_seconds"] >= 0
    assert status_data["error"]["message"] == seal_error
    assert f"timing receipt unavailable: {seal_error}" in capsys.readouterr().err


def test_verify_real_lefthook_parses_parallel_nested_groups_skips_and_failures(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "verify@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Verify Test"], cwd=repo, check=True)
    (repo / "lefthook.yml").write_text(
        """verify:
  parallel: true
  jobs:
    - name: pass-job
      run: echo pass
    - name: fail-job
      run: exit 2
    - name: skip-job
      skip: true
      run: echo never
    - name: outer-grp
      group:
        parallel: false
        jobs:
          - name: inner-ok
            run: echo inner
          - name: subgrp
            group:
              parallel: true
              jobs:
                - name: core-tests
                  run: echo deep
                - name: deep-skip
                  skip: true
                  run: echo deep-skip
    - group:
        parallel: true
        jobs:
          - name: unnamed-inner
            run: echo unnamed
""",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "lefthook.yml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    (repo / "lefthook-local.yml").write_text(
        "verify:\n  jobs:\n    - name: pass-job\n      run: echo local-override\n",
        encoding="utf-8",
    )

    out = tmp_path / "out"
    monkeypatch.chdir(repo)
    code = main(["verify", "--out", str(out)])
    assert code == 1
    (receipt_path,) = out.glob("*/verify-timing.json")
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert data["native_exit_code"] == 1
    summary = data["lefthook_summary"]
    assert summary["summary_present"] is True
    assert summary["root_parallel"] is True
    assert isinstance(summary["total_duration_seconds"], float)
    assert summary["total_duration_precision_seconds"] == 0.01

    by_name = {node["name"]: node for node in summary["items"]}
    assert by_name["pass-job"]["status"] == "passed"
    assert isinstance(by_name["pass-job"]["duration_seconds"], float)
    assert by_name["fail-job"]["status"] == "failed"
    assert isinstance(by_name["fail-job"]["duration_seconds"], float)
    assert by_name["skip-job"]["status"] == "skipped"
    assert by_name["skip-job"]["duration_seconds"] == "unknown"
    assert by_name["skip-job"]["skip_reason"] == "by condition"

    outer = by_name["outer-grp"]
    assert outer["kind"] == "group"
    assert outer["parallel"] is False
    outer_children = {c["name"]: c for c in outer["children"]}
    assert outer_children["inner-ok"]["status"] == "passed"
    subgrp = outer_children["subgrp"]
    assert subgrp["kind"] == "group"
    assert subgrp["parallel"] is True
    sub_children = {c["name"]: c for c in subgrp["children"]}
    assert sub_children["core-tests"]["path"] == ["outer-grp", "subgrp", "core-tests"]
    assert sub_children["core-tests"]["status"] == "passed"
    assert sub_children["deep-skip"]["status"] == "skipped"
    assert sub_children["deep-skip"]["duration_seconds"] == "unknown"

    unnamed = by_name["group (4)"]
    assert unnamed["kind"] == "group"
    assert unnamed["parallel"] is True
    assert [c["name"] for c in unnamed["children"]] == ["unnamed-inner"]
    assert summary["counts"] == {
        "passed": 4,
        "failed": 1,
        "skipped": 2,
        "unknown": 0,
    }
    assert "local-override" in (receipt_path.parent / "lefthook.stdout").read_text(
        encoding="utf-8"
    )
    assert "outer-grp/subgrp/core-tests" in data["declared_verify_jobs"]
    assert "core-tests" not in data["declared_verify_jobs"]
    source = verify_report.build_verify_report(verify_dir=receipt_path.parent)[
        "sources"
    ][0]
    assert source["core_test_delivery_obligation"] == "not_required"


def test_verify_output_open_and_spawn_failures_never_mark_native_started(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"lint","run":"echo ok"}]}}\n'
        ),
    )

    def run_git_ok(cmd, **kwargs):
        assert cmd[0] == "git"
        return subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n")

    class _SpawnFailPopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            raise FileNotFoundError("lefthook binary disappeared")

    monkeypatch.setattr(verify.subprocess, "run", run_git_ok)
    monkeypatch.setattr(verify.subprocess, "Popen", _SpawnFailPopen)
    out_spawn = tmp_path / "spawn-fail"
    assert main(["verify", "--out", str(out_spawn)]) == 1
    assert not list(out_spawn.glob("*/verify-timing.json"))
    (spawn_status_path,) = out_spawn.glob("*/verify-status.json")
    spawn_status = json.loads(spawn_status_path.read_text(encoding="utf-8"))
    assert spawn_status["status"] == "spawn_failed"
    assert spawn_status["native_started"] is False
    assert spawn_status["native_exit_code"] is None
    assert spawn_status["declared_verify_jobs"] == ["lint"]
    assert "child_references" not in spawn_status

    orig_open = verify.Path.open

    def fail_stderr_open(self, *args, **kwargs):
        if self.name == "lefthook.stderr" and "x" in (args[0] if args else ""):
            raise PermissionError("stderr blocked")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", run_git_ok)
    monkeypatch.setattr(verify.Path, "open", fail_stderr_open)
    out_open = tmp_path / "open-fail"
    assert main(["verify", "--out", str(out_open)]) == 1
    assert not list(out_open.glob("*/verify-timing.json"))
    (open_status_path,) = out_open.glob("*/verify-status.json")
    open_status = json.loads(open_status_path.read_text(encoding="utf-8"))
    assert open_status["status"] == "output_open_failed"
    assert open_status["native_started"] is False
    assert open_status["native_exit_code"] is None
    assert open_status["declared_verify_jobs"] == ["lint"]
    assert "child_references" not in open_status


def test_verify_report_preparation_interrupt_preserves_observed_native_exit(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"core-tests"}]}}\n'
        ),
    )

    def run_git(cmd, **kwargs):
        assert cmd[0] == "git"
        return subprocess.CompletedProcess(cmd, 0, b"d" * 40 + b"\n")

    original_report = b'{"state":"original"}\n'
    rewritten_report = b'{"state":"rewritten"}\n'

    def popen_exit_two(cmd, *, stdout, stderr):
        stdout.write(b"raw stdout\n")
        export = Path(stdout.name).parent / "core-tests"
        export.mkdir()
        (export / "exit-code.txt").write_bytes(b"2\n")
        (export / "report.json").write_bytes(original_report)
        return 2

    def interrupt_report_preparation(stdout_path, stderr_path, **kwargs):  # noqa: V107
        (stdout_path.parent / "core-tests" / "report.json").write_bytes(
            rewritten_report
        )
        raise KeyboardInterrupt

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_exit_two))
    monkeypatch.setattr(
        verify,
        "parse_lefthook_output",
        interrupt_report_preparation,
    )

    out = tmp_path / "prep-interrupt"
    assert main(["verify", "--out", str(out)]) == 130
    assert not list(out.glob("*/verify-timing.json"))
    (status_path,) = out.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "report_preparation_interrupted"
    assert status_data["native_started"] is True
    assert status_data["native_exit_code"] == 2
    assert status_data["native_exit_source"] == "observed_before_report_preparation"
    assert status_data["outer_exit_code"] == 130
    assert status_data["declared_verify_jobs"] == ["core-tests"]
    assert status_data["child_references"]["status"] == "recorded"
    original_digest = hashlib.sha256(original_report).hexdigest()
    assert {
        ref["path"]: ref["sha256"]
        for ref in status_data["child_references"]["references"]
    }["core-tests/report.json"] == original_digest
    source = verify_report.build_verify_report(verify_dir=status_path.parent)[
        "sources"
    ][0]
    assert source["core_test_delivery_obligation"] == "required"
    child = source["child_references"]
    assert child["verification"] == "file_verification_failed"
    report = child["files"]["core-tests/report.json"]
    assert report["status"] == "digest_mismatch"
    assert report["expected_sha256"] == original_digest
    assert report["observed_sha256"] == hashlib.sha256(rewritten_report).hexdigest()
    assert child["native_exit_code"] == 2
    assert source["evidence_complete"] is False
    assert status_data["stages"]["report_preparation"]["status"] == "interrupted"
    assert "verify interrupted; partial outputs in" in capsys.readouterr().err


def test_verify_unconfirmed_spawn_interrupt_reports_unknown_started(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"lint","run":"echo ok"}]}}\n'
        ),
    )

    def run_git(cmd, **kwargs):
        assert cmd[0] == "git"
        return subprocess.CompletedProcess(cmd, 0, b"e" * 40 + b"\n")

    class _InterruptSpawnPopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            raise KeyboardInterrupt()

    monkeypatch.setattr(verify.subprocess, "run", run_git)
    monkeypatch.setattr(verify.subprocess, "Popen", _InterruptSpawnPopen)
    out = tmp_path / "unknown-interrupt"
    assert main(["verify", "--out", str(out)]) == 130
    (status_path,) = out.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "interrupted"
    assert status_data["native_started"] == "unknown"
    assert status_data["started_at_ns"] is None
    assert status_data["native_exit_code"] is None
    assert status_data["native_exit_source"] == "unknown_spawn"
    assert status_data["outer_exit_code"] == 130
    assert status_data["declared_verify_jobs"] == ["lint"]
    assert status_data["stages"]["lefthook_native"]["status"] == "unknown"


def test_verify_post_spawn_wait_failure_marks_native_started_and_wait_failed(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(verify, "time_ns", lambda: 777)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"core-tests"}]}}\n'
        ),
    )
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"f" * 40 + b"\n"),
    )
    instances = []

    class _WaitFailPopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            self.terminated = False
            self.killed = False
            self._rc = None
            instances.append(self)
            export = Path(env["ECI_VERIFY_CORE_TESTS_OUT"])
            export.mkdir()
            (export / "exit-code.txt").write_bytes(b"2\n")

        def wait(self, timeout=None):
            if timeout is None:
                raise OSError("wait broken")
            return self._rc

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self._rc = -9

    monkeypatch.setattr(verify.subprocess, "Popen", _WaitFailPopen)
    out = tmp_path / "wait-fail"
    assert main(["verify", "--out", str(out)]) == 1
    assert not list(out.glob("*/verify-timing.json"))
    (status_path,) = out.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "wait_failed"
    assert status_data["native_started"] is True
    assert status_data["started_at_ns"] == 777
    assert status_data["native_exit_code"] == -9
    assert status_data["native_exit_source"] == "observed_after_terminate"
    assert status_data["stages"]["lefthook_native"]["status"] == "wait_failed"
    assert status_data["declared_verify_jobs"] == ["core-tests"]
    assert status_data["child_references"]["status"] == "incomplete"
    assert status_data["child_references"]["references"] == [
        {
            "path": "core-tests/exit-code.txt",
            "sha256": hashlib.sha256(b"2\n").hexdigest(),
        }
    ]
    assert instances[0].terminated is True
    assert instances[0].killed is True


def test_verify_post_spawn_interrupt_reaps_timeout_without_losing_interrupted_status(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(verify, "time_ns", lambda: 888)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"lint","run":"echo ok"}]}}\n'
        ),
    )
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"f" * 40 + b"\n"),
    )
    instances = []

    class _ReapTimeoutPopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            self.cmd = cmd
            self.terminated = False
            self.killed = False
            instances.append(self)

        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt()
            raise subprocess.TimeoutExpired(self.cmd, timeout)

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

    monkeypatch.setattr(verify.subprocess, "Popen", _ReapTimeoutPopen)
    out = tmp_path / "reap-timeout"
    assert main(["verify", "--out", str(out)]) == 130
    (status_path,) = out.glob("*/verify-status.json")
    status_data = json.loads(status_path.read_text(encoding="utf-8"))
    assert status_data["status"] == "interrupted"
    assert status_data["native_started"] is True
    assert status_data["started_at_ns"] == 888
    assert status_data["native_exit_code"] is None
    assert status_data["native_exit_source"] == "unobserved_after_terminate"
    assert status_data["outer_exit_code"] == 130
    assert status_data["stages"]["lefthook_native"]["status"] == "interrupted"
    assert instances[0].terminated is True
    assert instances[0].killed is True


def test_verify_interrupt_preserves_observed_exit_before_and_after_terminate(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(verify, "time_ns", lambda: 999)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd, **_kwargs: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"parallel":false,"jobs":[{"name":"lint","run":"echo ok"}]}}\n'
        ),
    )
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n"),
    )

    terminated_instances = []

    class _ObservedAfterTerminatePopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            stdout.write(b"\xe2\x94\x83 lint \xe2\x9d\xaf \n")
            stdout.flush()
            self._rc = None
            self.terminated = False
            terminated_instances.append(self)

        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt()
            return self._rc

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True
            self._rc = -15

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(verify.subprocess, "Popen", _ObservedAfterTerminatePopen)
    out_term = tmp_path / "after-term"
    assert main(["verify", "--out", str(out_term)]) == 130
    (status_term_path,) = out_term.glob("*/verify-status.json")
    status_term = json.loads(status_term_path.read_text(encoding="utf-8"))
    assert status_term["native_exit_code"] == -15
    assert status_term["native_exit_source"] == "observed_after_terminate"
    assert status_term["outer_exit_code"] == 130
    assert status_term["lefthook_summary"]["jobs"][0]["status"] == "unknown"
    assert status_term["lefthook_summary"]["counts"]["unknown"] == 1
    assert terminated_instances[0].terminated is True

    pre_exit_instances = []

    class _ObservedBeforeTerminatePopen:
        def __init__(self, cmd, *, stdout, stderr, env):
            self.terminated = False
            self.killed = False
            pre_exit_instances.append(self)

        def wait(self, timeout=None):
            raise KeyboardInterrupt()

        def poll(self):
            return 2

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

    monkeypatch.setattr(verify.subprocess, "Popen", _ObservedBeforeTerminatePopen)
    out_pre = tmp_path / "before-term"
    assert main(["verify", "--out", str(out_pre)]) == 130
    (status_pre_path,) = out_pre.glob("*/verify-status.json")
    status_pre = json.loads(status_pre_path.read_text(encoding="utf-8"))
    assert status_pre["native_exit_code"] == 2
    assert status_pre["native_exit_source"] == "observed_before_terminate"
    assert status_pre["outer_exit_code"] == 130
    assert pre_exit_instances[0].terminated is False
    assert pre_exit_instances[0].killed is False


def test_verify_report_projects_native_exit_source_and_started(tmp_path):
    natural_dir = tmp_path / "natural-exit"
    natural_dir.mkdir()
    (natural_dir / "verify-timing.json").write_text(
        json.dumps(
            {
                "kind": "engineering-ci-verify-timing",
                "schema_version": 1,
                "exit_code": 0,
                "native_exit_code": 0,
                "native_exit_source": "natural_exit",
                "outer_exit_code": 0,
                "native_started": True,
                "elapsed_seconds": 0.25,
                "stages": {
                    "lefthook_native": {"status": "passed", "elapsed_seconds": 0.2}
                },
                "lefthook_summary": {"status": "parsed", "counts": {"passed": 1}},
            }
        ),
        encoding="utf-8",
    )
    natural_rep = verify_report.build_verify_report(verify_dir=natural_dir)
    natural_src = natural_rep["sources"][0]
    assert natural_src["native_started"] is True
    assert natural_src["native_exit_code"] == 0
    assert natural_src["native_exit_source"] == "natural_exit"
    assert natural_src["outer_exit_code"] == 0
    assert natural_src.get("signal") is None
    assert natural_src.get("error") is None

    for label, status_payload in (
        (
            "before_term",
            {
                "kind": "engineering-ci-verify-status",
                "schema_version": 1,
                "status": "interrupted",
                "native_started": True,
                "native_exit_code": 2,
                "native_exit_source": "observed_before_terminate",
                "outer_exit_code": 130,
                "signal": "SIGINT",
                "error": None,
                "elapsed_seconds": 0.1,
            },
        ),
        (
            "after_term",
            {
                "kind": "engineering-ci-verify-status",
                "schema_version": 1,
                "status": "interrupted",
                "native_started": True,
                "native_exit_code": -15,
                "native_exit_source": "observed_after_terminate",
                "outer_exit_code": 130,
                "signal": "SIGINT",
                "error": None,
                "elapsed_seconds": 0.1,
            },
        ),
        (
            "unobserved_after_term",
            {
                "kind": "engineering-ci-verify-status",
                "schema_version": 1,
                "status": "interrupted",
                "native_started": True,
                "native_exit_code": None,
                "native_exit_source": "unobserved_after_terminate",
                "outer_exit_code": 130,
                "signal": "SIGINT",
                "error": "terminate timed out",
                "elapsed_seconds": 0.2,
            },
        ),
        (
            "unknown_spawn",
            {
                "kind": "engineering-ci-verify-status",
                "schema_version": 1,
                "status": "interrupted",
                "native_started": "unknown",
                "native_exit_code": None,
                "native_exit_source": "unknown_spawn",
                "outer_exit_code": 130,
                "signal": "SIGINT",
                "error": None,
                "elapsed_seconds": 0.01,
            },
        ),
    ):
        vdir = tmp_path / label
        vdir.mkdir()
        (vdir / "verify-status.json").write_text(
            json.dumps(status_payload), encoding="utf-8"
        )
        rep = verify_report.build_verify_report(verify_dir=vdir)
        src = rep["sources"][0]
        assert src["native_started"] == status_payload["native_started"], label
        assert src["native_exit_code"] == status_payload["native_exit_code"], label
        assert src["native_exit_source"] == status_payload["native_exit_source"], label
        assert src["outer_exit_code"] == status_payload["outer_exit_code"], label
        assert src.get("signal") == status_payload["signal"], label
        assert src.get("error") == status_payload["error"], label


def test_verify_records_explicit_native_exit_fields_and_non_emission_child_refs(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"parallel":true,"jobs":[{"name":"lint","run":"dagger check --check=lint"}]}}\n'
        ),
    )
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n"),
    )

    def popen_ok(cmd, *, stdout, stderr):
        stdout.write(
            b"summary: (done in 0.10 seconds)\n\xe2\x9c\x93 lint (0.10 seconds)\n"
        )
        return 0

    monkeypatch.setattr(verify.subprocess, "Popen", _make_fake_popen(popen_ok))
    out = tmp_path / "native-refs"
    assert main(["verify", "--out", str(out)]) == 0
    (inv_dir,) = [p for p in out.iterdir() if p.is_dir()]
    timing = json.loads((inv_dir / "verify-timing.json").read_text(encoding="utf-8"))
    assert timing["native_started"] is True
    assert timing["native_exit_source"] == "natural_exit"
    assert timing["outer_exit_code"] == 0
    assert timing["declared_verify_jobs"] == ["lint"]
    assert timing["child_references"]["status"] == "not_emitted"
    assert timing["child_references"]["job"] == "core-tests"
    assert timing["child_references"]["references"] == []

    rep = verify_report.build_verify_report(verify_dir=inv_dir)
    vsrc = rep["sources"][0]
    assert vsrc["native_started"] is True
    assert vsrc["native_exit_source"] == "natural_exit"
    assert vsrc["outer_exit_code"] == 0
    assert vsrc["timing_receipt_present"] is True
    assert vsrc["status_receipt_present"] is False
    assert vsrc["child_references"]["status"] == "not_emitted"


def test_verify_consumes_its_core_artifact_and_checks_the_original_exit(
    tmp_path, monkeypatch
):
    from test_pytest_report import report as producer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(verify, "_lefthook_binary", lambda: "lefthook")
    _force_unmanaged_lefthook(monkeypatch)
    monkeypatch.setattr(
        verify.subprocess,
        "check_output",
        lambda cmd: (
            b"2.2.2\n"
            if cmd[1] == "version"
            else b'{"verify":{"jobs":[{"name":"core-tests"}]}}'
        ),
    )
    monkeypatch.setattr(
        verify.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n"),
    )
    calls = []

    class CoreExport(_make_fake_popen(lambda *args, **kwargs: 1)):
        def __init__(self, cmd, *, stdout, stderr, env):
            super().__init__(cmd, stdout=stdout, stderr=stderr, env=env)
            calls.append(cmd)
            bundle = Path(env["ECI_VERIFY_CORE_TESTS_OUT"])
            bundle.mkdir()
            (bundle / "exit-code.txt").write_text("1\n", encoding="utf-8")
            report = producer.summarize_pytest(
                "", 1, "pytest failed before writing JUnit"
            )
            (bundle / "report.json").write_text(json.dumps(report), encoding="utf-8")

    monkeypatch.setattr(verify.subprocess, "Popen", CoreExport)
    assert main(["verify", "--out", str(tmp_path)]) == 1
    assert len(calls) == 1
    (invocation,) = tmp_path.iterdir()
    source = verify_report.build_verify_report(verify_dir=invocation)["sources"][0]
    child = source["child_references"]
    assert child["verification"] == "verified"
    assert child["native_exit_code"] == 1
    assert child["report"]["report_available"] is False
    native_exit = invocation / "core-tests" / "exit-code.txt"
    native_exit.write_text("0\n", encoding="utf-8")
    source = verify_report.build_verify_report(verify_dir=invocation)["sources"][0]
    assert source["child_references"]["verification"] == "file_verification_failed"
    assert source["native_exit_code"] == 1
