"""Git impact selection, machine-readable plan and native unittest execution.

The selector lives in this installable package only. Dagger and Actions consume
the plan it produces; they never re-implement impact analysis. Consumer-specific
rules (module/test mapping, non-code inputs, escalation, prerequisites) are
configuration, not code.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Final, Literal, cast, get_args
from uuid import uuid4

from engineering_ci import (
    check_contract,
    expected_checks,
    git_source,
    hygiene,
    plan_contract,
    semconv_registry,
    source_inventory,
    sources,
    workflow_analysis,
)
from engineering_ci._io import ReadContract, observe_bytes
from engineering_ci._paths import (
    read_source_entry,
    read_source_file,
    stat_source_file,
)
from engineering_ci.authority import records as authority_records
from engineering_ci.configuration import binding
from engineering_ci.configuration import wire as config_wire
from engineering_ci.git_source import eci_source_contract
from engineering_ci.identity import wire as identity_wire
from engineering_ci.identity.digest import DigestDomain, canonical_digest
from engineering_ci.identity.wire_types.common_v1_schema import ConfigRef
from engineering_ci.identity.wire_types.config_selection_v1_schema import (
    CheckScope,
    Commit,
    ConsumerRef,
    DependencyEdge,
    EffectiveProfilePolicy,
    Framework,
    OutputRef,
    PrerequisiteAction,
    ProducerRef,
    Push,
    SelectionConfigWire,
    WorkflowChecks,
    ZizmorPersona,
)
from engineering_ci.identity.wire_types.declared_config_selection_v1_schema import (
    DeclaredSelectionConfigWire,
)
from engineering_ci.pytest_tool import run_pytest
from engineering_ci.weaver_tool import RECORD as _WEAVER_TOOL

SCHEMA_VERSION: Final = 1
PLAN_KIND = "engineering-ci-selection-plan"
POST_COMPLETION_PHASE = "post_completion"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TEXT = 512

_FRAMEWORKS = frozenset(get_args(Framework))
_CONFIG_KEYS = config_wire.declared_config_fields("config.selection", SCHEMA_VERSION)


class SelectionError(ValueError):
    """Configuration or Git input cannot produce a trustworthy selection."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class NonCodeRule:
    prefix: str | None
    exact: str | None
    tests: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class CheckScopeConfig:
    docs_suffixes: tuple[str, ...]
    code_prefixes: tuple[str, ...]
    source_prefixes: tuple[str, ...]
    weaver_prefixes: tuple[str, ...] = ()
    workflow_prefixes: tuple[str, ...] = (".github/workflows/",)
    shell_prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkflowChecksConfig:
    actionlint_config: str = ""
    shellcheck_config: str = ""
    zizmor_config: str = ""
    zizmor_persona: ZizmorPersona = ""
    zizmor_offline: bool = True
    shellcheck_inline: bool = True


@dataclass(frozen=True)
class CommitPolicyConfig:
    """Index / pre-commit test selection policy (snapshot ``index``)."""

    select_tests: bool = True


@dataclass(frozen=True)
class PushPolicyConfig:
    new_ref_baseline: str | None = None
    target_baselines: dict[str, str] = field(default_factory=dict)
    effective_profiles: tuple[str, ...] = ()
    select_tests: bool = True


@dataclass(frozen=True)
class Config:
    schema_version: Literal[1]
    tach: str
    tests_dir: str
    src_root: str
    framework: Framework
    escalation_files: frozenset[str]
    escalation_prefixes: tuple[str, ...]
    ignored_files: frozenset[str]
    ignored_prefixes: tuple[str, ...]
    checks: tuple[str, ...]
    module_tests: dict[str, tuple[str, ...]]
    non_code_rules: tuple[NonCodeRule, ...]
    prerequisites: dict[str, tuple[str, ...]]
    prerequisite_actions: dict[str, PrerequisiteAction]
    strict_modules: bool
    coverage_required: bool
    check_scope: CheckScopeConfig
    dependency_edges: tuple[DependencyEdge, ...] = ()
    commit: CommitPolicyConfig = field(default_factory=CommitPolicyConfig)
    push: PushPolicyConfig = field(default_factory=PushPolicyConfig)
    effective_profile_policy: (
        EffectiveProfilePolicy | list[EffectiveProfilePolicy] | None
    ) = None
    workflow_checks: WorkflowChecksConfig = field(default_factory=WorkflowChecksConfig)
    verify_test_dependencies: bool = False


@dataclass(frozen=True)
class ChangeSet:
    root: Path
    base_ref: str
    head_ref: str
    base_commit: str | None
    head_commit: str | None
    tree: str | None
    paths: tuple[str, ...]
    worktree_dirty: bool
    complete: bool
    error: str | None = None
    snapshot: str = "worktree"
    index_tree: str | None = None
    index_file: str | None = None
    merge_tree: str | None = None
    references: tuple[dict, ...] = ()
    base_tip: str | None = None
    source_refusal: str | None = None
    deleted_paths: tuple[str, ...] = ()
    deleted_paths_resolved: bool = False
    generated_paths: tuple[str, ...] = ()
    ref_action: str | None = None
    object_type: str | None = None
    force_push: bool = False
    baseline_status: str | None = None
    non_check_obligations: tuple[str, ...] = ()
    base_tree: str | None = None

    @property
    def execution_tree(self):
        if self.snapshot == "pr_merge":
            return self.merge_tree
        if self.snapshot in {"commit", "push"}:
            return self.tree
        if self.snapshot == "index":
            return self.index_tree
        return None


@dataclass(frozen=True)
class Selection:
    changeset: ChangeSet
    tests: tuple[str, ...]
    checks: tuple[str, ...]
    status: str
    escalated: bool
    escalation_reason: str | None = None
    reasons: dict[str, list[str]] = field(default_factory=dict)
    prerequisites: frozenset[str] = frozenset()
    full_tests: bool = False
    per_ref: tuple[dict, ...] = ()
    base_prerequisites: frozenset[str] | None = None
    tree_observations: tuple[git_source.GitMembers, ...] = field(
        default=(), repr=False, compare=False
    )


def _text(value, name):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_TEXT
        or any(character in value for character in "\0\r\n")
    ):
        raise SelectionError(f"{name}_invalid")
    return value


def _selection_error_for_path(path: tuple[str | int, ...]) -> str:
    section = path[0]
    mapped = {
        "framework": "framework_unsupported",
        "commit": "commit_policy_invalid",
        "push": "push_policy_invalid",
        "effective_profile": "effective_profile_policy_invalid",
        "check_scope": "check_scope_invalid",
        "workflow_checks": "workflow_checks_invalid",
        "non_code_rules": "non_code_rules_invalid",
        "prerequisites": "prerequisites_invalid",
        "prerequisite_actions": "prerequisite_actions_invalid",
        "dependency_edges": "dependency_edges_invalid",
        "module_tests": "module_tests_invalid",
    }
    if isinstance(section, str):
        if section in mapped:
            return mapped[section]
        if section in _CONFIG_KEYS:
            return f"{section}_invalid"
    return "config_invalid"


def _parse_dependency_edges(
    raw_edges: list[DependencyEdge],
) -> tuple[DependencyEdge, ...]:
    parsed: list[DependencyEdge] = []
    pre_pairs = []
    for edge in raw_edges:
        kind = edge["dependency_kind"]
        producer = edge["producer_ref"]
        p_kind = producer["kind"]
        p_name = producer["name"]
        if kind == "data" and p_kind != "prerequisite_action":
            raise SelectionError("dependency_edges_invalid")
        consumer = edge["consumer_ref"]
        c_kind = consumer["kind"]
        if c_kind == "tests" and "name" not in consumer:
            normalized_consumer: ConsumerRef = {"kind": "tests"}
        elif c_kind == "check" and "name" in consumer:
            normalized_consumer = {"kind": "check", "name": consumer["name"]}
        elif (
            kind == "data"
            and c_kind == "execution_report"
            and consumer.get("name") == "artifacts"
        ):
            normalized_consumer = {
                "kind": "execution_report",
                "name": "artifacts",
            }
        else:
            raise SelectionError("dependency_edges_invalid")
        if kind == "pre_execution_pass":
            requires_pass = edge.get("requires_pass", True)
            if requires_pass is not True or edge.get("output_ref") is not None:
                raise SelectionError("dependency_edges_invalid")
            normalized_output: OutputRef | None = None
        else:
            requires_pass = edge.get("requires_pass", True)
            output_ref = edge.get("output_ref")
            if output_ref is None:
                raise SelectionError("dependency_edges_invalid")
            try:
                plan_contract._validate_output_ref(output_ref)
            except plan_contract.PlanError:
                raise SelectionError("dependency_edges_invalid") from None
            normalized_output = {
                "kind": output_ref["kind"],
                "path": output_ref["path"],
            }
            sha256 = output_ref.get("sha256")
            if sha256 is not None:
                normalized_output["sha256"] = sha256
        normalized_producer: ProducerRef = {"kind": p_kind, "name": p_name}
        parsed.append(
            {
                "producer_ref": normalized_producer,
                "consumer_ref": normalized_consumer,
                "dependency_kind": kind,
                "requires_pass": requires_pass,
                "output_ref": normalized_output,
            }
        )
        pre_pairs.append(
            (
                plan_contract._node_key(normalized_producer),
                plan_contract._node_key(normalized_consumer),
            )
        )
    try:
        plan_contract._check_cycles(pre_pairs)
    except plan_contract.PlanError:
        raise SelectionError("dependency_edges_invalid") from None
    return tuple(parsed)


def _parse_config_bytes(raw: bytes) -> Config:
    """Parse and validate raw TOML bytes for one consumer selection config."""
    if len(raw) > MAX_CONFIG_BYTES:
        raise SelectionError("config_too_large")
    try:
        value = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise SelectionError("config_invalid") from None
    validated = config_wire.validate_config_values(
        value,
        document_kind="config.selection",
        schema_version=SCHEMA_VERSION,
        error_type=SelectionError,
        error_for_path=_selection_error_for_path,
    )
    return _config_from_values(cast(SelectionConfigWire, validated))


def _config_from_values(value: SelectionConfigWire) -> Config:
    tach = value.get("tach", "tach.toml")
    tests_dir = value.get("tests_dir", "tests")
    src_root = value.get("src_root", "src")
    framework: Framework = value.get("framework", "unittest")
    module_tests = {
        module: tuple(tests) for module, tests in value.get("module_tests", {}).items()
    }
    parsed_rules: list[NonCodeRule] = []
    for rule in value.get("non_code_rules", []):
        prefix, exact = rule.get("prefix"), rule.get("exact")
        if (prefix is None) == (exact is None):
            raise SelectionError("non_code_rules_invalid")
        parsed_rules.append(
            NonCodeRule(
                prefix=prefix,
                exact=exact,
                tests=tuple(rule["tests"]),
                reason=rule.get("reason", "non-code input"),
            )
        )
    prerequisites = {
        name: tuple(tests) for name, tests in value.get("prerequisites", {}).items()
    }
    prerequisite_actions: dict[str, PrerequisiteAction] = {}
    for name, spec in value.get("prerequisite_actions", {}).items():
        if spec["type"] == "git_commit_present":
            prerequisite_actions[name] = {
                "type": "git_commit_present",
                "commit": spec["commit"],
            }
        elif spec["type"] == "command":
            prerequisite_actions[name] = {
                "type": "command",
                "argv": list(spec["argv"]),
            }
        else:
            try:
                plan_contract.validate_dagger_command(spec)
            except plan_contract.PlanError as error:
                raise SelectionError(error.code) from error
            prerequisite_actions[name] = {
                "type": "dagger_command",
                "argv": list(spec["argv"]),
                "image": spec["image"],
                "platform": spec["platform"],
                "cache": spec["cache"],
            }
    dependency_edges = _parse_dependency_edges(value.get("dependency_edges", []))
    checks = tuple(value.get("checks", ["hygiene", "tach", "vulture"]))
    strict_modules = value.get("strict_modules", True)
    coverage_required = value.get("coverage_required", False)
    scope: CheckScope = value.get("check_scope", {})
    check_scope = CheckScopeConfig(
        docs_suffixes=tuple(scope.get("docs_suffixes", [".md", ".html"])),
        code_prefixes=tuple(scope.get("code_prefixes", ["src/", "scripts/", "tests/"])),
        source_prefixes=tuple(scope.get("source_prefixes", ["data/", "sources/"])),
        weaver_prefixes=tuple(
            scope.get(
                "weaver_prefixes", ["telemetry/", "ci-weaver.toml", ".weaver.toml"]
            )
        ),
        workflow_prefixes=tuple(scope.get("workflow_prefixes", [".github/workflows/"])),
        shell_prefixes=tuple(scope.get("shell_prefixes", [])),
    )
    wf_raw: WorkflowChecks = value.get("workflow_checks", {})
    workflow_checks = WorkflowChecksConfig(
        actionlint_config=wf_raw.get("actionlint_config", ""),
        shellcheck_config=wf_raw.get("shellcheck_config", ""),
        zizmor_config=wf_raw.get("zizmor_config", ""),
        zizmor_persona=wf_raw.get("zizmor_persona", ""),
        zizmor_offline=wf_raw.get("zizmor_offline", True),
        shellcheck_inline=wf_raw.get("shellcheck_inline", True),
    )
    commit_raw: Commit = value.get("commit", {})
    commit_policy = CommitPolicyConfig(
        select_tests=commit_raw.get("select_tests", True)
    )
    push_raw: Push = value.get("push", {})
    push_policy = PushPolicyConfig(
        new_ref_baseline=push_raw.get("new_ref_baseline"),
        target_baselines=dict(push_raw.get("target_baselines", {})),
        effective_profiles=tuple(push_raw.get("effective_profiles", [])),
        select_tests=push_raw.get("select_tests", True),
    )
    effective_profile_policy = _parse_effective_profile_approvals(
        value.get("effective_profile")
    )
    return Config(
        schema_version=SCHEMA_VERSION,
        tach=tach,
        tests_dir=tests_dir,
        src_root=src_root,
        framework=framework,
        escalation_files=frozenset(value.get("escalation_files", [])),
        escalation_prefixes=tuple(value.get("escalation_prefixes", [])),
        ignored_files=frozenset(value.get("ignored_files", [])),
        ignored_prefixes=tuple(value.get("ignored_prefixes", [])),
        checks=checks,
        module_tests=module_tests,
        non_code_rules=tuple(parsed_rules),
        prerequisites=prerequisites,
        prerequisite_actions=prerequisite_actions,
        strict_modules=strict_modules,
        coverage_required=coverage_required,
        check_scope=check_scope,
        verify_test_dependencies=value.get("verify_test_dependencies", False),
        dependency_edges=dependency_edges,
        commit=commit_policy,
        push=push_policy,
        effective_profile_policy=effective_profile_policy,
        workflow_checks=workflow_checks,
    )


def load_config(path) -> Config:
    """Load one consumer selection config; unknown keys are refused."""
    return _parse_config_bytes(
        binding.read_config_bytes(
            path, limit=MAX_CONFIG_BYTES, error_type=SelectionError
        )
    )


