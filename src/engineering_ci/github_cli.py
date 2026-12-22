"""Native gh API and Release Asset calls with bounded streaming byte I/O."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import IO, Any

METADATA_MAX_BYTES = 1024 * 1024
ASSET_MAX_BYTES = 1024 * 1024
ARTIFACT_ARCHIVE_MAX_BYTES = 2 * 1024 * 1024
STEP_LOG_MAX_BYTES = 1024 * 1024
DIAGNOSTIC_STDERR_MAX_BYTES = 64 * 1024
COMMAND_OUTPUT_MAX_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 16 * 1024

_GH_COMMAND: tuple[str, ...] = ("gh",)
_REAL_SUBPROCESS_RUN = subprocess.run


def gh_command(*parts: str) -> list[str]:
    """Build a native ``gh`` invocation argv without altering permissions."""
    return [*_GH_COMMAND, *parts]


class ApiError(RuntimeError):
    def __init__(self, status: int | None = None, *, exit_code: int = 1) -> None:
        self.status = status
        self.exit_code = exit_code if exit_code >= 0 else 128 - exit_code
        super().__init__(f"GitHub request failed (HTTP {status or 'unavailable'})")


class OutputLimitExceeded(ValueError):
    """Subprocess output exceeded its configured byte limit during reading."""

    def __init__(
        self,
        message: str,
        *,
        stream: str = "stdout",
        limit_bytes: int,
        observed_bytes: int,
    ) -> None:
        self.stream = stream
        self.limit_bytes = limit_bytes
        self.observed_bytes = observed_bytes
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class BoundedCommandResult:
    """Result of a bounded subprocess read with raw stdout/stderr bytes."""

    args: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_observed_bytes: int = 0
    stderr_observed_bytes: int = 0


def _coerce_bytes(value: object) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    raise TypeError("Subprocess output must be bytes or str")


def _safe_kill(proc: subprocess.Popen[bytes], lock: threading.Lock) -> None:
    with lock:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()


def _write_stdin_stream(stream: IO[bytes], payload: bytes) -> None:
    try:
        view = memoryview(payload)
        written = 0
        total = len(view)
        while written < total:
            count = stream.write(view[written : written + _READ_CHUNK_BYTES])
            if not count:
                break
            written += count
    except OSError:
        # Child exited or was terminated before consuming full stdin.
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def _read_bounded_stream(
    stream: IO[bytes],
    *,
    max_bytes: int,
    on_exceed: Callable[[], None],
    state: dict[str, Any],
) -> None:
    chunks: list[bytes] = []
    observed = 0
    exceeded = False
    try:
        while True:
            remaining = (max_bytes + 1) - observed
            if remaining <= 0:
                exceeded = True
                on_exceed()
                break
            chunk = stream.read(min(_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            observed += len(chunk)
            if observed > max_bytes:
                exceeded = True
                overflow = observed - max_bytes
                if len(chunk) > overflow:
                    chunks.append(chunk[:-overflow])
                on_exceed()
                break
            chunks.append(chunk)
    except OSError:
        # Pipe closed after timeout or overflow termination.
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()
        state["data"] = b"".join(chunks)
        state["observed"] = observed
        state["exceeded"] = exceeded


def _reap_and_cleanup(
    proc: subprocess.Popen[bytes],
    kill_lock: threading.Lock,
    threads: Sequence[threading.Thread],
) -> None:
    _safe_kill(proc, kill_lock)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=5)
    for worker in threads:
        worker.join(timeout=2.0)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def run_bounded_command(
    args: Sequence[str],
    *,
    max_stdout_bytes: int | None,
    max_stderr_bytes: int = DIAGNOSTIC_STDERR_MAX_BYTES,
    input_bytes: bytes | None = None,
    timeout: float = 60,
    stdout_stream: IO[bytes] | None = None,
    stdout_limit_message: str = "Command output exceeds byte limit",
    stderr_limit_message: str = "GitHub diagnostic stderr exceeds byte limit",
) -> BoundedCommandResult:
    """Run a subprocess while enforcing byte limits incrementally on stdout/stderr.

    Kills and reaps the child immediately when either captured stream exceeds its
    byte budget or when ``timeout`` expires, without buffering unbounded output or
    attaching raw stdout/stderr to timeout exceptions.
    """
    argv = list(args)
    if max_stdout_bytes is not None and (
        type(max_stdout_bytes) is not int or max_stdout_bytes < 0
    ):
        raise ValueError("max_stdout_bytes must be a non-negative integer")
    if type(max_stderr_bytes) is not int or max_stderr_bytes < 0:
        raise ValueError("max_stderr_bytes must be a non-negative integer")
    if stdout_stream is not None and max_stdout_bytes is not None:
        raise ValueError("stdout_stream cannot be combined with max_stdout_bytes")
    if stdout_stream is None and max_stdout_bytes is None:
        raise ValueError("max_stdout_bytes is required when capturing stdout")

    # Preserve test monkeypatches on subprocess.run while enforcing byte limits.
    if subprocess.run is not _REAL_SUBPROCESS_RUN:
        run_kwargs: dict[str, Any] = {}
        if input_bytes is not None:
            run_kwargs["input"] = input_bytes
        if stdout_stream is not None:
            run_kwargs["stdout"] = stdout_stream
            run_kwargs["stderr"] = subprocess.PIPE
        else:
            run_kwargs["capture_output"] = True
        completed = subprocess.run(argv, check=False, timeout=timeout, **run_kwargs)
        stdout_bytes = (
            b"" if stdout_stream is not None else _coerce_bytes(completed.stdout)
        )
        stderr_bytes = _coerce_bytes(completed.stderr)
        if max_stdout_bytes is not None and len(stdout_bytes) > max_stdout_bytes:
            raise OutputLimitExceeded(
                stdout_limit_message,
                stream="stdout",
                limit_bytes=max_stdout_bytes,
                observed_bytes=len(stdout_bytes),
            )
        if len(stderr_bytes) > max_stderr_bytes:
            raise OutputLimitExceeded(
                stderr_limit_message,
                stream="stderr",
                limit_bytes=max_stderr_bytes,
                observed_bytes=len(stderr_bytes),
            )
        return BoundedCommandResult(
            args=tuple(argv),
            returncode=completed.returncode,
            stdout=stdout_bytes,
            stderr=stderr_bytes,
            stdout_observed_bytes=len(stdout_bytes),
            stderr_observed_bytes=len(stderr_bytes),
        )

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=stdout_stream if stdout_stream is not None else subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    kill_lock = threading.Lock()
    threads: list[threading.Thread] = []
    stdout_state: dict[str, Any] = {"data": b"", "observed": 0, "exceeded": False}
    stderr_state: dict[str, Any] = {"data": b"", "observed": 0, "exceeded": False}

    def trigger_kill() -> None:
        _safe_kill(proc, kill_lock)

    if input_bytes is not None and proc.stdin is not None:
        stdin_worker = threading.Thread(
            target=_write_stdin_stream,
            args=(proc.stdin, input_bytes),
            daemon=True,
        )
        threads.append(stdin_worker)

    if stdout_stream is None and proc.stdout is not None:
        assert max_stdout_bytes is not None
        stdout_worker = threading.Thread(
            target=_read_bounded_stream,
            kwargs={
                "stream": proc.stdout,
                "max_bytes": max_stdout_bytes,
                "on_exceed": trigger_kill,
                "state": stdout_state,
            },
            daemon=True,
        )
        threads.append(stdout_worker)

    if proc.stderr is not None:
        stderr_worker = threading.Thread(
            target=_read_bounded_stream,
            kwargs={
                "stream": proc.stderr,
                "max_bytes": max_stderr_bytes,
                "on_exceed": trigger_kill,
                "state": stderr_state,
            },
            daemon=True,
        )
        threads.append(stderr_worker)

    for worker in threads:
        worker.start()

    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _reap_and_cleanup(proc, kill_lock, threads)
        # Never attach raw stdout/stderr bytes to TimeoutExpired.
        raise subprocess.TimeoutExpired(argv, timeout) from None
    except BaseException:
        _reap_and_cleanup(proc, kill_lock, threads)
        raise

    for worker in threads:
        worker.join(timeout=5.0)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()

    if stdout_state["exceeded"]:
        assert max_stdout_bytes is not None
        raise OutputLimitExceeded(
            stdout_limit_message,
            stream="stdout",
            limit_bytes=max_stdout_bytes,
            observed_bytes=int(stdout_state["observed"]),
        )
    if stderr_state["exceeded"]:
        raise OutputLimitExceeded(
            stderr_limit_message,
            stream="stderr",
            limit_bytes=max_stderr_bytes,
            observed_bytes=int(stderr_state["observed"]),
        )

    return BoundedCommandResult(
        args=tuple(argv),
        returncode=returncode,
        stdout=bytes(stdout_state["data"]),
        stderr=bytes(stderr_state["data"]),
        stdout_observed_bytes=int(stdout_state["observed"]),
        stderr_observed_bytes=int(stderr_state["observed"]),
    )


def require_api_success(result: Any) -> None:
    if result.returncode:
        stderr = result.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        match = re.search(r"HTTP (\d{3})", stderr)
        # Never print or persist raw HTTP responses or command stderr.
        raise ApiError(int(match[1]) if match else None, exit_code=result.returncode)


class GitHub:
    def __init__(self, repository: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Invalid repository")
        self.prefix = f"repos/{repository}/"
        self.repository = repository

    def __call__(
        self, path: str, method: str = "GET", data: Any = None
    ) -> dict[str, Any] | list[Any] | None:
        args = gh_command("api", "--method", method, self.prefix + path)
        input_bytes: bytes | None = None
        if data is not None:
            args += ["--input", "-"]
            input_bytes = json.dumps(data).encode("utf-8")
        result = run_bounded_command(
            args,
            input_bytes=input_bytes,
            max_stdout_bytes=METADATA_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="GitHub metadata exceeds limit",
        )
        require_api_success(result)
        try:
            text = result.stdout.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("GitHub metadata is not valid UTF-8") from error
        if method == "DELETE" and not text.strip():
            return None
        value = json.loads(text)
        if not isinstance(value, (dict, list)):
            raise TypeError("GitHub metadata is not an object or array")
        return value

    def upload(self, tag: str, path: Any) -> None:
        result = run_bounded_command(
            gh_command("release", "upload", tag, str(path), "--repo", self.repository),
            max_stdout_bytes=COMMAND_OUTPUT_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=120,
            stdout_limit_message="GitHub upload output exceeds limit",
        )
        require_api_success(result)

    def download_bytes(self, asset_id: int | str) -> bytes:
        """Read exact Release Asset bytes through native gh."""
        result = run_bounded_command(
            gh_command(
                "api",
                self.prefix + f"releases/assets/{asset_id}",
                "-H",
                "Accept: application/octet-stream",
            ),
            max_stdout_bytes=ASSET_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="Manifest asset exceeds limit",
        )
        require_api_success(result)
        return result.stdout

    def download(self, asset_id: int | str) -> Any:
        return json.loads(self.download_bytes(asset_id))

    def artifact_archive(self, artifact_id: int | str) -> bytes:
        result = run_bounded_command(
            gh_command("api", self.prefix + f"actions/artifacts/{artifact_id}/zip"),
            max_stdout_bytes=ARTIFACT_ARCHIVE_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="Validation Manifest archive exceeds limit or is empty",
        )
        require_api_success(result)
        if not result.stdout:
            raise ValueError("Validation Manifest archive exceeds limit or is empty")
        return result.stdout

    def job_step_log(self, job_id: int | str, step_number: int | str) -> str:
        """Read just the native log for an identified Actions job step."""
        result = run_bounded_command(
            gh_command(
                "api",
                self.prefix + f"actions/jobs/{job_id}/steps/{step_number}/logs",
            ),
            max_stdout_bytes=STEP_LOG_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="Actions step log exceeds limit or is empty",
        )
        require_api_success(result)
        if not result.stdout:
            raise ValueError("Actions step log exceeds limit or is empty")
        return result.stdout.decode("utf-8-sig", errors="replace")

    def run_info(self, run_id: int) -> dict[str, Any]:
        """Read one exact Run; an API read works without gh watch's checks scope."""
        value = self(f"actions/runs/{run_id}")
        if not isinstance(value, dict):
            raise ValueError("Run metadata is not an object")  # noqa: TRY004 - public metadata validation
        remote = value.get("repository")
        repo = remote.get("full_name") if isinstance(remote, dict) else None
        if (
            type(value.get("id")) is not int
            or value["id"] != run_id
            or not isinstance(repo, str)
            or repo.lower() != self.repository.lower()
            or type(value.get("run_attempt")) is not int
            or value["run_attempt"] < 1
            or not isinstance(value.get("head_sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", value["head_sha"])
        ):
            raise ValueError("Run identity does not match repository/ID/SHA/attempt")
        return value

    def watch(self, run_id: int, *, timeout: float = 2700) -> int:
        result = subprocess.run(
            gh_command(
                "run",
                "watch",
                str(run_id),
                "--repo",
                self.repository,
                "--exit-status",
            ),
            check=False,
            timeout=timeout,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        return result.returncode if result.returncode >= 0 else 128 - result.returncode

    def run_download(self, run_id: int, directory: Any, names: Sequence[str]) -> None:
        args = gh_command(
            "run",
            "download",
            str(run_id),
            "--repo",
            self.repository,
            "--dir",
            str(directory),
        )
        for name in names:
            args += ["--name", name]
        result = run_bounded_command(
            args,
            max_stdout_bytes=COMMAND_OUTPUT_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=1800,
            stdout_limit_message="GitHub run download output exceeds limit",
        )
        require_api_success(result)

    def run_log(self, run_id: int, attempt: int, stream: IO[bytes]) -> None:
        result = run_bounded_command(
            gh_command(
                "run",
                "view",
                str(run_id),
                "--repo",
                self.repository,
                "--attempt",
                str(attempt),
                "--log",
            ),
            stdout_stream=stream,
            max_stdout_bytes=None,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=1800,
        )
        require_api_success(result)


def repository(raw: str | None = None) -> str:
    """Use native gh origin resolution; do not maintain a repository cache."""
    if raw is None:
        result = run_bounded_command(
            gh_command("repo", "view", "--json", "nameWithOwner"),
            max_stdout_bytes=METADATA_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="GitHub metadata exceeds limit",
        )
        require_api_success(result)
        try:
            payload = json.loads(result.stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError("GitHub repository metadata is invalid") from error
        if not isinstance(payload, dict):
            raise ValueError("GitHub repository metadata is invalid")
        name_with_owner = payload.get("nameWithOwner")
        if not isinstance(name_with_owner, str):
            raise ValueError("GitHub repository metadata is invalid")
        raw = name_with_owner
    GitHub(raw)  # validate before any command or local path construction
    return raw


def positive_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        import argparse

        raise argparse.ArgumentTypeError("Expected a positive integer")
    return int(raw)
