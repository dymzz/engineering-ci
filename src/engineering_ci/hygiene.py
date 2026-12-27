"""Repository hygiene checks with native outcomes; no re-scanning for summaries.

Checks are selected by consumer configuration. A missing tool, malformed command
or failed native check is a failure; an absent applicable input is
``not_applicable``, and advisory findings stay visibly advisory. Domain-specific
source manifests remain consumer rules rather than ECI constants.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from . import check_contract, git_source, native_checks
from ._paths import (
    SourcePathError,
    read_internal_linked_source,
    read_source_file,
    source_file_present,
    stat_source_file,
)
from .configuration import binding
from .configuration import wire as config_wire
from .evidence import process as evidence_process
from .identity.digest import DigestDomain, canonical_digest
from .identity.wire_types.config_hygiene_v1_schema import (
    Docs,
    Forwarding,
    HygieneCheck,
    HygieneConfigWire,
    Lychee,
    Tach,
    Vulture,
)
from .identity.wire_types.declared_config_hygiene_v1_schema import (
    DeclaredHygieneConfigWire,
)

SCHEMA_VERSION: Final = 1
REPORT_KIND = "engineering-ci-hygiene-report"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_OUTPUT = 8000
_DEFAULT_CHECKS: tuple[HygieneCheck, ...] = (
    "whitespace",
    "forwarding",
    "docs",
    "vulture",
    "tach",
)
SUPPORTED_CHECKS: tuple[HygieneCheck, ...] = (*_DEFAULT_CHECKS, "tach_external")
_DEPENDENCY_FILES = frozenset(
    {"uv.lock", "poetry.lock", "pdm.lock", "requirements.txt"}
)
_TOP_KEYS = config_wire.declared_config_fields("config.hygiene", SCHEMA_VERSION)


class HygieneError(ValueError):
    """Configuration cannot produce a trustworthy hygiene run."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class DocsConfig:
    suffixes: tuple[str, ...]
    excluded_prefixes: tuple[str, ...]


@dataclass(frozen=True)
class LycheeConfig:
    executable: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class ForwardingConfig:
    source_prefix: str


@dataclass(frozen=True)
class VultureConfig:
    executable: str
    paths: tuple[str, ...]
    min_confidence: int
    advisory_exit_codes: frozenset[int]


@dataclass(frozen=True)
class TachConfig:
    executable: str
    path: str
    external: bool


@dataclass(frozen=True)
class Config:
    schema_version: Literal[1]
    checks: tuple[HygieneCheck, ...]
    docs: DocsConfig
    lychee: LycheeConfig
    forwarding: ForwardingConfig
    vulture: VultureConfig
    tach: TachConfig


def _hygiene_error_for_path(path: tuple[str | int, ...]) -> str:
    section = path[0]
    if section == "checks":
        return "checks_invalid"
    if section == "docs":
        return "docs_invalid"
    if section == "lychee":
        if len(path) > 1 and path[1] == "executable":
            return "lychee_executable_invalid"
        if len(path) > 1 and path[1] == "arguments":
            return "lychee_arguments_invalid"
        return "lychee_invalid"
    if section == "forwarding":
        if len(path) > 1 and path[1] == "source_prefix":
            return "source_prefix_invalid"
        return "forwarding_invalid"
    if section == "vulture":
        return "vulture_invalid"
    if section == "tach":
        return "tach_invalid"
    return "config_invalid"


def load_config(path) -> Config:
    return _parse_config_bytes(
        binding.read_config_bytes(path, limit=MAX_CONFIG_BYTES, error_type=HygieneError)
    )


def _parse_config_bytes(raw: bytes) -> Config:
    try:
        value = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise HygieneError("config_invalid") from None
    validated = config_wire.validate_config_values(
        value,
        document_kind="config.hygiene",
        schema_version=SCHEMA_VERSION,
        error_type=HygieneError,
        error_for_path=_hygiene_error_for_path,
    )
    return _config_from_values(cast(HygieneConfigWire, validated))


def _config_from_values(value: HygieneConfigWire) -> Config:
    tach: Tach = value.get("tach", {})
    external_enabled = tach.get("external", False)
    if "checks" in value:
        checks: tuple[HygieneCheck, ...] = tuple(value["checks"])
    elif external_enabled:
        checks = (*_DEFAULT_CHECKS, "tach_external")
    else:
        checks = _DEFAULT_CHECKS
    docs: Docs = value.get("docs", {})
    lychee: Lychee = value.get("lychee", {})
    forwarding: Forwarding = value.get("forwarding", {})
    vulture: Vulture = value.get("vulture", {})
    confidence = config_wire.require_strict_int(
        vulture.get("min_confidence", 60),
        error_type=HygieneError,
        code="vulture_invalid",
    )
    advisory = frozenset(
        config_wire.require_strict_int(
            code, error_type=HygieneError, code="vulture_invalid"
        )
        for code in vulture.get("advisory_exit_codes", [3])
    )
    return Config(
        schema_version=SCHEMA_VERSION,
        checks=checks,
        docs=DocsConfig(
            suffixes=tuple(docs.get("suffixes", [".md", ".html"])),
            excluded_prefixes=tuple(docs.get("excluded_prefixes", [])),
        ),
        lychee=LycheeConfig(
            executable=lychee.get("executable", "lychee"),
            arguments=tuple(lychee.get("arguments", [])),
        ),
        forwarding=ForwardingConfig(
            source_prefix=forwarding.get("source_prefix", "src/").rstrip("/") + "/"
        ),
        vulture=VultureConfig(
            executable=vulture.get("executable", "vulture"),
            paths=tuple(vulture.get("paths", ["src"])),
            min_confidence=confidence,
            advisory_exit_codes=advisory,
        ),
        tach=TachConfig(
            executable=tach.get("executable", "tach"),
            path=tach.get("path", "tach.toml"),
            external=external_enabled,
        ),
    )