def _parse_effective_profile_approvals(
    raw: EffectiveProfilePolicy | list[EffectiveProfilePolicy] | None,
) -> EffectiveProfilePolicy | list[EffectiveProfilePolicy] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return _parse_effective_profile_policy(raw)
    approvals = [_parse_effective_profile_policy(item) for item in raw]
    try:
        authority_records.index_effective_profile_approvals(
            approvals, duplicate_code="effective_profile_policy_duplicate_approval"
        )
    except authority_records.AuthorityError as error:
        raise SelectionError(error.code) from None
    return approvals


def _parse_effective_profile_policy(
    raw: EffectiveProfilePolicy,
) -> EffectiveProfilePolicy:
    prof_ref = raw["profile_ref"]
    name = prof_ref["name"].strip()
    version = prof_ref["version"].strip()
    if not name or not version:
        raise SelectionError("effective_profile_policy_invalid")
    declared = raw.get("declared_checks")
    gov = raw.get("governed_rules")
    return {
        "profile_ref": {
            "name": name,
            "version": version,
        },
        "profile_revision": raw["profile_revision"],
        "approval_source": raw["approval_source"],
        "approval_digest": raw["approval_digest"],
        "effective_at": raw.get("effective_at"),
        "valid_from": raw.get("valid_from"),
        "valid_until": raw.get("valid_until"),
        "domain_complete": raw.get("domain_complete", True),
        "declared_checks": list(declared) if declared is not None else None,
        "governed_rules": dict(gov) if gov is not None else None,
        "phase": raw.get("phase"),
    }


def _json_sha256(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _normalize_config(config: Config) -> SelectionConfigWire:
    push: Push = {
        "new_ref_baseline": config.push.new_ref_baseline,
        "target_baselines": dict(sorted(config.push.target_baselines.items())),
    }
    if config.push.effective_profiles:
        push["effective_profiles"] = list(config.push.effective_profiles)
    if not config.push.select_tests:
        push["select_tests"] = False
    normalized: SelectionConfigWire = {
        "schema_version": config.schema_version,
        "tach": config.tach,
        "tests_dir": config.tests_dir,
        "src_root": config.src_root,
        "framework": config.framework,
        "escalation_files": sorted(config.escalation_files),
        "escalation_prefixes": list(config.escalation_prefixes),
        "ignored_files": sorted(config.ignored_files),
        "ignored_prefixes": list(config.ignored_prefixes),
        "checks": list(config.checks),
        "module_tests": {k: list(v) for k, v in sorted(config.module_tests.items())},
        "non_code_rules": [
            {
                "prefix": r.prefix,
                "exact": r.exact,
                "tests": list(r.tests),
                "reason": r.reason,
            }
            for r in config.non_code_rules
        ],
        "prerequisites": {k: list(v) for k, v in sorted(config.prerequisites.items())},
        "prerequisite_actions": {
            k: cast(PrerequisiteAction, dict(v))
            for k, v in sorted(config.prerequisite_actions.items())
        },
        "strict_modules": config.strict_modules,
        "coverage_required": config.coverage_required,
        "check_scope": {
            "docs_suffixes": list(config.check_scope.docs_suffixes),
            "code_prefixes": list(config.check_scope.code_prefixes),
            "source_prefixes": list(config.check_scope.source_prefixes),
            "weaver_prefixes": list(config.check_scope.weaver_prefixes),
            "workflow_prefixes": list(config.check_scope.workflow_prefixes),
            "shell_prefixes": list(config.check_scope.shell_prefixes),
        },
        "workflow_checks": {
            "actionlint_config": config.workflow_checks.actionlint_config,
            "shellcheck_config": config.workflow_checks.shellcheck_config,
            "zizmor_config": config.workflow_checks.zizmor_config,
            "zizmor_persona": config.workflow_checks.zizmor_persona,
            "zizmor_offline": config.workflow_checks.zizmor_offline,
            "shellcheck_inline": config.workflow_checks.shellcheck_inline,
        },
        "push": push,
        "effective_profile": config.effective_profile_policy,
        "dependency_edges": cast(
            list[DependencyEdge],
            json.loads(json.dumps(list(config.dependency_edges), sort_keys=True)),
        ),
    }
    # Omit commit when select_tests stays at the default True so undeclared
    # consumers keep the same effective_config_ref digest under schema 1.
    if not config.commit.select_tests:
        normalized["commit"] = {"select_tests": False}
    if config.verify_test_dependencies:
        normalized["verify_test_dependencies"] = True
    return normalized


def _config_ref_digest(raw_sha, normalized):
    return canonical_digest(
        {"sha256": raw_sha, "normalized": normalized}, DigestDomain.SELECTION_CONFIG, 1
    ).sha256


def _identify_config(
    location: binding.ConfigLocation,
    config: Config,
    normalized: SelectionConfigWire,
    sha: str,
) -> DeclaredSelectionConfigWire:
    return {
        "path": str(location.declared),
        "sha256": sha,
        "schema_version": config.schema_version,
        "policy_scope": location.policy_scope,
        "normalized": normalized,
        "effective_config_ref": {
            "name": "engineering-ci.selection",
            "version": str(config.schema_version),
            "sha256": f"sha256:{_config_ref_digest(sha, normalized)}",
        },
        "effective_check_config_ref": cast(
            ConfigRef,
            check_contract.rule_ref(
                "engineering-ci.selection",
                config.schema_version,
                path=(
                    location.stored_path
                    if location.root is not None
                    else str(location.declared)
                ),
                digest=sha,
            ),
        ),
    }


_CONFIG_CODEC = binding.ConfigCodec(
    _parse_config_bytes,
    _normalize_config,
    _identify_config,
    SelectionError,
    MAX_CONFIG_BYTES,
)


def bind_config(path, config=None, *, root=None):
    location = (
        path
        if isinstance(path, binding.ConfigLocation)
        else binding.ConfigLocation.resolve(path, root=root)
    )
    return binding.bind_config(location, _CONFIG_CODEC, expected=config)


def config_identity(path, config, *, root=None):
    """Build a canonical, content-addressed identity for ci-selection.toml."""
    return bind_config(path, config, root=root).identity


def verify_config_identity_matches_file(identity, *, root=None, require_file=False):
    """Verify inputs.config normalized fields match disk TOML; fail closed on drift or missing required file."""
    config = config_from_identity(identity)
    raw_path = identity.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        if require_file:
            raise SelectionError("config_identity_file_missing")
        return config
    candidate = Path(raw_path)
    if not candidate.is_absolute() and root is not None:
        candidate = (Path(root) / candidate).resolve()
    elif require_file and not candidate.is_absolute():
        raise SelectionError("config_identity_file_missing")
    if not candidate.is_file():
        if require_file:
            raise SelectionError("config_identity_file_missing")
        return config
    if identity.get("policy_scope") == "repo_target_tree" and root is not None:
        resolved_root = Path(root).resolve()
        try:
            in_root = candidate.resolve().is_relative_to(resolved_root)
        except OSError:
            in_root = False
        if not in_root:
            if require_file:
                raise SelectionError("config_identity_file_outside_root")
            return config
    bound = bind_config(candidate, root=root)
    declared = binding.DeclaredConfig.from_input(identity)
    if bound.identity.get("sha256") != declared.sha256 or not declared.matches_model(
        bound.identity, include_scope=require_file
    ):
        raise SelectionError("config_identity_file_mismatch")
    return config


def config_from_identity(identity):
    """Restore the model carried in Selection wire."""

    def _verify_ref(raw_identity, norm):
        eff_ref = raw_identity.get("effective_config_ref")
        try:
            digest = _config_ref_digest(raw_identity.get("sha256"), norm)
        except (TypeError, ValueError) as error:
            raise SelectionError("config_identity_invalid") from error
        if not isinstance(eff_ref, dict) or eff_ref.get("sha256") != f"sha256:{digest}":
            raise SelectionError("config_identity_mismatch")

    def _build(norm: SelectionConfigWire) -> Config:
        values = cast(SelectionConfigWire, {**norm})
        if "checks" not in norm:
            values["checks"] = []
        scope: CheckScope = {**norm.get("check_scope", {})}
        if "weaver_prefixes" not in scope:
            scope["weaver_prefixes"] = []
            values["check_scope"] = scope
        return _config_from_values(values)

    return config_wire.restore_declared_config(
        identity,
        verify_ref=_verify_ref,
        build_model=_build,
        error_type=SelectionError,
        document_kind="declared_config.selection",
        schema_version=SCHEMA_VERSION,
        max_bytes=MAX_CONFIG_BYTES,
    )


def resolve_new_ref_baseline(
    config=None, *, remote_ref=None, local_ref=None, explicit_baseline=None
):
    """Resolve controlled new-ref baseline from CLI override or ci-selection.toml [push]."""
    if explicit_baseline:
        return explicit_baseline
    push_cfg = getattr(config, "push", None)
    if push_cfg is None:
        return None
    target_ref = str(remote_ref or local_ref or "")
    if target_ref:
        if target_ref in push_cfg.target_baselines:
            return push_cfg.target_baselines[target_ref]
        for pattern, baseline in push_cfg.target_baselines.items():
            if pattern.endswith("/*") and target_ref.startswith(pattern[:-1]):
                return baseline
    return push_cfg.new_ref_baseline


def _git(root, *args, env=None, data=None):
    environment = {**os.environ, **env} if env else None
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=environment,
            input=data,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            ["git", *args], 127, "", "missing executable: git"
        )


def _git_bytes(root, *args, env=None):
    environment = {**os.environ, **env} if env else None
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            check=False,
            env=environment,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            ["git", *args], 127, b"", b"missing executable: git"
        )


def _hidden_worktree_refusal(
    root,
    target_prefix,
    *,
    env=None,
    skip_reason,
    assume_reason,
    error_reason,
):
    tracked = _git(root, "ls-files", "-v", "-z", env=env)
    if tracked.returncode != 0:
        return error_reason
    for entry in tracked.stdout.split("\0"):
        if not entry:
            continue
        tag, path = entry[0], entry[2:]
        if tag != "S" and not tag.islower():
            continue
        blob = _git_bytes(root, "cat-file", "blob", f"{target_prefix}{path}", env=env)
        try:
            content, _ = read_source_entry(root, path)
        except OSError:
            content = None
        if blob.returncode != 0 or content != blob.stdout:
            return skip_reason if tag == "S" else assume_reason
    return None


def index_source_refusal(root, expected_tree, *, index_file=None):
    """One Index source judgment shared by selection and execution.

    Returns an explicit refusal code, or None only when the selected Index tree
    and the worktree bytes consumed by native tools are provably equivalent.
    """
    if not expected_tree:
        return "index_tree_missing"
    if _resolve_git_dir(root) is None:
        return "index_git_check_failed"
    env = (
        {"GIT_INDEX_FILE": str(Path(index_file).resolve())}
        if index_file is not None
        else None
    )
    written = _git(root, "write-tree", env=env)
    if written.returncode != 0:
        return "index_tree_unavailable"
    if written.stdout.strip() != expected_tree:
        return "index_tree_mismatch"
    diff = _git(root, "diff", "--quiet", "--", env=env)
    if diff.returncode == 1:
        return "index_worktree_mismatch"
    if diff.returncode != 0:
        return "index_git_check_failed"
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", env=env)
    if untracked.returncode != 0:
        return "index_git_check_failed"
    if untracked.stdout:
        return "index_untracked_inputs"
    return _hidden_worktree_refusal(
        root,
        ":",
        env=env,
        skip_reason="index_skip_worktree_bytes_mismatch",
        assume_reason="index_assume_unchanged_bytes_mismatch",
        error_reason="index_git_check_failed",
    )


def worktree_tree_refusal(root, expected_tree):
    """Refuse immutable commit/push/pr_merge execution when the worktree diverges."""
    if not expected_tree:
        return "checkout_tree_missing"
    if _resolve_git_dir(root) is None:
        return "source_git_root_mismatch"
    if _tree_of(root, "HEAD") != expected_tree:
        return "checkout_tree_mismatch"
    diff = _git(root, "diff-index", "--quiet", expected_tree, "--")
    if diff.returncode == 1:
        return "worktree_tree_mismatch"
    if diff.returncode != 0:
        return "worktree_git_query_failed"
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked.returncode != 0:
        return "worktree_git_query_failed"
    if untracked.stdout:
        return "worktree_untracked_inputs"
    return _hidden_worktree_refusal(
        root,
        f"{expected_tree}:",
        skip_reason="checkout_skip_worktree_bytes_mismatch",
        assume_reason="checkout_assume_unchanged_bytes_mismatch",
        error_reason="worktree_git_query_failed",
    )


def _rev_parse(root, ref):
    result = _git(root, "rev-parse", "--verify", str(ref))
    if result.returncode:
        return None
    return result.stdout.strip() or None


def _object_type(root, ref):
    result = _git(root, "cat-file", "-t", str(ref))
    if result.returncode:
        return None
    return result.stdout.strip() or None


def _resolve(root, ref):
    result = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if result.returncode:
        return None
    return result.stdout.strip() or None


def _tree_of(root, commit):
    result = _git(root, "rev-parse", "--verify", f"{commit}^{{tree}}")
    return result.stdout.strip() or None if result.returncode == 0 else None


def unborn_index_base(root, *, base="HEAD"):
    """Return Git's empty tree for the current unborn branch, if applicable."""
    branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
    ref = branch.stdout.strip()
    if branch.returncode or not ref.startswith("refs/heads/"):
        return None
    if base not in ("HEAD", ref):
        return None
    if _git(root, "show-ref", "--exists", ref).returncode != 2:
        return None
    empty = _git(root, "mktree", data="")
    return (empty.stdout.strip() or None) if empty.returncode == 0 else None


def worktree_content_binding(root, paths, *, require_files=False):
    """Bind the actual member bytes for a requested Source scope."""
    inventory = source_inventory.observe_members(
        root, paths, link_policy="refuse" if require_files else "internal"
    )
    return source_inventory.content_binding(inventory, require_files=require_files)


def directory_content_id(root, *, version=1):
    """Read a materialized Source using the declared content identity version."""
    inventory = source_inventory.observe_members(root, legacy=version == 1)
    return source_inventory.content_id(inventory, version=version)


def directory_content_id_for(root, declaration):
    return directory_content_id(
        root, version=source_inventory.content_version(declaration)
    )


def verify_protected_source_content(root, declaration, *, git_root=None):
    """Observe Source once and verify declared digest plus v2 protected proof.

    Returns ``(ok, reason, observed_digest, inventory)`` so callers reuse the
    same observation for digest reporting, failure classification, and member
    inventory projection without re-walking or re-reading the Source.
    """
    if not isinstance(declaration, dict):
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


def protected_source_content_matches(root, declaration, *, git_root=None):
    """Require current v2 framing or independent native Tree v2 proof for a legacy v1 declaration."""
    ok, _, _, _ = verify_protected_source_content(root, declaration, git_root=git_root)
    return ok


ZERO_OID = "0" * 40


def _is_zero_oid(value):
    return isinstance(value, str) and len(value) in {40, 64} and set(value) == {"0"}


