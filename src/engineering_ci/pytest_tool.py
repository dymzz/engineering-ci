"""Shared pytest tool identity for host entry consumers and selection.

Direct ``pytest`` entry and ``selection.run_tests`` must use the selected
environment's installed pytest, not ``python -m pytest`` under a candidate
``PYTHONPATH`` that can shadow the distribution with ``src/pytest.py``.

Bin directories are taken from the interpreter's ``sys.prefix`` (not
``Path.resolve()`` on a POSIX venv symlink, which collapses to the base
interpreter). Candidate source is bound only after the real pytest module is
imported.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


class PytestToolError(RuntimeError):
    """Installed pytest tool is missing, mismatched, or unusable."""


def interpreter_prefix(python: str | Path | None = None) -> Path:
    """Return ``sys.prefix`` for the selected interpreter without resolving it away."""
    executable = Path(python or sys.executable)
    if not executable.is_file() and not executable.exists():
        # Allow bare names only when they match the current process.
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
            return candidate
    raise PytestToolError(
        f"{name} is not available in {bindir}; the selected environment is not ready"
    )


def require_pytest_tool(python: str | Path | None = None) -> tuple[Path, Path, str]:
    """Require installed pytest identity: console script, env prefix, version.

    Returns ``(console_script, python_executable, version)``.
    """
    executable = Path(sys.executable if python is None else python)
    tool = resolve_console_script("pytest", python=executable)
    prefix = interpreter_prefix(executable)
    probe = subprocess.run(
        [
            os.fspath(executable),
            "-P",
            "-c",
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
            "print(dist.version)\n",
            os.fspath(prefix),
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={
            key: value
            for key, value in os.environ.items()
            if key != "PYTHONPATH"
        },
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise PytestToolError(
            "pytest is not installed from the selected environment"
            + (f": {detail}" if detail else "")
        )
    version = probe.stdout.strip()
    if not version:
        raise PytestToolError("pytest version probe returned no output")
    version_probe = subprocess.run(
        [os.fspath(tool), "--version"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={
            key: value
            for key, value in os.environ.items()
            if key != "PYTHONPATH"
        },
    )
    if version_probe.returncode != 0:
        raise PytestToolError(f"pytest version check failed for {tool}")
    reported = (version_probe.stdout or version_probe.stderr or "").strip().split()
    actual = reported[-1] if reported else ""
    if actual != version:
        raise PytestToolError(
            f"pytest version mismatch: {tool} reports {actual}, distribution has {version}"
        )
    return tool, executable, version


def require_pytest_console_script(python: str | Path | None = None) -> Path:
    """Require the installed pytest console script before launching tests."""
    tool, _executable, _version = require_pytest_tool(python)
    return tool


def sanitize_pythonpath_for_pytest(
    environment: dict[str, str],
    *,
    candidate_source: str | Path,
) -> dict[str, str]:
    """Keep legitimate consumer PYTHONPATH entries; drop only candidate ``src``.

    Candidate source is rebound after pytest is imported so ``src/pytest.py``
    cannot shadow the installed tool. Other entries are preserved.
    """
    updated = dict(environment)
    existing = updated.get("PYTHONPATH")
    if not existing:
        return updated
    candidate = Path(candidate_source)
    try:
        candidate_key = candidate.resolve()
    except OSError:
        candidate_key = candidate
    kept: list[str] = []
    for part in existing.split(os.pathsep):
        if not part:
            continue
        path = Path(part)
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved == candidate_key:
            continue
        kept.append(part)
    if kept:
        updated["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        updated.pop("PYTHONPATH", None)
    return updated


def pytest_command(
    *,
    python: str | Path | None,
    candidate_source: str | Path,
    arguments: list[str],
) -> tuple[list[str], Path, str]:
    """Build argv that imports installed pytest before binding candidate source.

    Native pytest configuration (including multi-root ``pythonpath``) is left
    intact; candidate ``src`` is inserted onto ``sys.path`` only after import.
    """
    tool, executable, version = require_pytest_tool(python)
    source = os.fspath(Path(candidate_source))
    # Separate argv elements keep spaces in the source path intact.
    launcher = (
        "import sys\n"
        "source = sys.argv[1]\n"
        "args = sys.argv[2:]\n"
        "import pytest\n"
        "sys.path.insert(0, source)\n"
        "raise SystemExit(pytest.main(args))\n"
    )
    command = [
        os.fspath(executable),
        "-P",
        "-c",
        launcher,
        source,
        *arguments,
    ]
    return command, tool, version
