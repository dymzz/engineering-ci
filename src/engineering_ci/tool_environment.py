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

if __package__:
    from . import git_source
else:
    git_source = None  # type: ignore[assignment]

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


def _python_version_major_minor(raw: str | None) -> str | None:
    if not raw:
        return None
    first_line = raw.splitlines()[0].strip()
    match = re.match(r"^(\d+\.\d+)", first_line)
    return match.group(1) if match else None


def _extract_version_token(raw_output: bytes | str) -> str:
    text = (
        raw_output.decode("utf-8", errors="replace")
        if isinstance(raw_output, bytes)
        else str(raw_output)
    )
    last_token = ""
    for line in text.splitlines():
        tokens = line.split()
        if tokens:
            last_token = tokens[-1]
    return last_token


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


def locked_package_version(
    lock_path: Path | str,
    package_name: str,
    *,
    display_name: str | None = None,
) -> str:
    """Read one exact PEP 503-normalized package version from ``uv.lock``."""
    path = Path(lock_path)
    label = display_name or package_name
    try:
        with path.open("rb") as lock:
            packages = tomllib.load(lock).get("package")
    except (FileNotFoundError, tomllib.TOMLDecodeError) as exc:
        raise ToolEnvironmentError(
            f"cannot read the {label} pin from {path}",
            code="tool_pin_unreadable",
        ) from exc
    if not isinstance(packages, list):
        raise ToolEnvironmentError(
            f"cannot read the {label} pin from {path}",
            code="tool_pin_unreadable",
        )
    target_lock_name = _normalize_distribution_name(package_name)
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
            f"cannot identify a single locked {label} version in {path}",
            code="tool_pin_ambiguous",
        )
    return versions.pop()


def required_tool_version(
    project_root: Path | str,
    distribution_name: str,
    *,
    lock_name: str | None = None,
    display_name: str | None = None,
    prefer_pyproject: bool = True,
) -> tuple[str, str]:
    """Read a single exact locked version pin from ``pyproject.toml`` or ``uv.lock``."""
    root = Path(project_root)
    label = display_name or distribution_name
    pyproject = root / "pyproject.toml"
    if prefer_pyproject and pyproject.is_file():
        with pyproject.open("rb") as manifest:
            dev = tomllib.load(manifest).get("dependency-groups", {}).get("dev", [])
        target_dist_name = _normalize_distribution_name(distribution_name)
        pattern = re.compile(r"^([A-Za-z0-9._-]+)\s*==\s*([\w.+!-]+)$")
        pins = {
            match[2]
            for requirement in dev
            if isinstance(requirement, str)
            and (match := pattern.fullmatch(requirement.strip()))
            and _normalize_distribution_name(match[1]) == target_dist_name
        }
        if len(pins) == 1:
            return pins.pop(), "pyproject.toml"

    version = locked_package_version(
        root / "uv.lock",
        lock_name or distribution_name,
        display_name=label,
    )
    return version, "uv.lock"


def _check_python_minor_version(
    actual_major_minor: str | None, expected_major_minor: str | None
) -> None:
    if (
        expected_major_minor is not None
        and actual_major_minor is not None
        and actual_major_minor != expected_major_minor
    ):
        raise ToolEnvironmentError(
            f"interpreter version mismatch: environment has {actual_major_minor}, project requires {expected_major_minor}",
            code="python_version_mismatch",
        )


def validate_interpreter(
    project_root: Path | str,
    env_dir: Path | str,
    *,
    prefix: str | os.PathLike[str] | None = None,
    version_info: tuple[int, int] | None = None,
) -> str | None:
    """Verify interpreter ``sys.prefix`` containment and ``.python-version`` pin."""
    raw_prefix = sys.prefix if prefix is None else os.fspath(prefix)
    actual_prefix = Path(raw_prefix).resolve()
    expected_prefix = Path(env_dir).resolve()
    if actual_prefix != expected_prefix:
        raise ToolEnvironmentError(
            f"selected interpreter uses sys.prefix {raw_prefix} ({actual_prefix}), not {env_dir} ({expected_prefix})",
            code="interpreter_prefix_mismatch",
        )
    python_version_pin = _read_python_version_file(Path(project_root).resolve())
    expected_major_minor = _python_version_major_minor(python_version_pin)
    if expected_major_minor is not None:
        ver = sys.version_info[:2] if version_info is None else version_info
        _check_python_minor_version(f"{ver[0]}.{ver[1]}", expected_major_minor)
    return python_version_pin


