"""Pre-bound native process invocation separating launch failure from native exit.

Stdlib-only by contract so lower adapters (``hygiene``, ``workflow_analysis``,
container scan closures, and ``execution``) can share one invocation boundary
without introducing module cycles or pulling schema dependencies into minimal
container bundles.
"""

from __future__ import annotations

import inspect
import os
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

LaunchStatus = Literal[
    "not_attempted",
    "preparation_refused",
    "spawn_failed",
    "completed",
    "cancelled_or_unknown",
]


@dataclass(frozen=True, slots=True)
class LaunchOutcome:
    """Observed single-attempt process launch outcome.

    ``process_exit`` is populated only when ``started`` is ``True``. A spawn
    refusal (such as ``FileNotFoundError`` or ``OSError``) leaves
    ``process_exit=None`` and records ``spawn_error`` explicitly instead of
    synthesizing a native exit code.
    """

    launch_status: LaunchStatus
    started: bool
    process_exit: int | None
    spawn_error: str | None
    argv: tuple[str, ...]
    stdout: str
    stderr: str
    raw_stdout: bytes | None = None
    observation: Mapping[str, Any] | None = None
    completed: subprocess.CompletedProcess[Any] | None = None


def resolve_runner_arity(
    runner: Callable[..., Any], *, pass_data: bool = False
) -> Literal[2, 3]:
    """Determine before invocation whether ``runner`` should receive 2 or 3 positional args.

    Inspects ``runner`` via ``Signature.bind`` prior to calling it so required
    3-arg runners with trailing ``*extra`` varargs bind 3 arguments and an
    internal ``TypeError`` raised inside ``runner`` is never misclassified as a
    signature mismatch or retried.
    """
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return 3 if pass_data else 2

    def _can_bind(arity: int) -> bool:
        try:
            sig.bind(*((None,) * arity))
        except TypeError:
            return False
        return True

    can_bind_two = _can_bind(2)
    can_bind_three = _can_bind(3)
    if pass_data:
        if can_bind_three:
            return 3
        if can_bind_two:
            return 2
        return 3
    if can_bind_two:
        return 2
    if can_bind_three:
        return 3
    return 2


def invoke_runner(
    runner: Callable[..., Any],
    argv: Sequence[str],
    root: Path | str,
    *,
    data: str | bytes | None = None,
    pass_data: bool = False,
) -> Any:
    """Invoke a custom runner callable at most once using its declared arity."""
    argv_list = [str(item) for item in argv]
    arity = resolve_runner_arity(runner, pass_data=pass_data or data is not None)
    if arity == 3:
        return runner(argv_list, root, data)
    return runner(argv_list, root)


def _attach_launch_outcome(
    completed: subprocess.CompletedProcess[Any],
    outcome: LaunchOutcome,
) -> subprocess.CompletedProcess[Any]:
    cast(Any, completed).launch_outcome = outcome
    if outcome.raw_stdout is not None:
        cast(Any, completed).raw_stdout = outcome.raw_stdout
    if (
        outcome.observation is not None
        and getattr(completed, "observation", None) is None
    ):
        cast(Any, completed).observation = outcome.observation
    return completed


def _completed_from_spawn_failure(
    argv_list: list[str],
    *,
    compat_exit: int,
    stderr: str,
    spawn_error: str,
) -> tuple[subprocess.CompletedProcess[str], LaunchOutcome]:
    completed = subprocess.CompletedProcess(argv_list, compat_exit, "", stderr)
    outcome = LaunchOutcome(
        launch_status="spawn_failed",
        started=False,
        process_exit=None,
        spawn_error=spawn_error,
        argv=tuple(argv_list),
        stdout="",
        stderr=stderr,
        completed=completed,
    )
    _attach_launch_outcome(completed, outcome)
    return completed, outcome


