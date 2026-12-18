"""Native Plan result collection; Dagger owns graphs and cache."""

import asyncio
import hashlib
import inspect
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import dagger
from dagger import dag

from .plan_result import PlanExecution
from .plan_result import result as make_result


def _native_failure(name, error):
    """Keep the failing preparation operation separate from a Check exit."""
    item = {
        "name": name,
        "status": "not_executed",
        "exit_code": None,
        "reason": "native_execution_error",
        "error_type": type(error).__name__,
        "diagnostic": str(error),
    }
    if isinstance(getattr(error, "command", None), list):
        item["failed_operation"] = {
            "command": error.command,
            "exit_code": getattr(error, "exit_code", None),
            "stdout": getattr(error, "stdout", None),
            "stderr": getattr(error, "stderr", None),
        }
    return item


def _aggregate(report):
    """Summarize collected facts; source-wide refusals return before this."""
    from engineering_ci.dependency import contract as dependency_contract

    dependency_contract.normalize_artifact_delivery(report)
    tests = report.get("tests") or {}
    checks = report.get("checks") or []
    prerequisites = report.get("prerequisites") or []

    def nonzero(item, keys):
        for key in keys:
            value = item.get(key)
            if type(value) is int and value != 0:
                return value
        return None

    for children, reason in (
        ([tests], "tests_failed"),
        (checks, "checks_failed"),
        (prerequisites, "prerequisites_failed"),
    ):
        for item in children:
            status = item.get("status")
            code = nonzero(item, ("gate_exit_code", "exit_code"))
            if status in ("failed", "error", "failure") or (
                status == "passed" and code is not None
            ):
                report.update(status="failed", exit_code=code or 1, reason=reason)
                return report

    for item in [tests, *checks]:
        contract = item.get("check_contract")
        if isinstance(contract, dict) and contract.get("status") not in {
            "valid",
            "not_started",
            "unobserved",
        }:
            report.update(
                status="blocked",
                exit_code=5,
                reason="check_contract_invalid",
            )
            return report
    unauthorized = [item for item in checks if item.get("plan_authorized") is False]
    if unauthorized:
        report["routing_conflicts"] = [
            {
                "check": item.get("name"),
                "reason": item.get("routing_conflict") or "unauthorized_check_executed",
                "selected": item.get("selected"),
                "status": item.get("status"),
            }
            for item in unauthorized
        ]
        report.update(
            status="blocked",
            exit_code=5,
            reason=(
                "configured_check_omitted_from_plan"
                if all(
                    item.get("routing_conflict") == "configured_check_omitted_from_plan"
                    for item in unauthorized
                )
                else "unauthorized_check_executed"
            ),
        )
        return report
    from engineering_ci import execution as _host_execution

    if any(_host_execution._unsatisfied_native(item) for item in checks):
        report.update(
            status="blocked",
            exit_code=5,
            reason="native_satisfaction_incomplete",
        )
        return report
    pending = []
    if report.get("targets") or tests.get("reason"):
        pending.append(tests)
    pending.extend(checks)
    pending.extend(prerequisites)
    for item in pending:
        if item.get("status") not in ("passed", "advisory", "not_applicable"):
            report.update(
                status="blocked",
                # A native exit from an ODB context probe does not mean the
                # unexecuted prerequisite itself failed. Keep it in the child.
                exit_code=nonzero(item, ("gate_exit_code",)) or 5,
                reason=item.get("reason") or "required_checks_not_executed",
            )
            return report
    for entry in report.get("artifact_closure") or ():
        if not entry.get("verified"):
            report.update(
                status="blocked",
                exit_code=5,
                reason=entry.get("reason") or "data_artifact_missing",
            )
            return report
    delivery = report.get("artifact_delivery") or {}
    if delivery.get("status") == "blocked":
        report.update(
            status="blocked",
            exit_code=5,
            reason=delivery.get("reason") or "data_artifact_conflict",
        )
        return report
    if any(item.get("metadata_status") == "unavailable" for item in checks):
        report.update(
            status="blocked",
            exit_code=5,
            reason="weaver_metadata_unavailable",
        )
        return report
    report.update(status="passed", exit_code=0, reason=None)
    return report


