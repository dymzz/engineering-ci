"""Shared tool environment binding, readiness checks and invocation env projection.

Implements IP12.C2 (``TOOL.environment``) shared across shell/CLI/Verify/pytest/
consumer callers without introducing a second environment resolver or silently
mutating project Python metadata.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from types import MappingProxyType

from . import git_source

ECI_BOUND_ENV_MARKERS: tuple[str, ...] = (
    "ECI_BOUND_PYTHON",
    "ECI_BOUND_LEFTHOOK",
    "ECI_BOUND_WORKTREE_SH",
    "ECI_BOUND_ENV_SH",
    "ECI_BOUND_PROJECT_SH",
    "ECI_BOUND_UV_PROJECT",
    "ECI_BOUND_UV_ENV",
    "ECI_BOUND_HOOK_PREFLIGHT",
)

DNS_PREFLIGHT_SCOPES: frozenset[str] = frozenset({"host", "container", "dagger", "uv"})
INVOCATION_ENV_MODES: frozenset[str] = frozenset(
    {"clean_tool", "pytest_session", "consumer_isolation"}
)
SESSION_PYTHONPATH_ENV = "ECI_PYTEST_SESSION_PYTHONPATH"


class ToolEnvironmentError(ValueError):
    """Environment binding, tool readiness or invocation projection failure."""

    def __init__(self, message: str, *, code: str = "tool_environment_error") -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class BoundEnvironment:
    """Resolved checkout, interpreter and dependency environment binding."""

    project_root: Path
    checkout_root: Path
    managed_eci_source: bool
    candidate_source: Path | None
    environment_root: Path
    bin_dir: Path
    python_executable: str
    launcher_identity: tuple[Path, str]
    lock_path: Path | None
    pyproject_path: Path | None
    python_version_file: str | None
    requires_python: str | None
    dagger_requires_python: str | None
    is_venv: bool
    uv_project_environment: str | None
    source_composition_verified: bool
    cache_root: Path | None
    cwd: Path


@dataclass(frozen=True)
class ReadyTool:
    """Verified ready tool binary bound to a specific environment and lock pin."""

    tool_name: str
    distribution_name: str
    executable: str
    expected_version: str
    actual_version: str
    pin_source: str
    environment_root: Path
    allow_external: bool
    companion_bins: tuple[tuple[str, str], ...] = ()
    uv_sync_checked: bool = False


@dataclass(frozen=True)
class ProjectedInvocationEnv:
    """Projected environment mapping for a concrete tool or consumer invocation."""

    mode: str
    env: Mapping[str, str]
    stripped_keys: tuple[str, ...] = ()
    stripped_env_roots: tuple[Path, ...] = ()
    preserved_uv_environment: Path | None = None
    candidate_source: Path | None = None
    session_pythonpath: str | None = None

    def to_dict(self) -> dict[str, str]:
        return dict(self.env)


@dataclass(frozen=True)
class DnsPreflightResult:
    """Read-only DNS reachability probe scoped to host/container/dagger/uv."""

    scope: str
    host: str
    reachable: bool
    addresses: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class PythonRuntimeTrack:
    """Dual-track governance report comparing live runtime against target track."""

    live_python: str
    python_version_pin: str | None
    root_requires_python: str | None
    dagger_requires_python: str | None
    target_version: str
    migration_status: str
    blockers: tuple[str, ...] = ()


def launcher_identity(path: str | os.PathLike[str]) -> tuple[Path, str]:
    """Identify a Python launcher by its resolved bin directory and filename.

    Resolves directory symlinks (so aliases of the same venv match) without
    dereferencing the launcher binary itself (so distinct POSIX venvs that
    symlink the same base Python interpreter remain distinct).
    """
    launcher = Path(os.path.abspath(os.fspath(path)))
    name = launcher.name.casefold() if os.name == "nt" else launcher.name
    return launcher.parent.resolve(), name


def _resolved_optional_path(raw: str | os.PathLike[str] | None) -> Path | None:
    if raw is None:
        return None
    text = os.fspath(raw)
    if not text or not text.strip():
        return None
    try:
        return Path(text).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _matching_env_keys(env: Mapping[str, str], target: str) -> list[str]:
    if os.name == "nt":
        upper = target.upper()
        return [key for key in env if key.upper() == upper]
    return [target] if target in env else []


def _env_get(env: Mapping[str, str], target: str) -> str | None:
    keys = _matching_env_keys(env, target)
    if not keys:
        return None
    return env.get(keys[0])


def _is_eci_owned_path(raw_path: str, *, source: Path, consumer: Path) -> bool:
    """Return whether ``raw_path`` points inside ECI's checkout family rather than ``consumer``."""
    candidate = _resolved_optional_path(raw_path)
    if candidate is None:
        return False
    if candidate == consumer or candidate.is_relative_to(consumer):
        return False
    if candidate == source or candidate.is_relative_to(source):
        return True
    checkout = git_source.enclosing_git_checkout(candidate)
    if checkout is None:
        return False
    return checkout == source or git_source.shared_git_common_dir(source, checkout)


