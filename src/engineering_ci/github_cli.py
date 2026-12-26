"""Native gh API and Release Asset calls with bounded streaming byte I/O."""

from __future__ import annotations

import contextlib
import json
import re
import selectors
import subprocess
import sys
import threading
import time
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
_POLL_IDLE_YIELDS = 3
_POLL_INITIAL_SECONDS = 0.002
_POLL_MAX_SECONDS = 0.01
_CLEANUP_GRACE_SECONDS = 0.5
_WIN_ERROR_INVALID_FUNCTION = 1
_WIN_ERROR_INVALID_HANDLE = 6
_WIN_ERROR_BROKEN_PIPE = 109

_GH_COMMAND: tuple[str, ...] = ("gh",)
_WIN_PEEK_NAMED_PIPE: Any = None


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


def _safe_kill(proc: subprocess.Popen[bytes], lock: threading.Lock) -> None:
    with lock:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()


def _is_expected_pipe_close(exc: OSError) -> bool:
    return (
        isinstance(exc, BrokenPipeError)
        or getattr(exc, "winerror", None) == _WIN_ERROR_BROKEN_PIPE
    )


def _windows_peek_pipe(handle: int) -> tuple[bool, int | None]:
    """Inspect a Windows pipe without blocking; return (eof, available_bytes)."""
    global _WIN_PEEK_NAMED_PIPE
    if sys.platform != "win32":
        return False, None
    import ctypes
    from ctypes import wintypes

    if _WIN_PEEK_NAMED_PIPE is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        peek = kernel32.PeekNamedPipe
        peek.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        peek.restype = wintypes.BOOL
        _WIN_PEEK_NAMED_PIPE = peek

    available = wintypes.DWORD(0)
    ok = _WIN_PEEK_NAMED_PIPE(
        wintypes.HANDLE(handle),
        None,
        0,
        None,
        ctypes.byref(available),
        None,
    )
    if ok:
        return False, int(available.value)
    err = ctypes.get_last_error()
    if err == _WIN_ERROR_BROKEN_PIPE:
        return True, 0
    if err in (_WIN_ERROR_INVALID_FUNCTION, _WIN_ERROR_INVALID_HANDLE):
        # Not a pipe handle (e.g. file or non-pipe stream): allow direct read().
        return False, None
    raise OSError(err, f"PeekNamedPipe failed (error {err})")


def _stream_fd(stream: IO[bytes]) -> int | None:
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _windows_pipe_handle(stream: IO[bytes]) -> int | None:
    if sys.platform != "win32":
        return None
    fd = _stream_fd(stream)
    if fd is None:
        return None
    import msvcrt

    try:
        return int(msvcrt.get_osfhandle(fd))
    except OSError:
        return None


