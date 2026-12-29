"""Release evidence uses existing Actions facts and mocked publication only."""

import copy
import json
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
from engineering_ci.release import evidence as release_evidence
from engineering_ci.release import manifest as evidence
from engineering_ci.release import publishing as release

HEAD = "a" * 40
TAG = "v0.4.11"
REPOSITORY = "example/ci"
IDS = {name: 45 + index for index, name in enumerate(sorted(evidence.ARTIFACT_NAMES))}


class ManifestGitHub:
    def __init__(self):
        self.run = {
            "id": 123,
            "run_attempt": 1,
            "head_sha": HEAD,
            "event": "workflow_dispatch",
            "repository": {"full_name": REPOSITORY},
            "html_url": f"https://github.com/{REPOSITORY}/actions/runs/123",
            "path": ".github/workflows/release.yml",
            "head_branch": "main",
            "token": "ghp_DO_NOT_RECORD",
        }
        groups = {}
        for name, step in evidence.CHECKS.values():
            if name not in groups:
                groups[name] = {
                    "id": len(groups) + 1,
                    "run_id": 123,
                    "run_attempt": 1,
                    "head_sha": HEAD,
                    "name": name,
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [],
                }
            groups[name]["steps"].append(
                {"name": step, "status": "completed", "conclusion": "success"}
            )
        groups["verified"] = {
            "id": len(groups) + 1,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": HEAD,
            "name": "verified",
            "status": "completed",
            "conclusion": "success",
            "steps": [],
        }
        self.upload_ids = {}
        for name, (job_name, step_name) in evidence.ARTIFACT_UPLOAD_STEPS.items():
            job = groups[job_name]
            number = len(job["steps"]) + 1
            job["steps"].append(
                {
                    "name": step_name + "v7.0.2"
                    if step_name.endswith("@")
                    else step_name,
                    "number": number,
                    "status": "completed",
                    "conclusion": "success",
                }
            )
            self.upload_ids[job["id"], number] = (name, IDS.get(name, 99))
        self.jobs = list(groups.values())
        self.artifacts = [
            {
                "id": asset_id,
                "name": name,
                "url": f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{asset_id}",
                "expired": False,
                "digest": "sha256:" + "c" * 64,
                "workflow_run": {"head_sha": HEAD, "id": 123},
                "archive_download_url": "https://secret.example/?token=DO_NOT_RECORD",
            }
            for name, asset_id in IDS.items()
        ]

    def __call__(self, path, method="GET", data=None):
        if path == "actions/runs/123/attempts/1":
            return self.run
        if path.startswith("actions/runs/123/attempts/1/jobs?"):
            return {"jobs": self.jobs}
        if path.startswith("actions/artifacts/"):
            asset_id = int(path.rsplit("/", 1)[1])
            for item in self.artifacts:
                if item["id"] == asset_id:
                    return item
            raise release.ApiError(404)
        raise AssertionError((path, method, data))

    def job_step_log(self, job_id, step_number):
        name, asset_id = self.upload_ids[job_id, step_number]
        return (
            f"2026-10-10T12:23:50.0105940Z Artifact {name} has been successfully uploaded! "
            f"Final size is 2005 bytes. Artifact ID is {asset_id}\n"
        )


def facts():
    return {
        "tools": evidence.clean_tools(
            [
                {"name": name, "version": version, "scope": scope}
                for name, version, scope in [
                    ("python", "3.14.0", "core"),
                    ("uv", "0.12.23", "core"),
                    ("pytest", "9.0.3", "core"),
                    ("pytest-cov", "7.0.0", "core"),
                    ("uv", "0.12.23", "ruff"),
                    ("ruff", "0.16.10", "ruff"),
                    ("dagger", "0.21.10", "dagger_cli"),
                    ("osv-scanner", "2.6.0", "root_lock"),
                ]
            ]
        ),
        "dagger_checks": list(evidence.DAGGER_POLICY_CHECKS.values()),
    }


