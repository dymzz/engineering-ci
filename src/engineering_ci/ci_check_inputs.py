"""Authoritative input contract for this repository's native CI checks.

The Dagger module builds its container source excludes from this module and
``engineering_ci.ci_applicability`` decides which check a candidate change set
must run from the same declarations. This is this repository's own check-input
contract: it is not a generic consumer interface, not a test selector (#66/#165
remain the owners of test selection) and not evidence admission (#63).

Ruff 0.16.10 was measured for the actual discovery contract (2026-11-27):
``ruff check .`` resolves ``.py``/``.pyi``/``.ipynb`` plus ``pyproject.toml``/
``ruff.toml``/``.ruff.toml`` and honours ``.gitignore``; it does not lint
Markdown. ``ruff format --check .`` additionally formats Markdown code blocks.
"""

from __future__ import annotations

from dataclasses import dataclass

CONTRACT_VERSION = 1
KIND = "engineering-ci-ci-check-inputs"

SOURCE_NOISE = [
    ".git",
    ".venv",
    "**/.venv",
    "__pycache__",
    "**/__pycache__",
    ".ruff_cache",
    "**/.ruff_cache",
]

WORKSPACE_SCRATCH = [
    ".pytest_cache",
    "**/.pytest_cache",
    ".mypy_cache",
    "**/.mypy_cache",
    ".pyright",
    "**/.pyright",
    ".tach",
    "**/.tach",
    ".lycheecache",
    "**/.lycheecache",
    ".DS_Store",
    "Thumbs.db",
    ".test-tools",
    "**/.test-tools",
    ".test-deps",
    "**/.test-deps",
    ".tmp",
    "**/.tmp",
    ".log",
    "**/.log",
    ".work",
    "**/.work",
    ".tools",
    "**/.tools",
    ".weaver-74-probe",
    "**/.weaver-74-probe",
    ".artifacts",
    "**/.artifacts",
    "dist",
    "build",
    "*.egg-info",
    "**/*.egg-info",
    "htmlcov",
    ".coverage*",
    "core-junit.xml",
    "core-coverage.xml",
    "core-coverage.json",
    ".codex",
    ".claude",
    ".agents",
    ".idea",
    ".vscode",
]

HOST_SECRET_EXCLUDES = [
    ".env",
    ".env.*",
    ".secrets",
    ".aws",
    ".ssh",
]

HOST_LOCAL_EXCLUDES = [
    ".docker",
    "**/*.local.toml",
]

WEAVER_DEFAULT_EXCLUDES = [
    *SOURCE_NOISE,
    ".env",
    ".secrets",
    ".aws",
    ".ssh",
]

SOURCE_EXCLUDES = [
    *SOURCE_NOISE,
    *HOST_SECRET_EXCLUDES,
    *HOST_LOCAL_EXCLUDES,
    *WORKSPACE_SCRATCH,
    "get_vesryn-log_docs.ps1",
    "guides",
    "design",
    "docs/**/*.md",
    "AGENTS.md",
    ".dagger/AGENTS.md",
    ".agent",
    "scripts/*.md",
]

# Offline link checks must still read the documents the repository checks
# exclude from Python source containers. Every other source exclude stays.
_LOCAL_LINK_RESTORED = frozenset(
    {
        "guides",
        "design",
        "docs/**/*.md",
        "AGENTS.md",
        ".dagger/AGENTS.md",
        ".agent",
        "scripts/*.md",
    }
)
LINK_SOURCE_EXCLUDES = [
    item for item in SOURCE_EXCLUDES if item not in _LOCAL_LINK_RESTORED
]
# These are the inputs offline Lychee actually reads. A Markdown file outside
# them does not select the check, and captured verification transcripts are
# not documents.
LOCAL_LINK_ROOT_FILES = ("README.md", "AGENTS.md", ".dagger/AGENTS.md")
# Default configuration and ignore files Lychee 0.24.2 reads automatically from
# the working directory. Kept separate from LOCAL_LINK_ROOT_FILES so Lychee is
# not asked to scan these files as documents.
LOCAL_LINK_CONFIG_FILES = ("lychee.toml", ".lycheeignore")
LOCAL_LINK_DIRECTORIES = ("docs", "guides", "design", "scripts", ".agent")
LOCAL_LINK_ROOTS = tuple(f"{name}/" for name in LOCAL_LINK_DIRECTORIES)
LOCAL_LINK_SUFFIXES = (
    ".md",
    ".markdown",
    ".html",
    ".htm",
    ".css",
    ".txt",
    ".xml",
)