def _resolve_git_dir(root):
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    top = _git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        return None
    if Path(top.stdout.strip()).resolve() != root:
        return None
    result = _git(root, "rev-parse", "--absolute-git-dir")
    if result.returncode == 0 and result.stdout.strip():
        candidate = Path(result.stdout.strip())
        if candidate.is_dir():
            return candidate
    git_dir = root / ".git"
    return git_dir if git_dir.is_dir() else None


def tree_content_id(root, tree, *, version=1, observation=None):
    """Content identity of a Git tree in the selected wire version."""
    version = source_inventory.content_version({"source_tree_id_version": version})
    root = Path(root).resolve()
    try:
        if version == source_inventory.MEMBER_CONTENT_VERSION:
            return source_inventory.git_content_id(root, tree, observation=observation)
        if _resolve_git_dir(root) is None:
            return None
        with git_source.raw_checkout(root, tree) as (worktree, _env, _format):
            return directory_content_id(worktree, version=version)
    except (OSError, git_source.GitSourceError):
        return None


def parse_pre_push_stdin(text):
    """Parse Git pre-push hook 4-tuple lines into structured ref updates."""
    updates = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 4:
            raise SelectionError("pre_push_input_invalid")
        local_ref, local_oid, remote_ref, remote_oid = parts
        updates.append(
            {
                "local_ref": local_ref,
                "local_oid": local_oid,
                "remote_ref": remote_ref,
                "remote_oid": remote_oid,
                "before": remote_oid,
                "after": local_oid,
            }
        )
    return updates


def _normalize_push_ref(item, default_baseline=None):
    if isinstance(item, dict):
        before = item.get("remote_oid", item.get("before"))
        after = item.get("local_oid", item.get("after"))
        return {
            "before": before,
            "after": after,
            "local_ref": item.get("local_ref"),
            "remote_ref": item.get("remote_ref"),
            "new_ref_baseline": item.get("new_ref_baseline", default_baseline),
        }
    if isinstance(item, (tuple, list)) and len(item) == 4:
        local_ref, local_oid, remote_ref, remote_oid = item
        return {
            "before": remote_oid,
            "after": local_oid,
            "local_ref": local_ref,
            "remote_ref": remote_ref,
            "new_ref_baseline": default_baseline,
        }
    if isinstance(item, (tuple, list)) and len(item) == 2:
        before, after = item
        return {
            "before": before,
            "after": after,
            "local_ref": None,
            "remote_ref": None,
            "new_ref_baseline": default_baseline,
        }
    raise SelectionError("multi_ref_item_invalid")


def changeset_multi(root, refs, *, new_ref_baseline=None, config=None):
    """Union of several push ref updates; execution still requires per-ref runs."""
    root = Path(root)
    normalized_refs = [_normalize_push_ref(item, new_ref_baseline) for item in refs]
    parts = [
        changeset(
            root,
            base=entry["before"] or "",
            head=entry["after"] or "HEAD",
            mode="push",
            before=entry["before"],
            after=entry["after"],
            local_ref=entry["local_ref"],
            remote_ref=entry["remote_ref"],
            new_ref_baseline=entry["new_ref_baseline"],
            config=config,
        )
        for entry in normalized_refs
    ]
    paths = sorted({path for part in parts for path in part.paths})
    deleted_paths = sorted({path for part in parts for path in part.deleted_paths})
    non_check = tuple(
        sorted({ob for part in parts for ob in part.non_check_obligations})
    )
    references = []
    for entry, part in zip(normalized_refs, parts, strict=True):
        before_id = part.base_commit or (
            entry["before"]
            if entry["before"] and not _is_zero_oid(entry["before"])
            else "0" * 40
        )
        after_id = part.head_commit or (
            entry["after"]
            if entry["after"] and not _is_zero_oid(entry["after"])
            else "0" * 40
        )
        source_ref = (
            entry["remote_ref"] or entry["local_ref"] or part.head_ref or after_id
        )
        references.append(
            {
                "local_ref": entry["local_ref"],
                "remote_ref": entry["remote_ref"],
                "source_ref": source_ref,
                "baseline_ref": f"{before_id} -> {after_id}",
                "before": part.base_commit,
                "after": part.head_commit,
                "raw_before": entry["before"],
                "raw_after": entry["after"],
                "tree": part.tree,
                "ref_action": part.ref_action,
                "object_type": part.object_type,
                "force_push": part.force_push,
                "baseline_status": part.baseline_status,
                "non_check_obligations": list(part.non_check_obligations),
                "paths": list(part.paths),
                "deleted_paths": list(part.deleted_paths),
                "complete": part.complete,
                "error": part.error,
            }
        )
    all_complete = all(part.complete for part in parts) and bool(parts)
    return ChangeSet(
        root=root,
        base_ref=",".join(str(entry["before"] or "") for entry in normalized_refs),
        head_ref=",".join(str(entry["after"] or "") for entry in normalized_refs),
        base_commit=None,
        head_commit=None,
        tree=None,
        paths=tuple(paths),
        worktree_dirty=False,
        complete=all_complete,
        error=None if all_complete else "multi_ref_incomplete",
        snapshot="multi",
        references=tuple(references),
        deleted_paths=tuple(deleted_paths),
        deleted_paths_resolved=True,
        non_check_obligations=non_check,
    )


def ref_changeset(root, ref):
    """Build an authoritative per-ref ChangeSet from a multi-ref reference entry."""
    root = Path(root) if root is not None else Path(".")
    ref_action = ref.get("ref_action")
    is_delete = ref_action == "delete"
    ref_complete = bool(ref.get("complete", True))
    if not is_delete and (
        ref.get("baseline_status") in {"unknown", "old_object_unavailable"}
        or ref.get("object_type") in {"blob", "tree", "unknown"}
        or not ref.get("before")
        or not ref.get("after")
        or not ref.get("tree")
    ):
        ref_complete = False
    raw_paths = ref.get("paths")
    raw_deleted = ref.get("deleted_paths")
    return ChangeSet(
        root=root,
        base_ref=str(ref.get("raw_before") or ref.get("before") or ""),
        head_ref=str(
            ref.get("remote_ref")
            or ref.get("local_ref")
            or ref.get("source_ref")
            or ref.get("after")
            or ""
        ),
        base_commit=ref.get("before"),
        head_commit=None if is_delete else ref.get("after"),
        tree=None if is_delete else ref.get("tree"),
        paths=()
        if not isinstance(raw_paths, (list, tuple))
        else tuple(str(p) for p in raw_paths),
        worktree_dirty=False,
        complete=True if is_delete else ref_complete,
        error=ref.get("error")
        or (None if (is_delete or ref_complete) else "ref_incomplete"),
        snapshot="push",
        deleted_paths=()
        if not isinstance(raw_deleted, (list, tuple))
        else tuple(str(p) for p in raw_deleted),
        deleted_paths_resolved="deleted_paths" in ref,
        ref_action=ref_action,
        object_type=ref.get("object_type"),
        force_push=bool(ref.get("force_push", False)),
        baseline_status=ref.get("baseline_status"),
        non_check_obligations=tuple(ref.get("non_check_obligations") or ()),
    )


def _push_changeset(
    root,
    *,
    before=None,
    after=None,
    local_ref=None,
    remote_ref=None,
    new_ref_baseline=None,
):
    head_label = remote_ref or local_ref or (after or "")
    if after and _is_zero_oid(after):
        before_commit = (
            _resolve(root, before) if before and not _is_zero_oid(before) else None
        )
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=before_commit,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=True,
            error=None,
            snapshot="push",
            ref_action="delete",
            object_type="delete",
            baseline_status="not_applicable",
            non_check_obligations=("ref_deletion",),
        )
    after_oid = _rev_parse(root, after) if after else None
    if after_oid is None:
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=None,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=False,
            error="push_ref_unresolved",
            snapshot="push",
            baseline_status="unknown",
        )
    obj_type = _object_type(root, after_oid) or "unknown"
    after_commit = _resolve(root, after_oid)
    if obj_type in {"blob", "tree"} or after_commit is None:
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=None,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=False,
            error="non_commit_object",
            snapshot="push",
            object_type=obj_type,
            baseline_status="unknown",
        )
    target_tree = _tree_of(root, after_commit)
    if before and _is_zero_oid(before):
        if not new_ref_baseline:
            return ChangeSet(
                root=root,
                base_ref="",
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="new_ref_baseline_unknown",
                snapshot="push",
                ref_action="create",
                object_type=obj_type,
                baseline_status="unknown",
            )
        before_commit = _resolve(root, new_ref_baseline)
        if before_commit is None:
            return ChangeSet(
                root=root,
                base_ref=str(new_ref_baseline),
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="new_ref_baseline_unresolved",
                snapshot="push",
                ref_action="create",
                object_type=obj_type,
                baseline_status="unknown",
            )
        base_label = str(new_ref_baseline)
        ref_action = "create"
        force_push = False
        baseline_status = "policy"
    else:
        before_commit = _resolve(root, before) if before else None
        if before_commit is None:
            return ChangeSet(
                root=root,
                base_ref=before or "",
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="old_object_unavailable",
                snapshot="push",
                ref_action="update",
                object_type=obj_type,
                baseline_status="old_object_unavailable",
            )
        ancestor = _git(
            root, "merge-base", "--is-ancestor", before_commit, after_commit
        )
        force_push = ancestor.returncode == 1
        ref_action = "force_update" if force_push else "update"
        base_label = before or ""
        baseline_status = "resolved"
    diff = git_source.observe_changes(root, before_commit, after_commit, "--")
    return ChangeSet(
        root=root,
        base_ref=base_label,
        head_ref=head_label,
        base_commit=before_commit,
        head_commit=after_commit,
        tree=target_tree,
        paths=diff.paths,
        worktree_dirty=False,
        complete=diff.complete,
        error=None if diff.complete else "push_diff_failed",
        snapshot="push",
        deleted_paths=diff.deleted_paths,
        deleted_paths_resolved=diff.complete,
        ref_action=ref_action,
        object_type=obj_type,
        force_push=force_push,
        baseline_status=baseline_status,
    )


def changeset(
    root,
    *,
    base,
    head="HEAD",
    include_worktree=True,
    mode="worktree",
    before=None,
    after=None,
    index_file=None,
    local_ref=None,
    remote_ref=None,
    new_ref_baseline=None,
    config=None,
):
    """Describe the Git snapshot behind a change set.

    Modes: worktree, index, commit, push (before/after), pr (merge tree).
    Immutable snapshots expose execution_tree; mutable ones do not.
    """
    root = Path(root)
    if mode == "push":
        resolved_baseline = resolve_new_ref_baseline(
            config,
            remote_ref=remote_ref,
            local_ref=local_ref,
            explicit_baseline=new_ref_baseline,
        )
        return _push_changeset(
            root,
            before=before,
            after=after,
            local_ref=local_ref,
            remote_ref=remote_ref,
            new_ref_baseline=resolved_baseline,
        )
    head_commit = _resolve(root, head)
    base_tree = (
        unborn_index_base(root, base=base)
        if mode == "index" and head == "HEAD" and head_commit is None
        else None
    )
    if head_commit is None and base_tree is None:
        return ChangeSet(
            root,
            base,
            head,
            None,
            None,
            None,
            (),
            False,
            False,
            "head_unresolved",
            snapshot=mode,
        )
    tree = None
    base_commit = None
    if head_commit is not None:
        tree = _tree_of(root, head_commit)
        merge = _git(root, "merge-base", head_commit, base)
        base_commit = merge.stdout.strip() if merge.returncode == 0 else None
    if base_commit is None and base_tree is None:
        return ChangeSet(
            root,
            base,
            head,
            None,
            head_commit,
            tree,
            (),
            False,
            False,
            "base_unresolved",
            snapshot=mode,
        )
    if mode == "commit":
        diff = git_source.observe_changes(root, base_commit, head_commit, "--")
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            False,
            diff.complete,
            None if diff.complete else "diff_failed",
            snapshot="commit",
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
        )
    if mode == "index":
        baseline = base_commit or base_tree
        index_env = (
            {"GIT_INDEX_FILE": str(Path(index_file).resolve())}
            if index_file is not None
            else None
        )
        write_tree = _git(root, "write-tree", env=index_env)
        index_tree = write_tree.stdout.strip() if write_tree.returncode == 0 else None
        comparison = (baseline, index_tree) if index_tree else ("--cached", baseline)
        diff = git_source.observe_changes(root, *comparison, "--", env=index_env)
        status = git_source.observe_worktree_changes(root, env=index_env)
        if index_tree is None:
            refusal = "index_tree_unavailable"
        elif not diff.complete:
            refusal = "index_diff_failed"
        else:
            refusal = index_source_refusal(root, index_tree, index_file=index_file)
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            bool(status.members),
            diff.complete and refusal is None,
            refusal,
            snapshot="index",
            index_tree=index_tree,
            index_file=str(Path(index_file).resolve())
            if index_file is not None
            else None,
            source_refusal=refusal,
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
            base_tree=base_tree,
            baseline_status="unborn" if base_tree is not None else None,
        )
    if mode == "pr":
        base_tip = _resolve(root, base)
        if base_tip is None:
            return ChangeSet(
                root,
                base,
                head,
                base_commit,
                head_commit,
                tree,
                (),
                False,
                False,
                "base_tip_unresolved",
                snapshot="pr_merge",
            )
        merged = _git(root, "merge-tree", "--write-tree", base_tip, head_commit)
        merge_tree = merged.stdout.splitlines()[0].strip() if merged.stdout else None
        if merged.returncode != 0 or not merge_tree:
            return ChangeSet(
                root,
                base,
                head,
                base_commit,
                head_commit,
                tree,
                (),
                False,
                False,
                "merge_tree_failed" if merged.returncode else "merge_tree_missing",
                snapshot="pr_merge",
                base_tip=base_tip,
            )
        diff = git_source.observe_changes(root, base_tip, merge_tree, "--")
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            False,
            diff.complete,
            None if diff.complete else "diff_failed",
            snapshot="pr_merge",
            merge_tree=merge_tree,
            base_tip=base_tip,
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
        )
    if mode != "worktree":
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            (),
            False,
            False,
            "snapshot_mode_unsupported",
            snapshot=mode,
        )
    diff = git_source.observe_changes(root, base_commit, head_commit, "--")
    paths = set(diff.paths)
    complete = diff.complete
    error = None if complete else "diff_failed"
    worktree_dirty = False
    if include_worktree and head_commit == _resolve(root, "HEAD"):
        status = git_source.observe_worktree_changes(root)
        worktree_dirty = bool(status.members)
        paths.update(status.paths)
        if not status.complete:
            complete, error = False, "worktree_unresolved"
    return ChangeSet(
        root=root,
        base_ref=base,
        head_ref=head,
        base_commit=base_commit,
        head_commit=head_commit,
        tree=tree,
        paths=tuple(sorted(paths)),
        worktree_dirty=worktree_dirty,
        complete=complete,
        error=error,
        snapshot="worktree",
    )


def _normalized(path):
    return path.replace("\\", "/")


def _pytest_source_path(path):
    value = PurePosixPath(_normalized(path))
    if value.is_absolute() or ".." in value.parts or ":" in value.as_posix():
        return None
    return value.as_posix()


def _matching_tree_observation(observations, root, tree):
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


