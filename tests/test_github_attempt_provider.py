"""GitHub Attempt Provider contracts: V9, F06 (#131 NEW-061), F07, X26, M8-T03."""

from __future__ import annotations

import json
import subprocess

import pytest
from test_release_verification import API, HEAD, REPOSITORY, identity

from engineering_ci import cicd_telemetry
from engineering_ci.providers.github import attempts as github_attempts
from engineering_ci.release import verification
from engineering_ci.tools import performance


def _job(
    job_id: object,
    *,
    run_id: object = 42,
    run_attempt: object = 1,
    status: str = "completed",
    conclusion: str = "success",
    head_sha: str = HEAD,
) -> dict[str, object]:
    record: dict[str, object] = {
        "name": f"job-{job_id}",
        "status": status,
        "conclusion": conclusion,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
        "started_at": "2026-10-10T00:00:01Z",
        "completed_at": "2026-10-10T00:00:05Z",
        "steps": [],
    }
    if job_id is not None:
        record["id"] = job_id
    return record


@pytest.mark.parametrize(
    ("job_payload", "expected_code"),
    [
        ({"id": 10, "run_id": 42, "run_attempt": 1}, None),
        ({"id": None, "run_id": 42, "run_attempt": 1}, None),
        ({"id": 10, "run_id": 999, "run_attempt": 1}, "job_run_mismatch"),
        ({"id": 10, "run_id": 42, "run_attempt": 2}, "job_attempt_mismatch"),
        ({"id": 10, "run_id": True, "run_attempt": 1}, "job_membership_invalid"),
        ({"id": 10, "run_id": 42, "run_attempt": False}, "job_membership_invalid"),
        ({"id": True, "run_id": 42, "run_attempt": 1}, "job_id_invalid"),
        (
            {"id": None, "run_id": 999, "run_attempt": 1},
            "job_run_mismatch",
        ),
    ],
)
def test_job_attempt_attribution_matrix(job_payload, expected_code):
    if expected_code is None:
        result = github_attempts.validate_job_membership(
            job_payload, run_id=42, run_attempt=1
        )
        assert result.has_job_id is (job_payload["id"] is not None)
    else:
        with pytest.raises(github_attempts.AttemptProviderError, match=expected_code):
            github_attempts.validate_job_membership(
                job_payload, run_id=42, run_attempt=1
            )


def test_f07_separates_pagination_completeness_from_missing_job_id_membership():
    """F07: Missing job IDs cannot be masked behind membership_status=='complete'."""

    def api_get(path):
        if path.endswith("page=1"):
            return {
                "total_count": 2,
                "jobs": [
                    _job(101, run_id=42, run_attempt=1),
                    _job(None, run_id=42, run_attempt=1),
                ],
            }
        raise AssertionError(path)

    jobs, snapshot = cicd_telemetry.fetch_attempt_jobs(
        api_get, "repos/owner/repo/actions/runs/42/attempts/1/jobs"
    )
    assert len(jobs) == 2
    assert snapshot["completeness"] == "complete"
    assert snapshot["membership_status"] == "partial_missing_ids"
    assert snapshot["missing_job_id_indexes"] == [1]


def test_pagination_rejects_drifting_total_count_and_cross_page_duplicate_ids():
    def drifting_api(path):
        if path.endswith("page=1"):
            return {"total_count": 3, "jobs": [_job(1), _job(2)]}
        return {"total_count": 4, "jobs": [_job(3)]}

    with pytest.raises(
        github_attempts.AttemptProviderError, match="jobs_snapshot_inconsistent"
    ):
        github_attempts.fetch_attempt_jobs(
            drifting_api,
            "repos/owner/repo/actions/runs/42/attempts/1/jobs",
            per_page=2,
            run_id=42,
            run_attempt=1,
        )

    def duplicate_api(path):
        if path.endswith("page=1"):
            return {"total_count": 3, "jobs": [_job(1), _job(2)]}
        return {"total_count": 3, "jobs": [_job(2)]}

    with pytest.raises(
        github_attempts.AttemptProviderError, match="jobs_snapshot_inconsistent"
    ):
        github_attempts.fetch_attempt_jobs(
            duplicate_api,
            "repos/owner/repo/actions/runs/42/attempts/1/jobs",
            per_page=2,
            run_id=42,
            run_attempt=1,
        )