def _accepts_bound_source_kwarg(fn, name="_bound_source", *, allow_varkw=True):
    """Return True when a factory accepts `name` as a keyword argument."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or (
        allow_varkw
        and any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
    )


async def _verify_pre_execution_source_closure(
    source,
    consumed_source,
    *,
    plan,
    binding_root,
    snapshots,
    source_ref,
    generated_inputs,
    source_excludes,
):
    """Verify the immutable Source delivered to the container before tests."""
    from . import native_results

    if consumed_source is None:
        return True, source_ref, None

    metadata_errors = {}
    try:
        input_ref = await native_results.directory_reference(source)
    except Exception as error:  # noqa: BLE001 - optional metadata error cannot abort Source consumption
        input_ref = {"status": "unavailable", "reason": str(error)}
        metadata_errors["source_directory"] = input_ref
    try:
        consumed_ref = await native_results.directory_reference(consumed_source)
    except Exception as error:  # noqa: BLE001 - optional metadata error cannot abort Source consumption
        consumed_ref = {"status": "unavailable", "reason": str(error)}
        metadata_errors["consumed_source_directory"] = consumed_ref

    filtered = (
        consumed_ref["digest"] != input_ref["digest"]
        if "digest" in input_ref and "digest" in consumed_ref
        else None
    )
    proof = {
        "source_directory": input_ref,
        "consumed_source_directory": consumed_ref,
        "container_source_filtered": filtered,
        "equivalence_verified_at": "pre_execution",
        **({"container_source_excludes": list(source_excludes)} if filtered else {}),
        **(
            {"metadata_status": "unavailable", "metadata_errors": metadata_errors}
            if metadata_errors
            else {}
        ),
    }

    if generated_inputs:
        if binding_root is None or not hasattr(consumed_source, "export"):
            proof["source_equivalence_status"] = (
                "unfiltered_identical" if filtered is False else "unproven"
            )
            return True, None, proof
        from engineering_ci import execution, selection

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                await consumed_source.export(tmpdir)
                view = Path(tmpdir)
                verified = execution._verify_consumer_view_closure(
                    binding_root, view, generated_inputs
                )
                if verified:
                    try:
                        source_ref = execution.test_source_reference(
                            plan,
                            kind="dagger_directory",
                            content_id=selection.directory_content_id_for(
                                view, plan["git"]
                            ),
                            binding=execution.test_source_members(view),
                        )
                    except OSError as error:
                        proof["source_metadata_error"] = str(error)
        except Exception as error:  # noqa: BLE001 - retain proof limit when consumer export unavailable
            proof["source_equivalence_status"] = "unproven"
            proof["source_equivalence_reason"] = str(error)
            return True, None, proof
        proof["consumer_view_closure_verified"] = bool(verified)
        if not verified:
            proof["source_equivalence_status"] = "unverified_consumer_view"
            return False, None, proof
        if metadata_errors:
            proof["source_equivalence_status"] = "unproven"
            proof["source_equivalence_reason"] = "source_metadata_unavailable"
        else:
            proof["source_equivalence_status"] = "verified_consumer_view"
        return True, source_ref, proof

    if (source_ref or {}).get("scope_kind") != "source_members":
        if filtered is False:
            proof["source_equivalence_status"] = "unfiltered_identical"
            return True, source_ref, proof
        return True, None, proof

    if filtered is False:
        # Identical immutable Directory digest: reuse verified source proof without re-hashing.
        proof["source_equivalence_status"] = "unfiltered_identical"
        return True, source_ref, proof

    bound_binding = snapshots.get("binding") if isinstance(snapshots, dict) else None
    if (
        binding_root is None
        or not isinstance(snapshots, dict)
        or snapshots.get("kind") != "full"
        or not isinstance(bound_binding, dict)
        or not isinstance(snapshots.get("files"), list)
        or not hasattr(consumed_source, "export")
    ):
        proof["source_equivalence_status"] = "unproven"
        proof["source_equivalence_reason"] = "pre_execution_export_unavailable"
        return True, None, proof

    from engineering_ci import execution, selection

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            await consumed_source.export(tmpdir)
            consumed_dir = Path(tmpdir)
            base_entries = execution._relative_view_entries(binding_root)
            consumed_entries = execution._relative_view_entries(consumed_dir)
            after = selection.worktree_content_binding(
                consumed_dir, snapshots["files"], require_files=True
            )
    except Exception as error:  # noqa: BLE001 - fail closure proof cleanly before test exec
        proof["source_equivalence_status"] = "unproven"
        proof["source_equivalence_reason"] = str(error)
        return True, None, proof

    missing = sorted(
        p
        for p, v in base_entries.items()
        if v[0] == "file" and p not in consumed_entries
    )
    unverified = set(after.get("unverified_paths") or ())
    non_regular = sorted(
        (unverified - set(missing))
        | {
            p
            for p, v in base_entries.items()
            if v[0] == "file"
            and p in consumed_entries
            and consumed_entries[p][0] != "file"
        }
    )
    mismatched = sorted(
        p
        for p, v in base_entries.items()
        if v[0] == "file"
        and p not in missing
        and p not in non_regular
        and consumed_entries.get(p) != v
    )
    unexpected = sorted(p for p in consumed_entries if p not in base_entries)
    if (
        not missing
        and not non_regular
        and not mismatched
        and not unexpected
        and consumed_entries == base_entries
        and after == bound_binding
    ):
        if metadata_errors:
            proof["source_equivalence_status"] = "unproven"
            proof["source_equivalence_reason"] = "source_metadata_unavailable"
            return True, None, proof
        proof["source_equivalence_status"] = "verified_equivalent"
        proof["verified_bound_digest"] = after["digest"]
        return True, source_ref, proof

    if missing:
        status = "missing_bound_inputs"
    elif non_regular:
        status = "non_regular_bound_inputs"
    elif mismatched:
        status = "mismatched_bound_inputs"
    elif unexpected:
        status = "unexpected_bound_inputs"
    else:
        status = "unproven"
    proof.update(
        {
            "source_equivalence_status": status,
            **({"missing_bound_paths": missing} if missing else {}),
            **({"non_regular_bound_paths": non_regular} if non_regular else {}),
            **({"mismatched_bound_paths": mismatched} if mismatched else {}),
            **({"unexpected_bound_paths": unexpected} if unexpected else {}),
        }
    )
    known_input_mismatch = bool(missing or non_regular or mismatched or unexpected)
    return (
        not known_input_mismatch,
        None,
        proof,
    )


async def _tests(
    module,
    source,
    targets,
    framework,
    python_version,
    *,
    context=None,
    plan=None,
    generated_inputs=(),
    binding_root=None,
    consumed_source=None,
    target_source=None,
):
    """Use the existing pytest computation, or native unittest, exactly once."""
    from engineering_ci import execution as host_execution
    from engineering_ci import native_producer
    from engineering_ci.planning.scope import pytest_source_path

    from . import native_results, tooling

    implementation_before = native_producer.read_test_implementation(
        native_results.implementation, "tests"
    )
    source_excludes = (
        tooling.GIT_CONTEXT_EXCLUDES
        if binding_root is not None
        else tooling.SOURCE_NOISE
    )
    if consumed_source is None:
        if binding_root is not None:
            # Verified bound Directory: deliver every tree member, isolating
            # only the root Git Context that Source Content ID does not cover.
            consumed_source = _git_tree_members(source)
        elif hasattr(module, "_bound_public_source"):
            consumed_source = module._bound_public_source(source)

    snapshots = None
    source_ref = None
    bound_plan = _plan_with_repo_relative_configs(plan) if plan is not None else None
    if binding_root is not None and not generated_inputs:
        snapshots = host_execution._prepare_source_snapshots(
            bound_plan, [], root=binding_root, execution_context="dagger_export"
        )
        if snapshots["kind"] == "full":
            source_ref = host_execution.test_source_reference(
                bound_plan,
                kind="dagger_directory",
                content_id=bound_plan["git"]["source_tree_id"],
                binding=snapshots["binding"],
            )

    (
        delivery_ok,
        source_ref,
        pre_execution_proof,
    ) = await _verify_pre_execution_source_closure(
        source,
        consumed_source,
        plan=bound_plan,
        binding_root=binding_root,
        snapshots=snapshots,
        source_ref=source_ref,
        generated_inputs=generated_inputs,
        source_excludes=source_excludes,
    )
    effective_binding = host_execution.test_input_binding(
        bound_plan,
        root=binding_root,
        execution_context="dagger_export",
        source=source_ref,
    )

    result_kwargs = (
        {
            "consumed_source": consumed_source,
            "source_excludes": source_excludes,
            **(
                {"pre_execution_proof": pre_execution_proof}
                if pre_execution_proof is not None
                else {}
            ),
        }
        if consumed_source is not None
        else {}
    )

    async def refuse_tests(reason):
        refused_item = {
            "status": "not_executed",
            "exit_code": None,
            "reason": reason,
            "source_delivery": pre_execution_proof,
        }
        files = dag.directory().with_new_file(
            "source-delivery.json",
            json.dumps(pre_execution_proof, sort_keys=True) + "\n",
        )
        tests_result = await native_results.test_result(
            refused_item,
            None,
            source,
            framework,
            targets,
            artifacts=files,
            implementation_before=implementation_before,
            context=context,
            plan=plan,
            generated_inputs=generated_inputs,
            binding=effective_binding,
            **result_kwargs,
        )
        files = files.with_new_file(
            "check-result.json", json.dumps(tests_result, sort_keys=True)
        )
        return {"tests": tests_result, "stdout": "", "stderr": ""}, files

    if not delivery_ok:
        reason = (pre_execution_proof or {}).get(
            "source_equivalence_status"
        ) or "bound_source_delivery_failed"
        return await refuse_tests(reason)

    invocation = None
    src_root = pytest_source_path(
        (plan or {}).get("selection", {}).get("src_root", "src")
    )
    if src_root is None:
        return await refuse_tests("pytest_target_source_mismatch")
    if framework == "pytest":
        from engineering_ci import pytest_tool
        from engineering_ci.selection import SelectionError

        pytest_scope = {}
        if plan is not None:
            if _accepts_bound_source_kwarg(module._run_pytest, "_src_root"):
                pytest_scope["_src_root"] = str(src_root)
            elif str(src_root) != "src":
                return await refuse_tests("pytest_target_source_mismatch")
        if (plan or {}).get("selection", {}).get("full_tests") is True and (
            _accepts_bound_source_kwarg(module._run_pytest, "_plan_full_suite")
        ):
            pytest_scope["_plan_full_suite"] = True
        if target_source is not None and _accepts_bound_source_kwarg(
            module._run_pytest, "_target_source"
        ):
            pytest_scope["_target_source"] = target_source
        if generated_inputs and _accepts_bound_source_kwarg(
            module._run_pytest, "_delivered_outputs"
        ):
            pytest_scope["_delivered_outputs"] = [
                {
                    "kind": ref["input_kind"],
                    "path": ref["path"],
                    "producer_ref": ref["producer_ref"],
                    **(
                        {"sha256": ref["sha256"]}
                        if ref.get("sha256") is not None
                        else {}
                    ),
                }
                for ref in generated_inputs
                if isinstance(ref, dict)
                and ref.get("input_kind") in {"file", "directory"}
                and isinstance(ref.get("path"), str)
            ]
        run_source = consumed_source if consumed_source is not None else source
        if consumed_source is not None and _accepts_bound_source_kwarg(
            module._run_pytest
        ):
            pytest_scope["_bound_source"] = consumed_source
            run_source = source
        try:
            execution = await module._run_pytest(
                run_source, python_version, targets[0], _targets=targets, **pytest_scope
            )
        except SelectionError as error:
            if error.code != "pytest_target_source_mismatch":
                raise
            return await refuse_tests(error.code)
        code = execution.exit_code
        container = execution.container
        stdout = execution.output
        stderr = execution.stderr
        xml = execution.xml
        files = module._pytest_bundle(execution)
        invocation = execution.report.get("selection_invocation") or {}
        launch = invocation.get("launch") or pytest_tool.observe_launch(None, None)
        invocation = {
            **invocation,
            "launch": launch,
            **pytest_tool.launch_tool_identity(launch),
        }
        if errors := execution.report.get("delivery_errors"):
            invocation["delivery_errors"] = errors
    else:
        if consumed_source is not None and _accepts_bound_source_kwarg(
            module._uv_container
        ):
            prepared = module._uv_container(
                source, python_version, _bound_source=consumed_source
            )
        else:
            mount_source = consumed_source if consumed_source is not None else source
            prepared = module._uv_container(mount_source, python_version)
        if str(src_root) != "src":
            prepared = prepared.with_env_variable(
                "PYTHONPATH", f"/workspace/{src_root}:$PYTHONPATH", expand=True
            )
        container = prepared.with_exec(
            ["uv", "run", "--no-sync", "python", "-m", "unittest", *targets],
            expect=dagger.ReturnType.ANY,
        )
        code = await container.exit_code()
        stdout = await container.stdout()
        stderr = await container.stderr()
        xml = None
        files = dag.directory().with_new_file("exit-code.txt", str(code) + "\n")
    files = files.with_new_file("stdout.txt", stdout).with_new_file(
        "stderr.txt", stderr
    )
    test_verdict = (
        pytest_tool.launch_test_result(invocation["launch"])
        if invocation
        else {"status": "passed" if code == 0 else "failed", "exit_code": code}
    )
    payload = {
        "tests": test_verdict,
        "stdout": stdout,
        "stderr": stderr,
    }
    if xml is not None:
        payload["junit"] = xml

    payload["tests"] = await native_results.test_result(
        payload["tests"],
        container,
        source,
        framework,
        targets,
        artifacts=files,
        implementation_before=implementation_before,
        context=context,
        plan=plan,
        generated_inputs=generated_inputs,
        binding=effective_binding,
        invocation=invocation,
        **result_kwargs,
    )
    files = files.with_new_file(
        "check-result.json", json.dumps(payload["tests"], sort_keys=True)
    )
    return payload, files


async def _weaver(
    module,
    source,
    value,
    directory,
    item,
    config_path,
    tree_state,
    *,
    context=None,
    generated_inputs=(),
    consumed_source=None,
    source_excludes=None,
):
    """Read one original /out Directory; do not rescan for Report or Enforce."""
    from engineering_ci import selection

    kind = item["name"].removeprefix("weaver_")
    metadata = {}
    if kind == "terminal":
        gate = selection.validate_post_completion_binding(value, directory)
        for key in (
            "input_closure_verified",
            "plan_closure_digest",
            "actual_closure_digest",
        ):
            metadata[key] = gate.get(key)
        if gate.get("source_tree_verified") != "not_requested":
            metadata["source_tree_verified"] = gate["source_tree_verified"]
            metadata["tree_verified"] = gate["source_tree_verified"] == "verified"
        if gate.get("source_digest"):
            metadata["source_digest"] = gate["source_digest"]
        if not gate["ok"]:
            return (
                {
                    "name": item["name"],
                    "status": "not_executed",
                    "reason": gate.get("reason") or "post_completion_binding_invalid",
                    "gate_exit_code": 1,
                    "trusted": False,
                    "authenticated": False,
                    "selected": item.get("status"),
                    **metadata,
                },
                None,
                metadata,
            )
        config_path = value["post_completion"]["weaver_config"]["path"]
    if hasattr(module, "_weaver_execution"):
        kwargs = (
            {"_bound_source": consumed_source} if consumed_source is not None else {}
        )
        if (
            consumed_source is not None
            and source_excludes is not None
            and _accepts_bound_source_kwarg(
                module._weaver_execution, "_source_excludes", allow_varkw=False
            )
        ):
            kwargs["_source_excludes"] = source_excludes
        files = await module._weaver_execution(
            source,
            kind,
            config_path,
            context=context,
            plan=value,
            generated_inputs=generated_inputs,
            **kwargs,
        )
        native = json.loads(await files.file("check-result.json").contents())
    else:
        files = await module.weaver_artifacts(source, kind, config_path)
        native = json.loads(await files.file("report.json").contents())
    native["selected"] = item.get("status")
    if generated_inputs:
        # Keep the report view too; the adapter already bound these inputs
        # into each immutable Native Result before calculating its identity.
        native["generated_input_refs"] = list(generated_inputs)
    native["artifact_root"] = "checks/" + item["name"]
    native["source_tree_verified"] = metadata.get("source_tree_verified", tree_state)
    if kind == "terminal":
        native.update(phase=selection.POST_COMPLETION_PHASE, **metadata)
    return native, files, metadata


async def _native_results(
    module,
    source,
    value,
    directory,
    selected,
    report,
    artifacts,
    python_version,
    weaver_config,
):
    """Collect fixed independent native branches; Engine owns their DAG."""
    from engineering_ci import execution

    from . import tooling

    targets = value["selection"]["tests"]
    branches = []
    gate = execution.target_test_gate(value)
    if gate is not None:
        requirement, coverage_scope = gate
        if coverage_scope is not None:
            report.setdefault("coverage", {})["scope"] = coverage_scope
        report["tests"] = {
            "status": "not_executed",
            "exit_code": None,
            "reason": requirement,
        }
    elif targets:
        branches.append(
            (
                "tests",
                _tests(
                    module,
                    source,
                    targets,
                    report["framework"],
                    python_version,
                    context=report.get("execution_identity"),
                    plan=value,
                    binding_root=directory
                    if report.get("tree_verified") is True
                    else None,
                ),
            )
        )
    branches.extend(
        (
            item["name"],
            _weaver(
                module,
                source,
                value,
                directory,
                item,
                weaver_config,
                report["source_tree_verified"],
                context=report.get("execution_identity"),
                **(
                    {
                        "consumed_source": _git_tree_members(source),
                        "source_excludes": tooling.GIT_CONTEXT_EXCLUDES,
                    }
                    if report.get("tree_verified") is True
                    and hasattr(module, "_bound_public_source")
                    else {}
                ),
            ),
        )
        for item in selected
        if item["name"] in {"weaver_registry", "weaver_live", "weaver_terminal"}
    )
    # These awaits resolve actual Container/Directory computations, not an ECI
    # queue or topological scheduler. A failed branch cannot cancel its peers.
    outputs = await asyncio.gather(
        *(task for _, task in branches), return_exceptions=True
    )
    for (name, _), output in zip(branches, outputs, strict=True):
        if isinstance(output, BaseException):
            if not isinstance(output, Exception):
                raise output
            native = _native_failure(name, output)
            if name == "tests":
                report["tests"] = native
            else:
                report["checks"].append(native)
            continue
        if name == "tests":
            payload, files = output
            report.update(payload)
            artifacts = artifacts.with_directory("tests", files)
        else:
            native, files, metadata = output
            report.update(metadata)
            report["checks"].append(native)
            if files is not None:
                artifacts = artifacts.with_directory("checks/" + name, files)
    report["result_sharing"] = {
        "scope": "this_result_bundle",
        "native_branches": [name for name, _ in branches],
        "origin_execution_attributed": False,
    }
    return artifacts


def _overlay_files(target_dir, objects):
    """Materialize producer-isolated File/Directory objects onto a Directory."""
    updated = target_dir
    for rel, kind, obj in sorted(objects, key=lambda item: (item[0], item[1])):
        if kind == "directory":
            updated = updated.with_directory(rel, obj)
        else:
            updated = updated.with_file(rel, obj)
    return updated


def _git_tree_members(source):
    """Exclude only the root Git Context; every verified Git Tree member stays."""
    from . import tooling

    return dag.directory().with_directory(
        "/", source, exclude=list(tooling.GIT_CONTEXT_EXCLUDES)
    )


def _overlay_bound_source(module, source, objects):
    """Filter base caller source before applying Plan Data Overlays."""
    base = (
        module._bound_public_source(source)
        if hasattr(module, "_bound_public_source")
        else source
    )
    return _overlay_files(base, objects)


def _bundle_produced(artifacts, produced_objects):
    """Add deduplicated producer objects under produced/<kind>/<name>/<rel>."""
    updated = artifacts
    seen = set()
    for producer_ref, rel, kind, obj in sorted(
        produced_objects,
        key=lambda item: (item[0]["kind"], item[0]["name"], item[1], item[2]),
    ):
        target = f"produced/{producer_ref['kind']}/{producer_ref['name']}/{rel}"
        if target in seen:
            continue
        seen.add(target)
        if kind == "directory":
            updated = updated.with_directory(target, obj)
        else:
            updated = updated.with_file(target, obj)
    return updated


def _scratch_relative(target: Path, scratch_root: Path) -> str:
    """Resolve one scratch-confined path relative to current_module workdir."""
    resolved_target = target.resolve()
    resolved_root = scratch_root.resolve()
    try:
        rel = resolved_target.relative_to(resolved_root).as_posix()
    except ValueError as error:
        raise ValueError(
            f"workdir path {resolved_target!s} escapes scratch root {resolved_root!s}"
        ) from error
    if not rel or rel == ".":
        raise ValueError("workdir relative path cannot be empty")
    return rel


def _record_delivery_failure(report, consumer_ref, failures):
    """Record per-consumer artifact delivery failures without clobbering siblings."""
    delivery = report.setdefault(
        "artifact_delivery", {"status": "blocked", "consumers": []}
    )
    delivery["status"] = "blocked"
    normalized_ref = dict(consumer_ref)
    normalized_failures = [dict(failure) for failure in failures]
    existing = next(
        (
            consumer
            for consumer in delivery["consumers"]
            if consumer.get("consumer_ref") == normalized_ref
        ),
        None,
    )
    if existing is None:
        delivery["consumers"].append(
            {"consumer_ref": normalized_ref, "failures": normalized_failures}
        )
    else:
        seen = {
            json.dumps(item, sort_keys=True) for item in existing.get("failures", [])
        }
        for item in normalized_failures:
            key = json.dumps(item, sort_keys=True)
            if key not in seen:
                existing.setdefault("failures", []).append(item)
                seen.add(key)
    if normalized_failures and not delivery.get("reason"):
        delivery["reason"] = normalized_failures[0].get("reason")


def _consumer_ref_from_key(consumer_key):
    from engineering_ci.dependency import contract as dependency_contract

    return dependency_contract.consumer_ref_from_key(consumer_key)


def _make_hygiene_runner(
    module,
    consumer_source,
    loop,
    *,
    consumed_source=None,
    exec_cache=None,
    allow_container_workflow_tools=True,
):
    """Route supported native tool calls over the consumer's Dagger Source."""
    from engineering_ci import hygiene

    _readonly_git = {
        "ls-files",
        "diff",
        "show",
        "cat-file",
        "rev-parse",
        "ls-tree",
        "check-attr",
    }
    _workflow_tools = {"actionlint", "shellcheck", "zizmor"}

    def _is_pinned_workflow_uvx(argv_list):
        if not argv_list or Path(argv_list[0]).name != "uvx":
            return False
        joined = " ".join(argv_list)
        return any(
            marker in joined
            for marker in ("actionlint-py==", "shellcheck-py==", "zizmor==")
        )

    def _runner(argv, cwd, data=None):
        argv_list = [str(item) for item in argv]
        tool = argv_list[0] if argv_list else ""
        tool_name = Path(tool).name if tool else ""
        if argv_list in (["tach", "check"], ["tach", "check-external"]) and hasattr(
            module, "_run_tach"
        ):
            outcome = asyncio.run_coroutine_threadsafe(
                module._run_tach(
                    consumer_source, argv_list[1], _bound_source=consumed_source
                ),
                loop,
            ).result()
            completed = subprocess.CompletedProcess(
                argv_list, outcome["exit_code"], outcome["stdout"], outcome["stderr"]
            )
            completed.observation = outcome["observation"]
            return completed
        if (
            (tool == "/usr/local/bin/lychee" or tool_name == "lychee")
            and shutil.which(tool) is None
            and hasattr(module, "_run_lychee")
        ):
            outcome = asyncio.run_coroutine_threadsafe(
                module._run_lychee(consumer_source, argv_list[1:]), loop
            ).result()
            completed = subprocess.CompletedProcess(
                argv_list,
                outcome["exit_code"],
                outcome["stdout"],
                outcome["stderr"],
            )
            if isinstance(outcome.get("observation"), dict):
                completed.observation = outcome["observation"]
            return completed
        git_args = argv_list[1:]
        reads_git = bool(git_args) and (
            git_args[0] in _readonly_git
            or (
                git_args[1:3] == ["diff", "--check"]
                and git_args[0].startswith("--attr-source=")
                and hygiene._GIT_OID.fullmatch(git_args[0].split("=", 1)[1])
            )
        )
        if (
            tool_name == "git"
            and reads_git
            and shutil.which(tool) is None
            and hasattr(module, "_run_git")
        ):
            outcome = asyncio.run_coroutine_threadsafe(
                module._run_git(consumer_source, git_args), loop
            ).result()
            completed = subprocess.CompletedProcess(
                argv_list,
                outcome["exit_code"],
                outcome["stdout"],
                outcome["stderr"],
            )
            if isinstance(outcome.get("observation"), dict):
                completed.observation = outcome["observation"]
            return completed
        if (
            allow_container_workflow_tools
            and hasattr(module, "_exec_uv_tool")
            and (
                _is_pinned_workflow_uvx(argv_list)
                or (tool_name in _workflow_tools and shutil.which(tool) is None)
            )
        ):
            key = tuple(argv_list)
            if exec_cache is not None and key in exec_cache:
                outcome = exec_cache[key]
            else:
                outcome = asyncio.run_coroutine_threadsafe(
                    module._exec_uv_tool(consumer_source, argv_list), loop
                ).result()
                if exec_cache is not None:
                    exec_cache[key] = outcome
            return subprocess.CompletedProcess(
                argv_list,
                outcome["exit_code"],
                outcome["stdout"],
                outcome["stderr"],
            )
        return hygiene._run(argv, cwd, data)

    return _runner