def make_manifest(api=None, mode="publication", source=None, ids=None):
    return evidence.manifest(
        api or ManifestGitHub(),
        REPOSITORY,
        TAG,
        HEAD,
        123,
        1,
        mode,
        facts() if source is None else source,
        ids=IDS if ids is None else ids,
    )


def publish(api, value=None):
    with tempfile.TemporaryDirectory() as temp:
        return release.publish_release(
            api,
            TAG,
            HEAD,
            make_manifest(api) if value is None else value,
            Path(temp) / "release-manifest.json",
        )


def test_identity_schema_deterministic_and_no_sensitive_output():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GH_TOKEN", "ghp_ENV_DO_NOT_RECORD")
        value = make_manifest()
    assert value == make_manifest()
    assert evidence.encode(value) == evidence.encode(make_manifest())
    assert value["release"] == {
        "version": "0.4.11",
        "tag": TAG,
        "commit_sha": HEAD,
        "release_url": None,
    }
    assert value["workflow"]["run_id"] == 123
    assert value["checks"]["core_coverage_threshold"]["status"] == "not_enabled"
    assert value["checks"]["consumer_failure_probe"]["required"] is False
    assert value["result"] == "passed"
    assert "DO_NOT_RECORD" not in evidence.encode(value)
    assert "archive_download_url" not in evidence.encode(value)
    schema = json.loads(
        (ROOT / "docs/architecture/release/manifest.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(schema["required"]) == set(value)
    assert set(schema["properties"]["checks"]["required"]) == set(value["checks"])
    assert schema["additionalProperties"] is False
    evidence.validate(value, REPOSITORY, TAG, HEAD)


@pytest.mark.parametrize(
    "conclusion", ["failure", "skipped", "cancelled", "timed_out", None]
)
def test_required_job_or_step_is_never_faked_as_passed(conclusion):
    api = ManifestGitHub()
    api.jobs[0]["conclusion"] = conclusion
    value = make_manifest(api)
    assert value["result"] == "failed"
    assert value["checks"]["candidate"]["status"] != "passed"
    api = ManifestGitHub()
    api.jobs[0]["steps"][0]["conclusion"] = conclusion
    assert make_manifest(api)["result"] == "failed"


def test_missing_duplicate_or_running_results_are_unavailable():
    for change in ("missing", "duplicate", "running", "missing_step"):
        api = ManifestGitHub()
        if change == "missing":
            api.jobs.pop(0)
        elif change == "duplicate":
            duplicate = copy.deepcopy(api.jobs[0])
            duplicate["id"] = 999
            api.jobs.append(duplicate)
        elif change == "running":
            api.jobs[0]["status"] = "in_progress"
        else:
            api.jobs[0]["steps"] = []
        assert make_manifest(api)["checks"]["candidate"]["status"] == "unavailable"


def test_report_success_cannot_mask_failed_original_execution():
    api = ManifestGitHub()
    job = next(job for job in api.jobs if job["name"] == "complete-ci / checks")
    job["conclusion"] = "failure"
    value = make_manifest(api)
    assert value["checks"]["tests"]["status"] == "failed"
    assert value["checks"]["tests"]["step_conclusion"] == "success"
    assert value["result"] == "failed"


def test_policy_checks_require_existing_execution_evidence():
    source = facts()
    source["dagger_checks"] = []
    value = make_manifest(source=source)
    assert value["checks"]["coverage"]["status"] == "unavailable"
    assert value["checks"]["python_matrix"]["status"] == "unavailable"
    assert value["result"] == "failed"
    value = evidence.manifest(
        ManifestGitHub(), REPOSITORY, TAG, HEAD, 123, 1, "validation", None
    )
    assert not value["tools"]
    assert value["checks"]["evidence"]["status"] == "unavailable"


def test_missing_artifacts_or_tools_cannot_claim_passed():
    api = ManifestGitHub()
    api.artifacts = []
    value = make_manifest(api, ids={})
    assert value["result"] == "failed"
    assert value["checks"]["evidence"]["status"] == "unavailable"
    value = make_manifest()
    value["artifacts"] = []
    with pytest.raises(ValueError, match="artifact references"):
        evidence.validate(value, REPOSITORY, TAG, HEAD)
    value = make_manifest()
    value["tools"] = []
    with pytest.raises(ValueError, match="tool evidence"):
        evidence.validate(value, REPOSITORY, TAG, HEAD)


def test_publication_evidence_must_be_a_manual_main_run():
    api = ManifestGitHub()
    api.run["head_branch"] = "candidate"
    with pytest.raises(ValueError, match="identity"):
        make_manifest(api, mode="publication")
    assert make_manifest(api, mode="validation")["result"] == "passed"


@pytest.mark.parametrize(
    "output,version",
    [
        ("dagger v0.21.10 linux/amd64\n", "0.21.10"),
        (
            (
                "version:     v1.0.0-beta.16\ncommit:      2d95ef98\ndirty:       no\n"
                "platform:    windows(10.0.22631)/amd64\n"
                "runner-host: docker-container://dagger-engine\n"
            ),
            "1.0.0-beta.16",
        ),
    ],
)
def test_actual_tool_files_are_required_and_scoped(tmp_path, output, version):
    for name in ("core", "ruff", "pytest", "security"):
        (tmp_path / name).mkdir()
    records = facts()["tools"]
    for item in records:
        if item["name"] == "dagger":
            item["version"] = version
    for scope in ("core", "ruff"):
        evidence.write(
            tmp_path / scope / "tool-versions.json",
            [item for item in records if item["scope"] == scope],
        )
    (tmp_path / "pytest/dagger-version.txt").write_text(output)
    (tmp_path / "pytest/remaining-checks.txt").write_text(
        "\n".join(evidence.DAGGER_POLICY_CHECKS.values()) + "\n"
    )
    evidence.write(tmp_path / "security/report.json", {"scanner": {"version": "2.6.0"}})
    assert release_evidence.facts(tmp_path, verify=False)["tools"] == records
    (tmp_path / "pytest/dagger-version.txt").unlink()
    with pytest.raises(FileNotFoundError, match="dagger-version.txt"):
        release_evidence.facts(tmp_path, verify=False)


@pytest.mark.parametrize(
    "output",
    [
        "version: v1.0.0-beta.16 token=SECRET",
        "version: v1.0.0-beta.16\nversion: v0.21.10",
        "version: main",
        "commit: 2d95ef98",
    ],
)
def test_dagger_cli_version_rejects_missing_or_ambiguous_output(output):
    with pytest.raises(ValueError, match="Dagger CLI version unavailable"):
        evidence.dagger_cli_version(output)


def test_dagger_cli_version_does_not_record_runner_credentials():
    assert (
        evidence.dagger_cli_version(
            "version: v1.0.0-beta.16\nrunner-host: tls://user:SECRET@example.invalid\n"
        )
        == "1.0.0-beta.16"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "b" * 40),
        ("id", 9),
        ("run_attempt", 2),
        ("event", "push"),
        ("path", ".github/workflows/ci.yml"),
        ("html_url", "https://secret.example/?token=SECRET"),
        ("repository", {"full_name": "wrong/repo"}),
    ],
)
def test_workflow_identity_conflicts_are_rejected(field, value):
    api = ManifestGitHub()
    api.run[field] = value
    with pytest.raises(ValueError, match="identity"):
        make_manifest(api)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value["release"].update(commit_sha="b" * 40),
        lambda value: value["release"].update(version="0.4.8"),
        lambda value: value["release"].update(tag="v0.4.8"),
        lambda value: value["checks"]["tests"].update(status="unknown"),
        lambda value: value["checks"].pop("tests"),
        lambda value: value.update(token="SECRET"),
        lambda value: value["tools"][0].update(version="1.0.0 token=SECRET"),
        lambda value: value["checks"]["tests"].update(step_conclusion="failure"),
        lambda value: value["workflow"].update(run_id=True),
        lambda value: value.update(schema_version=True),
    ],
)
def test_invalid_or_sensitive_manifest_is_rejected(mutation):
    value = make_manifest()
    mutation(value)
    with pytest.raises(ValueError):
        evidence.validate(value, REPOSITORY, TAG, HEAD)


