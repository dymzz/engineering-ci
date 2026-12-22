"""Target intent/binding, Tach impact graph, EffectiveProfile parsing and RefDecision scope.

This module implements the pure/lower-level planning core for ``IP05``,
``IP05.C1`` and ``IP05.C2`` without importing ``selection``,
``expected_checks``, ``plan_contract`` or ``execution``.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from .. import (
    git_source,
    hygiene,
    native_checks,
    source_inventory,
    sources,
    workflow_analysis,
)
from .._io import ReadContract, observe_bytes
from .._paths import read_source_file, stat_source_file
from ..authority import records as authority_records
from ..configuration import binding
from ..configuration.selection import (
    MAX_CONFIG_BYTES,
    MAX_TEXT,
    Config,
    SelectionError,
    fallback_hygiene_config,
    normalize_config,
    parse_config_bytes,
)
from ..configuration.selection import bind_config as bind_selection_config
from ..dependency import contract as dependency_contract
from ..identity import time as identity_time
from ..identity import wire as identity_wire
from ..pytest_tool import run_pytest

AUTHORITATIVE_APPROVAL_SOURCES = frozenset(
    {"org-governance", "project-governance", "governance-signed"}
)
WORKFLOW_SCRIPT_CHECK_NAMES = frozenset(
    {"actionlint", "shellcheck", "workflow_shellcheck", "zizmor"}
)
_SHA256_REF_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _normalized(path: str) -> str:
    return path.replace("\\", "/")


def _text(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_TEXT
        or any(character in value for character in "\0\r\n")
    ):
        raise SelectionError(f"{name}_invalid")
    return value


def _json_sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _canon_digest(value: object) -> str:
    return f"sha256:{_json_sha256(value)}"


def _canon_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# IP05: Shared TargetIntent & TargetBinding (Host + Dagger)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetIntent:
    """Canonical test target intent before binding against a materialized view."""

    raw_target: str
    intent_kind: Literal["file", "directory", "module", "node", "generated"]
    logical_path: str | None
    node_id: str
    configured: bool = False
    generated_origin: dict[str, Any] | None = None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TargetBinding:
    """Result of binding one TargetIntent against the actual execution Source view."""

    intent: TargetIntent
    argument: str
    is_module: bool
    kind: str
    resolved_path: str | None
    generated_origin: dict[str, Any] | None = None
    status: Literal["resolved", "unavailable", "mismatch", "ambiguous"] = "resolved"
    reason: str | None = None


def pytest_source_path(path: str) -> str | None:
    value = PurePosixPath(_normalized(path))
    if value.is_absolute() or ".." in value.parts or ":" in value.as_posix():
        return None
    return value.as_posix()


def pytest_target_candidates(target: str) -> tuple[str | None, str | None, str | None]:
    """Return ``(literal, mapped_file, package_dir)`` for a dotted pytest label."""
    path = target.partition("::")[0]
    if (
        not path
        or path.endswith(".py")
        or path.startswith((".", "-", "@"))
        or any(char in path for char in "/\\:\0\r\n")
    ):
        return None, None, None
    parts = path.split(".")
    stem = "/".join(parts)
    mapped = stem + ".py" if all(parts) else None
    package = (
        stem
        if "::" not in target and all(part.isidentifier() for part in parts)
        else None
    )
    return path, mapped, package


def _with_pytest_node(path: str, target: str) -> str:
    _, separator, node = target.partition("::")
    return path + separator + node


def pytest_target_source_path(target: str) -> str | None:
    return pytest_source_path(target.partition("::")[0])


def pytest_target_identity(
    target: str, lookup: Callable[[str], str | None], *, configured: bool = False
) -> tuple[str, str, str]:
    """Resolve a target against Source membership, preserving the node suffix."""
    path, _, node = target.partition("::")
    literal, mapped, package = pytest_target_candidates(target)
    if literal is None:
        normalized = pytest_source_path(path)
        kind = lookup(normalized) if normalized is not None else None
        return kind or "path", normalized or path, node
    literal_kind = lookup(literal)
    if literal_kind and not configured:
        return literal_kind, literal, node
    if mapped and lookup(mapped) == "file":
        return "file", mapped, node
    if package and lookup(f"{package}/__init__.py") == "file":
        return "directory", package, node
    if configured and literal_kind and mapped and "." in literal:
        raise SelectionError(f"pytest_config_target_ambiguous: {literal}")
    return literal_kind or "module", literal, node


def pytest_targets_overlap(
    left: tuple[str, str, str], right: tuple[str, str, str]
) -> bool:
    left_kind, left_path, left_node = left
    right_kind, right_path, right_node = right
    if left_kind != "module" and right_kind != "module":
        if left_kind == "directory" and PurePosixPath(right_path).is_relative_to(
            left_path
        ):
            return True
        if right_kind == "directory" and PurePosixPath(left_path).is_relative_to(
            right_path
        ):
            return True
    return (left_kind, left_path) == (right_kind, right_path) and (
        not left_node
        or not right_node
        or left_node == right_node
        or left_node.startswith((right_node + "::", right_node + "["))
        or right_node.startswith((left_node + "::", left_node + "["))
    )


def configured_pytest_target(target: str, lookup: Callable[[str], str | None]) -> str:
    """Keep configured aliases bound to their Source files or package scopes."""
    literal, mapped, _ = pytest_target_candidates(target)
    if literal is None:
        return target
    kind, path, _ = pytest_target_identity(target, lookup, configured=True)
    if path == mapped and kind == "file":
        return _with_pytest_node(path, target) if lookup(literal) else target
    if kind == "module":
        return target
    return "./" + _with_pytest_node(path, target)


def discovered_test_target(
    path: Path | PurePosixPath, source_lookup: Callable[[str], str | None] | None
) -> str:
    parts = path.with_suffix("").parts
    dotted = ".".join(parts)
    if source_lookup is not None and (
        source_lookup(dotted) is not None or any("." in part for part in parts)
    ):
        return path.as_posix()
    return dotted


def _native_argument_from_identity(
    target: str, kind: str, path: str
) -> tuple[str, bool]:
    """Build the pytest argument from one already-resolved identity."""
    if kind == "module":
        return target, True
    literal, _, _ = pytest_target_candidates(target)
    if literal is None:
        return ("./" + target if target.startswith("@") else target), False
    if kind == "directory" or path == literal:
        path = "./" + path
    return _with_pytest_node(path, target), False


def pytest_native_target(
    target: str, lookup: Callable[[str], str | None]
) -> tuple[str, bool]:
    """Resolve verified Source paths before asking pytest to import a module."""
    kind, path, _ = pytest_target_identity(target, lookup)
    return _native_argument_from_identity(target, kind, path)


def pytest_target_arguments(resolved: Sequence[tuple[str, bool]]) -> list[str]:
    if not resolved:
        return []
    if not any(is_module for _, is_module in resolved):
        return ["--", *(target for target, _ in resolved)]
    return [
        "--pyargs",
        "--",
        *(
            "./" + target
            if not is_module
            and pytest_target_source_path(target) is not None
            and not target.startswith(("./", ".\\"))
            else target
            for target, is_module in resolved
        ),
    ]


def matching_tree_observation(
    observations: Sequence[git_source.GitMembers], root: Path | str, tree: str | None
) -> git_source.GitMembers | None:
    """Return one complete GitMembers observation matching ``(root, tree)``."""
    if not tree or not observations:
        return None
    try:
        resolved_root = Path(root).resolve()
    except OSError:
        return None
    for obs in observations:
        if (
            obs is not None
            and obs.status == "complete"
            and obs.locator.tree == tree
            and obs.locator.logical_root == resolved_root
        ):
            return obs
    return None


def observe_tree_members(
    root: Path | str, tree: str | None
) -> git_source.GitMembers | None:
    """Observe one immutable Git tree once via native git_source.observe_git_members."""
    if not tree:
        return None
    try:
        locator = git_source.locate_source(root, snapshot="commit", tree=tree)
    except (OSError, git_source.GitSourceError):
        return None
    return git_source.observe_git_members(locator, include_trees=True)


def pytest_source_lookup_from_members(
    observation: git_source.GitMembers | None,
) -> Callable[[str], str | None]:
    """Project pytest target kind lookup from one complete Git tree observation."""
    if observation is None or observation.status != "complete":
        raise SelectionError("pytest_target_tree_unavailable")
    members: dict[str, str] = {".": "directory"}
    for entry in observation.members:
        try:
            path = entry.path
        except UnicodeError:
            continue
        members[path] = (
            "directory"
            if entry.mode == "040000"
            else "file"
            if entry.mode.startswith("100")
            else "other"
        )
    return members.get


def pytest_source_lookup(
    root: Path | str,
    tree: str | None = None,
    *,
    tree_observation: git_source.GitMembers | None = None,
) -> Callable[[str], str | None]:
    """Observe target membership in the requested Source, using Git for a Tree."""
    if tree is not None:
        observation = (
            tree_observation
            if tree_observation is not None and tree_observation.locator.tree == tree
            else observe_tree_members(root, tree)
        )
        return pytest_source_lookup_from_members(observation)

    root_path = Path(root)

    def lookup(path: str) -> str | None:
        try:
            stat_source_file(root_path, path)
        except OSError:
            member = root_path / path
            if member.is_symlink():
                return "other"
            return "directory" if member.is_dir() else None
        return "file"

    return lookup


def is_test_module(path: Path | PurePosixPath, *, pytest: bool) -> bool:
    if path.suffix != ".py":
        return False
    stem = os.path.normcase(path.stem) if pytest else path.stem
    return stem.startswith("test_") or (pytest and stem.endswith("_test"))


def test_modules(
    root: Path | str,
    tests_dir_rel: str,
    source_lookup: Callable[[str], str | None] | None,
) -> tuple[str, ...]:
    relative = Path(tests_dir_rel)
    tests_dir = Path(root) / relative
    if not tests_dir.is_dir():
        return ()
    return tuple(
        sorted(
            discovered_test_target(
                relative / path.relative_to(tests_dir), source_lookup
            )
            for path in tests_dir.rglob("*.py")
            if is_test_module(path, pytest=source_lookup is not None) and path.is_file()
        )
    )


def tree_test_modules_from_members(
    observation: git_source.GitMembers | None,
    tests_dir_rel: str,
    source_lookup: Callable[[str], str | None] | None,
) -> tuple[str, ...] | None:
    """Project test module targets from one complete Git tree observation."""
    if observation is None or observation.status != "complete":
        return None
    rel_dir = _normalized(tests_dir_rel).strip("/")
    rel_prefix = PurePosixPath(rel_dir)
    modules: list[str] = []
    for entry in observation.members:
        if entry.mode == "040000":
            continue
        try:
            item = entry.path
        except UnicodeError:
            continue
        if not item:
            continue
        p = PurePosixPath(item)
        if not is_test_module(p, pytest=source_lookup is not None):
            continue
        if not p.is_relative_to(rel_prefix):
            continue
        modules.append(discovered_test_target(p, source_lookup))
    return tuple(sorted(modules))


def test_inventory_contains(
    selected: Sequence[str], inventory: Collection[str], *, pytest: bool
) -> bool:
    if not pytest:
        return set(selected).issubset(inventory)
    labels = set(inventory)
    files: set[str] = set()
    members: dict[str, str] = {}
    literal_collisions: set[str] = set()
    for target in labels:
        literal, mapped, _ = pytest_target_candidates(target)
        path = mapped if literal else pytest_target_source_path(target)
        if path is None:
            continue
        file = PurePosixPath(path)
        files.add(path)
        members[path] = "file"
        for parent in file.parents:
            members.setdefault(parent.as_posix(), "directory")
        alias = ".".join(file.with_suffix("").parts)
        if (
            not literal
            and alias not in labels
            and pytest_target_candidates(alias)[1] == path
        ):
            literal_collisions.add(alias)
    for literal in literal_collisions:
        members.setdefault(literal, "other")
    for target in selected:
        identity = pytest_target_identity(target, members.get)
        kind, path, node = identity
        if kind == "file" and path in files:
            continue
        if (
            kind != "directory"
            or node
            or not any(
                pytest_targets_overlap(identity, ("file", file, "")) for file in files
            )
        ):
            return False
    return True


def _generated_match_for_path(
    logical_path: str | None,
    declared_outputs: Sequence[str | Mapping[str, Any]],
) -> dict[str, Any] | None:
    if not logical_path:
        return None
    target_posix = PurePosixPath(logical_path)
    for output in declared_outputs:
        if isinstance(output, str):
            rel = _normalized(output).lstrip("./")
            if rel and logical_path == rel:
                return {"path": rel, "kind": "file"}
            continue
        if not isinstance(output, Mapping):
            continue
        rel = output.get("path")
        kind = output.get("kind") or "file"
        if not isinstance(rel, str) or not rel:
            continue
        rel_norm = _normalized(rel).lstrip("./")
        if kind == "file" and logical_path == rel_norm:
            return dict(output)
        if kind == "directory" and (
            logical_path == rel_norm or target_posix.is_relative_to(rel_norm)
        ):
            return dict(output)
    return None


def resolve_target_intents(
    targets: Sequence[str],
    *,
    lookup: Callable[[str], str | None] | None = None,
    configured: bool = False,
    declared_outputs: Sequence[str | Mapping[str, Any]] = (),
    reasons: Mapping[str, Sequence[str]] | None = None,
) -> tuple[TargetIntent, ...]:
    """Resolve raw or configured test targets into typed :class:`TargetIntent` values."""
    effective_lookup = lookup or (lambda _path: None)
    intents: list[TargetIntent] = []
    for raw in targets:
        if not isinstance(raw, str) or not raw:
            raise SelectionError("pytest_target_invalid")
        kind, path, node = pytest_target_identity(
            raw, effective_lookup, configured=configured
        )
        logical = pytest_source_path(path) if kind != "module" else None
        gen_origin = _generated_match_for_path(logical, declared_outputs)
        if gen_origin is None and kind == "module":
            _, mapped, _ = pytest_target_candidates(raw)
            gen_origin = _generated_match_for_path(mapped, declared_outputs)
            if gen_origin is not None:
                logical = mapped
        if gen_origin is not None:
            intent_kind: Literal["file", "directory", "module", "node", "generated"] = (
                "generated"
            )
        elif node:
            intent_kind = "node"
        elif kind == "directory":
            intent_kind = "directory"
        elif kind == "module":
            intent_kind = "module"
        else:
            intent_kind = "file"
        target_reasons = tuple(reasons.get(raw, ())) if reasons else ()
        intents.append(
            TargetIntent(
                raw_target=raw,
                intent_kind=intent_kind,
                logical_path=logical,
                node_id=node,
                configured=configured,
                generated_origin=gen_origin,
                reasons=target_reasons,
            )
        )
    return tuple(intents)


def bind_test_targets(
    intents_or_targets: Sequence[TargetIntent | str],
    actual_lookup: Callable[[str], str | None],
    *,
    base_lookup: Callable[[str], str | None] | None = None,
    live_lookup: Callable[[str], str | None] | None = None,
    bound_source: bool = False,
    overlaid: bool = False,
    delivered_outputs: Sequence[str | Mapping[str, Any]] = (),
) -> tuple[TargetBinding, ...]:
    """Bind target intents against the actual materialized (and overlaid) view.

    Used by both Host ``selection.run_tests`` (after materialization & verified
    overlay) and Dagger ``_run_pytest`` (against the bound container Directory).
    """
    intents = tuple(
        item
        if isinstance(item, TargetIntent)
        else TargetIntent(
            raw_target=item,
            intent_kind="file",
            logical_path=pytest_target_source_path(item),
            node_id=item.partition("::")[2],
        )
        for item in intents_or_targets
    )
    bindings: list[TargetBinding] = []
    for intent in intents:
        raw = intent.raw_target
        # When an overlay adds generated data/tests, existing repo-local files
        # and packages keep their base tree identity so an unrelated overlay
        # file cannot hijack a dotted alias that was already bound in base.
        lookup_for_target = actual_lookup
        fell_back_to_base = False
        if overlaid and base_lookup is not None:
            literal, mapped, package = pytest_target_candidates(raw)
            base_has_mapped = mapped is not None and base_lookup(mapped) == "file"
            base_has_package = package is not None and (
                base_lookup(f"{package}/__init__.py") == "file"
                or base_lookup(package) == "directory"
            )
            if literal is not None and (base_has_mapped or base_has_package):
                literal_hijack = (
                    base_lookup(literal) is None and actual_lookup(literal) is not None
                )
                mapped_hijack = (
                    base_has_package
                    and not base_has_mapped
                    and mapped is not None
                    and actual_lookup(mapped) == "file"
                )
                if literal_hijack or mapped_hijack:
                    lookup_for_target = base_lookup
                    fell_back_to_base = True
        kind, resolved_path, _ = pytest_target_identity(raw, lookup_for_target)
        argument, is_module = _native_argument_from_identity(raw, kind, resolved_path)
        actual_rel = pytest_target_source_path(argument) if not is_module else None
        if fell_back_to_base or not overlaid:
            gen_origin = None
        else:
            gen_origin = _generated_match_for_path(actual_rel, delivered_outputs)
        if (bound_source or overlaid) and not is_module:
            relative = pytest_target_source_path(argument)
            check_lookup = (
                base_lookup
                if ((not overlaid or fell_back_to_base) and base_lookup is not None)
                else actual_lookup
            )
            if relative is None or (
                check_lookup(relative) is None
                and live_lookup is not None
                and live_lookup(relative) is not None
            ):
                raise SelectionError("pytest_target_source_mismatch")
        bindings.append(
            TargetBinding(
                intent=intent,
                argument=argument,
                is_module=is_module,
                kind=kind,
                resolved_path=resolved_path,
                generated_origin=gen_origin,
                status="resolved",
            )
        )
    return tuple(bindings)


# ---------------------------------------------------------------------------
# IP05.C2: Tach Impact Graph Observation & Impact Resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImpactGraphObservation:
    """Observed Tach module/file reverse-dependency graph with exact raw digest."""

    status: Literal["native_tach", "declared_toml", "native_tach_failed", "unavailable"]
    modules: tuple[str, ...]
    reverse: dict[str, tuple[str, ...]]
    file_reverse: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_roots: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    tach_path: str = "tach.toml"
    tach_sha256: str | None = None
    module_graph_digest: str | None = None
    file_graph_digest: str | None = None
    graph_digest: str | None = None
    tool_version: str | None = None
    native_argv: tuple[str, ...] = ()
    native_exit_code: int | None = None
    native_stdout_sha256: str | None = None
    native_stderr: str | None = None
    native_tach_status: str = "not_requested"
    reason: str | None = None
    tree: str | None = None
    source_origin: str = "worktree"
    source_content_id: str | None = None
    live_test_paths: tuple[str, ...] | None = None

    def as_pair(self) -> tuple[tuple[str, ...], dict[str, list[str]]]:
        return self.modules, {k: list(v) for k, v in self.reverse.items()}


@dataclass(frozen=True, slots=True)
class ImpactResolution:
    """Pure impact resolution result from BoundSource + ImpactGraphObservation."""

    changed_modules: tuple[str, ...]
    impacted_modules: tuple[str, ...]
    impacted_files: tuple[str, ...]
    unmapped_paths: tuple[str, ...]
    direct_test_targets: tuple[str, ...]
    rule_targets: dict[str, tuple[str, ...]]
    missing_module_tests: tuple[str, ...]
    selected_tests: tuple[str, ...]
    reasons: dict[str, list[str]]
    escalation_reason: str | None
    graph: ImpactGraphObservation | None


def parse_tach_config_text(
    text: str,
    *,
    config_path: str = "tach.toml",
) -> tuple[tuple[str, ...], dict[str, list[str]], tuple[str, ...], tuple[str, ...]]:
    try:
        data = tomllib.loads(text)
    except ValueError:
        raise SelectionError("tach_config_invalid") from None
    if config_path == "pyproject.toml":
        tool = data.get("tool")
        data = tool.get("tach") if isinstance(tool, dict) else None
        if not isinstance(data, dict):
            raise SelectionError("tach_config_invalid")
    modules = data.get("modules", [])
    if not isinstance(modules, list):
        raise SelectionError("tach_config_invalid")
    raw_roots = data.get("source_roots", [])
    if not isinstance(raw_roots, list) or any(
        not isinstance(item, str) or not item for item in raw_roots
    ):
        raise SelectionError("tach_config_invalid")
    source_roots = tuple(_normalized(item).rstrip("/") or "." for item in raw_roots)
    raw_exclude = data.get("exclude", [])
    if not isinstance(raw_exclude, list) or any(
        not isinstance(item, str) for item in raw_exclude
    ):
        raise SelectionError("tach_config_invalid")
    exclude = tuple(raw_exclude)
    reverse: dict[str, list[str]] = {}
    for module in modules:
        if not isinstance(module, dict) or "path" not in module:
            raise SelectionError("tach_config_invalid")
        name = _text(module["path"], "tach_module")
        dependencies = module.get("depends_on", [])
        if not isinstance(dependencies, list):
            raise SelectionError("tach_config_invalid")
        reverse.setdefault(name, [])
        for dependency in dependencies:
            reverse.setdefault(_text(dependency, "tach_module"), []).append(name)
    if not reverse:
        raise SelectionError("tach_config_empty")
    return (
        tuple(sorted(reverse)),
        {name: list(rev) for name, rev in reverse.items()},
        source_roots,
        exclude,
    )


def parse_tach_graph_text(text: str) -> tuple[tuple[str, ...], dict[str, list[str]]]:
    modules, reverse, _roots, _exclude = parse_tach_config_text(text)
    return modules, reverse


def tach_graph_digest(
    modules: Sequence[str], reverse: Mapping[str, Sequence[str]]
) -> str:
    return _canon_digest(
        {
            "modules": list(modules),
            "reverse": {k: list(v) for k, v in sorted(reverse.items())},
        }
    )


def tach_file_graph_digest(file_reverse: Mapping[str, Sequence[str]]) -> str:
    return _canon_digest({k: list(v) for k, v in sorted(file_reverse.items())})


def effective_tach_graph_digest(
    *,
    status: str,
    modules: Sequence[str],
    reverse: Mapping[str, Sequence[str]],
    file_reverse: Mapping[str, Sequence[str]] = (),  # type: ignore[assignment]
    source_roots: Sequence[str] = (),
    exclude: Sequence[str] = (),
    tach_sha256: str | None = None,
    tool_version: str | None = None,
) -> str:
    """Bind the effective graph identity including file-level reverse edges when observed."""
    if status != "native_tach":
        return tach_graph_digest(modules, reverse)
    file_map = (
        {k: list(v) for k, v in sorted(file_reverse.items())}
        if isinstance(file_reverse, Mapping)
        else {}
    )
    return _canon_digest(
        {
            "status": status,
            "tach_sha256": tach_sha256,
            "source_roots": list(source_roots),
            "exclude": list(exclude),
            "tool_version": tool_version,
            "modules": list(modules),
            "reverse": {k: list(v) for k, v in sorted(reverse.items())},
            "file_reverse": file_map,
        }
    )


def module_for(
    path: str,
    modules: Sequence[str],
    src_root: str,
    *,
    source_roots: Sequence[str] = (),
) -> str | None:
    # Literal backslashes are distinct Git path identities; never rewrite them
    # into dotted modules (including after separator normalization).
    if "\\" in path:
        return None
    norm_path = _normalized(path)
    roots = tuple(dict.fromkeys([*(source_roots or ()), src_root]))
    matched: str | None = None
    in_any_root = False
    for root in roots:
        cleaned = _normalized(root).strip("/")
        if cleaned in {"", "."}:
            candidate_rel = norm_path
        else:
            prefix = cleaned + "/"
            if not norm_path.startswith(prefix):
                continue
            candidate_rel = norm_path[len(prefix) :]
        in_any_root = True
        candidate = candidate_rel.removesuffix(".py").replace("/", ".")
        if candidate.endswith(".__init__"):
            candidate = candidate.removesuffix(".__init__")
        for module in modules:
            if module == "<root>":
                continue
            if (candidate == module or candidate.startswith(module + ".")) and (
                matched is None or len(module) > len(matched)
            ):
                matched = module
    if (
        matched is None
        and in_any_root
        and "<root>" in modules
        and norm_path.endswith(".py")
    ):
        return "<root>"
    return matched


def reverse_closure(
    changed: Collection[str], reverse: Mapping[str, Sequence[str]]
) -> set[str]:
    impacted: set[str] = set(changed)
    stack = list(changed)
    while stack:
        current = stack.pop()
        for dependent in reverse.get(current, ()):
            if dependent not in impacted:
                impacted.add(dependent)
                stack.append(dependent)
    return impacted


def _normalize_native_tach_map(
    raw_json: str | bytes,
) -> dict[str, tuple[str, ...]] | None:
    """Decode a native Tach map while refusing silent identity collisions.

    Windows may emit ``\\`` separators; those remain legally convertible to
    ``/`` when only one identity is present. If both ``a/b`` and ``a\\b`` appear
    as distinct native keys, the map is rejected instead of overwritten.
    """
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    raw_entries: list[tuple[str, tuple[str, ...]]] = []
    for key, dependents in parsed.items():
        if not isinstance(key, str) or not isinstance(dependents, list):
            return None
        if any(not isinstance(item, str) for item in dependents):
            return None
        raw_entries.append((key, tuple(dependents)))
    owners: dict[str, str] = {}

    def _claim(raw: str) -> bool:
        norm = _normalized(raw)
        prior = owners.get(norm)
        if prior is not None and prior != raw:
            return False
        owners[norm] = raw
        return True

    for key, dependents in raw_entries:
        if not _claim(key) or any(not _claim(item) for item in dependents):
            return None
    normalized: dict[str, tuple[str, ...]] = {}
    for key, dependents in raw_entries:
        norm_key = _normalized(key)
        normalized[norm_key] = tuple(sorted({_normalized(item) for item in dependents}))
    return normalized


_TACH_VERSION_RE = re.compile(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[0-9A-Za-z._+-]*)?)")
LOCKED_TACH_VERSION = native_checks.LOCKED_TACH_VERSION
LOCKED_TACH_ARGV = native_checks.LOCKED_TACH_ARGV


@dataclass(frozen=True, slots=True)
class _TachVersionProbe:
    version: str | None
    native_status: str
    reason: str | None
    argv: tuple[str, ...]
    exit_code: int | None = None
    stderr: str | None = None


def _decode_process_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _trim_process_stderr(raw: Any, *, limit: int = 1024) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw[-limit:].decode("utf-8", errors="replace") or None
    return str(raw)[-limit:] or None


def _probe_tach_version(
    cmd_prefix: Sequence[str],
    cwd: Path,
    runner: Callable[..., Any] | None,
) -> _TachVersionProbe:
    version_argv = (*cmd_prefix, "--version")
    try:
        if runner is not None:
            res = runner(list(version_argv), cwd)
        else:
            res = subprocess.run(
                list(version_argv),
                cwd=cwd,
                capture_output=True,
                check=False,
            )
    except FileNotFoundError as error:
        return _TachVersionProbe(
            version=None,
            native_status="unavailable",
            reason="tach_cli_unavailable",
            argv=version_argv,
            exit_code=None,
            stderr=str(error)[:1024] or None,
        )
    except OSError as error:
        return _TachVersionProbe(
            version=None,
            native_status="unavailable",
            reason="tach_cli_error",
            argv=version_argv,
            exit_code=None,
            stderr=str(error)[:1024] or None,
        )
    raw_exit = getattr(res, "returncode", None)
    exit_code = raw_exit if type(raw_exit) is int else None
    raw_stdout = getattr(res, "stdout", None)
    raw_stderr = getattr(res, "stderr", None)
    stderr = _trim_process_stderr(raw_stderr)
    if exit_code != 0:
        probe_reason = (
            f"tach_version_probe_exit_{exit_code}"
            if exit_code is not None
            else "tach_cli_error"
        )
        return _TachVersionProbe(
            version=None,
            native_status="unavailable",
            reason=probe_reason,
            argv=version_argv,
            exit_code=exit_code,
            stderr=stderr,
        )
    raw_out = _decode_process_text(raw_stdout) + " " + _decode_process_text(raw_stderr)
    match = _TACH_VERSION_RE.search(raw_out)
    if match is None:
        return _TachVersionProbe(
            version=None,
            native_status="version_mismatch",
            reason="tach_version_unparseable",
            argv=version_argv,
            exit_code=0,
            stderr=stderr,
        )
    version = match.group(1)
    if version != LOCKED_TACH_VERSION:
        return _TachVersionProbe(
            version=version,
            native_status="version_mismatch",
            reason="tach_version_mismatch",
            argv=version_argv,
            exit_code=0,
            stderr=stderr,
        )
    return _TachVersionProbe(
        version=version,
        native_status="observed",
        reason=None,
        argv=version_argv,
        exit_code=0,
        stderr=stderr,
    )


def observe_tach_impact_graph(
    root: Path | str,
    tach_rel_path: str = "tach.toml",
    *,
    src_root: str = "src",
    tree: str | None = None,
    tests_dir: str = "tests",
    use_native_cli: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    runner: Callable[..., Any] | None = None,
    _materialized_root: Path | None = None,
) -> ImpactGraphObservation:
    """Observe Tach declared TOML + optional source-bound native ``tach map``.

    Always hashes exact raw bytes (never ``cat.stdout.encode("utf-8")``).
    When ``use_native_cli`` is enabled:
    - Requires the declared configuration to match locked Tach discovery in
      the actual native working directory.
    - Materializes immutable Git Trees via :func:`git_source.materialized_tree`
      when ``tree`` is supplied so native Tach observes the exact target Tree
      instead of the live checkout.
    - Probes actual Tach version, records raw stdout SHA-256 / exit / stderr,
      and fails closed (``status="native_tach_failed"``) on execution or output
      errors instead of silently downgrading to ``declared_toml``.
    """
    root_path = Path(root)
    rel = PurePosixPath(_normalized(tach_rel_path)).as_posix()
    raw_bytes: bytes | None = None
    if tree is not None:
        blob = git_source.run_git_bytes(root_path, "cat-file", "blob", f"{tree}:{rel}")
        if blob.returncode != 0:
            return ImpactGraphObservation(
                status="unavailable",
                modules=(),
                reverse={},
                tach_path=tach_rel_path,
                reason="tach_config_invalid",
                tree=tree,
                source_origin="git_odb_blob",
            )
        raw_bytes = blob.stdout
    else:
        observed = observe_bytes(
            root_path / tach_rel_path, ReadContract(max_bytes=MAX_CONFIG_BYTES)
        )
        if observed.status != "observed" or observed.raw is None:
            return ImpactGraphObservation(
                status="unavailable",
                modules=(),
                reverse={},
                tach_path=tach_rel_path,
                reason="tach_config_invalid",
                tree=None,
                source_origin=(
                    "worktree" if (root_path / ".git").exists() else "materialized_dir"
                ),
            )
        raw_bytes = observed.raw

    tach_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        text = raw_bytes.decode("utf-8")
        modules, declared_reverse, source_roots, exclude = parse_tach_config_text(
            text, config_path=rel
        )
    except (UnicodeError, SelectionError) as error:
        code = (
            error.code if isinstance(error, SelectionError) else "tach_config_invalid"
        )
        return ImpactGraphObservation(
            status="unavailable",
            modules=(),
            reverse={},
            tach_path=tach_rel_path,
            tach_sha256=tach_sha256,
            reason=code,
            tree=tree,
            source_origin="git_odb_blob" if tree is not None else "worktree",
        )

    merged_reverse: dict[str, list[str]] = {
        name: list(deps) for name, deps in declared_reverse.items()
    }
    file_reverse: dict[str, tuple[str, ...]] = {}
    status: Literal[
        "native_tach", "declared_toml", "native_tach_failed", "unavailable"
    ] = "declared_toml"
    native_status = "not_requested"
    reason: str | None = None
    tool_version: str | None = None
    native_argv: tuple[str, ...] = ()
    native_exit_code: int | None = None
    native_stdout_sha256: str | None = None
    native_stderr: str | None = None
    source_origin = (
        "git_odb_blob"
        if tree is not None
        else ("worktree" if (root_path / ".git").exists() else "materialized_dir")
    )
    live_scope = {
        "roots": source_roots or (src_root,),
        "tests_dir": tests_dir,
        "tach_path": rel,
        "exclude": exclude,
        "tach_sha256": tach_sha256,
    }
    live_snapshot = (
        _observe_live_source(root_path, **live_scope) if tree is None else None
    )

    if use_native_cli:
        if isinstance(tach_executable, str):
            cmd_prefix = (
                list(LOCKED_TACH_ARGV)
                if tach_executable == "tach"
                else [tach_executable]
            )
        else:
            cmd_prefix = list(tach_executable)

        def _invoke_in(run_cwd: Path) -> None:
            nonlocal file_reverse, status, native_status, reason, tool_version
            nonlocal native_argv, native_exit_code, native_stdout_sha256, native_stderr
            reason = native_checks.tach_config_discovery_error(run_cwd, rel, raw_bytes)
            if reason is not None:
                status = "native_tach_failed"
                native_status = "config_path_unsupported"
                return
            probe = _probe_tach_version(cmd_prefix, run_cwd, runner)
            if probe.native_status != "observed":
                status = "native_tach_failed"
                native_status = probe.native_status
                reason = probe.reason
                tool_version = probe.version
                native_argv = probe.argv
                native_exit_code = probe.exit_code
                native_stderr = probe.stderr
                return
            tool_version = probe.version
            argv = native_checks.tach_map_argv(cmd_prefix, rel)
            if argv is None:
                status = "native_tach_failed"
                native_status = "unavailable"
                reason = "tach_pyproject_runtime_unavailable"
                return
            native_argv = tuple(argv)
            try:
                if runner is not None:
                    res = runner(argv, run_cwd)
                else:
                    res = subprocess.run(
                        argv,
                        cwd=run_cwd,
                        capture_output=True,
                        check=False,
                    )
            except FileNotFoundError as error:
                status = "native_tach_failed"
                native_status = "unavailable"
                reason = "tach_cli_unavailable"
                native_stderr = str(error)[:1024] or None
                return
            except OSError as error:
                status = "native_tach_failed"
                native_status = "failed"
                reason = "tach_cli_error"
                native_stderr = str(error)[:1024] or None
                return
            native_exit_code = getattr(res, "returncode", None)
            raw_stdout = getattr(res, "stdout", b"") or b""
            if isinstance(raw_stdout, str):
                raw_stdout_bytes = raw_stdout.encode("utf-8", errors="surrogatepass")
            else:
                raw_stdout_bytes = bytes(raw_stdout)
            native_stdout_sha256 = (
                "sha256:" + hashlib.sha256(raw_stdout_bytes).hexdigest()
            )
            native_stderr = _trim_process_stderr(getattr(res, "stderr", b""))
            if native_exit_code == 0:
                try:
                    raw_stdout_text = raw_stdout_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    status = "native_tach_failed"
                    native_status = "invalid_output"
                    reason = "tach_map_output_not_utf8"
                    return
                parsed_map = _normalize_native_tach_map(raw_stdout_text)
                if parsed_map is not None:
                    file_reverse = parsed_map
                    effective_roots = source_roots or (src_root,)
                    for src_file, dep_files in parsed_map.items():
                        src_mod = module_for(
                            src_file, modules, src_root, source_roots=effective_roots
                        )
                        if src_mod is None:
                            continue
                        bucket = merged_reverse.setdefault(src_mod, [])
                        for dep_file in dep_files:
                            dep_mod = module_for(
                                dep_file,
                                modules,
                                src_root,
                                source_roots=effective_roots,
                            )
                            if (
                                dep_mod is not None
                                and dep_mod != src_mod
                                and dep_mod not in bucket
                            ):
                                bucket.append(dep_mod)
                    status = "native_tach"
                    native_status = "observed"
                else:
                    status = "native_tach_failed"
                    native_status = "invalid_output"
                    reason = "tach_map_output_invalid"
            elif (
                rel == "pyproject.toml"
                and native_exit_code == native_checks.TACH_CONFIG_EXIT
            ):
                status = "native_tach_failed"
                native_status = "config_parse_failed"
                reason = "tach_native_config_parse_failed"
            else:
                status = "native_tach_failed"
                native_status = "failed"
                reason = f"tach_map_exit_{native_exit_code}"

        if tree is not None:
            source_origin = "git_materialized_tree"
            try:
                if _materialized_root is not None:
                    _invoke_in(_materialized_root)
                else:
                    with git_source.materialized_tree(root_path, tree) as (
                        mat_dir,
                        _env,
                    ):
                        _invoke_in(mat_dir)
            except (git_source.GitSourceError, OSError) as error:
                status = "native_tach_failed"
                native_status = "materialization_failed"
                reason = "tach_tree_materialization_failed"
                native_stderr = str(error)[:1024]
        else:
            _invoke_in(root_path)
            if status == "native_tach" and (
                live_snapshot is None
                or _observe_live_source(root_path, **live_scope) != live_snapshot
            ):
                status = "native_tach_failed"
                native_status = "source_changed"
                reason = "tach_source_not_stable"
                live_snapshot = None
                file_reverse = {}
                merged_reverse = {
                    name: list(deps) for name, deps in declared_reverse.items()
                }

    if status == "native_tach_failed":
        live_snapshot = None
    frozen_reverse = {
        name: tuple(dict.fromkeys(deps))
        for name, deps in sorted(merged_reverse.items())
    }
    mod_digest = tach_graph_digest(modules, frozen_reverse)
    file_digest = (
        tach_file_graph_digest(file_reverse) if status == "native_tach" else None
    )
    eff_digest = (
        effective_tach_graph_digest(
            status=status,
            modules=modules,
            reverse=frozen_reverse,
            file_reverse=file_reverse,
            source_roots=source_roots,
            exclude=exclude,
            tach_sha256=tach_sha256,
            tool_version=tool_version,
        )
        if status in {"native_tach", "declared_toml"}
        else None
    )
    return ImpactGraphObservation(
        status=status,
        modules=modules,
        reverse=frozen_reverse,
        file_reverse=file_reverse,
        source_roots=source_roots,
        exclude=exclude,
        tach_path=tach_rel_path,
        tach_sha256=tach_sha256,
        module_graph_digest=mod_digest,
        file_graph_digest=file_digest,
        graph_digest=eff_digest,
        tool_version=tool_version,
        native_argv=native_argv,
        native_exit_code=native_exit_code,
        native_stdout_sha256=native_stdout_sha256,
        native_stderr=native_stderr,
        native_tach_status=native_status,
        reason=reason,
        tree=tree,
        source_origin=source_origin,
        source_content_id=live_snapshot[0] if live_snapshot else None,
        live_test_paths=live_snapshot[1] if live_snapshot else None,
    )


def _observe_live_source(
    root: Path,
    *,
    roots: Sequence[str] = (),
    tests_dir: str = "tests",
    tach_path: str = "tach.toml",
    exclude: Sequence[str] = (),
    tach_sha256: str | None = None,
) -> tuple[str, tuple[str, ...]] | None:
    """Bind a live graph and discoverable tests to one member observation."""
    root = root.resolve()
    test_root = _normalized(tests_dir).rstrip("/") or "."
    test_prefix = PurePosixPath(test_root)
    prefixes = {_normalized(item).rstrip("/") or "." for item in roots} | {test_root}
    if any(
        prefix != "." and not source_inventory.is_valid_logical_member_path(prefix)
        for prefix in prefixes
    ):
        return None
    excluded = tuple(_normalized(item).strip("/") for item in exclude if item)
    paths: set[str] = set()
    test_paths: set[str] = set()
    for prefix in prefixes:
        base = root / prefix
        if not base.resolve().is_relative_to(root):
            return None
        if base.is_file():
            paths.add(prefix)
            continue
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            rel = path.relative_to(root).as_posix()
            if PurePosixPath(rel).is_relative_to(test_prefix) and is_test_module(
                path, pytest=True
            ):
                test_paths.add(rel)
            elif any(rel == item or rel.startswith(item + "/") for item in excluded):
                continue
            paths.add(rel)
    tach_norm = PurePosixPath(_normalized(tach_path)).as_posix()
    for name in (tach_norm, "tach.toml", ".gitignore"):
        if (
            source_inventory.is_valid_logical_member_path(name)
            and (root / name).is_file()
        ):
            paths.add(name)
    if not paths:
        return None
    inventory = source_inventory.observe_members(
        root, paths, exclude_nested_git_dirs=True
    )
    if inventory.status != "complete":
        return None
    if tach_sha256 is not None and not any(
        member.path == tach_norm and member.sha256 == tach_sha256
        for member in inventory.members
    ):
        return None
    try:
        content_id = source_inventory.content_id(
            inventory, version=source_inventory.MEMBER_CONTENT_VERSION
        )
    except (OSError, ValueError):
        return None
    return (content_id, tuple(sorted(test_paths))) if content_id is not None else None


_USABLE_GRAPH_STATUSES = frozenset({"declared_toml", "native_tach"})


def _live_observation_matches(
    graph: ImpactGraphObservation, config: Config, root: Path
) -> bool:
    return (
        graph.tach_path == config.tach
        and graph.status in _USABLE_GRAPH_STATUSES
        and graph.source_content_id is not None
        and _observe_live_source(
            root,
            roots=graph.source_roots or (config.src_root,),
            tests_dir=config.tests_dir,
            tach_path=graph.tach_path,
            exclude=graph.exclude,
            tach_sha256=graph.tach_sha256,
        )
        == (graph.source_content_id, graph.live_test_paths)
    )


def graph_observation_matches(
    candidate: ImpactGraphObservation | None,
    supplied: ImpactGraphObservation | None,
) -> bool:
    """Whether ``candidate`` is the same usable observation as ``supplied``.

    A failed or missing new observation does not authorize an older success.
    Worktree observations (``tree is None``) also require the same content id.
    """
    if candidate is None or supplied is None:
        return False
    if supplied.status not in _USABLE_GRAPH_STATUSES:
        return False
    if (
        candidate.status != supplied.status
        or candidate.tach_path != supplied.tach_path
        or candidate.tach_sha256 != supplied.tach_sha256
        or candidate.graph_digest != supplied.graph_digest
        or candidate.tree != supplied.tree
    ):
        return False
    if candidate.tree is None:
        return bool(candidate.source_content_id) and (
            candidate.source_content_id == supplied.source_content_id
        )
    return True


def _is_ignored(path: str, config: Config) -> bool:
    return path in config.ignored_files or any(
        path.startswith(prefix) for prefix in config.ignored_prefixes
    )


def global_selection_input(path: str, config: Config) -> bool:
    return path in config.escalation_files or path.startswith(
        config.escalation_prefixes
    )


def test_python_files(
    root: Path, tests_dir: PurePosixPath, *, pytest: bool
) -> dict[str, bytes] | None:
    directory = root / tests_dir
    if not directory.is_dir() or directory.resolve() != directory:
        return None

    def raise_error(error: OSError) -> None:
        raise error

    files: dict[str, bytes] = {}
    if pytest:
        for parent in tests_dir.parents:
            conftest = parent / "conftest.py"
            try:
                files[conftest.as_posix()] = read_source_file(root, conftest)
            except FileNotFoundError:
                continue
    for parent, directories, names in directory.walk(on_error=raise_error):
        directories[:] = [
            name for name in directories if name not in {".git", ".venv", "__pycache__"}
        ]
        if any(
            (parent / name).is_symlink() or (parent / name).is_junction()
            for name in directories
        ):
            return None
        for name in names:
            path = parent / name
            if path.suffix != ".py":
                continue
            relative = path.relative_to(root)
            files[relative.as_posix()] = read_source_file(root, relative)
    return files


def declared_pytest_plugins(data: bytes) -> set[str] | None:
    """Read literal module registrations without importing candidate code."""
    tree = ast.parse(data)
    targets: set[ast.AST] = set()
    modules: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        elif isinstance(statement, ast.AnnAssign):
            target = statement.target
        else:
            continue
        if not isinstance(target, ast.Name) or target.id != "pytest_plugins":
            continue
        targets.add(target)
        spec = None if statement.value is None else ast.literal_eval(statement.value)
        if spec is None:
            continue
        if isinstance(spec, str):
            spec = spec.split(",") if spec else []
        if not isinstance(spec, (tuple, list)) or any(
            not isinstance(name, str)
            or not all(part.isidentifier() for part in name.split("."))
            for name in spec
        ):
            return None
        modules.update(spec)

    for node in ast.walk(tree):
        if (
            (
                isinstance(node, ast.Name)
                and node.id == "pytest_plugins"
                and node not in targets
            )
            or (
                isinstance(node, ast.alias)
                and (node.asname or node.name) == "pytest_plugins"
            )
            or (isinstance(node, ast.Attribute) and node.attr == "pytest_plugins")
            or (isinstance(node, ast.Constant) and node.value == "pytest_plugins")
        ):
            return None
    return modules


def pytest_setup_is_impacted(files: dict[str, bytes], impacted: set[str]) -> bool:
    """Keep coverage for conftest imports and declarations loaded during collection."""
    if any(
        os.path.normcase(PurePosixPath(path).name) == "conftest.py" for path in impacted
    ):
        return True
    modules: set[str] = set()
    for path, data in files.items():
        if b"pytest_plugins" not in data:
            continue
        try:
            names = declared_pytest_plugins(data)
        except (SyntaxError, ValueError):
            return True
        if names is None or (names and path in impacted):
            return True
        modules.update(names)
    # Pytest can prepend more directories while loading tests. Use all captured
    # paths compatible with the registration instead of choosing one import root.
    for name in modules:
        module = "/" + name.replace(".", "/")
        suffixes = (module + ".py", module + "/__init__.py")
        candidates = {path for path in files if ("/" + path).endswith(suffixes)}
        if not candidates or not impacted.isdisjoint(candidates):
            return True
    return False


def pytest_bound_pythonpath(pythonpath: str, checkout: Path, source: Path) -> str:
    paths: list[str] = []
    for path in pythonpath.split(os.pathsep) if pythonpath else ():
        member = Path(path)
        if member.is_absolute() and (resolved := member.resolve()).is_relative_to(
            checkout
        ):
            path = str(source / resolved.relative_to(checkout))
        paths.append(path)
    return os.pathsep.join(paths)


def rewrite_checkout_pythonpath(
    environment: dict[str, str], root: Path, checkout: Path, tree: str | None
) -> None:
    if checkout != root:
        for key in ("PYTHONPATH", "ECI_PYTEST_SESSION_PYTHONPATH"):
            if key in environment:
                environment[key] = pytest_bound_pythonpath(
                    environment[key], root, checkout
                )
    if tree:
        environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def host_pytest_targets(
    targets: Sequence[str],
    root: Path | str,
    tree: str | None,
    *,
    overlaid: bool,
    checkout: Path | str | None = None,
    base: Path | str | None = None,
    delivered_outputs: Sequence[str | Mapping[str, Any]] = (),
) -> tuple[list[str], tuple[TargetBinding, ...]]:
    actual_root = checkout if checkout is not None else root
    actual_lookup = (
        pytest_source_lookup(actual_root, None)
        if checkout is not None
        else pytest_source_lookup(root, tree)
    )
    if base is not None:
        base_lookup = pytest_source_lookup(base, None)
    elif tree:
        base_lookup = pytest_source_lookup(root, tree)
    else:
        base_lookup = actual_lookup
    live_lookup = pytest_source_lookup(root, None)
    intents = resolve_target_intents(
        targets,
        lookup=actual_lookup,
        declared_outputs=delivered_outputs,
    )
    bindings = bind_test_targets(
        intents,
        actual_lookup,
        base_lookup=base_lookup,
        live_lookup=live_lookup,
        bound_source=bool(tree),
        overlaid=overlaid,
        delivered_outputs=delivered_outputs,
    )
    return (
        pytest_target_arguments([(item.argument, item.is_module) for item in bindings]),
        bindings,
    )


def bind_pytest_checkout(
    modules: Sequence[str],
    *,
    root: Path | str,
    checkout: Path,
    tree: str | None,
    src_root: str,
    source_checkout: Path | str | None,
    overlaid: bool = False,
) -> tuple[list[str] | None, Path | None, bool | None, tuple[str, str] | None]:
    try:
        if tree and pytest_target_source_path(src_root) is None:
            raise SelectionError("pytest_target_source_mismatch")
        native_targets, _bindings = host_pytest_targets(
            modules,
            root,
            tree,
            overlaid=overlaid,
            checkout=checkout,
            base=checkout,
        )
    except SelectionError as error:
        return None, None, None, ("source_refusal", error.code)
    origin = Path(source_checkout or root).resolve()
    managed, contract_refusal = git_source.eci_source_contract(
        checkout, source_checkout=origin
    )
    if contract_refusal is not None:
        return None, None, None, ("tool_refusal", contract_refusal)
    return native_targets, origin, managed, None


def pytest_startup_paths(
    root: Path,
    candidate: Path,
    candidate_env: Mapping[str, str],
    tree: str | None,
    tests_dir: PurePosixPath,
    files: Mapping[str, bytes],
    src_root: str,
) -> set[str] | None:
    directories = {tests_dir}
    for path in map(PurePosixPath, files):
        if os.path.normcase(path.name) == "conftest.py" and path.parent.is_relative_to(
            tests_dir
        ):
            directories.add(path.parent)
    modules = tuple("./" + directory.as_posix() for directory in sorted(directories))
    environment = dict(candidate_env)
    rewrite_checkout_pythonpath(environment, root, candidate, tree)
    native_targets, origin, managed, refusal = bind_pytest_checkout(
        modules,
        root=root,
        checkout=candidate,
        tree=tree,
        src_root=src_root,
        source_checkout=root,
    )
    if refusal is not None or native_targets is None:
        return None
    arguments = ["-q"]
    if (candidate / "tests" / "_eci_pytest_scope.py").is_file():
        arguments.append("--full-suite")
    capture: dict[str, Any] = {}
    code = run_pytest(
        [*arguments, *native_targets],
        python=sys.executable,
        root=candidate,
        candidate_source=str((candidate / src_root).resolve()),
        environment=environment,
        lock_path=candidate / "uv.lock" if managed else None,
        source_checkout=origin,
        capture=capture,
        observe_plugins=True,
    )
    origins = capture.get("launch", {}).get("record", {}).get("startup_plugin_sources")
    if (
        code
        or not isinstance(origins, list)
        or any(not isinstance(path, str) or path not in files for path in origins)
    ):
        return None
    return set(origins)


def impacted_test_paths(
    root: Path,
    changes: git_source.ChangeSet,
    tests_dir: PurePosixPath,
    changed_paths: set[str],
    *,
    pytest: bool,
    src_root: str,
    _materialized_root: Path | None = None,
) -> set[str] | None:
    """Observe the reverse closure on the same Source used for selection."""
    if tests_dir.is_absolute() or ".." in tests_dir.parts:
        return None
    root = root.resolve()
    live = changes.snapshot == "worktree"
    try:
        with ExitStack() as stack:
            candidate = root
            candidate_env = dict(os.environ)
            tree = None if live else changes.execution_tree
            if not live:
                if tree is None:
                    return None
                if _materialized_root is not None:
                    candidate = _materialized_root.resolve()
                else:
                    candidate, candidate_env = stack.enter_context(
                        git_source.materialized_tree(
                            root, tree, head=changes.head_commit
                        )
                    )
                    candidate = candidate.resolve()
            files = test_python_files(candidate, tests_dir, pytest=pytest)
            if files is None or not changed_paths <= files.keys():
                return None

            directory = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="eci-test-imports-")
                )
            )
            for name, data in files.items():
                destination = directory / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            roots = list(dict.fromkeys([".", tests_dir.as_posix()]))
            (directory / "tach.toml").write_text(
                f"source_roots = {json.dumps(roots)}\n"
                "respect_gitignore = false\n"
                "ignore_type_checking_imports = false\n",
                encoding="utf-8",
            )
            observation = subprocess.run(
                [
                    "uvx",
                    "--offline",
                    "--from",
                    f"tach=={LOCKED_TACH_VERSION}",
                    "tach",
                    "map",
                    "--direction",
                    "dependents",
                ],
                cwd=directory,
                capture_output=True,
                check=False,
            )
            if observation.returncode != 0:
                return None
            mapping = json.loads(observation.stdout)
            startup_paths = (
                pytest_startup_paths(
                    root, candidate, candidate_env, tree, tests_dir, files, src_root
                )
                if pytest
                else set()
            )
            if startup_paths is None:
                return None
            if live and test_python_files(root, tests_dir, pytest=pytest) != files:
                return None
    except (OSError, ValueError):
        return None

    if not isinstance(mapping, dict):
        return None
    dependents: dict[str, set[str]] = {}
    for name, consumers in mapping.items():
        path = _normalized(name)
        if (
            path not in files
            or path in dependents
            or not isinstance(consumers, list)
            or any(not isinstance(item, str) for item in consumers)
        ):
            return None
        paths = {_normalized(item) for item in consumers}
        if not paths <= files.keys():
            return None
        dependents[path] = paths
    impacted = reverse_closure(
        changed_paths, {k: tuple(v) for k, v in dependents.items()}
    )
    if pytest and (
        not impacted.isdisjoint(startup_paths)
        or pytest_setup_is_impacted(files, impacted)
    ):
        return None
    # Pytest prepends the parent of the outermost package (or the test's own
    # directory). Tach only models the checkout and configured test roots.
    for path in impacted:
        for parent in PurePosixPath(path).parents:
            if parent == tests_dir:
                break
            if (
                not parent.name.isidentifier()
                or (parent / "__init__.py").as_posix() not in files
            ):
                return None
    return impacted


def _rules_for(path: str, config: Config):
    exact = [rule for rule in config.non_code_rules if rule.exact == path]
    if exact:
        return exact
    return [
        rule
        for rule in config.non_code_rules
        if rule.prefix is not None and path.startswith(rule.prefix)
    ]


def resolve_impact(
    changes: git_source.ChangeSet,
    config: Config,
    *,
    root: Path | str,
    graph: ImpactGraphObservation
    | tuple[Sequence[str], Mapping[str, Sequence[str]]]
    | None = None,
    source_lookup: Callable[[str], str | None] | None = None,
    tree_member_paths: Collection[str] | None = None,
    tree_in_odb: bool = False,
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    _materialized_root: Path | None = None,
    _observed_graph: ImpactGraphObservation | None = None,
) -> ImpactResolution:
    """Resolve impacted modules, files and test targets using one Tach graph observation."""
    root_path = Path(root)
    obs_graph: ImpactGraphObservation | None
    exec_tree = getattr(changes, "execution_tree", None)

    if isinstance(graph, ImpactGraphObservation) and (
        graph.status not in _USABLE_GRAPH_STATUSES
        or (
            graph is _observed_graph
            and graph.tach_path == config.tach
            and (not use_native_tach or graph.status == "native_tach")
        )
    ):
        obs_graph = graph
    else:
        obs_graph = None

    def _graph_matches(
        candidate: ImpactGraphObservation, expected_tree: str | None
    ) -> bool:
        if candidate.tach_path != config.tach or candidate.tree != expected_tree:
            return False
        if candidate.status not in _USABLE_GRAPH_STATUSES or (
            use_native_tach and candidate.status != "native_tach"
        ):
            return False
        return expected_tree is not None or _live_observation_matches(
            candidate, config, root_path
        )

    if obs_graph is not None:
        pass
    elif tree_in_odb and exec_tree:
        if isinstance(graph, ImpactGraphObservation) and _graph_matches(
            graph, exec_tree
        ):
            obs_graph = graph
        else:
            obs_graph = observe_tach_impact_graph(
                root_path,
                config.tach,
                src_root=config.src_root,
                tree=exec_tree,
                tests_dir=config.tests_dir,
                use_native_cli=use_native_tach,
                tach_executable=tach_executable,
                runner=tach_runner,
                _materialized_root=_materialized_root,
            )
    elif isinstance(graph, ImpactGraphObservation) and _graph_matches(graph, None):
        obs_graph = graph
    elif isinstance(graph, tuple) and len(graph) == 2 and not use_native_tach:
        mods = tuple(graph[0])
        rev = {str(k): tuple(v) for k, v in graph[1].items()}
        mod_digest = tach_graph_digest(mods, rev)
        obs_graph = ImpactGraphObservation(
            status="declared_toml",
            modules=mods,
            reverse=rev,
            tach_path=config.tach,
            module_graph_digest=mod_digest,
            graph_digest=mod_digest,
        )
    else:
        obs_graph = observe_tach_impact_graph(
            root_path,
            config.tach,
            src_root=config.src_root,
            tree=None,
            tests_dir=config.tests_dir,
            use_native_cli=use_native_tach,
            tach_executable=tach_executable,
            runner=tach_runner,
        )

    if obs_graph.status in {"unavailable", "native_tach_failed"}:
        return ImpactResolution(
            changed_modules=(),
            impacted_modules=(),
            impacted_files=(),
            unmapped_paths=(),
            direct_test_targets=(),
            rule_targets={},
            missing_module_tests=(),
            selected_tests=(),
            reasons={},
            escalation_reason=(
                f"Tach input unavailable: {obs_graph.reason or 'tach_config_invalid'}"
                if obs_graph.status == "unavailable"
                else f"Native Tach impact graph failed: {obs_graph.reason or 'tach_map_failed'}"
            ),
            graph=obs_graph,
        )

    deleted_set = set(getattr(changes, "deleted_paths", ()))
    deleted_resolved = bool(getattr(changes, "deleted_paths_resolved", False))
    effective_roots = obs_graph.source_roots or (config.src_root,)
    tests_dir_norm = _normalized(config.tests_dir)
    native_active = obs_graph.status == "native_tach"
    # Tach's reverse map omits keys with no dependents. A path appearing as
    # a dependent still participated in the native graph.
    native_files = set(obs_graph.file_reverse)
    native_files.update(
        path for dependents in obs_graph.file_reverse.values() for path in dependents
    )
    selected: set[str] = set()
    reasons: dict[str, list[str]] = {}
    changed_modules: set[str] = set()
    changed_files: set[str] = set()
    native_helper_files: set[str] = set()
    unmapped: list[str] = []
    direct_tests: list[str] = []
    rule_targets: dict[str, list[str]] = {}

    def _is_direct_test_path(rel_path: str) -> bool:
        norm = _normalized(rel_path)
        p = PurePosixPath(norm)
        return p.is_relative_to(tests_dir_norm) and is_test_module(
            p, pytest=source_lookup is not None
        )

    def add_configured(target: str, reason: str) -> None:
        resolved = (
            configured_pytest_target(target, source_lookup)
            if source_lookup is not None
            else target
        )
        selected.add(resolved)
        reasons.setdefault(resolved, []).append(reason)

    for path in changes.paths:
        if _is_ignored(path, config):
            continue
        norm_path = _normalized(path)
        rules = _rules_for(path, config)
        if rules:
            for rule in rules:
                for test in rule.tests:
                    add_configured(test, rule.reason)
                    rule_targets.setdefault(path, []).append(test)
        if _is_direct_test_path(path):
            if deleted_resolved:
                is_deleted_test = path in deleted_set
            elif path in deleted_set:
                is_deleted_test = True
            elif tree_in_odb and tree_member_paths is not None:
                is_deleted_test = path not in tree_member_paths
            else:
                is_deleted_test = (
                    True
                    if os.name == "nt" and "\\" in path
                    else not (root_path / path).is_file()
                )
            if is_deleted_test:
                return ImpactResolution(
                    changed_modules=tuple(sorted(changed_modules)),
                    impacted_modules=(),
                    impacted_files=(),
                    unmapped_paths=(),
                    direct_test_targets=tuple(sorted(direct_tests)),
                    rule_targets={k: tuple(v) for k, v in rule_targets.items()},
                    missing_module_tests=(),
                    selected_tests=(),
                    reasons={},
                    escalation_reason=f"Test file deleted or renamed: {path}",
                    graph=obs_graph,
                )
            target = discovered_test_target(PurePosixPath(path), source_lookup)
            selected.add(target)
            direct_tests.append(target)
            reasons.setdefault(target, []).append(
                f"Direct test file modification: {path}"
            )
            # When native Tach map tracks imports of this test file, also
            # traverse its reverse dependents rather than dropping them.
            # A native graph that never observed this test file cannot prove
            # its import closure; escalate instead of treating the file alone
            # as a complete impact decision.
            requires_native_test_graph = native_active or (
                tests_dir_norm in effective_roots and not rules
            )
            if norm_path in native_files:
                changed_files.add(norm_path)
            elif requires_native_test_graph:
                return ImpactResolution(
                    changed_modules=tuple(sorted(changed_modules)),
                    impacted_modules=(),
                    impacted_files=(),
                    unmapped_paths=(path,),
                    direct_test_targets=tuple(sorted(direct_tests)),
                    rule_targets={k: tuple(v) for k, v in rule_targets.items()},
                    missing_module_tests=(),
                    selected_tests=(),
                    reasons={
                        "all": [
                            f"Native Tach graph does not cover test imports: {path}"
                        ]
                    },
                    escalation_reason=(
                        f"Native Tach graph does not cover test imports: {path}"
                    ),
                    graph=obs_graph,
                )
            continue
        if rules:
            # Preserve exact/non-code/fixture rule targets, while still
            # traversing real Python dependents when native Tach map observes
            # dependents of a Python source file matching a rule.
            if native_active and norm_path.endswith(".py"):
                if norm_path in obs_graph.file_reverse:
                    changed_files.add(norm_path)
                rule_mod = module_for(
                    path,
                    obs_graph.modules,
                    config.src_root,
                    source_roots=effective_roots,
                )
                if rule_mod is not None:
                    changed_modules.add(rule_mod)
            continue
        mod = module_for(
            path,
            obs_graph.modules,
            config.src_root,
            source_roots=effective_roots,
        )
        if mod:
            changed_modules.add(mod)
            changed_files.add(norm_path)
        elif (
            native_active
            and norm_path.endswith(".py")
            and norm_path in obs_graph.file_reverse
            and PurePosixPath(norm_path).is_relative_to(tests_dir_norm)
        ):
            changed_files.add(norm_path)
            native_helper_files.add(norm_path)
        else:
            unmapped.append(path)

    if unmapped:
        return ImpactResolution(
            changed_modules=tuple(sorted(changed_modules)),
            impacted_modules=(),
            impacted_files=(),
            unmapped_paths=tuple(unmapped),
            direct_test_targets=tuple(sorted(direct_tests)),
            rule_targets={k: tuple(v) for k, v in rule_targets.items()},
            missing_module_tests=(),
            selected_tests=(),
            reasons={"all": [f"Unmapped: {path}" for path in unmapped]},
            escalation_reason=f"Unknown or unmapped path changed: {', '.join(unmapped)}",
            graph=obs_graph,
        )

    impacted_modules_set = (
        reverse_closure(changed_modules, obs_graph.reverse)
        if changed_modules
        else set()
    )
    impacted_files_set = (
        reverse_closure(changed_files, obs_graph.file_reverse)
        if changed_files and obs_graph.file_reverse
        else set(changed_files)
    )
    uncovered_dependents: list[str] = []
    if obs_graph.file_reverse and impacted_files_set:
        for dep_file in sorted(impacted_files_set):
            if _is_ignored(dep_file, config):
                continue
            if _is_direct_test_path(dep_file):
                dep_target = discovered_test_target(
                    PurePosixPath(dep_file), source_lookup
                )
                if dep_target not in selected:
                    selected.add(dep_target)
                if dep_file not in changed_files:
                    reasons.setdefault(dep_target, []).append(
                        f"Impacted test via native Tach graph: {dep_file}"
                    )
                continue
            dep_mod = module_for(
                dep_file,
                obs_graph.modules,
                config.src_root,
                source_roots=effective_roots,
            )
            if dep_mod is not None:
                impacted_modules_set.add(dep_mod)
            elif dep_file in native_helper_files:
                continue
            elif dep_file not in changed_files and not _rules_for(dep_file, config):
                uncovered_dependents.append(dep_file)

    # Non-test helper under tests_dir must actually reach at least one covered
    # dependent test/module via native Tach; otherwise escalate conservatively.
    if native_helper_files:
        for helper_path in sorted(native_helper_files):
            helper_deps = reverse_closure({helper_path}, obs_graph.file_reverse) - {
                helper_path
            }
            if not helper_deps:
                uncovered_dependents.append(helper_path)

    if uncovered_dependents:
        return ImpactResolution(
            changed_modules=tuple(sorted(changed_modules)),
            impacted_modules=tuple(sorted(impacted_modules_set)),
            impacted_files=tuple(sorted(impacted_files_set)),
            unmapped_paths=tuple(uncovered_dependents),
            direct_test_targets=tuple(sorted(direct_tests)),
            rule_targets={k: tuple(v) for k, v in rule_targets.items()},
            missing_module_tests=(),
            selected_tests=(),
            reasons={
                "all": [
                    f"Uncovered native Tach dependent: {p}"
                    for p in uncovered_dependents
                ]
            },
            escalation_reason=(
                "Native Tach dependent lacks module/test coverage: "
                f"{', '.join(uncovered_dependents)}"
            ),
            graph=obs_graph,
        )

    missing_module_tests: list[str] = []
    if impacted_modules_set:
        if config.strict_modules:
            missing_module_tests = sorted(
                mod for mod in impacted_modules_set if mod not in config.module_tests
            )
            if missing_module_tests:
                return ImpactResolution(
                    changed_modules=tuple(sorted(changed_modules)),
                    impacted_modules=tuple(sorted(impacted_modules_set)),
                    impacted_files=tuple(sorted(impacted_files_set)),
                    unmapped_paths=(),
                    direct_test_targets=tuple(sorted(direct_tests)),
                    rule_targets={k: tuple(v) for k, v in rule_targets.items()},
                    missing_module_tests=tuple(missing_module_tests),
                    selected_tests=(),
                    reasons={},
                    escalation_reason=(
                        "Python module(s) lack registered test mappings: "
                        f"{', '.join(missing_module_tests)}"
                    ),
                    graph=obs_graph,
                )
        for mod in sorted(impacted_modules_set):
            for test in config.module_tests.get(mod, ()):
                add_configured(test, f"Impacted by Python module: {mod}")

    return ImpactResolution(
        changed_modules=tuple(sorted(changed_modules)),
        impacted_modules=tuple(sorted(impacted_modules_set)),
        impacted_files=tuple(sorted(impacted_files_set)),
        unmapped_paths=(),
        direct_test_targets=tuple(sorted(direct_tests)),
        rule_targets={k: tuple(v) for k, v in rule_targets.items()},
        missing_module_tests=tuple(missing_module_tests),
        selected_tests=tuple(sorted(selected)),
        reasons=reasons,
        escalation_reason=None,
        graph=obs_graph,
    )


# ---------------------------------------------------------------------------
# IP05.C1: Check Scope, EffectiveProfile Parser, RefDecision & Selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    changeset: git_source.ChangeSet
    tests: tuple[str, ...]
    checks: tuple[str, ...]
    status: str
    escalated: bool
    escalation_reason: str | None = None
    reasons: dict[str, list[str]] = field(default_factory=dict)
    prerequisites: frozenset[str] = frozenset()
    full_tests: bool = False
    per_ref: tuple[dict[str, Any], ...] = ()
    base_prerequisites: frozenset[str] | None = None
    tree_observations: tuple[git_source.GitMembers, ...] = field(
        default=(), repr=False, compare=False
    )
    impact_graph: ImpactGraphObservation | None = field(
        default=None, repr=False, compare=False
    )
    resolved_all_tests: tuple[str, ...] | None = field(
        default=None, repr=False, compare=False
    )
    per_ref_selections: tuple[Selection, ...] = field(
        default=(), repr=False, compare=False
    )
    config_digest: str | None = field(default=None, repr=False, compare=False)


def plan_consumer_config(config: Config) -> dict[str, Any]:
    """Project the configuration read by Plan consumers and independent replay."""
    return {
        "framework": config.framework,
        "tests_dir": config.tests_dir,
        "src_root": config.src_root,
        "coverage_required": config.coverage_required,
        "code_prefixes": list(config.check_scope.code_prefixes),
        "source_prefixes": list(config.check_scope.source_prefixes),
        "weaver_prefixes": {
            "weaver_semantic_conventions": list(config.check_scope.weaver_prefixes)
        },
    }


def selection_config_digest(config: Config) -> str:
    """Canonical digest of normalized Selection Config for reuse identity."""
    return _canon_digest(normalize_config(config))


def aggregate_selection_from_per_ref(
    changes: git_source.ChangeSet,
    config: Config,
    per_ref_entries: Sequence[Mapping[str, Any]],
    *,
    per_ref_selections: Sequence[Selection] = (),
    tree_observations: Sequence[git_source.GitMembers] = (),
) -> Selection:
    """Derive one aggregate Selection strictly from finalized per-ref decisions."""
    merged_tests = tuple(
        sorted(
            {
                str(t)
                for entry in per_ref_entries
                for t in (entry.get("tests") or ())
                if isinstance(t, str)
            }
        )
    )
    merged_prereqs = frozenset(
        str(p)
        for entry in per_ref_entries
        if entry.get("status") != "blocked"
        for p in (entry.get("prerequisites") or ())
        if isinstance(p, str)
    )
    merged_base_prereqs = (
        frozenset(
            p
            for r in per_ref_selections
            if r.status != "blocked"
            for p in (
                r.prerequisites
                if r.base_prerequisites is None
                else r.base_prerequisites
            )
        )
        if per_ref_selections
        else merged_prereqs
    )
    any_escalated = any(
        bool(entry.get("escalated")) or entry.get("status") == "blocked"
        for entry in per_ref_entries
    )
    non_delete = [e for e in per_ref_entries if e.get("ref_action") != "delete"]
    all_full = bool(non_delete) and all(
        bool(entry.get("full_tests")) for entry in non_delete
    )
    esc_reasons: list[str] = []
    for entry in per_ref_entries:
        reason = entry.get("escalation_reason")
        if isinstance(reason, str) and reason and reason not in esc_reasons:
            esc_reasons.append(reason)
        if entry.get("status") == "blocked":
            binding_status = (entry.get("config_source_binding") or {}).get("status")
            block_msg = (
                "per_ref_source_unverifiable"
                if binding_status == "unverifiable"
                else "config_source_mismatch"
            )
            if block_msg not in esc_reasons:
                esc_reasons.append(block_msg)
    esc_reason = "; ".join(esc_reasons) if esc_reasons else None
    merged_reasons: dict[str, list[str]] = {}
    for entry in per_ref_entries:
        for k, items in (entry.get("reasons") or {}).items():
            bucket = merged_reasons.setdefault(str(k), [])
            for item in items or ():
                if item not in bucket:
                    bucket.append(item)
    if any_escalated:
        agg_status = "escalated"
    elif merged_tests:
        agg_status = "targeted"
    elif per_ref_entries and all(
        entry.get("status") == "not_applicable" for entry in per_ref_entries
    ):
        agg_status = "not_applicable"
    elif any(entry.get("status") == "no_tests" for entry in per_ref_entries):
        agg_status = "no_tests"
    else:
        agg_status = "no_changes"

    non_delete_graphs = [
        r.impact_graph
        for r in per_ref_selections
        if getattr(r.changeset, "ref_action", None) != "delete"
        and r.impact_graph is not None
    ]
    shared_graph: ImpactGraphObservation | None = None
    if non_delete_graphs and len(non_delete_graphs) == len(non_delete):
        identities = {
            (g.tree, g.tach_path, g.tach_sha256, g.status, g.graph_digest)
            for g in non_delete_graphs
        }
        if len(identities) == 1:
            shared_graph = non_delete_graphs[0]

    return Selection(
        changeset=changes,
        tests=merged_tests,
        checks=config.checks,
        status=agg_status,
        escalated=any_escalated,
        escalation_reason=esc_reason,
        reasons=merged_reasons,
        prerequisites=merged_prereqs,
        full_tests=all_full,
        per_ref=tuple(dict(e) for e in per_ref_entries),
        base_prerequisites=merged_base_prereqs,
        tree_observations=tuple(tree_observations),
        impact_graph=shared_graph,
        per_ref_selections=tuple(per_ref_selections),
        config_digest=selection_config_digest(config),
    )


@dataclass(frozen=True, slots=True)
class RefDecision:
    """Single authoritative evaluation of one Ref (selection + check scope + DAG)."""

    index: int
    source_ref: str | None
    changeset: git_source.ChangeSet
    selection: Selection
    check_scope: tuple[dict[str, Any], ...]
    active_checks: frozenset[str]
    active_edges: tuple[dict[str, Any], ...]
    effective_prerequisites: frozenset[str]
    config_source_binding: dict[str, Any] | None = None
    source_snapshot_ref: dict[str, Any] | None = None
    tree_observation: git_source.GitMembers | None = None
    entry: dict[str, Any] | None = None


def _resolve_policy_input(root, config, path, *, model_type, binder, default_name):
    if path is None and isinstance(config, (str, Path)):
        path = config
    model = config if isinstance(config, model_type) else None
    if path is None:
        if not (Path(root) / default_name).is_file():
            return model, None
        path = default_name
    bound = binder(path, model, root=root)
    return bound.model, bound


def resolve_hygiene_input(
    root: Path | str,
    config: Config,
    *,
    hygiene_config=None,
    hygiene_config_path=None,
):
    model, bound = _resolve_policy_input(
        root,
        hygiene_config,
        hygiene_config_path,
        model_type=hygiene.Config,
        binder=hygiene.bind_config,
        default_name="ci-hygiene.toml",
    )
    return (model if model is not None else fallback_hygiene_config(config)), bound


def resolve_sources_input(
    root: Path | str,
    *,
    sources_config=None,
    sources_config_path=None,
):
    return _resolve_policy_input(
        root,
        sources_config,
        sources_config_path,
        model_type=sources.Config,
        binder=sources.bind_config,
        default_name="ci-sources.toml",
    )


def source_check_applicability(
    changes: Any,
    config: Any,
    *,
    sources_config=None,
    sources_identity=None,
) -> dict[str, Any]:
    """Single authoritative applicability rule for the ``source`` check."""
    is_delete = getattr(changes, "ref_action", None) == "delete"
    if is_delete:
        return {
            "name": "source",
            "status": "not_applicable",
            "inputs": [],
            "reason": "remote_ref_deleted",
        }
    if not changes.complete:
        return {
            "name": "source",
            "status": "unknown",
            "inputs": [],
            "reason": "git input is incomplete; full applicability unknown",
        }
    paths = list(changes.paths)
    source_prefixes = list(config.check_scope.source_prefixes)
    exact_source_files = {"ci-sources.toml"}
    if sources_config is not None:
        for item in sources_config.acquired_roots:
            prefix = _normalized(item).rstrip("/") + "/"
            if prefix not in source_prefixes:
                source_prefixes.append(prefix)
        exact_source_files.add(_normalized(sources_config.manifest))
    if isinstance(sources_identity, dict):
        if sources_identity.get("path"):
            exact_source_files.add(_normalized(str(sources_identity["path"])))
        normalized = sources_identity.get("normalized")
        if isinstance(normalized, dict):
            for item in normalized.get("acquired_roots") or ():
                if isinstance(item, str) and item.strip():
                    prefix = _normalized(item.strip()).rstrip("/") + "/"
                    if prefix not in source_prefixes:
                        source_prefixes.append(prefix)
            manifest = normalized.get("manifest")
            if isinstance(manifest, str) and manifest.strip():
                exact_source_files.add(_normalized(manifest.strip()))
    source_inputs = [
        path
        for path in paths
        if path in exact_source_files or path.startswith(tuple(source_prefixes))
    ]
    return {
        "name": "source",
        "status": "selected" if source_inputs else "not_applicable",
        "inputs": source_inputs,
        "reason": "source inputs changed" if source_inputs else "no source changes",
    }


def _workflow_rule_slice(config: Config, name: str):
    wf = config.workflow_checks
    enabled = name in config.checks
    eff = config.effective_profile_policy
    if name == "actionlint":
        return (
            enabled,
            tuple(config.check_scope.workflow_prefixes),
            wf.actionlint_config,
            eff,
        )
    if name == "workflow_shellcheck":
        return (
            enabled,
            tuple(config.check_scope.workflow_prefixes),
            wf.actionlint_config,
            bool(wf.shellcheck_inline),
            eff,
        )
    if name == "zizmor":
        return (
            enabled,
            tuple(config.check_scope.workflow_prefixes),
            wf.zizmor_config,
            wf.zizmor_persona,
            bool(wf.zizmor_offline),
            eff,
        )
    return (
        enabled,
        tuple(config.check_scope.shell_prefixes),
        wf.shellcheck_config,
        eff,
    )


def _workflow_config_triggers(
    changes: Any,
    config: Config,
    repo_root: Path,
    paths: Sequence[str],
    *,
    config_path=None,
    effective_profile_changed: bool = False,
) -> dict[str, bool]:
    if effective_profile_changed:
        return {name: True for name in WORKFLOW_SCRIPT_CHECK_NAMES}
    sel_rel = "ci-selection.toml"
    if config_path is not None:
        cfg_p = Path(config_path)
        if cfg_p.is_absolute():
            try:
                sel_rel = _normalized(
                    cfg_p.resolve().relative_to(repo_root.resolve()).as_posix()
                )
            except ValueError:
                sel_rel = _normalized(str(config_path))
        else:
            sel_rel = _normalized(str(config_path))
    if sel_rel not in paths:
        return {name: False for name in WORKFLOW_SCRIPT_CHECK_NAMES}
    base_cfg = None
    if getattr(changes, "base_commit", None):
        res = git_source.run_git_bytes(
            repo_root, "show", f"{changes.base_commit}:{sel_rel}"
        )
        if res.returncode == 0:
            try:
                base_cfg = parse_config_bytes(res.stdout)
            except SelectionError:
                base_cfg = None
    if base_cfg is None:
        return {name: True for name in WORKFLOW_SCRIPT_CHECK_NAMES}
    return {
        name: _workflow_rule_slice(config, name) != _workflow_rule_slice(base_cfg, name)
        for name in WORKFLOW_SCRIPT_CHECK_NAMES
    }


def effective_profile_rel_path(
    profile_or_path: Any, root: Path | str | None
) -> str | None:
    """Return the repo-relative logical path of an EffectiveProfile, or None."""
    if root is None or profile_or_path is None:
        return None
    if (
        isinstance(profile_or_path, Mapping)
        and profile_or_path.get("policy_scope") == "event_external"
    ):
        return None
    raw_path = (
        profile_or_path.get("path")
        if isinstance(profile_or_path, Mapping)
        else profile_or_path
    )
    if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
        return None
    text = str(raw_path)
    try:
        loc = binding.ConfigLocation.resolve(text, root=root)
    except (OSError, ValueError):
        return None
    if loc.policy_scope != "repo_target_tree":
        return None
    norm = _normalized(loc.stored_path)
    return norm if source_inventory.is_valid_logical_member_path(norm) else None


def match_per_ref_profile_event(
    profile: Mapping[str, Any],
    ref: Mapping[str, Any],
    *,
    error_type: type[ValueError] = SelectionError,
) -> None:
    """Validate that a per-Ref EffectiveProfile covers the target push ref/action."""
    if profile.get("context") != "push":
        raise error_type("effective_profile_event_mismatch")
    ref_action = ref.get("ref_action") or "update"
    if profile.get("action") not in {ref_action, "multi"}:
        raise error_type("effective_profile_event_mismatch")
    target_ref = ref.get("remote_ref") or ref.get("local_ref")
    if not isinstance(target_ref, str) or not target_ref:
        raise error_type("effective_profile_event_mismatch")
    declared_targets = profile.get("targets")
    if declared_targets is not None:
        if not isinstance(declared_targets, list) or any(
            not isinstance(t, str) or not t for t in declared_targets
        ):
            raise error_type("effective_profile_scope_missing")
        allowed_targets = set(declared_targets)
    else:
        raw_target = profile.get("target")
        allowed_targets = (
            {raw_target} if isinstance(raw_target, str) and raw_target else set()
        )
    if not _target_matches(target_ref, allowed_targets):
        raise error_type("effective_profile_event_mismatch")


def observe_effective_profile_for_tree(
    root: Path | str,
    tree: str,
    rel_path: str,
    *,
    git: Mapping[str, Any] | None = None,
    ref: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = SelectionError,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read and decode one repo-local EffectiveProfile directly from a Git target tree."""
    repo_root = Path(root)
    norm = _normalized(rel_path)
    if not source_inventory.is_valid_logical_member_path(norm):
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": rel_path,
            "reason": "effective_profile_invalid",
        }
    entry_probe = git_source.run_git_text(repo_root, "ls-tree", "-z", tree, "--", norm)
    if entry_probe.returncode != 0 or not entry_probe.stdout:
        return None, {
            "status": "missing",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "reason": "effective_profile_missing",
        }
    header = entry_probe.stdout.split("\0", 1)[0].split("\t", 1)[0].split()
    if len(header) < 2 or header[0] == "120000" or header[1] != "blob":
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "reason": "effective_profile_invalid",
        }
    res = git_source.run_git_bytes(repo_root, "show", f"{tree}:{norm}")
    if res.returncode != 0 or len(res.stdout) > MAX_CONFIG_BYTES:
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "reason": "effective_profile_invalid",
        }
    raw_sha = hashlib.sha256(res.stdout).hexdigest()
    try:
        decoded = decode_effective_profile(
            norm, res.stdout, git=git, error_type=error_type
        )
        if ref is not None and git is None:
            match_per_ref_profile_event(decoded, ref, error_type=error_type)
    except ValueError as err:
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "sha256": raw_sha,
            "reason": getattr(err, "code", None) or "effective_profile_invalid",
        }
    return decoded, {
        "status": "verified",
        "policy_scope": "repo_target_tree",
        "path": norm,
        "sha256": raw_sha,
        "profile_sha256": decoded["profile_sha256"],
        "profile_ref": dict(decoded["profile_ref"]),
        "profile_revision": decoded["profile_revision"],
        "approval_source": decoded["approval_source"],
    }


