"""Real-child and domain-limit tests for E15 bounded GitHub CLI streaming I/O.

These tests spawn controlled local Python child processes (no network calls and
no real GitHub credentials) to verify incremental byte bounds, UTF-8 multi-byte
boundaries, distinct transport vs Artifact Archive limits, truncation/non-zero
failure handling, and timeout process cleanup.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from engineering_ci import github_cli
from engineering_ci.github_cli import (
    ARTIFACT_ARCHIVE_MAX_BYTES,
    ASSET_MAX_BYTES,
    DIAGNOSTIC_STDERR_MAX_BYTES,
    METADATA_MAX_BYTES,
    STEP_LOG_MAX_BYTES,
    ApiError,
    GitHub,
    OutputLimitExceeded,
    run_bounded_command,
)
from engineering_ci.release import request

REPOSITORY = "example/ci"


def _write_fake_gh(tmp_path: Path) -> Path:
    """Create a controlled Python executable double for native ``gh``."""
    script = tmp_path / "fake_gh.py"
    script.write_text(
        textwrap.dedent(
            """\
            import json
            import os
            import sys
            import time
            from pathlib import Path

            mode = os.environ["ECI_FAKE_GH_MODE"]
            marker_raw = os.environ.get("ECI_FAKE_GH_MARKER")
            marker = Path(marker_raw) if marker_raw else None
            pid_file_raw = os.environ.get("ECI_FAKE_GH_PID_FILE")
            if pid_file_raw:
                Path(pid_file_raw).write_text(str(os.getpid()), encoding="ascii")

            if mode == "stream_oversize_metadata":
                # Emit 3,145,737 bytes (~3 MiB) of valid JSON in chunks, recording
                # how many bytes actually flushed before broken-pipe / kill.
                target_total = 3_145_737
                prefix = b'{"blob":"'
                suffix = b'"}'
                payload_len = target_total - len(prefix) - len(suffix)
                written = 0
                try:
                    sys.stdout.buffer.write(prefix)
                    sys.stdout.buffer.flush()
                    written += len(prefix)
                    chunk = b"a" * 16384
                    remaining = payload_len
                    while remaining > 0:
                        part = chunk[:remaining]
                        sys.stdout.buffer.write(part)
                        sys.stdout.buffer.flush()
                        written += len(part)
                        remaining -= len(part)
                    sys.stdout.buffer.write(suffix)
                    sys.stdout.buffer.flush()
                    written += len(suffix)
                    if marker is not None:
                        marker.write_text(f"completed:{written}", encoding="ascii")
                except BaseException:
                    if marker is not None:
                        marker.write_text(f"interrupted:{written}", encoding="ascii")
                    raise

            elif mode == "utf8_multibyte_over_bytes_under_chars":
                # 600,008 chars total (under 1,048,576 chars) but 1,200,008 UTF-8 bytes
                # (> 1,048,576 bytes) using 2-byte UTF-8 U+00E9 ('é').
                payload = ('{"s":"' + ("\\u00e9" * 600_000) + '"}').encode("utf-8")
                assert len(payload.decode("utf-8")) == 600_008
                assert len(payload) == 1_200_008
                sys.stdout.buffer.write(payload)
                sys.stdout.buffer.flush()

            elif mode == "utf8_exact_metadata_limit":
                # Exact 1,048,576 UTF-8 bytes containing 2-, 3-, and 4-byte UTF-8 code points.
                prefix = '{"s":"'
                suffix = '"}'
                sample = "\\u00e9\\u4e2d\\U0001f680"  # 2 + 3 + 4 = 9 UTF-8 bytes
                budget = 1024 * 1024 - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
                repeats, remainder = divmod(budget, len(sample.encode("utf-8")))
                body = prefix + (sample * repeats) + ("x" * remainder) + suffix
                encoded = body.encode("utf-8")
                assert len(encoded) == 1024 * 1024
                sys.stdout.buffer.write(encoded)
                sys.stdout.buffer.flush()

            elif mode == "invalid_utf8_metadata":
                sys.stdout.buffer.write(b'{"k":"\\xff\\xfe"}')
                sys.stdout.buffer.flush()

            elif mode == "truncated_json":
                sys.stdout.buffer.write(b'{"incomplete": [1, 2')
                sys.stdout.buffer.flush()

            elif mode == "echo_stdin_json":
                raw_in = sys.stdin.buffer.read()
                parsed = json.loads(raw_in.decode("utf-8"))
                out = json.dumps({"echo": parsed, "argv": sys.argv[1:]}).encode("utf-8")
                sys.stdout.buffer.write(out)
                sys.stdout.buffer.flush()

            elif mode == "exact_size_bytes":
                size = int(os.environ["ECI_FAKE_GH_SIZE"])
                chunk = b"Z" * 16384
                remaining = size
                while remaining > 0:
                    part = chunk[:remaining]
                    sys.stdout.buffer.write(part)
                    sys.stdout.buffer.flush()
                    remaining -= len(part)

            elif mode == "empty_stdout":
                pass

            elif mode == "nonzero_http_403":
                sys.stdout.buffer.write(b'{"secret":"TOP_SECRET_STDOUT"}')
                sys.stdout.buffer.flush()
                sys.stderr.buffer.write(b"gh: TOP_SECRET_STDERR (HTTP 403)\\n")
                sys.stderr.buffer.flush()
                raise SystemExit(1)

            elif mode == "stderr_oversize":
                chunk = b"SECRET_ERR_LINE_" * 1024
                for _ in range(32):
                    sys.stderr.buffer.write(chunk)
                    sys.stderr.buffer.flush()
                raise SystemExit(1)

            elif mode == "sleep_forever":
                sys.stdout.buffer.write(b'{"partial_secret":"DO_NOT_LEAK"')
                sys.stdout.buffer.flush()
                sys.stderr.buffer.write(b"DO_NOT_LEAK_STDERR")
                sys.stderr.buffer.flush()
                time.sleep(30)

            elif mode == "repo_view_ok":
                sys.stdout.buffer.write(b'{"nameWithOwner":"example/ci"}')
                sys.stdout.buffer.flush()

            elif mode == "dispatch_oversize":
                header = b"HTTP/2.0 200 OK\\r\\ncontent-type: application/json\\r\\n\\r\\n"
                sys.stdout.buffer.write(header)
                chunk = b"A" * 16384
                for _ in range(128):
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()

            elif mode == "step_log_bom":
                sys.stdout.buffer.write(b"\\xef\\xbb\\xbfstep output\\n")
                sys.stdout.buffer.flush()

            elif mode in (
                "grandchild_hold_stdout",
                "grandchild_hold_stderr",
                "grandchild_hold_stdout_nonzero",
                "grandchild_hold_stdout_overflow",
                "grandchild_hold_stdin_stdout_overflow",
                "grandchild_hold_stdin_stderr_overflow",
            ):
                import subprocess as _sp

                delay = float(os.environ.get("ECI_FAKE_GH_HOLD_SECONDS", "4.0"))
                gc_pid_file = os.environ.get("ECI_FAKE_GH_GC_PID_FILE")
                exit_code = int(os.environ.get("ECI_FAKE_GH_EXIT_CODE", "0"))
                tail = os.environ.get("ECI_FAKE_GH_TAIL", "TAIL")
                if mode in (
                    "grandchild_hold_stdin_stdout_overflow",
                    "grandchild_hold_stdin_stderr_overflow",
                ):
                    child_code = f"import time; time.sleep({delay!r})"
                    gc = _sp.Popen(
                        [sys.executable, "-c", child_code],
                        stdin=sys.stdin,
                        stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL,
                        close_fds=False,
                    )
                    if gc_pid_file:
                        Path(gc_pid_file).write_text(str(gc.pid), encoding="ascii")
                    is_err = mode == "grandchild_hold_stdin_stderr_overflow"
                    target_buf = sys.stderr.buffer if is_err else sys.stdout.buffer
                    chunk = b"X" * 16384
                    repeat = 6 if is_err else 70
                    for _ in range(repeat):
                        try:
                            target_buf.write(chunk)
                            target_buf.flush()
                        except OSError:
                            break
                    raise SystemExit(0)
                if mode == "grandchild_hold_stdout_overflow":
                    # Spawn a sleeper holding stdout open, emit > 1 MiB, then exit.
                    child_code = (
                        f"import time; time.sleep({delay!r})"
                    )
                    gc = _sp.Popen(
                        [sys.executable, "-c", child_code],
                        stdin=_sp.DEVNULL,
                        stdout=sys.stdout,
                        stderr=_sp.DEVNULL,
                        close_fds=False,
                    )
                    if gc_pid_file:
                        Path(gc_pid_file).write_text(str(gc.pid), encoding="ascii")
                    chunk = b"X" * 16384
                    for _ in range(70):
                        try:
                            sys.stdout.buffer.write(chunk)
                            sys.stdout.buffer.flush()
                        except OSError:
                            break
                    raise SystemExit(0)

                is_stderr = mode == "grandchild_hold_stderr"
                target = "stderr" if is_stderr else "stdout"
                child_code = (
                    f"import sys, time; time.sleep({delay!r}); "
                    f"sys.{target}.buffer.write({tail.encode('utf-8')!r}); "
                    f"sys.{target}.buffer.flush()"
                )
                if is_stderr:
                    sys.stderr.buffer.write(b"HEAD:")
                    sys.stderr.buffer.flush()
                    gc = _sp.Popen(
                        [sys.executable, "-c", child_code],
                        stdin=_sp.DEVNULL,
                        stdout=_sp.DEVNULL,
                        stderr=sys.stderr,
                        close_fds=False,
                    )
                else:
                    sys.stdout.buffer.write(b"HEAD:")
                    sys.stdout.buffer.flush()
                    gc = _sp.Popen(
                        [sys.executable, "-c", child_code],
                        stdin=_sp.DEVNULL,
                        stdout=sys.stdout,
                        stderr=_sp.DEVNULL,
                        close_fds=False,
                    )
                if gc_pid_file:
                    Path(gc_pid_file).write_text(str(gc.pid), encoding="ascii")
                raise SystemExit(exit_code)

            else:
                raise SystemExit(f"unknown mode: {mode}")
            """
        ),
        encoding="utf-8",
    )
    return script


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(
            SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_metadata_streaming_rejects_oversize_child_before_full_write(
    tmp_path, monkeypatch
):
    script = _write_fake_gh(tmp_path)
    marker = tmp_path / "marker.txt"
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "stream_oversize_metadata")
    monkeypatch.setenv("ECI_FAKE_GH_MARKER", str(marker))

    with pytest.raises(
        OutputLimitExceeded, match="GitHub metadata exceeds limit"
    ) as err:
        GitHub(REPOSITORY)("actions/runs/1")

    assert err.value.stream == "stdout"
    assert err.value.limit_bytes == METADATA_MAX_BYTES
    assert err.value.observed_bytes == METADATA_MAX_BYTES + 1
    if marker.exists():
        # Must never finish streaming all 3,145,737 bytes.
        assert not marker.read_text(encoding="ascii").startswith("completed:")


def test_metadata_rejects_multibyte_utf8_over_byte_limit_even_under_char_limit(
    tmp_path, monkeypatch
):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "utf8_multibyte_over_bytes_under_chars")

    with pytest.raises(
        OutputLimitExceeded, match="GitHub metadata exceeds limit"
    ) as err:
        GitHub(REPOSITORY)("actions/runs/2")

    assert err.value.limit_bytes == METADATA_MAX_BYTES
    assert err.value.observed_bytes == METADATA_MAX_BYTES + 1


def test_metadata_accepts_exact_1mib_multibyte_utf8_and_stdin_post(
    tmp_path, monkeypatch
):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "utf8_exact_metadata_limit")

    payload = GitHub(REPOSITORY)("actions/runs/3")
    assert isinstance(payload, dict)
    assert (
        len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )
        == METADATA_MAX_BYTES
    )

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "echo_stdin_json")
    echoed = GitHub(REPOSITORY)("issues/1/comments", method="POST", data={"body": "ok"})
    assert isinstance(echoed, dict)
    assert echoed["echo"] == {"body": "ok"}
    assert "--input" in echoed["argv"]


def test_metadata_rejects_invalid_utf8_and_truncated_json(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "invalid_utf8_metadata")
    with pytest.raises(ValueError, match="UTF-8"):
        GitHub(REPOSITORY)("actions/runs/4")

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "truncated_json")
    with pytest.raises(ValueError):
        GitHub(REPOSITORY)("actions/runs/5")


def test_domain_limits_distinguish_transport_metadata_asset_log_and_artifact_archive(
    tmp_path, monkeypatch
):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "exact_size_bytes")
    client = GitHub(REPOSITORY)

    # 1.5 MiB: above 1 MiB transport/asset/log limits, within 2 MiB artifact archive limit.
    mid_size = 1536 * 1024
    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(mid_size))
    assert len(client.artifact_archive(42)) == mid_size

    with pytest.raises(
        OutputLimitExceeded, match="Manifest asset exceeds limit"
    ) as asset_err:
        client.download_bytes(42)
    assert asset_err.value.limit_bytes == ASSET_MAX_BYTES

    with pytest.raises(
        OutputLimitExceeded, match="Actions step log exceeds limit or is empty"
    ) as log_err:
        client.job_step_log(10, 1)
    assert log_err.value.limit_bytes == STEP_LOG_MAX_BYTES

    # Exact 2 MiB archive passes; 2 MiB + 1 byte is rejected mid-stream.
    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(ARTIFACT_ARCHIVE_MAX_BYTES))
    assert len(client.artifact_archive(42)) == ARTIFACT_ARCHIVE_MAX_BYTES

    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(ARTIFACT_ARCHIVE_MAX_BYTES + 1))
    with pytest.raises(
        OutputLimitExceeded,
        match="Validation Manifest archive exceeds limit or is empty",
    ) as archive_err:
        client.artifact_archive(42)
    assert archive_err.value.limit_bytes == ARTIFACT_ARCHIVE_MAX_BYTES
    assert archive_err.value.observed_bytes == ARTIFACT_ARCHIVE_MAX_BYTES + 1

    # Exact 1 MiB asset passes; 1 MiB + 1 byte fails.
    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(ASSET_MAX_BYTES))
    assert len(client.download_bytes(42)) == ASSET_MAX_BYTES
    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(ASSET_MAX_BYTES + 1))
    with pytest.raises(OutputLimitExceeded, match="Manifest asset exceeds limit"):
        client.download_bytes(42)


def test_empty_responses_and_step_log_bom_real_child(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    client = GitHub(REPOSITORY)

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "empty_stdout")
    assert client("releases/assets/1", method="DELETE") is None
    with pytest.raises(ValueError):
        client("releases/tags/v0.1.0")
    with pytest.raises(ValueError, match="exceeds limit or is empty"):
        client.artifact_archive(1)
    with pytest.raises(ValueError, match="exceeds limit or is empty"):
        client.job_step_log(1, 1)

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "step_log_bom")
    assert client.job_step_log(1, 2) == "step output\n"


def test_nonzero_redacts_secrets_and_oversize_stderr_is_bounded(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    client = GitHub(REPOSITORY)

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "nonzero_http_403")
    with pytest.raises(ApiError) as api_err:
        client("actions/runs/9")
    assert api_err.value.status == 403
    assert "TOP_SECRET_STDOUT" not in str(api_err.value)
    assert "TOP_SECRET_STDERR" not in str(api_err.value)

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "stderr_oversize")
    with pytest.raises(OutputLimitExceeded) as stderr_err:
        client("actions/runs/10")
    assert stderr_err.value.stream == "stderr"
    assert stderr_err.value.limit_bytes == DIAGNOSTIC_STDERR_MAX_BYTES
    assert "SECRET_ERR_LINE" not in str(stderr_err.value)


def test_timeout_kills_and_reaps_child_without_leaking_buffers(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "sleep_forever")
    monkeypatch.setenv("ECI_FAKE_GH_PID_FILE", str(pid_file))

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as timeout_err:
        run_bounded_command(
            [sys.executable, str(script)],
            max_stdout_bytes=METADATA_MAX_BYTES,
            timeout=0.35,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert timeout_err.value.output is None
    assert timeout_err.value.stderr is None
    assert "DO_NOT_LEAK" not in str(timeout_err.value)
    if pid_file.exists():
        child_pid = int(pid_file.read_text(encoding="ascii").strip())
        # Give the OS a brief moment to release handle state after reap.
        deadline = time.monotonic() + 2.0
        while _pid_exists(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_exists(child_pid)


def test_repository_and_dispatch_enforce_bounded_io(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "repo_view_ok")
    assert github_cli.repository() == REPOSITORY

    monkeypatch.setenv("ECI_FAKE_GH_MODE", "stream_oversize_metadata")
    with pytest.raises(OutputLimitExceeded, match="GitHub metadata exceeds limit"):
        github_cli.repository()

    # Oversize dispatch response must fail closed as UncertainDispatch and preserve intent.
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "dispatch_oversize")
    intent_path = tmp_path / "intent.json"
    identity = {
        "version": "0.7.0",
        "tag": "v0.7.0",
        "commit_sha": "a" * 40,
        "ref": "refs/heads/main",
    }
    with pytest.raises(
        request.UncertainDispatch, match="dispatch_transport_interrupted"
    ):
        request.dispatch(GitHub(REPOSITORY), identity, "publish", path=intent_path)
    assert intent_path.exists()


@pytest.mark.parametrize("read_error", [PermissionError, FileNotFoundError])
def test_dispatch_response_read_failure_preserves_intent(
    tmp_path, monkeypatch, read_error
):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "echo_stdin_json")
    popen = subprocess.Popen
    responses = []
    launches = []

    class FailingResponse:
        def __init__(self, stream):
            self.stream = stream

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            if data := self.stream.read(size):
                responses.append(
                    data
                )  # The child echoes only after reading the request.
                raise read_error("reading the dispatch response")
            return data

        def close(self):
            self.stream.close()

    def start_child(*args, **kwargs):
        child = popen(*args, **kwargs)
        launches.append(child)
        child.stdout = FailingResponse(child.stdout)
        return child

    monkeypatch.setattr(github_cli.subprocess, "Popen", start_child)
    identity = {
        "version": "0.7.0",
        "tag": "v0.7.0",
        "commit_sha": "a" * 40,
        "ref": "refs/heads/main",
    }
    intent_path = tmp_path / "intent.json"
    api = GitHub(REPOSITORY)

    with pytest.raises(
        request.UncertainDispatch, match="dispatch_transport_interrupted"
    ):
        request.dispatch(api, identity, "publish", path=intent_path)
    assert responses
    assert request.read_request(intent_path)["run_id"] is None

    with pytest.raises(request.UncertainDispatch, match="dispatch_result_unknown"):
        request.dispatch(api, identity, "publish", path=intent_path)
    assert len(launches) == 1


def _terminate_pid_if_alive(pid_file: Path) -> None:
    if not pid_file.exists():
        return
    import signal

    pid = int(pid_file.read_text(encoding="ascii").strip())
    if _pid_exists(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 2.0
        while _pid_exists(pid) and time.monotonic() < deadline:
            time.sleep(0.05)


def test_subprocess_run_monkeypatch_does_not_bypass_streaming_popen(
    tmp_path, monkeypatch
):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "utf8_multibyte_over_bytes_under_chars")

    def forbid_subprocess_run(*_args, **_kwargs):
        raise AssertionError("run_bounded_command must not fall back to subprocess.run")

    monkeypatch.setattr(github_cli.subprocess, "run", forbid_subprocess_run)
    with pytest.raises(OutputLimitExceeded, match="GitHub metadata exceeds limit"):
        GitHub(REPOSITORY)("actions/runs/99")


@pytest.mark.parametrize(
    "mode",
    ["grandchild_hold_stdout", "grandchild_hold_stderr"],
)
def test_grandchild_inherited_pipe_cannot_exceed_command_timeout(
    tmp_path, monkeypatch, mode
):
    """Review 6462199049 P2: shared deadline bounds pipe collection after child exits."""
    script = _write_fake_gh(tmp_path)
    gc_pid_file = tmp_path / f"{mode}.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", mode)
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "4.0")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_file))

    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as timeout_err:
            run_bounded_command(
                [sys.executable, str(script)],
                max_stdout_bytes=METADATA_MAX_BYTES,
                timeout=0.5,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert timeout_err.value.output is None
        assert timeout_err.value.stderr is None
    finally:
        _terminate_pid_if_alive(gc_pid_file)


def test_grandchild_inherited_pipe_within_timeout_returns_complete_output_and_exit(
    tmp_path, monkeypatch
):
    """Review 6462199049 P2 controls: delayed close inside timeout, non-zero, and overflow."""
    script = _write_fake_gh(tmp_path)

    # Short delayed close inside timeout returns full output.
    gc_pid_ok = tmp_path / "ok.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "grandchild_hold_stdout")
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "0.15")
    monkeypatch.setenv("ECI_FAKE_GH_EXIT_CODE", "0")
    monkeypatch.setenv("ECI_FAKE_GH_TAIL", "COMPLETE")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_ok))
    try:
        res_ok = run_bounded_command(
            [sys.executable, str(script)],
            max_stdout_bytes=METADATA_MAX_BYTES,
            timeout=3.0,
        )
        assert res_ok.returncode == 0
        assert res_ok.stdout == b"HEAD:COMPLETE"
    finally:
        _terminate_pid_if_alive(gc_pid_ok)

    # Non-zero direct child exit with delayed grandchild close inside timeout is preserved.
    gc_pid_nz = tmp_path / "nz.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "grandchild_hold_stdout_nonzero")
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "0.15")
    monkeypatch.setenv("ECI_FAKE_GH_EXIT_CODE", "7")
    monkeypatch.setenv("ECI_FAKE_GH_TAIL", "ERRTAIL")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_nz))
    try:
        res_nz = run_bounded_command(
            [sys.executable, str(script)],
            max_stdout_bytes=METADATA_MAX_BYTES,
            timeout=3.0,
        )
        assert res_nz.returncode == 7
        assert res_nz.stdout == b"HEAD:ERRTAIL"
    finally:
        _terminate_pid_if_alive(gc_pid_nz)

    # Overflow stops immediately even when a grandchild keeps stdout open past timeout.
    gc_pid_ov = tmp_path / "ov.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "grandchild_hold_stdout_overflow")
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "4.0")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_ov))
    started = time.monotonic()
    try:
        with pytest.raises(OutputLimitExceeded) as err:
            run_bounded_command(
                [sys.executable, str(script)],
                max_stdout_bytes=METADATA_MAX_BYTES,
                timeout=3.0,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert err.value.stream == "stdout"
        assert err.value.observed_bytes == METADATA_MAX_BYTES + 1
    finally:
        _terminate_pid_if_alive(gc_pid_ov)


def test_run_log_timeout_with_grandchild_stderr(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    gc_pid_file = tmp_path / "runlog.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "grandchild_hold_stderr")
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "4.0")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_file))

    started = time.monotonic()
    try:
        with (
            (tmp_path / "run_timeout.log").open("wb") as handle,
            pytest.raises(subprocess.TimeoutExpired),
        ):
            run_bounded_command(
                [sys.executable, str(script)],
                stdout_stream=handle,
                max_stdout_bytes=None,
                timeout=0.5,
            )
        assert (time.monotonic() - started) < 2.0
    finally:
        _terminate_pid_if_alive(gc_pid_file)


def test_run_log_streams_to_file_and_bounds_stderr(tmp_path, monkeypatch):
    script = _write_fake_gh(tmp_path)
    monkeypatch.setattr(github_cli, "_GH_COMMAND", (sys.executable, str(script)))
    client = GitHub(REPOSITORY)

    # Stream > 1 MiB directly to file handle (not buffered in RAM).
    out_file = tmp_path / "run.log"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "exact_size_bytes")
    monkeypatch.setenv("ECI_FAKE_GH_SIZE", str(1536 * 1024))
    with out_file.open("wb") as handle:
        client.run_log(123, 1, handle)
    assert out_file.stat().st_size == 1536 * 1024

    # Oversize stderr during run_log is still killed and rejected.
    monkeypatch.setenv("ECI_FAKE_GH_MODE", "stderr_oversize")
    with (
        (tmp_path / "run_err.log").open("wb") as handle,
        pytest.raises(OutputLimitExceeded) as stderr_err,
    ):
        client.run_log(123, 1, handle)
    assert stderr_err.value.stream == "stderr"
    assert stderr_err.value.limit_bytes == DIAGNOSTIC_STDERR_MAX_BYTES


@pytest.mark.parametrize(
    ("mode", "expected_stream", "expected_limit"),
    [
        ("grandchild_hold_stdin_stdout_overflow", "stdout", METADATA_MAX_BYTES),
        (
            "grandchild_hold_stdin_stderr_overflow",
            "stderr",
            DIAGNOSTIC_STDERR_MAX_BYTES,
        ),
    ],
)
def test_overflow_with_blocked_grandchild_stdin_uses_cleanup_grace_not_deadline(
    tmp_path, monkeypatch, mode, expected_stream, expected_limit
):
    """Review 6480608170 P3 (E15-overflow-waits-stdin-worker)."""
    script = _write_fake_gh(tmp_path)
    gc_pid_file = tmp_path / f"{mode}.gc.pid"
    monkeypatch.setenv("ECI_FAKE_GH_MODE", mode)
    monkeypatch.setenv("ECI_FAKE_GH_HOLD_SECONDS", "4.0")
    monkeypatch.setenv("ECI_FAKE_GH_GC_PID_FILE", str(gc_pid_file))

    started = time.monotonic()
    try:
        with pytest.raises(OutputLimitExceeded) as err:
            run_bounded_command(
                [sys.executable, str(script)],
                input_bytes=b"A" * (256 * 1024),
                max_stdout_bytes=METADATA_MAX_BYTES,
                max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
                timeout=4.0,
            )
        elapsed = time.monotonic() - started
        assert err.value.stream == expected_stream
        assert err.value.limit_bytes == expected_limit
        assert err.value.observed_bytes == expected_limit + 1
        assert elapsed < 2.0
    finally:
        _terminate_pid_if_alive(gc_pid_file)


@pytest.mark.parametrize("raise_broken_pipe", [False, True])
def test_reader_oserror_reraised_unless_expected_pipe_close(
    monkeypatch, raise_broken_pipe
):
    """Review 6480608170 P3 (E15-reader-oserror-swallowed)."""

    class _FaultyStream:
        def __init__(self, first: bytes, exc: OSError | None) -> None:
            self._chunks = [first]
            self._exc = exc

        def fileno(self) -> int:
            raise ValueError("synthetic stream")

        def read(self, _size: int = -1) -> bytes:
            if self._chunks:
                return self._chunks.pop(0)
            if self._exc is not None:
                exc = self._exc
                self._exc = None
                raise exc
            return b""

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self, *_args, **_kwargs) -> None:
            self.stdin = None
            err = (
                BrokenPipeError(32, "broken pipe")
                if raise_broken_pipe
                else OSError(5, "simulated stream I/O error")
            )
            self.stdout = _FaultyStream(b"PART1:", err)
            self.stderr = _FaultyStream(b"", None)

        def poll(self) -> int:
            return 120

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 120

        def kill(self) -> None:
            pass

    monkeypatch.setattr(github_cli.subprocess, "Popen", _FakeProc)
    if raise_broken_pipe:
        res = run_bounded_command(["fake"], max_stdout_bytes=1024, timeout=2.0)
        assert res.returncode == 120
        assert res.stdout == b"PART1:"
    else:
        with pytest.raises(OSError, match="simulated stream I/O error") as exc_info:
            run_bounded_command(["fake"], max_stdout_bytes=1024, timeout=2.0)
        assert exc_info.value.errno == 5


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PeekNamedPipe only")
def test_windows_peek_pipe_error_reraised_and_signature_declared(monkeypatch):
    """Review 6480608170 P3 + observation: WinDLL last_error/argtypes and OSError propagation."""
    if sys.platform != "win32":
        pytest.skip("Windows PeekNamedPipe only")
    import ctypes
    from ctypes import wintypes

    assert github_cli._windows_peek_pipe(-1) == (False, None)
    assert github_cli._WIN_PEEK_NAMED_PIPE is not None
    assert github_cli._WIN_PEEK_NAMED_PIPE.argtypes is not None
    assert len(github_cli._WIN_PEEK_NAMED_PIPE.argtypes) == 6
    assert github_cli._WIN_PEEK_NAMED_PIPE.restype is wintypes.BOOL

    def fake_peek(_handle, _buf, _size, _read, _avail, _left):
        ctypes.set_last_error(5)
        return 0

    monkeypatch.setattr(github_cli, "_WIN_PEEK_NAMED_PIPE", fake_peek)
    with pytest.raises(OSError, match="PeekNamedPipe failed \\(error 5\\)"):
        github_cli._windows_peek_pipe(1234)


def test_popen_start_failure_reaps_without_joining_unstarted_threads(monkeypatch):
    """Review 6480608170 observation: Popen inside try cleans up if Thread.start fails."""
    import threading

    closed: list[str] = []
    killed: list[bool] = []
    waited: list[bool] = []

    class _Stream:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    class _StubProc:
        def __init__(self, *_args, **_kwargs) -> None:
            self.stdin = _Stream("stdin")
            self.stdout = _Stream("stdout")
            self.stderr = _Stream("stderr")
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else -9

        def kill(self) -> None:
            killed.append(True)
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            waited.append(True)
            self._alive = False
            return -9

    def fail_start(self) -> None:
        raise RuntimeError("simulated thread start failure")

    monkeypatch.setattr(github_cli.subprocess, "Popen", _StubProc)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="simulated thread start failure"):
        run_bounded_command(
            ["fake"],
            input_bytes=b"hello",
            max_stdout_bytes=1024,
            timeout=2.0,
        )
    assert killed == [True]
    assert waited == [True]
    assert set(closed) == {"stdin", "stdout", "stderr"}
