"""Launch the selected environment's installed pytest with consumer inputs."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from importlib import metadata
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

_SESSION_PATH_ENV = "ECI_PYTEST_SESSION_PYTHONPATH"
_OBSERVE_PLUGINS = "--eci-observe-startup-plugins"
_TOOL_PACKAGES = ("pytest", "_pytest")
MAX_LAUNCH_RECORD_BYTES = 32768
_TOOL_IDENTITY_FIELDS = (
    "executable",
    "tool",
    "tool_version",
    "prefix",
    "python",
    "platform",
)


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
        "engineering_ci/tool_environment.py": launcher.with_name("tool_environment.py"),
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
    if spec is None or spec.loader is None:
        raise PytestToolError("git_source_helper_unavailable")
    git_source = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = git_source
    try:
        spec.loader.exec_module(git_source)
    finally:
        sys.modules.pop(spec.name, None)

    stale = git_source.stale_source_paths(
        [*sys.path, *paths], project_root=project_root, checkout=checkout
    )
    stale_startup_paths = sorted(stale.intersection(sys.path))
    if stale_startup_paths:
        raise PytestToolError(
            f"selected environment adds another checkout at startup: {', '.join(stale_startup_paths)}; "
            "remove the obsolete editable or startup binding through explicit environment maintenance"
        )
    return [entry for entry in paths if entry not in stale]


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
    candidate = str(Path(source).resolve())
    if paths[:1] != [candidate]:
        paths.insert(0, candidate)
    os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    return list(dict.fromkeys(str(Path(entry or ".").resolve()) for entry in paths))


def _resolve_origin(owner, root, runtime):
    try:
        origin = Path(inspect.getfile(inspect.unwrap(owner))).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        return False
    if any(origin.is_relative_to(directory) for directory in runtime):
        return None
    if not origin.is_relative_to(root):
        return False
    return origin, origin.relative_to(root).as_posix()


def _startup_plugin_sources(session, root, observer):
    config = session.config
    if config.inipath is not None and not config.inipath.resolve().is_relative_to(root):
        return None
    rootpath = getattr(config, "rootpath", None)
    if rootpath is not None:
        rootpath = Path(rootpath).resolve()
        if not rootpath.is_relative_to(root):
            return None
    # After collection finishes, pluginmanager and fixturemanager hold both
    # startup plugins and plugins/fixtures registered during collection hooks
    # (for example pytest_collect_file or pytest_pycollect_makemodule).
    fixtures = getattr(
        getattr(session, "_fixturemanager", None), "_arg2fixturedefs", None
    )
    if fixtures is None:
        return None
    runtime = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())
    sources = set()
    for plugin in config.pluginmanager.get_plugins():
        if plugin is observer:
            continue
        owner = plugin if isinstance(plugin, (ModuleType, type)) else type(plugin)
        resolved = _resolve_origin(owner, root, runtime)
        if resolved is False:
            return None
        if resolved is not None:
            sources.add(resolved[1])
    for definitions in fixtures.values():
        for fixture in definitions:
            resolved = _resolve_origin(fixture.func, root, runtime)
            if resolved is False:
                return None
            if resolved is None:
                continue
            origin, relative = resolved
            base = (getattr(fixture, "baseid", "") or "").split("::", 1)[0]
            if base and rootpath is not None:
                base_path = (rootpath / base).resolve()
                if base_path == origin and base_path.is_file():
                    continue
            sources.add(relative)
    return sorted(sources)


def _observe_pytest_startup(pytest_main, arguments):
    import pytest

    root = Path.cwd().resolve()
    sources = None

    class Observer:
        def pytest_sessionstart(self, session):
            def after_collection(outcome, hook_name, _implementations, arguments):
                nonlocal sources
                if (
                    hook_name != "pytest_collection"
                    or arguments.get("session") is not session
                    or outcome.excinfo is not None
                ):
                    return
                if session.testsfailed or session.shouldfail or session.shouldstop:
                    pytest.exit(
                        "observed pytest collection failure",
                        returncode=pytest.ExitCode.INTERRUPTED,
                    )
                sources = _startup_plugin_sources(session, root, self)
                pytest.exit("observed pytest registrations", returncode=0)

            # The monitor sees collection after its wrappers finish. Exiting
            # here stops pytest before it dispatches the test execution hook.
            config = session.config
            undo = config.pluginmanager.add_hookcall_monitoring(
                lambda *_: None, after_collection
            )
            config.add_cleanup(undo)

    return pytest_main(arguments, plugins=[Observer()]), sources


def _launch(
    source: str,
    lock_path: str,
    record_path: str,
    checkout: str,
    arguments: list[str],
    *,
    observe_plugins: bool = False,
) -> int:
    original_argv = list(sys.argv)
    # Restore user argv before importing pytest or loading any plugins/tests so
    # internal launcher parameters never leak into sys.argv.
    sys.argv[:] = [original_argv[0] if original_argv else "", *arguments]
    try:
        inherited = os.environ.pop(
            _SESSION_PATH_ENV, "" if lock_path else os.environ.get("PYTHONPATH", "")
        )
        # Restore the native ``python -m pytest`` import roots before the tool and
        # its dependencies load, instead of appending them after tool selection.
        cwd_entry = _native_cwd_entry()
        try:
            if lock_path or source:
                # Startup bindings are validated against the interpreter's own
                # sys.path before any session root is added.
                paths = _bind_source_session(
                    source, inherited, lock_path, checkout if lock_path else ""
                )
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
            _write_launch_record(record_path, {"state": "refused", "reason": reason})
            return 4

        record.update(
            state="ready",
            executable=sys.executable,
            prefix=sys.prefix,
            python=sys.version.split()[0],
            platform=sys.platform,
        )
        pytest_main_file = Path(record["tool"]).with_name("__main__.py")
        sys.argv[0] = (
            str(pytest_main_file) if pytest_main_file.is_file() else record["tool"]
        )
        _write_launch_record(record_path, record)
        if observe_plugins:
            code, record["startup_plugin_sources"] = _observe_pytest_startup(
                pytest_main, arguments
            )
        else:
            code = pytest_main(arguments)
        _write_launch_record(
            record_path, {**record, "state": "completed", "pytest_exit_code": int(code)}
        )
        return code
    finally:
        sys.argv[:] = original_argv


def _write_launch_record(path, record):
    if not path:
        return
    target = Path(path)
    temporary = target.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(record), encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        print(f"Cannot publish pytest launch record: {exc}", file=sys.stderr)


def observe_launch(raw, outer_exit_code, *, read_error=None):
    """Classify one launch using its own record and outer process observation."""
    observation = {"status": "unknown", "outer_exit_code": outer_exit_code}
    if read_error is not None:
        return {
            **observation,
            "reason": "pytest_launch_record_unavailable",
            "diagnostic": read_error,
        }
    if not raw:
        return {**observation, "reason": "pytest_launch_record_missing"}
    try:
        if len(raw.encode("utf-8")) > MAX_LAUNCH_RECORD_BYTES:
            raise ValueError("pytest launch record exceeds its size limit")
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise TypeError("pytest launch record must be an object")
        state = record.get("state")
        if (
            state == "refused"
            and isinstance(record.get("reason"), str)
            and record["reason"]
        ):
            return {
                **observation,
                "status": "refused",
                "reason": record["reason"],
                "record": record,
            }
        if state not in {"ready", "completed"} or not all(
            isinstance(record.get(key), str) and record[key]
            for key in _TOOL_IDENTITY_FIELDS
        ):
            raise ValueError(
                "pytest launch record has an invalid state or tool identity"
            )
        if state == "ready":
            return {
                **observation,
                "reason": "pytest_completion_unobserved",
                "record": record,
            }
        native_exit = record.get("pytest_exit_code")
        if type(native_exit) is not int:
            raise ValueError("completed pytest launch record has no integer exit")
        if native_exit != outer_exit_code:
            return {
                **observation,
                "reason": "pytest_outer_exit_mismatch",
                "record": record,
            }
        return {
            **observation,
            "status": "completed",
            "native_exit_code": native_exit,
            "record": record,
        }
    except (TypeError, ValueError, RecursionError) as exc:
        return {
            **observation,
            "reason": "pytest_launch_record_invalid",
            "diagnostic": str(exc),
        }


def launch_tool_identity(launch):
    record = launch.get("record", {})
    if record.get("state") not in {"ready", "completed"}:
        return {}
    return {key: record[key] for key in _TOOL_IDENTITY_FIELDS if key in record}


def launch_test_result(launch):
    if launch["status"] == "completed":
        code = launch["native_exit_code"]
        return {"status": "passed" if code == 0 else "failed", "exit_code": code}
    return {
        "status": "not_executed" if launch["status"] == "refused" else "unknown",
        "reason": launch["reason"],
        "exit_code": None,
    }


def launcher_command(
    arguments,
    *,
    python,
    launcher,
    candidate_source="",
    lock_path="",
    record_path="",
    source_checkout="",
    observe_plugins=False,
):
    return [
        os.fspath(python),
        "-X",
        "utf8",
        "-P",
        os.fspath(launcher),
        *([_OBSERVE_PLUGINS] if observe_plugins else []),
        os.fspath(candidate_source),
        os.fspath(lock_path),
        os.fspath(record_path),
        os.fspath(source_checkout),
        *arguments,
    ]


class BoundPytestInvocation(NamedTuple):
    """Single source-bound Host pytest invocation synthesized from actual checkout."""

    argv: tuple[str, ...]
    cwd: Path
    candidate_source: str
    lock_path: Path | None
    source_checkout: Path | None
    environment: dict[str, str]
    source_kind: str
    targets: tuple[str, ...]
    full_suite: bool
    junit_path: Path | None
    report_directory: Path | None
    record_path: Path | None


def bind_actual_invocation(
    arguments: Sequence[str],
    *,
    python: str | Path,
    root: Path | str,
    candidate_source: str | Path,
    environment: Mapping[str, str],
    lock_path: Path | str | None = None,
    source_checkout: Path | str | None = None,
    record_path: Path | str | None = None,
    source_kind: str = "worktree",
    targets: Sequence[str] = (),
    full_suite: bool = False,
    junit_path: Path | str | None = None,
    report_directory: Path | str | None = None,
    launcher: Path | str | None = None,
    observe_plugins: bool = False,
) -> BoundPytestInvocation:
    """Synthesize one complete Host pytest invocation bound to the actual checkout.

    Projects the invocation environment through :func:`project_invocation_env`,
    binds report output directory prior to temporary checkout cleanup, and builds
    the exact launcher argv without mutating process-global state.
    """
    from engineering_ci.tool_environment import project_invocation_env

    cwd = Path(root).resolve()
    resolved_lock = Path(lock_path) if lock_path is not None else None
    resolved_checkout = (
        Path(source_checkout).resolve()
        if source_checkout is not None
        else (cwd if resolved_lock is not None else None)
    )
    resolved_report_dir = (
        Path(report_directory)
        if (report_directory is not None and not observe_plugins)
        else None
    )
    resolved_junit = Path(junit_path).resolve() if junit_path is not None else None
    resolved_record = Path(record_path) if record_path is not None else None

    env_input = dict(environment)
    if resolved_report_dir is not None:
        env_input["ECI_PYTEST_REPORT_DIRECTORY"] = str(resolved_report_dir)

    projected = project_invocation_env(
        env_input,
        mode="pytest_session",
        candidate_source=str(candidate_source),
        lock_path=resolved_lock,
        session_path_env=_SESSION_PATH_ENV,
    )
    projected_env = projected.to_dict()
    if observe_plugins:
        projected_env["ECI_PYTEST_NO_AUTO_REPORT"] = "1"
    command = launcher_command(
        list(arguments),
        python=python,
        launcher=Path(launcher).resolve()
        if launcher is not None
        else Path(__file__).resolve(),
        candidate_source=str(candidate_source),
        lock_path=str(resolved_lock) if resolved_lock is not None else "",
        record_path=str(resolved_record) if resolved_record is not None else "",
        source_checkout=(
            str(resolved_checkout)
            if (resolved_lock is not None and resolved_checkout is not None)
            else ""
        ),
        observe_plugins=observe_plugins,
    )
    return BoundPytestInvocation(
        argv=tuple(command),
        cwd=cwd,
        candidate_source=str(candidate_source),
        lock_path=resolved_lock,
        source_checkout=resolved_checkout,
        environment=projected_env,
        source_kind=source_kind,
        targets=tuple(targets),
        full_suite=bool(full_suite),
        junit_path=resolved_junit,
        report_directory=resolved_report_dir,
        record_path=resolved_record,
    )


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
    source_kind="worktree",
    targets=(),
    full_suite=False,
    junit_path=None,
    report_directory=None,
    observe_plugins=False,
):
    """Capture launcher readiness separately from the native pytest exit.

    Always writes and observes ``launch.json`` (even when ``capture is None``)
    so premature process exit 0 before pytest launch cannot spoof success on
    direct single-Ref CLI runs.
    """
    capturing = capture is not None
    with tempfile.TemporaryDirectory(prefix="eci-pytest-") as directory:
        path = Path(directory) / "launch.json"
        invocation = bind_actual_invocation(
            arguments,
            python=python,
            root=root,
            candidate_source=candidate_source,
            environment=environment,
            lock_path=lock_path,
            source_checkout=source_checkout,
            record_path=path,
            source_kind=source_kind,
            targets=targets,
            full_suite=full_suite,
            junit_path=junit_path,
            report_directory=report_directory,
            observe_plugins=observe_plugins,
        )
        command = list(invocation.argv)
        try:
            result = subprocess.run(
                command,
                cwd=invocation.cwd,
                env=invocation.environment,
                capture_output=capturing,
                encoding="utf-8" if capturing else None,
                errors="replace" if capturing else None,
                check=False,
            )
        except OSError as exc:
            reason = f"pytest is not launchable: {exc}"
            print(reason, file=sys.stderr)
            if capture is not None:
                capture.update(
                    tool_refusal=reason,
                    stderr=reason + "\n",
                    argv=command,
                    launch={
                        "status": "refused",
                        "reason": reason,
                        "outer_exit_code": None,
                    },
                )
            return 4
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_LAUNCH_RECORD_BYTES + 1).decode("utf-8")
        except FileNotFoundError:
            launch = observe_launch(None, result.returncode)
        except (OSError, UnicodeError) as exc:
            launch = observe_launch(None, result.returncode, read_error=str(exc))
        else:
            launch = observe_launch(raw, result.returncode)
    if capture is not None:
        capture.update(
            {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "argv": command,
                "executable": command[0],
                "execution_source": str(invocation.cwd),
                "launch": launch,
                **launch_tool_identity(launch),
            }
        )
    if launch["status"] == "refused":
        if capture is not None:
            capture["tool_refusal"] = launch["reason"]
        print(launch["reason"], file=sys.stderr)
        return 4
    if launch["status"] == "completed":
        return launch["native_exit_code"]
    if capture is None:
        print(
            f"pytest completion unverified: {launch.get('reason') or 'unknown'}",
            file=sys.stderr,
        )
    return result.returncode or 4


if __name__ == "__main__":
    observe_plugins = sys.argv[1:2] == [_OBSERVE_PLUGINS]
    launch_args = sys.argv[2:] if observe_plugins else sys.argv[1:]
    raise SystemExit(
        _launch(*launch_args[:4], launch_args[4:], observe_plugins=observe_plugins)
    )
