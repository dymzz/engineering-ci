"""E03 (IP06.A2) offline Attempt snapshot validation and online parity tests."""

from __future__ import annotations

import copy

import pytest
from test_github_receiver import _normalized_span_capture, _sample_job

from engineering_ci import cicd_telemetry
from engineering_ci.providers.github import attempts as github_attempts

HEAD = "7ea85c24a62e65a9384a0abe9eb541ca54064cbc"
OTHER_HEAD = "1" * 40


def _attempt(
    *,
    run_id: object = 7004,
    run_attempt: object = 2,
    status: str = "completed",
    conclusion: str = "success",
    head_sha: object = HEAD,
    repository: dict | None = None,
) -> dict:
    repo = (
        repository
        if repository is not None
        else {
            "full_name": "dymzz/engineering-ci",
            "html_url": "https://github.com/dymzz/engineering-ci",
        }
    )
    return {
        "id": run_id,
        "run_attempt": run_attempt,
        "status": status,
        "conclusion": conclusion,
        "run_started_at": "2026-11-10T10:00:01Z",
        "head_sha": head_sha,
        "previous_attempt_url": (
            f"https://api.github.com/repos/dymzz/engineering-ci/actions/runs/{run_id}/attempts/{int(run_attempt) - 1}"
            if type(run_attempt) is int and run_attempt > 1
            else None
        ),
        "repository": repo,
    }


def _job(
    job_id: object,
    *,
    run_id: object = 7004,
    attempt: object = 2,
    name: str = "checks",
    status: object = "completed",
    conclusion: str = "success",
    head_sha: object = HEAD,
) -> dict:
    sample = _sample_job(
        job_id=9001,
        run_id=7004,
        attempt=2,
        name=name,
        conclusion=conclusion,
    )["workflow_job"]
    sample["run_id"] = run_id
    sample["run_attempt"] = attempt
    sample["status"] = status
    sample["head_sha"] = head_sha
    if job_id is None:
        sample.pop("id", None)
    else:
        sample["id"] = job_id
    return sample


def test_offline_reconcile_valid_zero_single_and_multipage_preserves_diagnostic_boundary():
    # 1. Valid zero-job attempt (single empty page with total_count=0).
    zero_attempt = _attempt(run_id=7010, run_attempt=1, conclusion="cancelled")
    zero_witness = {
        "attempt": zero_attempt,
        "job_pages": [{"total_count": 0, "jobs": []}],
    }
    zero_cap = _normalized_span_capture(
        run_id=7010, attempt=1, run_conclusion="cancelled", jobs=[]
    )
    zero_res = cicd_telemetry.reconcile_attempt_witness_capture(zero_witness, zero_cap)
    assert zero_res["ok"] is True
    assert zero_res["task_coverage"] == "zero_task_confirmed"
    assert zero_res["trusted"] is False
    assert zero_res["required_satisfied"] is False
    assert zero_res["witness_snapshot"]["completeness"] == "complete"
    assert zero_res["witness_snapshot"]["membership_status"] == "complete"
    assert zero_res["witness_snapshot"]["github_authenticated"] is False
    assert zero_res["witness_snapshot"]["offline_diagnostic"] is True
    assert zero_res["witness_snapshot"]["page_count"] == 1
    assert zero_res["witness_snapshot"]["total_count"] == 0

    # 2. Valid single-page attempt.
    j1 = _job(8101, run_id=7011, attempt=1, name="lint")
    single_witness = {
        "attempt": _attempt(run_id=7011, run_attempt=1),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }
    single_cap = _normalized_span_capture(
        run_id=7011, attempt=1, run_conclusion="success", jobs=[j1]
    )
    single_res = cicd_telemetry.reconcile_attempt_witness_capture(
        single_witness, single_cap
    )
    assert single_res["ok"] is True
    assert single_res["trusted"] is False
    assert single_res["required_satisfied"] is False
    assert single_res["witness_snapshot"]["page_count"] == 1
    assert single_res["witness_snapshot"]["total_count"] == 1

    # 3. Valid multi-page attempt.
    m1 = _job(8201, run_id=7012, attempt=2, name="lint")
    m2 = _job(8202, run_id=7012, attempt=2, name="tests")
    multi_witness = {
        "attempt": _attempt(run_id=7012, run_attempt=2),
        "job_pages": [
            {"total_count": 2, "jobs": [m1]},
            {"total_count": 2, "jobs": [m2]},
        ],
    }
    multi_cap = _normalized_span_capture(
        run_id=7012, attempt=2, run_conclusion="success", jobs=[m1, m2]
    )
    multi_res = cicd_telemetry.reconcile_attempt_witness_capture(
        multi_witness, multi_cap
    )
    assert multi_res["ok"] is True
    assert multi_res["trusted"] is False
    assert multi_res["required_satisfied"] is False
    assert multi_res["witness_snapshot"]["page_count"] == 2
    assert multi_res["witness_snapshot"]["total_count"] == 2
    assert len(multi_res["witness_snapshot"]["pages_sha256"]) == 2


