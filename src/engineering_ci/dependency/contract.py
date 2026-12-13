"""Typed Plan dependency DAG contracts, activation and canonical NodeKey helpers.

`dependency_contract.schema_version == 1` covers post-check policy aggregation
only (`policy_only`). `schema_version == 2` adds machine-consumable
`pre_execution_pass` and `data` dependency edges enforced consistently before
affected consumers run.

All internal graph nodes use a canonical tuple :data:`NodeKey`:
- ``("tests",)`` for the tests consumer
- ``(kind, name)`` for checks, prerequisite actions and execution report slots.
"""

from __future__ import annotations

import graphlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from ..identity import wire as identity_wire
from ..identity.wire_types.config_selection_v1_schema import (
    ConsumerRef,
    DependencyEdge,
    OutputRef,
    ProducerRef,
)

NodeKey = tuple[Literal["tests"]] | tuple[str, str]

DEPENDENCY_VERSION = 1
SUPPORTED_DEPENDENCY_VERSIONS = frozenset({1, 2})
SEMANTIC = "prerequisite_policy_aggregation"
SUPPORTED_SEMANTICS = frozenset({SEMANTIC, "pre_execution_pass", "data_dependency"})
DEPENDENCY_KINDS = frozenset({"policy_only", "pre_execution_pass", "data"})
OUTPUT_REF_KINDS = frozenset({"file", "directory"})
KIND_SEMANTIC: dict[str, str] = {
    "policy_only": SEMANTIC,
    "pre_execution_pass": "pre_execution_pass",
    "data": "data_dependency",
}

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_DIGEST_IMAGE_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")


