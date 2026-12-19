"""Shared Git process wrapper for selection-app fixtures.

Identity, line-ending and copy behavior stay with each fixture. This module
only holds the command wrapper and the fake runner those tests already shared.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from engineering_ci import hygiene


def git_stdout(repo, *args):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


class FakeRunner:
    def __init__(self, code=0, stdout="", stderr="", missing=()):
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.missing = set(missing)
        self.calls = []

    def __call__(self, argv, root, data=None):
        self.calls.append((tuple(argv), data))
        if argv[0] == "git":
            return hygiene._run(argv, root, data)
        name = Path(argv[0]).stem
        if name in self.missing:
            return subprocess.CompletedProcess(argv, 127, "", f"missing {name}")
        return subprocess.CompletedProcess(argv, self.code, self.stdout, self.stderr)


def init_selection_app(
    tmp_path,
    fixture,
    *,
    email,
    name,
    copy_file=False,
    autocrlf=False,
):
    """Copy the selection-app fixture and make one baseline commit.

    ``copy_file`` drops executable bits. ``autocrlf`` is only for the Expected
    fixture, whose line endings are part of that contract.
    """
    target = tmp_path / "repo"
    if copy_file:
        shutil.copytree(fixture, target, copy_function=shutil.copyfile)
    else:
        shutil.copytree(fixture, target)
    git_stdout(target, "init", "-q", "-b", "main")
    git_stdout(target, "config", "user.email", email)
    git_stdout(target, "config", "user.name", name)
    if autocrlf:
        git_stdout(target, "config", "core.autocrlf", "false")
    git_stdout(target, "add", "-A")
    git_stdout(target, "commit", "-q", "-m", "base")
    return target, git_stdout(target, "rev-parse", "HEAD").strip()