def test_artifact_identity_and_api_errors_are_not_success():
    api = ManifestGitHub()
    api.artifacts[0]["workflow_run"]["head_sha"] = "b" * 40
    with pytest.raises(ValueError, match="Artifact identity"):
        make_manifest(api)

    def unavailable(*_):
        raise release.ApiError(503)

    with pytest.raises(release.ApiError):
        make_manifest(unavailable)


def test_pagination_preserves_current_attempt():
    calls = []

    def api(path):
        calls.append(path)
        return {"jobs": list(range(100)) if path.endswith("&page=1") else [100]}

    assert len(evidence.pages(api, "actions/runs/123/attempts/2/jobs", "jobs")) == 101
    assert calls[-1].endswith("page=2")


def test_schema_registry_enums_and_required_contract_do_not_drift():
    schema = json.loads(
        (ROOT / "docs/architecture/release/manifest.schema.json").read_text(
            encoding="utf-8"
        )
    )
    fields = schema["properties"]
    assert (
        schema["$id"]
        == "https://github.com/dymzz/engineering-ci/blob/main/docs/architecture/release/manifest.schema.json"
    )
    assert set(fields["checks"]["required"]) == set(evidence.CHECKS) | set(
        evidence.DAGGER_POLICY_CHECKS
    ) | {
        "core_coverage_threshold",
        "consumer_failure_probe",
    }
    assert set(schema["$defs"]["check"]["properties"]["status"]["enum"]) == set(
        evidence.STATES.values()
    )
    tool = fields["tools"]["items"]["properties"]
    assert set(tool["name"]["enum"]) == evidence.TOOLS
    assert set(tool["scope"]["enum"]) == evidence.SCOPES
    assert tool["version"]["pattern"] == evidence.TOOL_VERSION.pattern
    pairs = {
        (
            entry["contains"]["properties"]["scope"]["const"],
            entry["contains"]["properties"]["name"]["const"],
        )
        for entry in fields["tools"]["allOf"]
    }
    assert pairs == evidence.REQUIRED_TOOLS
    assert (
        set(fields["artifacts"]["items"]["properties"]["name"]["enum"])
        == evidence.ARTIFACT_NAMES
    )
    assert fields["tools"]["maxItems"] == len(evidence.REQUIRED_TOOLS)
    assert fields["artifacts"]["maxItems"] == len(evidence.ARTIFACT_NAMES)
    checks = fields["checks"]["properties"]
    for key, (job, step) in evidence.CHECKS.items():
        assert checks[key]["properties"]["job"]["const"] == job
        assert checks[key]["properties"]["step"]["const"] == step
    for key, name in evidence.DAGGER_POLICY_CHECKS.items():
        assert checks[key]["properties"]["dagger_check"]["const"] == name
    for key in ("core_coverage_threshold", "consumer_failure_probe"):
        assert (
            checks[key]["properties"]["reason"]["const"]
            == make_manifest()["checks"][key]["reason"]
        )


