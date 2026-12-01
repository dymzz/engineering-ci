"""Launch the selected environment's installed pytest with consumer inputs."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path


class PytestToolError(RuntimeError):
    """The selected interpreter cannot provide the required pytest."""


def _load_pytest(lock_path: str):
    prefix = Path(sys.prefix).resolve()
    sites = {
        path
        for key in ("purelib", "platlib")
        if (path := Path(sysconfig.get_path(key)).resolve()).is_relative_to(prefix)
    }
    dist = next(
        (
            candidate
            for candidate in metadata.distributions(name="pytest", path=sorted(sites))
            if (candidate.name or "").casefold() == "pytest"
        ),
        None,
    )
    if dist is None:
        raise PytestToolError(
            f"pytest is not installed in the selected environment: {prefix}"
        )
    expected = None
    if lock_path and (lock := Path(lock_path)).is_file():
        with lock.open("rb") as stream:
            packages = tomllib.load(stream).get("package", ())
        expected = next(
            (package["version"] for package in packages if package["name"] == "pytest"),
            None,
        )
    if expected and dist.version != expected:
        raise PytestToolError(
            f"pytest version mismatch: environment has {dist.version}, uv.lock requires {expected}"
        )

    files = {
        dist.locate_file(file).resolve()
        for file in dist.files or ()
        if file.suffix == ".py" and ".." not in file.parts
    }

    def owned(filename):
        path = Path(filename).resolve() if filename else None
        return path in files and path.is_relative_to(prefix)

    for name in ("pytest", "_pytest"):
        spec = importlib.util.find_spec(name)
        if spec is None or not owned(spec.origin):
            origin = spec.origin if spec is not None else None
            raise PytestToolError(
                f"{name} import is not owned by the selected pytest distribution: {origin}"
            )

    import pytest

    main = getattr(pytest, "main", None)
    code = getattr(main, "__code__", None)
    if (
        not owned(pytest.__file__)
        or code is None
        or not owned(code.co_filename)
        or pytest.__version__ != dist.version
    ):
        raise PytestToolError(
            f"loaded pytest does not match the selected distribution: {pytest.__file__}"
        )
    return main, {
        "tool": str(Path(pytest.__file__).resolve()),
        "tool_version": dist.version,
    }


def _launch(source: str, lock_path: str, record_path: str, arguments: list[str]) -> int:
    inherited = os.environ.pop("ECI_PYTEST_SESSION_PYTHONPATH", "")
    # Callers remove PYTHONPATH before interpreter startup and pass -P.
    try:
        pytest_main, record = _load_pytest(lock_path)
    except Exception as exc:  # noqa: BLE001 - classify errors raised while importing pytest
        reason = f"pytest startup refused: {exc}"
        print(reason, file=sys.stderr)
        if record_path:
            Path(record_path).write_text(
                json.dumps({"tool_refusal": reason}), encoding="utf-8"
            )
        return 4

    paths = [str(Path(source).resolve())]
    if inherited:
        paths.extend(
            str(Path(entry).resolve()) for entry in inherited.split(os.pathsep)
        )
    paths = list(dict.fromkeys(paths))
    os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    sys.path[:0] = [str(Path.cwd()), *paths]
    if record_path:
        Path(record_path).write_text(json.dumps(record), encoding="utf-8")
    return pytest_main(arguments)


def run_pytest(
    arguments,
    *,
    python,
    root,
    candidate_source,
    environment,
    capture=None,
):
    """Capture launcher readiness separately from the native pytest exit."""
    environment["ECI_PYTEST_SESSION_PYTHONPATH"] = environment.pop("PYTHONPATH", "")
    lock_path = (
        root.resolve() / "uv.lock" if (root / "src" / "engineering_ci").is_dir() else ""
    )
    command = [
        os.fspath(python),
        "-X",
        "utf8",
        "-P",
        str(Path(__file__).resolve()),
        str(candidate_source),
        str(lock_path),
        "",
        *arguments,
    ]
    record = {}
    stdout = stderr = ""
    try:
        if capture is None:
            return subprocess.run(
                command, cwd=root, env=environment, check=False
            ).returncode
        with tempfile.TemporaryDirectory(prefix="eci-pytest-") as directory:
            record_path = Path(directory) / "launch.json"
            command[7] = str(record_path)
            result = subprocess.run(
                command,
                cwd=root,
                env=environment,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            stdout, stderr = result.stdout, result.stderr
            if record_path.is_file():
                record = json.loads(record_path.read_text(encoding="utf-8"))
            else:
                record["tool_refusal"] = (
                    stderr.strip() or "pytest startup produced no launch record"
                )
    except OSError as exc:
        reason = f"pytest is not launchable: {exc}"
        stderr = reason + "\n"
        record["tool_refusal"] = reason
        if capture is None:
            print(reason, file=sys.stderr)
            return 4
    capture.update(
        stdout=stdout,
        stderr=stderr,
        argv=command,
        executable=command[0],
        execution_source=str(root.resolve()),
        **record,
    )
    if "tool_refusal" in record:
        print(record["tool_refusal"], file=sys.stderr)
        return 4
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(_launch(*sys.argv[1:4], sys.argv[4:]))