def _observe_tree_members(root, tree):
    """Observe one immutable Git tree once via native git_source.observe_git_members."""
    if not tree:
        return None
    try:
        locator = git_source.locate_source(root, snapshot="commit", tree=tree)
    except (OSError, git_source.GitSourceError):
        return None
    return git_source.observe_git_members(locator, include_trees=True)


def _pytest_source_lookup_from_members(observation):
    """Project pytest target kind lookup from one complete Git tree observation."""
    if observation is None or observation.status != "complete":
        raise SelectionError("pytest_target_tree_unavailable")
    members = {".": "directory"}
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


def _pytest_source_lookup(root, tree=None, *, tree_observation=None):
    """Observe target membership in the requested Source, using Git for a Tree."""
    if tree is not None:
        observation = (
            tree_observation
            if tree_observation is not None and tree_observation.locator.tree == tree
            else _observe_tree_members(root, tree)
        )
        return _pytest_source_lookup_from_members(observation)

    def lookup(path):
        try:
            stat_source_file(root, path)
        except OSError:
            member = root / path
            if member.is_symlink():
                return "other"
            return "directory" if member.is_dir() else None
        return "file"

    return lookup


def _discovered_test_target(path, source_lookup):
    parts = path.with_suffix("").parts
    dotted = ".".join(parts)
    if source_lookup is not None and (
        source_lookup(dotted) is not None or any("." in part for part in parts)
    ):
        return path.as_posix()
    return dotted


def _is_test_module(path, *, pytest):
    if path.suffix != ".py":
        return False
    stem = os.path.normcase(path.stem) if pytest else path.stem
    return stem.startswith("test_") or (pytest and stem.endswith("_test"))


def _test_modules(root, tests_dir_rel, source_lookup):
    relative = Path(tests_dir_rel)
    tests_dir = root / relative
    if not tests_dir.is_dir():
        return ()
    return tuple(
        sorted(
            _discovered_test_target(
                relative / path.relative_to(tests_dir), source_lookup
            )
            for path in tests_dir.rglob("*.py")
            if _is_test_module(path, pytest=source_lookup is not None)
            and path.is_file()
        )
    )


def _tree_test_modules_from_members(observation, tests_dir_rel, source_lookup):
    """Project test module targets from one complete Git tree observation."""
    if observation is None or observation.status != "complete":
        return None
    rel_dir = _normalized(tests_dir_rel).strip("/")
    rel_prefix = PurePosixPath(rel_dir)
    modules = []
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
        if not _is_test_module(p, pytest=source_lookup is not None):
            continue
        if not p.is_relative_to(rel_prefix):
            continue
        modules.append(_discovered_test_target(p, source_lookup))
    return tuple(sorted(modules))


def _configured_pytest_target(target, lookup):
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


def pytest_target_identity(target, lookup, *, configured=False):
    """Resolve a target against Source membership, preserving the node suffix."""
    path, _, node = target.partition("::")
    literal, mapped, package = pytest_target_candidates(target)
    if literal is None:
        normalized = _pytest_source_path(path)
        kind = lookup(normalized) if normalized is not None else None
        return kind or "path", normalized or path, node
    literal_kind = lookup(literal)
    # Already issued Plan labels give the literal path precedence. Configured
    # aliases can instead select the file/package and emit an explicit path.
    if literal_kind and not configured:
        return literal_kind, literal, node
    if mapped and lookup(mapped) == "file":
        return "file", mapped, node
    if package and lookup(f"{package}/__init__.py") == "file":
        return "directory", package, node
    if configured and literal_kind and mapped and "." in literal:
        raise SelectionError(f"pytest_config_target_ambiguous: {literal}")
    return literal_kind or "module", literal, node


def _pytest_targets_overlap(left, right):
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


def _tach_graph_text(text):
    try:
        data = tomllib.loads(text)
    except ValueError:
        raise SelectionError("tach_config_invalid") from None
    modules = data.get("modules", [])
    if not isinstance(modules, list):
        raise SelectionError("tach_config_invalid")
    reverse = {}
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
    return tuple(sorted(reverse)), {name: list(rev) for name, rev in reverse.items()}


def _tach_graph(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise SelectionError("tach_config_invalid") from None
    return _tach_graph_text(text)


def _tree_tach_graph(root, tree, tach_rel_path):
    cat = _git(root, "cat-file", "-p", f"{tree}:{_normalized(tach_rel_path)}")
    if cat.returncode != 0:
        raise SelectionError("tach_config_invalid")
    return _tach_graph_text(cat.stdout)


def _reverse_closure(changed, reverse):
    impacted, stack = set(changed), list(changed)
    while stack:
        current = stack.pop()
        for dependent in reverse.get(current, []):
            if dependent not in impacted:
                impacted.add(dependent)
                stack.append(dependent)
    return impacted


def _test_python_files(
    root: Path, tests_dir: PurePosixPath, *, pytest: bool
) -> dict[str, bytes] | None:
    directory = root / tests_dir
    if not directory.is_dir() or directory.resolve() != directory:
        return None

    def raise_error(error):
        raise error

    files = {}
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


def _declared_pytest_plugins(data: bytes) -> set[str] | None:
    """Read literal module registrations without importing candidate code."""
    tree = ast.parse(data)
    targets = set()
    modules = set()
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


def _pytest_setup_is_impacted(files: dict[str, bytes], impacted: set[str]) -> bool:
    """Keep coverage for conftest imports and declarations loaded during collection."""
    if any(
        os.path.normcase(PurePosixPath(path).name) == "conftest.py" for path in impacted
    ):
        return True
    modules = set()
    for path, data in files.items():
        if b"pytest_plugins" not in data:
            continue
        try:
            names = _declared_pytest_plugins(data)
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


def _bind_pytest_checkout(
    modules,
    *,
    root,
    checkout,
    tree,
    src_root,
    source_checkout,
    overlaid=False,
):
    try:
        if tree and _pytest_source_path(src_root) is None:
            raise SelectionError("pytest_target_source_mismatch")
        native_targets = _host_pytest_targets(modules, root, tree, overlaid=overlaid)
    except SelectionError as error:
        return None, None, None, ("source_refusal", error.code)
    origin = Path(source_checkout or root).resolve()
    managed, contract_refusal = eci_source_contract(checkout, source_checkout=origin)
    if contract_refusal is not None:
        return None, None, None, ("tool_refusal", contract_refusal)
    return native_targets, origin, managed, None


def _rewrite_checkout_pythonpath(environment, root, checkout, tree):
    if checkout != root:
        for key in ("PYTHONPATH", "ECI_PYTEST_SESSION_PYTHONPATH"):
            if key in environment:
                environment[key] = _pytest_bound_pythonpath(
                    environment[key], root, checkout
                )
    if tree:
        environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def _pytest_startup_paths(
    root, candidate, candidate_env, tree, tests_dir, files, src_root
):
    directories = {tests_dir}
    for path in map(PurePosixPath, files):
        if os.path.normcase(path.name) == "conftest.py" and path.parent.is_relative_to(
            tests_dir
        ):
            directories.add(path.parent)
    modules = tuple("./" + directory.as_posix() for directory in sorted(directories))
    environment = dict(candidate_env)
    _rewrite_checkout_pythonpath(environment, root, candidate, tree)
    native_targets, origin, managed, refusal = _bind_pytest_checkout(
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
    capture = {}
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


def _impacted_test_paths(
    root: Path,
    changes: ChangeSet,
    tests_dir: PurePosixPath,
    changed_paths: set[str],
    *,
    pytest: bool,
    src_root: str,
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
                candidate, candidate_env = stack.enter_context(
                    git_source.materialized_tree(root, tree, head=changes.head_commit)
                )
                candidate = candidate.resolve()
            files = _test_python_files(candidate, tests_dir, pytest=pytest)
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
                    "tach==0.35.3",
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
                _pytest_startup_paths(
                    root, candidate, candidate_env, tree, tests_dir, files, src_root
                )
                if pytest
                else set()
            )
            if startup_paths is None:
                return None
            if live and _test_python_files(root, tests_dir, pytest=pytest) != files:
                return None
    except (OSError, ValueError):
        return None

    if not isinstance(mapping, dict):
        return None
    dependents = {}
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
    impacted = _reverse_closure(changed_paths, dependents)
    if pytest and (
        not impacted.isdisjoint(startup_paths)
        or _pytest_setup_is_impacted(files, impacted)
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


def _module_for(path, modules, src_root):
    prefix = _normalized(src_root).rstrip("/") + "/"
    if not path.startswith(prefix):
        return None
    candidate = path[len(prefix) :]
    if "\\" in candidate:
        return None
    candidate = candidate.removesuffix(".py").replace("/", ".")
    matched = None
    for module in modules:
        if (candidate == module or candidate.startswith(module + ".")) and (
            matched is None or len(module) > len(matched)
        ):
            matched = module
    return matched


def _is_ignored(path, config):
    return path in config.ignored_files or any(
        path.startswith(prefix) for prefix in config.ignored_prefixes
    )


def _global_selection_input(path, config):
    return path in config.escalation_files or path.startswith(
        config.escalation_prefixes
    )


def _rules_for(path, config):
    exact = [rule for rule in config.non_code_rules if rule.exact == path]
    if exact:
        return exact
    return [
        rule
        for rule in config.non_code_rules
        if rule.prefix is not None and path.startswith(rule.prefix)
    ]


def _active_check_names(
    changes,
    config,
    root,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    full=False,
):
    return {
        item["name"]
        for item in _non_test_check_scopes(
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


def _selected_dependency_edges(tests, active_checks, base_prerequisites, config):
    if not config.dependency_edges:
        return (), set(base_prerequisites)
    activated = set(base_prerequisites)
    primary = []
    report_edges = []
    non_report_producers = set()
    for edge in config.dependency_edges:
        p_ref = edge["producer_ref"]
        c_ref = edge["consumer_ref"]
        p_key = (p_ref["kind"], p_ref["name"])
        if c_ref["kind"] == "execution_report":
            report_edges.append(edge)
            continue
        non_report_producers.add(p_key)
        if p_ref["kind"] == "check" and p_ref["name"] not in active_checks:
            continue
        consumer_active = (c_ref["kind"] == "tests" and bool(tests)) or (
            c_ref["kind"] == "check" and c_ref["name"] in active_checks
        )
        if not consumer_active:
            continue
        primary.append(edge)
        if p_ref["kind"] == "prerequisite_action":
            activated.add(p_ref["name"])
    active = list(primary)
    has_active_work = bool(tests) or bool(active_checks)
    for edge in report_edges:
        p_ref = edge["producer_ref"]
        p_name = p_ref["name"]
        p_key = (p_ref["kind"], p_name)
        if p_name in activated or (
            p_name not in config.prerequisites
            and p_key not in non_report_producers
            and has_active_work
        ):
            active.append(edge)
            activated.add(p_name)
    return tuple(active), activated


def _escalated(
    changeset,
    config,
    tests,
    reason,
    reasons=None,
    *,
    full_tests=False,
    root=None,
    tree_observations=(),
):
    base_prereqs = frozenset(config.prerequisites)
    activated = set(base_prereqs)
    if config.dependency_edges and root is not None:
        active_checks = _active_check_names(changeset, config, root, full=full_tests)
        _, activated = _selected_dependency_edges(
            tests, active_checks, base_prereqs, config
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
    )


def select(
    changes,
    config,
    *,
    root,
    full=False,
    tach_graph=None,
    all_tests=None,
    tree_observation=None,
):
    """Select tests for one change set; unknown coverage escalates, never passes."""
    if getattr(changes, "source_refusal", None):
        raise SelectionError(changes.source_refusal)
    root = Path(root)
    if getattr(changes, "snapshot", None) == "multi" and getattr(
        changes, "references", ()
    ):
        ref_sels = []
        per_ref_entries = []
        seen_obs = {}
        for index, ref in enumerate(changes.references):
            if not isinstance(ref, dict):
                continue
            ref_cs = ref_changeset(root, ref)
            ref_tree = ref.get("tree")
            ref_sel = select(
                ref_cs,
                config,
                root=root,
                full=full,
                tach_graph=tach_graph,
                all_tests=all_tests,
                tree_observation=seen_obs.get(ref_tree) if ref_tree else None,
            )
            for obs in ref_sel.tree_observations:
                if obs.status == "complete" and obs.locator.tree:
                    seen_obs.setdefault(obs.locator.tree, obs)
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
        merged_tests = tuple(sorted({t for r in ref_sels for t in r.tests}))
        merged_prereqs = frozenset(p for r in ref_sels for p in r.prerequisites)
        merged_base_prereqs = frozenset(
            p
            for r in ref_sels
            for p in (
                r.prerequisites
                if r.base_prerequisites is None
                else r.base_prerequisites
            )
        )
        any_escalated = any(r.escalated for r in ref_sels)
        any_full = any(r.full_tests for r in ref_sels)
        esc_reasons = list(
            dict.fromkeys(r.escalation_reason for r in ref_sels if r.escalation_reason)
        )
        esc_reason = "; ".join(esc_reasons) if esc_reasons else None
        merged_reasons = {}
        for r in ref_sels:
            for k, items in r.reasons.items():
                bucket = merged_reasons.setdefault(k, [])
                for item in items:
                    if item not in bucket:
                        bucket.append(item)
        if any_escalated:
            agg_status = "escalated"
        elif merged_tests:
            agg_status = "targeted"
        elif ref_sels and all(r.status == "not_applicable" for r in ref_sels):
            agg_status = "not_applicable"
        elif any(r.status == "no_tests" for r in ref_sels):
            agg_status = "no_tests"
        else:
            agg_status = "no_changes"
        return Selection(
            changeset=changes,
            tests=merged_tests,
            checks=config.checks,
            status=agg_status,
            escalated=any_escalated,
            escalation_reason=esc_reason,
            reasons=merged_reasons,
            prerequisites=merged_prereqs,
            full_tests=any_full,
            per_ref=tuple(per_ref_entries),
            base_prerequisites=merged_base_prereqs,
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
        )
    exec_tree = getattr(changes, "execution_tree", None)
    tree_obs = None
    if exec_tree:
        if tree_observation is not None and tree_observation.locator.tree == exec_tree:
            tree_obs = tree_observation
        else:
            tree_obs = _observe_tree_members(root, exec_tree)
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
            or _git(root, "cat-file", "-e", f"{exec_tree}^{{tree}}").returncode == 0
        )
    ):
        raise SelectionError("pytest_target_tree_unavailable")
    source_lookup = (
        (
            _pytest_source_lookup_from_members(tree_obs)
            if tree_in_odb
            else _pytest_source_lookup(root, None)
        )
        if config.framework == "pytest"
        else None
    )
    tree_member_paths = None
    if tree_in_odb and tree_obs is not None:
        tree_tests = _tree_test_modules_from_members(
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
    else:
        resolved_all_tests = _test_modules(root, config.tests_dir, source_lookup)
    if full:
        return _escalated(
            changes,
            config,
            resolved_all_tests,
            "Explicitly requested full suite",
            full_tests=True,
            root=root,
            tree_observations=obs_bundle,
        )
    if not changes.complete:
        return _escalated(
            changes,
            config,
            resolved_all_tests,
            f"Git input could not be resolved: {changes.error}",
            root=root,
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
        )
    for path in paths:
        if _global_selection_input(path, config):
            return _escalated(
                changes,
                config,
                resolved_all_tests,
                f"Global configuration modified: {path}",
                root=root,
                tree_observations=obs_bundle,
            )
    try:
        if tree_in_odb and tree_obs is not None:
            modules, reverse = _tree_tach_graph(root, exec_tree, config.tach)
        elif tach_graph is not None:
            modules, reverse = tach_graph
        else:
            modules, reverse = _tach_graph(root / config.tach)
    except SelectionError as error:
        return _escalated(
            changes,
            config,
            resolved_all_tests,
            f"Tach input unavailable: {error.code}",
            root=root,
            tree_observations=obs_bundle,
        )
    deleted_set = set(getattr(changes, "deleted_paths", ()))
    deleted_resolved = bool(getattr(changes, "deleted_paths_resolved", False))
    selected, reasons, changed_modules, unmapped = set(), {}, set(), []

    def add_configured_target(target, reason):
        if source_lookup is not None:
            target = _configured_pytest_target(target, source_lookup)
        selected.add(target)
        reasons.setdefault(target, []).append(reason)

    for path in paths:
        if _is_ignored(path, config):
            continue
        rules = _rules_for(path, config)
        if rules:
            for rule in rules:
                for test in rule.tests:
                    add_configured_target(test, rule.reason)
        test_path = PurePosixPath(path)
        if test_path.is_relative_to(_normalized(config.tests_dir)) and _is_test_module(
            test_path, pytest=source_lookup is not None
        ):
            if deleted_resolved:
                is_deleted_test = path in deleted_set
            elif path in deleted_set:
                is_deleted_test = True
            elif tree_in_odb:
                is_deleted_test = path not in tree_member_paths
            else:
                is_deleted_test = (
                    True
                    if os.name == "nt" and "\\" in path
                    else not (root / path).is_file()
                )
            if is_deleted_test:
                return _escalated(
                    changes,
                    config,
                    resolved_all_tests,
                    f"Test file deleted or renamed: {path}",
                    root=root,
                    tree_observations=obs_bundle,
                )
            test_path = PurePosixPath(path)
            target = _discovered_test_target(test_path, source_lookup)
            selected.add(target)
            reasons.setdefault(target, []).append(
                f"Direct test file modification: {path}"
            )
            continue
        if rules:
            continue
        module = _module_for(path, modules, config.src_root)
        if module:
            changed_modules.add(module)
        else:
            unmapped.append(path)
    if unmapped:
        return _escalated(
            changes,
            config,
            resolved_all_tests,
            f"Unknown or unmapped path changed: {', '.join(unmapped)}",
            {"all": [f"Unmapped: {path}" for path in unmapped]},
            root=root,
            tree_observations=obs_bundle,
        )
    if changed_modules:
        impacted = _reverse_closure(changed_modules, reverse)
        if config.strict_modules:
            missing = sorted(
                module for module in impacted if module not in config.module_tests
            )
            if missing:
                return _escalated(
                    changes,
                    config,
                    resolved_all_tests,
                    f"Python module(s) lack registered test mappings: {', '.join(missing)}",
                    root=root,
                    tree_observations=obs_bundle,
                )
        for module in sorted(impacted):
            for test in config.module_tests.get(module, ()):
                add_configured_target(test, f"Impacted by Python module: {module}")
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
            pytest = source_lookup is not None
            observed = _impacted_test_paths(
                root,
                changes,
                tests_dir,
                test_inputs,
                pytest=pytest,
                src_root=config.src_root,
            )
            native_scope = None
            if observed is None:
                reason = "Test dependency coverage unavailable for the candidate Source"
                if pytest:
                    native_scope = _pytest_source_path(config.tests_dir)
            elif global_inputs := sorted(
                path for path in observed if _global_selection_input(path, config)
            ):
                reason = f"Shared test dependents reach global inputs: {', '.join(global_inputs)}"
                if pytest:
                    native_scope = _pytest_source_path(config.tests_dir)
            else:
                impacted_tests = {
                    _discovered_test_target(PurePosixPath(path), source_lookup)
                    for path in observed
                    if _is_test_module(PurePosixPath(path), pytest=pytest)
                }
                missing = sorted(impacted_tests - selected)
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
                    else resolved_all_tests,
                    reason,
                    full_tests=native_scope is not None,
                    root=root,
                    tree_observations=obs_bundle,
                )
    ordered = tuple(sorted(selected))
    if source_lookup is None:
        base_prereqs = frozenset(
            name
            for name, tests in config.prerequisites.items()
            if selected.intersection(tests)
        )
    else:
        identities = {pytest_target_identity(test, source_lookup) for test in selected}
        base_prereqs = frozenset(
            name
            for name, tests in config.prerequisites.items()
            if any(
                _pytest_targets_overlap(
                    chosen,
                    pytest_target_identity(test, source_lookup, configured=True),
                )
                for test in tests
                for chosen in identities
            )
        )
    prerequisites = set(base_prereqs)
    if config.dependency_edges:
        active_checks = _active_check_names(changes, config, root)
        _, prerequisites = _selected_dependency_edges(
            ordered, active_checks, base_prereqs, config
        )
    return Selection(
        changeset=changes,
        tests=ordered,
        checks=config.checks,
        status="targeted" if ordered else "no_tests",
        escalated=False,
        reasons=reasons,
        prerequisites=frozenset(prerequisites),
        base_prerequisites=base_prereqs,
        tree_observations=obs_bundle,
    )


def _version():
    try:
        return metadata.version("engineering-ci")
    except metadata.PackageNotFoundError:
        return "0+uninstalled"


def _digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _fallback_hygiene_config(config):
    return hygiene.Config(
        schema_version=hygiene.SCHEMA_VERSION,
        checks=hygiene._DEFAULT_CHECKS,
        docs=hygiene.DocsConfig(
            suffixes=config.check_scope.docs_suffixes,
            excluded_prefixes=(),
        ),
        lychee=hygiene.LycheeConfig(
            executable="lychee",
            arguments=("--offline", "--no-progress", "--files-from", "-"),
        ),
        forwarding=hygiene.ForwardingConfig(source_prefix="src/"),
        vulture=hygiene.VultureConfig(
            executable="vulture",
            paths=("src",),
            min_confidence=60,
            advisory_exit_codes=frozenset({3}),
        ),
        tach=hygiene.TachConfig(
            executable="tach",
            path=config.tach,
            external=False,
        ),
    )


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


def _resolve_hygiene_input(
    root,
    config,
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
    return (model if model is not None else _fallback_hygiene_config(config)), bound


def _resolve_sources_input(
    root,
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
    changes,
    config,
    *,
    sources_config=None,
    sources_identity=None,
):
    """Single authoritative applicability rule for the `source` check."""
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


def _non_test_check_scopes(
    changes,
    config,
    root,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    config_path=None,
    full=False,
    effective_profile_changed=False,
):
    """Per-check non-test impact aligned with authoritative Hygiene and Sources configs."""
    if hygiene_config is None:
        hygiene_config, _ = _resolve_hygiene_input(root, config)
    if sources_config is None and sources_identity is None:
        sources_config, bound_sources = _resolve_sources_input(root)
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
    # Incremental Git impact never claims Terminal readiness from filenames.
    # weaver_terminal runs only via an explicit post-completion Plan (PR #78 P1-2).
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
        )
    )
    return scopes


_WORKFLOW_SCRIPT_CHECK_NAMES = frozenset(
    {"actionlint", "shellcheck", "workflow_shellcheck", "zizmor"}
)


def _workflow_rule_slice(config, name):
    """Per-check rule slice whose change invalidates all matching workflow/shell inputs."""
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
    changes,
    config,
    repo_root,
    paths,
    *,
    config_path=None,
    effective_profile_changed=False,
):
    if effective_profile_changed:
        return {name: True for name in _WORKFLOW_SCRIPT_CHECK_NAMES}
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
        return {name: False for name in _WORKFLOW_SCRIPT_CHECK_NAMES}
    base_cfg = None
    if getattr(changes, "base_commit", None):
        res = _git_bytes(repo_root, "show", f"{changes.base_commit}:{sel_rel}")
        if res.returncode == 0:
            try:
                base_cfg = _parse_config_bytes(res.stdout)
            except SelectionError:
                base_cfg = None
    if base_cfg is None:
        return {name: True for name in _WORKFLOW_SCRIPT_CHECK_NAMES}
    return {
        name: _workflow_rule_slice(config, name) != _workflow_rule_slice(base_cfg, name)
        for name in _WORKFLOW_SCRIPT_CHECK_NAMES
    }


def workflow_script_check_scopes(
    changes,
    config,
    root,
    *,
    config_path=None,
    full=False,
    effective_profile_changed=False,
):
    """Per-check applicability for actionlint, shellcheck, workflow_shellcheck and zizmor."""
    scopes = []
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
        if name not in _WORKFLOW_SCRIPT_CHECK_NAMES:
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
            cfg_problems = workflow_analysis.workflow_config_problems(
                config, root=repo_root
            )
            workflow_problems, shell_problems = {}, {}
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


def _check_scope(
    selection,
    config,
    root,
    *,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    config_path=None,
    full=False,
    effective_profile_changed=False,
):
    """Per-check impact aligned with authoritative Hygiene and Sources configs."""
    changes = selection.changeset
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
            "status": selection.status,
            "inputs": list(selection.tests),
            "reason": selection.escalation_reason,
        }
    return [
        test_entry,
        *_non_test_check_scopes(
            changes,
            config,
            root,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            config_path=config_path,
            full=full,
            effective_profile_changed=effective_profile_changed,
        ),
    ]