def observe_effective_profile_in_dir(
    mat_dir: Path | str,
    rel_path: str,
    *,
    git: Mapping[str, Any] | None = None,
    ref: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = SelectionError,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read and decode one repo-local EffectiveProfile inside a verified materialized dir."""
    norm = _normalized(rel_path)
    if not source_inventory.is_valid_logical_member_path(norm):
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": rel_path,
            "reason": "effective_profile_invalid",
        }
    loc = binding.ConfigLocation.resolve(norm, root=mat_dir)
    if loc.policy_scope != "repo_target_tree":
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "reason": "effective_profile_invalid",
        }
    try:
        raw = binding.read_config_bytes(
            loc.path, limit=MAX_CONFIG_BYTES, error_type=SelectionError
        )
    except SelectionError as err:
        return None, {
            "status": "missing" if err.code == "config_missing" else "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "reason": (
                "effective_profile_missing"
                if err.code == "config_missing"
                else "effective_profile_invalid"
            ),
        }
    raw_sha = hashlib.sha256(raw).hexdigest()
    try:
        decoded = decode_effective_profile(norm, raw, git=git, error_type=error_type)
        if ref is not None and git is None:
            match_per_ref_profile_event(decoded, ref, error_type=error_type)
    except ValueError as err:
        return None, {
            "status": "invalid",
            "policy_scope": "repo_target_tree",
            "path": norm,
            "sha256": raw_sha,
            "reason": getattr(err, "code", None) or "effective_profile_invalid",
        }
    return decoded, {
        "status": "verified",
        "policy_scope": "repo_target_tree",
        "path": norm,
        "sha256": raw_sha,
        "profile_sha256": decoded["profile_sha256"],
        "profile_ref": dict(decoded["profile_ref"]),
        "profile_revision": decoded["profile_revision"],
        "approval_source": decoded["approval_source"],
    }


def observe_effective_profile_for_delete_ref(
    root: Path | str,
    rel_path: str,
    ref: Mapping[str, Any],
    *,
    error_type: type[ValueError] = SelectionError,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read, decode, and event-validate a repo-local EffectiveProfile on disk for a deleted Ref."""
    decoded, info = observe_effective_profile_in_dir(
        root, rel_path, ref=ref, error_type=error_type
    )
    return decoded, {**info, "binding_source": "ref_deleted_disk"}


def workflow_config_digests_from_tree(
    root: Path | str,
    tree: str,
    workflow_checks: Any = None,
    *,
    tree_observation: git_source.GitMembers | None = None,
    admitted_external_configs: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Observe repo-owned workflow/shell/zizmor config bytes directly from a Git tree.

    Event-external config paths (outside the repo root) are separated and
    delegated to ``workflow_analysis.workflow_config_digests`` so external
    authority admission and refusal guards remain unchanged.
    """
    repo_root = Path(root)
    actionlint_config = (
        str(getattr(workflow_checks, "actionlint_config", "") or "")
        if workflow_checks is not None
        else ""
    )
    shellcheck_config = (
        str(getattr(workflow_checks, "shellcheck_config", "") or "")
        if workflow_checks is not None
        else ""
    )
    zizmor_config = (
        str(getattr(workflow_checks, "zizmor_config", "") or "")
        if workflow_checks is not None
        else ""
    )
    obs = tree_observation
    members_by_path: dict[str, git_source.GitMember] = {}
    if obs is not None and obs.status == "complete":
        for member in obs.members:
            decoded = member.path
            if decoded is not None:
                members_by_path[decoded] = member

    candidates: set[str] = set()
    if actionlint_config:
        candidates.add(actionlint_config)
    else:
        for default_path in sorted(workflow_analysis.WORKFLOW_CONFIG_FILES):
            if obs is not None and obs.status == "complete":
                if default_path in members_by_path:
                    candidates.add(default_path)
            else:
                probe = git_source.run_git_text(
                    repo_root, "cat-file", "-e", f"{tree}:{default_path}"
                )
                if probe.returncode == 0:
                    candidates.add(default_path)
    if shellcheck_config:
        candidates.add(shellcheck_config)
    if zizmor_config:
        candidates.add(zizmor_config)

    digests: dict[str, dict[str, Any]] = {}
    external_paths: set[str] = set()
    for rel_path in sorted(candidates):
        p_norm = rel_path.replace("\\", "/")
        while p_norm.startswith("./"):
            p_norm = p_norm[2:]
        is_abs = (
            Path(rel_path).is_absolute()
            or p_norm.startswith("/")
            or bool(re.match(r"^[A-Za-z]:", rel_path))
        )
        if (
            is_abs
            or ".." in PurePosixPath(p_norm).parts
            or not source_inventory.is_valid_logical_member_path(p_norm)
        ):
            external_paths.add(rel_path)
            continue
        if obs is not None and obs.status == "complete":
            member = members_by_path.get(p_norm)
            if member is None:
                digests[rel_path] = {
                    "path": rel_path,
                    "status": "missing",
                    "reason": "workflow_config_missing",
                }
                continue
            if member.mode == "120000" or member.kind != "blob":
                digests[rel_path] = {
                    "path": rel_path,
                    "status": "unverified",
                    "reason": "workflow_config_unreadable",
                }
                continue
        else:
            entry_probe = git_source.run_git_text(
                repo_root, "ls-tree", "-z", tree, "--", p_norm
            )
            if entry_probe.returncode != 0 or not entry_probe.stdout:
                digests[rel_path] = {
                    "path": rel_path,
                    "status": "missing",
                    "reason": "workflow_config_missing",
                }
                continue
            header = entry_probe.stdout.split("\0", 1)[0].split("\t", 1)[0].split()
            if len(header) < 2 or header[0] == "120000" or header[1] != "blob":
                digests[rel_path] = {
                    "path": rel_path,
                    "status": "unverified",
                    "reason": "workflow_config_unreadable",
                }
                continue
        res = git_source.run_git_bytes(repo_root, "show", f"{tree}:{p_norm}")
        if res.returncode != 0:
            digests[rel_path] = {
                "path": rel_path,
                "status": "missing",
                "reason": "workflow_config_missing",
            }
            continue
        if len(res.stdout) > MAX_CONFIG_BYTES:
            digests[rel_path] = {
                "path": rel_path,
                "status": "unverified",
                "reason": "workflow_config_unreadable",
            }
            continue
        digests[rel_path] = {
            "path": rel_path,
            "status": "verified",
            "policy_scope": "repo_target_tree",
            "sha256": hashlib.sha256(res.stdout).hexdigest(),
        }
    if external_paths:
        disk_digests = workflow_analysis.workflow_config_digests(
            repo_root,
            workflow_checks,
            admitted_external_configs=admitted_external_configs,
        )
        for rel_path in sorted(external_paths):
            if rel_path in disk_digests:
                entry = disk_digests[rel_path]
                if entry.get("policy_scope") == "repo_target_tree":
                    digests[rel_path] = {
                        "path": rel_path,
                        "status": "outside_root",
                        "sha256": None,
                        "reason": "workflow_config_outside_root",
                    }
                else:
                    digests[rel_path] = entry
    return digests


def effective_workflow_rule_refs_for_tree(
    selection_rule_ref: dict[str, Any] | None,
    selection_config: Any,
    *,
    root: Path | str | None = None,
    tree: str | None = None,
    file_digests: Mapping[str, Any] | None = None,
    tree_observation: git_source.GitMembers | None = None,
    admitted_external_configs: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute effective workflow rule_refs bound to ``tree`` (when ODB available) or ``root``."""
    if not isinstance(selection_rule_ref, dict) or selection_config is None:
        return {}
    effective_digests: dict[str, Any] | None = None
    if tree and root is not None and git_source.resolve_git_dir(Path(root)) is not None:
        effective_digests = workflow_config_digests_from_tree(
            root,
            tree,
            getattr(selection_config, "workflow_checks", None),
            tree_observation=tree_observation,
            admitted_external_configs=admitted_external_configs,
        )
    elif file_digests is not None:
        effective_digests = dict(file_digests)
    return workflow_analysis.effective_workflow_rule_refs(
        selection_rule_ref,
        selection_config,
        root=Path(root) if root is not None else None,
        file_digests=effective_digests,
        admitted_external_configs=admitted_external_configs,
    )


def _discover_tree_workflow_script_files(
    obs: git_source.GitMembers,
    wf_prefixes: tuple[str, ...],
    sh_prefixes: tuple[str, ...],
) -> tuple[list[str], dict[str, str], list[str], dict[str, str]]:
    workflows: list[str] = []
    wf_problems: dict[str, str] = {}
    shells: list[str] = []
    sh_problems: dict[str, str] = {}
    for member in obs.members:
        rel = member.path
        if rel is None:
            continue
        is_symlink = member.mode == "120000" or member.kind != "blob"
        if workflow_analysis.is_workflow_file(rel, wf_prefixes):
            if is_symlink:
                wf_problems[rel] = "workflow_target_unreadable"
            else:
                workflows.append(rel)
        if workflow_analysis.is_shell_file(rel, sh_prefixes):
            if is_symlink:
                sh_problems[rel] = "workflow_target_unreadable"
            else:
                shells.append(rel)
    return sorted(workflows), wf_problems, sorted(shells), sh_problems


def workflow_script_check_scopes(
    changes: Any,
    config: Config,
    root: Path | str,
    *,
    config_path=None,
    full: bool = False,
    effective_profile_changed: bool = False,
    tree_observation: git_source.GitMembers | None = None,
) -> list[dict[str, Any]]:
    """Per-check applicability for actionlint, shellcheck, workflow_shellcheck and zizmor."""
    scopes: list[dict[str, Any]] = []
    is_delete = getattr(changes, "ref_action", None) == "delete"
    paths = list(changes.paths)
    wf_prefixes = config.check_scope.workflow_prefixes
    sh_prefixes = config.check_scope.shell_prefixes
    wf_cfg = config.workflow_checks
    repo_root = Path(root)
    repo_workflows: list[str] | None = None
    repo_shells: list[str] = []
    triggers: dict[str, bool] = {}
    changed_wf: list[str] = []
    changed_sh: list[str] = []
    al_cfg_changed = False
    sc_cfg_changed = False
    zz_cfg_changed = False
    cfg_problems: dict[str, str] = {}
    for name in config.checks:
        if name not in WORKFLOW_SCRIPT_CHECK_NAMES:
            continue
        if is_delete:
            scopes.append(
                {
                    "name": name,
                    "status": "not_applicable",
                    "inputs": [],
                    "reason": "remote_ref_deleted",
                }
            )
            continue
        if not changes.complete:
            scopes.append(
                {
                    "name": name,
                    "status": "unknown",
                    "inputs": [],
                    "reason": "git input is incomplete; full applicability unknown",
                }
            )
            continue
        if repo_workflows is None:
            workflow_problems: dict[str, str] = {}
            shell_problems: dict[str, str] = {}
            target_tree = getattr(changes, "execution_tree", None)
            use_tree = bool(target_tree) and (
                (tree_observation is not None and tree_observation.status == "complete")
                or git_source.resolve_git_dir(repo_root) is not None
            )
            obs = (
                tree_observation
                if (
                    tree_observation is not None
                    and tree_observation.status == "complete"
                )
                else (
                    observe_tree_members(repo_root, target_tree)
                    if use_tree and isinstance(target_tree, str)
                    else None
                )
            )
            if (
                use_tree
                and isinstance(target_tree, str)
                and obs is not None
                and obs.status == "complete"
            ):
                tree_digests = workflow_config_digests_from_tree(
                    repo_root,
                    target_tree,
                    wf_cfg,
                    tree_observation=obs,
                )
                cfg_problems = workflow_analysis.workflow_config_problems(
                    config, file_digests=tree_digests
                )
                wf_found, workflow_problems, sh_found, shell_problems = (
                    _discover_tree_workflow_script_files(obs, wf_prefixes, sh_prefixes)
                )
                repo_workflows = wf_found + list(workflow_problems)
                repo_shells = sh_found + list(shell_problems)
            else:
                cfg_problems = workflow_analysis.workflow_config_problems(
                    config, root=repo_root
                )
                repo_workflows = workflow_analysis.discover_workflow_files(
                    repo_root, wf_prefixes, problems=workflow_problems
                ) + list(workflow_problems)
                repo_shells = workflow_analysis.discover_shell_files(
                    repo_root, sh_prefixes, problems=shell_problems
                ) + list(shell_problems)
            triggers = _workflow_config_triggers(
                changes,
                config,
                repo_root,
                paths,
                config_path=config_path,
                effective_profile_changed=effective_profile_changed,
            )
            changed_wf = [
                p
                for p in paths
                if (
                    workflow_analysis.is_workflow_file(p, wf_prefixes)
                    or p in workflow_problems
                )
                and p not in changes.deleted_paths
            ]
            changed_sh = [
                p
                for p in paths
                if (
                    workflow_analysis.is_shell_file(p, sh_prefixes)
                    or p in shell_problems
                )
                and p not in changes.deleted_paths
            ]
            al_cfg_changed = any(
                workflow_analysis.is_workflow_config(p, wf_cfg.actionlint_config)
                for p in paths
            )
            sc_cfg_changed = any(
                workflow_analysis.is_shellcheck_config(p, wf_cfg.shellcheck_config)
                for p in paths
            )
            zz_cfg_changed = any(
                workflow_analysis.is_zizmor_config(p, wf_cfg.zizmor_config)
                for p in paths
            )
        if name in cfg_problems:
            scopes.append(
                {
                    "name": name,
                    "status": "unknown",
                    "inputs": [],
                    "reason": cfg_problems[name],
                }
            )
            continue
        if name == "actionlint":
            scan_all = bool(full or al_cfg_changed or triggers["actionlint"])
            wf_inputs = sorted(
                set(changed_wf) | (set(repo_workflows) if scan_all else set())
            )
            if wf_inputs:
                scopes.append(
                    {
                        "name": name,
                        "status": "selected",
                        "inputs": wf_inputs,
                        "reason": (
                            "workflow files changed"
                            if changed_wf
                            else "workflow config or rules changed"
                        ),
                    }
                )
            else:
                scopes.append(
                    {
                        "name": name,
                        "status": "not_applicable",
                        "inputs": [],
                        "reason": (
                            "no_workflow_changes"
                            if repo_workflows
                            else "no_workflow_files"
                        ),
                    }
                )
        elif name == "workflow_shellcheck":
            if not wf_cfg.shellcheck_inline:
                scopes.append(
                    {
                        "name": name,
                        "status": "not_applicable",
                        "inputs": [],
                        "reason": "shellcheck_inline_disabled",
                    }
                )
            else:
                scan_all = bool(
                    full or al_cfg_changed or triggers["workflow_shellcheck"]
                )
                inline_inputs = sorted(
                    set(changed_wf) | (set(repo_workflows) if scan_all else set())
                )
                if inline_inputs:
                    scopes.append(
                        {
                            "name": name,
                            "status": "selected",
                            "inputs": inline_inputs,
                            "reason": (
                                "workflow files changed"
                                if changed_wf
                                else "workflow inline shellcheck rules changed"
                            ),
                        }
                    )
                else:
                    scopes.append(
                        {
                            "name": name,
                            "status": "not_applicable",
                            "inputs": [],
                            "reason": (
                                "no_workflow_changes"
                                if repo_workflows
                                else "no_workflow_files"
                            ),
                        }
                    )
        elif name == "zizmor":
            scan_all = bool(full or zz_cfg_changed or triggers["zizmor"])
            zz_inputs = sorted(
                set(changed_wf) | (set(repo_workflows) if scan_all else set())
            )
            if zz_inputs:
                scopes.append(
                    {
                        "name": name,
                        "status": "selected",
                        "inputs": zz_inputs,
                        "reason": (
                            "workflow security inputs changed"
                            if changed_wf
                            else "zizmor config or rules changed"
                        ),
                    }
                )
            else:
                scopes.append(
                    {
                        "name": name,
                        "status": "not_applicable",
                        "inputs": [],
                        "reason": (
                            "no_workflow_changes"
                            if repo_workflows
                            else "no_workflow_files"
                        ),
                    }
                )
        else:
            scan_all = bool(full or sc_cfg_changed or triggers["shellcheck"])
            sh_inputs = sorted(
                set(changed_sh) | (set(repo_shells) if scan_all else set())
            )
            if sh_inputs:
                scopes.append(
                    {
                        "name": name,
                        "status": "selected",
                        "inputs": sh_inputs,
                        "reason": (
                            "shell files changed"
                            if changed_sh
                            else "shellcheck config or rules changed"
                        ),
                    }
                )
            else:
                scopes.append(
                    {
                        "name": name,
                        "status": "not_applicable",
                        "inputs": [],
                        "reason": "no_shell_changes"
                        if repo_shells
                        else "no_shell_files",
                    }
                )
    return scopes


def non_test_check_scopes(
    changes: Any,
    config: Config,
    root: Path | str,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    config_path=None,
    full: bool = False,
    effective_profile_changed: bool = False,
    tree_observation: git_source.GitMembers | None = None,
) -> list[dict[str, Any]]:
    if hygiene_config is None:
        hygiene_config, _ = resolve_hygiene_input(root, config)
    if sources_config is None and sources_identity is None:
        sources_config, bound_sources = resolve_sources_input(root)
        sources_identity = bound_sources.identity if bound_sources is not None else None
    hygiene_scopes = hygiene.check_applicability(
        changes,
        hygiene_config,
        root=root,
        full=False,
        code_prefixes=config.check_scope.code_prefixes,
    )
    is_delete = getattr(changes, "ref_action", None) == "delete"
    paths = list(changes.paths)
    scopes = [hygiene_scopes[name] for name in hygiene.effective_checks(hygiene_config)]
    scopes.append(
        source_check_applicability(
            changes,
            config,
            sources_config=sources_config,
            sources_identity=sources_identity,
        )
    )
    weaver_inputs = [
        path for path in paths if path.startswith(config.check_scope.weaver_prefixes)
    ]
    for name in config.checks:
        if name not in {"weaver_registry", "weaver_live", "weaver_terminal"}:
            continue
        if is_delete:
            scopes.append(
                {
                    "name": name,
                    "status": "not_applicable",
                    "inputs": [],
                    "reason": "remote_ref_deleted",
                }
            )
            continue
        if not changes.complete:
            scopes.append(
                {
                    "name": name,
                    "status": "unknown",
                    "inputs": [],
                    "reason": "git input is incomplete; full applicability unknown",
                }
            )
            continue
        if name == "weaver_terminal":
            scopes.append(
                {
                    "name": name,
                    "status": "not_applicable",
                    "inputs": [],
                    "reason": "requires post-completion plan",
                }
            )
            continue
        scopes.append(
            {
                "name": name,
                "status": "selected" if weaver_inputs else "not_applicable",
                "inputs": weaver_inputs,
                "reason": (
                    "Weaver inputs changed"
                    if weaver_inputs
                    else "no Weaver input changes"
                ),
            }
        )
    scopes.extend(
        workflow_script_check_scopes(
            changes,
            config,
            root,
            config_path=config_path,
            full=full,
            effective_profile_changed=effective_profile_changed,
            tree_observation=tree_observation,
        )
    )
    return scopes


def check_scope(
    selection_result: Selection,
    config: Config,
    root: Path | str,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    config_path=None,
    full: bool = False,
    effective_profile_changed: bool = False,
    tree_observation: git_source.GitMembers | None = None,
) -> list[dict[str, Any]]:
    changes = selection_result.changeset
    is_delete = getattr(changes, "ref_action", None) == "delete"
    if is_delete:
        test_entry = {
            "name": config.framework,
            "status": "not_applicable",
            "inputs": [],
            "reason": "remote_ref_deleted",
        }
    else:
        test_entry = {
            "name": config.framework,
            "status": selection_result.status,
            "inputs": list(selection_result.tests),
            "reason": selection_result.escalation_reason,
        }
    obs = tree_observation or (
        selection_result.tree_observations[0]
        if selection_result.tree_observations
        else None
    )
    return [
        test_entry,
        *non_test_check_scopes(
            changes,
            config,
            root,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            config_path=config_path,
            full=full,
            effective_profile_changed=effective_profile_changed,
            tree_observation=obs,
        ),
    ]


def _active_check_names(
    changes: Any,
    config: Config,
    root: Path | str,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    full: bool = False,
) -> set[str]:
    return {
        item["name"]
        for item in non_test_check_scopes(
            changes,
            config,
            root,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            full=full,
        )
        if item.get("status") in {"selected", "unknown"}
    }


def _escalated(
    changeset: git_source.ChangeSet,
    config: Config,
    tests: tuple[str, ...],
    reason: str,
    reasons: dict[str, list[str]] | None = None,
    *,
    full_tests: bool = False,
    root: Path | str | None = None,
    tree_observations: tuple[git_source.GitMembers, ...] = (),
    impact_graph: ImpactGraphObservation | None = None,
) -> Selection:
    base_prereqs = frozenset(config.prerequisites)
    activated = set(base_prereqs)
    if config.dependency_edges and root is not None:
        active_checks = _active_check_names(changeset, config, root, full=full_tests)
        _, activated = dependency_contract.activate_edges(
            config.dependency_edges,
            tests,
            active_checks,
            base_prereqs,
            configured_prerequisites=config.prerequisites,
        )
    return Selection(
        changeset=changeset,
        tests=tests,
        checks=config.checks,
        status="escalated",
        escalated=True,
        escalation_reason=reason,
        reasons=reasons or {"all": [reason]},
        prerequisites=frozenset(activated),
        full_tests=full_tests,
        base_prerequisites=base_prereqs,
        tree_observations=tuple(tree_observations),
        impact_graph=impact_graph,
        resolved_all_tests=tests,
        config_digest=selection_config_digest(config),
    )


def select(
    changes: git_source.ChangeSet,
    config: Config,
    *,
    root: Path | str,
    full: bool = False,
    tach_graph: ImpactGraphObservation
    | tuple[Sequence[str], Mapping[str, Sequence[str]]]
    | None = None,
    all_tests: Sequence[str] | None = None,
    tree_observation: git_source.GitMembers | None = None,
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    _preview_dependencies: bool = True,
    _materialized_root: Path | None = None,
    _observed_graph: ImpactGraphObservation | None = None,
    _impacted_test_paths_observer: Callable[..., set[str] | None] | None = None,
) -> Selection:
    """Select tests for one change set; unknown coverage escalates, never passes."""
    if getattr(changes, "source_refusal", None):
        raise SelectionError(str(changes.source_refusal))
    root_path = Path(root)
    preview_root = root_path if _preview_dependencies else None
    cfg_digest = selection_config_digest(config)
    if getattr(changes, "snapshot", None) == "multi" and getattr(
        changes, "references", ()
    ):
        ref_sels: list[Selection] = []
        per_ref_entries: list[dict[str, Any]] = []
        seen_obs: dict[str, git_source.GitMembers] = {}
        seen_graphs: dict[str, ImpactGraphObservation] = {}
        for index, ref in enumerate(changes.references):
            if not isinstance(ref, dict):
                continue
            ref_cs = git_source.ref_changeset(root_path, ref)
            ref_tree = ref.get("tree")
            ref_graph: Any = None
            if ref_tree and ref_tree in seen_graphs:
                ref_graph = seen_graphs[ref_tree]
            elif (
                isinstance(tach_graph, ImpactGraphObservation)
                and tach_graph.tree == ref_tree
                and tach_graph.tach_path == config.tach
                and (not use_native_tach or tach_graph.status == "native_tach")
            ) or (isinstance(tach_graph, tuple) and not use_native_tach):
                ref_graph = tach_graph
            ref_sel = select(
                ref_cs,
                config,
                root=root_path,
                full=full,
                tach_graph=ref_graph,
                all_tests=all_tests,
                tree_observation=seen_obs.get(ref_tree) if ref_tree else None,
                use_native_tach=use_native_tach,
                tach_executable=tach_executable,
                tach_runner=tach_runner,
                _preview_dependencies=_preview_dependencies,
                _impacted_test_paths_observer=_impacted_test_paths_observer,
            )
            for obs in ref_sel.tree_observations:
                if obs.status == "complete" and obs.locator.tree:
                    seen_obs.setdefault(obs.locator.tree, obs)
            if (
                ref_tree
                and ref_sel.impact_graph is not None
                and ref_sel.impact_graph.tree == ref_tree
                and ref_sel.impact_graph.status in {"native_tach", "declared_toml"}
            ):
                seen_graphs.setdefault(ref_tree, ref_sel.impact_graph)
            ref_sels.append(ref_sel)
            source_label = (
                ref.get("source_ref")
                or ref.get("remote_ref")
                or ref.get("local_ref")
                or ref.get("after")
            )
            per_ref_entries.append(
                {
                    "index": index,
                    "source_ref": source_label,
                    "remote_ref": ref.get("remote_ref"),
                    "local_ref": ref.get("local_ref"),
                    "baseline_ref": ref.get("baseline_ref"),
                    "before": ref.get("before"),
                    "after": ref.get("after"),
                    "tree": ref.get("tree"),
                    "ref_action": ref.get("ref_action"),
                    "status": ref_sel.status,
                    "tests": list(ref_sel.tests),
                    "checks": list(ref_sel.checks),
                    "prerequisites": sorted(ref_sel.prerequisites),
                    "escalated": ref_sel.escalated,
                    "escalation_reason": ref_sel.escalation_reason,
                    "full_tests": ref_sel.full_tests,
                    "reasons": {k: list(v) for k, v in sorted(ref_sel.reasons.items())},
                }
            )
        return aggregate_selection_from_per_ref(
            changes,
            config,
            per_ref_entries,
            per_ref_selections=ref_sels,
            tree_observations=tuple(seen_obs.values()),
        )

    if getattr(changes, "ref_action", None) == "delete":
        return Selection(
            changeset=changes,
            tests=(),
            checks=config.checks,
            status="not_applicable",
            escalated=False,
            reasons={"skipped": ["remote_ref_deleted"]},
            base_prerequisites=frozenset(),
            config_digest=cfg_digest,
        )
    if (
        changes.snapshot == "index"
        and changes.complete
        and not config.commit.select_tests
        and not full
    ):
        return Selection(
            changeset=changes,
            tests=(),
            checks=config.checks,
            status="no_tests",
            escalated=False,
            reasons={"skipped": ["Test selection is disabled by the commit policy"]},
            base_prerequisites=frozenset(),
            config_digest=cfg_digest,
        )
    if (
        changes.snapshot == "push"
        and changes.complete
        and not config.push.select_tests
        and not full
    ):
        return Selection(
            changeset=changes,
            tests=(),
            checks=config.checks,
            status="no_tests",
            escalated=False,
            reasons={"skipped": ["Test selection is disabled by the push policy"]},
            base_prerequisites=frozenset(),
            config_digest=cfg_digest,
        )

    exec_tree = getattr(changes, "execution_tree", None)
    tree_obs: git_source.GitMembers | None = None
    if exec_tree:
        if tree_observation is not None and tree_observation.locator.tree == exec_tree:
            tree_obs = tree_observation
        else:
            tree_obs = observe_tree_members(root_path, exec_tree)
    tree_in_odb = tree_obs is not None and tree_obs.status == "complete"
    obs_bundle: tuple[git_source.GitMembers, ...] = (
        (tree_obs,) if tree_obs is not None and tree_obs.status == "complete" else ()
    )
    if (
        exec_tree
        and not tree_in_odb
        and (
            (
                tree_obs is not None
                and (
                    tree_obs.status == "partial"
                    or tree_obs.reason == "git_members_unreadable"
                )
            )
            or git_source.run_git_text(
                root_path, "cat-file", "-e", f"{exec_tree}^{{tree}}"
            ).returncode
            == 0
        )
    ):
        raise SelectionError("pytest_target_tree_unavailable")

    source_lookup = (
        (
            pytest_source_lookup_from_members(tree_obs)
            if tree_in_odb
            else pytest_source_lookup(root_path, None)
        )
        if config.framework == "pytest"
        else None
    )
    tree_member_paths: set[str] | None = None
    resolved_all_tests: tuple[str, ...] | None = None
    if tree_in_odb and tree_obs is not None:
        tree_tests = tree_test_modules_from_members(
            tree_obs, config.tests_dir, source_lookup
        )
        if tree_tests is None:
            raise SelectionError("pytest_target_tree_unavailable")
        resolved_all_tests = tree_tests
        tree_member_paths = set()
        for entry in tree_obs.members:
            if entry.mode == "040000":
                continue
            try:
                tree_member_paths.add(entry.path)
            except UnicodeError:
                continue
    elif all_tests is not None:
        resolved_all_tests = tuple(all_tests)

    def test_inventory(graph=None):
        if resolved_all_tests is not None:
            return resolved_all_tests
        if graph is not None and graph.live_test_paths is not None:
            return tuple(
                sorted(
                    discovered_test_target(PurePosixPath(path), source_lookup)
                    for path in graph.live_test_paths
                    if is_test_module(
                        PurePosixPath(path), pytest=source_lookup is not None
                    )
                )
            )
        return test_modules(root_path, config.tests_dir, source_lookup)

    if full:
        return _escalated(
            changes,
            config,
            test_inventory(),
            "Explicitly requested full suite",
            full_tests=True,
            root=preview_root,
            tree_observations=obs_bundle,
        )
    if not changes.complete:
        return _escalated(
            changes,
            config,
            test_inventory(),
            f"Git input could not be resolved: {changes.error}",
            root=preview_root,
            tree_observations=obs_bundle,
        )
    paths = list(changes.paths)
    if not paths:
        return Selection(
            changeset=changes,
            tests=(),
            checks=config.checks,
            status="no_changes",
            escalated=False,
            reasons={"skipped": ["No changed files detected"]},
            tree_observations=obs_bundle,
            resolved_all_tests=test_inventory(),
            config_digest=cfg_digest,
        )
    for path in paths:
        if global_selection_input(path, config):
            return _escalated(
                changes,
                config,
                test_inventory(),
                f"Global configuration modified: {path}",
                root=preview_root,
                tree_observations=obs_bundle,
            )
    impact = None
    if any(not _is_ignored(path, config) for path in paths):
        impact = resolve_impact(
            changes,
            config,
            root=root_path,
            graph=tach_graph,
            source_lookup=source_lookup,
            tree_member_paths=tree_member_paths,
            tree_in_odb=tree_in_odb,
            use_native_tach=use_native_tach,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            _materialized_root=_materialized_root,
            _observed_graph=_observed_graph,
        )
    if impact is not None and impact.escalation_reason is not None:
        return _escalated(
            changes,
            config,
            test_inventory(impact.graph),
            impact.escalation_reason,
            impact.reasons or None,
            root=preview_root,
            tree_observations=obs_bundle,
            impact_graph=impact.graph,
        )

    ordered = impact.selected_tests if impact is not None else ()
    graph = impact.graph if impact is not None else None
    if config.verify_test_dependencies:
        tests_dir = PurePosixPath(_normalized(config.tests_dir))
        test_inputs = {
            path
            for path in paths
            if PurePosixPath(path).is_relative_to(tests_dir)
            and path.endswith(".py")
            and not _is_ignored(path, config)
        }
        if test_inputs:
            is_pytest = source_lookup is not None
            observer = _impacted_test_paths_observer or impacted_test_paths
            if observer is impacted_test_paths:
                observed = impacted_test_paths(
                    root_path,
                    changes,
                    tests_dir,
                    test_inputs,
                    pytest=is_pytest,
                    src_root=config.src_root,
                    _materialized_root=_materialized_root,
                )
            else:
                observed = observer(
                    root_path,
                    changes,
                    tests_dir,
                    test_inputs,
                    pytest=is_pytest,
                    src_root=config.src_root,
                )
            native_scope = None
            if observed is None:
                reason = "Test dependency coverage unavailable for the candidate Source"
                if is_pytest:
                    native_scope = pytest_target_source_path(config.tests_dir)
            elif global_inputs := sorted(
                path for path in observed if global_selection_input(path, config)
            ):
                reason = (
                    "Shared test dependents reach global inputs: "
                    f"{', '.join(global_inputs)}"
                )
                if is_pytest:
                    native_scope = pytest_target_source_path(config.tests_dir)
            else:
                impacted_tests = {
                    discovered_test_target(PurePosixPath(path), source_lookup)
                    for path in observed
                    if is_test_module(PurePosixPath(path), pytest=is_pytest)
                }
                missing = sorted(impacted_tests - set(ordered))
                reason = (
                    "Shared test dependents outside the selected targets: "
                    + ", ".join(missing)
                    if missing
                    else None
                )
            if reason:
                return _escalated(
                    changes,
                    config,
                    ("./" + native_scope,)
                    if native_scope is not None
                    else test_inventory(graph),
                    reason,
                    full_tests=native_scope is not None,
                    root=preview_root,
                    tree_observations=obs_bundle,
                    impact_graph=graph,
                )
    base_prereqs = match_base_prerequisites(
        config, ordered, source_lookup=source_lookup
    )
    prerequisites = set(base_prereqs)
    if _preview_dependencies and config.dependency_edges:
        active_checks = _active_check_names(changes, config, root_path)
        _, prerequisites = dependency_contract.activate_edges(
            config.dependency_edges,
            ordered,
            active_checks,
            base_prereqs,
            configured_prerequisites=config.prerequisites,
        )
    return Selection(
        changeset=changes,
        tests=ordered,
        checks=config.checks,
        status="targeted" if ordered else "no_tests",
        escalated=False,
        reasons=impact.reasons if impact is not None else {},
        prerequisites=frozenset(prerequisites),
        base_prerequisites=base_prereqs,
        tree_observations=obs_bundle,
        impact_graph=graph,
        resolved_all_tests=test_inventory(graph),
        config_digest=cfg_digest,
    )


def match_base_prerequisites(
    config: Config,
    selected_tests: Collection[str],
    *,
    escalated: bool = False,
    full_tests: bool = False,
    source_lookup: Callable[[str], str | None] | None = None,
) -> frozenset[str]:
    """Pure prerequisite matching shared by producer selection and independent replay."""
    if not config.prerequisites:
        return frozenset()
    if escalated or full_tests:
        return frozenset(config.prerequisites)
    selected = set(selected_tests)
    if not selected:
        return frozenset()
    if source_lookup is not None:
        identities = {pytest_target_identity(test, source_lookup) for test in selected}
        return frozenset(
            name
            for name, tests in config.prerequisites.items()
            if any(
                pytest_targets_overlap(
                    chosen,
                    pytest_target_identity(test, source_lookup, configured=True),
                )
                for test in tests
                for chosen in identities
            )
        )
    return frozenset(
        name
        for name, tests in config.prerequisites.items()
        if selected.intersection(tests)
    )


def _selection_matches_inputs(
    candidate: Selection,
    *,
    changes: git_source.ChangeSet,
    config: Config,
    full: bool,
    tach_graph: ImpactGraphObservation
    | tuple[Sequence[str], Mapping[str, Sequence[str]]]
    | None = None,
    all_tests: Sequence[str] | None = None,
    use_native_tach: bool = False,
) -> bool:
    """Return True only when ``candidate`` was produced from the exact same final inputs."""
    expected_cfg_digest = selection_config_digest(config)
    # Require a concrete config digest on both sides. Soft-matching on checks
    # alone when config_digest is missing is insufficient final-input identity.
    if (
        candidate.config_digest is None
        or candidate.config_digest != expected_cfg_digest
    ):
        return False
    prev = candidate.changeset
    if (
        prev.snapshot != changes.snapshot
        or prev.base_ref != changes.base_ref
        or prev.head_ref != changes.head_ref
        or prev.base_commit != changes.base_commit
        or prev.base_tree != changes.base_tree
        or prev.base_tip != changes.base_tip
        or prev.head_commit != changes.head_commit
        or prev.raw_before != changes.raw_before
        or prev.raw_after != changes.raw_after
        or prev.tree != changes.tree
        or prev.index_tree != changes.index_tree
        or prev.merge_tree != changes.merge_tree
        or prev.execution_tree != changes.execution_tree
        or prev.worktree_dirty != changes.worktree_dirty
        or prev.ref_action != changes.ref_action
        or prev.object_type != changes.object_type
        or prev.force_push != changes.force_push
        or prev.baseline_status != changes.baseline_status
        or prev.paths != changes.paths
        or prev.deleted_paths != changes.deleted_paths
        or prev.deleted_paths_resolved != changes.deleted_paths_resolved
        or prev.non_check_obligations != changes.non_check_obligations
        or prev.complete != changes.complete
        or prev.error != changes.error
    ):
        return False
    if bool(candidate.full_tests) != bool(full):
        return False
    targeted_auto = (
        not full and candidate.status == "targeted" and bool(candidate.tests)
    )
    if isinstance(tach_graph, ImpactGraphObservation):
        # A new failed observation is an input. It must not be dropped so an
        # older successful Selection can match.
        if tach_graph.status not in _USABLE_GRAPH_STATUSES:
            return False
        if not graph_observation_matches(candidate.impact_graph, tach_graph):
            return False
    elif use_native_tach:
        graph_status = candidate.impact_graph.status if candidate.impact_graph else None
        if graph_status == "declared_toml" or (
            targeted_auto and graph_status != "native_tach"
        ):
            return False
    if all_tests is not None:
        if candidate.resolved_all_tests is None:
            if targeted_auto:
                return False
        elif tuple(all_tests) != candidate.resolved_all_tests:
            return False
    return True


def evaluate_scope(
    changes: git_source.ChangeSet,
    config: Config,
    root: Path | str,
    *,
    selection_result: Selection | None = None,
    explicit_selection: Selection | None = None,
    full: bool | None = None,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    config_path=None,
    effective_profile_changed: bool = False,
    tach_graph: ImpactGraphObservation
    | tuple[Sequence[str], Mapping[str, Sequence[str]]]
    | None = None,
    all_tests: Sequence[str] | None = None,
    tree_observation: git_source.GitMembers | None = None,
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    _materialized_root: Path | None = None,
) -> RefDecision:
    """Evaluate one authoritative :class:`RefDecision` (selection, check scope & DAG).

    Reuses ``selection_result`` ONLY when its producer-recorded config digest,
    changeset, run mode, graph and test inventory match. A Selection without
    ``config_digest`` is an explicit caller target list (``explicit_selection``),
    not an automatic decision whose identity can be filled in afterwards.
    """
    basis = explicit_selection or selection_result
    effective_full = (
        bool(basis.full_tests) if (full is None and basis is not None) else bool(full)
    )
    can_reuse = (
        explicit_selection is None
        and selection_result is not None
        and changes.snapshot != "multi"
        and _selection_matches_inputs(
            selection_result,
            changes=changes,
            config=config,
            full=effective_full,
            tach_graph=tach_graph,
            all_tests=all_tests,
            use_native_tach=use_native_tach,
        )
    )
    if can_reuse and selection_result is not None and changes.execution_tree is None:
        graph = selection_result.impact_graph
        if graph is not None:
            can_reuse = _live_observation_matches(graph, config, Path(root))
            if not can_reuse:
                tach_graph = None
        elif all_tests is None and selection_result.resolved_all_tests is not None:
            lookup = (
                pytest_source_lookup(root, None)
                if config.framework == "pytest"
                else None
            )
            all_tests = test_modules(root, config.tests_dir, lookup)
            can_reuse = all_tests == selection_result.resolved_all_tests
    if explicit_selection is not None:
        sel = explicit_selection
    elif can_reuse and selection_result is not None:
        sel = selection_result
    else:
        sel = select(
            changes,
            config,
            root=root,
            full=effective_full,
            tach_graph=tach_graph,
            all_tests=all_tests,
            tree_observation=tree_observation,
            use_native_tach=use_native_tach,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            _preview_dependencies=False,
            _materialized_root=_materialized_root,
        )
    scope = check_scope(
        sel,
        config,
        root,
        hygiene_config=hygiene_config,
        sources_config=sources_config,
        sources_identity=sources_identity,
        config_path=config_path,
        full=sel.full_tests,
        effective_profile_changed=effective_profile_changed,
        tree_observation=tree_observation
        or (sel.tree_observations[0] if sel.tree_observations else None),
    )
    active_checks = frozenset(
        item["name"]
        for item in scope[1:]
        if item.get("status") in {"selected", "unknown"}
    )
    base_prereqs = (
        sel.prerequisites if sel.base_prerequisites is None else sel.base_prerequisites
    )
    active_edges, effective_prereqs = dependency_contract.activate_edges(
        config.dependency_edges,
        sel.tests,
        active_checks,
        base_prereqs,
        configured_prerequisites=config.prerequisites,
    )
    if sel.prerequisites != effective_prereqs:
        sel = replace(sel, prerequisites=frozenset(effective_prereqs))
    return RefDecision(
        index=0,
        source_ref=changes.head_ref or changes.head_commit,
        changeset=changes,
        selection=sel,
        check_scope=tuple(scope),
        active_checks=active_checks,
        active_edges=active_edges,
        effective_prerequisites=frozenset(effective_prereqs),
        tree_observation=sel.tree_observations[0] if sel.tree_observations else None,
    )


# ---------------------------------------------------------------------------
# Per-Ref Config Binding, Source Snapshot & Multi-Ref Single Evaluation
# ---------------------------------------------------------------------------


def tree_content_id(
    root: Path | str,
    tree: str | None,
    *,
    version: int = 1,
    observation: git_source.GitMembers | None = None,
) -> str | None:
    """Content identity of a Git tree in the selected wire version."""
    version = source_inventory.content_version({"source_tree_id_version": version})
    root_path = Path(root).resolve()
    try:
        if version == source_inventory.MEMBER_CONTENT_VERSION:
            return source_inventory.git_content_id(
                root_path, tree, observation=observation
            )
        if git_source.resolve_git_dir(root_path) is None:
            return None
        with git_source.raw_checkout(root_path, tree) as (worktree, _env, _format):
            inventory = source_inventory.observe_members(worktree, legacy=version == 1)
            return source_inventory.content_id(inventory, version=version)
    except (OSError, git_source.GitSourceError):
        return None


def verify_protected_source_content(
    root: Path | str,
    declaration: Mapping[str, Any],
    *,
    git_root: Path | str | None = None,
):
    """Observe Source once and verify declared digest plus v2 protected proof."""
    if not isinstance(declaration, Mapping):
        return False, "source_tree_mismatch", None, None
    try:
        version = source_inventory.content_version(declaration)
    except ValueError:
        return False, "source_tree_mismatch", None, None
    declared = declaration.get("source_tree_id")
    if not isinstance(declared, str) or not declared:
        return False, "source_tree_mismatch", None, None
    try:
        observed = source_inventory.observe_members(root, legacy=version == 1)
        observed_digest = source_inventory.content_id(observed, version=version)
    except (OSError, ValueError):
        return False, "source_tree_mismatch", None, None
    if observed_digest != declared:
        return False, "source_tree_mismatch", observed_digest, observed
    if version == source_inventory.MEMBER_CONTENT_VERSION:
        return True, None, observed_digest, observed
    tree = (
        declaration.get("execution_tree")
        or declaration.get("tree")
        or declaration.get("target_tree")
        or declaration.get("index_tree")
        or declaration.get("merge_tree")
    )
    if not tree:
        return False, "source_tree_v1_proof_insufficient", observed_digest, observed
    expected_v2 = tree_content_id(
        git_root or root, tree, version=source_inventory.MEMBER_CONTENT_VERSION
    )
    if not expected_v2:
        return False, "source_tree_v1_proof_insufficient", observed_digest, observed
    try:
        actual_v2 = source_inventory.content_id(
            observed, version=source_inventory.MEMBER_CONTENT_VERSION
        )
    except (OSError, ValueError):
        return False, "source_tree_v1_proof_insufficient", observed_digest, observed
    if expected_v2 != actual_v2:
        return False, "source_tree_v1_proof_insufficient", observed_digest, observed
    return True, None, observed_digest, observed


def protected_source_content_matches(
    root: Path | str,
    declaration: Mapping[str, Any],
    *,
    git_root: Path | str | None = None,
) -> bool:
    ok, _, _, _ = verify_protected_source_content(root, declaration, git_root=git_root)
    return ok


def ref_config_binding(
    root: Path | str,
    tree: str | None,
    config_path: Path | str,
    hygiene_path: Path | str | None = None,
    sources_path: Path | str | None = None,
    *,
    ref_action: str | None = None,
    bound_configs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare loaded policy files with the target Ref tree respecting policy scope."""
    if ref_action == "delete":
        return {
            "status": "not_applicable",
            "policy_scope": "not_applicable",
            "target_tree": tree,
            "mismatched": [],
            "policies": {},
        }
    if not tree:
        return {
            "status": "unverifiable",
            "policy_scope": "unknown",
            "target_tree": tree,
            "mismatched": ["target_tree_missing"],
            "policies": {},
        }
    root_path = Path(root).resolve()
    candidates = [
        ("ci-selection.toml", Path(config_path), True),
        (
            "ci-hygiene.toml",
            Path(hygiene_path) if hygiene_path else root_path / "ci-hygiene.toml",
            False,
        ),
        (
            "ci-sources.toml",
            Path(sources_path) if sources_path else root_path / "ci-sources.toml",
            False,
        ),
    ]
    mismatched: list[str] = []
    policies: dict[str, Any] = {}
    external_policies: list[str] = []
    repo_policies: list[str] = []
    for label, candidate, required in candidates:
        bound = (bound_configs or {}).get(label)
        if bound is not None:
            if not bound.is_current():
                raise SelectionError("config_changed_during_read")
            location, observed = bound.location, bound.observation
        else:
            location = binding.ConfigLocation.resolve(candidate, root=root_path)
            observed = observe_bytes(
                location.path,
                ReadContract(max_bytes=MAX_CONFIG_BYTES, follow_symlinks=False),
                inspect=location.stat,
            )
        scope = location.policy_scope
        if scope == "event_external":
            external_policies.append(label)
            policies[label] = {
                "slot": label,
                "scope": "event_external",
                "sha256": observed.sha256,
            }
            continue
        rel = location.stored_path
        if observed.status == "observed":
            repo_policies.append(rel)
            raw_bytes = observed.require_bytes()
            shown = git_source._run(root_path, "show", f"{tree}:{rel}")
            target_tree_sha256 = (
                hashlib.sha256(shown.stdout).hexdigest()
                if shown.returncode == 0
                else None
            )
            try:
                local_text = binding.config_source_text(raw_bytes)
                normalized_text_sha256 = hashlib.sha256(
                    local_text.encode("utf-8")
                ).hexdigest()
            except UnicodeError:
                local_text = None
                normalized_text_sha256 = None
            target_text = None
            if shown.returncode == 0:
                try:
                    target_text = binding.config_source_text(shown.stdout)
                except UnicodeError:
                    target_text = None
            policy_record: dict[str, Any] = {
                "slot": label,
                "scope": "repo_target_tree",
                "sha256": observed.sha256,
            }
            if target_tree_sha256 is not None:
                policy_record["target_tree_sha256"] = target_tree_sha256
            if normalized_text_sha256 is not None:
                policy_record["normalized_text_sha256"] = normalized_text_sha256
            policies[rel] = policy_record
            if (
                shown.returncode != 0
                or local_text is None
                or target_text is None
                or target_text != local_text
            ):
                mismatched.append(rel)
        else:
            shown = git_source.run_git_text(root_path, "show", f"{tree}:{rel}")
            if required or shown.returncode == 0 or observed.status != "missing":
                repo_policies.append(rel)
                policies[rel] = {
                    "slot": label,
                    "scope": "repo_target_tree",
                    "sha256": None,
                }
                mismatched.append(rel)
    if external_policies and repo_policies:
        overall_scope = "mixed"
    elif external_policies:
        overall_scope = "event_external"
    else:
        overall_scope = "repo_target_tree"
    if mismatched:
        status = "mismatch"
    elif overall_scope == "event_external":
        status = "event_shared"
    else:
        status = "verified"
    return {
        "status": status,
        "policy_scope": overall_scope,
        "target_tree": tree,
        "mismatched": mismatched,
        "policies": policies,
    }


def selection_entry_digest(
    entry: Mapping[str, Any], *, ref=None, sources_identity=None
) -> str:
    ref_obj = ref if isinstance(ref, dict) else {}
    sources_ref = (
        sources_identity.get("effective_check_config_ref")
        if isinstance(sources_identity, dict)
        else None
    )
    material = {
        "index": entry.get("index"),
        "source_ref": entry.get("source_ref"),
        "remote_ref": entry.get("remote_ref"),
        "local_ref": entry.get("local_ref"),
        "baseline_ref": entry.get("baseline_ref"),
        "before": entry.get("before"),
        "after": entry.get("after"),
        "tree": entry.get("tree"),
        "ref_action": entry.get("ref_action"),
        "paths": sorted(ref_obj.get("paths") or ()),
        "deleted_paths": sorted(ref_obj.get("deleted_paths") or ()),
        "complete": bool(ref_obj.get("complete", False)),
        "status": entry.get("status"),
        "tests": list(entry.get("tests") or ()),
        "checks": list(entry.get("checks") or ()),
        "prerequisites": sorted(entry.get("prerequisites") or ()),
        "escalated": bool(entry.get("escalated", False)),
        "escalation_reason": entry.get("escalation_reason"),
        "full_tests": bool(entry.get("full_tests", False)),
        "reasons": {
            k: list(v) for k, v in sorted((entry.get("reasons") or {}).items())
        },
        "check_scope": list(entry.get("check_scope") or ()),
        "config_source_binding": entry.get("config_source_binding"),
        "sources_effective_ref": sources_ref,
    }
    return _canon_digest(material)


def ref_source_snapshot(
    root: Path | str,
    ref: Mapping[str, Any],
    *,
    config: Config,
    entry: Mapping[str, Any],
    sources_identity=None,
    content_version: int = 1,
    tree_observation: git_source.GitMembers | None = None,
    impact_graph: ImpactGraphObservation | None = None,
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Bind exact source bytes and the graph consumed by this Ref decision."""
    tree = ref.get("tree")
    ref_action = ref.get("ref_action")
    tach_sha256: str | None = None
    tach_graph_digest_val: str | None = None
    tach_graph_status_val: str | None = None
    tach_file_graph_digest_val: str | None = None
    tach_tool_version_val: str | None = None
    tests_modules: list[str] = []
    tests_digest: str | None = None
    source_tree_id: str | None = None
    inventory_status: str = "unavailable"
    if ref_action == "delete":
        source_origin = "ref_deleted"
        inventory_status = "ref_deleted"
    elif tree:
        obs = (
            tree_observation
            if tree_observation is not None and tree_observation.locator.tree == tree
            else observe_tree_members(root, tree)
        )
        if obs is not None and obs.status == "complete":
            source_tree_id = tree_content_id(
                root, tree, version=content_version, observation=obs
            )
            source_origin = "git_target_tree" if source_tree_id else "unverifiable"
            tach_rel = PurePosixPath(_normalized(config.tach)).as_posix()
            has_tach = any(
                member.mode != "040000" and member.raw_path == os.fsencode(tach_rel)
                for member in obs.members
            )
            if has_tach:
                if (
                    impact_graph is not None
                    and impact_graph.tree == tree
                    and impact_graph.tach_path == config.tach
                ):
                    tg_obs = impact_graph
                else:
                    tg_obs = observe_tach_impact_graph(
                        root,
                        config.tach,
                        src_root=config.src_root,
                        tree=tree,
                        tests_dir=config.tests_dir,
                        use_native_cli=use_native_tach,
                        tach_executable=tach_executable,
                        runner=tach_runner,
                    )
                tach_sha256 = tg_obs.tach_sha256
                tach_graph_status_val = tg_obs.status
                tach_graph_digest_val = (
                    tg_obs.graph_digest
                    if tg_obs.status in {"declared_toml", "native_tach"}
                    else None
                )
                tach_file_graph_digest_val = tg_obs.file_graph_digest
                tach_tool_version_val = tg_obs.tool_version
            lookup = (
                pytest_source_lookup_from_members(obs)
                if config.framework == "pytest"
                else None
            )
            tree_tests = tree_test_modules_from_members(obs, config.tests_dir, lookup)
            if tree_tests is not None:
                inventory_status = "complete"
                tests_modules = list(tree_tests)
                tests_digest = _canon_digest(tests_modules)
            else:
                inventory_status = "unavailable"
                tests_modules = []
                tests_digest = None
        else:
            source_origin = "unverifiable"
            inventory_status = "unavailable"
    else:
        source_origin = "unverifiable"
        inventory_status = "unavailable"
    sel_digest = selection_entry_digest(
        entry, ref=ref, sources_identity=sources_identity
    )
    body: dict[str, Any] = {
        "kind": "engineering-ci-per-ref-source-snapshot",
        "schema_version": 1,
        "source_origin": source_origin,
        "inventory_status": inventory_status,
        "target_tree": tree,
        "source_tree_id": source_tree_id,
        **(
            {"source_tree_id_version": content_version}
            if source_tree_id and content_version != 1
            else {}
        ),
        "ref_action": ref_action,
        "tach_path": config.tach,
        "tach_sha256": tach_sha256,
        "tach_graph_digest": tach_graph_digest_val,
        **(
            {
                "tach_graph_status": tach_graph_status_val,
                "tach_file_graph_digest": tach_file_graph_digest_val,
                "tach_tool_version": tach_tool_version_val,
            }
            if tach_graph_status_val == "native_tach"
            else (
                {
                    "tach_graph_status": tach_graph_status_val,
                    "tach_tool_version": tach_tool_version_val,
                }
                if tach_graph_status_val == "native_tach_failed"
                else {}
            )
        ),
        "tests_dir": config.tests_dir,
        "tests_modules": tests_modules,
        "tests_digest": tests_digest,
        "config_binding": entry.get("config_source_binding"),
        "selection_digest": sel_digest,
    }
    return {**body, "snapshot_digest": _canon_digest(body)}


def verify_per_ref_source_snapshot(
    sel_entry: Any,
    *,
    plan_ref=None,
    proj_ref=None,
    inputs=None,
) -> None:
    """Fail-closed verification of a bound per-Ref source snapshot when ODB is absent."""
    if not isinstance(sel_entry, dict):
        raise SelectionError("expected_per_ref_source_unverifiable")
    snap = sel_entry.get("source_snapshot_ref")
    if not isinstance(snap, dict):
        raise SelectionError("expected_per_ref_source_unverifiable")
    try:
        snap_version = identity_wire.parse_version(snap.get("schema_version"), "schema")
    except identity_wire.WireError:
        raise SelectionError("expected_per_ref_source_unverifiable") from None
    if (
        snap.get("kind") != "engineering-ci-per-ref-source-snapshot"
        or snap_version != 1
    ):
        raise SelectionError("expected_per_ref_source_unverifiable")
    origin = snap.get("source_origin")
    if origin not in {"git_target_tree", "ref_deleted"}:
        raise SelectionError("expected_per_ref_source_unverifiable")
    expected_snap_digest = _canon_digest(
        {k: v for k, v in snap.items() if k != "snapshot_digest"}
    )
    if snap.get("snapshot_digest") != expected_snap_digest:
        raise SelectionError("expected_per_ref_source_unverifiable")
    config_binding = sel_entry.get("config_source_binding")
    if (
        not isinstance(config_binding, dict)
        or snap.get("config_binding") != config_binding
    ):
        raise SelectionError("expected_per_ref_source_unverifiable")
    if origin == "ref_deleted":
        if (
            sel_entry.get("ref_action") != "delete"
            or snap.get("ref_action") != "delete"
            or config_binding.get("status") != "not_applicable"
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
    else:
        if "inventory_status" in snap and snap.get("inventory_status") != "complete":
            raise SelectionError("expected_per_ref_source_unverifiable")
        if not snap.get("target_tree") or snap.get("target_tree") != sel_entry.get(
            "tree"
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
        tree_id = snap.get("source_tree_id")
        if not isinstance(tree_id, str) or len(tree_id) != 64:
            raise SelectionError("expected_per_ref_source_unverifiable")
        try:
            source_inventory.content_version(snap)
        except ValueError as error:
            raise SelectionError("expected_per_ref_source_unverifiable") from error
        tests_modules = snap.get("tests_modules")
        if not isinstance(tests_modules, list) or snap.get(
            "tests_digest"
        ) != _canon_digest(tests_modules):
            raise SelectionError("expected_per_ref_source_unverifiable")
        if sel_entry.get("status") not in {"blocked", "not_applicable"}:
            if config_binding.get("status") not in {"verified", "event_shared"}:
                raise SelectionError("expected_per_ref_source_unverifiable")
            config = (inputs or {}).get("config") or {}
            policy = config.get("normalized") or {}
            if not test_inventory_contains(
                sel_entry.get("tests") or (),
                tests_modules,
                pytest=policy.get("framework") == "pytest",
            ):
                raise SelectionError("expected_per_ref_source_unverifiable")
    if plan_ref is not None:
        for key in (
            "remote_ref",
            "local_ref",
            "baseline_ref",
            "before",
            "after",
            "tree",
            "ref_action",
        ):
            if sel_entry.get(key) != plan_ref.get(key):
                raise SelectionError("expected_per_ref_source_unverifiable")
        if snap.get("target_tree") != plan_ref.get("tree") or snap.get(
            "ref_action"
        ) != plan_ref.get("ref_action"):
            raise SelectionError("expected_per_ref_source_unverifiable")
    sources_identity = inputs.get("sources") if isinstance(inputs, dict) else None
    expected_sel_digest = selection_entry_digest(
        sel_entry, ref=plan_ref, sources_identity=sources_identity
    )
    if snap.get("selection_digest") != expected_sel_digest:
        raise SelectionError("expected_per_ref_source_unverifiable")
    if isinstance(inputs, dict) and origin == "git_target_tree":
        policies = config_binding.get("policies") or {}
        by_slot = {
            pol.get("slot"): pol
            for pol in policies.values()
            if isinstance(pol, dict) and pol.get("slot")
        }
        cfg_in = inputs.get("config")
        if isinstance(cfg_in, dict):
            cfg_scope = cfg_in.get("policy_scope")
            if cfg_scope is not None:
                if cfg_scope not in {"event_external", "repo_target_tree"}:
                    raise SelectionError("expected_per_ref_source_unverifiable")
                b_scope = config_binding.get("policy_scope")
                if cfg_scope == "event_external" and b_scope not in {
                    "event_external",
                    "mixed",
                }:
                    raise SelectionError("expected_per_ref_source_unverifiable")
                if cfg_scope == "repo_target_tree" and b_scope not in {
                    "repo_target_tree",
                    "mixed",
                }:
                    raise SelectionError("expected_per_ref_source_unverifiable")
            pol_entry = by_slot.get("ci-selection.toml") or policies.get(
                "ci-selection.toml"
            )
            if (
                isinstance(pol_entry, dict)
                and pol_entry.get("sha256") is not None
                and pol_entry.get("sha256") != cfg_in.get("sha256")
            ):
                raise SelectionError("expected_per_ref_source_unverifiable")
        for in_key, slot_name in (
            ("hygiene", "ci-hygiene.toml"),
            ("sources", "ci-sources.toml"),
        ):
            sub_in = inputs.get(in_key)
            if not isinstance(sub_in, dict):
                continue
            pol_entry = by_slot.get(slot_name) or policies.get(slot_name)
            if (
                isinstance(pol_entry, dict)
                and pol_entry.get("sha256") is not None
                and pol_entry.get("sha256") != sub_in.get("sha256")
            ):
                raise SelectionError("expected_per_ref_source_unverifiable")
    if proj_ref is not None and (
        proj_ref.get("source_snapshot_ref") != snap
        or proj_ref.get("config_source_binding") != config_binding
    ):
        raise SelectionError("expected_per_ref_source_unverifiable")


def _resolve_materialized_policy_path(
    slot_input: Mapping[str, Any],
    default_slot: str,
    config_binding: Mapping[str, Any],
) -> str | None:
    policies = config_binding.get("policies")
    if isinstance(policies, Mapping):
        for rel_key, pol_info in policies.items():
            if (
                isinstance(rel_key, str)
                and isinstance(pol_info, Mapping)
                and pol_info.get("scope") == "repo_target_tree"
                and (pol_info.get("slot") == default_slot or rel_key == default_slot)
                and source_inventory.is_valid_logical_member_path(rel_key)
            ):
                return rel_key
    ref = slot_input.get("effective_check_config_ref")
    candidate = ref.get("path") if isinstance(ref, Mapping) else None
    if not isinstance(candidate, str) or not candidate:
        candidate = slot_input.get("path")
    if isinstance(candidate, str):
        norm = _normalized(candidate)
        if source_inventory.is_valid_logical_member_path(norm):
            return norm
    return None


def _declared_matches_materialized_bound(
    slot_input: Mapping[str, Any], bound_identity: Mapping[str, Any]
) -> bool:
    declared = binding.DeclaredConfig.from_input(dict(slot_input))
    if bound_identity.get("sha256") == declared.sha256:
        return declared.matches_model(bound_identity)
    # CRLF checkout vs LF Git-blob export (already verified against LF-normalized
    # text SHA-256 above): still enforce exact parsed schema/scope/model equality.
    if (
        declared.schema_version is not None
        and declared.schema_version != bound_identity.get("schema_version")
    ):
        return False
    if (
        declared.policy_scope is not None
        and declared.policy_scope != bound_identity.get("policy_scope")
    ):
        return False
    if declared.normalized is not None:
        try:
            return json.dumps(
                declared.normalized, sort_keys=True, allow_nan=False
            ) == json.dumps(
                bound_identity.get("normalized"), sort_keys=True, allow_nan=False
            )
        except (TypeError, ValueError):
            return False
    return True


def verify_materialized_source_snapshot(
    sel_entry: Any,
    materialized_root: Path | str,
    *,
    sel_cfg: Config | None = None,
    full: bool = False,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    plan_ref=None,
    proj_ref=None,
    inputs=None,
    effective_profile_changed: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Verify a non-ODB materialized Source directory against bound per-Ref snapshot."""
    verify_per_ref_source_snapshot(
        sel_entry,
        plan_ref=plan_ref,
        proj_ref=proj_ref,
        inputs=inputs,
    )
    snap = sel_entry["source_snapshot_ref"]
    if snap.get("source_origin") == "ref_deleted":
        return {"origin": "ref_deleted", "source_tree_id": None}
    if not materialized_root:
        raise SelectionError("expected_per_ref_source_unverifiable")
    mat_path = Path(materialized_root)
    if not mat_path.is_dir():
        raise SelectionError("expected_per_ref_source_unverifiable")
    if not protected_source_content_matches(mat_path, snap):
        raise SelectionError("expected_per_ref_source_unverifiable")
    config_binding = sel_entry.get("config_source_binding") or {}
    if config_binding.get("status") == "verified":
        for rel_key, pol_info in (config_binding.get("policies") or {}).items():
            if (
                not isinstance(pol_info, dict)
                or pol_info.get("scope") != "repo_target_tree"
            ):
                continue
            pol_file = mat_path / rel_key
            expected_sha = pol_info.get("sha256")
            expected_target_sha = pol_info.get("target_tree_sha256")
            expected_norm_text_sha = pol_info.get("normalized_text_sha256")
            if not expected_sha and not expected_target_sha:
                raise SelectionError("expected_per_ref_source_unverifiable")
            observed = observe_bytes(pol_file, ReadContract(max_bytes=MAX_CONFIG_BYTES))
            if observed.status != "observed" or observed.raw is None:
                raise SelectionError("expected_per_ref_source_unverifiable")
            if expected_target_sha is not None:
                if observed.sha256 != expected_target_sha:
                    if not expected_norm_text_sha:
                        raise SelectionError("expected_per_ref_source_unverifiable")
                    try:
                        lf_text = (
                            observed.raw.decode("utf-8")
                            .replace("\r\n", "\n")
                            .replace("\r", "\n")
                        )
                    except UnicodeError as error:
                        raise SelectionError(
                            "expected_per_ref_source_unverifiable"
                        ) from error
                    lf_sha = hashlib.sha256(lf_text.encode("utf-8")).hexdigest()
                    if lf_sha != expected_norm_text_sha:
                        raise SelectionError("expected_per_ref_source_unverifiable")
            elif observed.sha256 != expected_sha:
                try:
                    lf_text = (
                        observed.raw.decode("utf-8")
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                    )
                except UnicodeError as error:
                    raise SelectionError(
                        "expected_per_ref_source_unverifiable"
                    ) from error
                lf_sha = hashlib.sha256(lf_text.encode("utf-8")).hexdigest()
                if lf_sha != expected_sha:
                    raise SelectionError("expected_per_ref_source_unverifiable")
    actual_sel_cfg: Config | None = sel_cfg
    actual_hygiene_cfg = hygiene_config
    actual_sources_cfg = sources_config
    actual_sources_identity = sources_identity
    if isinstance(inputs, Mapping) and config_binding.get("status") == "verified":
        # Parse real TOML bytes from the materialized directory and verify that
        # wire-carried normalized models actually match the observed file model
        # (never trusting recomputed wire digests when the original locator is gone).
        cfg_in = inputs.get("config")
        if (
            isinstance(cfg_in, Mapping)
            and cfg_in.get("policy_scope") == "repo_target_tree"
        ):
            cfg_rel = _resolve_materialized_policy_path(
                cfg_in, "ci-selection.toml", config_binding
            )
            if cfg_rel is None or not (mat_path / cfg_rel).is_file():
                raise SelectionError("expected_per_ref_source_unverifiable")
            try:
                bound_sel = bind_selection_config(
                    binding.ConfigLocation.resolve(cfg_rel, root=mat_path)
                )
            except SelectionError as error:
                raise SelectionError("config_identity_file_mismatch") from error
            if not _declared_matches_materialized_bound(cfg_in, bound_sel.identity):
                raise SelectionError("config_identity_file_mismatch")
            actual_sel_cfg = bound_sel.model
        hyg_in = inputs.get("hygiene")
        if (
            isinstance(hyg_in, Mapping)
            and hyg_in.get("policy_scope") == "repo_target_tree"
        ):
            hyg_rel = _resolve_materialized_policy_path(
                hyg_in, "ci-hygiene.toml", config_binding
            )
            if hyg_rel is None or not (mat_path / hyg_rel).is_file():
                raise SelectionError("expected_per_ref_source_unverifiable")
            try:
                bound_hyg = hygiene.bind_config(
                    binding.ConfigLocation.resolve(hyg_rel, root=mat_path)
                )
            except hygiene.HygieneError as error:
                raise SelectionError("config_identity_file_mismatch") from error
            if not _declared_matches_materialized_bound(hyg_in, bound_hyg.identity):
                raise SelectionError("config_identity_file_mismatch")
            actual_hygiene_cfg = bound_hyg.model
        src_in = inputs.get("sources")
        if (
            isinstance(src_in, Mapping)
            and src_in.get("policy_scope") == "repo_target_tree"
        ):
            src_rel = _resolve_materialized_policy_path(
                src_in, "ci-sources.toml", config_binding
            )
            if src_rel is None or not (mat_path / src_rel).is_file():
                raise SelectionError("expected_per_ref_source_unverifiable")
            try:
                bound_src = sources.bind_config(
                    binding.ConfigLocation.resolve(src_rel, root=mat_path)
                )
            except sources.SourcesError as error:
                raise SelectionError("config_identity_file_mismatch") from error
            if not _declared_matches_materialized_bound(src_in, bound_src.identity):
                raise SelectionError("config_identity_file_mismatch")
            actual_sources_cfg = bound_src.model
            actual_sources_identity = bound_src.identity
    if actual_sel_cfg is None:
        raise SelectionError("expected_per_ref_source_unverifiable")
    mat_tach = mat_path / actual_sel_cfg.tach
    tg_obs: ImpactGraphObservation | None = None
    if mat_tach.is_file():
        obs_tach = observe_bytes(mat_tach, ReadContract(max_bytes=MAX_CONFIG_BYTES))
        if obs_tach.status != "observed" or obs_tach.raw is None:
            raise SelectionError("expected_per_ref_source_unverifiable")
        raw_match = snap.get("tach_sha256") == obs_tach.sha256
        if not raw_match:
            try:
                lf_tach_sha = hashlib.sha256(
                    obs_tach.raw.decode("utf-8")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                    .encode("utf-8")
                ).hexdigest()
            except UnicodeError as error:
                raise SelectionError("expected_per_ref_source_unverifiable") from error
            if snap.get("tach_sha256") != lf_tach_sha:
                raise SelectionError("expected_per_ref_source_unverifiable")
        snap_tach_status = snap.get("tach_graph_status")
        require_native = snap_tach_status in {"native_tach", "native_tach_failed"}
        tg_obs = observe_tach_impact_graph(
            mat_path,
            actual_sel_cfg.tach,
            src_root=actual_sel_cfg.src_root,
            tests_dir=actual_sel_cfg.tests_dir,
            use_native_cli=require_native,
            tach_executable=tach_executable,
            runner=tach_runner,
        )
        if snap_tach_status == "native_tach" and tg_obs.status != "native_tach":
            raise SelectionError("expected_per_ref_source_unverifiable")
        if (
            snap_tach_status == "native_tach_failed"
            and tg_obs.status != "native_tach_failed"
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
        actual_tg_digest = (
            tg_obs.graph_digest
            if tg_obs.status in {"declared_toml", "native_tach"}
            else None
        )
        if snap.get("tach_graph_digest") != actual_tg_digest:
            raise SelectionError("expected_per_ref_source_unverifiable")
        if (
            snap_tach_status == "native_tach"
            and snap.get("tach_file_graph_digest") != tg_obs.file_graph_digest
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
    elif (
        snap.get("tach_sha256") is not None or snap.get("tach_graph_digest") is not None
    ):
        raise SelectionError("expected_per_ref_source_unverifiable")
    lookup = (
        pytest_source_lookup(mat_path) if actual_sel_cfg.framework == "pytest" else None
    )
    mat_tests = list(test_modules(mat_path, actual_sel_cfg.tests_dir, lookup))
    if mat_tests != list(snap.get("tests_modules") or ()):
        raise SelectionError("expected_per_ref_source_unverifiable")
    if plan_ref is not None:
        ref_cs = git_source.ref_changeset(mat_path, plan_ref)
        ref_use_native = snap.get("tach_graph_status") in {
            "native_tach",
            "native_tach_failed",
        }
        ref_sel = select(
            ref_cs,
            actual_sel_cfg,
            root=mat_path,
            full=full,
            tach_graph=tg_obs,
            all_tests=tuple(mat_tests),
            use_native_tach=ref_use_native,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
            _preview_dependencies=False,
            _observed_graph=tg_obs,
        )
        binding_ok = config_binding.get("status") in {
            "verified",
            "event_shared",
            "not_applicable",
        }
        block_reason = (
            "per_ref_source_unverifiable"
            if config_binding.get("status") == "unverifiable"
            else "config_source_mismatch"
        )
        if not binding_ok:
            ref_sel = replace(
                ref_sel,
                status="blocked",
                tests=(),
                checks=(),
                prerequisites=frozenset(),
                base_prerequisites=frozenset(),
                escalated=True,
                reasons={
                    **ref_sel.reasons,
                    block_reason: config_binding.get("mismatched") or [],
                },
            )
        ref_scope = check_scope(
            ref_sel,
            actual_sel_cfg,
            mat_path,
            hygiene_config=actual_hygiene_cfg,
            sources_config=actual_sources_cfg,
            sources_identity=actual_sources_identity,
            config_path=(inputs or {}).get("config", {}).get("path"),
            full=ref_sel.full_tests,
            effective_profile_changed=effective_profile_changed,
        )
        if not binding_ok:
            ref_scope = [
                {
                    **item,
                    "status": "blocked",
                    "reason": block_reason,
                }
                for item in ref_scope
            ]
            ref_effective_prereqs: frozenset[str] = frozenset()
        else:
            ref_base_prereqs = (
                ref_sel.prerequisites
                if ref_sel.base_prerequisites is None
                else ref_sel.base_prerequisites
            )
            ref_active_checks = {
                item["name"]
                for item in ref_scope[1:]
                if item.get("status") in {"selected", "unknown"}
            }
            _, raw_effective_prereqs = dependency_contract.activate_edges(
                actual_sel_cfg.dependency_edges,
                ref_sel.tests,
                ref_active_checks,
                ref_base_prereqs,
                configured_prerequisites=actual_sel_cfg.prerequisites,
            )
            ref_effective_prereqs = frozenset(raw_effective_prereqs)
        if (
            sel_entry.get("status") != ref_sel.status
            or sel_entry.get("tests") != list(ref_sel.tests)
            or sel_entry.get("checks") != list(ref_sel.checks)
            or sel_entry.get("check_scope") != ref_scope
            or (
                "prerequisites" in sel_entry
                and sel_entry.get("prerequisites") != sorted(ref_effective_prereqs)
            )
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
    return {
        "origin": "materialized_source_tree",
        "source_tree_id": snap.get("source_tree_id"),
    }


def per_ref_selections_and_scopes(
    references: Sequence[Any],
    config: Config,
    root: Path | str,
    *,
    full: bool = False,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    tach_graph=None,
    all_tests=None,
    config_path=None,
    hygiene_config_path=None,
    sources_config_path=None,
    bound_configs=None,
    content_version: int = 1,
    tree_observations: Sequence[git_source.GitMembers] = (),
    prior_per_ref_selections: Sequence[Selection | Mapping[str, Any]] = (),
    use_native_tach: bool = False,
    tach_executable: str | Sequence[str] = "tach",
    tach_runner: Callable[..., Any] | None = None,
    per_ref_full: Sequence[bool] | None = None,
    per_ref_profile_changed: Sequence[bool] | None = None,
    collect_selections: list[Selection] | None = None,
):
    """Run independent per-ref Selection and CheckScope once per Ref in a multi-ref push."""
    root_path = Path(root) if root is not None else Path(".")
    if hygiene_config is None:
        hygiene_config, _ = resolve_hygiene_input(root_path, config)
    if sources_config is None and not isinstance(sources_identity, dict):
        sources_config, bound_sources = resolve_sources_input(root_path)
        sources_identity = bound_sources.identity if bound_sources is not None else None
    per_ref_entries: list[dict[str, Any]] = []
    per_ref_scopes: list[list[dict[str, Any]]] = []
    observed_trees: dict[str, git_source.GitMembers] = {}
    observed_graphs: dict[str, ImpactGraphObservation] = {}
    for index, ref in enumerate(references):
        if not isinstance(ref, dict):
            continue
        ref_cs = git_source.ref_changeset(root_path, ref)
        tree = ref.get("tree")
        ref_full = (
            bool(per_ref_full[index])
            if (per_ref_full is not None and index < len(per_ref_full))
            else bool(full)
        )
        ref_profile_changed = (
            bool(per_ref_profile_changed[index])
            if (
                per_ref_profile_changed is not None
                and index < len(per_ref_profile_changed)
            )
            else False
        )
        if ref.get("ref_action") != "delete" and tree:
            ref_tree_obs = observed_trees.get(tree)
            if ref_tree_obs is None:
                ref_tree_obs = matching_tree_observation(
                    tree_observations, root_path, tree
                )
            if ref_tree_obs is None:
                ref_tree_obs = observe_tree_members(root_path, tree)
            if ref_tree_obs is not None:
                observed_trees[tree] = ref_tree_obs
        else:
            ref_tree_obs = None
        tree_ok = ref_tree_obs is not None and ref_tree_obs.status == "complete"
        if ref.get("ref_action") != "delete" and not tree_ok:
            ref_sel = Selection(
                changeset=ref_cs,
                tests=(),
                checks=(),
                status="blocked",
                escalated=True,
                reasons={},
                config_digest=selection_config_digest(config),
            )
        else:
            # Reuse an already-evaluated per-ref Selection ONLY when its bound
            # config, changeset, run mode, graph and inventory match exactly.
            candidate = (
                prior_per_ref_selections[index]
                if index < len(prior_per_ref_selections)
                else None
            )
            ref_graph_for_tree: Any = None
            if tree and tree in observed_graphs:
                ref_graph_for_tree = observed_graphs[tree]
            elif (
                isinstance(tach_graph, ImpactGraphObservation)
                and tach_graph.tree == tree
                and tach_graph.tach_path == config.tach
                and (not use_native_tach or tach_graph.status == "native_tach")
            ) or (isinstance(tach_graph, tuple) and not use_native_tach):
                ref_graph_for_tree = tach_graph

            if isinstance(candidate, Selection) and _selection_matches_inputs(
                candidate,
                changes=ref_cs,
                config=config,
                full=ref_full,
                tach_graph=ref_graph_for_tree,
                all_tests=all_tests,
                use_native_tach=use_native_tach,
            ):
                ref_sel = candidate
            else:
                ref_sel = select(
                    ref_cs,
                    config,
                    root=root_path,
                    full=ref_full,
                    tach_graph=ref_graph_for_tree,
                    all_tests=all_tests,
                    tree_observation=ref_tree_obs,
                    use_native_tach=use_native_tach,
                    tach_executable=tach_executable,
                    tach_runner=tach_runner,
                    _preview_dependencies=False,
                )
            if (
                tree
                and ref_sel.impact_graph is not None
                and ref_sel.impact_graph.tree == tree
                and ref_sel.impact_graph.status in {"declared_toml", "native_tach"}
            ):
                observed_graphs.setdefault(tree, ref_sel.impact_graph)
        config_binding = ref_config_binding(
            root_path,
            tree,
            config_path or root_path / "ci-selection.toml",
            hygiene_config_path,
            sources_config_path,
            ref_action=ref.get("ref_action"),
            bound_configs=bound_configs,
        )
        if (
            ref.get("ref_action") != "delete"
            and not tree_ok
            and config_binding["status"] != "unverifiable"
        ):
            config_binding = {
                **config_binding,
                "status": "unverifiable",
                "mismatched": list(config_binding["mismatched"])
                + ["target_tree_missing"],
            }
        binding_ok = config_binding["status"] in {
            "verified",
            "event_shared",
            "not_applicable",
        }
        block_reason = (
            "per_ref_source_unverifiable"
            if config_binding["status"] == "unverifiable"
            else "config_source_mismatch"
        )
        if not binding_ok:
            ref_sel = replace(
                ref_sel,
                status="blocked",
                tests=(),
                checks=(),
                prerequisites=frozenset(),
                base_prerequisites=frozenset(),
                escalated=True,
                reasons={
                    **ref_sel.reasons,
                    block_reason: config_binding["mismatched"],
                },
            )
        ref_scope = check_scope(
            ref_sel,
            config,
            root_path,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            config_path=config_path,
            full=ref_sel.full_tests,
            effective_profile_changed=ref_profile_changed,
            tree_observation=ref_tree_obs,
        )
        if not binding_ok:
            ref_scope = [
                {
                    **item,
                    "status": "blocked",
                    "reason": block_reason,
                }
                for item in ref_scope
            ]
            ref_effective_prereqs: frozenset[str] = frozenset()
        else:
            ref_base_prereqs = (
                ref_sel.prerequisites
                if ref_sel.base_prerequisites is None
                else ref_sel.base_prerequisites
            )
            ref_active_checks = {
                item["name"]
                for item in ref_scope[1:]
                if item.get("status") in {"selected", "unknown"}
            }
            _, raw_effective_prereqs = dependency_contract.activate_edges(
                config.dependency_edges,
                ref_sel.tests,
                ref_active_checks,
                ref_base_prereqs,
                configured_prerequisites=config.prerequisites,
            )
            ref_effective_prereqs = frozenset(raw_effective_prereqs)
        source_label = (
            ref.get("source_ref")
            or ref.get("remote_ref")
            or ref.get("local_ref")
            or ref.get("after")
        )
        entry: dict[str, Any] = {
            "index": index,
            "source_ref": source_label,
            "remote_ref": ref.get("remote_ref"),
            "local_ref": ref.get("local_ref"),
            "baseline_ref": ref.get("baseline_ref"),
            "before": ref.get("before"),
            "after": ref.get("after"),
            "tree": ref.get("tree"),
            "ref_action": ref.get("ref_action"),
            "status": ref_sel.status,
            "tests": list(ref_sel.tests),
            "checks": list(ref_sel.checks),
            "prerequisites": sorted(ref_effective_prereqs),
            "escalated": ref_sel.escalated,
            "escalation_reason": ref_sel.escalation_reason,
            "full_tests": ref_sel.full_tests,
            "reasons": {k: list(v) for k, v in sorted(ref_sel.reasons.items())},
            "check_scope": ref_scope,
            "config_source_binding": config_binding,
        }
        entry["source_snapshot_ref"] = ref_source_snapshot(
            root_path,
            ref,
            config=config,
            entry=entry,
            sources_identity=sources_identity,
            content_version=content_version,
            tree_observation=ref_tree_obs,
            impact_graph=ref_sel.impact_graph,
            use_native_tach=use_native_tach,
            tach_executable=tach_executable,
            tach_runner=tach_runner,
        )
        per_ref_entries.append(entry)
        per_ref_scopes.append(ref_scope)
        if collect_selections is not None:
            collect_selections.append(ref_sel)
    return per_ref_entries, per_ref_scopes


# ---------------------------------------------------------------------------
# IP05.C1: Strict EffectiveProfile Parser & Authority Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedEffectiveProfile:
    """Strictly validated EffectiveProfile payload with normalized typed fields."""

    raw: dict[str, Any]
    profile_ref: dict[str, str]
    profile_revision: str
    approval_source: str
    effective_at: datetime
    evaluated_at: datetime
    valid_from: datetime
    valid_until: datetime | None
    context: str
    action: str
    target: str
    targets: tuple[str, ...] | None
    phase: str | None
    required_obligations: tuple[dict[str, Any], ...]
    advisory_checks: tuple[str | dict[str, Any], ...]
    allowed_inapplicability: frozenset[str]
    declared_checks: tuple[str, ...] | None
    domain_complete: bool
    authority_verified: bool
    profile_sha256: str


def _parse_iso_datetime(
    value: object, *, error_type: type[ValueError] = SelectionError
) -> datetime:
    if not isinstance(value, str) or not value:
        raise error_type("effective_profile_time_invalid")
    try:
        return identity_time.parse_instant(value).utc
    except (TypeError, ValueError):
        raise error_type("effective_profile_time_invalid") from None


def approval_digest(profile: Mapping[str, Any]) -> str:
    """Canonical digest over governance-approved definition and domain fields."""
    payload: dict[str, Any] = {
        "profile_ref": profile.get("profile_ref"),
        "profile_revision": profile.get("profile_revision"),
        "approval_source": profile.get("approval_source"),
        "effective_at": profile.get("effective_at"),
        "context": profile.get("context"),
        "action": profile.get("action"),
        "target": profile.get("target"),
        "required_obligations": profile.get("required_obligations", []),
        "advisory_checks": profile.get("advisory_checks", []),
        "allowed_inapplicability": profile.get("allowed_inapplicability", []),
        "domain_complete": bool(profile.get("domain_complete", False)),
    }
    for optional in (
        "valid_from",
        "valid_until",
        "declared_checks",
        "targets",
        "governed_rules",
    ):
        if optional in profile and profile[optional] is not None:
            payload[optional] = profile[optional]
    return _canon_digest(payload)


def profile_digest(profile: Mapping[str, Any]) -> str:
    """Canonical digest over all EffectiveProfile authority, completeness & evaluation fields."""
    payload: dict[str, Any] = {
        "profile_ref": profile.get("profile_ref"),
        "profile_revision": profile.get("profile_revision"),
        "approval_source": profile.get("approval_source"),
        "effective_at": profile.get("effective_at"),
        "evaluated_at": profile.get("evaluated_at"),
        "context": profile.get("context"),
        "action": profile.get("action"),
        "target": profile.get("target"),
        "required_obligations": profile.get("required_obligations", []),
        "advisory_checks": profile.get("advisory_checks", []),
        "allowed_inapplicability": profile.get("allowed_inapplicability", []),
        "domain_complete": bool(profile.get("domain_complete", False)),
        "authority_verified": bool(profile.get("authority_verified", False)),
    }
    for optional in (
        "valid_from",
        "valid_until",
        "declared_checks",
        "targets",
        "governed_rules",
        "approval_binding",
        "phase",
    ):
        if optional in profile and profile[optional] is not None:
            payload[optional] = profile[optional]
    return _canon_digest(payload)


def target_matches(target_ref: str, allowed_targets: Collection[str]) -> bool:
    for pattern in allowed_targets:
        if pattern == target_ref:
            return True
        if pattern.endswith("/*") and target_ref.startswith(pattern[:-1]):
            return True
    return False


_target_matches = target_matches


def _scope_target(git: Mapping[str, Any]) -> Any:
    if git.get("snapshot") == "push":
        refs = git.get("references") or ()
        return (refs[0].get("remote_ref") if refs else None) or git.get("head_ref")
    return git.get("base_ref") or git.get("head_ref")


def match_profile_event(
    profile: Mapping[str, Any],
    git: Mapping[str, Any],
    *,
    error_type: type[ValueError] = SelectionError,
) -> None:
    snapshot = git.get("snapshot") or "worktree"
    refs = git.get("references") or []
    if snapshot in {"push", "multi"}:
        expected_context = "push"
        if snapshot == "push":
            expected_actions = {git.get("ref_action") or "update"}
            expected_targets = {target} if (target := _scope_target(git)) else set()
        else:
            ref_actions = {r.get("ref_action") for r in refs if r.get("ref_action")}
            expected_actions = ref_actions if len(ref_actions) == 1 else {"multi"}
            expected_targets = {
                r.get("remote_ref") for r in refs if r.get("remote_ref")
            }
    elif snapshot == "pr_merge":
        expected_context = "pr"
        expected_actions = {"merge"}
        expected_targets = {t for t in (git.get("base_ref"), git.get("head_ref")) if t}
    else:
        expected_context = snapshot
        expected_actions = {snapshot}
        expected_targets = {git.get("head_ref") or snapshot}
    if profile.get("context") != expected_context:
        raise error_type("effective_profile_event_mismatch")
    if profile.get("action") not in expected_actions:
        raise error_type("effective_profile_event_mismatch")
    declared_targets = profile.get("targets")
    if declared_targets is not None:
        if not isinstance(declared_targets, list) or any(
            not isinstance(t, str) or not t for t in declared_targets
        ):
            raise error_type("effective_profile_scope_missing")
        allowed_targets = set(declared_targets)
    else:
        raw_target = profile.get("target")
        allowed_targets = (
            {raw_target} if isinstance(raw_target, str) and raw_target else set()
        )
    if snapshot in {"push", "multi"}:
        covered = all(
            isinstance(target, str) and _target_matches(target, allowed_targets)
            for target in expected_targets
        )
    else:
        covered = expected_targets <= allowed_targets
    if not expected_targets or not covered:
        raise error_type("effective_profile_event_mismatch")


def decode_effective_profile(
    path: Path | str,
    raw: bytes,
    *,
    git: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = SelectionError,
) -> dict[str, Any]:
    try:
        if Path(path).suffix.lower() == ".toml":
            profile = tomllib.loads(raw.decode("utf-8"))
        else:
            profile = identity_wire.decode_document(raw, max_bytes=len(raw)).payload
    except (ValueError, UnicodeError, identity_wire.WireError):
        raise error_type("effective_profile_invalid") from None
    return parse_effective_profile(profile, git=git, error_type=error_type).raw


def parse_effective_profile(
    profile: object,
    *,
    git: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = SelectionError,
) -> ParsedEffectiveProfile:
    """Strictly parse and validate an EffectiveProfile payload for Schema v2.

    Enforces strict types on advisory entries (only non-empty str or dict with
    non-empty str ``name``), strict bool ``allow_inapplicable``, and strictly
    hashable non-empty string ``allowed_inapplicability`` entries.
    """
    if not isinstance(profile, dict):
        raise error_type("effective_profile_invalid")
    profile_ref = profile.get("profile_ref")
    if (
        not isinstance(profile_ref, dict)
        or not isinstance(profile_ref.get("name"), str)
        or not profile_ref.get("name")
        or not isinstance(profile_ref.get("version"), str)
        or not profile_ref.get("version")
    ):
        raise error_type("effective_profile_ref_invalid")
    for field_name in ("profile_revision", "approval_source", "effective_at"):
        value = profile.get(field_name)
        if not isinstance(value, str) or not value:
            raise error_type("effective_profile_authority_missing")
    for field_name in ("context", "action", "target"):
        value = profile.get(field_name)
        if not isinstance(value, str) or not value:
            raise error_type("effective_profile_scope_missing")
    if "phase" in profile and (
        not isinstance(profile["phase"], str) or not profile["phase"]
    ):
        raise error_type("effective_profile_phase_invalid")
    if (
        profile.get("approval_source") not in AUTHORITATIVE_APPROVAL_SOURCES
        or type(profile.get("authority_verified", False)) is not bool
    ):
        raise error_type("effective_profile_authority_untrusted")
    binding_obj = profile.get("approval_binding")
    if (
        not isinstance(binding_obj, dict)
        or binding_obj.get("approval_source") != profile.get("approval_source")
        or binding_obj.get("profile_revision") != profile.get("profile_revision")
    ):
        raise error_type("effective_profile_authority_untrusted")
    if binding_obj.get("approval_digest") != approval_digest(profile):
        raise error_type("effective_profile_digest_mismatch")
    digest = profile.get("profile_sha256")
    if (
        not isinstance(digest, str)
        or not _SHA256_REF_RE.fullmatch(digest)
        or digest != profile_digest(profile)
    ):
        raise error_type("effective_profile_digest_mismatch")
    if "phase" in profile and "target_scope" not in binding_obj:
        raise error_type("effective_profile_phase_scope_missing")
    if "target_scope" in binding_obj:
        t_scope = binding_obj["target_scope"]
        if (
            not isinstance(t_scope, dict)
            or t_scope.get("context") != profile.get("context")
            or t_scope.get("action") != profile.get("action")
            or t_scope.get("target") != profile.get("target")
            or ("phase" in profile and t_scope.get("phase") != profile["phase"])
            or ("phase" not in profile and "phase" in t_scope)
            or (
                "targets" in profile
                and t_scope.get("targets") != profile.get("targets")
            )
        ):
            raise error_type("effective_profile_authority_untrusted")
    if "effective_window" in binding_obj:
        e_win = binding_obj["effective_window"]
        if (
            not isinstance(e_win, dict)
            or e_win.get("effective_at") != profile.get("effective_at")
            or (
                "valid_from" in profile
                and e_win.get("valid_from") != profile.get("valid_from")
            )
            or (
                "valid_until" in profile
                and e_win.get("valid_until") != profile.get("valid_until")
            )
        ):
            raise error_type("effective_profile_authority_untrusted")
    if "declared_domain" in binding_obj:
        d_dom = binding_obj["declared_domain"]
        if (
            not isinstance(d_dom, dict)
            or d_dom.get("domain_complete")
            != bool(profile.get("domain_complete", False))
            or (
                "declared_checks" in profile
                and d_dom.get("declared_checks") != profile.get("declared_checks")
            )
            or (
                "governed_rules" in profile
                and profile["governed_rules"] is not None
                and d_dom.get("governed_rules") != profile.get("governed_rules")
            )
        ):
            raise error_type("effective_profile_authority_untrusted")

    effective_dt = _parse_iso_datetime(profile["effective_at"], error_type=error_type)
    valid_from_dt = (
        _parse_iso_datetime(profile["valid_from"], error_type=error_type)
        if profile.get("valid_from") is not None
        else effective_dt
    )
    valid_until_dt = (
        _parse_iso_datetime(profile["valid_until"], error_type=error_type)
        if profile.get("valid_until") is not None
        else None
    )
    if valid_from_dt > effective_dt:
        raise error_type("effective_profile_time_invalid")
    if valid_until_dt is not None and valid_until_dt < valid_from_dt:
        raise error_type("effective_profile_time_invalid")
    eval_dt = _parse_iso_datetime(profile.get("evaluated_at"), error_type=error_type)
    if eval_dt < effective_dt or eval_dt < valid_from_dt:
        raise error_type("effective_profile_not_active")
    if valid_until_dt is not None and eval_dt > valid_until_dt:
        raise error_type("effective_profile_not_active")

    required = profile.get("required_obligations", [])
    advisory = profile.get("advisory_checks", [])
    if not isinstance(required, list) or not isinstance(advisory, list):
        raise error_type("effective_profile_obligations_invalid")
    raw_allow_inapp = profile.get("allowed_inapplicability", [])
    if not isinstance(raw_allow_inapp, list) or any(
        not isinstance(item, str) or not item for item in raw_allow_inapp
    ):
        raise error_type("effective_profile_obligations_invalid")
    if "declared_checks" in profile:
        declared = profile["declared_checks"]
        if not isinstance(declared, list) or any(
            not isinstance(item, str) or not item for item in declared
        ):
            raise error_type("effective_profile_declared_checks_invalid")
    if "phase" not in profile and any(
        isinstance(o, dict) and "phases" in o for o in list(required) + list(advisory)
    ):
        raise error_type("effective_profile_phase_unresolved")
    for item in required:
        if not isinstance(item, dict):
            raise error_type("effective_profile_obligations_invalid")
        ob_ref = item.get("obligation_ref")
        if not (isinstance(ob_ref, str) and ob_ref) and not (
            isinstance(ob_ref, dict) and ob_ref
        ):
            raise error_type("effective_profile_obligation_ref_invalid")
        kind = item.get("kind", "check")
        if kind not in {"check", "non_check"}:
            raise error_type("effective_profile_obligation_kind_invalid")
        if (
            "allow_inapplicable" in item
            and type(item["allow_inapplicable"]) is not bool
        ):
            raise error_type("effective_profile_obligations_invalid")
        if kind == "check":
            names = item.get("check_names")
            if (
                not isinstance(names, list)
                or not names
                or any(not isinstance(n, str) or not n for n in names)
            ):
                raise error_type("effective_profile_check_names_invalid")
        for opt_list in ("target_refs", "actions", "phases"):
            if opt_list in item:
                vals = item[opt_list]
                if (
                    not isinstance(vals, list)
                    or (opt_list == "phases" and not vals)
                    or any(not isinstance(v, str) or not v for v in vals)
                ):
                    raise error_type("effective_profile_obligations_invalid")
    for item in advisory:
        if isinstance(item, str):
            if not item:
                raise error_type("effective_profile_obligations_invalid")
        elif isinstance(item, dict):
            adv_name = item.get("name")
            if not isinstance(adv_name, str) or not adv_name:
                raise error_type("effective_profile_obligations_invalid")
            for opt_list in ("target_refs", "actions", "phases"):
                if opt_list in item:
                    vals = item[opt_list]
                    if (
                        not isinstance(vals, list)
                        or (opt_list == "phases" and not vals)
                        or any(not isinstance(v, str) or not v for v in vals)
                    ):
                        raise error_type("effective_profile_obligations_invalid")
        else:
            raise error_type("effective_profile_obligations_invalid")
    if git is not None:
        match_profile_event(profile, git, error_type=error_type)
    declared_val = profile.get("declared_checks")
    targets_val = profile.get("targets")
    return ParsedEffectiveProfile(
        raw=profile,
        profile_ref={"name": profile_ref["name"], "version": profile_ref["version"]},
        profile_revision=profile["profile_revision"],
        approval_source=profile["approval_source"],
        effective_at=effective_dt,
        evaluated_at=eval_dt,
        valid_from=valid_from_dt,
        valid_until=valid_until_dt,
        context=profile["context"],
        action=profile["action"],
        target=profile["target"],
        targets=tuple(targets_val) if isinstance(targets_val, list) else None,
        phase=profile.get("phase"),
        required_obligations=tuple(required),
        advisory_checks=tuple(advisory),
        allowed_inapplicability=frozenset(raw_allow_inapp),
        declared_checks=tuple(declared_val) if isinstance(declared_val, list) else None,
        domain_complete=bool(profile.get("domain_complete", False)),
        authority_verified=bool(profile.get("authority_verified", False)),
        profile_sha256=digest,
    )


def verify_profile_authority(
    profile: Mapping[str, Any],
    *,
    selection_rule=None,
    hygiene_rule=None,
    sources_rule=None,
    config_policy=None,
    independent_approval: Mapping[str, Any] | None = None,
    error_type: type[ValueError] = SelectionError,
) -> bool:
    """Verify EffectiveProfile authority against governed policy without self-cycle.

    Distinguishes embedded selection-config approval (where governing
    ``selection_rule_ref`` creates a cryptographic self-reference cycle and is
    refused with ``effective_profile_approval_rule_cycle``) from an explicit
    independent governance approval record supplied out-of-band.
    """
    binding_obj = profile.get("approval_binding") or {}
    try:
        matched_policy = authority_records.lookup_effective_profile_approval(
            config_policy,
            binding_obj.get("approval_digest"),
            phase=profile.get("phase"),
            untrusted_code="effective_profile_authority_untrusted",
        )
    except authority_records.AuthorityError as error:
        raise error_type(error.code) from None

    using_independent = (
        independent_approval is not None
        and isinstance(independent_approval, Mapping)
        and matched_policy is None
    )
    active_policy: Mapping[str, Any] | None = (
        independent_approval if using_independent else matched_policy
    )

    declared_domain = binding_obj.get("declared_domain") or {}
    gov = profile.get("governed_rules")
    if gov is None and isinstance(declared_domain, dict):
        gov = declared_domain.get("governed_rules")
    policy_matched = False
    phase_proven = "phase" not in profile
    if isinstance(active_policy, Mapping):
        policy_phase = active_policy.get("phase")
        if "phase" in profile:
            if policy_phase is not None and policy_phase != profile["phase"]:
                raise error_type("effective_profile_phase_untrusted")
            phase_proven = policy_phase == profile["phase"]
        elif policy_phase is not None:
            raise error_type("effective_profile_phase_untrusted")
        if (
            profile.get("profile_ref") != active_policy.get("profile_ref")
            or profile.get("profile_revision") != active_policy.get("profile_revision")
            or profile.get("approval_source") != active_policy.get("approval_source")
            or binding_obj.get("approval_digest")
            != active_policy.get("approval_digest")
            or (
                active_policy.get("declared_checks") is not None
                and profile.get("declared_checks")
                != active_policy.get("declared_checks")
            )
            or (
                active_policy.get("effective_at") is not None
                and profile.get("effective_at") != active_policy.get("effective_at")
            )
        ):
            raise error_type("effective_profile_authority_untrusted")
        policy_matched = True
        if gov is None and isinstance(active_policy.get("governed_rules"), dict):
            gov = active_policy["governed_rules"]

    # Anti-cycle check: an approval embedded inside ci-selection.toml cannot
    # simultaneously govern the digest of ci-selection.toml itself. An external
    # independent governance approval record does not share that cycle.
    if (
        policy_matched
        and not using_independent
        and isinstance(gov, dict)
        and gov.get("selection_rule_ref")
    ):
        raise error_type("effective_profile_approval_rule_cycle")

    gov_matched = False
    if isinstance(gov, dict):
        if (
            "selection_rule_ref" in gov
            and selection_rule is not None
            and gov.get("selection_rule_ref") != selection_rule
        ):
            raise error_type("effective_profile_domain_binding_mismatch")
        if ("hygiene_rule_ref" in gov or hygiene_rule is not None) and gov.get(
            "hygiene_rule_ref"
        ) != hygiene_rule:
            raise error_type("effective_profile_domain_binding_mismatch")
        if ("sources_rule_ref" in gov or sources_rule is not None) and gov.get(
            "sources_rule_ref"
        ) != sources_rule:
            raise error_type("effective_profile_domain_binding_mismatch")
        gov_matched = bool(
            selection_rule is not None
            and gov.get("selection_rule_ref") == selection_rule
            and gov.get("hygiene_rule_ref") == hygiene_rule
            and gov.get("sources_rule_ref") == sources_rule
        )
    return bool(
        profile.get("authority_verified") is True
        and policy_matched
        and phase_proven
        and (gov is None or gov_matched)
    )


__all__ = [
    "AUTHORITATIVE_APPROVAL_SOURCES",
    "WORKFLOW_SCRIPT_CHECK_NAMES",
    "Config",
    "ImpactGraphObservation",
    "ImpactResolution",
    "ParsedEffectiveProfile",
    "RefDecision",
    "Selection",
    "SelectionError",
    "TargetBinding",
    "TargetIntent",
    "aggregate_selection_from_per_ref",
    "approval_digest",
    "bind_test_targets",
    "check_scope",
    "configured_pytest_target",
    "discovered_test_target",
    "effective_profile_rel_path",
    "effective_tach_graph_digest",
    "effective_workflow_rule_refs_for_tree",
    "evaluate_scope",
    "match_base_prerequisites",
    "match_per_ref_profile_event",
    "match_profile_event",
    "matching_tree_observation",
    "module_for",
    "non_test_check_scopes",
    "observe_effective_profile_for_delete_ref",
    "observe_effective_profile_for_tree",
    "observe_effective_profile_in_dir",
    "observe_tach_impact_graph",
    "observe_tree_members",
    "parse_effective_profile",
    "parse_tach_config_text",
    "parse_tach_graph_text",
    "per_ref_selections_and_scopes",
    "profile_digest",
    "protected_source_content_matches",
    "pytest_native_target",
    "pytest_source_lookup",
    "pytest_source_lookup_from_members",
    "pytest_source_path",
    "pytest_target_arguments",
    "pytest_target_candidates",
    "pytest_target_identity",
    "pytest_target_source_path",
    "pytest_targets_overlap",
    "ref_config_binding",
    "ref_source_snapshot",
    "resolve_hygiene_input",
    "resolve_impact",
    "resolve_sources_input",
    "resolve_target_intents",
    "reverse_closure",
    "select",
    "selection_config_digest",
    "selection_entry_digest",
    "source_check_applicability",
    "tach_file_graph_digest",
    "tach_graph_digest",
    "target_matches",
    "test_inventory_contains",
    "test_modules",
    "tree_content_id",
    "tree_test_modules_from_members",
    "verify_materialized_source_snapshot",
    "verify_per_ref_source_snapshot",
    "verify_profile_authority",
    "verify_protected_source_content",
    "workflow_config_digests_from_tree",
    "workflow_script_check_scopes",
]