def _make_index_whitespace_runner(module, source, loop):
    run = getattr(module, "_run_index_whitespace", None)
    if run is None:
        return None

    def compare(git, paths):
        return asyncio.run_coroutine_threadsafe(run(source, git, paths), loop).result()

    return compare


def _tag_command_prerequisites(entries):
    """Label module-local command prerequisites without fabricating Engine cache."""
    for entry in entries or ():
        if isinstance(entry, dict) and entry.get("type") == "command":
            entry.setdefault("execution_context", "dagger_export")
            entry.setdefault("execution_location", "dagger_module_scratch")
            entry.setdefault("result_origin", "module_local_subprocess")
            entry.setdefault("engine_cached", False)


def _relative_repo_config_path(raw_path, repo_root):
    from pathlib import PurePosixPath, PureWindowsPath

    cand = Path(raw_path)
    base_root = Path(repo_root)
    if cand.is_absolute() and base_root.is_absolute():
        resolved_cand = cand.resolve()
        resolved_base = base_root.resolve()
        if resolved_cand.is_relative_to(resolved_base):
            return resolved_cand.relative_to(resolved_base).as_posix()
    for pure_cls in (PureWindowsPath, PurePosixPath):
        p_root = pure_cls(str(repo_root))
        p_cand = pure_cls(str(raw_path))
        if (
            p_root.is_absolute()
            and p_cand.is_absolute()
            and p_cand.is_relative_to(p_root)
        ):
            return p_cand.relative_to(p_root).as_posix()
    return None