def _ref_config_binding(
    root,
    tree,
    config_path,
    hygiene_path=None,
    sources_path=None,
    *,
    ref_action=None,
    bound_configs=None,
):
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
    root = Path(root).resolve()
    candidates = [
        ("ci-selection.toml", Path(config_path), True),
        (
            "ci-hygiene.toml",
            Path(hygiene_path) if hygiene_path else root / "ci-hygiene.toml",
            False,
        ),
        (
            "ci-sources.toml",
            Path(sources_path) if sources_path else root / "ci-sources.toml",
            False,
        ),
    ]
    mismatched = []
    policies = {}
    external_policies = []
    repo_policies = []
    for label, candidate, required in candidates:
        bound = (bound_configs or {}).get(label)
        if bound is not None:
            if not bound.is_current():
                raise SelectionError("config_changed_during_read")
            location, observed = bound.location, bound.observation
        else:
            location = binding.ConfigLocation.resolve(candidate, root=root)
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
            shown = git_source._run(root, "show", f"{tree}:{rel}")
            target_tree_sha256 = (
                hashlib.sha256(shown.stdout).hexdigest()
                if shown.returncode == 0
                else None
            )
            try:
                local_text = (
                    raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                )
                normalized_text_sha256 = hashlib.sha256(
                    local_text.encode("utf-8")
                ).hexdigest()
            except UnicodeError:
                local_text = None
                normalized_text_sha256 = None
            target_text = None
            if shown.returncode == 0:
                try:
                    target_text = (
                        shown.stdout.decode("utf-8")
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                    )
                except UnicodeError:
                    target_text = None
            policy_record = {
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
            shown = _git(root, "show", f"{tree}:{rel}")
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


def _selection_entry_digest(entry, *, ref=None, sources_identity=None):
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
    return f"sha256:{_json_sha256(material)}"


def _ref_source_snapshot(
    root,
    ref,
    *,
    config,
    entry,
    sources_identity=None,
    content_version=1,
    tree_observation=None,
):
    """Build a tamper-evident per-Ref source snapshot bound to the target tree."""
    tree = ref.get("tree")
    ref_action = ref.get("ref_action")
    tach_sha256 = None
    tach_graph_digest = None
    tests_modules = []
    tests_digest = None
    source_tree_id = None
    if ref_action == "delete":
        source_origin = "ref_deleted"
    elif tree:
        obs = (
            tree_observation
            if tree_observation is not None and tree_observation.locator.tree == tree
            else _observe_tree_members(root, tree)
        )
        if obs is not None and obs.status == "complete":
            source_tree_id = tree_content_id(
                root, tree, version=content_version, observation=obs
            )
            source_origin = "git_target_tree" if source_tree_id else "unverifiable"
            tach_rel = _normalized(config.tach)
            has_tach = any(
                member.mode != "040000" and member.raw_path == os.fsencode(tach_rel)
                for member in obs.members
            )
            if has_tach:
                cat = _git(root, "cat-file", "-p", f"{tree}:{tach_rel}")
                if cat.returncode == 0:
                    tach_sha256 = hashlib.sha256(cat.stdout.encode("utf-8")).hexdigest()
                    try:
                        tg = _tach_graph_text(cat.stdout)
                        tach_graph_digest = f"sha256:{_json_sha256({'modules': list(tg[0]), 'reverse': {k: list(v) for k, v in sorted(tg[1].items())}})}"
                    except SelectionError:
                        tach_graph_digest = None
            lookup = (
                _pytest_source_lookup_from_members(obs)
                if config.framework == "pytest"
                else None
            )
            tree_tests = _tree_test_modules_from_members(obs, config.tests_dir, lookup)
            tests_modules = list(tree_tests) if tree_tests is not None else []
            tests_digest = f"sha256:{_json_sha256(tests_modules)}"
        else:
            source_origin = "unverifiable"
    else:
        source_origin = "unverifiable"
    selection_digest = _selection_entry_digest(
        entry, ref=ref, sources_identity=sources_identity
    )
    body = {
        "kind": "engineering-ci-per-ref-source-snapshot",
        "schema_version": 1,
        "source_origin": source_origin,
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
        "tach_graph_digest": tach_graph_digest,
        "tests_dir": config.tests_dir,
        "tests_modules": tests_modules,
        "tests_digest": tests_digest,
        "config_binding": entry.get("config_source_binding"),
        "selection_digest": selection_digest,
    }
    return {**body, "snapshot_digest": f"sha256:{_json_sha256(body)}"}


def _test_inventory_contains(selected, inventory, *, pytest):
    if not pytest:
        return set(selected).issubset(inventory)
    labels = set(inventory)
    files = set()
    members = {}
    literal_collisions = set()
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
        # Discovery uses an explicit file on collision. A bare label then
        # cannot prove it names that file without observing the literal.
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
                _pytest_targets_overlap(identity, ("file", file, "")) for file in files
            )
        ):
            return False
    return True


