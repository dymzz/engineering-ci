"""Source-manifest reconciliation: enumeration, set diff, digests, attributes.

The algorithm is consumer-agnostic. A consumer declares only field names, the
manifest path, acquired roots, exemptions and whether Git ``-text`` is required;
Knowledge-specific source semantics stay in that consumer's configuration.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from . import source_inventory
from ._paths import observe_member
from .configuration import binding
from .configuration import wire as config_wire
from .identity.digest import DigestDomain, canonical_digest
from .identity.wire_types.config_sources_v1_schema import SourcesConfigWire
from .identity.wire_types.declared_config_sources_v1_schema import (
    DeclaredSourcesConfigWire,
)

SCHEMA_VERSION: Final = 1
REPORT_KIND = "engineering-ci-sources-report"
MAX_CONFIG_BYTES = 1024 * 1024
_KEYS = config_wire.declared_config_fields("config.sources", SCHEMA_VERSION)
_BOOLEAN_KEYS = frozenset(
    {
        "require_text_unset",
        "require_acquired_roots",
        "environment_requires_no_digest",
        "require_under_acquired_roots",
    }
)


class SourcesError(ValueError):
    """The source configuration or manifest is not trustworthy."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Config:
    schema_version: Literal[1]
    manifest: str
    entries_key: str
    path_field: str
    sha256_field: str
    size_field: str
    acquired_roots: tuple[str, ...]
    exempt_paths: tuple[str, ...]
    environment_prefixes: tuple[str, ...]
    require_text_unset: bool
    require_acquired_roots: bool
    environment_requires_no_digest: bool
    require_under_acquired_roots: bool


@dataclass(frozen=True)
class Report:
    status: str
    counts: dict
    failures: tuple[dict, ...]


def _text(value, name):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or any(character in value for character in "\0\r\n")
    ):
        raise SourcesError(f"{name}_invalid")
    return value


def _sources_error_for_path(path: tuple[str | int, ...]) -> str:
    key = path[0]
    if key in _BOOLEAN_KEYS:
        return "boolean_invalid"
    if isinstance(key, str) and key in _KEYS:
        return f"{key}_invalid"
    return "config_invalid"


def load_config(path) -> Config:
    return _parse_config_bytes(
        binding.read_config_bytes(path, limit=MAX_CONFIG_BYTES, error_type=SourcesError)
    )


def _parse_config_bytes(raw: bytes) -> Config:
    try:
        value = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise SourcesError("config_invalid") from None
    validated = config_wire.validate_config_values(
        value,
        document_kind="config.sources",
        schema_version=SCHEMA_VERSION,
        error_type=SourcesError,
        error_for_path=_sources_error_for_path,
    )
    return _config_from_values(cast(SourcesConfigWire, validated))


def _config_from_values(value: SourcesConfigWire) -> Config:
    return Config(
        schema_version=SCHEMA_VERSION,
        manifest=value["manifest"],
        entries_key=value.get("entries_key", ""),
        path_field=value.get("path_field", "path"),
        sha256_field=value.get("sha256_field", "sha256"),
        size_field=value.get("size_field", "size_bytes"),
        acquired_roots=tuple(value["acquired_roots"]),
        exempt_paths=tuple(value.get("exempt_paths", [])),
        environment_prefixes=tuple(value.get("environment_prefixes", [])),
        require_text_unset=value.get("require_text_unset", True),
        require_acquired_roots=value.get("require_acquired_roots", True),
        environment_requires_no_digest=value.get(
            "environment_requires_no_digest", True
        ),
        require_under_acquired_roots=value.get("require_under_acquired_roots", True),
    )


def _normalize_config(loaded: Config) -> SourcesConfigWire:
    return {
        "schema_version": loaded.schema_version,
        "manifest": loaded.manifest,
        "entries_key": loaded.entries_key,
        "path_field": loaded.path_field,
        "sha256_field": loaded.sha256_field,
        "size_field": loaded.size_field,
        "acquired_roots": list(loaded.acquired_roots),
        "exempt_paths": list(loaded.exempt_paths),
        "environment_prefixes": list(loaded.environment_prefixes),
        "require_text_unset": loaded.require_text_unset,
        "require_acquired_roots": loaded.require_acquired_roots,
        "environment_requires_no_digest": loaded.environment_requires_no_digest,
        "require_under_acquired_roots": loaded.require_under_acquired_roots,
    }