def test_native_artifact_ids_are_exact_and_missing_values_are_not_inferred():
    needs = {}
    for name, (job, output) in evidence.ARTIFACT_OUTPUTS.items():
        needs.setdefault(job, {"outputs": {}})["outputs"][output] = str(IDS[name])
    assert evidence.artifact_ids(needs) == IDS
    for invalid in ("", "0", "045", "1\n2", True, 45):
        wrong = copy.deepcopy(needs)
        wrong["complete-ci"]["outputs"]["pytest_artifact_id"] = invalid
        assert "pytest-report" not in evidence.artifact_ids(wrong)


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", 999),
        ("run_attempt", 2),
        ("head_sha", "b" * 40),
    ],
)
def test_job_identity_from_wrong_attempt_or_commit_is_rejected(field, value):
    api = ManifestGitHub()
    api.jobs[0][field] = value
    with pytest.raises(ValueError, match="Run, attempt and commit"):
        make_manifest(api)


def test_old_artifacts_of_same_run_and_sha_are_not_enumerated_or_selected():
    api = ManifestGitHub()
    old = {
        **api.artifacts[0],
        "id": 999,
        "url": f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/999",
    }
    api.artifacts.append(old)
    value = make_manifest(api)
    assert {item["id"] for item in value["artifacts"]} == set(IDS.values())
    assert 999 not in {item["id"] for item in value["artifacts"]}
    with pytest.raises(ValueError, match="Artifact ID does not match the upload step"):
        make_manifest(api, ids={**IDS, old["name"]: old["id"]})
    api.artifacts[0]["workflow_run"]["id"] = 999
    with pytest.raises(ValueError, match="Artifact identity"):
        make_manifest(api)