# Paths that may not be read from the Dagger repository source. The predicate
# stays a deliberate subset of SOURCE_EXCLUDES: every entry is asserted against
# that list by the contract tests, while an excluded-but-unlisted path (for
# example ``.env``) merely runs the checks instead of being skipped.
DOCUMENTATION_FILES = (
    "AGENTS.md",
    ".dagger/AGENTS.md",
    "scripts/README.md",
    "scripts/rules.md",
)
DOCUMENTATION_PREFIXES = (
    ".agent/",
    "design/",
    "guides/",
)
DOCUMENTATION_MARKDOWN_PREFIXES = ("docs/",)

# Toolchain, dependency and workflow inputs invalidate the tool, environment or
# orchestration of every check, so they escalate to all of them.
TOOLCHAIN_FILES = (
    ".gitattributes",
    ".gitignore",
    ".dagger/pyproject.toml",
    ".dagger/uv.lock",
    ".dagger/uv.toml",
    "dagger-module.toml",
    "dagger.lock",
    "dagger.toml",
    "pyproject.toml",
    "uv.lock",
    "uv.toml",
)
TOOLCHAIN_PREFIXES = (
    ".github/workflows/",
    ".dagger/sdk/",
    ".dagger/src/engineering_ci_module/",
)

# Changing this contract, the CI decision or its verification consumer also
# changes how every candidate is classified. The workflow hardcodes the same
# paths so a candidate's own classification rules cannot drop them.
SELF_VERIFICATION_FILES = (
    ".github/workflows/ci.yml",
    "pyproject.toml",
    "src/engineering_ci/_io.py",
    "src/engineering_ci/_paths.py",
    "src/engineering_ci/check_contract.py",
    "src/engineering_ci/ci_applicability.py",
    "src/engineering_ci/ci_check_inputs.py",
    "src/engineering_ci/cli/__init__.py",
    "src/engineering_ci/cli/dispatch.py",
    "src/engineering_ci/expected_checks.py",
    "src/engineering_ci/git_source.py",
    "src/engineering_ci/identity/schemas/ci_plan_bundle_manifest.v1.schema.json",
    "src/engineering_ci/identity/wire_types/ci_plan_bundle_manifest_v1_schema.py",
    "src/engineering_ci/native_checks.py",
    "src/engineering_ci/plan_contract.py",
    "src/engineering_ci/selection.py",
    "src/engineering_ci/source_inventory.py",
    "tach.toml",
    "tests/test_ci_applicability.py",
    "tests/test_stage02_plan_target_host.py",
)
SELF_VERIFICATION_PREFIXES = (
    "src/engineering_ci/planning/",
    "src/engineering_ci/dependency/",
    "src/engineering_ci/configuration/",
    "src/engineering_ci/identity/",
    ".dagger/src/engineering_ci_module/",
)


@dataclass(frozen=True)
class CheckInputs:
    """One existing native check and the repository inputs it actually reads."""

    name: str
    job: str
    dagger_check: str
    suffixes: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    source_scope: bool = False
    documentation_scope: bool = False

    @property
    def github_output(self):
        return self.name.replace("-", "_")


