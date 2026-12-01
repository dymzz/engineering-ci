"""Shared pytest tool identity for host entry consumers and selection.

Direct ``pytest`` entry and ``selection.run_tests`` must use the selected
environment's installed pytest, not ``python -m pytest`` under a candidate
``PYTHONPATH`` that can shadow the distribution with ``src/pytest.py``.

Bin directories come from the interpreter's ``sys.prefix`` (not
``Path.resolve()`` on a POSIX venv symlink). Pytest is imported with
``PYTHONPATH`` cleared; candidate source and legitimate consumer paths are
restored afterward so child Python processes can import the candidate while
the loaded tool identity remains the installed distribution.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


class PytestToolError(RuntimeError):
    """Installed pytest tool is missing, mismatched, or unusable."""


def locked_package_version(lock_file: str | Path, package: str) -> str | None:
    """Read a package version from a uv.lock without requiring toml parsing."""
    path = Path(lock_file)
    if not path.is_file():
        return None
    name = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line == "[[package]]":
            name = ""
            continue
        if line.startswith("name = "):
            name = line.split("=", 1)[1].strip().strip('"')
            continue
        if line.startswith("version = ") and name == package:
            return line.split("=", 1)[1].strip().strip('"')
    return None


def eci_locked_pytest_version(root: str | Path | None) -> str | None:
    """Return the ECI uv.lock pytest version when ``root`` is an ECI checkout."""
    if root is None:
        return None
    path = Path(root)
    if not (path / "src" / "engineering_ci").is_dir():
        return None
    return locked_package_version(path / "uv.lock", "pytest")


def eci_locked_reportlog_version(root: str | Path | None) -> str | None:
    """Return the ECI uv.lock pytest-reportlog version for an ECI checkout."""
    if root is None:
        return None
    path = Path(root)
    if not (path / "src" / "engineering_ci").is_dir():
        return None
    return locked_package_version(path / "uv.lock", "pytest-reportlog")


def interpreter_prefix(python: str | Path | None = None) -> Path:
    """Return ``sys.prefix`` for the selected interpreter without resolving it away."""
    executable = Path(python or sys.executable)
    if not executable.is_file() and not executable.exists():
        if python in (None, sys.executable):
            return Path(sys.prefix)
        raise PytestToolError(f"python interpreter is not available: {executable}")
    # Do not Path.resolve() the executable: on POSIX venvs that follows the
    # base-interpreter symlink and loses the selected environment identity.
    probe = subprocess.run(
        [os.fspath(executable), "-P", "-c", "import sys; print(sys.prefix)"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env_without_pythonpath(),
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise PytestToolError(
            f"cannot read sys.prefix from {executable}"
            + (f": {detail}" if detail else "")
        )
    prefix = probe.stdout.strip()
    if not prefix:
        raise PytestToolError(f"empty sys.prefix from {executable}")
    return Path(prefix)


def interpreter_bin_dir(python: str | Path | None = None) -> Path:
    """Return the selected environment's Scripts/bin directory."""
    prefix = interpreter_prefix(python)
    scripts = prefix / "Scripts"
    if scripts.is_dir():
        return scripts
    return prefix / "bin"


def resolve_console_script(
    name: str = "pytest",
    *,
    python: str | Path | None = None,
) -> Path:
    """Resolve an installed console script in the selected environment."""
    bindir = interpreter_bin_dir(python)
    for candidate in (bindir / f"{name}.exe", bindir / name):
        if candidate.is_file():
            if os.name != "nt" and not os.access(candidate, os.X_OK):
                raise PytestToolError(
                    f"{name} is not executable in {bindir}: {candidate}"
                )
            return candidate
    raise PytestToolError(
        f"{name} is not available in {bindir}; the selected environment is not ready"
    )