def require_installed_distribution(
    project_root: Path | str,
    env_dir: Path | str,
    distribution_name: str,
    *,
    lock_name: str | None = None,
    display_name: str | None = None,
    prefer_pyproject: bool = True,
    distributions_lookup: Callable[..., object] = metadata.distributions,
    sysconfig_get_path: Callable[..., str] = sysconfig.get_path,
) -> tuple[str, str]:
    """Verify one locked distribution exists inside ``env_dir`` at its exact pin."""
    env_root = Path(env_dir).resolve()
    label = display_name or distribution_name
    sites = _site_packages_for_prefix(env_root, sysconfig_get_path=sysconfig_get_path)
    expected, pin_file = required_tool_version(
        project_root,
        distribution_name,
        lock_name=lock_name,
        display_name=label,
        prefer_pyproject=prefer_pyproject,
    )
    dist = next(iter(distributions_lookup(name=distribution_name, path=sites)), None)
    if dist is None:
        raise ToolEnvironmentError(
            f"{label} distribution: {pin_file} requires {expected}, found missing in {env_root}",
            code="tool_distribution_mismatch",
        )
    locate = getattr(dist, "locate_file", None)
    if callable(locate):
        location = Path(locate("")).resolve()
        if not (location == env_root or location.is_relative_to(env_root)):
            raise ToolEnvironmentError(
                f"{label} is installed outside {env_root}: {location}",
                code="tool_distribution_outside_env",
            )
    if dist.version != expected:
        raise ToolEnvironmentError(
            f"{label} distribution: {pin_file} requires {expected}, found {dist.version} in {env_root}",
            code="tool_distribution_mismatch",
        )
    return expected, pin_file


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
    check_python_version: bool | None = None,
    python_version_info: tuple[int, int] | None = None,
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

    py_identity = launcher_identity(py_exe)
    python_version_pin = _read_python_version_file(resolved_root)
    expected_major_minor = _python_version_major_minor(python_version_pin)
    should_check_version = (
        require_venv if check_python_version is None else check_python_version
    )
    if should_check_version and expected_major_minor is not None:
        actual_major_minor: str | None = None
        if python_version_info is not None:
            actual_major_minor = f"{python_version_info[0]}.{python_version_info[1]}"
        elif py_identity == launcher_identity(sys.executable):
            actual_major_minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
        elif check_python_version is True:
            clean_env = project_invocation_env(env, mode="clean_tool").to_dict()
            try:
                raw_py_ver = check_output(
                    (
                        py_exe,
                        "-P",
                        "-c",
                        "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')",
                    ),
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    env=clean_env,
                )
            except subprocess.CalledProcessError as exc:
                raise ToolEnvironmentError(
                    f"cannot determine Python version for {py_exe}",
                    code="python_version_unreadable",
                ) from exc
            actual_major_minor = _python_version_major_minor(
                raw_py_ver.decode("utf-8", errors="replace")
                if isinstance(raw_py_ver, bytes)
                else str(raw_py_ver)
            )
        _check_python_minor_version(actual_major_minor, expected_major_minor)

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
        launcher_identity=py_identity,
        lock_path=lock_file if lock_file.is_file() else None,
        pyproject_path=pyproject if pyproject.is_file() else None,
        python_version_file=python_version_pin,
        requires_python=_read_requires_python(pyproject),
        dagger_requires_python=_read_requires_python(dagger_pyproject),
        is_venv=is_venv,
        uv_project_environment=selected_uv_env,
        source_composition_verified=composition_verified,
        cache_root=resolved_cache,
        cwd=resolved_cwd,
    )