def _run(argv, root, data=None):
    member_listing = (
        tuple(argv[:2]) in {("git", "ls-tree"), ("git", "ls-files")} and "-z" in argv
    )
    outcome = evidence_process.invoke_native_process(
        argv,
        root,
        data=data,
        strip_env=("SHELLCHECK_OPTS",),
        binary_output=member_listing,
        missing_message_prefix="Command not found",
    )
    assert outcome.completed is not None
    return outcome.completed


def _bounded(value):
    return (value or "")[-MAX_OUTPUT:]


def _result(
    name,
    status,
    *,
    exit_code=None,
    reason=None,
    stdout="",
    stderr="",
    findings=(),
    executable=None,
    observation=None,
):
    result = {
        "name": name,
        "status": status,
        "exit_code": exit_code,
        "reason": reason,
        "stdout": _bounded(stdout),
        "stderr": _bounded(stderr),
        "findings": list(findings),
    }
    if executable is not None:
        result["executable"] = str(executable)
    if observation is not None:
        result["observation"] = observation
    return result


def _pure_reexport(content):
    def is_export_list(node):
        if isinstance(node, ast.Assign):
            return bool(node.targets) and all(
                isinstance(target, ast.Name) and target.id == "__all__"
                for target in node.targets
            )
        return (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        )

    tree = ast.parse(content)
    body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
    ]
    return (
        bool(body)
        and any(isinstance(node, ast.ImportFrom) for node in body)
        and all(
            isinstance(node, (ast.Import, ast.ImportFrom)) or is_export_list(node)
            for node in body
        )
    )


def _tool(
    name,
    argv,
    root,
    runner,
    *,
    data=None,
    advisory=frozenset(),
    failure_reason,
    finding_reason=None,
    changes=None,
    full=False,
    generated_input_paths=(),
    config_ref=None,
    tool_config_ref=None,
):
    bound_input = None
    if changes is not None:
        bound_input = native_checks.resolve_native_check_input(
            name,
            changes,
            root=root,
            full=full,
            executable=str(argv[0]),
            argv=argv,
            generated_input_paths=generated_input_paths,
            config_ref=config_ref,
            extra={"tool_config_ref": tool_config_ref} if tool_config_ref else None,
        )
        run_argv = list(bound_input.argv)
        executable = bound_input.executable or str(argv[0])
    else:
        run_argv = list(argv)
        executable = str(argv[0])
    result = evidence_process.invoke_runner(
        runner, run_argv, root, data=data, pass_data=True
    )
    observation = getattr(result, "observation", None)
    launch = getattr(result, "launch_outcome", None)
    if isinstance(launch, evidence_process.LaunchOutcome) and not launch.started:
        payload = _result(
            name,
            "not_executed",
            exit_code=None,
            reason=launch.spawn_error or "tool_unavailable",
            stdout=result.stdout,
            stderr=result.stderr,
            executable=executable,
            observation=observation,
        )
        payload["execution_started"] = False
        payload["execution_kind"] = "not_started"
        payload["launch_status"] = launch.launch_status
        if bound_input is not None:
            payload["native_check_input"] = {
                "check_name": bound_input.check_name,
                "source_tree": bound_input.source_tree,
                "config_ref": bound_input.config_ref,
                "executable": bound_input.executable,
                "argv": list(bound_input.argv),
                "changed_paths": list(bound_input.changed_paths),
                "deleted_paths": list(bound_input.deleted_paths),
                "generated_input_paths": list(bound_input.generated_input_paths),
                "complete": bound_input.complete,
                "full": bound_input.full,
                **bound_input.extra,
            }
        return payload
    summary = native_checks.reduce_native_diagnostics(
        name,
        exit_code=result.returncode,
        finding_exit_codes=(),
        advisory_exit_codes=advisory,
        unavailable_exit_codes=(127,),
        require_findings_on_finding_exit=False,
        forbid_findings_on_zero=False,
        advisory_reason=finding_reason or failure_reason,
        unavailable_reason="tool_unavailable",
        failure_reason=failure_reason,
    )

    def _with_binding(payload):
        if bound_input is None:
            return payload
        payload["native_check_input"] = {
            "check_name": bound_input.check_name,
            "source_tree": bound_input.source_tree,
            "config_ref": bound_input.config_ref,
            "executable": bound_input.executable,
            "argv": list(bound_input.argv),
            "changed_paths": list(bound_input.changed_paths),
            "deleted_paths": list(bound_input.deleted_paths),
            "generated_input_paths": list(bound_input.generated_input_paths),
            "complete": bound_input.complete,
            "full": bound_input.full,
            **bound_input.extra,
        }
        return payload

    if summary.outcome == "clean":
        return _with_binding(
            _result(
                name,
                "passed",
                exit_code=0,
                stdout=result.stdout,
                stderr=result.stderr,
                executable=executable,
                observation=observation,
            )
        )
    if summary.outcome == "advisory":
        return _with_binding(
            _result(
                name,
                "advisory",
                exit_code=summary.exit_code,
                reason=summary.reason,
                stdout=result.stdout,
                stderr=result.stderr,
                executable=executable,
                observation=observation,
            )
        )
    return _with_binding(
        _result(
            name,
            "failed",
            exit_code=summary.exit_code,
            reason=summary.reason,
            stdout=result.stdout,
            stderr=result.stderr,
            executable=executable,
            observation=observation,
        )
    )