def require_pytest_tool(
    python: str | Path | None = None,
    *,
    expected_version: str | None = None,
) -> tuple[Path, Path, str]:
    """Require installed pytest identity: console script, env prefix, version.

    Returns ``(console_script, python_executable, version)``.
    When ``expected_version`` is set (ECI lock), the installed tool must match.
    Generic consumers omit ``expected_version`` and keep their own contracts.
    """
    executable = Path(sys.executable if python is None else python)
    try:
        tool = resolve_console_script("pytest", python=executable)
    except OSError as exc:
        raise PytestToolError(f"pytest console script is not usable: {exc}") from exc
    prefix = interpreter_prefix(executable)
    probe = subprocess.run(
        [
            os.fspath(executable),
            "-P",
            "-c",
            (
                "import importlib.metadata as metadata, pathlib, sys\n"
                "dist = next(\n"
                "    (item for item in metadata.distributions()\n"
                "     if item.metadata.get('Name') == 'pytest'),\n"
                "    None,\n"
                ")\n"
                "if dist is None:\n"
                "    raise SystemExit('pytest distribution metadata missing')\n"
                "root = pathlib.Path(sys.argv[1]).resolve()\n"
                "location = pathlib.Path(dist.locate_file('')).resolve()\n"
                "if location != root and not location.is_relative_to(root):\n"
                "    raise SystemExit(f'pytest installed outside {root}: {location}')\n"
                "print(dist.version)\n"
            ),
            os.fspath(prefix),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env_without_pythonpath(),
    )
    # The probe above intentionally avoids importing pytest under PYTHONPATH.
    # Re-run a dedicated import identity check with PYTHONPATH cleared.
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise PytestToolError(
            "pytest is not installed from the selected environment"
            + (f": {detail}" if detail else "")
        )
    version = (probe.stdout or "").splitlines()[0].strip() if probe.stdout else ""
    if not version:
        raise PytestToolError("pytest version probe returned no output")
    identity = subprocess.run(
        [
            os.fspath(executable),
            "-P",
            "-c",
            (
                "import pathlib, sys\n"
                "import pytest\n"
                "print(pytest.__version__)\n"
                "print(pathlib.Path(pytest.__file__).resolve())\n"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env_without_pythonpath(),
    )
    if identity.returncode != 0:
        detail = (identity.stderr or identity.stdout or "").strip()
        raise PytestToolError(
            "cannot import installed pytest from the selected environment"
            + (f": {detail}" if detail else "")
        )
    identity_lines = [
        line.strip() for line in (identity.stdout or "").splitlines() if line.strip()
    ]
    if len(identity_lines) < 2 or not identity_lines[1]:
        raise PytestToolError("pytest identity probe returned incomplete output")
    imported_version = identity_lines[0]
    if imported_version != version:
        raise PytestToolError(
            f"pytest import version mismatch: import has {imported_version}, "
            f"distribution has {version}"
        )
    try:
        version_probe = subprocess.run(
            [os.fspath(tool), "--version"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_env_without_pythonpath(),
        )
    except OSError as exc:
        raise PytestToolError(f"pytest is not launchable: {tool}: {exc}") from exc
    if version_probe.returncode != 0:
        raise PytestToolError(f"pytest version check failed for {tool}")
    reported = (version_probe.stdout or version_probe.stderr or "").strip().split()
    actual = reported[-1] if reported else ""
    if actual != version:
        raise PytestToolError(
            f"pytest version mismatch: {tool} reports {actual}, distribution has {version}"
        )
    if expected_version is not None and version != expected_version:
        raise PytestToolError(
            f"pytest version mismatch: environment has {version}, "
            f"uv.lock requires {expected_version}"
        )
    return tool, executable, version


def require_pytest_console_script(python: str | Path | None = None) -> Path:
    """Require the installed pytest console script before launching tests."""
    tool, _executable, _version = require_pytest_tool(python)
    return tool


def session_pythonpath(
    environment: dict[str, str],
    *,
    candidate_source: str | Path,
) -> str:
    """Build PYTHONPATH for the pytest session after the tool is imported.

    Candidate source is first so child interpreters can import the checkout.
    Existing legitimate entries are preserved except an exact candidate
    duplicate. Relative entries stay relative and are interpreted against the
    pytest cwd by the child process.
    """
    source = os.fspath(Path(candidate_source))
    parts = [source]
    existing = environment.get("PYTHONPATH", "")
    candidate_key = _path_key(source)
    for part in existing.split(os.pathsep):
        if not part:
            continue
        if _path_key(part) == candidate_key:
            continue
        parts.append(part)
    return os.pathsep.join(parts)


def sanitize_pythonpath_for_pytest(
    environment: dict[str, str],
    *,
    candidate_source: str | Path,
) -> dict[str, str]:
    """Return a copy with session PYTHONPATH for post-import child processes."""
    updated = dict(environment)
    updated["PYTHONPATH"] = session_pythonpath(
        environment, candidate_source=candidate_source
    )
    return updated


def pytest_command(
    *,
    python: str | Path | None,
    candidate_source: str | Path,
    arguments: list[str],
    expected_version: str | None = None,
    session_env: dict[str, str] | None = None,
) -> tuple[list[str], Path, str]:
    """Build argv that imports installed pytest before binding candidate source.

    Native pytest configuration (including multi-root ``pythonpath``) is left
    intact. ``PYTHONPATH`` is cleared for the identity import, then restored to
    candidate source plus legitimate consumer entries for child processes.
    """
    try:
        tool, executable, version = require_pytest_tool(
            python, expected_version=expected_version
        )
    except OSError as exc:
        raise PytestToolError(f"pytest is not launchable: {exc}") from exc
    source = os.fspath(Path(candidate_source))
    env = dict(session_env or {})
    restored = session_pythonpath(env, candidate_source=source)
    # Separate argv elements keep spaces in the source path intact.
    # Callers must launch without PYTHONPATH in the subprocess env: Python
    # applies inherited PYTHONPATH to sys.path before -c runs, so popping the
    # environ key alone cannot protect the identity import.
    launcher = (
        "import os\n"
        "import sys\n"
        "source = sys.argv[1]\n"
        "restored = sys.argv[2]\n"
        "args = sys.argv[3:]\n"
        "os.environ.pop('PYTHONPATH', None)\n"
        "import pytest\n"
        "os.environ['PYTHONPATH'] = restored\n"
        "sys.path.insert(0, source)\n"
        "for entry in restored.split(os.pathsep):\n"
        "    if entry and entry not in sys.path:\n"
        "        sys.path.append(entry)\n"
        "raise SystemExit(pytest.main(args))\n"
    )
    command = [
        os.fspath(executable),
        "-X",
        "utf8",
        "-P",
        "-c",
        launcher,
        source,
        restored,
        *arguments,
    ]
    return command, tool, version


def _env_without_pythonpath() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


def _path_key(value: str | Path) -> str:
    path = Path(value)
    try:
        return os.fspath(path.resolve())
    except OSError:
        return os.fspath(path)
