"""Keep engineering-ci package metadata aligned with a release tag.

Usage:
  python -m engineering_ci.release.version set v0.4.11
  python -m engineering_ci.release.version check
  python -m engineering_ci.release.version show
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .._io import ReadContract, observe_bytes
from .._paths import ROOT

PROJECTS: tuple[Path, Path] = (ROOT, ROOT / ".dagger")
PROJECT_NAMES: dict[Path, str] = {
    ROOT: "engineering-ci",
    ROOT / ".dagger": "engineering-ci-module",
}
VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
MAX_VERSION_METADATA_BYTES = 1024 * 1024
VERSION_METADATA_PATHS: tuple[str, str, str, str] = (
    "pyproject.toml",
    "uv.lock",
    ".dagger/pyproject.toml",
    ".dagger/uv.lock",
)


@dataclass(frozen=True, slots=True)
class VersionMetadataSnapshot:
    """Validated four-file version metadata across root and Dagger module."""

    layout: Literal["current_split_module", "historical_same_name_module"]
    root_project_name: str
    module_project_name: str
    entries: dict[str, str]
    consistent: bool
    version: str | None


def normalize(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            "Expected vMAJOR.MINOR.PATCH string"
        )
    match = VERSION_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Expected vMAJOR.MINOR.PATCH, got {raw!r}")
    return match.group(1)


def _parse_toml_document(raw: str | bytes | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, bytes):
        if len(raw) > MAX_VERSION_METADATA_BYTES:
            raise ValueError("Version metadata exceeds limit")
        text = raw.decode("utf-8")
    elif isinstance(raw, str):
        encoded = raw.encode("utf-8")
        if len(encoded) > MAX_VERSION_METADATA_BYTES:
            raise ValueError("Version metadata exceeds limit")
        text = raw
    else:
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            "Version metadata document must be text, bytes, or mapping"
        )
    parsed = tomllib.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            "Version metadata root must be a table"
        )
    return parsed


def _read_local_toml(path: Path) -> dict[str, Any]:
    observed = observe_bytes(path, ReadContract(max_bytes=MAX_VERSION_METADATA_BYTES))
    if observed.status == "oversized":
        raise ValueError(f"Version metadata exceeds limit: {path}")
    return _parse_toml_document(observed.require_bytes())


def _project_table(document: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    project = document.get("project")
    if not isinstance(project, Mapping):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            f"Missing [project] table in {label}"
        )
    return project


def _lock_packages(document: Mapping[str, Any], label: str) -> list[Mapping[str, Any]]:
    packages = document.get("package")
    if not isinstance(packages, list) or any(
        not isinstance(item, Mapping) for item in packages
    ):
        raise ValueError(f"Missing [[package]] list in {label}")
    return packages


def module_shared_version(project: Mapping[str, Any], lock: Mapping[str, Any]) -> str:
    """Require the Dagger module to install the shared package from this checkout."""
    module = _project_table(project, ".dagger/pyproject.toml")
    if module.get("name") != "engineering-ci-module":
        raise ValueError("Unexpected Dagger module project identity")
    dependencies = module.get("dependencies", [])
    if not isinstance(dependencies, list) or dependencies.count("engineering-ci") != 1:
        raise ValueError("Dagger module must depend on engineering-ci")
    tool = project.get("tool", {})
    uv_cfg = tool.get("uv", {}) if isinstance(tool, Mapping) else {}
    sources = uv_cfg.get("sources", {}) if isinstance(uv_cfg, Mapping) else {}
    if not isinstance(sources, Mapping) or sources.get("engineering-ci") != {
        "path": ".."
    }:
        raise ValueError(
            "Dagger module must source engineering-ci from repository root"
        )
    lock_packages = _lock_packages(lock, ".dagger/uv.lock")
    packages = [item for item in lock_packages if item.get("name") == "engineering-ci"]
    if len(packages) != 1 or packages[0].get("source") != {"directory": "../"}:
        raise ValueError("Dagger lock must source engineering-ci from repository root")
    modules = [
        item for item in lock_packages if item.get("name") == "engineering-ci-module"
    ]
    if len(modules) != 1:
        raise ValueError("Expected exactly one Dagger module in lock")
    module_deps = modules[0].get("dependencies", [])
    if (
        not isinstance(module_deps, list)
        or sum(
            isinstance(item, Mapping) and item.get("name") == "engineering-ci"
            for item in module_deps
        )
        != 1
    ):
        raise ValueError("Dagger lock must declare the engineering-ci dependency")
    metadata_table = modules[0].get("metadata", {})
    requires_dist = (
        metadata_table.get("requires-dist", [])
        if isinstance(metadata_table, Mapping)
        else []
    )
    if (
        not isinstance(requires_dist, list)
        or sum(
            isinstance(item, Mapping)
            and item.get("name") == "engineering-ci"
            and item.get("directory") == "../"
            for item in requires_dist
        )
        != 1
    ):
        raise ValueError("Dagger lock dependency metadata must point to root")
    version = packages[0].get("version")
    if not isinstance(version, str):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            "Dagger lock engineering-ci version unavailable"
        )
    return normalize(version)


def read_version_metadata(
    documents: Mapping[str, str | bytes | Mapping[str, Any]] | None = None,
    *,
    root: Path | None = None,
    allow_historical_layout: bool = False,
) -> VersionMetadataSnapshot:
    """Parse and validate root + Dagger module metadata from local or remote files.

    Shared contract (``REL.metadata:read_version_metadata``) used by both local
    ``version.py`` checks and remote exact-SHA ``verification.py`` /
    ``evidence.py`` readers. Supports the current split ``engineering-ci-module``
    layout and, when ``allow_historical_layout=True``, historical releases where
    ``.dagger/pyproject.toml`` used ``name = "engineering-ci"``.
    """
    if documents is None:
        if root is None:
            root_dir, module_dir = PROJECTS
            expected_root_name = PROJECT_NAMES[root_dir]
            expected_module_name = PROJECT_NAMES[module_dir]
            root_label = root_dir.relative_to(ROOT).as_posix() or "."
            module_label = module_dir.relative_to(ROOT).as_posix() or "."
        else:
            base = Path(root)
            root_dir, module_dir = base, base / ".dagger"
            expected_root_name = "engineering-ci"
            expected_module_name = "engineering-ci-module"
            root_label = "."
            module_label = ".dagger"
        parsed_docs = {
            "pyproject.toml": _read_local_toml(root_dir / "pyproject.toml"),
            "uv.lock": _read_local_toml(root_dir / "uv.lock"),
            ".dagger/pyproject.toml": _read_local_toml(module_dir / "pyproject.toml"),
            ".dagger/uv.lock": _read_local_toml(module_dir / "uv.lock"),
        }
    else:
        if set(documents) != set(VERSION_METADATA_PATHS):
            raise ValueError(
                "Version metadata requires all four project and lock files"
            )
        expected_root_name = "engineering-ci"
        expected_module_name = "engineering-ci-module"
        root_label = "."
        module_label = ".dagger"
        parsed_docs = {
            path: _parse_toml_document(documents[path])
            for path in VERSION_METADATA_PATHS
        }

    root_project = _project_table(
        parsed_docs["pyproject.toml"], f"{root_label}/pyproject.toml"
    )
    root_name = root_project.get("name")
    if root_name != expected_root_name:
        raise ValueError(f"Unexpected project name in {root_label}/pyproject.toml")
    root_version = root_project.get("version")
    if not isinstance(root_version, str):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            f"Missing project version in {root_label}/pyproject.toml"
        )

    root_lock_matches = [
        pkg.get("version")
        for pkg in _lock_packages(parsed_docs["uv.lock"], f"{root_label}/uv.lock")
        if pkg.get("name") == expected_root_name
    ]
    if len(root_lock_matches) != 1 or not isinstance(root_lock_matches[0], str):
        raise ValueError(
            f"Expected one {expected_root_name} package in {root_label}/uv.lock"
        )

    module_project = _project_table(
        parsed_docs[".dagger/pyproject.toml"], f"{module_label}/pyproject.toml"
    )
    module_name = module_project.get("name")
    allowed_module_names = (
        {expected_module_name, expected_root_name}
        if allow_historical_layout
        else {expected_module_name}
    )
    if not isinstance(module_name, str) or module_name not in allowed_module_names:
        raise ValueError(f"Unexpected project name in {module_label}/pyproject.toml")
    module_version = module_project.get("version")
    if not isinstance(module_version, str):
        raise ValueError(  # noqa: TRY004 - version metadata validation raises ValueError
            f"Missing project version in {module_label}/pyproject.toml"
        )

    module_lock_matches = [
        pkg.get("version")
        for pkg in _lock_packages(
            parsed_docs[".dagger/uv.lock"], f"{module_label}/uv.lock"
        )
        if pkg.get("name") == module_name
    ]
    if len(module_lock_matches) != 1 or not isinstance(module_lock_matches[0], str):
        raise ValueError(
            f"Expected one {module_name} package in {module_label}/uv.lock"
        )

    entries: dict[str, str] = {
        f"{root_label}/pyproject.toml": normalize(root_version),
        f"{root_label}/uv.lock": normalize(root_lock_matches[0]),
        f"{module_label}/pyproject.toml": normalize(module_version),
        f"{module_label}/uv.lock": normalize(module_lock_matches[0]),
    }

    layout: Literal["current_split_module", "historical_same_name_module"]
    if module_name == "engineering-ci-module":
        layout = "current_split_module"
        entries[f"{module_label}/uv.lock:{expected_root_name}"] = module_shared_version(
            parsed_docs[".dagger/pyproject.toml"],
            parsed_docs[".dagger/uv.lock"],
        )
    else:
        layout = "historical_same_name_module"

    unique = set(entries.values())
    consistent = len(unique) == 1
    return VersionMetadataSnapshot(
        layout=layout,
        root_project_name=expected_root_name,
        module_project_name=module_name,
        entries=entries,
        consistent=consistent,
        version=next(iter(unique)) if consistent else None,
    )


def versions() -> dict[str, str]:
    return dict(read_version_metadata(allow_historical_layout=False).entries)


def checked_version() -> str:
    found = versions()
    unique = set(found.values())
    if len(unique) != 1:
        raise ValueError(f"Release version mismatch: {found}")
    return next(iter(unique))


def set_version(raw: str) -> None:
    version = normalize(raw)
    # SDK/lock generation uses the native Dagger API; independently resolving
    # .dagger requires that generated local sdk/ to be present.
    # Update only the first-party version metadata in all four files.
    for project in PROJECTS:
        project_file = project / "pyproject.toml"
        lock_file = project / "uv.lock"
        project_text = project_file.read_text(encoding="utf-8")
        new_project, count = re.subn(
            r'(?m)^(version\s*=\s*")[^"]+(")$',
            lambda m: m.group(1) + version + m.group(2),
            project_text,
            count=1,
        )
        if count != 1:
            raise ValueError(f"Could not locate project version in {project_file}")
        lock_text = lock_file.read_text(encoding="utf-8")
        package_names = {PROJECT_NAMES[project]}
        if project != ROOT:
            package_names.add(PROJECT_NAMES[ROOT])
        new_lock = lock_text
        for package_name in sorted(package_names):
            new_lock, count = re.subn(
                rf'(?m)^(name = "{re.escape(package_name)}"\nversion = ")[^"]+(")$',
                lambda m: m.group(1) + version + m.group(2),
                new_lock,
                count=1,
            )
            if count != 1:
                raise ValueError(
                    f"Could not locate {package_name} lock version in {lock_file}"
                )
        project_file.write_text(new_project, encoding="utf-8", newline="\n")
        lock_file.write_text(new_lock, encoding="utf-8", newline="\n")
    actual = checked_version()
    if actual != version:
        raise ValueError(f"Expected {version}, got {actual}")
    print(f"Aligned project metadata and first-party lock entries to v{version}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("set", "check", "show"))
    parser.add_argument("version", nargs="?")
    args = parser.parse_args(argv)
    try:
        if args.command == "set":
            if args.version is None:
                parser.error("set requires a version")
            set_version(args.version)
        else:
            if args.version is not None:
                parser.error(f"{args.command} takes no version")
            version = checked_version()
            if args.command == "show":
                print(version)
            else:
                print(f"PASS: all project version fields match v{version}")
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