def _identify_config(
    location: binding.ConfigLocation,
    loaded: Config,
    normalized: SourcesConfigWire,
    raw_sha: str,
) -> DeclaredSourcesConfigWire:
    canonical = canonical_digest(normalized, DigestDomain.SOURCES_CONFIG, 1).sha256
    return {
        "path": location.stored_path,
        "sha256": raw_sha,
        "schema_version": loaded.schema_version,
        "policy_scope": location.policy_scope,
        "normalized": normalized,
        "effective_check_config_ref": {
            "name": "engineering-ci.sources",
            "version": str(loaded.schema_version),
            "sha256": f"sha256:{canonical}",
        },
    }


_CONFIG_CODEC = binding.ConfigCodec(
    _parse_config_bytes,
    _normalize_config,
    _identify_config,
    SourcesError,
    MAX_CONFIG_BYTES,
)


def bind_config(path, config=None, *, root=None):
    location = (
        path
        if isinstance(path, binding.ConfigLocation)
        else binding.ConfigLocation.resolve(path, root=root)
    )
    return binding.bind_config(location, _CONFIG_CODEC, expected=config)


def config_identity(path, config=None, *, root=None):
    """Canonical locator, observed file digest and normalized configuration."""
    return bind_config(path, config, root=root).identity


def config_from_identity(identity):
    """Reconstruct a Config from a persisted config_identity mapping."""

    def _verify_ref(raw_identity, norm):
        ref = raw_identity.get("effective_check_config_ref")
        if ref is None:
            return
        try:
            digest = canonical_digest(norm, DigestDomain.SOURCES_CONFIG, 1).sha256
        except (TypeError, ValueError) as error:
            raise SourcesError("config_invalid") from error
        if ref != {
            "name": "engineering-ci.sources",
            "version": str(SCHEMA_VERSION),
            "sha256": f"sha256:{digest}",
        }:
            raise SourcesError("config_identity_mismatch")

    return config_wire.restore_declared_config(
        identity,
        verify_ref=_verify_ref,
        build_model=_config_from_values,
        error_type=SourcesError,
        invalid_code="config_invalid",
        document_kind="declared_config.sources",
        schema_version=SCHEMA_VERSION,
        max_bytes=MAX_CONFIG_BYTES,
    )


def _safe_path(value):
    path = _text(value, "manifest_path")
    if "\\" in path or path.startswith("/") or ":" in path:
        raise SourcesError("manifest_path_invalid")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SourcesError("manifest_path_invalid")
    return path