@pytest.mark.parametrize(
    ("pages", "expected_code"),
    [
        # Missing pages (E03 primary regression: empty job_pages=[] was accepted).
        ([], "jobs_page_incomplete"),
        # Undercount / short page.
        ([{"total_count": 2, "jobs": [_job(8301)]}], "jobs_page_incomplete"),
        # Undercount with trailing empty page.
        (
            [{"total_count": 2, "jobs": [_job(8301)]}, {"total_count": 2, "jobs": []}],
            "jobs_page_incomplete",
        ),
        # Overcount: total_count=0 yet 1 job present (E03 primary regression).
        ([{"total_count": 0, "jobs": [_job(8301)]}], "jobs_snapshot_inconsistent"),
        # Overcount: total_count=1 yet 2 jobs present.
        (
            [{"total_count": 1, "jobs": [_job(8301), _job(8302)]}],
            "jobs_snapshot_inconsistent",
        ),
        # Overcount across pages.
        (
            [
                {"total_count": 1, "jobs": [_job(8301)]},
                {"total_count": 1, "jobs": [_job(8302)]},
            ],
            "jobs_snapshot_inconsistent",
        ),
        # Spurious extra empty page for zero-job attempt.
        (
            [{"total_count": 0, "jobs": []}, {"total_count": 0, "jobs": []}],
            "jobs_snapshot_inconsistent",
        ),
        # Spurious empty page after full count reached.
        (
            [{"total_count": 1, "jobs": [_job(8301)]}, {"total_count": 1, "jobs": []}],
            "jobs_snapshot_inconsistent",
        ),
        # Drifting total_count across pages.
        (
            [
                {"total_count": 2, "jobs": [_job(8301)]},
                {"total_count": 3, "jobs": [_job(8302)]},
            ],
            "jobs_snapshot_inconsistent",
        ),
        # Invalid total_count types/values.
        ([{"jobs": [_job(8301)]}], "jobs_total_count_invalid"),
        ([{"total_count": True, "jobs": [_job(8301)]}], "jobs_total_count_invalid"),
        ([{"total_count": -1, "jobs": []}], "jobs_total_count_invalid"),
        ([{"total_count": 1.0, "jobs": [_job(8301)]}], "jobs_total_count_invalid"),
        ([{"total_count": "1", "jobs": [_job(8301)]}], "jobs_total_count_invalid"),
        # Invalid page shape.
        (["not-a-page"], "jobs_payload_invalid"),
        ([{"total_count": 1, "jobs": "not-a-list"}], "jobs_payload_invalid"),
    ],
)
def test_offline_reconcile_rejects_pagination_completeness_and_overcount_defects(
    pages, expected_code
):
    cap = _normalized_span_capture(
        run_id=7004, attempt=2, run_conclusion="success", jobs=[]
    )
    witness = {"attempt": _attempt(run_id=7004, run_attempt=2), "job_pages": pages}
    with pytest.raises(cicd_telemetry.TelemetryError, match=expected_code):
        cicd_telemetry.reconcile_attempt_witness_capture(witness, cap)


