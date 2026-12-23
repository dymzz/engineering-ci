"""Run explicitly source-only prerequisites as ordinary cached Dagger Execs."""

import dagger

from engineering_ci import plan_contract


def _delivery_failure(stage: str, reason: str, error: Exception) -> dict:
    return {
        "status": "failed",
        "stage": stage,
        "reason": reason,
        "error_type": type(error).__name__,
        "diagnostic": str(error),
    }


async def run(client, source, name, spec, *, capture):
    plan_contract.validate_dagger_command(spec)
    image = client.container(platform=dagger.Platform(spec["platform"])).from_(
        spec["image"]
    )
    resolved_image = await image.image_ref()
    output_path = "/eci-artifacts"
    container = (
        image.with_mounted_directory("/workspace", source, read_only=True)
        .with_workdir("/workspace")
        .with_env_variable("PYTHONDONTWRITEBYTECODE", "1")
        .with_env_variable("ENGINEERING_CI_ARTIFACT_DIR", output_path)
        .with_exec(
            [
                "python",
                "-I",
                "-c",
                f"from pathlib import Path;Path({output_path!r}).mkdir()",
            ]
        )
    )
    argv = [arg.replace("{artifact_dir}", output_path) for arg in spec["argv"]]
    outcome, executed = await capture(container, argv, with_container=True)

    # Assemble the already-observed native execution result immediately after
    # capture completes so post-capture metadata/sync/id/digest/export errors
    # never erase the native exit code, stdout, stderr, or timestamps (E17).
    started = bool(outcome.get("execution_started", True))
    if not started:
        status = "not_executed"
        reason = outcome.get("spawn_error") or "command_spawn_failed"
        code = None
    else:
        raw_exit = outcome.get("process_exit")
        code = raw_exit if type(raw_exit) is int else outcome["exit_code"]
        status = "passed" if code == 0 else "failed"
        reason = None if code == 0 else "prerequisite_command_failed"

    observation = {
        "process_started_at": outcome["process_started_at"],
        "process_finished_at": outcome["process_finished_at"],
        "source_directory_digest": None,
        "image": resolved_image,
        "platform": spec["platform"],
        "source_read_only": True,
        "origin_execution_attributed": False,
    }
    entry = {
        "name": name,
        "type": "dagger_command",
        "status": status,
        "reason": reason,
        "execution_started": started,
        "exit_code": code,
        "argv": argv,
        "stdout": outcome["stdout"],
        "stderr": outcome["stderr"],
        "execution_context": "dagger_export",
        "execution_location": "dagger_container",
        "result_origin": "dagger",
        "engine_cache_policy": "native_exec",
        "engine_cache_outcome": "unknown",
        "observation": observation,
    }

    try:
        observation["source_directory_digest"] = await source.digest()
    except Exception as error:  # noqa: BLE001 - preserve captured native result when metadata digest fails
        observation["source_directory_digest_error"] = {
            "error_type": type(error).__name__,
            "diagnostic": str(error),
        }

    try:
        outputs = await executed.directory(output_path).sync()
    except Exception as error:  # noqa: BLE001 - preserve captured native result when output sync fails
        failure = _delivery_failure("sync", "prerequisite_artifact_sync_failed", error)
        entry["artifact_delivery"] = failure
        entry["artifact_ref"] = {**failure, "status": "unavailable"}
        return entry, None

    try:
        directory_id = str(await outputs.id())
    except Exception as error:  # noqa: BLE001 - preserve captured native result when output id query fails
        failure = _delivery_failure("id", "prerequisite_artifact_id_failed", error)
        entry["artifact_delivery"] = failure
        entry["artifact_ref"] = {**failure, "status": "unavailable"}
        return entry, None

    try:
        directory_digest = await outputs.digest()
    except Exception as error:  # noqa: BLE001 - preserve captured native result when output digest fails
        failure = _delivery_failure(
            "digest", "prerequisite_artifact_digest_failed", error
        )
        entry["artifact_delivery"] = failure
        entry["artifact_ref"] = {
            **failure,
            "status": "unavailable",
            "directory_id": directory_id,
        }
        return entry, None

    entry["artifact_ref"] = {
        "directory_id": directory_id,
        "digest": directory_digest,
    }
    return entry, outputs