def test_expired_artifacts_block_new_evidence_but_metadata_can_validate_history():
    api = ManifestGitHub()
    api.artifacts[0]["expired"] = True
    assert make_manifest(api)["result"] == "failed"
    item = api.artifacts[0]
    record = evidence.artifact_metadata(
        api,
        REPOSITORY,
        item["name"],
        item["id"],
        HEAD,
        123,
        1,
        allow_expired=True,
    )
    assert record["id"] == item["id"]


def test_no_extra_test_execution_or_consumer_defaults():
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert workflow.count("uses: ./.github/workflows/ci.yml") == 1
    assert workflow.count("uses: ./.github/workflows/reusable-python-ci.yml") == 1
    assert "dagger call" not in workflow and "pytest -q" not in workflow
    assert "publish=false" not in workflow  # YAML boolean default remains false.
    assert "generate_release_notes" in (
        ROOT / "src/engineering_ci/release/publishing.py"
    ).read_text(encoding="utf-8")


def test_workflow_jobs_enforces_attempt_provider_total_count_and_unique_job_ids():
    class DriftTotalAPI(ManifestGitHub):
        def __call__(self, path, method="GET", data=None):
            if path.startswith("actions/runs/123/attempts/1/jobs?"):
                return {"total_count": len(self.jobs) + 5, "jobs": self.jobs}
            return super().__call__(path, method, data)

    with pytest.raises(ValueError, match="GitHub metadata pagination invalid"):
        evidence.workflow_jobs(DriftTotalAPI(), 123, 1, HEAD)

    dup_id_api = ManifestGitHub()
    dup_id_api.jobs.append(copy.deepcopy(dup_id_api.jobs[0]))
    with pytest.raises(ValueError, match="jobs_snapshot_inconsistent"):
        evidence.workflow_jobs(dup_id_api, 123, 1, HEAD)


def test_validate_manifest_versioned_preserves_historical_v1_and_rejects_wire_defects():
    value = make_manifest()
    value["release"]["release_url"] = (
        f"https://api.github.com/repos/{REPOSITORY}/releases/10"
    )
    value["artifacts"][0]["digest"] = None
    compact = json.dumps(value, separators=(",", ":")).encode("utf-8")

    validated = evidence.validate_manifest_versioned(
        compact, REPOSITORY, TAG, HEAD, published=True
    )
    assert validated.schema_version == 1
    assert validated.raw_sha256 is not None
    assert validated.raw_sha256 != validated.canonical_sha256
    assert validated.artifact_digests_complete is False
    assert validated.missing_artifact_digests == (value["artifacts"][0]["name"],)

    with pytest.raises(ValueError, match="requires artifact digests"):
        evidence.validate_manifest_versioned(
            compact,
            REPOSITORY,
            TAG,
            HEAD,
            published=True,
            require_artifact_digests=True,
        )

    # Unsupported future schema version is explicitly rejected without silent coercion.
    v2_candidate = copy.deepcopy(value)
    v2_candidate["schema_version"] = 2
    with pytest.raises(ValueError, match="Unsupported Manifest schema_version: 2"):
        evidence.validate_manifest_versioned(v2_candidate, REPOSITORY, TAG, HEAD)

    # Duplicate keys, non-finite floats, and oversized bytes fail closed.
    with pytest.raises(ValueError, match="document_duplicate_key"):
        evidence.validate_manifest_versioned(
            b'{"schema_version": 1, "schema_version": 1}', REPOSITORY, TAG, HEAD
        )
    with pytest.raises(ValueError, match="document_nonfinite_number"):
        evidence.validate_manifest_versioned(
            b'{"schema_version": NaN}', REPOSITORY, TAG, HEAD
        )
    with pytest.raises(ValueError, match="document_size_exceeded"):
        evidence.validate_manifest_versioned(
            compact, REPOSITORY, TAG, HEAD, max_bytes=32
        )