@pytest.mark.parametrize(
    ("jobs", "expected_code"),
    [
        # Duplicate integer Job IDs.
        ([_job(8401), _job(8401)], "jobs_snapshot_inconsistent"),
        # Duplicate canonical Job IDs across int and str ("8401" == 8401).
        ([_job(8401), _job("8401")], "jobs_snapshot_inconsistent"),
        # Duplicate with whitespace padding.
        ([_job(8401), _job(" 8401 ")], "jobs_snapshot_inconsistent"),
        # Invalid Job ID types and non-canonical representations.
        ([_job(True)], "job_id_invalid"),
        ([_job(False)], "job_id_invalid"),
        ([_job(1.5)], "job_id_invalid"),
        ([_job("")], "job_id_invalid"),
        ([_job("   ")], "job_id_invalid"),
        ([_job(0)], "job_id_invalid"),
        ([_job("0")], "job_id_invalid"),
        ([_job(-1)], "job_id_invalid"),
        ([_job("-1")], "job_id_invalid"),
        ([_job("08501")], "job_id_invalid"),
        ([_job(8501), _job("08501")], "job_id_invalid"),
        ([_job("example")], "job_id_invalid"),
        ([_job("+8501")], "job_id_invalid"),
        ([_job("\u0661\u0662\u0663")], "job_id_invalid"),
        # Invalid / missing GitHub Job status (online parity).
        ([_job(8401, status="bogus")], "jobs_payload_invalid"),
        ([_job(8401, status="")], "jobs_payload_invalid"),
        ([_job(8401, status=None)], "jobs_payload_invalid"),
        # Job identity conflicts (Run ID, Attempt, Head SHA).
        ([_job(8401, run_id=9999)], "job_run_mismatch"),
        ([_job(8401, attempt=1)], "job_attempt_mismatch"),
        ([_job(8401, head_sha=OTHER_HEAD)], "job_head_sha_mismatch"),
        ([_job(8401, run_id=True)], "job_membership_invalid"),
        ([_job(8401, attempt=False)], "job_membership_invalid"),
    ],
)
def test_offline_reconcile_rejects_duplicate_status_and_job_identity_conflicts(
    jobs, expected_code
):
    cap = _normalized_span_capture(
        run_id=7004, attempt=2, run_conclusion="success", jobs=[]
    )
    witness = {
        "attempt": _attempt(run_id=7004, run_attempt=2),
        "job_pages": [{"total_count": len(jobs), "jobs": jobs}],
    }
    with pytest.raises(cicd_telemetry.TelemetryError, match=expected_code):
        cicd_telemetry.reconcile_attempt_witness_capture(witness, cap)


def test_offline_attempt_identity_conflicts_and_repository_validation():
    j1 = _job(8501, run_id=7004, attempt=2)
    cap = _normalized_span_capture(
        run_id=7004, attempt=2, run_conclusion="success", jobs=[j1]
    )
    base_witness = {
        "attempt": _attempt(run_id=7004, run_attempt=2),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }

    # Explicit repository mismatch.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            base_witness, cap, repository="other/repo"
        )

    # repository_url mismatch vs attempt repository.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            base_witness, cap, repository_url="https://github.com/other/repo"
        )

    # Attempt internal repository full_name vs html_url conflict.
    repo_conflict = copy.deepcopy(base_witness)
    repo_conflict["attempt"]["repository"] = {
        "full_name": "dymzz/engineering-ci",
        "html_url": "https://github.com/other/repo",
    }
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(repo_conflict, cap)

    # Explicit run_id / run_attempt / head_sha mismatch.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_id_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(base_witness, cap, run_id=9999)
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_attempt_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            base_witness, cap, run_attempt=1
        )
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_head_sha_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            base_witness, cap, head_sha=OTHER_HEAD
        )

    # Bool / non-int run_id / run_attempt rejected.
    bad_run = copy.deepcopy(base_witness)
    bad_run["attempt"]["id"] = True
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_id_invalid"):
        cicd_telemetry.reconcile_attempt_witness_capture(bad_run, cap)

    bad_att = copy.deepcopy(base_witness)
    bad_att["attempt"]["run_attempt"] = False
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_attempt_invalid"):
        cicd_telemetry.reconcile_attempt_witness_capture(bad_att, cap)


