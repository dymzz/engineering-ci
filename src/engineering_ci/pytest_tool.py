"""Shared pytest console-script resolution for host entry and selection.

Direct ``pytest`` entry and ``selection.run_tests`` must launch the installed
tool identity, not ``python -m pytest`` under a candidate ``PYTHONPATH`` that
can shadow the distribution with ``src/pytest.py``. Candidate ``engineering_ci``
source is bound after the tool is imported (via pytest ``pythonpath``), not by
prepending ``src`` onto the process ``PYTHONPATH`` before launch.
"""

from __future__ import annotations

import sys
from pathlib import Path


class PytestToolError(RuntimeError):
    """Installed pytest console script is missing or unusable."""


def interpreter_bin_dir(python: str | Path | None = None) -> Path:
    """Return the environment Scripts/bin directory for an interpreter."""
    executable = Path(python or sys.executable).resolve()
    return executable.parent


def resolve_console_script(
    name: str = "pytest",
    *,
    python: str | Path | None = None,
) -> Path:
    """Resolve an installed console script next to the selected interpreter."""
    bindir = interpreter_bin_dir(python)
    for candidate in (bindir / f"{name}.exe", bindir / name):
        if candidate.is_file():
            return candidate
    raise PytestToolError(
        f"{name} is not available in {bindir}; the selected environment is not ready"
    )


def require_pytest_console_script(python: str | Path | None = None) -> Path:
    """Require the installed pytest console script before launching tests."""
    return resolve_console_script("pytest", python=python)