def verify_per_ref_source_snapshot(
    sel_entry,
    *,
    plan_ref=None,
    proj_ref=None,
    inputs=None,
):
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
    expected_snap_digest = f"sha256:{_json_sha256({k: v for k, v in snap.items() if k != 'snapshot_digest'})}"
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
        if (
            not isinstance(tests_modules, list)
            or snap.get("tests_digest") != f"sha256:{_json_sha256(tests_modules)}"
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
        if sel_entry.get("status") not in {"blocked", "not_applicable"}:
            if config_binding.get("status") not in {"verified", "event_shared"}:
                raise SelectionError("expected_per_ref_source_unverifiable")
            config = (inputs or {}).get("config") or {}
            policy = config.get("normalized") or {}
            if not _test_inventory_contains(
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
    expected_sel_digest = _selection_entry_digest(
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


def verify_materialized_source_snapshot(
    sel_entry,
    materialized_root,
    *,
    sel_cfg,
    full=False,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    plan_ref=None,
    proj_ref=None,
    inputs=None,
):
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
                # Separate raw Git ODB target-tree identity from legal UTF-8 LF
                # text equivalence so CRLF checkout -> raw LF materialization
                # and LF checkout -> CRLF checkout verify symmetrically.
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
                # Legacy per-ref snapshot without separated target/text digests.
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
    mat_tach = mat_path / sel_cfg.tach
    tg = None
    if mat_tach.is_file():
        actual_tach_sha = hashlib.sha256(
            mat_tach.read_text(encoding="utf-8").encode("utf-8")
        ).hexdigest()
        if snap.get("tach_sha256") != actual_tach_sha:
            raise SelectionError("expected_per_ref_source_unverifiable")
        try:
            tg = _tach_graph(mat_tach)
            actual_tg_digest = f"sha256:{_json_sha256({'modules': list(tg[0]), 'reverse': {k: list(v) for k, v in sorted(tg[1].items())}})}"
        except SelectionError:
            tg = None
            actual_tg_digest = None
        if snap.get("tach_graph_digest") != actual_tg_digest:
            raise SelectionError("expected_per_ref_source_unverifiable")
    elif (
        snap.get("tach_sha256") is not None or snap.get("tach_graph_digest") is not None
    ):
        raise SelectionError("expected_per_ref_source_unverifiable")
    lookup = _pytest_source_lookup(mat_path) if sel_cfg.framework == "pytest" else None
    mat_tests = list(_test_modules(mat_path, sel_cfg.tests_dir, lookup))
    if mat_tests != list(snap.get("tests_modules") or ()):
        raise SelectionError("expected_per_ref_source_unverifiable")
    if plan_ref is not None:
        ref_cs = ref_changeset(mat_path, plan_ref)
        ref_sel = select(
            ref_cs,
            sel_cfg,
            root=mat_path,
            full=full,
            tach_graph=tg,
            all_tests=tuple(mat_tests),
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
                escalated=True,
                reasons={
                    **ref_sel.reasons,
                    block_reason: config_binding.get("mismatched") or [],
                },
            )
        ref_scope = _check_scope(
            ref_sel,
            sel_cfg,
            mat_path,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            config_path=(inputs or {}).get("config", {}).get("path"),
            full=ref_sel.full_tests,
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
        if (
            sel_entry.get("status") != ref_sel.status
            or sel_entry.get("tests") != list(ref_sel.tests)
            or sel_entry.get("checks") != list(ref_sel.checks)
            or sel_entry.get("check_scope") != ref_scope
        ):
            raise SelectionError("expected_per_ref_source_unverifiable")
    return {
        "origin": "materialized_source_tree",
        "source_tree_id": snap.get("source_tree_id"),
    }


def per_ref_selections_and_scopes(
    references,
    config,
    root,
    *,
    full=False,
    hygiene_config=None,
    sources_config=None,
    sources_identity=None,
    tach_graph=None,
    all_tests=None,
    config_path=None,
    hygiene_config_path=None,
    sources_config_path=None,
    bound_configs=None,
    content_version=1,
    tree_observations=(),
):
    """Run independent per-ref Selection and CheckScope for each ref in a multi-ref push."""
    root = Path(root) if root is not None else Path(".")
    if hygiene_config is None:
        hygiene_config, _ = _resolve_hygiene_input(root, config)
    if sources_config is None and not isinstance(sources_identity, dict):
        sources_config, bound_sources = _resolve_sources_input(root)
        sources_identity = bound_sources.identity if bound_sources is not None else None
    per_ref_entries = []
    per_ref_scopes = []
    observed_trees = {}
    for index, ref in enumerate(references):
        if not isinstance(ref, dict):
            continue
        ref_cs = ref_changeset(root, ref)
        tree = ref.get("tree")
        if ref.get("ref_action") != "delete" and tree:
            ref_tree_obs = observed_trees.get(tree)
            if ref_tree_obs is None:
                ref_tree_obs = _matching_tree_observation(tree_observations, root, tree)
            if ref_tree_obs is None:
                ref_tree_obs = _observe_tree_members(root, tree)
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
            )
        else:
            ref_sel = select(
                ref_cs,
                config,
                root=root,
                full=full,
                tach_graph=tach_graph,
                all_tests=all_tests,
                tree_observation=ref_tree_obs,
            )
        config_binding = _ref_config_binding(
            root,
            tree,
            config_path or root / "ci-selection.toml",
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
                escalated=True,
                reasons={
                    **ref_sel.reasons,
                    block_reason: config_binding["mismatched"],
                },
            )
        ref_scope = _check_scope(
            ref_sel,
            config,
            root,
            hygiene_config=hygiene_config,
            sources_config=sources_config,
            sources_identity=sources_identity,
            config_path=config_path,
            full=ref_sel.full_tests,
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
        source_label = (
            ref.get("source_ref")
            or ref.get("remote_ref")
            or ref.get("local_ref")
            or ref.get("after")
        )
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
        _, ref_effective_prereqs = _selected_dependency_edges(
            ref_sel.tests, ref_active_checks, ref_base_prereqs, config
        )
        entry = {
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
        entry["source_snapshot_ref"] = _ref_source_snapshot(
            root,
            ref,
            config=config,
            entry=entry,
            sources_identity=sources_identity,
            content_version=content_version,
            tree_observation=ref_tree_obs,
        )
        per_ref_entries.append(entry)
        per_ref_scopes.append(ref_scope)
    return per_ref_entries, per_ref_scopes


def _tach_check(root, config, changes):
    if changes.snapshot == "index":
        refusal = index_source_refusal(
            root, changes.execution_tree, index_file=changes.index_file
        )
    elif changes.execution_tree:
        refusal = worktree_tree_refusal(root, changes.execution_tree)
    else:
        refusal = None
    if refusal:
        return {
            "status": "refused",
            "exit_code": 4,
            "stdout": "",
            "stderr": f"execution refused: {refusal}",
            "reason": refusal,
            "tach_sha256": _digest(root / config.tach),
            "source_tree": changes.execution_tree or changes.tree,
            "snapshot": changes.snapshot,
        }
    try:
        result = subprocess.run(
            ["tach", "check"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return {
            "status": "unavailable",
            "exit_code": 127,
            "stdout": "",
            "stderr": "tach not found",
            "tach_sha256": _digest(root / config.tach),
            "source_tree": changes.execution_tree or changes.tree,
            "snapshot": changes.snapshot,
        }
    return {
        "status": "passed" if result.returncode == 0 else "failed",
        "exit_code": result.returncode,
        "stdout": result.stdout[-4000:],
        "stderr": result.stderr[-4000:],
        "tach_sha256": _digest(root / config.tach),
        "source_tree": changes.execution_tree or changes.tree,
        "snapshot": changes.snapshot,
    }


def _graph_validation(selection, config, root, value):
    if value is None:
        return {"status": "not_executed"}
    expected_sha = _digest(root / config.tach)
    expected_tree = selection.changeset.execution_tree or selection.changeset.tree
    if value.get("tach_sha256") != expected_sha:
        return {"status": "untrusted", "reason": "tach_config_mismatch"}
    if value.get("source_tree") != expected_tree:
        return {"status": "untrusted", "reason": "source_tree_mismatch"}
    report = {
        "status": value.get("status", "failed"),
        "exit_code": value.get("exit_code"),
        "tach_sha256": value.get("tach_sha256"),
        "source_tree": value.get("source_tree"),
    }
    if value.get("reason") is not None:
        report["reason"] = value.get("reason")
    return report


def _build_dependency_contract(
    active_edges, effective_prereqs, config, *, declaration, selected_by, reason
):
    if not active_edges:
        return plan_contract.prerequisite_contract(
            effective_prereqs,
            config.prerequisite_actions,
            declaration=declaration,
            selected_by=selected_by,
            reason=reason,
        )
    edges = []
    prereqs_with_edges = set()
    for edge in active_edges:
        p_ref = dict(edge["producer_ref"])
        p_kind, p_name = p_ref["kind"], p_ref["name"]
        if p_kind == "prerequisite_action":
            prereqs_with_edges.add(p_name)
            resolved = plan_contract._supported_action(
                config.prerequisite_actions.get(p_name)
            )
            section = f"prerequisite_actions.{p_name}"
        else:
            resolved = True
            section = "dependency_edges"
        edges.append(
            {
                "producer_ref": p_ref,
                "consumer_ref": dict(edge["consumer_ref"]),
                "dependency_kind": edge["dependency_kind"],
                "requires_pass": edge["requires_pass"],
                "output_ref": (
                    dict(edge["output_ref"])
                    if edge.get("output_ref") is not None
                    else None
                ),
                "source_binding_ref": "git",
                "declaration_ref": {**declaration, "section": section},
                "selection": {
                    "selected_by": selected_by,
                    "escalation_reason": reason,
                },
                "execution_phase": "pre_execution",
                "resolution": "resolved" if resolved else "unresolved",
                "unresolved_reason": (
                    None if resolved else "action_parameters_missing"
                ),
            }
        )
    remaining_prereqs = sorted(effective_prereqs - prereqs_with_edges)
    if remaining_prereqs:
        edges.extend(
            plan_contract.prerequisite_contract(
                remaining_prereqs,
                config.prerequisite_actions,
                declaration=declaration,
                selected_by=selected_by,
                reason=reason,
            )["edges"]
        )
    return plan_contract.graph_contract(edges)


def plan(
    selection,
    *,
    config,
    config_path,
    root,
    tach_validation=None,
    hygiene_config=None,
    hygiene_config_path=None,
    sources_config=None,
    sources_config_path=None,
    effective_profile=None,
    effective_profile_path=None,
):
    """Machine-readable handoff shared by local CLI, Dagger and Actions."""
    root, config_path = Path(root), Path(config_path)
    selected_config = bind_config(config_path, config, root=root)
    config = selected_config.model
    tach_path = root / config.tach
    loaded_hygiene, bound_hygiene = _resolve_hygiene_input(
        root,
        config,
        hygiene_config=hygiene_config,
        hygiene_config_path=hygiene_config_path,
    )
    loaded_sources, bound_sources = _resolve_sources_input(
        root,
        sources_config=sources_config,
        sources_config_path=sources_config_path,
    )
    hygiene_identity = bound_hygiene.identity if bound_hygiene is not None else None
    sources_identity = bound_sources.identity if bound_sources is not None else None
    resolved_profile_path = None
    if effective_profile_path is not None:
        raw_prof_path = Path(effective_profile_path)
        resolved_profile_path = (
            raw_prof_path if raw_prof_path.is_absolute() else root / raw_prof_path
        ).resolve()
    loaded_profile = effective_profile
    if loaded_profile is None and resolved_profile_path is not None:
        loaded_profile = expected_checks.load_effective_profile(resolved_profile_path)
    profile_identity = (
        expected_checks.effective_profile_identity(
            path=resolved_profile_path,
            profile=loaded_profile,
            root=root,
        )
        if loaded_profile is not None
        else None
    )
    try:
        tach_graph = _tach_graph(tach_path)
    except SelectionError:
        tach_graph = None
    lookup = _pytest_source_lookup(root) if config.framework == "pytest" else None
    all_tests = _test_modules(root, config.tests_dir, lookup)
    graph = _graph_validation(selection, config, root, tach_validation)
    profile_changed = False
    if resolved_profile_path is not None:
        try:
            prof_rel = _normalized(
                resolved_profile_path.relative_to(root.resolve()).as_posix()
            )
        except ValueError:
            prof_rel = None
        if prof_rel is not None and prof_rel in set(selection.changeset.paths):
            profile_changed = True
    scope = _check_scope(
        selection,
        config,
        root,
        hygiene_config=loaded_hygiene,
        sources_config=loaded_sources,
        sources_identity=sources_identity,
        config_path=config_path,
        full=selection.full_tests,
        effective_profile_changed=profile_changed,
    )
    active_checks = {
        item["name"]
        for item in scope[1:]
        if item.get("status") in {"selected", "unknown"}
    }
    base_prereqs = (
        selection.prerequisites
        if selection.base_prerequisites is None
        else selection.base_prerequisites
    )
    active_edges, effective_prereqs = _selected_dependency_edges(
        selection.tests, active_checks, base_prereqs, config
    )
    declaration = {
        "path": str(config_path),
        "sha256": selected_config.identity.get("sha256"),
    }
    selected_by = (
        "full"
        if selection.full_tests
        else "escalated"
        if selection.escalated
        else "targeted"
    )
    dependency_contract = _build_dependency_contract(
        active_edges,
        effective_prereqs,
        config,
        declaration=declaration,
        selected_by=selected_by,
        reason=selection.escalation_reason,
    )
    per_ref_entries = ()
    per_ref_scopes = None
    if selection.changeset.snapshot == "multi" and selection.changeset.references:
        per_ref_entries, per_ref_scopes = per_ref_selections_and_scopes(
            selection.changeset.references,
            config,
            root,
            full=selection.full_tests,
            hygiene_config=loaded_hygiene,
            sources_config=loaded_sources,
            sources_identity=sources_identity,
            tach_graph=tach_graph,
            all_tests=all_tests,
            config_path=config_path,
            hygiene_config_path=hygiene_config_path,
            sources_config_path=sources_config_path,
            bound_configs={
                "ci-selection.toml": selected_config,
                "ci-hygiene.toml": bound_hygiene,
                "ci-sources.toml": bound_sources,
            },
            content_version=source_inventory.MEMBER_CONTENT_VERSION,
            tree_observations=selection.tree_observations,
        )
    content_binding = (
        worktree_content_binding(root, selection.changeset.paths)
        if selection.changeset.snapshot == "worktree" and selection.changeset.paths
        else None
    )
    weaver_prefixes_map = {
        "weaver_semantic_conventions": list(config.check_scope.weaver_prefixes)
    }
    wf_digests = workflow_analysis.workflow_config_digests(root, config.workflow_checks)
    expected = expected_checks.derive_expected_checks(
        selection.changeset,
        scope,
        config_path=config_path,
        selection_binding=selected_config,
        content_binding=content_binding,
        hygiene_config=loaded_hygiene,
        hygiene_identity=hygiene_identity,
        sources_config=loaded_sources,
        sources_identity=sources_identity,
        effective_profile=loaded_profile,
        code_prefixes=config.check_scope.code_prefixes,
        source_prefixes=config.check_scope.source_prefixes,
        weaver_prefixes=weaver_prefixes_map,
        selection_config=config,
        per_ref_scopes=per_ref_scopes,
        per_ref_selections=per_ref_entries,
        root=root,
        workflow_config_digests=wf_digests,
    )
    tach_input = {"path": config.tach, "sha256": _digest(tach_path)}
    if tach_graph is not None:
        tach_input["modules"] = list(tach_graph[0])
        tach_input["reverse"] = {k: list(v) for k, v in sorted(tach_graph[1].items())}
    tach_input["all_tests"] = list(all_tests)
    config_id = dict(selected_config.identity)
    if wf_digests or any(c in _WORKFLOW_SCRIPT_CHECK_NAMES for c in config.checks):
        config_id["workflow_config_digests"] = wf_digests
    inputs_payload = {
        "config": config_id,
        "tach": tach_input,
    }
    if hygiene_identity is not None:
        inputs_payload["hygiene"] = hygiene_identity
    if sources_identity is not None:
        inputs_payload["sources"] = sources_identity
    if profile_identity is not None:
        inputs_payload["effective_profile"] = profile_identity
    generator_payload = {
        "name": "engineering-ci",
        "version": _version(),
        "config_sha256": selected_config.identity.get("sha256"),
        "tach_sha256": _digest(tach_path),
    }
    if loaded_profile is not None:
        generator_payload["effective_profile_sha256"] = loaded_profile.get(
            "profile_sha256"
        )
    selection_payload = {
        "status": selection.status,
        "tests": list(selection.tests),
        "checks": list(selection.checks),
        "prerequisites": sorted(effective_prereqs),
        "escalated": selection.escalated,
        "escalation_reason": selection.escalation_reason,
        "full_tests": selection.full_tests,
        "framework": config.framework,
        "tests_dir": config.tests_dir,
        "src_root": config.src_root,
        "code_prefixes": list(config.check_scope.code_prefixes),
        "source_prefixes": list(config.check_scope.source_prefixes),
        "weaver_prefixes": weaver_prefixes_map,
        "coverage_required": config.coverage_required,
        "tach_graph_validation": graph,
        "requires_tach_check": True,
        "reasons": {
            name: list(items) for name, items in sorted(selection.reasons.items())
        },
    }
    if per_ref_entries:
        selection_payload["per_ref"] = list(per_ref_entries)
    for observed in (selected_config, bound_hygiene, bound_sources):
        if observed is not None and not observed.is_current():
            raise SelectionError("config_changed_during_read")
    return {
        "schema_version": plan_contract.PLAN_VERSION,
        "kind": PLAN_KIND,
        "dependency_contract": dependency_contract,
        "generator": generator_payload,
        "git": {
            "repo_root": str(root.resolve()),
            "base_ref": selection.changeset.base_ref,
            "head_ref": selection.changeset.head_ref,
            "base_commit": selection.changeset.base_commit,
            **(
                {"base_tree": selection.changeset.base_tree}
                if selection.changeset.base_tree is not None
                else {}
            ),
            "base_tip": selection.changeset.base_tip,
            "head_commit": selection.changeset.head_commit,
            "tree": selection.changeset.tree,
            "worktree_dirty": selection.changeset.worktree_dirty,
            "snapshot": selection.changeset.snapshot,
            "index_tree": selection.changeset.index_tree,
            "index_file": selection.changeset.index_file,
            "merge_tree": selection.changeset.merge_tree,
            "execution_tree": selection.changeset.execution_tree,
            "references": list(selection.changeset.references),
            "changed_paths": list(selection.changeset.paths),
            "deleted_paths": list(selection.changeset.deleted_paths),
            "ref_action": selection.changeset.ref_action,
            "object_type": selection.changeset.object_type,
            "force_push": selection.changeset.force_push,
            "baseline_status": selection.changeset.baseline_status,
            "non_check_obligations": list(selection.changeset.non_check_obligations),
            "content_binding": content_binding,
            "source_tree_id": (
                tree_content_id(
                    root,
                    selection.changeset.execution_tree,
                    version=source_inventory.MEMBER_CONTENT_VERSION,
                    observation=_matching_tree_observation(
                        selection.tree_observations,
                        root,
                        selection.changeset.execution_tree,
                    ),
                )
                if selection.changeset.execution_tree
                else None
            ),
            "source_tree_id_version": source_inventory.MEMBER_CONTENT_VERSION,
        },
        "selection": selection_payload,
        "check_scope": scope,
        "expected_checks": expected,
        "prerequisite_actions": {
            name: dict(spec)
            for name, spec in sorted(config.prerequisite_actions.items())
        },
        "inputs": inputs_payload,
    }


def _relative_source_path(root, path):
    root = Path(root).resolve()
    value = Path(path)
    resolved = value.resolve() if value.is_absolute() else (root / value).resolve()
    if not resolved.is_relative_to(root):
        raise SelectionError("post_completion_path_escapes_source")
    return resolved.relative_to(root).as_posix(), resolved


def _file_binding(root, path):
    relative, resolved = _relative_source_path(root, path)
    if not resolved.is_file():
        raise SelectionError("post_completion_input_missing")
    return {"path": relative, "sha256": _digest(resolved)}


def _registry_closure(root, registry_rel, manifest_rel):
    """Bind Registry directory via the existing per-file manifest contract."""
    manifest = _file_binding(root, manifest_rel)
    try:
        expected = json.loads((root / manifest["path"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise SelectionError("post_completion_registry_manifest_invalid") from None
    if not isinstance(expected, dict) or not expected:
        raise SelectionError("post_completion_registry_manifest_invalid")
    reg_rel, reg_path = _relative_source_path(root, registry_rel)
    if not reg_path.is_dir():
        raise SelectionError("post_completion_input_missing")
    actual = {}
    for path in sorted(
        reg_path.rglob("*"), key=lambda item: item.relative_to(reg_path).as_posix()
    ):
        if path.is_symlink():
            raise SelectionError("post_completion_registry_symlink")
        if path.is_file():
            actual[path.relative_to(reg_path).as_posix()] = _digest(path)
    if actual != expected:
        raise SelectionError("post_completion_registry_bytes_mismatch")
    return {
        "path": reg_rel,
        "sha256": semconv_registry.registry_tree_digest(actual),
        "manifest": manifest,
        "files": actual,
    }


def _advice_closure(root, relative):
    adv_rel, adv_path = _relative_source_path(root, relative)
    if not adv_path.is_dir():
        raise SelectionError("post_completion_input_missing")
    files = {}
    for path in sorted(
        adv_path.rglob("*.rego"),
        key=lambda item: item.relative_to(adv_path).as_posix(),
    ):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(adv_path).as_posix()
        if ".." in Path(rel).parts:
            raise SelectionError("post_completion_advice_path_invalid")
        files[rel] = _digest(path)
    if not files:
        raise SelectionError("post_completion_advice_empty")
    if "otel.rego" not in files:
        raise SelectionError("post_completion_advice_default_missing")
    if "cicd-error-type.rego" not in files:
        raise SelectionError("post_completion_advice_conditional_missing")
    return {
        "path": adv_rel,
        "sha256": canonical_digest(files, DigestDomain.WEAVER_ADVICE, 1).sha256,
        "files": files,
    }


def _capture_span_matches(capture, span):
    matches = 0
    for resource in capture.get("resourceSpans") or []:
        for scope in resource.get("scopeSpans") or []:
            for item in scope.get("spans") or []:
                if item.get("traceId") == span.get("trace_id") and item.get(
                    "spanId"
                ) == span.get("span_id"):
                    matches += 1
    return matches


def compute_weaver_input_closure(root, weaver_config):
    """Recompute the Native Weaver input closure from ``ci-weaver.toml`` alone."""
    root = Path(root)
    weaver_rel, weaver_path = _relative_source_path(root, weaver_config)
    if not weaver_path.is_file():
        raise SelectionError("post_completion_input_missing")
    try:
        data = tomllib.loads(weaver_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise SelectionError("post_completion_weaver_config_invalid") from error
    required = (
        "registry",
        "registry_manifest",
        "matcher_config",
        "otlp",
        "expectations",
        "advice_policies",
    )
    for key in required:
        if not isinstance(data.get(key), str) or not data[key]:
            raise SelectionError(f"post_completion_{key}_undeclared")
    registry = _registry_closure(root, data["registry"], data["registry_manifest"])
    matcher = _file_binding(root, data["matcher_config"])
    advice = _advice_closure(root, data["advice_policies"])
    otlp = _file_binding(root, data["otlp"])
    expectations = _file_binding(root, data["expectations"])
    closure = {
        "weaver_config": {"path": weaver_rel, "sha256": _digest(weaver_path)},
        "registry": registry,
        "matcher_config": matcher,
        "advice_policies": advice,
        "otlp": otlp,
        "expectations": expectations,
        "weaver_tool": dict(_WEAVER_TOOL),
        "origin": {
            "repository": (data.get("origin") or {}).get("repository"),
            "commit": (data.get("origin") or {}).get("commit"),
            "version": (data.get("origin") or {}).get("version"),
        },
        "expected_matchers": list(data.get("expected_matchers") or []),
    }
    closure["sha256"] = canonical_digest(
        {
            "weaver_config": closure["weaver_config"],
            "registry": {
                "path": registry["path"],
                "sha256": registry["sha256"],
                "manifest": registry["manifest"],
            },
            "matcher_config": matcher,
            "advice_policies": {
                "path": advice["path"],
                "sha256": advice["sha256"],
                "files": advice["files"],
            },
            "otlp": otlp,
            "expectations": expectations,
            "weaver_tool": closure["weaver_tool"],
        },
        DigestDomain.WEAVER_CLOSURE,
        1,
    ).sha256
    return closure


def post_completion_plan(
    *,
    root,
    config_path,
    weaver_config,
    run_id,
    attempt,
    result,
    source_tree_id=None,
):
    """Explicit Terminal Plan from one ``ci-weaver.toml`` input closure.

    Registry/Matcher/Advice/OTLP/Expectation paths are taken only from that
    config — no parallel overrides. ``execute-plan`` recomputes the same
    closure before Native Terminal.
    """
    root = Path(root)
    config_path = Path(config_path)
    if (
        not isinstance(run_id, str)
        or not run_id
        or type(attempt) is not int
        or attempt < 1
        or not isinstance(result, str)
        or not result
    ):
        raise SelectionError("post_completion_identity_invalid")
    closure = compute_weaver_input_closure(root, weaver_config)
    try:
        expected = json.loads(
            (root / closure["expectations"]["path"]).read_text(encoding="utf-8")
        )
        capture = json.loads(
            (root / closure["otlp"]["path"]).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnicodeError) as error:
        raise SelectionError("post_completion_inputs_unreadable") from error
    source = expected.get("source") if isinstance(expected, dict) else None
    evidence = expected.get("terminal_evidence") if isinstance(expected, dict) else None
    if (
        not isinstance(source, dict)
        or source.get("run_id") != run_id
        or source.get("attempt") != attempt
        or not isinstance(evidence, dict)
        or evidence.get("status") != "completed"
        or evidence.get("run_id") != run_id
        or evidence.get("attempt") != attempt
        or evidence.get("result") != result
    ):
        raise SelectionError("post_completion_evidence_mismatch")
    spans = expected.get("spans") if isinstance(expected, dict) else None
    if not isinstance(spans, list) or not spans:
        raise SelectionError("post_completion_expectations_invalid")
    for span in spans:
        if not isinstance(span, dict):
            raise SelectionError("post_completion_expectations_invalid")
        matches = _capture_span_matches(capture, span)
        if matches == 0:
            raise SelectionError("post_completion_missing_capture_span")
        if matches > 1:
            raise SelectionError("post_completion_duplicate_capture_span")
    binding = {
        "run_id": run_id,
        "attempt": attempt,
        "status": "completed",
        "result": result,
        **closure,
    }
    return {
        "schema_version": plan_contract.PLAN_VERSION,
        "kind": PLAN_KIND,
        "dependency_contract": plan_contract.prerequisite_contract(
            (),
            {},
            declaration={},
            selected_by="post_completion",
        ),
        "phase": POST_COMPLETION_PHASE,
        "generator": {
            "name": "engineering-ci",
            "version": _version(),
            "config_sha256": _digest(config_path) if config_path.is_file() else None,
        },
        "git": {
            "snapshot": "worktree",
            "changed_paths": [],
            "source_tree_id": source_tree_id,
            "execution_tree": None,
            "worktree_dirty": True,
        },
        "selection": {
            "status": "selected",
            "tests": [],
            "checks": ["weaver_terminal"],
            "prerequisites": [],
            "framework": "unittest",
            "tests_dir": "tests",
            "src_root": "src",
        },
        "check_scope": [
            {
                "name": "weaver_terminal",
                "status": "selected",
                "inputs": [
                    binding["otlp"]["path"],
                    binding["expectations"]["path"],
                    binding["weaver_config"]["path"],
                    binding["matcher_config"]["path"],
                    binding["advice_policies"]["path"],
                    binding["registry"]["path"],
                ],
                "reason": "post-completion binding",
            }
        ],
        "post_completion": binding,
        "inputs": {
            "config": {
                "path": str(config_path),
                "sha256": _digest(config_path) if config_path.is_file() else None,
            },
            "weaver": binding["weaver_config"],
            "closure_sha256": binding["sha256"],
        },
    }


def validate_post_completion_binding(plan, root):
    """Recompute the weaver.toml closure and refuse Native Terminal on drift.

    Returns a structured result for the parent Execution Report. Callers must
    treat ``ok is False`` as ``not_executed`` / ``blocked``.
    """
    root = Path(root)
    result = {
        "ok": False,
        "reason": None,
        "input_closure_verified": "failed",
        "source_tree_verified": "not_requested",
        "plan_closure_digest": None,
        "actual_closure_digest": None,
    }
    if plan.get("phase") != POST_COMPLETION_PHASE:
        result["reason"] = "post_completion_phase_required"
        return result
    binding = plan.get("post_completion")
    if not isinstance(binding, dict):
        result["reason"] = "post_completion_binding_missing"
        return result
    for key in (
        "run_id",
        "attempt",
        "status",
        "result",
        "weaver_config",
        "otlp",
        "expectations",
        "registry",
        "matcher_config",
        "advice_policies",
        "sha256",
    ):
        if key not in binding:
            result["reason"] = "post_completion_binding_incomplete"
            return result
    if binding.get("status") != "completed":
        result["reason"] = "post_completion_not_completed"
        return result
    if type(binding.get("attempt")) is not int or binding["attempt"] < 1:
        result["reason"] = "post_completion_attempt_invalid"
        return result
    if not isinstance(binding.get("run_id"), str) or not binding["run_id"]:
        result["reason"] = "post_completion_run_id_invalid"
        return result
    if not isinstance(binding.get("result"), str) or not binding["result"]:
        result["reason"] = "post_completion_result_invalid"
        return result
    weaver_cfg = binding.get("weaver_config") or {}
    if not isinstance(weaver_cfg, dict) or not weaver_cfg.get("path"):
        result["reason"] = "post_completion_weaver_config_invalid"
        return result
    result["plan_closure_digest"] = binding.get("sha256")
    try:
        actual = compute_weaver_input_closure(root, weaver_cfg["path"])
    except SelectionError as error:
        result["reason"] = str(error)
        return result
    result["actual_closure_digest"] = actual["sha256"]
    if actual["sha256"] != binding.get("sha256"):
        result["reason"] = "post_completion_closure_digest_mismatch"
        return result
    for key in (
        "weaver_config",
        "matcher_config",
        "otlp",
        "expectations",
        "advice_policies",
    ):
        planned = binding.get(key) or {}
        current = actual.get(key) or {}
        if planned.get("path") != current.get("path") or planned.get(
            "sha256"
        ) != current.get("sha256"):
            result["reason"] = f"post_completion_{key}_digest_mismatch"
            return result
        if key == "advice_policies" and planned.get("files") != current.get("files"):
            result["reason"] = "post_completion_advice_files_mismatch"
            return result
    planned_registry = binding.get("registry") or {}
    actual_registry = actual.get("registry") or {}
    if (
        planned_registry.get("path") != actual_registry.get("path")
        or planned_registry.get("sha256") != actual_registry.get("sha256")
        or (planned_registry.get("manifest") or {}).get("path")
        != (actual_registry.get("manifest") or {}).get("path")
        or (planned_registry.get("manifest") or {}).get("sha256")
        != (actual_registry.get("manifest") or {}).get("sha256")
    ):
        result["reason"] = "post_completion_registry_digest_mismatch"
        return result
    # Optional full file map: when present it must match; digest is authoritative.
    if planned_registry.get("files") is not None and planned_registry.get(
        "files"
    ) != actual_registry.get("files"):
        result["reason"] = "post_completion_registry_files_mismatch"
        return result
    if binding.get("weaver_tool") != actual.get("weaver_tool"):
        result["reason"] = "post_completion_weaver_tool_mismatch"
        return result
    try:
        expected = json.loads(
            (root / actual["expectations"]["path"]).read_text(encoding="utf-8")
        )
        capture = json.loads(
            (root / actual["otlp"]["path"]).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnicodeError):
        result["reason"] = "post_completion_inputs_unreadable"
        return result
    source = expected.get("source") if isinstance(expected, dict) else None
    evidence = expected.get("terminal_evidence") if isinstance(expected, dict) else None
    if (
        not isinstance(source, dict)
        or source.get("run_id") != binding["run_id"]
        or source.get("attempt") != binding["attempt"]
        or not isinstance(evidence, dict)
        or evidence.get("status") != "completed"
        or evidence.get("run_id") != binding["run_id"]
        or evidence.get("attempt") != binding["attempt"]
        or evidence.get("result") != binding["result"]
    ):
        result["reason"] = "post_completion_evidence_mismatch"
        return result
    spans = expected.get("spans") if isinstance(expected, dict) else None
    if not isinstance(spans, list) or not spans:
        result["reason"] = "post_completion_spans_missing"
        return result
    for span in spans:
        if not isinstance(span, dict) or _capture_span_matches(capture, span) != 1:
            result["reason"] = "post_completion_capture_span_mismatch"
            return result
    source_tree_id = (plan.get("git") or {}).get("source_tree_id")
    if source_tree_id:
        source_digest = directory_content_id_for(root, plan["git"])
        result["source_digest"] = source_digest
        if source_digest != source_tree_id:
            result["reason"] = "source_tree_mismatch"
            result["source_tree_verified"] = "failed"
            return result
        result["source_tree_verified"] = "verified"
    result["ok"] = True
    result["reason"] = None
    result["input_closure_verified"] = "verified"
    return result


def pytest_target_candidates(target: str) -> tuple[str | None, str | None, str | None]:
    """Return literal, module-file and package paths for an unqualified target."""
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


def _with_pytest_node(path, target):
    _, separator, node = target.partition("::")
    return path + separator + node


def pytest_target_source_path(target: str) -> str | None:
    return _pytest_source_path(target.partition("::")[0])


def pytest_native_target(target: str, lookup) -> tuple[str, bool]:
    """Resolve verified Source paths before asking pytest to import a module."""
    kind, path, _ = pytest_target_identity(target, lookup)
    if kind == "module":
        return target, True
    literal, _, _ = pytest_target_candidates(target)
    if literal is None:
        return ("./" + target if target.startswith("@") else target), False
    if kind == "directory" or path == literal:
        path = "./" + path
    return _with_pytest_node(path, target), False


def pytest_target_arguments(resolved: list[tuple[str, bool]]) -> list[str]:
    if not resolved:
        return []
    if not any(is_module for _, is_module in resolved):
        return ["--", *(target for target, _ in resolved)]
    # --pyargs applies to every argument. Mark explicit relative paths as
    # paths even when they contain slashes or dotted directory names.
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


def _host_pytest_targets(targets, root, tree, *, overlaid):
    bound = _pytest_source_lookup(root, tree)
    live = _pytest_source_lookup(root)
    resolved = []
    for target in targets:
        argument, module = pytest_native_target(target, bound)
        if (tree or overlaid) and not module:
            relative = pytest_target_source_path(argument)
            if relative is None or (
                not overlaid and bound(relative) is None and live(relative) is not None
            ):
                raise SelectionError("pytest_target_source_mismatch")
        resolved.append((argument, module))
    return pytest_target_arguments(resolved)


def _pytest_bound_pythonpath(pythonpath, checkout, source):
    paths = []
    for path in pythonpath.split(os.pathsep) if pythonpath else ():
        member = Path(path)
        if member.is_absolute() and (resolved := member.resolve()).is_relative_to(
            checkout
        ):
            path = str(source / resolved.relative_to(checkout))
        paths.append(path)
    return os.pathsep.join(paths)


def run_tests(
    modules,
    *,
    root,
    framework="unittest",
    src_root="src",
    python=None,
    expected_tree=None,
    index_tree=None,
    index_file=None,
    junit_path=None,
    capture=None,
    full_suite=False,
    source_overlay=None,
    source_checkout=None,
    observe_source=None,
    observe_plugins=False,
):
    """Run selected targets with their native framework; return the native exit."""
    modules = tuple(modules)
    if not modules:
        return 3
    if framework not in _FRAMEWORKS:
        raise SelectionError("framework_unsupported")
    root = Path(root).resolve()
    tree = index_tree or expected_tree
    refusal = None
    if index_tree is not None:
        refusal = index_source_refusal(root, index_tree, index_file=index_file)
    elif expected_tree is not None:
        refusal = worktree_tree_refusal(root, expected_tree)
    if refusal:
        if capture is not None:
            capture["source_refusal"] = refusal
        print(f"execution refused: {refusal}", file=sys.stderr)
        return 4

    executable = python or sys.executable
    with ExitStack() as cleanup:
        checkout, environment = root, dict(os.environ)
        materialized = bool(tree and framework == "pytest")
        if materialized:
            try:
                checkout, environment = cleanup.enter_context(
                    git_source.materialized_tree(
                        root, tree, head=_resolve(root, "HEAD")
                    )
                )
            except (git_source.GitSourceError, OSError) as error:
                if capture is not None:
                    capture["source_refusal"] = "pytest_target_materialization_failed"
                print(
                    f"execution refused: pytest_target_materialization_failed: {error}",
                    file=sys.stderr,
                )
                return 4
        base = checkout
        source_kind = "materialized_git_tree" if materialized else "worktree"
        if source_overlay is not None:
            try:
                checkout = cleanup.enter_context(source_overlay(base))
            except SelectionError as error:
                if capture is not None:
                    capture["source_refusal"] = error.code
                print(f"execution refused: {error.code}", file=sys.stderr)
                return 4
            source_kind += "_with_generated"
            environment["ENGINEERING_CI_ARTIFACT_DIR"] = str(checkout)
        _rewrite_checkout_pythonpath(environment, root, checkout, tree)

        native_targets: list[str] = []
        managed = False
        origin: Path | None = None
        if framework == "pytest":
            bound_targets, origin, managed, refusal_info = _bind_pytest_checkout(
                modules,
                root=root,
                checkout=checkout,
                tree=tree,
                src_root=src_root,
                source_checkout=source_checkout,
                overlaid=source_overlay is not None,
            )
            if refusal_info is not None or bound_targets is None:
                key, code_text = refusal_info or (
                    "source_refusal",
                    "pytest_target_source_mismatch",
                )
                if capture is not None:
                    capture[key] = code_text
                prefix = (
                    "execution refused"
                    if key == "source_refusal"
                    else "pytest startup refused"
                )
                print(f"{prefix}: {code_text}", file=sys.stderr)
                return 4
            native_targets = bound_targets

        if observe_source is not None and (
            proof := observe_source(base, checkout, kind=source_kind)
        ):
            if capture is not None:
                capture["source_delivery"] = proof
            if reason := proof.get("refusal"):
                if capture is not None:
                    capture["source_refusal"] = reason
                print(f"execution refused: {reason}", file=sys.stderr)
                return 4

        if framework == "pytest":
            report_directory = None
            if checkout != root:
                if directory := environment.get("ECI_PYTEST_REPORT_DIRECTORY"):
                    report_directory = (root / directory).resolve()
                elif managed:
                    report_directory = root / ".artifacts" / "pytest" / uuid4().hex
                if report_directory is not None:
                    environment["ECI_PYTEST_REPORT_DIRECTORY"] = str(report_directory)

            arguments = ["-q"]
            if full_suite and (checkout / "tests" / "_eci_pytest_scope.py").is_file():
                arguments.append("--full-suite")
            if junit_path is not None:
                arguments.append(f"--junitxml={Path(junit_path).resolve()}")
            exit_code = run_pytest(
                [*arguments, *native_targets],
                python=executable,
                root=checkout,
                candidate_source=str((checkout / src_root).resolve()),
                environment=environment,
                lock_path=checkout / "uv.lock" if managed else None,
                source_checkout=origin,
                capture=capture,
                observe_plugins=observe_plugins,
            )
            if (
                capture is not None
                and report_directory is not None
                and f"dir={report_directory}" in capture.get("stdout", "")
                and (report_directory / "summary.json").is_file()
            ):
                capture["pytest_report_directory"] = str(report_directory)
        else:
            existing = environment.get("PYTHONPATH")
            source = str((checkout / src_root).resolve())
            environment["PYTHONPATH"] = source + (
                os.pathsep + existing if existing else ""
            )
            command = [executable, "-X", "utf8", "-m", "unittest", *modules, "-v"]
            result = subprocess.run(
                command,
                cwd=checkout,
                env=environment,
                check=False,
                capture_output=capture is not None,
                text=capture is not None,
                encoding="utf-8" if capture is not None else None,
                errors="replace" if capture is not None else None,
            )
            exit_code = result.returncode
            if capture is not None:
                capture.update(
                    stdout=result.stdout or "",
                    stderr=result.stderr or "",
                    argv=command,
                    executable=executable,
                    execution_source=str(checkout.resolve()),
                )

        if capture is not None and source_kind != "worktree":
            capture["execution_source_kind"] = source_kind
    return exit_code


def _print(value):
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="engineering-ci select",
        description="Select tests impacted by a Git change set; output a reusable plan.",
    )
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=Path("ci-selection.toml"))
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--mode",
        choices=("worktree", "index", "commit", "push", "pr", "multi"),
        default="worktree",
        help="Git snapshot mode; push uses --before/--after, multi uses --refs",
    )
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument(
        "--index-file",
        type=Path,
        help="Use this Git index for --mode index instead of the default index",
    )
    parser.add_argument(
        "--refs",
        help="Comma-separated before:after pairs for --mode multi",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read Git pre-push 4-tuple lines from stdin for --mode multi",
    )
    parser.add_argument(
        "--new-ref-baseline",
        help="Controlled baseline ref/commit for newly pushed remote refs",
    )
    parser.add_argument(
        "--effective-profile",
        type=Path,
        help="Authoritative EffectiveProfile JSON/TOML for Expected Checks Schema v2",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run the full discovered test suite; it does not run every hygiene check",
    )
    parser.add_argument("--allow-empty", action="store_true")
    parser.add_argument(
        "--validate-tach",
        action="store_true",
        help="Run native tach check and bind its result to a --json plan",
    )
    parser.add_argument(
        "--junit",
        type=Path,
        help="Write a native JUnit XML for pytest targets in this execution",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--run", action="store_true")
    args = parser.parse_args(argv)
    if args.validate_tach and not args.json:
        parser.error("--validate-tach requires --json")
    root = args.root.resolve()
    config_path = args.config if args.config.is_absolute() else root / args.config
    preloaded_config = None
    if args.mode in {"push", "multi"} and config_path.is_file():
        try:
            preloaded_config = load_config(config_path)
        except SelectionError as error:
            parser.exit(1, f"selection rejected: {error.code}\n")
    if args.index_file is not None and args.mode != "index":
        parser.exit(2, "--index-file requires --mode index\n")
    if args.mode == "multi":
        try:
            if args.stdin:
                refs = parse_pre_push_stdin(sys.stdin.read())
                if not refs:
                    raise ValueError
            else:
                refs = [
                    tuple(item.split(":", 1))
                    for item in (args.refs or "").split(",")
                    if item
                ]
                if not refs or any(len(pair) != 2 for pair in refs):
                    raise ValueError
        except (ValueError, SelectionError):
            parser.exit(2, "multi mode requires --refs before:after,... or --stdin\n")
        changes = changeset_multi(
            root,
            refs,
            new_ref_baseline=args.new_ref_baseline,
            config=preloaded_config,
        )
    else:
        changes = changeset(
            root,
            base=args.base,
            head=args.head,
            mode=args.mode,
            before=args.before,
            after=args.after,
            index_file=args.index_file,
            new_ref_baseline=args.new_ref_baseline,
            config=preloaded_config,
        )
    if getattr(changes, "source_refusal", None):
        parser.exit(4, f"source rejected: {changes.source_refusal}\n")
    try:
        config = preloaded_config or load_config(config_path)
    except SelectionError as error:
        parser.exit(1, f"selection rejected: {error.code}\n")
    selection = select(
        changes,
        config,
        root=root,
        full=args.full,
    )
    if args.json:
        try:
            payload = plan(
                selection,
                config=config,
                config_path=config_path,
                root=root,
                tach_validation=_tach_check(root, config, selection.changeset)
                if args.validate_tach
                else None,
                effective_profile_path=args.effective_profile,
            )
        except expected_checks.ExpectedError as error:
            parser.exit(1, f"effective profile rejected: {error.code}\n")
        _print(payload)
        return 0
    if args.list:
        print(" ".join(selection.tests))
        return 0
    if args.run:
        if not selection.tests:
            if selection.status in {"no_changes", "no_tests"} and args.allow_empty:
                print(
                    "no applicable tests; explicitly allowed without execution",
                    file=sys.stderr,
                )
                return 0
            print(
                f"selection {selection.status}: no tests executed; refusing a pass",
                file=sys.stderr,
            )
            return 3
        if selection.full_tests and selection.escalated:
            print(
                f"selection escalated to full tests: {selection.escalation_reason}",
                file=sys.stderr,
            )
        return run_tests(
            selection.tests,
            root=root,
            framework=config.framework,
            src_root=config.src_root,
            expected_tree=selection.changeset.execution_tree,
            index_tree=selection.changeset.index_tree,
            index_file=selection.changeset.index_file,
            junit_path=args.junit,
            full_suite=selection.full_tests,
        )
    print(f"status: {selection.status}")
    print(f"tests: {' '.join(selection.tests) or '(none)'}")
    print(f"full_tests: {'yes (tests only)' if selection.full_tests else 'no'}")
    if selection.escalated:
        print(f"escalation: {selection.escalation_reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