def _is_host_session_path(
    resolved: Path, *, active_prefix: Path | None, consumer: Path
) -> bool:
    """Return whether ``resolved`` is this tool's host env, not a consumer target."""
    return (
        active_prefix is not None
        and resolved == active_prefix
        and not (resolved == consumer or resolved.is_relative_to(consumer))
    )


def _read_python_version_file(project_root: Path) -> str | None:
    version_file = project_root / ".python-version"
    if not version_file.is_file():
        return None
    try:
        text = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _read_requires_python(pyproject_path: Path) -> str | None:
    if not pyproject_path.is_file():
        return None
    try:
        with pyproject_path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    project = data.get("project")
    if isinstance(project, dict):
        requires = project.get("requires-python")
        if isinstance(requires, str) and requires.strip():
            return requires.strip()
    return None


def _normalize_distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def required_tool_version(
    project_root: Path | str,
    distribution_name: str,
    *,
    lock_name: str | None = None,
    display_name: str | None = None,
) -> tuple[str, str]:
    """Read a single exact locked version pin from ``pyproject.toml`` or ``uv.lock``."""
    root = Path(project_root)
    label = display_name or distribution_name
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as manifest:
            dev = tomllib.load(manifest).get("dependency-groups", {}).get("dev", [])
        pattern = re.compile(
            rf"{re.escape(distribution_name)}\s*==\s*([\w.+!-]+)", re.IGNORECASE
        )
        pins = {
            match[1]
            for requirement in dev
            if isinstance(requirement, str)
            and (match := pattern.fullmatch(requirement.strip()))
        }
        if len(pins) == 1:
            return pins.pop(), "pyproject.toml"

    lock_path = root / "uv.lock"
    try:
        with lock_path.open("rb") as lock:
            packages = tomllib.load(lock).get("package", [])
    except (FileNotFoundError, tomllib.TOMLDecodeError) as exc:
        raise ToolEnvironmentError(
            f"cannot read the {label} pin from {lock_path}",
            code="tool_pin_unreadable",
        ) from exc
    target_lock_name = _normalize_distribution_name(lock_name or distribution_name)
    versions = {
        package["version"]
        for package in packages
        if isinstance(package, dict)
        and isinstance(package.get("name"), str)
        and _normalize_distribution_name(package["name"]) == target_lock_name
        and isinstance(package.get("version"), str)
        and package["version"]
    }
    if len(versions) != 1:
        raise ToolEnvironmentError(
            f"cannot identify a single locked {label} version in {lock_path}",
            code="tool_pin_ambiguous",
        )
    return versions.pop(), "uv.lock"


