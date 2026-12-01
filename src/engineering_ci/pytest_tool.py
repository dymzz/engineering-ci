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

_CHILD_SITE_ENV = "ECI_PYTEST_CHILD_SITE"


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
    if lock_path:
        lock = Path(lock_path)
        try:
            with lock.open("rb") as stream:
                packages = tomllib.load(stream).get("package", ())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise PytestToolError(
                f"cannot read required uv.lock: {lock}: {exc}"
            ) from exc
        expected = next(
            (
                package.get("version")
                for package in packages
                if package.get("name") == "pytest"
            ),
            None,
        )
        if not isinstance(expected, str) or not expected:
            raise PytestToolError(
                f"required pytest version is missing from uv.lock: {lock}"
            )
        if dist.version != expected:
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


def implementation_sources():
    """Return the files used by the standalone launcher and its child startup."""
    launcher = Path(__file__).resolve()
    return {
        "engineering_ci/pytest_tool.py": launcher,
        "engineering_ci/git_source.py": launcher.with_name("git_source.py"),
        "engineering_ci/_pytest_child_site/sitecustomize.py": (
            launcher.parent / "_pytest_child_site" / "sitecustomize.py"
        ),
    }


def _filter_checkout_paths(paths, *, project_root: Path, checkout: Path):
    # The selected source may be an Execute view with no Git metadata of its own.
    if not (checkout / ".git").exists():
        return paths, set()
    helper = implementation_sources()["engineering_ci/git_source.py"]
    spec = importlib.util.spec_from_file_location("_eci_pytest_git_source", helper)
    git_source = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(git_source)

    prefix = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    stale_checkouts = {}

    def is_stale(entry: str) -> bool:
        path = Path(entry).resolve()
        if path.is_relative_to(prefix) or path.is_relative_to(base_prefix):
            return False
        owner = git_source.enclosing_git_checkout(path)
        if owner is None or owner == project_root:
            return False
        if owner not in stale_checkouts:
            stale_checkouts[owner] = (
                owner == checkout or git_source.shared_git_common_dir(checkout, owner)
            )
        return stale_checkouts[owner]

    # A prepared shared virtualenv may have added another checkout through .pth.
    site_paths = {entry for entry in sys.path if is_stale(entry)}
    sys.path[:] = [entry for entry in sys.path if entry not in site_paths]
    return [entry for entry in paths if not is_stale(entry)], site_paths


def _session_paths(source: str, inherited: str, lock_path: str, checkout: str):
    previous = os.environ.pop(_CHILD_SITE_ENV, "")
    previous_site = Path(json.loads(previous)[1]) if previous else None
    paths = (
        [
            str(path)
            for entry in inherited.split(os.pathsep)
            if (path := Path(entry).resolve()) != previous_site
        ]
        if inherited
        else []
    )
    site_paths = set()
    if lock_path:
        paths, site_paths = _filter_checkout_paths(
            paths,
            project_root=Path(lock_path).parent.resolve(),
            checkout=Path(checkout).resolve(),
        )
    paths = list(dict.fromkeys([str(Path(source).resolve()), *paths]))
    inherited_paths = paths
    if site_paths:
        startup = implementation_sources()[
            "engineering_ci/_pytest_child_site/sitecustomize.py"
        ]
        if not startup.is_file():
            raise PytestToolError(f"missing pytest child startup: {startup}")
        os.environ[_CHILD_SITE_ENV] = json.dumps(
            [str(Path(sys.prefix).resolve()), str(startup.parent), sorted(site_paths)]
        )
        inherited_paths = [str(startup.parent), *paths]
    os.environ["PYTHONPATH"] = os.pathsep.join(inherited_paths)
    return paths


def _launch(
    source: str, lock_path: str, record_path: str, checkout: str, arguments: list[str]
) -> int:
    inherited = os.environ.pop("ECI_PYTEST_SESSION_PYTHONPATH", "")
    # Callers remove PYTHONPATH before interpreter startup and pass -P.
    try:
        pytest_main, record = _load_pytest(lock_path)
        paths = _session_paths(source, inherited, lock_path, checkout)
    except Exception as exc:  # noqa: BLE001 - classify errors raised while importing pytest
        reason = f"pytest startup refused: {exc}"
        print(reason, file=sys.stderr)
        if record_path:
            Path(record_path).write_text(
                json.dumps({"tool_refusal": reason}), encoding="utf-8"
            )
        return 4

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
    lock_path=None,
    source_checkout=None,
    capture=None,
):
    """Capture launcher readiness separately from the native pytest exit."""
    inherited = environment.pop("PYTHONPATH", "")
    environment.setdefault("ECI_PYTEST_SESSION_PYTHONPATH", inherited)
    command = [
        os.fspath(python),
        "-X",
        "utf8",
        "-P",
        str(Path(__file__).resolve()),
        str(candidate_source),
        str(lock_path) if lock_path is not None else "",
        "",
        str(source_checkout or root.resolve()) if lock_path is not None else "",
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
    raise SystemExit(_launch(*sys.argv[1:5], sys.argv[5:]))
