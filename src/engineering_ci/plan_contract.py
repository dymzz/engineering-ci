"""Versioned Selection/Plan dependency declarations and Plan validation contract.

``dependency_contract.schema_version == 1`` covers post-check policy aggregation
only (``policy_only``). ``schema_version == 2`` adds machine-consumable
``pre_execution_pass`` and ``data`` dependency edges enforced consistently
before affected consumers run.

Plan validation delegates to :mod:`engineering_ci.planning.verification` and
:mod:`engineering_ci.dependency.contract` without importing ``selection`` or
``expected_checks``.
"""

from __future__ import annotations

from .dependency import contract as dependency_contract
from .planning import verification as planning_verification
from .planning import view as planning_view

PLAN_KIND = planning_verification.PLAN_KIND
PLAN_VERSION = planning_verification.PLAN_VERSION
DEPENDENCY_VERSION = dependency_contract.DEPENDENCY_VERSION
SUPPORTED_DEPENDENCY_VERSIONS = dependency_contract.SUPPORTED_DEPENDENCY_VERSIONS
SEMANTIC = dependency_contract.SEMANTIC
SUPPORTED_SEMANTICS = dependency_contract.SUPPORTED_SEMANTICS
DEPENDENCY_KINDS = dependency_contract.DEPENDENCY_KINDS
OUTPUT_REF_KINDS = dependency_contract.OUTPUT_REF_KINDS
CHECK_SCOPE_STATUSES = planning_verification.CHECK_SCOPE_STATUSES
GIT_SNAPSHOTS = planning_verification.GIT_SNAPSHOTS
WORKFLOW_SCRIPT_CHECK_NAMES = planning_verification.WORKFLOW_SCRIPT_CHECK_NAMES


class PlanError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _supported_action(spec):
    return dependency_contract.supported_action(spec)


def validate_dagger_command(spec):
    """An explicit source-only, digest-pinned native producer declaration."""
    dependency_contract.validate_dagger_command(spec, error_type=PlanError)


def prerequisite_contract(names, actions, *, declaration, selected_by, reason=None):
    """Describe the existing action -> final Report relation, without inference."""
    return dependency_contract.prerequisite_contract(
        names,
        actions,
        declaration=declaration,
        selected_by=selected_by,
        reason=reason,
    )


def graph_contract(edges, *, required_semantics=None):
    """Build a version 2 dependency_contract for policy, PASS, and data edges."""
    return dependency_contract.graph_contract(
        edges, required_semantics=required_semantics
    )


def _selected_check_names(value, chosen=None):
    del chosen
    return set(
        planning_view.read_plan_view(
            value, error_type=PlanError
        ).scoped_active_check_names
    )


def _validate_output_ref(output_ref):
    dependency_contract.validate_output_ref(output_ref, error_type=PlanError)


def _node_key(ref):
    return dependency_contract.node_key(ref)


def _check_cycles(pre_edges):
    dependency_contract.check_cycles(pre_edges, error_type=PlanError)


def _validate_expected(expected, git, plan, *, root=None, materialized_sources=None):
    return planning_verification._validate_expected_block(
        expected,
        git,
        plan,
        root=root,
        materialized_sources=materialized_sources,
        error_type=PlanError,
    )


def validate(
    value,
    *,
    root=None,
    materialized_sources=None,
    tach_executable="tach",
    tach_runner=None,
):
    """Common fail-closed rules for CLI, direct Python and Dagger entry points."""
    return planning_verification.validate_plan(
        value,
        root=root,
        materialized_sources=materialized_sources,
        tach_executable=tach_executable,
        tach_runner=tach_runner,
        error_type=PlanError,
    )