def test_read_original_release_evidence_keeps_historical_attempt_after_retry():
    api = ManifestGitHub()
    api.run.update(status="completed", conclusion="success")
    value = make_manifest(api, mode="validation")

    class RetriedAPI(ManifestGitHub):
        def __call__(self, path, method="GET", data=None):
            if path == "actions/runs/123":
                return {
                    **self.run,
                    "run_attempt": 2,
                    "status": "completed",
                    "conclusion": "success",
                }
            return super().__call__(path, method, data)

    retried = RetriedAPI()
    retried.run.update(status="completed", conclusion="success")

    # Validation mode rejects stale attempt mismatch against latest run.
    with pytest.raises(ValueError, match="Run attempt changed"):
        release_evidence.read_original_release_evidence(
            retried, value, REPOSITORY, TAG, HEAD, mode="validation"
        )

    # Historical-attempt mode verifies exact original attempt 1 without re-selecting attempt 2.
    observed = release_evidence.read_original_release_evidence(
        retried, value, REPOSITORY, TAG, HEAD, mode="historical_attempt"
    )
    assert observed.run_id == 123
    assert observed.run_attempt == 1
    assert observed.verification_mode == "historical_attempt"
    assert len(observed.artifacts) == len(evidence.ARTIFACT_NAMES)


def test_historical_attempt_fetches_attempt_once_and_rejects_drifting_responses():
    base_api = ManifestGitHub()
    base_api.run.update(status="completed", conclusion="success")
    value = make_manifest(base_api, mode="validation")

    class CountingDriftingAPI(ManifestGitHub):
        def __init__(self, responses):
            super().__init__()
            self.run.update(status="completed", conclusion="success")
            self._responses = list(responses)
            self.attempt_calls = 0

        def __call__(self, path, method="GET", data=None):
            if path == "actions/runs/123/attempts/1":
                self.attempt_calls += 1
                idx = min(self.attempt_calls - 1, len(self._responses) - 1)
                return self._responses[idx]
            return super().__call__(path, method, data)

    # 1. Valid single-fetch historical_attempt calls attempts/1 exactly once.
    good_attempt = {
        **base_api("actions/runs/123/attempts/1"),
        "status": "completed",
        "conclusion": "success",
    }
    good_api = CountingDriftingAPI([good_attempt])
    observed = release_evidence.read_original_release_evidence(
        good_api, value, REPOSITORY, TAG, HEAD, mode="historical_attempt"
    )
    assert observed.run_attempt == 1
    assert good_api.attempt_calls == 1

    # 2. Drift: call 1 returns Attempt 2 success, call 2 returns Attempt 1 failure -> single fetch & rejected.
    attempt2_success = {**good_attempt, "run_attempt": 2}
    attempt1_failure = {**good_attempt, "run_attempt": 1, "conclusion": "failure"}
    drift_api = CountingDriftingAPI([attempt2_success, attempt1_failure])
    with pytest.raises(ValueError, match="verified release identity"):
        release_evidence.read_original_release_evidence(
            drift_api, value, REPOSITORY, TAG, HEAD, mode="historical_attempt"
        )
    assert drift_api.attempt_calls == 1

    # 3. Reverse drift: call 1 returns Attempt 1 failure, call 2 returns Attempt 1 success -> single fetch & rejected.
    reverse_api = CountingDriftingAPI([attempt1_failure, good_attempt])
    with pytest.raises(ValueError, match="did not complete successfully"):
        release_evidence.read_original_release_evidence(
            reverse_api, value, REPOSITORY, TAG, HEAD, mode="historical_attempt"
        )
    assert reverse_api.attempt_calls == 1