def test_offline_and_online_attempt_providers_share_identical_error_codes_and_membership():
    """Online fetch_attempt_snapshot and offline validate_offline_attempt_snapshot agree."""
    j_ok = _job(8601, run_id=7004, attempt=2, status="completed")
    j_missing_id = _job(None, run_id=7004, attempt=2, status="queued")
    attempt_payload = _attempt(run_id=7004, run_attempt=2)

    # 1. Missing Job ID tracked identically as partial_missing_ids on both paths.
    pages_missing = [{"total_count": 2, "jobs": [j_ok, j_missing_id]}]

    def online_missing(path: str):
        if path.endswith("/jobs?per_page=100&page=1"):
            return pages_missing[0]
        return attempt_payload

    online_snap = github_attempts.fetch_attempt_snapshot(
        "dymzz/engineering-ci", 7004, attempt=2, api_get=online_missing, head_sha=HEAD
    )
    offline_snap = github_attempts.validate_offline_attempt_snapshot(
        {"attempt": attempt_payload, "job_pages": pages_missing},
        repository="dymzz/engineering-ci",
        run_id=7004,
        run_attempt=2,
        head_sha=HEAD,
    )
    assert online_snap.completeness == offline_snap.completeness == "complete"
    assert (
        online_snap.membership_status
        == offline_snap.membership_status
        == "partial_missing_ids"
    )
    assert (
        online_snap.missing_job_id_indexes
        == offline_snap.missing_job_id_indexes
        == (1,)
    )
    assert (
        online_snap.jobs_snapshot.pages_sha256
        == offline_snap.jobs_snapshot.pages_sha256
    )

    # 2. Overcount (total_count=0 with 1 job) raises identical code online and offline.
    overcount_page = {"total_count": 0, "jobs": [j_ok]}

    def online_overcount(path: str):
        if path.endswith("/jobs?per_page=100&page=1"):
            return overcount_page
        return attempt_payload

    with pytest.raises(github_attempts.AttemptProviderError) as online_err:
        github_attempts.fetch_attempt_snapshot(
            "dymzz/engineering-ci",
            7004,
            attempt=2,
            api_get=online_overcount,
            head_sha=HEAD,
        )
    with pytest.raises(github_attempts.AttemptProviderError) as offline_err:
        github_attempts.validate_offline_attempt_snapshot(
            {"attempt": attempt_payload, "job_pages": [overcount_page]},
            repository="dymzz/engineering-ci",
            run_id=7004,
            run_attempt=2,
            head_sha=HEAD,
        )
    assert (
        online_err.value.code == offline_err.value.code == "jobs_snapshot_inconsistent"
    )

    # 3. Duplicate canonical int/str Job ID raises identical code online and offline.
    dup_page = {"total_count": 2, "jobs": [_job(8601), _job("8601")]}

    def online_dup(path: str):
        if path.endswith("/jobs?per_page=100&page=1"):
            return dup_page
        return attempt_payload

    with pytest.raises(github_attempts.AttemptProviderError) as online_dup_err:
        github_attempts.fetch_attempt_snapshot(
            "dymzz/engineering-ci",
            7004,
            attempt=2,
            api_get=online_dup,
            head_sha=HEAD,
        )
    with pytest.raises(github_attempts.AttemptProviderError) as offline_dup_err:
        github_attempts.validate_offline_attempt_snapshot(
            {"attempt": attempt_payload, "job_pages": [dup_page]},
            repository="dymzz/engineering-ci",
            run_id=7004,
            run_attempt=2,
            head_sha=HEAD,
        )
    assert (
        online_dup_err.value.code
        == offline_dup_err.value.code
        == "jobs_snapshot_inconsistent"
    )


def test_offline_witness_missing_attempt_id_is_rejected_even_when_expected_run_id_supplied():
    """Review 6462201051 P2 #1: offline witness must carry its own attempt.id."""
    j1 = _job(8101, run_id=7011, attempt=1, name="lint")
    cap = _normalized_span_capture(
        run_id=7011, attempt=1, run_conclusion="success", jobs=[j1]
    )
    valid_witness = {
        "attempt": _attempt(run_id=7011, run_attempt=1),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }

    # Control 1: valid independent offline witness passes both with and without expected run_id.
    res_no_pin = cicd_telemetry.reconcile_attempt_witness_capture(valid_witness, cap)
    assert res_no_pin["ok"] is True
    assert res_no_pin["witness_snapshot"]["run_id"] == 7011
    res_with_pin = cicd_telemetry.reconcile_attempt_witness_capture(
        valid_witness, cap, run_id=7011
    )
    assert res_with_pin["ok"] is True
    assert res_with_pin["witness_snapshot"]["run_id"] == 7011

    missing_id_witness = copy.deepcopy(valid_witness)
    missing_id_witness["attempt"].pop("id")

    # Control 2: missing attempt.id without expected run_id fails closed.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_id_invalid"):
        cicd_telemetry.reconcile_attempt_witness_capture(missing_id_witness, cap)
    with pytest.raises(github_attempts.AttemptProviderError, match="run_id_invalid"):
        github_attempts.validate_offline_attempt_snapshot(missing_id_witness)

    # Control 3: missing attempt.id WITH matching expected run_id still fails closed offline.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_id_invalid"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            missing_id_witness, cap, run_id=7011
        )
    with pytest.raises(github_attempts.AttemptProviderError, match="run_id_invalid"):
        github_attempts.validate_offline_attempt_snapshot(
            missing_id_witness, run_id=7011
        )

    # Online endpoint attribution semantics remain intact when require_payload_run_id=False.
    online_membership = github_attempts.validate_attempt_membership(
        missing_id_witness["attempt"],
        run_id=7011,
        run_attempt=1,
        repository="dymzz/engineering-ci",
    )
    assert online_membership.run_id == 7011
    assert online_membership.payload_run_id is None