CI_CHECKS = (
    CheckInputs(
        name="lint",
        job="python-ci",
        dagger_check="lint",
        suffixes=(".py", ".pyi", ".ipynb"),
        names=("pyproject.toml", "ruff.toml", ".ruff.toml", ".gitignore"),
    ),
    CheckInputs(
        name="format-check",
        job="python-ci",
        dagger_check="format-check",
        # Ruff 0.16.10 formats Markdown code blocks but does not lint them.
        suffixes=(".py", ".pyi", ".ipynb", ".md"),
        names=("pyproject.toml", "ruff.toml", ".ruff.toml", ".gitignore"),
    ),
    CheckInputs(
        name="pyright-contracts",
        job="python-ci",
        dagger_check="pyright-contracts",
        source_scope=True,
    ),
    CheckInputs(
        name="vulture",
        job="python-ci",
        dagger_check="vulture",
        suffixes=(".py", ".pyi"),
        files=("config/vulture_whitelist.py",),
    ),
    CheckInputs(
        name="deptry",
        job="python-ci",
        dagger_check="deptry",
        suffixes=(".py", ".pyi"),
        files=(
            "pyproject.toml",
            "uv.lock",
            ".dagger/pyproject.toml",
            ".dagger/uv.lock",
            ".dagger/src/engineering_ci_module/weaver-requirements.txt",
        ),
    ),
    CheckInputs(
        name="tach",
        job="python-ci",
        dagger_check="tach",
        suffixes=(".py", ".pyi"),
        names=(".gitignore", "tach.domain.toml"),
        files=("tach.toml",),
    ),
    CheckInputs(
        name="local-links",
        job="python-ci",
        dagger_check="local-links",
        documentation_scope=True,
    ),
    CheckInputs(
        name="tests",
        job="sync-tool-tests",
        dagger_check="tests",
        source_scope=True,
    ),
    CheckInputs(
        name="version",
        job="version-metadata",
        dagger_check="version",
        files=(
            ".dagger/pyproject.toml",
            ".dagger/uv.lock",
            "pyproject.toml",
            "src/engineering_ci/__init__.py",
            "src/engineering_ci/_paths.py",
            "uv.lock",
        ),
        prefixes=("src/engineering_ci/release/",),
    ),
    CheckInputs(
        name="lock",
        job="version-metadata",
        dagger_check="lock",
        names=("pyproject.toml",),
        files=(
            "uv.lock",
            ".dagger/uv.lock",
            "uv.toml",
            ".dagger/uv.toml",
            "pyproject.toml",
            ".dagger/pyproject.toml",
        ),
    ),
)


def _is_under(path, prefixes):
    return any(path.startswith(prefix) for prefix in prefixes)


def is_source_excluded_path(path):
    """Whether the Dagger checks cannot read the path inside their container."""
    return (
        path in DOCUMENTATION_FILES
        or _is_under(path, DOCUMENTATION_PREFIXES)
        or (path.endswith(".md") and _is_under(path, DOCUMENTATION_MARKDOWN_PREFIXES))
    )


def local_link_scan_targets(existing):
    """Lychee inputs named by a directory listing or an existence check.

    ``entries`` returns directory names with a trailing slash. Stripping that
    slash is what keeps ``docs/`` in the scan. A name that is absent is not
    invented, so removing one document root does not fail before Lychee runs.
    """
    present = {str(item).rstrip("/") for item in existing}
    return tuple(
        path
        for path in (*LOCAL_LINK_ROOT_FILES, *LOCAL_LINK_DIRECTORIES)
        if path in present
    )


def is_local_link_input(path):
    """Whether the offline Lychee check reads this path.

    The suffixes are Lychee's default inputs under the directories that check
    passes. ``docs/verification/**/*.txt`` stays out: those files are captured
    command transcripts. Deletion of some other path is handled by
    applicability from ``deleted_paths``, not by treating every file as a
    document.
    """
    if path.startswith("docs/verification/") and path.endswith(".txt"):
        return False
    if (
        path in LOCAL_LINK_ROOT_FILES
        or path in LOCAL_LINK_CONFIG_FILES
        or path == ".ignore"
    ):
        return True
    return path.startswith(LOCAL_LINK_ROOTS) and (
        path.endswith(LOCAL_LINK_SUFFIXES) or path.endswith("/.ignore")
    )


def is_toolchain_path(path):
    return path in TOOLCHAIN_FILES or _is_under(path, TOOLCHAIN_PREFIXES)


def is_self_verification_path(path):
    return path in SELF_VERIFICATION_FILES or _is_under(
        path, SELF_VERIFICATION_PREFIXES
    )


def matches_check(path, check):
    """Whether the path is an input the check's native tool actually reads."""
    if check.source_scope:
        return True
    name = path.rsplit("/", 1)[-1]
    return (
        path.endswith(check.suffixes)
        or name in check.names
        or path in check.files
        or (check.prefixes and path.startswith(check.prefixes))
    )