def _plan_with_repo_relative_configs(value):
    """Rewrite repo-internal config paths relative to the exported directory root."""
    normalized = dict(value)
    repo_root = (normalized.get("git") or {}).get("repo_root")
    inputs = normalized.get("inputs")
    if isinstance(repo_root, str) and repo_root and isinstance(inputs, dict):
        updated_inputs = dict(inputs)
        for key in ("config", "hygiene", "sources"):
            decl = inputs.get(key)
            if (
                isinstance(decl, dict)
                and decl.get("policy_scope") == "repo_target_tree"
                and isinstance(decl.get("path"), str)
                and decl["path"]
            ):
                rel = _relative_repo_config_path(decl["path"], repo_root)
                if rel is not None:
                    updated_decl = dict(decl)
                    updated_decl["path"] = rel
                    updated_inputs[key] = updated_decl
        normalized["inputs"] = updated_inputs
    return normalized


def _host_adapter_plan(value, selected_host_checks, *, preserve_verified_git=False):
    import copy

    host_plan = copy.deepcopy(value)
    host_plan.setdefault("selection", {})
    host_plan["selection"] = dict(host_plan["selection"])
    host_plan["selection"]["tests"] = []
    host_plan["selection"]["decision_origin"] = "explicit"
    # Narrowed internal host-check adapter drops non-host checks/tests so
    # inherited expected_checks/selection.check_scope no longer describe its set.
    host_plan["selection"].pop("check_scope", None)
    host_plan.pop("expected_checks", None)
    if isinstance(host_plan.get("inputs"), dict):
        host_plan["inputs"].pop("tach", None)
    host_plan["git"] = dict(host_plan.get("git") or {})
    if not preserve_verified_git and host_plan["git"].get("snapshot") != "index":
        # This is only the Host adapter's filesystem view. Preserve the
        # original Git identity in source_handoff, and do not claim an
        # exported Directory has the original ODB or verified full Tree.
        host_plan["git"]["execution_tree"] = None
        host_plan["git"]["index_tree"] = None
        host_plan["git"]["content_binding"] = None
        host_plan["git"]["snapshot"] = "worktree"
    host_plan["check_scope"] = list(selected_host_checks)
    host_plan["selection"]["checks"] = [
        item["name"] for item in selected_host_checks if item.get("name")
    ]
    return _plan_with_repo_relative_configs(host_plan)