def invoke_native_process(
    argv: Sequence[str],
    root: Path | str,
    *,
    runner: Callable[..., Any] | None = None,
    data: str | bytes | None = None,
    pass_data: bool = False,
    env: Mapping[str, str] | None = None,
    strip_env: Collection[str] = (),
    binary_output: bool = False,
    artifact_root: Path | str | None = None,
    missing_message_prefix: str = "missing executable",
) -> LaunchOutcome:
    """Execute one native command attempt with pre-bound runner arity and honest spawn status."""
    rendered = [
        str(arg).replace("{artifact_dir}", str(artifact_root))
        if artifact_root is not None
        else str(arg)
        for arg in argv
    ]
    if runner is not None:
        completed = invoke_runner(
            runner, rendered, root, data=data, pass_data=pass_data
        )
        existing = getattr(completed, "launch_outcome", None)
        if isinstance(existing, LaunchOutcome):
            return existing
        raw_stdout = getattr(completed, "raw_stdout", None)
        obs = getattr(completed, "observation", None)
        code = getattr(completed, "returncode", None)
        started = type(code) is int
        return LaunchOutcome(
            launch_status="completed" if started else "cancelled_or_unknown",
            started=started,
            process_exit=code if started else None,
            spawn_error=None if started else "process_exit_missing",
            argv=tuple(rendered),
            stdout=getattr(completed, "stdout", "") or "",
            stderr=getattr(completed, "stderr", "") or "",
            raw_stdout=raw_stdout if isinstance(raw_stdout, bytes) else None,
            observation=obs if isinstance(obs, Mapping) else None,
            completed=completed,
        )

    run_env: dict[str, str] | None = None
    if env is not None:
        run_env = dict(env)
    elif strip_env or artifact_root is not None:
        run_env = os.environ.copy()
    if run_env is not None:
        for key in strip_env:
            run_env.pop(key, None)
        if artifact_root is not None:
            Path(artifact_root).mkdir(parents=True, exist_ok=True)
            run_env["ENGINEERING_CI_ARTIFACT_DIR"] = str(artifact_root)

    if data is not None and not isinstance(data, (str, bytes)):
        raise TypeError("stdin data must be str, bytes, or None")

    use_bytes_io = binary_output or isinstance(data, bytes)
    stdin_payload: str | bytes | None = data
    if use_bytes_io and isinstance(data, str):
        stdin_payload = data.encode("utf-8")

    try:
        completed = subprocess.run(
            rendered,
            cwd=root,
            env=run_env,
            input=stdin_payload,
            text=not use_bytes_io,
            encoding=None if use_bytes_io else "utf-8",
            errors=None if use_bytes_io else "replace",
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        exe = rendered[0] if rendered else ""
        _, outcome = _completed_from_spawn_failure(
            rendered,
            compat_exit=127,
            stderr=f"{missing_message_prefix}: {exe}",
            spawn_error="executable_missing",
        )
        return outcome
    except OSError as error:
        _, outcome = _completed_from_spawn_failure(
            rendered,
            compat_exit=126,
            stderr=f"command execution failed: {error}",
            spawn_error="command_spawn_failed",
        )
        return outcome

    raw_stdout_bytes: bytes | None = None
    if use_bytes_io:
        stdout_bytes = (
            completed.stdout
            if isinstance(completed.stdout, bytes)
            else os.fsencode(str(completed.stdout or ""))
        )
        stderr_bytes = (
            completed.stderr
            if isinstance(completed.stderr, bytes)
            else os.fsencode(str(completed.stderr or ""))
        )
        if binary_output:
            raw_stdout_bytes = stdout_bytes
            cast(Any, completed).raw_stdout = raw_stdout_bytes
            cast(Any, completed).stdout = stdout_bytes.decode("utf-8", errors="replace")
            cast(Any, completed).stderr = stderr_bytes.decode("utf-8", errors="replace")
        else:
            cast(Any, completed).stdout = (
                stdout_bytes.decode("utf-8", errors="replace")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            cast(Any, completed).stderr = (
                stderr_bytes.decode("utf-8", errors="replace")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )

    outcome = LaunchOutcome(
        launch_status="completed",
        started=True,
        process_exit=completed.returncode,
        spawn_error=None,
        argv=tuple(rendered),
        stdout=completed.stdout if isinstance(completed.stdout, str) else "",
        stderr=completed.stderr if isinstance(completed.stderr, str) else "",
        raw_stdout=raw_stdout_bytes,
        completed=completed,
    )
    _attach_launch_outcome(completed, outcome)
    return outcome
