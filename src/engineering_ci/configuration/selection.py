"""Selection configuration models, TOML binding and wire restoration.

This module owns the authoritative ``ci-selection.toml`` schema/binding model
without depending on Plan composition, Expected projection or execution,
enabling K01 cycle-free consumption by ``planning.*``, ``expected_checks``,
``plan_contract`` and ``selection``.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, cast, get_args

from .. import check_contract, hygiene
from ..authority import records as authority_records
from ..dependency import contract as dependency_contract
from ..identity.digest import DigestDomain, canonical_digest
from ..identity.wire_types.common_v1_schema import ConfigRef
from ..identity.wire_types.config_selection_v1_schema import (
    CheckScope,
    Commit,
    DependencyEdge,
    EffectiveProfilePolicy,
    Framework,
    PrerequisiteAction,
    Push,
    SelectionConfigWire,
    WorkflowChecks,
    ZizmorPersona,
)
from ..identity.wire_types.declared_config_selection_v1_schema import (
    DeclaredSelectionConfigWire,
)
from . import binding
from . import wire as config_wire

SCHEMA_VERSION: Final = 1
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TEXT = 512

_FRAMEWORKS = frozenset(get_args(Framework))
_CONFIG_KEYS = config_wire.declared_config_fields("config.selection", SCHEMA_VERSION)


class SelectionError(ValueError):
    """Configuration or Git input cannot produce a trustworthy selection."""

    def __init__(self, code: str) -> None:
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


def parse_dependency_edges(
    raw_edges: list[DependencyEdge],
) -> tuple[DependencyEdge, ...]:
    """Parse configured dependency edges through the canonical DAG contract."""
    return dependency_contract.parse_edges(
        raw_edges,
        version=2,
        error_type=SelectionError,
        invalid_code="dependency_edges_invalid",
    )


def parse_config_bytes(raw: bytes) -> Config:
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
    return config_from_values(cast(SelectionConfigWire, validated))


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


def config_from_values(value: SelectionConfigWire) -> Config:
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
            dependency_contract.validate_dagger_command(spec, error_type=SelectionError)
            prerequisite_actions[name] = {
                "type": "dagger_command",
                "argv": list(spec["argv"]),
                "image": spec["image"],
                "platform": spec["platform"],
                "cache": spec["cache"],
            }
    dependency_edges = parse_dependency_edges(value.get("dependency_edges", []))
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
        dependency_edges=dependency_edges,
        commit=commit_policy,
        push=push_policy,
        effective_profile_policy=effective_profile_policy,
        workflow_checks=workflow_checks,
    )


def load_config(path: str | Path) -> Config:
    """Load one consumer selection config; unknown keys are refused."""
    return parse_config_bytes(
        binding.read_config_bytes(
            path, limit=MAX_CONFIG_BYTES, error_type=SelectionError
        )
    )


def normalize_config(config: Config) -> SelectionConfigWire:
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
    if not config.commit.select_tests:
        normalized["commit"] = {"select_tests": False}
    return normalized


def _config_ref_digest(raw_sha: object, normalized: SelectionConfigWire) -> str:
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
    parse_config_bytes,
    normalize_config,
    _identify_config,
    SelectionError,
    MAX_CONFIG_BYTES,
)


def bind_config(
    path: str | Path | binding.ConfigLocation,
    config: Config | None = None,
    *,
    root: str | Path | None = None,
) -> binding.BoundConfig[Config, DeclaredSelectionConfigWire]:
    location = (
        path
        if isinstance(path, binding.ConfigLocation)
        else binding.ConfigLocation.resolve(path, root=root)
    )
    return binding.bind_config(location, _CONFIG_CODEC, expected=config)


def config_identity(
    path: str | Path, config: Config | None, *, root: str | Path | None = None
) -> DeclaredSelectionConfigWire:
    """Build a canonical, content-addressed identity for ci-selection.toml."""
    return bind_config(path, config, root=root).identity


def config_from_identity(identity: object) -> Config:
    """Restore the model carried in Selection wire without reading disk."""

    def _verify_ref(raw_identity: dict, norm: dict) -> None:
        eff_ref = raw_identity.get("effective_config_ref")
        try:
            digest = _config_ref_digest(
                raw_identity.get("sha256"), cast(SelectionConfigWire, norm)
            )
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
        return config_from_values(values)

    return config_wire.restore_declared_config(
        identity,
        verify_ref=_verify_ref,
        build_model=_build,
        error_type=SelectionError,
        document_kind="declared_config.selection",
        schema_version=SCHEMA_VERSION,
        max_bytes=MAX_CONFIG_BYTES,
    )


def verify_config_identity_matches_file(
    identity: dict,
    *,
    root: str | Path | None = None,
    require_file: bool = False,
) -> Config:
    """Verify inputs.config normalized fields match disk TOML; fail closed on drift."""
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


def resolve_new_ref_baseline(
    config: object = None,
    *,
    remote_ref: str | None = None,
    local_ref: str | None = None,
    explicit_baseline: str | None = None,
) -> str | None:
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


def fallback_hygiene_config(config: Config) -> hygiene.Config:
    """Construct default hygiene configuration derived from selection config."""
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