async def _execute_dag(
    module,
    source,
    value,
    directory,
    selected_checks,
    prerequisites,
    report,
    artifacts,
    python_version,
    weaver_config,
    exported_content_id,
    edge_index=None,
):
    """Map v2 pre_execution_pass and data edges directly onto async Dagger work."""
    import tempfile

    from . import tooling

    git_context_excludes = tooling.GIT_CONTEXT_EXCLUDES
    from pathlib import Path

    from engineering_ci import execution, selection
    from engineering_ci.dependency import contract as dependency_contract

    chosen = value.get("selection") or {}
    targets = chosen.get("tests") or []
    framework = chosen.get("framework", "unittest")
    actions = execution._prerequisite_actions(value, None)
    if edge_index is None:
        edge_index = execution.pre_execution_edge_index(value)
    incoming = edge_index.incoming_lists()
    weaver_checks = {"weaver_registry", "weaver_live", "weaver_terminal"}
    host_checks = [
        item for item in selected_checks if item.get("name") not in weaver_checks
    ]
    host_plan = _host_adapter_plan(value, host_checks)
    verified_workflow_plan = None
    verified_workflow_authority = None
    raw_snapshot = (value.get("git") or {}).get("snapshot") or "worktree"
    if report.get("source_tree_verified") == "verified" or raw_snapshot == "worktree":
        verified_workflow_plan = _host_adapter_plan(
            value, host_checks, preserve_verified_git=True
        )
    if report.get("source_tree_verified") == "verified":
        vw_plan_ref = execution._canonical_sha256(verified_workflow_plan)
        vw_event = execution._plan_event_identity(verified_workflow_plan)
        vw_git = verified_workflow_plan.get("git") or {}
        vw_tree = (
            vw_git.get("execution_tree")
            or vw_git.get("tree")
            or vw_git.get("index_tree")
            or vw_git.get("merge_tree")
        )
        vw_tree_id = vw_git.get("source_tree_id")

        def verified_workflow_authority(request):
            return (
                report.get("source_tree_verified") == "verified"
                and request.get("kind") == "tree_materialization"
                and request.get("plan_ref") == vw_plan_ref
                and request.get("event") == vw_event
                and request.get("check") in execution._WORKFLOW_SCRIPT_CHECKS
                and request.get("source")
                == {"tree": vw_tree, "source_tree_id": vw_tree_id}
            )

    verified_profile = execution._profile_reference(
        _plan_with_repo_relative_configs(value),
        root=directory,
        execution_context="dagger_export",
    )
    selected_by_name = {item.get("name"): item for item in selected_checks}
    run_instance = report["execution_identity"]["execution_ref"]
    report["source_handoff"]["before_host_content_id"] = (
        selection.directory_content_id_for(directory, value["git"])
    )
    loop = asyncio.get_running_loop()
    scratch_root = Path.cwd().resolve()
    closure_records = []
    produced_files = []
    materialized_cache = {}
    native_producer_outputs = {}
    script_shared_cache = {}
    script_exec_cache = {}

    with tempfile.TemporaryDirectory(
        dir=scratch_root, prefix=".eci-artifacts-"
    ) as artifact_dir:
        artifact_root = Path(artifact_dir).resolve()
        (artifact_root / "prerequisite_action").mkdir(parents=True, exist_ok=True)
        tasks = {}

        def ensure_materialized(producer_root, rel, kind):
            key = (str(producer_root), rel, kind)
            if key not in materialized_cache:

                async def _materialize():
                    native_output = native_producer_outputs.get(str(producer_root))
                    if native_output is not None:
                        _, native = native_output
                        obj = (
                            native.directory(rel)
                            if kind == "directory"
                            else native.file(rel)
                        )
                        return await obj.sync()
                    scratch_rel = _scratch_relative(
                        Path(producer_root) / rel, scratch_root
                    )
                    current = dag.current_module()
                    obj = (
                        current.workdir(scratch_rel)
                        if kind == "directory"
                        else current.workdir_file(scratch_rel)
                    )
                    return await obj.sync()

                materialized_cache[key] = asyncio.create_task(_materialize())
            return materialized_cache[key]

        async def resolve_incoming(consumer_key):
            edges = incoming.get(consumer_key, ())
            if not edges:
                return None, [], []
            upstream = await asyncio.gather(
                *(
                    ensure(("prerequisite_action", e["producer_ref"]["name"]))
                    if e["producer_ref"]["kind"] == "prerequisite_action"
                    else ensure(("check_result", e["producer_ref"]["name"]))
                    for e in edges
                ),
                return_exceptions=True,
            )
            block_reasons = []
            blocked_by = []
            data_failures = []
            delivered = []
            seen_paths = {}
            seen_consumer_objects = set()

            def record_edge_failure(producer_ref, edge_item, reason_code, extra=None):
                blocked, failure, _closure = dependency_contract.project_blocked_edge(
                    producer_ref=producer_ref,
                    consumer_ref=edge_item.get("consumer_ref"),
                    output_ref=edge_item.get("output_ref"),
                    reason=reason_code,
                    data=edge_item.get("dependency_kind") == "data",
                    extra=extra,
                )
                block_reasons.append(reason_code)
                blocked_by.append(blocked)
                if failure is not None:
                    data_failures.append(failure)

            for edge, producer_out in zip(edges, upstream, strict=True):
                if isinstance(producer_out, BaseException):
                    if not isinstance(producer_out, Exception):
                        raise producer_out
                    reason = "pre_execution_prerequisite_not_executed"
                    record_edge_failure(
                        edge["producer_ref"],
                        edge,
                        reason,
                        {
                            "error_type": type(producer_out).__name__,
                            "diagnostic": str(producer_out),
                        },
                    )
                    continue
                producer_entry = (
                    producer_out[0] if isinstance(producer_out, tuple) else producer_out
                )
                p_ref = edge["producer_ref"]
                if (
                    edge["dependency_kind"] == "data"
                    and p_ref["kind"] != "prerequisite_action"
                ):
                    reason = "data_check_producer_unsupported"
                    blocked, failure, closure = (
                        dependency_contract.project_blocked_edge(
                            producer_ref=p_ref,
                            consumer_ref=edge["consumer_ref"],
                            output_ref=edge.get("output_ref"),
                            reason=reason,
                            data=True,
                        )
                    )
                    block_reasons.append(reason)
                    blocked_by.append(blocked)
                    data_failures.append(failure)
                    closure_records.append(closure)
                    continue
                producer_root = (
                    execution.producer_artifact_root(artifact_root, p_ref)
                    if p_ref["kind"] == "prerequisite_action"
                    else None
                )
                ok, reason, closure = execution.evaluate_edge(
                    edge, producer_entry, artifact_root=producer_root
                )
                if closure is not None:
                    closure_records.append(closure)
                    if closure.get("verified"):
                        materialized_for_edge = []
                        import_error = None
                        pending_seen = {}
                        for obj in closure.get("materialized_objects") or ():
                            rel = obj["path"]
                            kind = obj["kind"]
                            conflict = dependency_contract.admit_artifact_path(
                                seen_paths,
                                rel,
                                str(producer_root)
                                if producer_root is not None
                                else None,
                                paths_overlap=execution._artifact_paths_overlap,
                            )
                            if conflict is not None:
                                record_edge_failure(p_ref, edge, conflict)
                                continue
                            (outcome,) = await asyncio.gather(
                                ensure_materialized(producer_root, rel, kind),
                                return_exceptions=True,
                            )
                            if isinstance(outcome, BaseException):
                                if not isinstance(outcome, Exception):
                                    raise outcome
                                import_error = outcome
                                break
                            pending_seen[rel] = str(producer_root)
                            materialized_for_edge.append((rel, kind, outcome))
                        if import_error is not None:
                            reason = "dagger_workdir_import_failed"
                            closure["verified"] = False
                            closure["reason"] = reason
                            record_edge_failure(
                                p_ref,
                                edge,
                                reason,
                                {
                                    "error_type": type(import_error).__name__,
                                    "diagnostic": str(import_error),
                                },
                            )
                            continue
                        seen_paths.update(pending_seen)
                        for rel, kind, engine_obj in materialized_for_edge:
                            obj_key = (str(producer_root), rel, kind)
                            if obj_key not in seen_consumer_objects:
                                seen_consumer_objects.add(obj_key)
                                delivered.append((producer_root, rel, kind, engine_obj))
                            produced_files.append((p_ref, rel, kind, engine_obj))
                if not ok:
                    record_edge_failure(p_ref, edge, reason)
            if data_failures:
                _record_delivery_failure(
                    report, _consumer_ref_from_key(consumer_key), data_failures
                )
            elif block_reasons and consumer_key == ("execution_report", "artifacts"):
                _record_delivery_failure(
                    report,
                    {"kind": "execution_report", "name": "artifacts"},
                    [
                        {
                            "producer_ref": item.get("producer_ref"),
                            "reason": item.get("reason"),
                        }
                        for item in blocked_by
                    ]
                    or [{"reason": block_reasons[0]}],
                )
            return (block_reasons[0] if block_reasons else None), blocked_by, delivered

        async def compute_node(node_key):
            kind = node_key[0]
            if kind == "prerequisite_action":
                name = node_key[1]
                producer_ref = {"kind": "prerequisite_action", "name": name}
                spec = actions.get(name)
                producer_root = execution.producer_artifact_root(
                    artifact_root, producer_ref
                )
                if isinstance(spec, dict) and spec.get("type") == "dagger_command":
                    entry, outputs = await module._run_dagger_prerequisite(
                        source, name, spec
                    )
                    # Existing v2 closure validation still checks the actual
                    # exported bytes; downstream objects retain native outputs.
                    await outputs.export(str(producer_root))
                    native_producer_outputs[str(producer_root)] = (name, outputs)
                    return entry
                entry = await asyncio.to_thread(
                    execution.run_prerequisite_action,
                    name,
                    spec,
                    root=Path(directory),
                    execution_context="dagger_export",
                    artifact_root=producer_root,
                )
                _tag_command_prerequisites([entry])
                return entry
            if kind == "check_result":
                name = node_key[1]
                item = selected_by_name[name]
                block_reason, blocked_by, delivered = await resolve_incoming(
                    ("check", name)
                )
                if block_reason is not None:
                    entry = execution._blocked_consumer_entry(
                        name, item.get("status"), block_reason, blocked_by
                    )
                    if name not in weaver_checks:
                        entry = execution._decorate_checks(
                            host_plan,
                            [entry],
                            execution_context="dagger_export",
                            run_instance=run_instance,
                            profile_ref=verified_profile,
                        )[0]
                    return entry, None, {}
                generated_refs = execution.generated_input_refs(
                    list(closure_records), {"kind": "check", "name": name}
                )
                dag_objects = [
                    (rel, obj_kind, obj) for _, rel, obj_kind, obj in delivered
                ]
                consumer_source = _overlay_files(source, dag_objects)
                if report.get("tree_verified") is True and hasattr(
                    module, "_bound_public_source"
                ):
                    # Ordinary consumers get tree members plus Data Overlay,
                    # never the root Git Context reserved for Git-native checks.
                    consumed_source = _overlay_files(
                        _git_tree_members(source), dag_objects
                    )
                elif hasattr(module, "_bound_public_source"):
                    consumed_source = _overlay_bound_source(module, source, dag_objects)
                else:
                    consumed_source = None
                if name in weaver_checks:
                    native, check_files, metadata = await _weaver(
                        module,
                        consumer_source,
                        value,
                        directory,
                        item,
                        weaver_config,
                        report["source_tree_verified"],
                        context=report.get("execution_identity"),
                        generated_inputs=generated_refs,
                        consumed_source=consumed_source,
                        source_excludes=(
                            git_context_excludes
                            if report.get("tree_verified") is True
                            else None
                        ),
                    )
                    return native, check_files, metadata
                fs_files = [
                    (p_root, rel, obj_kind) for p_root, rel, obj_kind, _ in delivered
                ]
                runner = _make_hygiene_runner(
                    module,
                    consumer_source,
                    loop,
                    consumed_source=consumed_source,
                    exec_cache=script_exec_cache,
                    allow_container_workflow_tools=not bool(fs_files),
                )
                temporary = None
                consumer_root = Path(directory)
                artifact_paths = ()
                check_item = item
                if fs_files:
                    check_item = {
                        **item,
                        "generated_input_refs": generated_refs,
                        "generated_inputs_retained": True,
                    }
                    temporary, consumer_root = execution.build_consumer_view(
                        consumer_root, fs_files
                    )
                    artifact_paths = execution.artifact_target_paths(fs_files)
                use_verified_wf = (
                    verified_workflow_plan is not None
                    and name in execution._WORKFLOW_SCRIPT_CHECKS
                )
                try:
                    if raw_snapshot == "index":
                        bound_ok, bind_reason, _ = (
                            execution._verify_git_execution_binding(
                                host_plan,
                                Path(directory),
                                execution_context="dagger_export",
                            )
                        )
                    else:
                        bound_ok, bind_reason = True, None
                    if not bound_ok:
                        entry = execution._decorate_checks(
                            host_plan,
                            [
                                execution._blocked_consumer_entry(
                                    name,
                                    check_item.get("status"),
                                    bind_reason,
                                    [],
                                )
                            ],
                            execution_context="dagger_export",
                            run_instance=run_instance,
                            root=consumer_root,
                            profile_ref=verified_profile,
                            artifact_paths=artifact_paths,
                            base_root=Path(directory) if fs_files else None,
                        )[0]
                    else:
                        entry = await asyncio.to_thread(
                            execution.run_host_check,
                            verified_workflow_plan if use_verified_wf else host_plan,
                            check_item,
                            root=consumer_root,
                            runner=runner,
                            whitespace_runner=_make_index_whitespace_runner(
                                module, consumer_source, loop
                            ),
                            execution_context="dagger_export",
                            run_instance=run_instance,
                            artifact_paths=artifact_paths,
                            generated_input_refs=generated_refs,
                            shared_cache=None if fs_files else script_shared_cache,
                            profile_ref=verified_profile,
                            workflow_source_authority=(
                                verified_workflow_authority if use_verified_wf else None
                            ),
                            _consumer_source_root=Path(directory) if fs_files else None,
                            _consumer_generated_retained=bool(fs_files),
                        )
                finally:
                    if temporary is not None:
                        temporary.cleanup()
                return entry, None, {}
            if kind == "tests":
                block_reason, blocked_by, delivered = await resolve_incoming(("tests",))
                gate = execution.target_test_gate(
                    value, test_edges=incoming.get(("tests",), ())
                )
                if gate is not None:
                    requirement, coverage_scope = gate
                    payload = {
                        "tests": {
                            "status": "not_executed",
                            "exit_code": None,
                            "reason": requirement,
                        }
                    }
                    if coverage_scope is not None:
                        payload["coverage"] = {
                            **report.get("coverage", {}),
                            "scope": coverage_scope,
                        }
                    return payload, None
                if block_reason is not None:
                    return (
                        {
                            "tests": {
                                "status": "not_executed",
                                "exit_code": None,
                                "reason": block_reason,
                                "blocked_by": blocked_by,
                            }
                        },
                        None,
                    )
                generated_refs = execution.generated_input_refs(
                    list(closure_records), {"kind": "tests"}
                )
                dag_objects = [
                    (rel, obj_kind, obj) for _, rel, obj_kind, obj in delivered
                ]
                consumer_source = _overlay_files(source, dag_objects)
                if report.get("tree_verified") is True and hasattr(
                    module, "_bound_public_source"
                ):
                    # Ordinary consumers get tree members plus Data Overlay,
                    # never the root Git Context reserved for Git-native checks.
                    base_source = _git_tree_members(source)
                elif hasattr(module, "_bound_public_source"):
                    base_source = module._bound_public_source(source)
                else:
                    base_source = None
                consumed_source = (
                    _overlay_files(base_source, dag_objects)
                    if base_source is not None
                    else None
                )
                payload, test_files = await _tests(
                    module,
                    consumer_source,
                    targets,
                    framework,
                    python_version,
                    context=report.get("execution_identity"),
                    plan=value,
                    generated_inputs=generated_refs,
                    binding_root=directory
                    if report.get("tree_verified") is True
                    else None,
                    consumed_source=consumed_source,
                    target_source=base_source if dag_objects else None,
                )
                return payload, test_files
            if kind == "report_artifacts":
                await resolve_incoming(("execution_report", "artifacts"))
                return None

        def ensure(node_key):
            if node_key not in tasks:
                tasks[node_key] = asyncio.create_task(compute_node(node_key))
            return tasks[node_key]

        pre_names = {
            edge["producer_ref"]["name"]
            for edges in incoming.values()
            for edge in edges
            if edge["producer_ref"].get("kind") == "prerequisite_action"
        }
        post_prerequisites = [name for name in prerequisites if name not in pre_names]
        scheduled = []
        native_branches = []
        if targets:
            scheduled.append(("tests", ensure(("tests",))))
            native_branches.append("tests")
        for item in selected_checks:
            name = item.get("name")
            scheduled.append((("check", name), ensure(("check_result", name))))
            if name in weaver_checks:
                native_branches.append(name)
        for name in prerequisites:
            if name not in post_prerequisites:
                scheduled.append(
                    (("prereq", name), ensure(("prerequisite_action", name)))
                )
        if ("execution_report", "artifacts") in incoming:
            scheduled.append(
                (
                    ("execution_report", "artifacts"),
                    ensure(("report_artifacts",)),
                )
            )

        outputs = await asyncio.gather(
            *(task for _, task in scheduled), return_exceptions=True
        )
        for (slot, _), output in zip(scheduled, outputs, strict=True):
            if slot == "tests":
                if isinstance(output, BaseException):
                    if not isinstance(output, Exception):
                        raise output
                    report["tests"] = _native_failure("tests", output)
                else:
                    payload, test_files = output
                    report.update(payload)
                    if test_files is not None:
                        artifacts = artifacts.with_directory("tests", test_files)
            elif isinstance(slot, tuple) and slot[0] == "check":
                name = slot[1]
                if isinstance(output, BaseException):
                    if not isinstance(output, Exception):
                        raise output
                    report["checks"].append(_native_failure(name, output))
                else:
                    native, check_files, metadata = output
                    report.update(metadata)
                    report["checks"].append(native)
                    if check_files is not None:
                        artifacts = artifacts.with_directory(
                            "checks/" + name, check_files
                        )
            elif isinstance(slot, tuple) and slot[0] == "prereq":
                if isinstance(output, BaseException):
                    if not isinstance(output, Exception):
                        raise output
                    report["prerequisites"].append(_native_failure(slot[1], output))
                else:
                    report["prerequisites"].append(output)
            elif slot == ("execution_report", "artifacts") and isinstance(
                output, BaseException
            ):
                if not isinstance(output, Exception):
                    raise output
                _record_delivery_failure(
                    report,
                    {"kind": "execution_report", "name": "artifacts"},
                    [
                        {
                            "reason": "artifact_delivery_error",
                            "error_type": type(output).__name__,
                            "diagnostic": str(output),
                        }
                    ],
                )

        for name in post_prerequisites:
            try:
                output = await ensure(("prerequisite_action", name))
            except BaseException as error:
                if not isinstance(error, Exception):
                    raise
                report["prerequisites"].append(
                    {
                        "name": name,
                        "status": "not_executed",
                        "reason": "native_execution_error",
                        "error_type": type(error).__name__,
                        "diagnostic": str(error),
                    }
                )
            else:
                report["prerequisites"].append(output)

        omitted = execution.omitted_hygiene_checks(
            host_plan, host_checks, root=directory
        ) + execution.omitted_workflow_script_checks(
            host_plan, host_checks, root=directory
        )
        if omitted:
            report["checks"].extend(
                execution._decorate_checks(
                    host_plan,
                    omitted,
                    execution_context="dagger_export",
                    run_instance=run_instance,
                )
            )

        for name, native_outputs in sorted(native_producer_outputs.values()):
            artifacts = artifacts.with_directory(
                "prerequisites/" + name, native_outputs
            )

        bundle_error = False
        if produced_files:

            async def _finalize_artifacts():
                return await _bundle_produced(artifacts, produced_files).sync()

            (bundle_outcome,) = await asyncio.gather(
                _finalize_artifacts(), return_exceptions=True
            )
            if isinstance(bundle_outcome, BaseException):
                if not isinstance(bundle_outcome, Exception):
                    raise bundle_outcome
                bundle_error = True
                _record_delivery_failure(
                    report,
                    {"kind": "artifact_bundle"},
                    [
                        {
                            "reason": "dagger_workdir_import_failed",
                            "error_type": type(bundle_outcome).__name__,
                            "diagnostic": str(bundle_outcome),
                        }
                    ],
                )
            else:
                artifacts = bundle_outcome
        if closure_records:
            closure_records.sort(
                key=lambda entry: (
                    entry["producer_ref"].get("kind", ""),
                    entry["producer_ref"].get("name", ""),
                    entry["output_ref"].get("path", ""),
                )
            )
            report["artifact_closure"] = closure_records
            delivery_blocked = (report.get("artifact_delivery") or {}).get(
                "status"
            ) == "blocked"
            report["source_handoff"]["generated_outputs_delivered"] = (
                bool(closure_records)
                and all(entry["verified"] for entry in closure_records)
                and not delivery_blocked
            )
        has_data_edges = any(
            edge.get("dependency_kind") == "data"
            for edges in incoming.values()
            for edge in edges
        )
        if produced_files or has_data_edges or closure_records:
            retention_metadata = {}
            if not bundle_error:
                for rec in closure_records:
                    if not rec.get("verified"):
                        continue
                    key = execution._edge_retention_key(
                        rec["producer_ref"],
                        rec.get("consumer_ref"),
                        rec["output_ref"],
                    )
                    retention_metadata[key] = execution._artifact_retention_snapshot(
                        execution.producer_artifact_root(
                            artifact_root, rec["producer_ref"]
                        ),
                        rec["output_ref"],
                        producer_ref=rec["producer_ref"],
                    )
            report["producer_artifact_handoff"] = (
                execution.build_producer_artifact_handoff(
                    value,
                    closure_records=closure_records,
                    prerequisite_results=report.get("prerequisites") or (),
                    execution_identity=report.get("execution_identity"),
                    execution_context="dagger_export",
                    retention_metadata=retention_metadata,
                )
            )

        report["result_sharing"] = {
            "scope": "this_result_bundle",
            "native_branches": native_branches,
            "origin_execution_attributed": False,
        }
        after_host = selection.directory_content_id_for(directory, value["git"])
        report["source_handoff"]["host_result_ids"] = [
            result["result_id"]
            for check in report["checks"]
            for result in check.get("native_results") or ()
            if result.get("result_origin") == "host"
        ]
        report["source_handoff"]["after_host_content_id"] = after_host
        if after_host != exported_content_id:
            report.update(
                status="not_executed",
                reason="exported_source_changed",
                exit_code=4,
                tree_verified=False,
                source_tree_verified="failed_after_host_action",
            )
            report["source_handoff"]["generated_outputs_delivered"] = False
            report["source_handoff"]["native_results_source"] = (
                "immutable_input_before_host_action"
            )
            return report, artifacts, True
    return report, artifacts, False