def test_f06_performance_collect_pins_exact_attempt_on_rerun():
    """F06 / #131 NEW-061: performance.collect never queries default /runs/{id}/jobs."""
    routes = []

    def runner(args, **kwargs):
        route = args[-1]
        routes.append(route)
        if route == "repos/example/project/actions/runs/77":
            payload = {"id": 77, "run_attempt": 2}
        elif route == "repos/example/project/actions/runs/77/attempts/1":
            payload = {"id": 77, "run_attempt": 1, "head_sha": HEAD}
        elif (
            route
            == "repos/example/project/actions/runs/77/attempts/1/jobs?per_page=100&page=1"
        ):
            payload = {
                "total_count": 1,
                "jobs": [_job(11, run_id=77, run_attempt=1)],
            }
        elif route == "repos/example/project/actions/runs/77/attempts/2":
            payload = {"id": 77, "run_attempt": 2, "head_sha": HEAD}
        elif (
            route
            == "repos/example/project/actions/runs/77/attempts/2/jobs?per_page=100&page=1"
        ):
            payload = {
                "total_count": 1,
                "jobs": [_job(22, run_id=77, run_attempt=2)],
            }
        else:
            raise AssertionError(f"unexpected route: {route}")
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    run1, jobs1 = performance.collect("example/project", 77, attempt=1, runner=runner)
    assert run1["run_attempt"] == 1
    assert [job["id"] for job in jobs1] == [11]

    run2, jobs2 = performance.collect("example/project", 77, runner=runner)
    assert run2["run_attempt"] == 2
    assert [job["id"] for job in jobs2] == [22]
    assert all(not route.endswith("/runs/77/jobs?per_page=100") for route in routes)
    assert not any("/runs/77/jobs" in route for route in routes)


def test_x26_validation_state_passes_fixed_attempt_and_refuses_mid_check_retry():
    """X26: validation_state binds fixed attempt so retry cannot silently switch attempts."""

    class RacingAPI(API):
        def __init__(self):
            super().__init__()
            self.attempt1_run = dict(self.run)
            self.attempt2_run = {**self.run, "run_attempt": 2}
            self.run_reads = 0

        def __call__(self, path, method="GET", data=None):
            if path == "actions/runs/123":
                self.run_reads += 1
                return self.attempt1_run if self.run_reads == 1 else self.attempt2_run
            return super().__call__(path, method, data)

    api = RacingAPI()
    with pytest.raises(ValueError, match="Verification is stale: Run attempt changed"):
        verification.validation_state(api, REPOSITORY, identity(), 123)


def test_x26_historical_attempt_validation_reads_fixed_attempt_without_latest_reselect():
    class HistoryAPI(API):
        def __call__(self, path, method="GET", data=None):
            if hasattr(self, "attempt1_run"):
                if path == "actions/runs/123":
                    raise AssertionError(
                        "historical fixed-attempt read must not query latest"
                    )
                if path == "actions/runs/123/attempts/1":
                    return self.attempt1_run
            return super().__call__(path, method, data)

    api = HistoryAPI()
    api.attempt1_run = dict(api.run)
    api.run = {**api.run, "run_attempt": 2, "conclusion": "failure"}
    validated = verification.validation(
        api,
        REPOSITORY,
        identity(),
        123,
        attempt=1,
        allow_historical_attempt=True,
    )
    assert validated["workflow"]["run_attempt"] == 1


def test_attempt_membership_separates_endpoint_attribution_from_payload_fields():
    minimal_payload = {"run_attempt": 3, "head_sha": HEAD}
    membership = github_attempts.validate_attempt_membership(
        minimal_payload,
        run_id=77,
        run_attempt=3,
        repository="owner/repo",
        head_sha=HEAD,
    )
    assert membership.run_id == 77
    assert membership.repository == "owner/repo"
    assert membership.payload_run_id is None
    assert membership.payload_repository is None
    assert membership.payload_run_attempt == 3
    assert membership.payload_head_sha == HEAD