def _write_stdin_stream(
    stream: IO[bytes],
    payload: bytes,
    stop_event: threading.Event,
) -> None:
    try:
        view = memoryview(payload)
        written = 0
        total = len(view)
        while written < total and not stop_event.is_set():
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
    deadline: float,
    stop_event: threading.Event,
    on_exceed: Callable[[], None],
    on_error: Callable[[], None] | None = None,
    state: dict[str, Any],
) -> None:
    chunks: list[bytes] = []
    observed = 0
    exceeded = False
    timed_out = False
    error: BaseException | None = None
    is_windows = sys.platform == "win32"
    win_handle = _windows_pipe_handle(stream) if is_windows else None
    fd = None if is_windows else _stream_fd(stream)
    selector: selectors.BaseSelector | None = None
    empty_polls = 0
    poll_sleep = _POLL_INITIAL_SECONDS
    try:
        if not is_windows and fd is not None:
            selector = selectors.DefaultSelector()
            selector.register(fd, selectors.EVENT_READ)
        while not stop_event.is_set():
            remaining_bytes = (max_bytes + 1) - observed
            if remaining_bytes <= 0:
                exceeded = True
                on_exceed()
                break
            read_size = min(_READ_CHUNK_BYTES, remaining_bytes)
            if is_windows and win_handle is not None:
                eof, available = _windows_peek_pipe(win_handle)
                if eof:
                    break
                if available == 0:
                    remaining_time = deadline - time.monotonic()
                    if remaining_time <= 0:
                        timed_out = True
                        break
                    empty_polls += 1
                    if empty_polls <= _POLL_IDLE_YIELDS:
                        time.sleep(0)
                    else:
                        stop_event.wait(min(poll_sleep, remaining_time))
                        poll_sleep = min(poll_sleep * 1.5, _POLL_MAX_SECONDS)
                    continue
                empty_polls = 0
                poll_sleep = _POLL_INITIAL_SECONDS
                if available is not None:
                    read_size = min(read_size, available)
            elif selector is not None:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    timed_out = True
                    break
                events = selector.select(timeout=min(_POLL_MAX_SECONDS, remaining_time))
                if not events:
                    continue
            chunk = stream.read(read_size)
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
    except OSError as exc:
        # Only ignore expected pipe-close races or errors after stop/kill.
        if not stop_event.is_set() and not _is_expected_pipe_close(exc):
            error = exc
            if on_error is not None:
                on_error()
    except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
        error = exc
        if on_error is not None:
            on_error()
    finally:
        if selector is not None:
            with contextlib.suppress(OSError):
                selector.close()
        with contextlib.suppress(OSError):
            stream.close()
        state["data"] = b"".join(chunks)
        state["observed"] = observed
        state["exceeded"] = exceeded
        state["timed_out"] = timed_out
        state["error"] = error


