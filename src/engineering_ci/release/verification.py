"""Read one existing release Run and its evidence; never start execution."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from urllib.parse import quote

from ..identity import wire
from ..providers.github import attempts as github_attempts
from . import evidence as release_evidence
from . import manifest
from .version import normalize


def content(api, path, head):
    return release_evidence.remote_content(api, path, head)


def version_at(api, head):
    snapshot = release_evidence.remote_version_metadata(api, head)
    if snapshot.version is None:
        raise ValueError("Remote version does not match all project metadata fields")
    return snapshot.version


def target(api, ref, version):
    obj = api(f"git/ref/heads/{quote(ref, safe='')}")["object"]
    if obj.get("type") != "commit" or not manifest.SHA.fullmatch(obj["sha"]):
        raise ValueError("Remote branch does not resolve to a commit")
    head = obj["sha"]
    if normalize(version) != version_at(api, head):
        raise ValueError("Requested version does not match remote commit metadata")
    return {
        "version": normalize(version),
        "tag": "v" + normalize(version),
        "commit_sha": head,
        "ref": ref,
    }


def run_target(api, repository, run_id, version, ref=None):
    run = api(f"actions/runs/{run_id}")
    head = run["head_sha"]
    manifest.run_context(api, repository, head, run_id, run["run_attempt"])
    if (
        normalize(version) != version_at(api, head)
        or ref is not None
        and run.get("head_branch") != ref
    ):
        raise ValueError("Requested version or branch does not match the specified Run")
    return {
        "version": normalize(version),
        "tag": "v" + normalize(version),
        "commit_sha": head,
        "ref": run["head_branch"],
    }


def completed_run(api, repository, head, run_id, attempt, *, ref=None):
    current = api(f"actions/runs/{run_id}")
    if current.get("run_attempt") != attempt:
        raise ValueError("Verification is stale: Run attempt changed")
    context = manifest.run_context(api, repository, head, run_id, attempt)
    if (
        current.get("id") != run_id
        or current.get("head_sha") != head
        or current.get("status") != "completed"
        or current.get("conclusion") != "success"
        or ref is not None
        and current.get("head_branch") != ref
    ):
        raise ValueError(
            "Verification Run did not complete successfully for this commit"
        )
    return context


def evidence(api, value, repository, tag, head):
    observed = release_evidence.read_original_release_evidence(
        api, value, repository, tag, head, mode="validation"
    )
    return observed.manifest


def manifest_artifact(api, repository, head, run_id, asset_id):
    if type(asset_id) is not int or asset_id <= 0:
        raise ValueError("Invalid Manifest Artifact ID")
    item = api(f"actions/artifacts/{asset_id}")
    if (
        item.get("id") != asset_id
        or item.get("name") != "release-manifest"
        or item.get("expired") is not False
        or not 0 < item.get("size_in_bytes", 0) <= 2 * 1024 * 1024
        or item.get("workflow_run", {}).get("id") != run_id
        or item.get("workflow_run", {}).get("head_sha") != head
        or item.get("url")
        != f"https://api.github.com/repos/{repository}/actions/artifacts/{asset_id}"
    ):
        raise ValueError("Validation Manifest Artifact identity unavailable or expired")
    raw = api.artifact_archive(asset_id)
    digest = item.get("digest")
    if digest is not None and (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        or digest != "sha256:" + hashlib.sha256(raw).hexdigest()
    ):
        raise ValueError("Validation Manifest archive digest mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if (
                len(entries) != 1
                or entries[0].filename != "release-manifest.json"
                or entries[0].flag_bits & 1
                or not 0 < entries[0].file_size <= 1024 * 1024
            ):
                raise ValueError("Invalid validation Manifest archive layout")
            member_bytes = archive.read(entries[0])
    except (zipfile.BadZipFile, EOFError, RuntimeError) as error:
        raise ValueError("Corrupt validation Manifest archive") from error
    try:
        return wire.decode_document(
            member_bytes, max_bytes=manifest.MAX_MANIFEST_BYTES
        ).payload
    except wire.WireError as error:
        raise ValueError(
            f"Corrupt validation Manifest archive: {error.code}"
        ) from error


def validation(
    api,
    repository,
    identity,
    run_id,
    *,
    attempt=None,
    allow_historical_attempt=False,
):
    head, tag = identity["commit_sha"], identity["tag"]
    if attempt is None:
        run = api(f"actions/runs/{run_id}")
        attempt = run["run_attempt"]
    else:
        try:
            github_attempts.validate_attempt_membership(
                {"id": run_id, "run_attempt": attempt},
                run_id=run_id,
                run_attempt=attempt,
                allow_string_ids=False,
            )
        except github_attempts.AttemptProviderError as error:
            raise ValueError("Invalid Run attempt identity") from error
    run_attempt_payload = None
    if allow_historical_attempt:
        run_attempt_payload = api(f"actions/runs/{run_id}/attempts/{attempt}")
        manifest.run_context(
            api, repository, head, run_id, attempt, run=run_attempt_payload
        )
        if (
            run_attempt_payload.get("status") != "completed"
            or run_attempt_payload.get("conclusion") != "success"
            or (
                identity.get("ref") is not None
                and run_attempt_payload.get("head_branch") != identity["ref"]
            )
        ):
            raise ValueError(
                "Verification Run did not complete successfully for this commit"
            )
    else:
        completed_run(api, repository, head, run_id, attempt, ref=identity["ref"])
    asset_id = manifest.artifact_upload_id(
        api, "release-manifest", head, run_id, attempt
    )
    value = manifest_artifact(api, repository, head, run_id, asset_id)
    if (
        value.get("workflow", {}).get("run_id") != run_id
        or value["workflow"].get("run_attempt") != attempt
    ):
        raise ValueError("Validation Manifest belongs to another Run or attempt")
    observed = release_evidence.read_original_release_evidence(
        api,
        value,
        repository,
        tag,
        head,
        mode="historical_attempt" if allow_historical_attempt else "validation",
        ref=identity.get("ref"),
        run_attempt=run_attempt_payload if allow_historical_attempt else None,
    )
    return observed.manifest


def validation_state(api, repository, identity, run_id):
    run = api(f"actions/runs/{run_id}")
    attempt = run["run_attempt"]
    context = manifest.run_context(
        api, repository, identity["commit_sha"], run_id, attempt
    )
    if run.get("head_branch") != identity["ref"]:
        raise ValueError("Validation Run belongs to another branch")
    state, conclusion = run.get("status"), run.get("conclusion")
    if state in {"queued", "in_progress", "waiting", "pending", "requested"}:
        return {
            **context,
            "status": "running",
            "execution_status": state,
            "conclusion": None,
        }
    if state == "completed" and conclusion in {
        "failure",
        "cancelled",
        "timed_out",
        "skipped",
        "neutral",
        "action_required",
        "stale",
    }:
        return {
            **context,
            "status": "failed",
            "execution_status": state,
            "conclusion": conclusion,
        }
    if state != "completed" or conclusion != "success":
        return {**context, "status": "unavailable"}
    # X26: pass the fixed run_attempt into validation so a retry cannot silently re-select latest.
    value = validation(api, repository, identity, run_id, attempt=attempt)
    return {**value["workflow"], "status": "passed"}


def published(api, repository, tag, *, head=None):
    observed = release_evidence.read_published_release(api, repository, tag, head=head)
    if observed is None:
        return None
    if observed.status == "draft":
        return {
            "status": "draft",
            "release_url": observed.html_url,
            "commit_sha": observed.commit_sha,
        }
    return {
        "status": "published",
        "release_url": observed.html_url,
        "commit_sha": observed.commit_sha,
        "manifest": observed.manifest,
    }