class DependencyContractError(ValueError):
    """Raised when a dependency declaration, graph edge or NodeKey is invalid."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class DependencyGraphIndex:
    """Typed adjacency index and topological order for pre-execution edges."""

    incoming: dict[NodeKey, tuple[dict[str, Any], ...]]
    outgoing: dict[NodeKey, tuple[dict[str, Any], ...]]
    topological_order: tuple[NodeKey, ...]
    edges: tuple[dict[str, Any], ...]

    def incoming_lists(self) -> dict[NodeKey, list[dict[str, Any]]]:
        """Return mutable list view compatible with legacy ``pre_execution_edges``."""
        return {key: list(items) for key, items in self.incoming.items()}

    def __bool__(self) -> bool:
        return bool(self.incoming)


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(s, str) and bool(s) for s in value
    )


def supported_action(spec: object) -> bool:
    """Whether a prerequisite action spec uses a supported execution type."""
    return (
        isinstance(spec, dict)
        and isinstance(spec.get("type"), str)
        and spec["type"] in {"command", "dagger_command", "git_commit_present"}
    )


def validate_dagger_command(
    spec: object, *, error_type: type[ValueError] = DependencyContractError
) -> None:
    """Validate an explicit source-only, digest-pinned native producer declaration."""
    if (
        not isinstance(spec, dict)
        or set(spec) != {"type", "argv", "image", "platform", "cache"}
        or spec.get("type") != "dagger_command"
        or not _string_list(spec.get("argv"))
        or not spec["argv"]
        or spec.get("cache") != "source"
        or spec.get("platform") != "linux/amd64"
        or not isinstance(spec.get("image"), str)
        or not _DIGEST_IMAGE_RE.fullmatch(spec["image"])
    ):
        raise error_type("dagger_command_parameters_invalid")


def validate_output_ref(
    output_ref: object, *, error_type: type[ValueError] = DependencyContractError
) -> None:
    """Validate a confined relative output path and optional SHA-256 digest."""
    if not isinstance(output_ref, dict):
        raise error_type("dependency_output_ref_invalid")
    if output_ref.get("kind") not in OUTPUT_REF_KINDS:
        raise error_type("dependency_output_ref_invalid")
    rel = output_ref.get("path")
    if (
        not isinstance(rel, str)
        or not rel
        or rel.startswith("/")
        or "\\" in rel
        or ".." in Path(rel).parts
        or rel.endswith("/")
        or any(part in {"", "."} for part in rel.split("/"))
    ):
        raise error_type("dependency_output_ref_invalid")
    digest = output_ref.get("sha256")
    if digest is not None and (
        not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest)
    ):
        raise error_type("dependency_output_ref_invalid")


def node_key(ref: Mapping[str, Any]) -> NodeKey:
    """Return the canonical tuple NodeKey for a producer or consumer ref."""
    if not isinstance(ref, Mapping):
        raise DependencyContractError("dependency_node_ref_invalid")
    kind = ref.get("kind")
    if kind == "tests":
        return ("tests",)
    if not isinstance(kind, str) or not kind:
        raise DependencyContractError("dependency_node_ref_invalid")
    name = ref.get("name")
    if not isinstance(name, str) or not name:
        raise DependencyContractError("dependency_node_ref_invalid")
    return (kind, name)


def consumer_ref_from_key(
    key: NodeKey | str | Mapping[str, Any],
) -> dict[str, Any]:
    """Invert a canonical tuple :data:`NodeKey` back into its wire consumer ref."""
    if key == ("tests",) or key == "tests":
        return {"kind": "tests"}
    if isinstance(key, tuple):
        if len(key) == 1 and key[0] == "tests":
            return {"kind": "tests"}
        if len(key) == 2:
            return {"kind": key[0], "name": key[1]}
    if isinstance(key, Mapping):
        return dict(key)
    return {"kind": str(key)}


def check_cycles(
    pre_edges: Sequence[tuple[NodeKey, NodeKey]],
    *,
    error_type: type[ValueError] = DependencyContractError,
) -> tuple[NodeKey, ...]:
    """Verify acyclicity using stdlib :class:`graphlib.TopologicalSorter`.

    Each pair is ``(producer, consumer)``; returned tuple lists nodes in valid
    topological execution order (producers before consumers).
    """
    sorter: graphlib.TopologicalSorter[NodeKey] = graphlib.TopologicalSorter()
    for producer, consumer in pre_edges:
        sorter.add(consumer, producer)
    try:
        return tuple(sorter.static_order())
    except graphlib.CycleError as error:
        raise error_type("dependency_cycle_detected") from error


def parse_edges(
    raw: object,
    *,
    version: int = 2,
    allow_policy_only: bool = False,
    error_type: type[ValueError] = DependencyContractError,
    invalid_code: str = "dependency_edges_invalid",
) -> tuple[DependencyEdge, ...]:
    """Strictly parse and validate declared or wire dependency edges."""
    try:
        parsed_version = identity_wire.parse_version(version, "schema")
    except identity_wire.WireError as error:
        raise error_type("dependency_schema_unsupported") from error
    if parsed_version not in SUPPORTED_DEPENDENCY_VERSIONS:
        raise error_type("dependency_schema_unsupported")
    if isinstance(raw, (dict, str, bytes)) or not isinstance(raw, Sequence):
        raise error_type(invalid_code)

    parsed: list[DependencyEdge] = []
    pre_pairs: list[tuple[NodeKey, NodeKey]] = []
    for edge in raw:
        if not isinstance(edge, Mapping):
            raise error_type(invalid_code)
        entry = validate_edge_wire_shape(
            edge,
            version=parsed_version,
            allow_policy_only=allow_policy_only,
            error_type=error_type,
            kind_code=invalid_code,
            producer_code=invalid_code,
            consumer_code=invalid_code,
            condition_code=invalid_code,
        )
        parsed.append(entry)
        if entry["dependency_kind"] != "policy_only":
            pre_pairs.append(
                (node_key(entry["producer_ref"]), node_key(entry["consumer_ref"]))
            )

    try:
        check_cycles(pre_pairs, error_type=DependencyContractError)
    except DependencyContractError as error:
        raise error_type(invalid_code) from error
    return tuple(parsed)


def activate_edges(
    declarations: Sequence[Mapping[str, Any]],
    tests: Sequence[str],
    active_checks: Collection[str],
    base_prerequisites: Collection[str],
    *,
    configured_prerequisites: Collection[str] = (),
) -> tuple[tuple[dict[str, Any], ...], set[str]]:
    """Activate applicable edges and prerequisite actions from final scope facts.

    Preserves the distinction between:
    - consumers that are inactive (edges skipped);
    - check producers conditionally active only when both producer and consumer
      are in the active scope;
    - report-only data edges (``execution_report/artifacts``), activated either
      when their producer is already active or when the producer is an
      independent non-test prerequisite and active work exists.
    """
    activated = set(base_prerequisites)
    if not declarations:
        return (), activated
    primary: list[dict[str, Any]] = []
    report_edges: list[dict[str, Any]] = []
    non_report_producers: set[NodeKey] = set()
    for edge in declarations:
        p_ref = edge["producer_ref"]
        c_ref = edge["consumer_ref"]
        p_key = node_key(p_ref)
        if c_ref["kind"] == "execution_report":
            report_edges.append(dict(edge))
            continue
        non_report_producers.add(p_key)
        if p_ref["kind"] == "check" and p_ref["name"] not in active_checks:
            continue
        consumer_active = (c_ref["kind"] == "tests" and bool(tests)) or (
            c_ref["kind"] == "check" and c_ref["name"] in active_checks
        )
        if not consumer_active:
            continue
        primary.append(dict(edge))
        if p_ref["kind"] == "prerequisite_action":
            activated.add(p_ref["name"])

    active = list(primary)
    has_active_work = bool(tests) or bool(active_checks)
    configured = set(configured_prerequisites)
    for edge in report_edges:
        p_ref = edge["producer_ref"]
        p_name = p_ref["name"]
        p_key = node_key(p_ref)
        if p_name in activated or (
            p_name not in configured
            and p_key not in non_report_producers
            and has_active_work
        ):
            active.append(edge)
            activated.add(p_name)
    return tuple(active), activated


def parse_and_activate_edges(
    raw: object,
    *,
    tests: Sequence[str],
    active_checks: Collection[str],
    base_prerequisites: Collection[str],
    configured_prerequisites: Collection[str] = (),
    version: int = 2,
    error_type: type[ValueError] = DependencyContractError,
    invalid_code: str = "dependency_edges_invalid",
) -> tuple[tuple[dict[str, Any], ...], set[str]]:
    """Parse declared edges strictly and activate applicable edges in one step."""
    parsed = parse_edges(
        raw,
        version=version,
        error_type=error_type,
        invalid_code=invalid_code,
    )
    return activate_edges(
        parsed,
        tests,
        active_checks,
        base_prerequisites,
        configured_prerequisites=configured_prerequisites,
    )


def prerequisite_contract(
    names: Collection[str],
    actions: Mapping[str, Any],
    *,
    declaration: Mapping[str, Any],
    selected_by: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a version 1 policy_only contract for prerequisite actions."""
    edges = []
    for name in sorted(names):
        spec = actions.get(name)
        resolved = supported_action(spec)
        edges.append(
            {
                "producer_ref": {"kind": "prerequisite_action", "name": name},
                "consumer_ref": {"kind": "execution_report", "name": "prerequisites"},
                "dependency_kind": "policy_only",
                "requires_pass": False,
                "output_ref": None,
                "source_binding_ref": "git",
                "declaration_ref": {
                    **declaration,
                    "section": f"prerequisite_actions.{name}",
                },
                "selection": {"selected_by": selected_by, "escalation_reason": reason},
                "execution_phase": "post_check",
                "resolution": "resolved" if resolved else "unresolved",
                "unresolved_reason": None if resolved else "action_parameters_missing",
            }
        )
    return {
        "schema_version": DEPENDENCY_VERSION,
        "required_semantics": [SEMANTIC],
        "edges": edges,
    }