def _run_tool_version_probe(
    executable: str,
    version_args: Sequence[str],
    *,
    env: Mapping[str, str],
    check_output: Callable[..., bytes] = subprocess.check_output,
) -> bytes:
    try:
        return check_output(
            (executable, *version_args),
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 193:
            sh_bin = shutil.which("sh", path=env.get("PATH"))
            if sh_bin:
                return check_output(
                    (sh_bin, executable, *version_args),
                    stdin=subprocess.DEVNULL,
                    env=env,
                )
        raise


def _verify_tool_executable_version(
    executable: str,
    expected: str,
    *,
    version_args: Sequence[str],
    env: Mapping[str, str],
    label: str,
    pin_file: str,
    check_output: Callable[..., bytes] = subprocess.check_output,
    message_template: str = (
        "{label} executable: {pin_file} requires {expected}, "
        "{executable} reports {actual}"
    ),
) -> str:
    raw_version = _run_tool_version_probe(
        executable,
        version_args,
        env=env,
        check_output=check_output,
    )
    actual = _extract_version_token(raw_version)
    if actual != expected:
        raise ToolEnvironmentError(
            message_template.format(
                label=label,
                pin_file=pin_file,
                expected=expected,
                executable=executable,
                actual=actual,
            ),
            code="tool_executable_version_mismatch",
        )
    return actual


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
    prefer_pyproject: bool = True,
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

    expected, pin_file = require_installed_distribution(
        bound_env.project_root,
        bound_env.environment_root,
        dist_name,
        lock_name=lock_name,
        display_name=label,
        prefer_pyproject=prefer_pyproject,
        distributions_lookup=distributions_lookup,
        sysconfig_get_path=sysconfig_get_path,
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

    actual = _verify_tool_executable_version(
        executable,
        expected,
        version_args=version_args,
        env=clean_env,
        label=label,
        pin_file=pin_file,
        check_output=check_output,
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


def _tool_env_entry(arguments: Sequence[str]) -> int:
    """Standalone CLI entry shared by ``scripts/eci-env.sh`` without duplicating verdicts."""
    if not arguments:
        print("missing tool_environment operation", file=sys.stderr)
        return 2
    operation, *args = arguments
    try:
        if operation == "lock-version":
            lock_path, package_name = args
            print(locked_package_version(lock_path, package_name))
            return 0
        if operation == "validate-interpreter":
            project_root, env_dir = args
            validate_interpreter(project_root, env_dir)
            return 0
        if operation == "require-distribution":
            project_root, env_dir, dist_name, lock_name = args
            expected, _ = require_installed_distribution(
                project_root,
                env_dir,
                dist_name,
                lock_name=lock_name,
                prefer_pyproject=False,
            )
            print(expected)
            return 0
        if operation == "require-tool":
            project_root, env_dir, dist_name, lock_name, bin_name, *version_args = args
            resolved_root = Path(project_root).resolve()
            resolved_env = Path(env_dir).resolve()
            executable = resolve_tool_binary(
                bin_name,
                python_executable=sys.executable,
                allow_external=False,
            )
            expected, pin_file = require_installed_distribution(
                resolved_root,
                resolved_env,
                dist_name,
                lock_name=lock_name,
                display_name=dist_name,
                prefer_pyproject=False,
            )
            clean_env = project_invocation_env(os.environ, mode="clean_tool").to_dict()
            _verify_tool_executable_version(
                executable,
                expected,
                version_args=tuple(version_args) or ("version",),
                env=clean_env,
                label=bin_name,
                pin_file=pin_file,
                message_template=(
                    "{label} version mismatch: {executable} reports {actual}, "
                    "{pin_file} requires {expected}"
                ),
            )
            print(executable)
            return 0
    except (
        FileNotFoundError,
        ToolEnvironmentError,
        subprocess.CalledProcessError,
        OSError,
        ValueError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"unsupported tool_environment operation: {operation}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_tool_env_entry(sys.argv[1:]))