@pytest.mark.parametrize(
    ("jobs", "expected_code"),
    [
        # Valid int and decimal str forms succeed individually.
        ([_job(8501)], None),
        ([_job("8501")], None),
        # Canonical duplicate across int and str is rejected on both online and offline.
        ([_job(8501), _job("8501")], "jobs_snapshot_inconsistent"),
        # Leading zero, non-decimal, zero, negative, bool, float, signed, non-ASCII rejected.
        ([_job(8501), _job("08501")], "job_id_invalid"),
        ([_job("08501")], "job_id_invalid"),
        ([_job("example")], "job_id_invalid"),
        ([_job(-1)], "job_id_invalid"),
        ([_job("-1")], "job_id_invalid"),
        ([_job(0)], "job_id_invalid"),
        ([_job("0")], "job_id_invalid"),
        ([_job("+8501")], "job_id_invalid"),
        ([_job("\u0661\u0662\u0663")], "job_id_invalid"),
        ([_job(True)], "job_id_invalid"),
        ([_job(1.0)], "job_id_invalid"),
    ],
)
def test_online_and_offline_enforce_shared_positive_decimal_job_id_contract(
    jobs, expected_code
):
    """Review 6462201051 P2 #2: online and offline share one positive-decimal Job ID rule."""
    attempt_payload = _attempt(run_id=7004, run_attempt=2)
    page = {"total_count": len(jobs), "jobs": jobs}

    def api_get(path: str):
        if path.endswith("/jobs?per_page=100&page=1"):
            return page
        return attempt_payload

    if expected_code is None:
        online_jobs = github_attempts.fetch_attempt_jobs(
            api_get,
            "repos/dymzz/engineering-ci/actions/runs/7004/attempts/2/jobs",
            run_id=7004,
            run_attempt=2,
            head_sha=HEAD,
        )
        offline_snap = github_attempts.validate_offline_attempt_snapshot(
            {"attempt": attempt_payload, "job_pages": [page]},
            repository="dymzz/engineering-ci",
            run_id=7004,
            run_attempt=2,
            head_sha=HEAD,
        )
        assert online_jobs.completeness == offline_snap.completeness == "complete"
        assert (
            online_jobs.membership_status
            == offline_snap.membership_status
            == "complete"
        )
        # Shared helper parity with cicd_telemetry._canonical_job_id.
        expected_canonical = str(jobs[0]["id"]).strip()
        assert (
            github_attempts.canonical_job_id(jobs[0]["id"])
            == cicd_telemetry._canonical_job_id(jobs[0]["id"])
            == expected_canonical
        )
    else:
        with pytest.raises(github_attempts.AttemptProviderError) as online_jobs_err:
            github_attempts.fetch_attempt_jobs(
                api_get,
                "repos/dymzz/engineering-ci/actions/runs/7004/attempts/2/jobs",
                run_id=7004,
                run_attempt=2,
                head_sha=HEAD,
            )
        with pytest.raises(github_attempts.AttemptProviderError) as online_unpinned_err:
            github_attempts.fetch_attempt_jobs(
                api_get,
                "repos/dymzz/engineering-ci/actions/runs/7004/attempts/2/jobs",
            )
        with pytest.raises(github_attempts.AttemptProviderError) as offline_err:
            github_attempts.validate_offline_attempt_snapshot(
                {"attempt": attempt_payload, "job_pages": [page]},
                repository="dymzz/engineering-ci",
                run_id=7004,
                run_attempt=2,
                head_sha=HEAD,
            )
        assert (
            online_jobs_err.value.code
            == online_unpinned_err.value.code
            == offline_err.value.code
            == expected_code
        )
        if expected_code == "job_id_invalid":
            bad_id = jobs[-1]["id"]
            assert github_attempts.canonical_job_id(bad_id) is None
            assert cicd_telemetry._canonical_job_id(bad_id) is None