def graph_contract(
    edges: Sequence[Mapping[str, Any]],
    *,
    required_semantics: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a version 2 dependency_contract for policy, PASS, and data edges."""
    edge_list = [dict(edge) for edge in edges]
    if required_semantics is None:
        present = {KIND_SEMANTIC[edge["dependency_kind"]] for edge in edge_list}
        semantics = sorted(present) if present else [SEMANTIC]
    else:
        semantics = list(required_semantics)
    return {
        "schema_version": 2,
        "required_semantics": semantics,
        "edges": edge_list,
    }


def project_dependency_contract(
    active_edges: Sequence[Mapping[str, Any]],
    effective_prereqs: Collection[str],
    prerequisite_actions: Mapping[str, Any],
    *,
    declaration: Mapping[str, Any],
    selected_by: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Project active typed edges and prerequisites into a versioned Plan contract."""
    if not active_edges:
        return prerequisite_contract(
            effective_prereqs,
            prerequisite_actions,
            declaration=declaration,
            selected_by=selected_by,
            reason=reason,
        )
    edges: list[dict[str, Any]] = []
    prereqs_with_edges: set[str] = set()
    for edge in active_edges:
        p_ref = dict(edge["producer_ref"])
        p_kind, p_name = p_ref["kind"], p_ref["name"]
        if p_kind == "prerequisite_action":
            prereqs_with_edges.add(p_name)
            resolved = supported_action(prerequisite_actions.get(p_name))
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
    remaining_prereqs = sorted(set(effective_prereqs) - prereqs_with_edges)
    if remaining_prereqs:
        edges.extend(
            prerequisite_contract(
                remaining_prereqs,
                prerequisite_actions,
                declaration=declaration,
                selected_by=selected_by,
                reason=reason,
            )["edges"]
        )
    return graph_contract(edges)


def index_pre_execution_edges(
    plan_or_contract: Mapping[str, Any],
    *,
    error_type: type[ValueError] = DependencyContractError,
) -> DependencyGraphIndex:
    """Index pre-execution edges by canonical tuple :data:`NodeKey` and verify acyclicity."""
    if not isinstance(plan_or_contract, Mapping):
        return DependencyGraphIndex({}, {}, (), ())
    contract = (
        plan_or_contract.get("dependency_contract")
        if "dependency_contract" in plan_or_contract
        else plan_or_contract
    )
    if not isinstance(contract, Mapping) or contract.get("schema_version") != 2:
        return DependencyGraphIndex({}, {}, (), ())
    raw_edges = contract.get("edges") or ()
    if not isinstance(raw_edges, Sequence) or isinstance(raw_edges, (str, bytes)):
        raise error_type("dependency_edges_invalid")

    incoming_lists: dict[NodeKey, list[dict[str, Any]]] = {}
    outgoing_lists: dict[NodeKey, list[dict[str, Any]]] = {}
    pre_edges: list[dict[str, Any]] = []
    pre_pairs: list[tuple[NodeKey, NodeKey]] = []
    for edge in raw_edges:
        if not isinstance(edge, Mapping):
            raise error_type("dependency_edges_invalid")
        if edge.get("execution_phase") != "pre_execution":
            continue
        producer = edge.get("producer_ref")
        consumer = edge.get("consumer_ref")
        if not isinstance(producer, Mapping) or not isinstance(consumer, Mapping):
            raise error_type("dependency_edges_invalid")
        p_key = node_key(producer)
        c_key = node_key(consumer)
        edge_dict = dict(edge)
        incoming_lists.setdefault(c_key, []).append(edge_dict)
        outgoing_lists.setdefault(p_key, []).append(edge_dict)
        pre_edges.append(edge_dict)
        pre_pairs.append((p_key, c_key))

    order = check_cycles(pre_pairs, error_type=error_type) if pre_pairs else ()
    return DependencyGraphIndex(
        incoming={key: tuple(items) for key, items in incoming_lists.items()},
        outgoing={key: tuple(items) for key, items in outgoing_lists.items()},
        topological_order=order,
        edges=tuple(pre_edges),
    )


def evaluate_edge(
    edge: Mapping[str, Any],
    producer_result: Mapping[str, Any] | None,
    *,
    artifact_root: Path | str | None = None,
    verify_artifact_output_fn: Callable[[Any, Mapping[str, Any]], Mapping[str, Any]]
    | None = None,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Evaluate PASS and derived-artifact closure for one pre-execution edge."""
    if edge.get("resolution") == "unresolved":
        return False, "prerequisite_unresolved", None
    status = (producer_result or {}).get("status")
    if edge.get("requires_pass") and status != "passed":
        reason = (
            "pre_execution_prerequisite_not_executed"
            if status == "not_executed"
            else "pre_execution_prerequisite_failed"
        )
        return False, reason, None
    if edge.get("dependency_kind") == "data":
        if verify_artifact_output_fn is None:
            raise DependencyContractError("artifact_output_verifier_missing")
        closure = verify_artifact_output_fn(artifact_root, edge["output_ref"])
        entry = {
            "producer_ref": edge["producer_ref"],
            "consumer_ref": edge["consumer_ref"],
            "output_ref": edge["output_ref"],
            "verified": closure["ok"],
            "reason": closure["reason"],
            "sha256": closure["sha256"],
            "materialized_files": closure["files"],
            "materialized_file_digests": dict(closure.get("file_digests") or {}),
            "materialized_objects": closure.get("materialized_objects", []),
        }
        if not closure["ok"]:
            return False, closure["reason"], entry
        return True, None, entry
    return True, None, None


def artifact_paths_overlap(first: str, second: str, *, casefold: bool = False) -> bool:
    """Pure path identity/overlap judgment shared by Host and Dagger adapters."""
    a, b = first.rstrip("/"), second.rstrip("/")
    if casefold:
        a, b = a.casefold(), b.casefold()
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def project_blocked_edge(
    *,
    producer_ref: Mapping[str, Any],
    consumer_ref: Mapping[str, Any] | None,
    output_ref: Mapping[str, Any] | None,
    reason: str,
    data: bool = False,
    extra: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Shared blocked-by, data-failure and unverified-closure facts.

    Host and Dagger keep their own materialization. This is only the common
    projection of one failed pre-execution edge.
    """
    blocked_by = {"producer_ref": producer_ref, "reason": reason}
    if not data:
        return blocked_by, None, None
    failure: dict[str, Any] = {
        "producer_ref": producer_ref,
        "output_ref": output_ref,
        "reason": reason,
    }
    if extra:
        failure.update(extra)
    closure = {
        "producer_ref": producer_ref,
        "consumer_ref": consumer_ref,
        "output_ref": output_ref,
        "verified": False,
        "reason": reason,
        "sha256": None,
        "materialized_files": [],
    }
    return blocked_by, failure, closure


def normalize_artifact_delivery(report: dict[str, Any]) -> None:
    """Order per-consumer delivery failures and derive the report's reason."""
    delivery = report.get("artifact_delivery")
    if not isinstance(delivery, dict):
        return
    for consumer in delivery.get("consumers", []):
        consumer["failures"] = sorted(
            consumer.get("failures", []),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    consumers = sorted(
        delivery.get("consumers", []), key=lambda item: json.dumps(item, sort_keys=True)
    )
    delivery["consumers"] = consumers
    if consumers and consumers[0].get("failures"):
        delivery["reason"] = consumers[0]["failures"][0].get("reason")


def admit_artifact_path(
    seen_paths: Mapping[str, str],
    rel: str,
    producer_root: str | None,
    *,
    paths_overlap: Callable[[str, str], bool] | None = None,
    casefold: bool = False,
) -> str | None:
    """Return ``data_artifact_conflict`` when ``rel`` collides with a prior delivery.

    Shared pure judgment for Host and Dagger consumer delivery. Adapters keep
    their own materialization and cache commit timing.
    """
    overlap = paths_overlap or (
        lambda left, right: artifact_paths_overlap(left, right, casefold=casefold)
    )
    owner = str(producer_root) if producer_root is not None else ""
    if rel in seen_paths and seen_paths[rel] != owner:
        return "data_artifact_conflict"
    if any(
        overlap(rel, existing) and existing_owner != owner
        for existing, existing_owner in seen_paths.items()
    ):
        return "data_artifact_conflict"
    return None


def validate_edge_wire_shape(
    edge: Mapping[str, Any],
    *,
    version: int = 2,
    allow_policy_only: bool = False,
    error_type: type[ValueError] = DependencyContractError,
    kind_code: str = "dependency_edges_invalid",
    producer_code: str = "dependency_edges_invalid",
    consumer_code: str = "dependency_edges_invalid",
    condition_code: str = "dependency_edges_invalid",
) -> DependencyEdge:
    """Shared base wire grammar for Config ``parse_edges`` and Plan verification.

    Plan-specific resolution, phase, declaration and selected-scope checks remain
    in the verifier; Config defaults stay in ``parse_edges``.
    """
    kind = edge.get("dependency_kind")
    if not isinstance(kind, str) or kind not in DEPENDENCY_KINDS:
        raise error_type(kind_code)
    if version == 1 and kind != "policy_only":
        raise error_type(kind_code)
    if version == 2 and kind == "policy_only" and not allow_policy_only:
        raise error_type(kind_code)

    producer = edge.get("producer_ref")
    if not isinstance(producer, Mapping):
        raise error_type(producer_code)
    p_kind = producer.get("kind")
    p_name = producer.get("name")
    if (
        p_kind not in {"prerequisite_action", "check"}
        or not isinstance(p_name, str)
        or not p_name
    ):
        raise error_type(producer_code)
    if kind == "policy_only" and p_kind != "prerequisite_action":
        raise error_type(producer_code)
    if kind == "data" and p_kind != "prerequisite_action":
        raise error_type(producer_code)

    consumer = edge.get("consumer_ref")
    if not isinstance(consumer, Mapping):
        raise error_type(consumer_code)
    c_kind = consumer.get("kind")
    normalized_consumer: ConsumerRef
    if kind == "policy_only":
        if (
            c_kind != "execution_report"
            or consumer.get("name") != "prerequisites"
            or set(consumer) != {"kind", "name"}
        ):
            raise error_type(consumer_code)
        normalized_consumer = cast(
            ConsumerRef,
            {"kind": "execution_report", "name": "prerequisites"},
        )
    elif c_kind == "tests" and set(consumer) == {"kind"}:
        normalized_consumer = {"kind": "tests"}
    elif (
        c_kind == "check"
        and isinstance(consumer.get("name"), str)
        and bool(consumer.get("name"))
        and set(consumer) == {"kind", "name"}
    ):
        normalized_consumer = {"kind": "check", "name": consumer["name"]}
    elif (
        kind == "data"
        and c_kind == "execution_report"
        and consumer.get("name") == "artifacts"
        and set(consumer) == {"kind", "name"}
    ):
        normalized_consumer = {
            "kind": "execution_report",
            "name": "artifacts",
        }
    else:
        raise error_type(consumer_code)

    normalized_output: OutputRef | None
    if kind == "policy_only":
        requires_pass = edge.get("requires_pass", False)
        if requires_pass is not False or edge.get("output_ref") is not None:
            raise error_type(condition_code)
        normalized_output = None
    elif kind == "pre_execution_pass":
        requires_pass = edge.get("requires_pass", True)
        if requires_pass is not True or edge.get("output_ref") is not None:
            raise error_type(condition_code)
        normalized_output = None
    else:
        requires_pass = edge.get("requires_pass", True)
        if type(requires_pass) is not bool:
            raise error_type(condition_code)
        output_ref = edge.get("output_ref")
        if output_ref is None:
            raise error_type(condition_code)
        try:
            validate_output_ref(output_ref, error_type=DependencyContractError)
        except DependencyContractError as error:
            raise error_type(condition_code) from error
        assert isinstance(output_ref, Mapping)
        normalized_output = {
            "kind": output_ref["kind"],
            "path": output_ref["path"],
        }
        sha256 = output_ref.get("sha256")
        if sha256 is not None:
            normalized_output["sha256"] = sha256

    normalized_producer: ProducerRef = cast(
        ProducerRef, {"kind": p_kind, "name": p_name}
    )
    return cast(
        DependencyEdge,
        {
            "producer_ref": normalized_producer,
            "consumer_ref": normalized_consumer,
            "dependency_kind": kind,
            "requires_pass": requires_pass,
            "output_ref": normalized_output,
        },
    )
