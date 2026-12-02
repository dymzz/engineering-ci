"""Launch the selected environment's installed pytest with consumer inputs."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path

_SESSION_PATH_ENV = "ECI_PYTEST_SESSION_PYTHONPATH"
_TOOL_PACKAGES = ("pytest", "_pytest")


class PytestToolError(RuntimeError):
    """The selected interpreter cannot provide the required pytest."""


def _normalize_distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _installed_distribution(name: str, prefix: Path):
    target = _normalize_distribution_name(name)
    sites = {
        path
        for key in ("purelib", "platlib")
        if (path := Path(sysconfig.get_path(key)).resolve()).is_relative_to(prefix)
    }
    return next(
        (
            candidate
            for candidate in metadata.distributions(path=sorted(sites))
            if _normalize_distribution_name(candidate.name or "") == target
        ),
        None,
    )


class _ScopedToolFinder(importlib.abc.MetaPathFinder):
    """Bind only explicitly resolved top-level tool packages without hiding deps."""

    def __init__(self, specs: dict[str, importlib.machinery.ModuleSpec]) -> None:
        self._specs = specs

    def find_spec(self, fullname, path=None, target=None):
        if path is None:
            return self._specs.get(fullname)
        return None


def _load_pytest(
    lock_path: str,
    excluded_paths: set[Path] | frozenset[Path] = frozenset(),
):
    prefix = Path(sys.prefix).resolve()
    dist = _installed_distribution("pytest", prefix)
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

    for loaded_name, module in tuple(sys.modules.items()):
        if loaded_name.partition(".")[0] in _TOOL_PACKAGES and not owned(
            getattr(module, "__file__", None)
        ):
            raise PytestToolError(
                f"{loaded_name} was preloaded from outside the selected pytest distribution: "
                f"{getattr(module, '__file__', None)}"
            )

    non_consumer_paths = (
        [
            entry
            for entry in sys.path
            if Path(entry or ".").resolve() not in excluded_paths
        ]
        if excluded_paths
        else None
    )
    scoped_specs: dict[str, importlib.machinery.ModuleSpec] = {}
    for name in _TOOL_PACKAGES:
        spec = importlib.util.find_spec(name)
        if spec is not None and owned(spec.origin):
            continue
        if non_consumer_paths is not None:
            scoped_spec = importlib.machinery.PathFinder.find_spec(
                name, non_consumer_paths
            )
            if scoped_spec is not None and owned(scoped_spec.origin):
                scoped_specs[name] = scoped_spec
                continue
        origin = spec.origin if spec is not None else None
        raise PytestToolError(
            f"{name} import is not owned by the selected pytest distribution: {origin}"
        )

    finder = _ScopedToolFinder(scoped_specs) if scoped_specs else None
    if finder is not None:
        sys.meta_path.insert(0, finder)
    try:
        import _pytest
        import pytest
    finally:
        if finder is not None:
            sys.meta_path.remove(finder)

    main = getattr(pytest, "main", None)
    code = getattr(main, "__code__", None)
    if (
        not owned(pytest.__file__)
        or not owned(_pytest.__file__)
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
    """Return the files that determine the standalone launcher's behavior."""
    launcher = Path(__file__).resolve()
    return {
        "engineering_ci/pytest_tool.py": launcher,
        "engineering_ci/git_source.py": launcher.with_name("git_source.py"),
    }


def _native_cwd_entry() -> str | None:
    """Return the entry native ``python -m pytest`` prepends for the cwd.

    The launcher itself starts with ``-P`` so its own location never shadows
    imports; that flag is not the consumer's choice.  An explicit consumer
    ``PYTHONSAFEPATH`` keeps native safe-path semantics and adds no cwd entry.
    """
    if os.environ.get("PYTHONSAFEPATH"):
        return None
    return str(Path.cwd())


def _consumer_exclusions(entries) -> set[Path]:
    """Consumer-supplied import roots that must not choose pytest/_pytest."""
    runtime_paths = {
        Path(sysconfig.get_path(name)).resolve()
        for name in ("stdlib", "platstdlib", "purelib", "platlib")
    }
    return {Path(entry or ".").resolve() for entry in entries} - runtime_paths


def _load_consumer_pytest(native_pythonpath: str, cwd_entry: str | None = None):
    # Preserve native sys.path so legitimate consumer dependencies (such as
    # pluggy on PYTHONPATH or in the cwd) load normally while scoped tool
    # loading bypasses only explicit consumer shadows of pytest/_pytest.
    entries = native_pythonpath.split(os.pathsep) if native_pythonpath else []
    if cwd_entry is not None:
        entries.append(cwd_entry)
    if not entries:
        return _load_pytest("")
    return _load_pytest("", excluded_paths=_consumer_exclusions(entries))