async def execute(
    module,
    plan,
    source,
    python_version,
    weaver_config,
    *,
    run_ref=None,
    attempt_ref=None,
) -> PlanExecution:
    """Execute plan targets and preserve one complete native result bundle."""
    artifacts = dag.directory()
    import tempfile

    from engineering_ci import (
        execution,
        git_source,
        native_producer,
        plan_contract,
        selection,
    )
    from engineering_ci.planning import verification as planning_verification
    from engineering_ci.planning import view as planning_view

    identity = native_producer.execution_identity(
        run_ref=run_ref, attempt_ref=attempt_ref
    )

    raw = await plan.contents()
    artifacts = artifacts.with_new_file("plan.json", raw)
    try:
        value = json.loads(raw)
    except ValueError:
        return make_result(
            execution.plan_rejection(execution.ExecutionError("plan_invalid")),
            artifacts,
        )
    try:
        execution.validate_plan(value)
    except execution.ExecutionError as error:
        return make_result(execution.plan_rejection(error), artifacts)
    declaration_consistent = (
        True if value["schema_version"] == plan_contract.PLAN_VERSION else None
    )
    plan_view = planning_view.read_plan_view(value, error_type=execution.ExecutionError)
    targets = list(plan_view.test_targets)
    framework = plan_view.framework
    selected_checks = list(plan_view.eligible_checks)
    if targets:
        # A framework Check observes the existing tests producer.
        selected_checks = [
            item for item in selected_checks if item.get("name") != framework
        ]
    prerequisites = list(plan_view.prerequisites)
    if value.get("git", {}).get("snapshot") == "multi":
        return make_result(
            {
                "status": "not_executed",
                "reason": "multi_ref_requires_per_ref_execution",
                "plan_declaration_consistent": declaration_consistent,
            },
            artifacts,
        )
    no_work = not targets and not selected_checks and not prerequisites
    git = value.get("git") or {}
    source_tree_id = git.get("source_tree_id")
    execution_tree = git.get("execution_tree")
    index_tree = git.get("index_tree")
    index_identity_conflict = (
        index_tree is not None and index_tree != execution_tree
    ) or (bool(source_tree_id) and (not execution_tree or index_tree != execution_tree))
    if git.get("snapshot") == "index" and index_identity_conflict:
        return make_result(
            {
                "plan_declaration_consistent": declaration_consistent,
                "status": "not_executed",
                "reason": "dagger_export_index_source_unverified",
                "exit_code": 4,
                "plan": {"generator": value.get("generator"), "git": git},
            },
            artifacts,
        )
    tree_verified = False
    source_tree_state = "not_requested"
    source_digest = None
    input_closure_verified = "not_requested"
    with tempfile.TemporaryDirectory() as directory:
        await source.export(directory)
        from . import native_results

        try:
            exported_directory = await native_results.directory_reference(source)
        except Exception as error:  # noqa: BLE001 - retain exported run when optional directory identity fails
            exported_directory = {"status": "unavailable", "reason": str(error)}
        if source_tree_id and execution_tree:
            tree_verified, failure_reason, exported_content_id, _ = (
                selection.verify_protected_source_content(directory, git)
            )
            source_digest = exported_content_id
            source_tree_state = (
                "verified"
                if tree_verified
                else "unverified"
                if failure_reason == "source_tree_v1_proof_insufficient"
                else "failed"
            )
            if not tree_verified:
                return make_result(
                    {
                        "kind": execution.REPORT_KIND,
                        "schema_version": execution.SCHEMA_VERSION,
                        "plan_declaration_consistent": declaration_consistent,
                        "source_binding_verified": "unknown",
                        "status": "not_executed",
                        "reason": failure_reason or "source_tree_mismatch",
                        "exit_code": 4,
                        "tree_verified": False,
                        "source_tree_verified": source_tree_state,
                        "input_closure_verified": input_closure_verified,
                        "trusted": False,
                        "plan_execution_tree": execution_tree,
                        "source_tree_id": source_tree_id,
                        "source_digest": source_digest,
                    },
                    artifacts,
                )
        else:
            try:
                exported_content_id = selection.directory_content_id_for(directory, git)
            except (OSError, ValueError):
                exported_content_id = None
        scoped_plan = _plan_with_repo_relative_configs(value)
        try:
            if git_source.resolve_git_dir(directory) is not None:
                execution.validate_plan(scoped_plan, root=directory)
            config = (scoped_plan.get("inputs") or {}).get("config")
            if (
                isinstance(config, dict)
                and config.get("policy_scope") == "repo_target_tree"
            ):
                model, _, reason = execution._load_optional_selection_config(
                    scoped_plan, directory
                )
                if reason or model is None:
                    raise execution.ExecutionError(
                        reason or "selection_config_unavailable"
                    )
                planning_verification.validate_consumer_config(
                    scoped_plan["selection"], model, error_type=execution.ExecutionError
                )
        except execution.ExecutionError as error:
            return make_result(execution.plan_rejection(error), artifacts)
        if no_work:
            return make_result(
                {
                    "status": "not_executed",
                    "reason": "no_selected_tests",
                    "plan_declaration_consistent": declaration_consistent,
                },
                artifacts,
            )
        report = {
            "kind": execution.REPORT_KIND,
            "schema_version": execution.SCHEMA_VERSION,
            "dependency_contract": value.get("dependency_contract"),
            "plan_declaration_consistent": declaration_consistent,
            # Preserved metadata/export identity is not a verified #66
            # Source/Prerequisite receipt or actual-config binding.
            "source_binding_verified": "unknown",
            "plan": {"generator": value.get("generator"), "git": git},
            "execution_context": "dagger_export",
            "execution_identity": identity,
            "status": "passed",
            "exit_code": 0,
            "targets": targets,
            "framework": framework,
            # tree_verified is whole-tree Source-byte equivalence only when
            # that check ran. Post-completion uses input_closure_verified.
            # Neither field is #63 Check-evidence admission.
            "tree_verified": tree_verified,
            "source_tree_verified": source_tree_state,
            "input_closure_verified": input_closure_verified,
            "trusted": False,
            "plan_execution_tree": execution_tree,
            "source_tree_id": source_tree_id,
            "source_digest": source_digest,
            "tests": {"status": "not_executed", "exit_code": 3},
            "checks": [],
            "prerequisites": [],
            "source_handoff": {
                "original_git": git,
                "exported_content_id": exported_content_id,
                "host_context": "dagger_export",
                "original_git_snapshot_preserved": True,
                "parent_execution_ref": identity["execution_ref"],
                "run_ref": identity["run_ref"],
                "attempt_ref": identity["attempt_ref"],
                "source_proof_status": "export_observation_only",
                "directory": exported_directory,
            },
        }
        edge_index = execution.pre_execution_edge_index(value)
        if edge_index:
            report, artifacts, mutated = await _execute_dag(
                module,
                source,
                value,
                directory,
                selected_checks,
                prerequisites,
                report,
                artifacts,
                python_version,
                weaver_config,
                exported_content_id,
                edge_index=edge_index,
            )
            if mutated:
                return make_result(report, artifacts)
            _aggregate(report)
            return make_result(report, artifacts)

        artifacts = await _native_results(
            module,
            source,
            value,
            directory,
            selected_checks,
            report,
            artifacts,
            python_version,
            weaver_config,
        )
        if selected_checks or prerequisites:
            weaver_checks = {"weaver_registry", "weaver_live", "weaver_terminal"}
            host_checks = [
                item
                for item in selected_checks
                if item.get("name") not in weaver_checks
            ]
            check_plan = _host_adapter_plan(value, host_checks)
            loop = asyncio.get_running_loop()
            verified_profile = execution._profile_reference(
                _plan_with_repo_relative_configs(value),
                root=directory,
                execution_context="dagger_export",
            )
            report["source_handoff"]["before_host_content_id"] = (
                selection.directory_content_id_for(directory, git)
            )
            host = (
                await asyncio.to_thread(
                    execution.execute,
                    check_plan,
                    root=directory,
                    execution_context="dagger_export",
                    runner=_make_hygiene_runner(
                        module,
                        source,
                        loop,
                        consumed_source=(
                            _git_tree_members(source)
                            if tree_verified and hasattr(module, "_bound_public_source")
                            else module._bound_public_source(source)
                            if hasattr(module, "_bound_public_source")
                            else None
                        ),
                    ),
                    whitespace_runner=_make_index_whitespace_runner(
                        module, source, loop
                    ),
                    profile_ref=verified_profile,
                    run_instance=identity["execution_ref"],
                )
                if check_plan["check_scope"] or prerequisites
                else {
                    "status": "passed",
                    "exit_code": 0,
                    "checks": [],
                    "prerequisites": [],
                }
            )
            host_prerequisites = host.get("prerequisites") or []
            _tag_command_prerequisites(host_prerequisites)
            host_checks_out = host.get("checks") or []
            host_raw = json.dumps(host, sort_keys=True)
            artifacts = artifacts.with_new_file("host/report.json", host_raw)
            report["source_handoff"]["host_report_sha256"] = hashlib.sha256(
                host_raw.encode()
            ).hexdigest()
            report["source_handoff"]["host_result_ids"] = [
                result["result_id"]
                for check in host_checks_out
                for result in check.get("native_results") or ()
            ]
            if host_checks_out:
                report["checks"].extend(host_checks_out)
            elif host_checks and host.get("status") in {"blocked", "not_executed"}:
                reason = host.get("reason") or "required_checks_not_executed"
                report["checks"].extend(
                    execution._blocked_consumer_entry(
                        item.get("name"),
                        item.get("status"),
                        reason,
                        [],
                    )
                    for item in host_checks
                    if item.get("name")
                )
            report["prerequisites"] = host_prerequisites
            if (
                prerequisites
                and not host_prerequisites
                and host.get("status") in {"blocked", "not_executed"}
            ):
                reason = host.get("reason") or "required_checks_not_executed"
                report["prerequisites"] = [
                    {
                        "name": name,
                        "status": "not_executed",
                        "exit_code": None,
                        "reason": reason,
                    }
                    for name in prerequisites
                ]
            after_host = selection.directory_content_id_for(directory, git)
            report["source_handoff"]["after_host_content_id"] = after_host
            if after_host != exported_content_id:
                report.update(
                    status="not_executed",
                    reason="exported_source_changed",
                    exit_code=4,
                    tree_verified=False,
                    source_tree_verified="failed_after_host_action",
                )
                report["source_handoff"]["generated_outputs_delivered"] = False
                report["source_handoff"]["native_results_source"] = (
                    "immutable_input_before_host_action"
                )
                return make_result(report, artifacts)
    _aggregate(report)
    return make_result(report, artifacts)