def _active_documents(root, tracked, changed, config):
    documents = {
        path
        for path in tracked | changed
        if path.lower().endswith(config.docs.suffixes)
        and (root / path).is_file()
        and not any(path.startswith(prefix) for prefix in config.docs.excluded_prefixes)
    }
    return documents


def _changed_documents(changed, config):
    return {
        path
        for path in changed
        if path.lower().endswith(config.docs.suffixes)
        and not any(path.startswith(prefix) for prefix in config.docs.excluded_prefixes)
    }


def effective_checks(config: Config) -> tuple[HygieneCheck, ...]:
    """Return configured checks, preserving explicit external enablement once."""
    if config.tach.external and "tach_external" not in config.checks:
        return (*config.checks, "tach_external")
    return tuple(config.checks)


def _normalize_config(loaded: Config) -> HygieneConfigWire:
    return {
        "schema_version": loaded.schema_version,
        "checks": list(effective_checks(loaded)),
        "docs": {
            "suffixes": list(loaded.docs.suffixes),
            "excluded_prefixes": list(loaded.docs.excluded_prefixes),
        },
        "lychee": {
            "executable": loaded.lychee.executable,
            "arguments": list(loaded.lychee.arguments),
        },
        "forwarding": {"source_prefix": loaded.forwarding.source_prefix},
        "vulture": {
            "executable": loaded.vulture.executable,
            "paths": list(loaded.vulture.paths),
            "min_confidence": loaded.vulture.min_confidence,
            "advisory_exit_codes": sorted(loaded.vulture.advisory_exit_codes),
        },
        "tach": {
            "executable": loaded.tach.executable,
            "path": loaded.tach.path,
            "external": loaded.tach.external,
        },
    }


def _identify_config(
    location: binding.ConfigLocation,
    loaded: Config,
    normalized: HygieneConfigWire,
    raw_sha: str,
) -> DeclaredHygieneConfigWire:
    digest = canonical_digest(normalized, DigestDomain.HYGIENE_CONFIG, 1).sha256
    return {
        "path": location.stored_path,
        "sha256": raw_sha,
        "schema_version": loaded.schema_version,
        "policy_scope": location.policy_scope,
        "normalized": normalized,
        "effective_check_config_ref": {
            "name": "engineering-ci.hygiene",
            "version": str(loaded.schema_version),
            "sha256": f"sha256:{digest}",
        },
    }


