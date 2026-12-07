"""Record existing manual-release evidence; never execute tests or infer verdicts."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import platform
import re
import subprocess
from pathlib import Path

from ..github_cli import ApiError
from ..providers.github import attempts as github_attempts
from . import RELEASE_CONFIG
from .registry import (
    ARTIFACT_NAMES,
    ARTIFACT_OUTPUTS,
    ARTIFACT_UPLOAD_STEPS,
    CHECKS,
    DAGGER_POLICY_CHECKS,
    REQUIRED_TOOLS,
    SCOPES,
    STATES,
    TOOLS,
)

REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
TOOL_VERSION = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[a-z0-9.+-]*)$")
UPLOAD_RESULT = re.compile(
    r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]+(?:\.[0-9]+)?Z )?"
    r"Artifact ([a-z0-9-]+) has been successfully uploaded! "
    r"Final size is [0-9]+ bytes\. Artifact ID is ([1-9][0-9]*)"
)
# These are the actual v0.4.8 release jobs/steps, not a new execution plan.


class ReleaseEvidenceUnavailable(ValueError):
    """A native Release read did not return evidence. This is not a mismatch."""

    def __init__(self, message, *, error_class, http_status=None):
        super().__init__(message)
        self.error_class = error_class
        self.http_status = http_status


def _read_upload_step_log(api, job_id, step_number):
    """Read one upload step log. Transport and empty-log failures stay unavailable."""
    try:
        return api.job_step_log(job_id, step_number)
    except ApiError as exc:
        raise ReleaseEvidenceUnavailable(
            "Artifact upload step log is unreadable",
            error_class="ApiError",
            http_status=exc.status,
        ) from exc
    except ValueError as exc:
        raise ReleaseEvidenceUnavailable(
            "Artifact upload step log is unreadable",
            error_class="ValueError",
            http_status=None,
        ) from exc


def dagger_cli_version(output):
    """Read only the version from legacy or 1.0 CLI output."""
    version = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?"
    legacy = re.fullmatch(rf"dagger v({version})(?: [^\r\n]*)?", output.strip())
    if legacy:
        return legacy[1]
    fields = [
        line.strip()
        for line in output.splitlines()
        if line.strip().startswith("version:")
    ]
    match = (
        re.fullmatch(rf"version:[ \t]+v({version})", fields[0])
        if len(fields) == 1
        else None
    )
    if not match:
        raise ValueError("Dagger CLI version unavailable")
    return match[1]


def artifact_ids(needs):
    result = {}
    for name, (job, output) in ARTIFACT_OUTPUTS.items():
        value = needs.get(job, {}).get("outputs", {}).get(output, "")
        if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
            result[name] = int(value)
    return result


def workflow_jobs(api, run_id, attempt, head):
    try:
        snapshot = github_attempts.fetch_attempt_jobs(
            api,
            f"actions/runs/{run_id}/attempts/{attempt}/jobs",
            run_id=run_id,
            run_attempt=attempt,
            head_sha=head,
            per_page=100,
            max_pages=20,
            require_total_count=False,
            validate_statuses=False,
            require_run_fields=True,
            require_job_ids=False,
            allow_string_ids=False,
        )
    except github_attempts.AttemptProviderError as error:
        if error.code == "jobs_pagination_limit_exceeded":
            raise ValueError("GitHub metadata pagination exceeds limit") from error
        if error.code in {
            "jobs_total_count_invalid",
            "jobs_snapshot_inconsistent",
            "jobs_page_incomplete",
        }:
            raise ValueError(
                f"GitHub metadata pagination invalid: {error.code}"
            ) from error
        raise ValueError("Job does not match Run, attempt and commit") from error
    return list(snapshot.jobs)


def artifact_upload_id(api, name, head, run_id, attempt, *, jobs=None):
    """Read the Artifact ID reported by its producer in this Run attempt."""
    if jobs is None:
        jobs = workflow_jobs(api, run_id, attempt, head)
    job_name, step_name = ARTIFACT_UPLOAD_STEPS[name]
    sources = [job for job in jobs if job.get("name") == job_name]
    if len(sources) != 1:
        raise ValueError(
            f"Artifact upload job unavailable for this Run attempt: {name}"
        )
    job = sources[0]
    job_id = job.get("id")
    if (
        job.get("status") != "completed"
        or job.get("run_id") != run_id
        or job.get("run_attempt") != attempt
        or job.get("head_sha") != head
        or type(job_id) is not int
        or job_id <= 0
    ):
        raise ValueError(f"Artifact upload job does not match this Run attempt: {name}")
    steps = [
        step
        for step in job.get("steps", [])
        if step.get("name") == step_name
        or (step_name.endswith("@") and step.get("name", "").startswith(step_name))
    ]
    if (
        len(steps) != 1
        or steps[0].get("status") != "completed"
        or steps[0].get("conclusion") != "success"
    ):
        raise ValueError(f"Successful Artifact upload step unavailable: {name}")
    step_number = steps[0].get("number")
    if type(step_number) is not int or step_number <= 0:
        raise ValueError(f"Artifact upload step number unavailable: {name}")
    ids = []
    for line in _read_upload_step_log(api, job_id, step_number).splitlines():
        match = UPLOAD_RESULT.fullmatch(line)
        if match and match[1] == name:
            ids.append(int(match[2]))
    unique = set(ids)
    if len(unique) == 1:
        return unique.pop()
    # A readable log with no recognized ID, or several different IDs, does not
    # prove a conflicting producer. A single parsed ID that later disagrees with
    # the Manifest is a contradiction in artifact_metadata.
    raise ReleaseEvidenceUnavailable(
        f"Artifact upload step log does not prove one ID: {name}",
        error_class="ValueError",
        http_status=None,
    )


def artifact_metadata(
    api,
    repository,
    name,
    asset_id,
    head,
    run_id,
    attempt,
    *,
    jobs=None,
    allow_expired=False,
):
    if name not in ARTIFACT_NAMES or type(asset_id) is not int or asset_id <= 0:
        raise ValueError("Invalid native Artifact ID")
    item = api(f"actions/artifacts/{asset_id}")
    artifact_run = item.get("workflow_run")
    expected_url = (
        f"https://api.github.com/repos/{repository}/actions/artifacts/{asset_id}"
    )
    if (
        item.get("id") != asset_id
        or item.get("name") != name
        or not isinstance(artifact_run, dict)
        or artifact_run.get("head_sha") != head
        or artifact_run.get("id") != run_id
        or item.get("url") != expected_url
        or type(item.get("expired")) is not bool
    ):
        raise ValueError("Artifact identity or commit mismatch")
    if item.get("expired") and not allow_expired:
        return None
    if asset_id != artifact_upload_id(api, name, head, run_id, attempt, jobs=jobs):
        raise ValueError(
            f"Artifact ID does not match the upload step for this Run attempt: {name}"
        )
    return {
        "name": name,
        "id": asset_id,
        "digest": item.get("digest"),
        "url": item["url"],
    }


def encode(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encode(value), encoding="utf-8")


def tools(scope):
    records = []
    if scope == "core":
        records.append(
            {"name": "python", "version": platform.python_version(), "scope": scope}
        )
        for name in ("pytest", "pytest-cov"):
            records.append(
                {
                    "name": name,
                    "version": importlib.metadata.version(name),
                    "scope": scope,
                }
            )
    for name in ("uv",) if scope == "core" else ("uv", "ruff"):
        command = (
            ["uv", "--version"]
            if name == "uv"
            else ["uv", "run", "--no-sync", "ruff", "--version"]
        )
        output = subprocess.check_output(
            command, text=True, encoding="utf-8", timeout=60
        )
        match = re.fullmatch(rf"{name} (\S+)(?: .*)?\s*", output.strip())
        if not match:
            raise ValueError("Tool version unavailable")
        records.append({"name": name, "version": match[1], "scope": scope})
    return clean_tools(records)


def clean_tools(records):
    if not isinstance(records, list):
        raise TypeError("Invalid tool version evidence")
    result = []
    for item in records:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "version", "scope"}
            or item["name"] not in TOOLS
            or item["scope"] not in SCOPES
            or (item["scope"], item["name"]) not in REQUIRED_TOOLS
            or not isinstance(item["version"], str)
            or not TOOL_VERSION.fullmatch(item["version"])
        ):
            raise ValueError("Invalid tool version evidence")
        result.append(dict(item))
    if len({(item["scope"], item["name"]) for item in result}) != len(result):
        raise ValueError("Duplicate tool version evidence")
    return sorted(result, key=lambda item: (item["scope"], item["name"]))


def facts(directory):
    from .publishing import read_json, require_evidence

    require_evidence(directory)
    records = read_json(directory / "core/tool-versions.json")
    records += read_json(directory / "ruff/tool-versions.json")
    dagger = (
        (directory / "pytest/dagger-version.txt").read_text(encoding="utf-8").strip()
    )
    records.append(
        {"name": "dagger", "version": dagger_cli_version(dagger), "scope": "dagger_cli"}
    )
    security = read_json(directory / "security/report.json")
    records.append(
        {
            "name": "osv-scanner",
            "version": security["scanner"]["version"],
            "scope": "root_lock",
        }
    )
    checks = (
        (directory / "pytest/remaining-checks.txt")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    if not set(DAGGER_POLICY_CHECKS.values()).issubset(checks):
        raise ValueError("Existing Dagger policy execution evidence missing")
    records = clean_tools(records)
    if {(item["scope"], item["name"]) for item in records} != REQUIRED_TOOLS:
        raise ValueError("Required tool version evidence missing")
    return {"tools": records, "dagger_checks": sorted(set(checks))}


def pages(api, path, key):
    try:
        result = github_attempts.paginate_provider_list(
            api,
            path,
            items_key=key,
            per_page=100,
            max_pages=20,
            track_total_count=False,
            strict_limit=True,
        )
    except github_attempts.AttemptProviderError as error:
        if error.code == "provider_pagination_limit_exceeded":
            raise ValueError("GitHub metadata pagination exceeds limit") from error
        raise ValueError(f"GitHub metadata pagination invalid: {error.code}") from error
    return list(result.items)


def run_context(api, repository, head, run_id, attempt, *, publication=False):
    if not REPOSITORY.fullmatch(repository) or not SHA.fullmatch(head):
        raise ValueError("Invalid release identity")
    if (
        type(run_id) is not int
        or run_id <= 0
        or type(attempt) is not int
        or attempt <= 0
    ):
        raise ValueError("Invalid workflow identity")
    run = api(f"actions/runs/{run_id}/attempts/{attempt}")
    expected_url = f"https://github.com/{repository}/actions/runs/{run_id}"
    try:
        github_attempts.validate_attempt_membership(
            run,
            run_id=run_id,
            run_attempt=attempt,
            repository=repository,
            head_sha=head,
            allow_string_ids=False,
        )
    except github_attempts.AttemptProviderError as error:
        raise ValueError("Workflow does not match verified release identity") from error
    if (
        run.get("event") != "workflow_dispatch"
        or run.get("repository", {}).get("full_name") != repository
        or run.get("html_url") != expected_url
        or run.get("path", "").split("@")[0]
        != f".github/workflows/{RELEASE_CONFIG['workflow']}"
        or (publication and run.get("head_branch") != RELEASE_CONFIG["branch"])
    ):
        raise ValueError("Workflow does not match verified release identity")
    return {
        "run_id": run_id,
        "run_attempt": attempt,
        "run_url": expected_url,
        "event": "workflow_dispatch",
        "path": f".github/workflows/{RELEASE_CONFIG['workflow']}",
    }


def check_record(jobs, name, step):
    matches = [job for job in jobs if job["name"] == name]
    result = {
        "required": True,
        "status": "unavailable",
        "job": name,
        "job_id": None,
        "step": step,
        "job_conclusion": None,
        "step_conclusion": None,
    }
    if len(matches) != 1:
        return result
    job = matches[0]
    result["job_id"] = job["id"]
    result["job_conclusion"] = job.get("conclusion")
    steps = [item for item in job.get("steps", []) if item["name"] == step]
    if len(steps) != 1:
        return result
    result["step_conclusion"] = steps[0].get("conclusion")
    if job.get("status") != "completed" or steps[0].get("status") != "completed":
        return result
    # A successful report step cannot mask a failed original execution job.
    conclusions = [job.get("conclusion"), steps[0].get("conclusion")]
    result["status"] = next(
        (
            STATES.get(value, "unavailable")
            for value in conclusions
            if value != "success"
        ),
        "passed",
    )
    return result


def verify_original_evidence(api, value, repository, head):
    workflow = value["workflow"]
    run_id, attempt = workflow["run_id"], workflow["run_attempt"]
    jobs = workflow_jobs(api, run_id, attempt, head)
    for key, source in CHECKS.items():
        if check_record(jobs, *source) != value["checks"][key]:
            raise ValueError("Manifest does not match original Actions results")
    for item in value["artifacts"]:
        current = artifact_metadata(
            api,
            repository,
            item["name"],
            item["id"],
            head,
            run_id,
            attempt,
            jobs=jobs,
            allow_expired=True,
        )
        if item["digest"] is not None and item["digest"] != current["digest"]:
            raise ValueError("Manifest Artifact digest mismatch")


def manifest(api, repository, tag, head, run_id, attempt, mode, evidence, *, ids=None):
    if not tag.startswith("v") or not VERSION.fullmatch(tag[1:]):
        raise ValueError("Invalid release version")
    workflow = run_context(
        api, repository, head, run_id, attempt, publication=mode == "publication"
    )
    jobs = workflow_jobs(api, run_id, attempt, head)
    checks = {key: check_record(jobs, *source) for key, source in CHECKS.items()}
    for key, check in DAGGER_POLICY_CHECKS.items():
        record = dict(checks["dagger"])
        record["dagger_check"] = check
        if record["status"] == "passed" and (
            evidence is None or check not in evidence["dagger_checks"]
        ):
            record["status"] = "unavailable"
        checks[key] = record
    checks["core_coverage_threshold"] = {
        "required": False,
        "status": "not_enabled",
        "reason": "Core coverage is exported; no core coverage threshold is configured.",
    }
    checks["consumer_failure_probe"] = {
        "required": False,
        "status": "not_enabled",
        "reason": "The smoke-only Ruff rejection probe is disabled in core releases.",
    }
    records = clean_tools(evidence["tools"]) if evidence is not None else []
    if (
        checks["evidence"]["status"] == "passed"
        and {(item["scope"], item["name"]) for item in records} != REQUIRED_TOOLS
    ):
        checks["evidence"]["status"] = "unavailable"
    artifacts = []
    for name, asset_id in (ids or {}).items():
        record = artifact_metadata(
            api, repository, name, asset_id, head, run_id, attempt, jobs=jobs
        )
        if record is not None:
            artifacts.append(record)
    if (
        checks["evidence"]["status"] == "passed"
        and {item["name"] for item in artifacts} != ARTIFACT_NAMES
    ):
        checks["evidence"]["status"] = "unavailable"
    result = {
        "schema_version": 1,
        "repository": repository,
        "release": {
            "version": tag[1:],
            "tag": tag,
            "commit_sha": head,
            "release_url": None,
        },
        "workflow": workflow,
        "mode": mode,
        "checks": checks,
        "tools": records,
        "artifacts": sorted(artifacts, key=lambda item: (item["name"], item["id"])),
        "result": "passed"
        if all(
            item["status"] == "passed" for item in checks.values() if item["required"]
        )
        else "failed",
    }
    validate(result, repository, tag, head)
    return result


def validate(value, repository, tag, head, *, published=False):
    """Validate the fixed publication contract; do not trust arbitrary artifact JSON."""
    if not REPOSITORY.fullmatch(repository):
        raise ValueError("Invalid Manifest repository")
    expected = {
        "schema_version",
        "repository",
        "release",
        "workflow",
        "mode",
        "checks",
        "tools",
        "artifacts",
        "result",
    }
    if (
        set(value) != expected
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or value["repository"] != repository
    ):
        raise ValueError("Manifest schema or repository mismatch")
    identity = value["release"]
    if (
        set(identity) != {"version", "tag", "commit_sha", "release_url"}
        or not SHA.fullmatch(head)
        or not tag.startswith("v")
        or not VERSION.fullmatch(tag[1:])
        or identity["version"] != tag[1:]
        or identity["tag"] != tag
        or identity["commit_sha"] != head
    ):
        raise ValueError("Manifest version or SHA mismatch")
    workflow = value["workflow"]
    if (
        set(workflow) != {"run_id", "run_attempt", "run_url", "event", "path"}
        or type(workflow["run_id"]) is not int
        or workflow["run_id"] <= 0
        or type(workflow["run_attempt"]) is not int
        or workflow["run_attempt"] <= 0
        or workflow["run_url"]
        != f"https://github.com/{repository}/actions/runs/{workflow['run_id']}"
        or workflow["event"] != "workflow_dispatch"
        or workflow["path"] != f".github/workflows/{RELEASE_CONFIG['workflow']}"
        or value["mode"] not in {"validation", "publication"}
    ):
        raise ValueError("Manifest workflow identity mismatch")
    url = identity["release_url"]
    if url is not None and not re.fullmatch(
        rf"https://api\.github\.com/repos/{re.escape(repository)}/releases/[1-9][0-9]*",
        url,
    ):
        raise ValueError("Invalid actual Release URL")
    required = set(CHECKS) | set(DAGGER_POLICY_CHECKS)
    optional = {"core_coverage_threshold", "consumer_failure_probe"}
    if set(value["checks"]) != required | optional:
        raise ValueError("Missing or unexpected manifest checks")
    for key, record in value["checks"].items():
        if key in optional:
            if record.get("required") is not False or record != {
                "required": False,
                "status": "not_enabled",
                "reason": (
                    "Core coverage is exported; no core coverage threshold is configured."
                    if key == "core_coverage_threshold"
                    else "The smoke-only Ruff rejection probe is disabled in core releases."
                ),
            }:
                raise ValueError("Invalid optional check")
            continue
        source = "dagger" if key in DAGGER_POLICY_CHECKS else key
        fields = {
            "required",
            "status",
            "job",
            "job_id",
            "step",
            "job_conclusion",
            "step_conclusion",
        }
        if key in DAGGER_POLICY_CHECKS:
            fields.add("dagger_check")
            if record.get("dagger_check") != DAGGER_POLICY_CHECKS[key]:
                raise ValueError("Invalid Dagger check")
        if (
            set(record) != fields
            or record["required"] is not True
            or (record["job"], record["step"]) != CHECKS[source]
            or record["status"] not in set(STATES.values())
            or record["job_conclusion"] not in {None, *STATES}
            or record["step_conclusion"] not in {None, *STATES}
            or (
                record["job_id"] is not None
                and (type(record["job_id"]) is not int or record["job_id"] <= 0)
            )
        ):
            raise ValueError("Invalid required check")
        if record["status"] == "passed" and (
            record["job_conclusion"] != "success"
            or record["step_conclusion"] != "success"
            or record["job_id"] is None
        ):
            raise ValueError("Passed check lacks original successful execution")
    if clean_tools(value["tools"]) != value["tools"]:
        raise ValueError("Invalid or unsorted tool evidence")
    if (
        value["result"] == "passed"
        and {(item["scope"], item["name"]) for item in value["tools"]} != REQUIRED_TOOLS
    ):
        raise ValueError("Passed manifest lacks required tool evidence")
    for item in value["artifacts"]:
        if (
            set(item) != {"name", "id", "digest", "url"}
            or item["name"] not in ARTIFACT_NAMES
            or type(item["id"]) is not int
            or item["id"] <= 0
            or item["url"]
            != f"https://api.github.com/repos/{repository}/actions/artifacts/{item['id']}"
            or (
                item["digest"] is not None
                and not re.fullmatch(r"sha256:[0-9a-f]{64}", item["digest"])
            )
        ):
            raise ValueError("Invalid artifact metadata")
    if len({item["name"] for item in value["artifacts"]}) != len(
        value["artifacts"]
    ) or len({item["id"] for item in value["artifacts"]}) != len(value["artifacts"]):
        raise ValueError("Duplicate artifact references")
    passed = all(value["checks"][key]["status"] == "passed" for key in required)
    if passed and {item["name"] for item in value["artifacts"]} != ARTIFACT_NAMES:
        raise ValueError("Passed manifest lacks required artifact references")
    if value["result"] != ("passed" if passed else "failed"):
        raise ValueError("Manifest aggregate does not match checks")
    if published and (
        not passed
        or value["mode"] != "publication"
        or url is None
        or not value["tools"]
    ):
        raise ValueError("Publication requires complete passed evidence")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("tools", "facts"))
    parser.add_argument("--scope", choices=("core", "ruff"))
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "tools":
            if args.scope is None:
                raise ValueError("Tool scope required")
            value = tools(args.scope)
        else:
            if args.directory is None:
                raise ValueError("Evidence directory required")
            value = facts(args.directory)
        write(args.output, value)
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        parser.exit(
            1, "Release evidence unavailable; inspect original job diagnostics.\n"
        )


if __name__ == "__main__":
    raise SystemExit(main())
