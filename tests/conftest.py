"""Make the local src package and repo-local pytest plugin importable.

Also loads the repo-local #167 R3 invocation report plugin so bare
``pytest`` / ``python -m pytest`` automatically retain reportlog + JUnit
under ``.artifacts/pytest/<invocation-id>/``. The plugin directory is added to
``sys.path`` explicitly so this also works under ``--import-mode=importlib``
without installing the test helper.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "src"))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

pytest_plugins = ("_eci_pytest_report", "_eci_pytest_scope")


@pytest.fixture
def git_tree_export(tmp_path):
    def export(repo, tree, dest, *, autocrlf=None):
        dest.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "GIT_DIR": str(repo / ".git"),
            "GIT_INDEX_FILE": str(tmp_path / f"index_{dest.name}"),
            "GIT_WORK_TREE": str(dest),
        }
        subprocess.run(["git", "read-tree", tree], cwd=repo, env=env, check=True)
        config = [] if autocrlf is None else ["-c", f"core.autocrlf={autocrlf}"]
        subprocess.run(
            ["git", *config, "checkout-index", "-a", "-f"],
            cwd=dest,
            env=env,
            check=True,
        )
        return dest

    return export