_CONFIG_CODEC = binding.ConfigCodec(
    _parse_config_bytes,
    _normalize_config,
    _identify_config,
    HygieneError,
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
    """Reconstruct and verify a Hygiene Config from a bound Plan inputs.hygiene entry."""

    def _verify_ref(raw_identity, normalized):
        ref = raw_identity.get("effective_check_config_ref")
        if (
            not isinstance(ref, dict)
            or ref.get("name") != "engineering-ci.hygiene"
            or not isinstance(ref.get("sha256"), str)
        ):
            raise HygieneError("config_identity_invalid")
        try:
            canonical = canonical_digest(
                normalized, DigestDomain.HYGIENE_CONFIG, 1
            ).sha256
        except (TypeError, ValueError) as error:
            raise HygieneError("config_identity_invalid") from error
        if ref["sha256"] != f"sha256:{canonical}":
            raise HygieneError("config_identity_mismatch")

    return config_wire.restore_declared_config(
        identity,
        verify_ref=_verify_ref,
        build_model=_config_from_values,
        error_type=HygieneError,
        verify_roundtrip=lambda model, normalized: (
            _normalize_config(model) == normalized
        ),
        document_kind="declared_config.hygiene",
        schema_version=SCHEMA_VERSION,
        max_bytes=MAX_CONFIG_BYTES,
    )


def _is_dependency_input(path):
    name = path.rsplit("/", 1)[-1]
    return path in _DEPENDENCY_FILES or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def _deleted_paths(changes, paths, root):
    snapshot = getattr(changes, "snapshot", "worktree")
    if snapshot == "worktree":
        return {path for path in paths if not source_file_present(root, path)}
    target_tree = getattr(changes, "execution_tree", None) or getattr(
        changes, "tree", None
    )
    if (
        not paths
        or not isinstance(target_tree, str)
        or not _GIT_OID.fullmatch(target_tree)
    ):
        return set()
    entries, _ = _forwarding_tree_entries(
        target_tree, lambda *args: _run(["git", *args], root), {}, side="current"
    )
    # An unresolved listing leaves the inputs selected for native diagnostics.
    return set(paths).difference(entries) if entries is not None else set()


def check_applicability(changes, config, *, root=None, full=False, code_prefixes=None):
    """One authoritative applicability model shared by selection and hygiene."""
    root = Path(root) if root is not None else Path(".")
    names = effective_checks(config)
    if getattr(changes, "ref_action", None) == "delete":
        return {
            name: {
                "name": name,
                "status": "not_applicable",
                "inputs": [],
                "reason": "remote_ref_deleted",
            }
            for name in names
        }
    if not changes.complete:
        unknown_reason = "git input is incomplete; full applicability unknown"
        return {
            name: {
                "name": name,
                "status": "unknown",
                "inputs": [],
                "reason": unknown_reason,
            }
            for name in names
        }
    paths = sorted({str(path) for path in changes.paths})
    generated_paths = sorted(
        {
            str(path)
            for path in getattr(changes, "generated_paths", ())
            if isinstance(path, str) and path.strip()
        }
    )
    docs_paths = sorted(set(paths) | set(generated_paths))
    deleted = _deleted_paths(changes, paths, root)
    prefixes = tuple(code_prefixes or ("src/", "scripts/", "tests/"))
    vulture_prefixes = tuple(item.rstrip("/") + "/" for item in config.vulture.paths)
    tach_path = config.tach.path.replace("\\", "/")

    def is_code_path(path):
        if path.startswith(prefixes) or path in {tach_path, "pyproject.toml"}:
            return True
        return path.endswith(".py") and any(
            path == item.rstrip("/") or path.startswith(pfx)
            for item, pfx in zip(config.vulture.paths, vulture_prefixes, strict=True)
        )

    code_inputs = [path for path in paths if is_code_path(path)]
    dep_inputs = [path for path in paths if _is_dependency_input(path)]
    ext_inputs = sorted(set(code_inputs) | set(dep_inputs))
    changed_docs = sorted(_changed_documents(set(docs_paths), config))
    removed = bool(deleted)
    forwarding_inputs = [
        path
        for path in paths
        if path.startswith(config.forwarding.source_prefix)
        and path.endswith(".py")
        and not path.endswith("/__init__.py")
        and path not in deleted
    ]
    scopes = {}
    for name in names:
        if name == "whitespace":
            selected = full or bool(paths)
            scopes[name] = {
                "name": name,
                "status": "selected" if selected else "not_applicable",
                "inputs": paths if selected else [],
                "reason": "changed files" if selected else "no_changes",
            }
        elif name == "forwarding":
            selected = full or bool(forwarding_inputs)
            scopes[name] = {
                "name": name,
                "status": "selected" if selected else "not_applicable",
                "inputs": forwarding_inputs,
                "reason": "python source changed" if selected else "no_python_changes",
            }
        elif name == "docs":
            selected = full or bool(changed_docs) or removed
            scopes[name] = {
                "name": name,
                "status": "selected" if selected else "not_applicable",
                "inputs": changed_docs,
                "recheck_all": removed,
                "reason": (
                    "deleted path may break unchanged documents"
                    if removed
                    else "changed documents"
                    if changed_docs
                    else "no document changes"
                ),
            }
        elif name in {"vulture", "tach"}:
            selected = full or bool(code_inputs)
            scopes[name] = {
                "name": name,
                "status": "selected" if selected else "not_applicable",
                "inputs": code_inputs,
                "reason": "code changed" if selected else "no code changes",
            }
        elif name == "tach_external":
            selected = full or bool(ext_inputs)
            scopes[name] = {
                "name": name,
                "status": "selected" if selected else "not_applicable",
                "inputs": ext_inputs,
                "reason": (
                    "code or dependency inputs changed"
                    if selected
                    else "no code or dependency changes"
                ),
            }
    return scopes


def _unborn_base_tree(changes):
    if getattr(changes, "snapshot", None) != "index":
        return None
    baseline = {
        "base_commit": changes.base_commit,
        "base_tree": getattr(changes, "base_tree", None),
        "baseline_status": getattr(changes, "baseline_status", None),
    }
    return (
        baseline["base_tree"]
        if check_contract.is_unborn_index_baseline(baseline)
        else None
    )


def _whitespace(changes, root, runner, paths=None):
    """Run ``git diff --check`` over exactly the declared changed paths.

    When ``paths`` is given the native read set uses ``:(literal)`` pathspecs
    so characters like ``[ ]`` or ``*`` are never glob-expanded to match tracked
    files outside the declared Plan set while preserving ``git diff ...`` argv.
    """
    empty_base = _unborn_base_tree(changes)
    return check_git_whitespace(
        root,
        base=empty_base or changes.base_commit,
        tree=changes.index_tree if empty_base is not None else None,
        paths=paths,
        runner=runner,
    )


def _launch_refusal(completed):
    """Return the failed LaunchOutcome when a subprocess never started, else None."""
    launch = getattr(completed, "launch_outcome", None)
    if isinstance(launch, evidence_process.LaunchOutcome) and not launch.started:
        return launch
    return None


def check_git_whitespace(root, *, base, tree=None, paths=None, runner=_run):
    """Run the native whitespace check against the worktree or a fixed tree."""
    if paths is not None and not paths:
        return _result("whitespace", "not_applicable", reason="no_changed_paths")
    result = evidence_process.invoke_runner(
        runner,
        ["git", *git_source.whitespace_diff_args(base, tree=tree, paths=paths)],
        root,
    )
    refusal = _launch_refusal(result)
    if refusal is not None:
        payload = _result(
            "whitespace",
            "not_executed",
            exit_code=None,
            reason=refusal.spawn_error or "tool_unavailable",
            stdout=result.stdout,
            stderr=result.stderr,
            executable="git",
        )
        payload["execution_started"] = False
        payload["execution_kind"] = "not_started"
        payload["launch_status"] = refusal.launch_status
        return payload
    return whitespace_result(
        result.returncode, stdout=result.stdout, stderr=result.stderr
    )


def whitespace_result(exit_code, *, stdout, stderr):
    if exit_code == 0:
        return _result("whitespace", "passed", exit_code=0, executable="git")
    return _result(
        "whitespace",
        "failed",
        exit_code=exit_code,
        reason="whitespace_errors" if exit_code == 2 else "git_diff_failed",
        stdout=stdout,
        stderr=stderr,
        executable="git",
    )


_GIT_OID = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_REGULAR_GIT_MODES = frozenset({"100644", "100755"})


def _git_blob_oid(content, object_id_length):
    header = f"blob {len(content)}\0".encode("ascii")
    if object_id_length == 40:
        return hashlib.sha1(header + content, usedforsecurity=False).hexdigest()
    return hashlib.sha256(header + content).hexdigest()


def _member_output(result):
    raw = getattr(result, "raw_stdout", None)
    return os.fsencode(result.stdout) if raw is None else raw


def _forwarding_base_tree(base, probe, observation):
    """Resolve a commit-typed base to a readable tree.

    ``^{tree}`` also succeeds for a raw tree object. Forwarding accepts that
    object only after ``^{commit}`` proves the base peels to a commit, which is
    the direct ``hygiene.run`` contract when no upstream commit identity is
    supplied. A missing object stays ``base_odb_unavailable``.
    """
    peeled = probe("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    commit_id = peeled.stdout.strip() if peeled.returncode == 0 else ""
    if peeled.returncode != 0 or not _GIT_OID.fullmatch(commit_id):
        present = probe("cat-file", "-e", "--", base)
        if present.returncode != 0:
            return None, "base_odb_unavailable"
        return None, "base_not_commit"
    observation["base_commit"] = commit_id
    tree = probe("rev-parse", "--verify", "--end-of-options", f"{commit_id}^{{tree}}")
    tree_id = tree.stdout.strip() if tree.returncode == 0 else ""
    if tree.returncode != 0 or not _GIT_OID.fullmatch(tree_id):
        return None, "base_tree_unavailable"
    observation["base_tree"] = tree_id
    return tree_id, None


def _forwarding_tree_entries(tree_id, probe, observation, *, side="base"):
    listed = probe("ls-tree", "-r", "-z", tree_id)
    if listed.returncode != 0:
        return None, f"{side}_tree_unavailable"
    try:
        members = git_source.parse_tree_members(_member_output(listed))
        return {
            member.path: (member.mode, member.kind, member.oid) for member in members
        }, None
    except ValueError as error:
        observation["tree_parse_error"] = str(error)
        return None, f"{side}_tree_listing_invalid"


def _forwarding_index_links(probe):
    """Keep tracked symlink mode even on checkouts with core.symlinks=false."""
    result = probe("ls-files", "--stage", "-z")
    if result.returncode != 0:
        return None
    try:
        members = git_source.parse_index_members(_member_output(result))
    except ValueError:
        return None
    if any(member.stage != 0 for member in members):
        return None
    return {member.path: member.oid for member in members if member.mode == "120000"}


def _observe_forwarding_path_error(root, observation, error):
    observation["worktree_path_status"] = getattr(error, "kind", "unreadable")
    if not isinstance(error, SourcePathError) or error.kind != "link":
        return "forwarding_worktree_file_unreadable"
    observation["link_component"] = error.component.as_posix()
    try:
        target = os.readlink(root / error.component)
        if os.name == "nt" and target.startswith("\\\\?\\"):
            target = target[4:]
            if target.startswith("UNC\\"):
                target = "\\\\" + target[4:]
        target = Path(os.path.abspath(root / error.component.parent / target))
        relative = target.relative_to(Path(os.path.abspath(root)))
    except ValueError:
        observation["link_target_status"] = "outside_source"
    except OSError:
        observation["link_target_status"] = "unverified"
    else:
        if any(part.lower() == ".git" for part in relative.parts):
            observation["link_target_status"] = "outside_source"
        else:
            try:
                stat_source_file(root, relative)
            except (FileNotFoundError, NotADirectoryError):
                observation["link_target_status"] = "missing"
            except OSError:
                observation["link_target_status"] = "unverified"
            else:
                observation["link_target_status"] = "inside_source"
    return "forwarding_worktree_link_unsupported"


class _ProbeLaunchRefusal(Exception):
    """Internal control-flow signal when a forwarding Git probe failed to launch."""

    def __init__(self, refusal: evidence_process.LaunchOutcome) -> None:
        self.refusal = refusal
        super().__init__(refusal.spawn_error or "tool_unavailable")


def _forwarding(candidates, changes, root, runner):
    if not candidates:
        return _result("forwarding", "not_applicable", reason="no_python_changes")
    empty_base = _unborn_base_tree(changes)
    base = empty_base or getattr(changes, "base_commit", None)
    observation = {
        "kind": "git_forwarding_source",
        "requested_base": base,
        "git_context": "unverified",
        "probes": [],
        "paths": [],
    }

    def probe(*args):
        argv = ["git", *args]
        completed = evidence_process.invoke_runner(runner, argv, root)
        refusal = _launch_refusal(completed)
        record = {
            "argv": argv,
            "exit_code": None if refusal is not None else completed.returncode,
            "stderr": _bounded(completed.stderr),
        }
        if refusal is not None:
            record["execution_started"] = False
            record["launch_status"] = refusal.launch_status
            record["spawn_error"] = refusal.spawn_error
        native_observation = getattr(completed, "observation", None)
        if isinstance(native_observation, dict):
            record["observation"] = native_observation
        observation["probes"].append(record)
        if refusal is not None:
            raise _ProbeLaunchRefusal(refusal)
        return completed

    def result(status, reason=None, *, findings=(), launch_status=None):
        entry = _result(
            "forwarding",
            status,
            reason=reason,
            findings=findings,
            executable="git",
            observation=observation,
        )
        if status == "not_executed":
            entry.update(execution_started=False, execution_kind="not_started")
            if launch_status is not None:
                entry["launch_status"] = launch_status
        return entry

    if not isinstance(base, str) or not base.strip():
        return result("not_executed", "base_commit_missing")

    try:
        context = probe("rev-parse", "--is-inside-work-tree", "--show-prefix")
        if context.returncode != 0 or context.stdout.strip() != "true":
            observation["git_context"] = "unavailable"
            observation["git_context_output"] = _bounded(context.stdout)
            return result("not_executed", "forwarding_git_context_unavailable")
        observation["git_context"] = "worktree_root"

        if empty_base is None:
            base_tree, base_failure = _forwarding_base_tree(
                base.strip(), probe, observation
            )
            if base_failure is not None or base_tree is None:
                return result(
                    "failed", base_failure or "forwarding_base_tree_unavailable"
                )
        else:
            base_tree = empty_base
            observation["base_tree"] = base_tree
        entries, tree_failure = _forwarding_tree_entries(base_tree, probe, observation)
        if tree_failure is not None or entries is None:
            return result("failed", tree_failure or "forwarding_base_tree_unavailable")
        current_tree = getattr(changes, "execution_tree", None)
        if current_tree is None and getattr(changes, "snapshot", None) in {
            "commit",
            "index",
            "push",
            "pr_merge",
        }:
            return result("failed", "current_tree_unavailable")
        current_entries = None
        index_links = {}
        if current_tree:
            if not isinstance(current_tree, str) or not _GIT_OID.fullmatch(
                current_tree
            ):
                return result("failed", "forwarding_current_tree_invalid")
            observation["current_tree"] = current_tree
            current_entries, tree_failure = _forwarding_tree_entries(
                current_tree, probe, observation, side="current"
            )
            if tree_failure is not None:
                return result("failed", tree_failure)
        else:
            index_links = _forwarding_index_links(probe)
            if index_links is None:
                return result("failed", "forwarding_index_listing_unavailable")
        findings = []
        for path in candidates:
            # Exact tree-path membership. ``cat-file -e <tree>:<path>`` also fails
            # when the entry exists and its blob is missing, so that exit is not
            # proof of a new module.
            entry = entries.get(path)
            compared = {"path": path, "base_entry": "absent"}
            observation["paths"].append(compared)
            if entry is not None:
                mode, kind, oid = entry
                compared.update(base_entry=kind, base_mode=mode, base_object_oid=oid)
            current_mode = None
            current_oid = ""
            if current_entries is not None:
                current_entry = current_entries.get(path)
                if current_entry is None:
                    return result("failed", "forwarding_current_tree_path_missing")
                current_mode, _, current_oid = current_entry
                compared.update(
                    current_git_mode=current_mode, current_object_oid=current_oid
                )
            elif path in index_links:
                compared["index_mode"] = "120000"
            linked_content = None
            try:
                stat_source_file(root, path)
            except SourcePathError as error:
                if error.kind != "link":
                    return result(
                        "failed", _observe_forwarding_path_error(root, compared, error)
                    )

                target_identity = {}
                link_observations = []
                compared["current_links"] = link_observations

                def validate_link(
                    component, raw_target, *, observations=link_observations
                ):
                    link_oid = _git_blob_oid(raw_target, len(base_tree))
                    observed = {"path": component, "worktree_object_oid": link_oid}
                    observations.append(observed)
                    if current_entries is not None:
                        tree_link = current_entries.get(component)
                        if (
                            tree_link is None
                            or tree_link[:2] != ("120000", "blob")
                            or tree_link[2] != link_oid
                        ):
                            raise SourcePathError(
                                "forwarding_current_link_unbound", Path(component)
                            )
                        if probe("cat-file", "-e", tree_link[2]).returncode != 0:
                            raise SourcePathError(
                                "current_content_unavailable", Path(component)
                            )
                        observed["tree_object_oid"] = tree_link[2]
                    elif component in index_links:
                        observed["index_object_oid"] = index_links[component]

                def validate_target(target, *, identity=target_identity):
                    if current_entries is None:
                        return
                    target_entry = current_entries.get(target)
                    if (
                        target_entry is None
                        or target_entry[0] not in _REGULAR_GIT_MODES
                        or target_entry[1] != "blob"
                    ):
                        raise SourcePathError(
                            "forwarding_target_source_mismatch", Path(target)
                        )
                    if probe("cat-file", "blob", target_entry[2]).returncode != 0:
                        raise SourcePathError(
                            "current_content_unavailable", Path(target)
                        )
                    identity["oid"] = target_entry[2]

                try:
                    linked_content, target, links = read_internal_linked_source(
                        root,
                        path,
                        validate_link=validate_link,
                        validate_target=validate_target,
                    )
                except SourcePathError as link_error:
                    compared["link_error"] = {
                        "kind": link_error.kind,
                        "component": link_error.component.as_posix(),
                    }
                    if link_error.kind in {
                        "forwarding_current_link_unbound",
                        "forwarding_target_source_mismatch",
                        "current_content_unavailable",
                    }:
                        return result("failed", link_error.kind)
                    if link_error.kind in {"link_cycle", "link_depth_exceeded"}:
                        compared["worktree_path_status"] = link_error.kind
                        return result("failed", f"forwarding_{link_error.kind}")
                    if link_error.kind == "link_outside_source":
                        compared.update(
                            worktree_path_status="link",
                            link_component=link_error.component.as_posix(),
                            link_target_status="outside_source",
                        )
                        return result("failed", "forwarding_worktree_link_unsupported")
                    if link_error.kind == "path_changed":
                        compared.update(
                            worktree_path_status="path_changed",
                            link_component=link_error.component.as_posix(),
                        )
                        return result("failed", "forwarding_link_changed")
                    return result(
                        "failed",
                        _observe_forwarding_path_error(root, compared, link_error),
                    )
                except (FileNotFoundError, NotADirectoryError):
                    compared.update(
                        worktree_path_status="link",
                        link_component=error.component.as_posix(),
                        link_target_status="missing",
                    )
                    return result("failed", "forwarding_worktree_link_unsupported")
                except OSError:
                    return result(
                        "failed", _observe_forwarding_path_error(root, compared, error)
                    )
                if not links:
                    return result("failed", "forwarding_link_changed")
                compared["resolved_target_path"] = target
                compared["worktree_file_sha256"] = hashlib.sha256(
                    linked_content
                ).hexdigest()
                if current_entries is not None:
                    target_oid = _git_blob_oid(linked_content, len(base_tree))
                    if target_identity.get("oid") != target_oid:
                        return result("failed", "forwarding_target_source_mismatch")
                    compared["target_object_oid"] = target_oid
            except OSError as error:
                return result(
                    "failed", _observe_forwarding_path_error(root, compared, error)
                )
            if linked_content is None and (
                (current_mode and current_mode not in _REGULAR_GIT_MODES)
                or path in index_links
            ):
                return result("failed", "forwarding_current_git_mode_unsupported")
            if current_entries is not None and linked_content is None:
                current_blob = probe("cat-file", "blob", current_oid)
                if current_blob.returncode != 0:
                    return result("failed", "current_content_unavailable")
            if entry is None:
                continue
            mode, _, oid = entry
            if mode not in _REGULAR_GIT_MODES:
                return result("failed", "forwarding_base_git_mode_unsupported")
            present = probe("cat-file", "-e", oid)
            if present.returncode != 0:
                return result("failed", "base_content_unavailable")
            previous = probe("cat-file", "-p", oid)
            if previous.returncode != 0:
                return result("failed", "base_content_unavailable")
            compared["base_compared_text_sha256"] = hashlib.sha256(
                previous.stdout.encode("utf-8")
            ).hexdigest()
            try:
                current = (
                    linked_content
                    if linked_content is not None
                    else read_source_file(root, path)
                )
                compared["worktree_file_sha256"] = hashlib.sha256(current).hexdigest()
                previous_has_body = bool(ast.parse(previous.stdout).body)
                previous_is_forwarder = _pure_reexport(previous.stdout)
                current_is_forwarder = _pure_reexport(current.decode("utf-8"))
            except (SyntaxError, UnicodeError):
                return result("failed", "module_unparsable")
            except OSError as error:
                return result(
                    "failed", _observe_forwarding_path_error(root, compared, error)
                )
            if current_is_forwarder and previous_has_body and not previous_is_forwarder:
                findings.append(
                    f"{path} became a pure re-export; review the forwarding module"
                )
        if findings:
            return result("advisory", findings=findings)
        return result("passed")
    except _ProbeLaunchRefusal as refused:
        if observation["git_context"] == "unverified":
            observation["git_context"] = "unavailable"
        return result(
            "not_executed",
            refused.refusal.spawn_error or "tool_unavailable",
            launch_status=refused.refusal.launch_status,
        )


def _docs(
    paths,
    tracked,
    changes,
    root,
    runner,
    config,
    full,
    *,
    inventory_ok=True,
    config_ref=None,
):
    changed_docs = _changed_documents(set(paths), config)
    removed = any(not (root / path).exists() for path in paths)
    if not (full or changed_docs or removed):
        return _result("docs", "not_applicable", reason="no_document_changes")
    documents = _active_documents(root, tracked, set(paths), config)
    targets = documents if (full or removed) else documents & changed_docs
    if not targets:
        if not inventory_ok:
            # An unknown/failed tracked-file set is not proof that no document
            # is applicable; the check did not start and must not become a
            # clean not_applicable verdict.
            return {
                **_result("docs", "failed", reason="git_inventory_failed"),
                "execution_started": False,
                "execution_kind": "not_started",
            }
        return _result("docs", "not_applicable", reason="no_applicable_documents")
    # Lychee requires explicit inputs; passing the document set as stdin is
    # not an accepted invocation and fails before any link is checked.
    return _tool(
        "docs",
        [config.lychee.executable, *config.lychee.arguments, *sorted(targets)],
        root,
        runner,
        failure_reason="lychee_findings",
        changes=changes,
        full=full,
        generated_input_paths=getattr(changes, "generated_paths", ()),
        config_ref=config_ref,
    )


def _vulture(
    root, runner, config, code_changed, *, changes=None, full=False, config_ref=None
):
    if not code_changed:
        return _result("vulture", "not_applicable", reason="no_code_changes")
    argv = [
        config.vulture.executable,
        *config.vulture.paths,
        "--min-confidence",
        str(config.vulture.min_confidence),
    ]
    return _tool(
        "vulture",
        argv,
        root,
        runner,
        advisory=config.vulture.advisory_exit_codes,
        failure_reason="vulture_failed",
        finding_reason="vulture_findings",
        changes=changes,
        full=full,
        config_ref=config_ref,
    )


def _tach(
    name,
    root,
    runner,
    config,
    applicable,
    *,
    changes=None,
    full=False,
    config_ref=None,
):
    if not applicable:
        return _result(name, "not_applicable", reason="no_code_changes")
    path = config.tach.path
    try:
        raw = binding.read_config_bytes(
            root / path, limit=MAX_CONFIG_BYTES, error_type=HygieneError
        )
    except HygieneError:
        raw = None
    reason = native_checks.tach_config_discovery_error(root, path, raw)
    if reason is not None:
        return {
            **_result(name, "failed", reason=reason),
            "execution_started": False,
            "execution_kind": "not_started",
        }
    assert raw is not None
    external = name == "tach_external"
    return _tool(
        name,
        [config.tach.executable, "check-external" if external else "check"],
        root,
        runner,
        failure_reason="tach_external_failed" if external else "tach_check_failed",
        changes=changes,
        full=full,
        config_ref=config_ref,
        tool_config_ref={"path": path, "sha256": hashlib.sha256(raw).hexdigest()},
    )


def run(
    changes,
    config,
    *,
    root,
    runner=_run,
    full=False,
    code_prefixes=None,
    config_ref=None,
):
    """Run the configured checks once and return native evidence."""
    root = Path(root)
    # Only a formally bound config identity is evidence. A local schema/path
    # fallback is not that identity and must not be recorded as one.
    bound_config_ref = dict(config_ref) if isinstance(config_ref, Mapping) else None
    paths = [str(path) for path in changes.paths]
    generated = sorted(
        {
            str(path)
            for path in getattr(changes, "generated_paths", ())
            if isinstance(path, str) and path.strip()
        }
    )
    docs_paths = sorted(set(paths) | set(generated))
    report = {
        "schema_version": SCHEMA_VERSION,
        "kind": REPORT_KIND,
        "status": "failed",
        "checks": [],
        "git": {
            "base_ref": changes.base_ref,
            "head_ref": changes.head_ref,
            "base_commit": changes.base_commit,
            **(
                {"base_tree": changes.base_tree}
                if getattr(changes, "base_tree", None)
                else {}
            ),
            "head_commit": changes.head_commit,
            "tree": changes.tree,
            "worktree_dirty": changes.worktree_dirty,
            "changed_paths": paths,
            "generated_input_paths": generated,
        },
    }
    if not changes.complete:
        report["checks"] = [
            _result("git", "failed", reason=f"git_input_{changes.error}")
        ]
        return report
    tracked_result = evidence_process.invoke_runner(
        runner, ["git", "ls-files", "-z"], root
    )
    tracked_refusal = _launch_refusal(tracked_result)
    # The tracked-file inventory is a real native input step of the docs check,
    # not a summary: keep its own launch/exit status and bounded output.
    report["inventory"] = {
        "tool": "git",
        "access": "ls-files",
        "argv": ["git", "ls-files", "-z"],
        "exit_code": None if tracked_refusal is not None else tracked_result.returncode,
        "stdout": _bounded(tracked_result.stdout),
        "stderr": _bounded(tracked_result.stderr),
    }
    if tracked_refusal is not None:
        report["inventory"]["execution_started"] = False
        report["inventory"]["launch_status"] = tracked_refusal.launch_status
        report["inventory"]["spawn_error"] = tracked_refusal.spawn_error
    if isinstance(getattr(tracked_result, "observation", None), dict):
        report["inventory"]["observation"] = tracked_result.observation
    inventory_ok = tracked_refusal is None and tracked_result.returncode == 0
    tracked = (
        {path for path in tracked_result.stdout.split("\0") if path}
        if inventory_ok
        else set()
    )
    applicability = check_applicability(
        changes,
        config,
        root=root,
        full=full,
        code_prefixes=code_prefixes,
    )
    results = []
    for name in effective_checks(config):
        applicable = applicability.get(name, {}).get("status") == "selected"
        if name == "whitespace":
            results.append(_whitespace(changes, root, runner, None if full else paths))
        elif name == "forwarding":
            results.append(
                _forwarding(applicability[name]["inputs"], changes, root, runner)
            )
        elif name == "docs":
            results.append(
                _docs(
                    docs_paths,
                    tracked,
                    changes,
                    root,
                    runner,
                    config,
                    full,
                    inventory_ok=inventory_ok,
                    config_ref=bound_config_ref,
                )
            )
        elif name == "vulture":
            results.append(
                _vulture(
                    root,
                    runner,
                    config,
                    applicable,
                    changes=changes,
                    full=full,
                    config_ref=bound_config_ref,
                )
            )
        elif name in {"tach", "tach_external"}:
            results.append(
                _tach(
                    name,
                    root,
                    runner,
                    config,
                    applicable,
                    changes=changes,
                    full=full,
                    config_ref=bound_config_ref,
                )
            )
    report["checks"] = results
    statuses = {item["status"] for item in results}
    if "failed" in statuses:
        report["status"] = "failed"
    elif "not_executed" in statuses:
        report["status"] = "blocked"
    elif statuses and statuses <= {"not_applicable"}:
        report["status"] = "not_applicable"
    else:
        report["status"] = "passed"
    return report


def _print(value):
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="engineering-ci hygiene",
        description="Run configured repository hygiene checks and print native evidence.",
    )
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=Path("ci-hygiene.toml"))
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run all applicable documents/code checks; it does not run tests",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    config_path = args.config if args.config.is_absolute() else root / args.config
    try:
        config = load_config(config_path)
    except HygieneError as error:
        parser.exit(1, f"hygiene rejected: {error.code}\n")
    report = run(
        git_source.changeset(root, base=args.base, head=args.head),
        config,
        root=root,
        full=args.full,
    )
    if args.json:
        _print(report)
    else:
        print(f"status: {report['status']}")
        for item in report["checks"]:
            print(f"{item['name']}: {item['status']} ({item['reason'] or 'ok'})")
    return 1 if report["status"] in {"failed", "blocked"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
