"""Run the installed CLI or start it from a source checkout."""

import argparse
import os
import subprocess
import sys
from pathlib import Path


def _checkout_shell() -> str:
    if os.name != "nt":
        return "sh"
    # Git for Windows includes sh even when the Windows PATH only exposes git.
    git_env = os.environ.copy()
    git_env.pop("GIT_EXEC_PATH", None)
    exec_path = Path(
        os.fsdecode(
            subprocess.check_output(("git", "--exec-path"), env=git_env)
        ).strip()
    )
    shell = exec_path.parent.parent.parent / "bin/sh.exe"
    if not shell.is_file():
        raise FileNotFoundError(f"Git for Windows sh was not found at {shell}")
    return str(shell)


def _checkout_main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -I -S src/engineering_ci/cli",
        description="Run a local ECI command, pytest, or Ruff with the prepared environment.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--environment", help="Path to an explicitly prepared environment"
    )
    parser.add_argument("operation", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    arguments = options.operation
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if not arguments:
        parser.print_help()
        return 0

    script = Path(__file__).resolve().parents[3] / "scripts/engineering-ci.sh"
    if arguments[0] not in {"cli", "pytest", "ruff"}:
        arguments = ["cli", *arguments]
    if options.environment is not None:
        arguments = ["--environment", options.environment, *arguments]
    try:
        command = [_checkout_shell(), script.as_posix(), *arguments]
        if os.name == "nt":
            return subprocess.run(command, check=False).returncode
        os.execvp(command[0], command)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"engineering-ci entry: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __package__:
    from . import main

    raise SystemExit(main())
raise SystemExit(_checkout_main())