def test_facts_single_read_and_stdlib_only_workflow_actions(tmp_path, monkeypatch):
    import hashlib
    import os
    import subprocess
    import sys

    for name in ("core", "ruff", "pytest", "security"):
        (tmp_path / name).mkdir()
    records = facts()["tools"]
    for scope in ("core", "ruff"):
        evidence.write(
            tmp_path / scope / "tool-versions.json",
            [item for item in records if item["scope"] == scope],
        )
    (tmp_path / "pytest/dagger-version.txt").write_text(
        "dagger v0.21.10 linux/amd64\n", encoding="utf-8"
    )
    (tmp_path / "pytest/remaining-checks.txt").write_text(
        "\n".join(evidence.DAGGER_POLICY_CHECKS.values()) + "\n", encoding="utf-8"
    )
    (tmp_path / "pytest/exit-code.txt").write_text("0\n", encoding="ascii")
    (tmp_path / "pytest/fixture-invocations.txt").write_text("1\n", encoding="ascii")
    (tmp_path / "pytest/summary.md").write_text("passed\n", encoding="utf-8")
    junit_xml = (
        '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0">'
        '<testcase classname="t" name="test_ok"/></testsuite></testsuites>'
    )
    (tmp_path / "pytest/junit.xml").write_text(junit_xml, encoding="utf-8")
    evidence.write(
        tmp_path / "pytest/report.json",
        {
            "report_available": True,
            "status": "passed",
            "counts": {
                "tests": 1,
                "passed": 1,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
            },
        },
    )
    (tmp_path / "core/core-junit.xml").write_text(junit_xml, encoding="utf-8")
    evidence.write(tmp_path / "core/core-coverage.json", {"files": {"sample.py": {}}})
    (tmp_path / "core/core-coverage.xml").write_text("<coverage/>", encoding="utf-8")
    lock_sha = hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest()
    from engineering_ci import dependency_security

    sec_raw = json.dumps(
        {
            "results": [
                {
                    "source": {"path": "/tmp/uv.lock", "type": "lockfile"},
                    "packages": [
                        {
                            "package": {
                                "ecosystem": "PyPI",
                                "name": "idna",
                                "version": "3.11",
                            },
                            "vulnerabilities": [],
                        }
                    ],
                }
            ]
        }
    ).encode("utf-8")
    sec_obs = dependency_security.parse_scanner_observation(
        sec_raw,
        {("idna", "3.11")},
        0,
        source_inputs={"/tmp/uv.lock": "pypi"},
    )
    sec_report = {
        "schema_version": 1,
        "status": "passed",
        "scan_target": "uv.lock",
        "scan_scope": "public_pypi_locked_dependencies",
        "scope_note": "Potential lockfile findings across environments.",
        "database_mode": "online",
        "lock_sha256": lock_sha,
        "input_digests": {"lock_sha256": lock_sha},
        "gate": dependency_security.derive_gate_decision("passed", "enforce"),
        "integrity": {
            "status": "passed",
            "check": "uv lock --check",
            "exit_code": 0,
        },
        "scanner": {
            "name": "osv-scanner",
            "version": "2.6.0",
            "status": "complete",
            "exit_code": 0,
            "raw_output_sha256": sec_obs.raw_sha256,
            "sanitized_projection_sha256": sec_obs.sanitized_projection_sha256,
            "package_identities_sha256": sec_obs.package_identities_sha256,
            "sanitized_projection_rule_version": sec_obs.projection_rule_version,
            "groups": [dict(g) for g in sec_obs.groups],
        },
        "dependencies_scanned": sec_obs.dependencies_scanned,
        "vulnerability_records": sec_obs.vulnerability_records,
        "vulnerabilities": list(sec_obs.vulnerabilities),
        "omitted_findings": sec_obs.omitted_findings,
        "unsupported_dependencies": [],
        "exceptions": [],
        "diagnostics": [],
        "timings": {"total_seconds": 0.1},
    }
    dependency_security.write_scan_bundle(
        tmp_path / "security",
        sec_report,
        observation=sec_obs,
        invocation_id="rel-facts-1",
    )

    security_reads = []
    original_observe = dependency_security.observe_bytes

    def counted_observe(locator, contract, **kwargs):
        if (
            Path(locator).name == "report.json"
            and Path(locator).parent.name == "security"
        ):
            security_reads.append(Path(locator))
        return original_observe(locator, contract, **kwargs)

    monkeypatch.setattr(dependency_security, "observe_bytes", counted_observe)
    extracted = release_evidence.facts(tmp_path, lock_sha256=lock_sha)
    assert extracted["tools"] == records
    assert len(security_reads) == 1

    # Verify the actual release.yml stdlib-only invocation (`python -S`) succeeds without site-packages.
    out_file = tmp_path / "out" / "facts.json"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-m",
            "engineering_ci.workflow_actions",
            "manifest",
            "facts",
            "--directory",
            str(tmp_path),
            "--output",
            str(out_file),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(out_file.read_text(encoding="utf-8"))["tools"] == records

    # Explicit legacy single-report compatibility remains available when explicitly selected.
    legacy_dir = tmp_path / "legacy-facts"
    for name in ("core", "ruff", "pytest", "security"):
        (legacy_dir / name).mkdir(parents=True)
    for rel in (
        "core/tool-versions.json",
        "ruff/tool-versions.json",
        "pytest/dagger-version.txt",
        "pytest/remaining-checks.txt",
        "pytest/exit-code.txt",
        "pytest/fixture-invocations.txt",
        "pytest/summary.md",
        "pytest/junit.xml",
        "pytest/report.json",
        "core/core-junit.xml",
        "core/core-coverage.json",
        "core/core-coverage.xml",
    ):
        (legacy_dir / rel).write_bytes((tmp_path / rel).read_bytes())
    evidence.write(
        legacy_dir / "security/report.json",
        {
            "status": "passed",
            "gate": {"mode": "enforce", "passed": True},
            "integrity": {"status": "passed"},
            "scanner": {"status": "complete", "version": "2.6.0"},
            "lock_sha256": lock_sha,
        },
    )
    with pytest.raises(ValueError, match="bundle_member_missing"):
        release_evidence.facts(legacy_dir, lock_sha256=lock_sha)
    assert (
        release_evidence.facts(
            legacy_dir,
            lock_sha256=lock_sha,
            security_evidence_format="legacy_report_only",
        )["tools"]
        == records
    )


def test_scc3_cut_and_read_only_dependency_boundaries():
    import ast

    def imported_names(rel_path: str) -> set[str]:
        tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                names.add(base)
                for alias in node.names:
                    names.add(f"{base}.{alias.name}" if base else alias.name)
        return names

    manifest_imports = imported_names("src/engineering_ci/release/manifest.py")
    assert not any(
        "publishing" in name or "evidence" in name for name in manifest_imports
    )

    verification_imports = imported_names("src/engineering_ci/release/verification.py")
    assert not any("publishing" in name for name in verification_imports)

    policy_imports = imported_names("src/engineering_ci/security_policy.py")
    assert not any(
        "publishing" in name or "verification" in name for name in policy_imports
    )

    r4_imports = imported_names("src/engineering_ci/required_assessment_release.py")
    assert not any(
        "publishing" in name or "verification" in name for name in r4_imports
    )