def _reap_and_cleanup(
    proc: subprocess.Popen[bytes],
    kill_lock: threading.Lock,
    stop_event: threading.Event,
    threads: Sequence[threading.Thread],
    pipes: Sequence[tuple[threading.Thread | None, IO[bytes] | None]],
) -> None:
    stop_event.set()
    _safe_kill(proc, kill_lock)
    cleanup_deadline = time.monotonic() + _CLEANUP_GRACE_SECONDS
    wait_remaining = max(0.0, cleanup_deadline - time.monotonic())
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=wait_remaining)
    for worker in threads:
        join_remaining = max(0.0, cleanup_deadline - time.monotonic())
        worker.join(timeout=join_remaining)
    # Only close pipes whose owning worker has not started or already exited so
    # cleanup cannot deadlock against a blocked syscall on a grandchild pipe.
    for worker, pipe in pipes:
        if pipe is not None and (worker is None or not worker.is_alive()):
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
    on_started: Callable[[], None] | None = None,
) -> BoundedCommandResult:
    """Run a subprocess while enforcing byte limits incrementally on stdout/stderr.

    Uses one shared monotonic deadline across direct-child wait and stdout/stderr
    pipe collection, stopping and failing with ``TimeoutExpired`` even if an
    inherited grandchild pipe write-end stays open after the direct child exits.
    Kills and reaps the child immediately on stream overflow or timeout without
    buffering unbounded output or attaching raw stdout/stderr to timeout errors.
    Calls ``on_started`` after process creation, before starting pipe workers.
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

    deadline = time.monotonic() + timeout
    proc: subprocess.Popen[bytes] | None = None
    kill_lock = threading.Lock()
    stop_event = threading.Event()
    started_threads: list[threading.Thread] = []
    reader_threads: list[threading.Thread] = []
    stdin_worker: threading.Thread | None = None
    pipe_owners: list[tuple[threading.Thread | None, IO[bytes] | None]] = []
    stdout_state: dict[str, Any] = {
        "data": b"",
        "observed": 0,
        "exceeded": False,
        "timed_out": False,
        "error": None,
    }
    stderr_state: dict[str, Any] = {
        "data": b"",
        "observed": 0,
        "exceeded": False,
        "timed_out": False,
        "error": None,
    }

    def trigger_stop_and_kill() -> None:
        stop_event.set()
        if proc is not None:
            _safe_kill(proc, kill_lock)

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=stdout_stream if stdout_stream is not None else subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if on_started is not None:
            try:
                on_started()
            except BaseException:
                pipe_owners.extend(
                    (None, pipe) for pipe in (proc.stdin, proc.stdout, proc.stderr)
                )
                raise
        if input_bytes is not None and proc.stdin is not None:
            stdin_worker = threading.Thread(
                target=_write_stdin_stream,
                args=(proc.stdin, input_bytes, stop_event),
                daemon=True,
            )
            pipe_owners.append((stdin_worker, proc.stdin))
        if stdout_stream is None and proc.stdout is not None:
            assert max_stdout_bytes is not None
            stdout_worker = threading.Thread(
                target=_read_bounded_stream,
                kwargs={
                    "stream": proc.stdout,
                    "max_bytes": max_stdout_bytes,
                    "deadline": deadline,
                    "stop_event": stop_event,
                    "on_exceed": trigger_stop_and_kill,
                    "on_error": trigger_stop_and_kill,
                    "state": stdout_state,
                },
                daemon=True,
            )
            reader_threads.append(stdout_worker)
            pipe_owners.append((stdout_worker, proc.stdout))
        if proc.stderr is not None:
            stderr_worker = threading.Thread(
                target=_read_bounded_stream,
                kwargs={
                    "stream": proc.stderr,
                    "max_bytes": max_stderr_bytes,
                    "deadline": deadline,
                    "stop_event": stop_event,
                    "on_exceed": trigger_stop_and_kill,
                    "on_error": trigger_stop_and_kill,
                    "state": stderr_state,
                },
                daemon=True,
            )
            reader_threads.append(stderr_worker)
            pipe_owners.append((stderr_worker, proc.stderr))

        all_workers = [
            *reader_threads,
            *([stdin_worker] if stdin_worker is not None else []),
        ]
        for worker in all_workers:
            worker.start()
            started_threads.append(worker)

        remaining = max(0.0, deadline - time.monotonic())
        returncode = proc.wait(timeout=remaining)

        # Join readers before stdin so an overflow/error sets stop_event before
        # waiting on a possibly blocked stdin writer; once stop_event is set,
        # bound remaining joins to one short shared cleanup grace instead of the
        # full command deadline.
        cleanup_deadline: float | None = None

        def _join_timeout() -> float:
            nonlocal cleanup_deadline
            if stop_event.is_set():
                if cleanup_deadline is None:
                    cleanup_deadline = time.monotonic() + _CLEANUP_GRACE_SECONDS
                return max(0.0, cleanup_deadline - time.monotonic())
            return max(0.0, deadline - time.monotonic())

        for worker in reader_threads:
            worker.join(timeout=_join_timeout())
        if stdin_worker is not None:
            stdin_worker.join(timeout=_join_timeout())

        overflow_hit = bool(stdout_state["exceeded"] or stderr_state["exceeded"])
        error_hit = (
            stdout_state["error"] is not None or stderr_state["error"] is not None
        )
        if (
            not overflow_hit
            and not error_hit
            and (
                any(worker.is_alive() for worker in started_threads)
                or stdout_state["timed_out"]
                or stderr_state["timed_out"]
            )
        ):
            raise subprocess.TimeoutExpired(argv, timeout)
    except subprocess.TimeoutExpired:
        if proc is not None:
            _reap_and_cleanup(proc, kill_lock, stop_event, started_threads, pipe_owners)
        # Never attach raw stdout/stderr bytes to TimeoutExpired.
        raise subprocess.TimeoutExpired(argv, timeout) from None
    except BaseException:
        if proc is not None:
            _reap_and_cleanup(proc, kill_lock, stop_event, started_threads, pipe_owners)
        raise

    for worker, pipe in pipe_owners:
        if pipe is not None and (worker is None or not worker.is_alive()):
            with contextlib.suppress(OSError):
                pipe.close()

    if stdout_state["error"] is not None:
        raise stdout_state["error"]
    if stderr_state["error"] is not None:
        raise stderr_state["error"]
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