def _manifest(config, raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise SourcesError("manifest_unreadable") from None
    if config.entries_key:
        if not isinstance(data, dict) or not isinstance(
            data.get(config.entries_key), list
        ):
            raise SourcesError("manifest_invalid")
        data = data[config.entries_key]
    if not isinstance(data, list):
        raise SourcesError("manifest_invalid")
    return data


def _entries(config, raw):
    expected, failures = {}, []
    for entry in _manifest(config, raw):
        if not isinstance(entry, dict):
            failures.append(
                {"code": "entry_invalid", "path": None, "detail": "not an object"}
            )
            continue
        raw_path = entry.get(config.path_field)
        sha = entry.get(config.sha256_field)
        size = entry.get(config.size_field) if config.size_field else None
        if raw_path is None:
            if sha is not None or size is not None:
                failures.append(
                    {
                        "code": "path_missing_evidence",
                        "path": None,
                        "detail": "byte evidence without a local path",
                    }
                )
            continue
        try:
            path = _safe_path(raw_path)
        except SourcesError:
            failures.append(
                {
                    "code": "path_invalid",
                    "path": None,
                    "detail": repr(raw_path),
                }
            )
            continue
        environment = any(
            path.startswith(prefix) for prefix in config.environment_prefixes
        )
        if environment:
            if config.environment_requires_no_digest and (
                sha is not None or size is not None
            ):
                failures.append(
                    {
                        "code": "environment_has_digest",
                        "path": path,
                        "detail": "environment-managed entry must not claim bytes",
                    }
                )
                continue
            if sha is None and size is None:
                continue
        if config.require_under_acquired_roots and not any(
            path.startswith(root.rstrip("/") + "/") for root in config.acquired_roots
        ):
            failures.append(
                {
                    "code": "path_outside_roots",
                    "path": path,
                    "detail": "not under an acquired root",
                }
            )
            continue
        if not isinstance(sha, str) or len(sha) != 64:
            failures.append(
                {"code": "digest_invalid", "path": path, "detail": "sha256"}
            )
            continue
        if size is not None and (type(size) is not int or size < 0):
            failures.append(
                {"code": "size_invalid", "path": path, "detail": "size_bytes"}
            )
            continue
        if path in expected:
            prior_sha, prior_size = expected[path]
            code = "conflict" if (prior_sha, prior_size) != (sha, size) else "duplicate"
            failures.append(
                {"code": code, "path": path, "detail": "manifest path repeated"}
            )
            continue
        expected[path] = (sha, size)
    return expected, failures


def _run(argv, root):
    try:
        return subprocess.run(
            [str(item) for item in argv],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            argv, 127, "", f"Command not found: {argv[0]}"
        )


def _attributes(paths, root, runner):
    failures = []
    for start in range(0, len(paths), 100):
        chunk = paths[start : start + 100]
        result = runner(["git", "check-attr", "-z", "text", "--", *chunk], root)
        if result.returncode != 0:
            failures.append(
                {
                    "code": "attributes_unavailable",
                    "path": None,
                    "detail": result.stderr.strip() or "git check-attr failed",
                }
            )
            continue
        raw_out = result.stdout
        if chunk and not raw_out:
            failures.append(
                {
                    "code": "attributes_invalid",
                    "path": None,
                    "detail": "empty git check-attr output",
                }
            )
            continue
        if raw_out and not raw_out.endswith("\0"):
            failures.append(
                {
                    "code": "attributes_invalid",
                    "path": None,
                    "detail": "unterminated git check-attr output",
                }
            )
            continue
        fields = raw_out.split("\0")
        if fields and fields[-1] == "":
            fields.pop()
        if len(fields) % 3:
            failures.append(
                {
                    "code": "attributes_invalid",
                    "path": None,
                    "detail": "unexpected output",
                }
            )
            continue
        expected_paths = set(chunk)
        seen_paths = set()
        for path, attribute, value in zip(
            fields[::3], fields[1::3], fields[2::3], strict=True
        ):
            if attribute != "text":
                failures.append(
                    {
                        "code": "attributes_invalid",
                        "path": path or None,
                        "detail": f"unexpected attribute {attribute!r}",
                    }
                )
                continue
            if path not in expected_paths:
                failures.append(
                    {
                        "code": "attributes_invalid",
                        "path": path or None,
                        "detail": "unexpected path in git check-attr output",
                    }
                )
                continue
            if path in seen_paths:
                failures.append(
                    {
                        "code": "attributes_invalid",
                        "path": path,
                        "detail": "duplicate path in git check-attr output",
                    }
                )
                continue
            seen_paths.add(path)
            if value != "unset":
                failures.append(
                    {"code": "attributes", "path": path, "detail": f"text={value}"}
                )
        for missing_path in sorted(expected_paths - seen_paths):
            failures.append(
                {
                    "code": "attributes_invalid",
                    "path": missing_path,
                    "detail": "missing path in git check-attr output",
                }
            )
    return failures


def reconcile(config, *, root, runner=_run):
    """Compare the declared manifest with actual files and native Git attributes."""
    root = Path(root).resolve()
    manifest = observe_member(
        root, config.manifest, link_policy="internal", include_bytes=True
    )
    if manifest.status == "missing" or manifest.kind in {"directory", "special"}:
        expected, failures = (
            {},
            [
                {
                    "code": "manifest_missing",
                    "path": config.manifest,
                    "detail": "not found",
                }
            ],
        )
    else:
        try:
            if manifest.raw is None:
                raise SourcesError("manifest_unreadable")
            expected, failures = _entries(config, manifest.raw)
        except SourcesError as error:
            expected, failures = (
                {},
                [{"code": error.code, "path": config.manifest, "detail": "manifest"}],
            )
    exempt = set(config.exempt_paths)
    actual = set()
    for directory in config.acquired_roots:
        base = root / directory
        try:
            logical = base.relative_to(root)
            resolved = base.resolve(strict=True)
            if ".." in logical.parts or not resolved.is_relative_to(root):
                raise ValueError
        except FileNotFoundError:
            if config.require_acquired_roots:
                failures.append(
                    {"code": "root_missing", "path": directory, "detail": "not found"}
                )
            continue
        except ValueError:
            failures.append(
                {
                    "code": "root_outside_source",
                    "path": directory,
                    "detail": "outside Source",
                }
            )
            continue
        except (OSError, RuntimeError):
            failures.append(
                {"code": "root_unreadable", "path": directory, "detail": "read failed"}
            )
            continue
        inventory = source_inventory.discover_members(resolved, exclude_root_git=False)
        if inventory.status == "unavailable" and inventory.issues == (
            (".", "root_not_directory"),
        ):
            if config.require_acquired_roots:
                failures.append(
                    {"code": "root_missing", "path": directory, "detail": "not found"}
                )
            continue
        for path, reason in inventory.issues:
            failures.append(
                {
                    "code": "unreadable",
                    "path": (logical / path).as_posix(),
                    "detail": reason,
                }
            )
        for member in inventory.leaves:
            path = (logical / member.path).as_posix()
            if path in exempt or any(
                path.startswith(prefix) for prefix in config.environment_prefixes
            ):
                continue
            if member.kind == "file":
                actual.add(path)
            elif member.kind == "link":
                try:
                    target = (root / path).resolve(strict=True)
                    if not target.is_relative_to(root):
                        raise ValueError
                    if target.is_file():
                        actual.add(path)
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError, ValueError):
                    failures.append(
                        {
                            "code": "unreadable",
                            "path": path,
                            "detail": "link unavailable",
                        }
                    )
    existing_expected = []
    for path, (sha, size) in sorted(expected.items()):
        if any(path.startswith(prefix) for prefix in config.environment_prefixes):
            continue
        member = observe_member(root, path, link_policy="internal")
        if member.status == "missing" or member.kind in {"directory", "special"}:
            failures.append({"code": "missing", "path": path, "detail": "not found"})
            continue
        if member.kind in {"file", "link"}:
            existing_expected.append(path)
        if member.status != "present" or member.sha256 is None:
            failures.append(
                {"code": "unreadable", "path": path, "detail": "read failed"}
            )
            continue
        if size is not None and member.length != size:
            failures.append(
                {"code": "size", "path": path, "detail": f"{member.length} != {size}"}
            )
        actual_sha = member.sha256
        if actual_sha != sha:
            failures.append(
                {"code": "digest", "path": path, "detail": f"{actual_sha} != {sha}"}
            )
    for path in sorted(actual - set(expected)):
        failures.append(
            {"code": "unregistered", "path": path, "detail": "not in manifest"}
        )
    if config.require_text_unset and existing_expected:
        failures.extend(_attributes(existing_expected, root, runner))
    counts = {
        "expected": len(expected),
        "actual": len(actual),
        "checked": len(existing_expected),
        "missing": sum(item["code"] == "missing" for item in failures),
        "unregistered": sum(item["code"] == "unregistered" for item in failures),
        "duplicates": sum(item["code"] == "duplicate" for item in failures),
        "conflicts": sum(item["code"] == "conflict" for item in failures),
        "digest_errors": sum(item["code"] == "digest" for item in failures),
        "size_errors": sum(item["code"] == "size" for item in failures),
        "attribute_errors": sum(
            item["code"] in {"attributes", "attributes_invalid"} for item in failures
        ),
    }
    return Report(
        status="failed" if failures else "passed",
        counts=counts,
        failures=tuple(failures),
    )


def _print(value):
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="engineering-ci sources",
        description="Reconcile a declared source manifest with actual files and Git attributes.",
    )
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=Path("ci-sources.toml"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    config_path = args.config if args.config.is_absolute() else root / args.config
    try:
        config = load_config(config_path)
    except SourcesError as error:
        parser.exit(1, f"sources rejected: {error.code}\n")
    report = reconcile(config, root=root)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": REPORT_KIND,
        "status": report.status,
        "counts": report.counts,
        "failures": list(report.failures),
    }
    if args.json:
        _print(payload)
    else:
        print(f"status: {report.status}")
        print(f"counts: {report.counts}")
        for failure in report.failures:
            print(f"{failure['code']}: {failure['path']} ({failure['detail']})")
    return 1 if report.status == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