def resolve_tool_binary(
    tool_name: str,
    *,
    python_executable: str | os.PathLike[str] | None = None,
    allow_external: bool = True,
    bound_tool_env: str | None = None,
    bound_python_env: str | None = "ECI_BOUND_PYTHON",
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str:
    """Resolve a tool executable for the selected Python environment.

    Inherited ``ECI_BOUND_*`` markers are never treated as authority when
    ``allow_external=False``, and when ``allow_external=True`` they are honored
    only when paired with ``bound_python_env`` whose ``launcher_identity``
    matches ``python_executable``.
    """
    env = os.environ if environ is None else environ
    py_exe = os.fspath(
        sys.executable if python_executable is None else python_executable
    )
    if allow_external and bound_tool_env and bound_python_env:
        bound = _env_get(env, bound_tool_env)
        bound_python = _env_get(env, bound_python_env)
        if (
            bound
            and bound_python
            and launcher_identity(bound_python) == launcher_identity(py_exe)
        ):
            candidate = Path(bound)
            if candidate.is_file():
                return str(candidate)
            raise FileNotFoundError(f"bound {tool_name} executable not found: {bound}")
    names = (f"{tool_name}.exe", tool_name) if os.name == "nt" else (tool_name,)
    # A virtual environment can link its Python launcher to the base interpreter.
    sibling_dir = Path(py_exe).parent
    for name in names:
        candidate = sibling_dir / name
        if candidate.is_file() and (
            allow_external or candidate.resolve().parent == sibling_dir.resolve()
        ):
            return str(candidate)
    if not allow_external:
        raise FileNotFoundError(f"{tool_name} is not available in {sibling_dir}")
    resolved = which(tool_name)
    if resolved:
        return resolved
    raise FileNotFoundError(f"{tool_name} executable not found")


def _site_packages_for_prefix(
    environment_root: Path,
    *,
    sysconfig_get_path: Callable[..., str] = sysconfig.get_path,
) -> set[str]:
    current_prefix = Path(sys.prefix).resolve()
    if environment_root == current_prefix:
        return {
            str(path)
            for key in ("purelib", "platlib")
            if (path := Path(sysconfig_get_path(key)).resolve()).is_relative_to(
                environment_root
            )
        }
    sites: set[str] = set()
    env_vars = {"base": str(environment_root), "platbase": str(environment_root)}
    for key in ("purelib", "platlib"):
        try:
            raw = sysconfig_get_path(key, vars=env_vars)
        except TypeError:
            raw = sysconfig_get_path(key)
        candidate = Path(raw).resolve()
        if candidate.is_relative_to(environment_root) and candidate.is_dir():
            sites.add(str(candidate))
    for pattern in (
        "Lib/site-packages",
        "lib/python*/site-packages",
        "lib64/python*/site-packages",
    ):
        for match in environment_root.glob(pattern):
            resolved = match.resolve()
            if resolved.is_relative_to(environment_root) and resolved.is_dir():
                sites.add(str(resolved))
    return sites


def bind_environment(
    *,
    cwd: Path | str | None = None,
    project_root: Path | str | None = None,
    python_executable: str | os.PathLike[str] | None = None,
    prefix: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    require_venv: bool = False,
    check_uv_env_agreement: bool = True,
    verify_source_composition: bool = False,
    expected_module_file: Path | str | None = None,
    expected_module_relpath: str | None = None,
    git_source_script: Path | str | None = None,
    cache_root: Path | str | None = None,
    check_output: Callable[..., bytes] = subprocess.check_output,
) -> BoundEnvironment:
    """Bind the candidate project checkout, Python launcher and dependency environment."""
    env = os.environ if environ is None else environ
    resolved_cwd = Path.cwd().resolve() if cwd is None else Path(cwd).resolve()
    if project_root is not None:
        resolved_root = Path(project_root).resolve()
    else:
        resolved_root = git_source.enclosing_git_checkout(resolved_cwd) or resolved_cwd
    managed, error = git_source.eci_source_contract(resolved_root)
    if error:
        raise ToolEnvironmentError(error, code="source_contract_invalid")
    if managed and expected_module_file is not None and expected_module_relpath:
        expected_target = (resolved_root / expected_module_relpath).resolve()
        if Path(expected_module_file).resolve() != expected_target:
            raise ToolEnvironmentError(
                f"bind PYTHONPATH to the candidate source at {resolved_root / 'src'}",
                code="candidate_source_mismatch",
            )

    raw_prefix = sys.prefix if prefix is None else os.fspath(prefix)
    env_root = Path(raw_prefix).resolve()
    py_exe = os.fspath(
        sys.executable if python_executable is None else python_executable
    )
    bin_dir = Path(py_exe).parent.resolve()
    is_venv = (env_root / "pyvenv.cfg").is_file() and bin_dir.parent == env_root
    if require_venv and not is_venv:
        raise ToolEnvironmentError(
            f"Verify requires a prepared dependency environment: {raw_prefix}",
            code="venv_required",
        )

    selected_uv_env = _env_get(env, "UV_PROJECT_ENVIRONMENT")
    if check_uv_env_agreement and selected_uv_env:
        selected_resolved = (resolved_root / selected_uv_env).resolve()
        if selected_resolved != env_root:
            raise ToolEnvironmentError(
                f"UV_PROJECT_ENVIRONMENT={selected_uv_env} disagrees with sys.prefix={env_root}",
                code="uv_env_mismatch",
            )

    composition_verified = False
    if verify_source_composition:
        script_path = (
            Path(git_source_script)
            if git_source_script is not None
            else Path(git_source.__file__).resolve()
        )
        clean_env = project_invocation_env(env, mode="clean_tool").to_dict()
        try:
            check_output(
                (
                    py_exe,
                    "-P",
                    "-X",
                    "utf8",
                    str(script_path),
                    "check-environment",
                ),
                stdin=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                env=clean_env,
            )
        except subprocess.CalledProcessError as exc:
            raw_output = exc.output
            if isinstance(raw_output, bytes):
                detail = raw_output.decode("utf-8", errors="replace").strip()
            else:
                detail = str(raw_output or "").strip()
            raise ToolEnvironmentError(
                f"incompatible source-development environment: {detail}",
                code="incompatible_source_environment",
            ) from exc
        composition_verified = True

    pyproject = resolved_root / "pyproject.toml"
    lock_file = resolved_root / "uv.lock"
    dagger_pyproject = resolved_root / ".dagger" / "pyproject.toml"
    candidate_src = resolved_root / "src" if managed else None
    resolved_cache = (
        Path(cache_root).resolve()
        if cache_root is not None
        else _resolved_optional_path(_env_get(env, "UV_CACHE_DIR"))
    )

    return BoundEnvironment(
        project_root=resolved_root,
        checkout_root=resolved_root,
        managed_eci_source=managed,
        candidate_source=candidate_src,
        environment_root=env_root,
        bin_dir=bin_dir,
        python_executable=py_exe,
        launcher_identity=launcher_identity(py_exe),
        lock_path=lock_file if lock_file.is_file() else None,
        pyproject_path=pyproject if pyproject.is_file() else None,
        python_version_file=_read_python_version_file(resolved_root),
        requires_python=_read_requires_python(pyproject),
        dagger_requires_python=_read_requires_python(dagger_pyproject),
        is_venv=is_venv,
        uv_project_environment=selected_uv_env,
        source_composition_verified=composition_verified,
        cache_root=resolved_cache,
        cwd=resolved_cwd,
    )


def require_ready_tool(
    bound_env: BoundEnvironment,
    tool_name: str,
    *,
    distribution_name: str | None = None,
    lock_name: str | None = None,
    display_name: str | None = None,
    version_args: Sequence[str] = ("version",),
    require_companion_bins: Sequence[str] = (),
    allow_external: bool = False,
    bound_tool_env: str | None = None,
    environ: Mapping[str, str] | None = None,
    verify_uv_sync: bool = False,
    tool_binary_resolver: Callable[[], str] | None = None,
    check_output: Callable[..., bytes] = subprocess.check_output,
    which: Callable[[str], str | None] = shutil.which,
    distributions_lookup: Callable[..., object] = metadata.distributions,
    sysconfig_get_path: Callable[..., str] = sysconfig.get_path,
) -> ReadyTool:
    """Verify a locked tool distribution and executable inside ``bound_env``.

    Never falls back to ``PATH`` when ``allow_external=False`` and never runs a
    mutating ``uv sync``; when ``verify_uv_sync=True`` it runs only the read-only
    ``uv sync --locked --check --no-install-project --inexact --offline`` check.
    """
    env = os.environ if environ is None else environ
    dist_name = distribution_name or tool_name
    label = display_name or tool_name

    executable = (
        tool_binary_resolver()
        if tool_binary_resolver is not None
        else resolve_tool_binary(
            tool_name,
            python_executable=bound_env.python_executable,
            allow_external=allow_external,
            bound_tool_env=bound_tool_env,
            environ=env,
            which=which,
        )
    )

    sites = _site_packages_for_prefix(
        bound_env.environment_root, sysconfig_get_path=sysconfig_get_path
    )
    expected, pin_file = required_tool_version(
        bound_env.project_root,
        dist_name,
        lock_name=lock_name,
        display_name=label,
    )
    dist = next(iter(distributions_lookup(name=dist_name, path=sites)), None)
    if dist is None or dist.version != expected:
        installed = dist.version if dist else "missing"
        raise ToolEnvironmentError(
            f"{label} distribution: {pin_file} requires {expected}, found {installed} in {bound_env.environment_root}",
            code="tool_distribution_mismatch",
        )

    companions: list[tuple[str, str]] = []
    for companion in require_companion_bins:
        resolved_companion = which(companion)
        if not resolved_companion:
            raise FileNotFoundError(f"{companion} is not available on PATH")
        companions.append((companion, resolved_companion))

    clean_env = project_invocation_env(env, mode="clean_tool").to_dict()
    uv_checked = False
    if verify_uv_sync:
        uv_bin = which("uv")
        if not uv_bin:
            raise FileNotFoundError("uv is not available on PATH")
        uv_env = {
            **clean_env,
            "UV_PROJECT": str(bound_env.project_root),
            "UV_PROJECT_ENVIRONMENT": str(bound_env.environment_root),
        }
        try:
            check_output(
                (
                    uv_bin,
                    "sync",
                    "--locked",
                    "--check",
                    "--no-install-project",
                    "--inexact",
                    "--offline",
                ),
                stdin=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                env=uv_env,
            )
        except subprocess.CalledProcessError as exc:
            raw_output = exc.output
            detail = (
                raw_output.decode("utf-8", errors="replace").strip()
                if isinstance(raw_output, bytes)
                else str(raw_output or "").strip()
            )
            raise ToolEnvironmentError(
                f"uv lock environment check failed for {bound_env.environment_root}: {detail}",
                code="uv_sync_check_failed",
            ) from exc
        uv_checked = True

    raw_version = check_output(
        (executable, *version_args),
        stdin=subprocess.DEVNULL,
        env=clean_env,
    )
    actual = (
        raw_version.decode("utf-8").strip()
        if isinstance(raw_version, bytes)
        else str(raw_version).strip()
    )
    if actual != expected:
        raise ToolEnvironmentError(
            f"{label} executable: {pin_file} requires {expected}, {executable} reports {actual}",
            code="tool_executable_version_mismatch",
        )

    return ReadyTool(
        tool_name=tool_name,
        distribution_name=dist_name,
        executable=executable,
        expected_version=expected,
        actual_version=actual,
        pin_source=pin_file,
        environment_root=bound_env.environment_root,
        allow_external=allow_external,
        companion_bins=tuple(companions),
        uv_sync_checked=uv_checked,
    )


def project_invocation_env(
    base_env: Mapping[str, str] | None = None,
    *,
    mode: str = "clean_tool",
    candidate_source: Path | str | None = None,
    lock_path: Path | str | None = None,
    source_root: Path | str | None = None,
    consumer_root: Path | str | None = None,
    active_prefix: Path | str | None = None,
    session_path_env: str = SESSION_PYTHONPATH_ENV,
    strip_bound_markers: bool = False,
) -> ProjectedInvocationEnv:
    """Project subprocess environment variables for clean tool, pytest or consumer runs."""
    if mode not in INVOCATION_ENV_MODES:
        raise ToolEnvironmentError(
            f"unsupported invocation environment mode: {mode}",
            code="unsupported_env_mode",
        )

    env = dict(os.environ if base_env is None else base_env)
    stripped_keys: list[str] = []

    if mode == "clean_tool":
        if strip_bound_markers:
            for target in ECI_BOUND_ENV_MARKERS:
                for key in _matching_env_keys(env, target):
                    env.pop(key, None)
                    stripped_keys.append(key)
        env["PYTHONPATH"] = ""
        return ProjectedInvocationEnv(
            mode=mode,
            env=MappingProxyType(env),
            stripped_keys=tuple(stripped_keys),
        )

    if mode == "pytest_session":
        if strip_bound_markers:
            for target in ECI_BOUND_ENV_MARKERS:
                for key in _matching_env_keys(env, target):
                    env.pop(key, None)
                    stripped_keys.append(key)
        # Preserve native PYTHONSAFEPATH and relative paths while projecting session PYTHONPATH.
        inherited = ""
        session_keys = _matching_env_keys(env, session_path_env)
        pypath_keys = _matching_env_keys(env, "PYTHONPATH")
        if session_keys:
            inherited = env.pop(session_keys[0], "")
            for extra in session_keys[1:]:
                env.pop(extra, None)
            for key in pypath_keys:
                env.pop(key, None)
        elif pypath_keys:
            inherited = env.pop(pypath_keys[0], "")
            for extra in pypath_keys[1:]:
                env.pop(extra, None)
        candidate_path = (
            Path(candidate_source) if candidate_source is not None else None
        )
        if lock_path is None and candidate_source is not None:
            inherited = os.pathsep.join(
                filter(None, (str(candidate_source), inherited))
            )
            env["PYTHONPATH"] = inherited
        env[session_path_env] = inherited
        return ProjectedInvocationEnv(
            mode=mode,
            env=MappingProxyType(env),
            stripped_keys=tuple(stripped_keys),
            candidate_source=candidate_path,
            session_pythonpath=inherited,
        )

    # mode == "consumer_isolation"
    if source_root is None or consumer_root is None:
        raise ToolEnvironmentError(
            "consumer_isolation requires both source_root and consumer_root",
            code="consumer_isolation_args_missing",
        )
    src_root = Path(source_root).resolve()
    cons_root = Path(consumer_root).resolve()
    stripped_envs: list[Path] = []
    kept_uv_env: Path | None = None
    if active_prefix is not None:
        resolved_active_prefix = _resolved_optional_path(active_prefix)
    else:
        resolved_active_prefix = (
            _resolved_optional_path(sys.prefix)
            if sys.prefix != getattr(sys, "base_prefix", sys.prefix)
            else None
        )

    for target in ECI_BOUND_ENV_MARKERS:
        for key in _matching_env_keys(env, target):
            env.pop(key, None)
            stripped_keys.append(key)

    for target in ("UV_PROJECT", "UV_PROJECT_ENVIRONMENT"):
        for key in _matching_env_keys(env, target):
            val = env.get(key)
            if val and _is_eci_owned_path(val, source=src_root, consumer=cons_root):
                env.pop(key, None)
                stripped_keys.append(key)
                if target == "UV_PROJECT_ENVIRONMENT":
                    resolved_env = _resolved_optional_path(val)
                    if resolved_env is not None and resolved_env not in stripped_envs:
                        stripped_envs.append(resolved_env)
            elif target == "UV_PROJECT_ENVIRONMENT" and val:
                resolved_env = _resolved_optional_path(val)
                if resolved_env is not None and _is_host_session_path(
                    resolved_env,
                    active_prefix=resolved_active_prefix,
                    consumer=cons_root,
                ):
                    env.pop(key, None)
                    stripped_keys.append(key)
                    if resolved_env not in stripped_envs:
                        stripped_envs.append(resolved_env)
                else:
                    kept_uv_env = resolved_env

    for key in _matching_env_keys(env, "VIRTUAL_ENV"):
        venv_val = env.get(key)
        if not venv_val:
            continue
        resolved_venv = _resolved_optional_path(venv_val)
        implicit_out_of_repo_eci = (
            resolved_venv is not None
            and _is_host_session_path(
                resolved_venv, active_prefix=resolved_active_prefix, consumer=cons_root
            )
            and resolved_venv != kept_uv_env
        )
        if (
            _is_eci_owned_path(venv_val, source=src_root, consumer=cons_root)
            or (resolved_venv is not None and resolved_venv in stripped_envs)
            or implicit_out_of_repo_eci
        ):
            env.pop(key, None)
            stripped_keys.append(key)
            if resolved_venv is not None and resolved_venv not in stripped_envs:
                stripped_envs.append(resolved_venv)

    for key in _matching_env_keys(env, "PYTHONPATH"):
        pypath = env.get(key)
        if pypath is None:
            continue
        kept_entries = [
            item
            for item in pypath.split(os.pathsep)
            if item
            and not _is_eci_owned_path(item, source=src_root, consumer=cons_root)
        ]
        if kept_entries:
            env[key] = os.pathsep.join(kept_entries)
        else:
            env.pop(key, None)
            stripped_keys.append(key)

    if stripped_envs:
        stripped_bin_dirs = {
            sub.resolve()
            for venv_dir in stripped_envs
            for sub in (venv_dir / "Scripts", venv_dir / "bin")
        }
        for key in _matching_env_keys(env, "PATH"):
            raw_path = env.get(key)
            if not raw_path:
                continue
            kept_path = [
                item
                for item in raw_path.split(os.pathsep)
                if item and _resolved_optional_path(item) not in stripped_bin_dirs
            ]
            env[key] = os.pathsep.join(kept_path)

    return ProjectedInvocationEnv(
        mode=mode,
        env=MappingProxyType(env),
        stripped_keys=tuple(stripped_keys),
        stripped_env_roots=tuple(stripped_envs),
        preserved_uv_environment=kept_uv_env,
    )


def diagnose_dns_preflight(
    hosts: Sequence[str],
    *,
    scope: str = "host",
    resolver: Callable[..., Sequence[tuple[object, ...]]] = socket.getaddrinfo,
) -> tuple[DnsPreflightResult, ...]:
    """Run read-only DNS preflight probes separated by host/container/dagger/uv scope."""
    if scope not in DNS_PREFLIGHT_SCOPES:
        raise ToolEnvironmentError(
            f"unsupported DNS preflight scope: {scope}",
            code="unsupported_dns_scope",
        )
    results: list[DnsPreflightResult] = []
    for raw_host in hosts:
        host = raw_host.strip() if isinstance(raw_host, str) else ""
        if not host:
            raise ToolEnvironmentError(
                "DNS preflight host must be a non-empty string",
                code="invalid_dns_host",
            )
        try:
            infos = resolver(host, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            results.append(
                DnsPreflightResult(
                    scope=scope,
                    host=host,
                    reachable=False,
                    addresses=(),
                    error=str(exc),
                )
            )
            continue
        addresses = tuple(
            dict.fromkeys(
                str(entry[4][0])
                for entry in infos
                if len(entry) >= 5
                and isinstance(entry[4], tuple)
                and entry[4]
                and isinstance(entry[4][0], str)
            )
        )
        results.append(
            DnsPreflightResult(
                scope=scope,
                host=host,
                reachable=bool(addresses),
                addresses=addresses,
                error=None if addresses else "no addresses returned",
            )
        )
    return tuple(results)


def _version_tuple(raw: str) -> tuple[int, ...]:
    parts = [int(item) for item in re.findall(r"\d+", raw)[:3]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _requires_python_excludes(specifier: str | None, target_version: str) -> bool:
    if not specifier:
        return True
    target = _version_tuple(target_version)
    clauses = [clause.strip() for clause in specifier.split(",") if clause.strip()]
    if not clauses:
        return True
    for clause in clauses:
        match = re.fullmatch(
            r"(>=|<=|==|!=|>|<)\s*(\d+(?:\.\d+){0,2})(?:\.\*)?", clause
        )
        if not match:
            continue
        op, raw_ver = match.groups()
        bound = _version_tuple(raw_ver)
        if op == ">=" and not (target >= bound):
            return True
        if op == ">" and not (target > bound):
            return True
        if op == "<=" and not (target <= bound):
            return True
        if op == "<" and not (target < bound):
            return True
        if (
            op == "=="
            and target[: len(raw_ver.split("."))] != bound[: len(raw_ver.split("."))]
        ):
            return True
        if (
            op == "!="
            and target[: len(raw_ver.split("."))] == bound[: len(raw_ver.split("."))]
        ):
            return True
    return False


def python_runtime_track(
    project_root: Path | str,
    *,
    target_version: str = "3.13.5",
    live_version: str | None = None,
) -> PythonRuntimeTrack:
    """Report current runtime vs target Python track without mutating project metadata.

    Per v1.1.1 X28 / X51, current ECI remains on ``>=3.14``; moving to ``3.13.5``
    is a separate full migration obligation across ``.python-version``, root and
    ``.dagger`` ``pyproject.toml`` / ``uv.lock``, and CI/release matrices.
    """
    root = Path(project_root).resolve()
    live = live_version or ".".join(str(part) for part in sys.version_info[:3])
    pin = _read_python_version_file(root)
    root_req = _read_requires_python(root / "pyproject.toml")
    dagger_req = _read_requires_python(root / ".dagger" / "pyproject.toml")
    target_minor = ".".join(target_version.split(".")[:2])

    blockers: list[str] = []
    if pin is None or pin not in (target_version, target_minor):
        blockers.append(
            f".python-version declares {pin!r} rather than target {target_version!r}"
        )
    if _requires_python_excludes(root_req, target_version):
        blockers.append(
            f"pyproject.toml requires-python={root_req!r} excludes {target_version!r}"
        )
    if dagger_req is not None and _requires_python_excludes(dagger_req, target_version):
        blockers.append(
            f".dagger/pyproject.toml requires-python={dagger_req!r} excludes {target_version!r}"
        )
    if not live.startswith(target_minor + ".") and live != target_version:
        blockers.append(
            f"live interpreter is {live!r} rather than target {target_version!r}"
        )

    status = "unclosed_separate_obligation" if blockers else "aligned"
    return PythonRuntimeTrack(
        live_python=live,
        python_version_pin=pin,
        root_requires_python=root_req,
        dagger_requires_python=dagger_req,
        target_version=target_version,
        migration_status=status,
        blockers=tuple(blockers),
    )