def _filter_checkout_paths(paths, *, project_root: Path, checkout: Path):
    # The selected source may be an Execute view with no Git metadata of its own.
    if not (checkout / ".git").exists():
        return paths
    helper = implementation_sources()["engineering_ci/git_source.py"]
    spec = importlib.util.spec_from_file_location("_eci_pytest_git_source", helper)
    git_source = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(git_source)

    prefix = Path(sys.prefix).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    stale_checkouts = {}

    def is_stale(entry: str) -> bool:
        path = Path(entry or ".").resolve()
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

    stale_startup_paths = sorted({entry for entry in sys.path if is_stale(entry)})
    if stale_startup_paths:
        raise PytestToolError(
            f"selected environment adds another checkout at startup: {', '.join(stale_startup_paths)}; "
            "remove the obsolete editable or startup binding through explicit environment maintenance"
        )
    return [entry for entry in paths if not is_stale(entry)]


def _bind_source_session(source: str, inherited: str, lock_path: str, checkout: str):
    paths = inherited.split(os.pathsep) if inherited else []
    if checkout:
        prefix = Path(sys.prefix).resolve()
        if _installed_distribution("engineering-ci", prefix) is not None:
            raise PytestToolError(
                f"the selected source-test environment still has engineering-ci installed: {prefix}\n"
                f'  uv pip uninstall --python "{sys.executable}" engineering-ci\n'
                "Then prepare the locked dependencies with uv sync --locked "
                "--no-install-project --inexact --group dev."
            )
        paths = _filter_checkout_paths(
            paths,
            project_root=Path(lock_path).parent.resolve(),
            checkout=Path(checkout).resolve(),
        )
        startup_spec = importlib.util.find_spec("engineering_ci")
        if startup_spec is not None:
            raise PytestToolError(
                "the selected source-test environment already binds engineering_ci at startup: "
                f"{startup_spec.origin}\n"
                "Remove the obsolete editable or .pth binding, then ensure dependencies with "
                "uv sync --locked --no-install-project --inexact --group dev."
            )
    paths = [source, *paths]
    os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    return list(dict.fromkeys(str(Path(entry or ".").resolve()) for entry in paths))


def _launch(
    source: str, lock_path: str, record_path: str, checkout: str, arguments: list[str]
) -> int:
    original_argv = list(sys.argv)
    # Restore user argv before importing pytest or loading any plugins/tests so
    # internal launcher parameters never leak into sys.argv.
    sys.argv[:] = [original_argv[0] if original_argv else "", *arguments]
    try:
        inherited = os.environ.pop(_SESSION_PATH_ENV, "")
        # Restore the native ``python -m pytest`` import roots before the tool and
        # its dependencies load, instead of appending them after tool selection.
        cwd_entry = _native_cwd_entry()
        try:
            if lock_path:
                # Startup bindings are validated against the interpreter's own
                # sys.path before any session root is added.
                paths = _bind_source_session(source, inherited, lock_path, checkout)
                front = list(dict.fromkeys([*filter(None, [cwd_entry]), *paths]))
                sys.path[:0] = front
                pytest_main, record = _load_pytest(
                    lock_path, excluded_paths=_consumer_exclusions(front)
                )
            else:
                if cwd_entry is not None:
                    sys.path.insert(0, cwd_entry)
                pytest_main, record = _load_consumer_pytest(inherited, cwd_entry)
        except Exception as exc:  # noqa: BLE001 - classify errors raised while importing pytest
            reason = f"pytest startup refused: {exc}"
            print(reason, file=sys.stderr)
            if record_path:
                Path(record_path).write_text(
                    json.dumps({"tool_refusal": reason}), encoding="utf-8"
                )
            return 4

        if record_path:
            Path(record_path).write_text(json.dumps(record), encoding="utf-8")
        pytest_main_file = Path(record["tool"]).with_name("__main__.py")
        sys.argv[0] = (
            str(pytest_main_file) if pytest_main_file.is_file() else record["tool"]
        )
        return pytest_main(arguments)
    finally:
        sys.argv[:] = original_argv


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
    inherited = environment.pop(_SESSION_PATH_ENV, environment.pop("PYTHONPATH", ""))
    if lock_path is None:
        inherited = os.pathsep.join(filter(None, (str(candidate_source), inherited)))
        environment["PYTHONPATH"] = inherited
    environment[_SESSION_PATH_ENV] = inherited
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
