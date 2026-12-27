"""One concrete release dispatch: one POST, with a narrow duplicate-request guard."""

import json
import re
import subprocess
from pathlib import Path

from .._io import ReadContract, commit_bytes, observe_bytes
from ..github_cli import (
    DIAGNOSTIC_STDERR_MAX_BYTES,
    METADATA_MAX_BYTES,
    ApiError,
    OutputLimitExceeded,
    gh_command,
    run_bounded_command,
)
from . import RELEASE_CONFIG


class UncertainDispatch(RuntimeError):
    def __init__(self, reason, status=None, *, run_id=None, exit_code=3):
        self.reason, self.status = reason, status
        self.run_id, self.exit_code = run_id, exit_code
        super().__init__(reason)


class DispatchRejected(ApiError):
    """GitHub explicitly rejected this POST; correcting it permits a new request."""


def request_path(version, mode):
    return Path(".test-tools") / f"release-{mode}-v{version}.json"


def read_request(path):
    """An unreadable intent blocks another POST; no legacy state is migrated."""
    try:
        raw = observe_bytes(path, ReadContract()).require_bytes()
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise TypeError
        return value
    except (OSError, ValueError, TypeError) as error:
        raise UncertainDispatch("dispatch_intent_unreadable") from error


def save_run(path, value):
    """Atomically attach the returned Run ID to this specific request."""
    raw = json.dumps(value, sort_keys=True).encode("utf-8")
    commit_bytes(path, raw, durability="fsync_file", mode=0o600)


def dispatch(api, identity, mode, scenario="pass", *, path=None):
    """Persist intent before sending, preserve uncertainty, never retry a POST."""
    path = path or request_path(identity["version"], mode)
    intent = {
        "repository": api.repository,
        **{key: identity[key] for key in ("version", "tag", "commit_sha", "ref")},
        "mode": mode,
        "scenario": scenario,
        "run_id": None,
    }
    if path.exists():
        old = read_request(path)
        if set(old) != set(intent) or {**old, "run_id": None} != intent:
            raise UncertainDispatch("dispatch_intent_identity_mismatch")
        if type(old["run_id"]) is int and old["run_id"] > 0:
            return old["run_id"]
        raise UncertainDispatch("dispatch_result_unknown")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        commit_bytes(
            path,
            json.dumps(intent, sort_keys=True).encode("utf-8"),
            durability="fsync_file",
            replace_policy="create_only",
        )
    except FileExistsError as error:
        raise UncertainDispatch("dispatch_already_in_progress") from error
    body = {
        "ref": identity["ref"],
        "return_run_details": True,
        "inputs": {
            "version": identity["tag"],
            "publish": str(mode == "publish").lower(),
            "pytest_scenario": scenario,
        },
    }
    process_started = False

    def mark_started() -> None:
        nonlocal process_started
        process_started = True

    try:
        result = run_bounded_command(
            gh_command(
                "api",
                "--include",
                "--method",
                "POST",
                api.prefix
                + f"actions/workflows/{RELEASE_CONFIG['workflow']}/dispatches",
                "--input",
                "-",
            ),
            input_bytes=json.dumps(body).encode("utf-8"),
            max_stdout_bytes=METADATA_MAX_BYTES,
            max_stderr_bytes=DIAGNOSTIC_STDERR_MAX_BYTES,
            timeout=60,
            stdout_limit_message="GitHub dispatch response exceeds limit",
            on_started=mark_started,
        )
    except (OSError, subprocess.TimeoutExpired, OutputLimitExceeded) as error:
        if not process_started and isinstance(
            error, (FileNotFoundError, PermissionError)
        ):
            path.unlink()
            raise
        raise UncertainDispatch("dispatch_transport_interrupted") from error
    raw_headers, separator, raw_content = result.stdout.replace(
        b"\r\n", b"\n"
    ).partition(b"\n\n")
    headers = raw_headers.decode("utf-8", errors="replace")
    stderr_text = result.stderr.decode("utf-8", errors="replace")
    match = re.match(r"HTTP/\S+\s+(\d{3})(?:\s|$)", headers)
    if match is None:
        match = re.search(r"\(HTTP (\d{3})\)", stderr_text)
    status = int(match[1]) if match else None
    if status is not None and 400 <= status < 500 and status != 408:
        path.unlink()
        raise DispatchRejected(status, exit_code=result.returncode or 1)
    if status == 204:
        raise UncertainDispatch("accepted_without_run_id", status)
    if status != 200 or not separator:
        raise UncertainDispatch("dispatch_response_unavailable", status)
    try:
        value = json.loads(raw_content.decode("utf-8"))
        run_id = value.get("workflow_run_id") if isinstance(value, dict) else None
    except (UnicodeDecodeError, ValueError):
        run_id = None
    if type(run_id) is not int or run_id <= 0:
        raise UncertainDispatch("dispatch_response_invalid", status)
    try:
        save_run(path, {**intent, "run_id": run_id})
    except OSError as error:
        raise UncertainDispatch(
            "dispatch_run_persistence_failed", status, run_id=run_id, exit_code=2
        ) from error
    if result.returncode:
        code = result.returncode if result.returncode >= 0 else 128 - result.returncode
        raise UncertainDispatch(
            "dispatch_command_failed", status, run_id=run_id, exit_code=code
        )
    return run_id
