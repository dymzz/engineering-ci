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


def _capture_with_repo_url(
    *, run_id: int, attempt: int, jobs: list[dict], repo_url: str
) -> dict:
    cap = _normalized_span_capture(
        run_id=run_id, attempt=attempt, run_conclusion="success", jobs=jobs
    )
    for rs in cap.get("resourceSpans", []):
        for attr in rs.get("resource", {}).get("attributes", []):
            if attr.get("key") == "vcs.repository.url.full":
                attr["value"] = {"stringValue": repo_url}
    return cap


@pytest.mark.parametrize("name_location", ["repository", "repository_full_name"])
@pytest.mark.parametrize(
    ("capture_url", "expected_ok"),
    [
        ("https://github.example.net:8443/DYMZZ/engineering-ci", True),
        ("https://github.example.net:8443/other/repo", False),
        ("https://github.example.net:8443/dymzz/engineering-ci/actions", False),
    ],
)
def test_offline_capture_compares_repository_full_name(
    name_location, capture_url, expected_ok
):
    job = _job(8701)
    run = _attempt(repository={"full_name": "dymzz/engineering-ci"})
    if name_location == "repository_full_name":
        run["repository_full_name"] = run.pop("repository")["full_name"]
    witness = {"attempt": run, "job_pages": [{"total_count": 1, "jobs": [job]}]}
    capture = _capture_with_repo_url(
        run_id=7004, attempt=2, jobs=[job], repo_url=capture_url
    )

    result = cicd_telemetry.reconcile_attempt_witness_capture(witness, capture)

    assert result["ok"] is expected_ok
    if not expected_ok:
        assert "root_repository_url_mismatch" in result["errors"]
        assert result["mismatched_tasks"] == [
            {"job_id": "8701", "reasons": ["repository_url_mismatch"]}
        ]


@pytest.mark.parametrize("job_head_sha", [HEAD, OTHER_HEAD, None])
def test_online_attempt_and_offline_witness_agree_on_job_head_sha(job_head_sha):
    job = _job(8701, head_sha=job_head_sha)
    if job_head_sha is None:
        del job["head_sha"]
    run = _attempt()
    page = {"total_count": 1, "jobs": [job]}
    witness = {"attempt": run, "job_pages": [page]}
    capture = _normalized_span_capture(
        run_id=7004, attempt=2, run_conclusion="success", jobs=[job]
    )

    def api_get(path):
        return page if "/jobs?" in path else run

    if job_head_sha == OTHER_HEAD:
        with pytest.raises(
            cicd_telemetry.TelemetryError, match="job_head_sha_mismatch"
        ):
            cicd_telemetry.reconcile_attempt_witness_capture(witness, capture)
        with pytest.raises(
            cicd_telemetry.TelemetryError, match="job_head_sha_mismatch"
        ):
            cicd_telemetry.fetch_github_run_job(
                "dymzz/engineering-ci", 7004, attempt=2, api_get=api_get
            )
        return

    _, snapshot = cicd_telemetry.fetch_github_run_job(
        "dymzz/engineering-ci", 7004, attempt=2, api_get=api_get
    )
    captured_witness = snapshot["raw_api_witness"]
    assert captured_witness == witness
    assert cicd_telemetry.reconcile_attempt_witness_capture(captured_witness, capture)[
        "ok"
    ]


def test_offline_repository_url_rejects_dual_param_ghe_cross_host_and_malformed_urls():
    """Review 6466378038 P2 #1: fail-closed repository URL/host agreement."""
    j1 = _job(8701, run_id=7004, attempt=2)
    github_witness = {
        "attempt": _attempt(run_id=7004, run_attempt=2),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }

    # 1. Dual-parameter conflict (repository vs repository_url) is rejected.
    other_cap = _capture_with_repo_url(
        run_id=7004, attempt=2, jobs=[j1], repo_url="https://github.com/other/repo"
    )
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            github_witness,
            other_cap,
            repository="dymzz/engineering-ci",
            repository_url="https://github.com/other/repo",
        )
    with pytest.raises(
        github_attempts.AttemptProviderError, match="run_repository_mismatch"
    ):
        github_attempts.validate_offline_attempt_snapshot(
            github_witness,
            repository="dymzz/engineering-ci",
            repository_url="https://github.com/other/repo",
        )

    # 2. Valid GitHub Enterprise (custom host + port) passes end-to-end.
    ghe_url = "https://ghe.example.com:8443/dymzz/engineering-ci"
    ghe_cap = _capture_with_repo_url(
        run_id=7004, attempt=2, jobs=[j1], repo_url=ghe_url
    )
    ghe_witness = {
        "attempt": _attempt(
            run_id=7004,
            run_attempt=2,
            repository={
                "full_name": "dymzz/engineering-ci",
                "html_url": ghe_url,
            },
        ),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }
    ghe_ok = cicd_telemetry.reconcile_attempt_witness_capture(
        ghe_witness,
        ghe_cap,
        repository="dymzz/engineering-ci",
        repository_url=ghe_url,
    )
    assert ghe_ok["ok"] is True
    assert ghe_ok["witness_snapshot"]["repository"] == "dymzz/engineering-ci"
    assert ghe_ok["trusted"] is False
    assert ghe_ok["required_satisfied"] is False

    # Valid GHE html_url-only witness also resolves repository without full_name.
    ghe_html_only = copy.deepcopy(ghe_witness)
    ghe_html_only["attempt"]["repository"] = {"html_url": ghe_url}
    ghe_html_ok = cicd_telemetry.reconcile_attempt_witness_capture(
        ghe_html_only, ghe_cap, repository="dymzz/engineering-ci"
    )
    assert ghe_html_ok["ok"] is True
    assert ghe_html_ok["witness_snapshot"]["repository"] == "dymzz/engineering-ci"

    # 3. GHE internal and external repo conflicts are rejected.
    ghe_internal_conflict = copy.deepcopy(ghe_witness)
    ghe_internal_conflict["attempt"]["repository"] = {
        "full_name": "dymzz/engineering-ci",
        "html_url": "https://ghe.example.com/other/repo",
    }
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(ghe_internal_conflict, ghe_cap)

    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            ghe_witness,
            ghe_cap,
            repository_url="https://ghe.example.com:8443/other/repo",
        )
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            ghe_html_only, ghe_cap, repository="other/repo"
        )

    # 4. Cross-host origin conflict (github.com vs GHE or different port/scheme) is rejected.
    with pytest.raises(cicd_telemetry.TelemetryError, match="repository_host_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            github_witness,
            ghe_cap,
            repository_url="https://ghe.example.com/dymzz/engineering-ci",
        )
    with pytest.raises(
        github_attempts.AttemptProviderError, match="repository_host_mismatch"
    ):
        github_attempts.validate_offline_attempt_snapshot(
            ghe_witness,
            repository_url="https://ghe.example.com:9443/dymzz/engineering-ci",
        )

    # 5. Top-level repository_full_name vs nested full_name conflict is rejected.
    both_names_conflict = copy.deepcopy(github_witness)
    both_names_conflict["attempt"]["repository_full_name"] = "other/repo"
    with pytest.raises(
        github_attempts.AttemptProviderError, match="run_repository_mismatch"
    ):
        github_attempts.validate_offline_attempt_snapshot(both_names_conflict)


@pytest.mark.parametrize(
    "bad_url",
    [
        "not-a-url",
        "",
        "ftp://github.com/dymzz/engineering-ci",
        "https://github.com/other/repo?foo=1",
        "https://github.com/other/repo?",
        "https://github.com/other/repo#section",
        "https://github.com/other/repo#",
        "https://user:pass@github.com/dymzz/engineering-ci",
        "https://token@ghe.example.com/dymzz/engineering-ci",
        "https://github.com:99999/dymzz/engineering-ci",
        "https://github.com:0/dymzz/engineering-ci",
        "https://github.com:/dymzz/engineering-ci",
        "https://github.com/dymzz/engineering-ci/extra",
        "https://github.com//dymzz/engineering-ci",
        "https://github.com/./engineering-ci",
        "https://github.com/dymzz/..",
        "https://github.com/dymzz/engineering-ci ",
        "https://github.com/dymzz\\engineering-ci",
    ],
)
def test_offline_repository_url_rejects_malformed_query_credentials_and_dot_segments(
    bad_url,
):
    j1 = _job(8702, run_id=7004, attempt=2)
    cap = _normalized_span_capture(
        run_id=7004, attempt=2, run_conclusion="success", jobs=[j1]
    )
    witness = {
        "attempt": _attempt(run_id=7004, run_attempt=2),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }

    # Caller-supplied bad repository_url fails closed.
    with pytest.raises(cicd_telemetry.TelemetryError, match="repository_url_invalid"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            witness, cap, repository_url=bad_url
        )

    # Witness-embedded bad html_url fails closed.
    bad_html_witness = copy.deepcopy(witness)
    bad_html_witness["attempt"]["repository"]["html_url"] = bad_url
    with pytest.raises(
        github_attempts.AttemptProviderError, match="repository_url_invalid"
    ):
        github_attempts.validate_offline_attempt_snapshot(bad_html_witness)


def test_offline_missing_attempt_repository_is_never_backfilled_from_caller():
    """Review 6466378038 P2 #2: missing offline repository cannot be filled by caller."""
    j1 = _job(8801, run_id=7012, attempt=1, name="lint")
    cap = _normalized_span_capture(
        run_id=7012, attempt=1, run_conclusion="success", jobs=[j1]
    )
    valid_witness = {
        "attempt": _attempt(run_id=7012, run_attempt=1),
        "job_pages": [{"total_count": 1, "jobs": [j1]}],
    }

    # Control 1: witness with repository + matching expectation succeeds.
    ok_res = cicd_telemetry.reconcile_attempt_witness_capture(
        valid_witness,
        cap,
        repository="dymzz/engineering-ci",
        repository_url="https://github.com/dymzz/engineering-ci",
    )
    assert ok_res["ok"] is True
    assert ok_res["witness_snapshot"]["repository"] == "dymzz/engineering-ci"

    # Control 2: witness omitting repository with NO caller expectation keeps repository=None.
    no_repo_witness = copy.deepcopy(valid_witness)
    no_repo_witness["attempt"].pop("repository")
    no_repo_snap = github_attempts.validate_offline_attempt_snapshot(no_repo_witness)
    assert no_repo_snap.repository is None
    no_repo_res = cicd_telemetry.reconcile_attempt_witness_capture(no_repo_witness, cap)
    assert no_repo_res["ok"] is True
    assert no_repo_res["witness_snapshot"]["repository"] is None

    # Control 3: witness omitting repository WITH caller repository or repository_url is rejected.
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            no_repo_witness, cap, repository="dymzz/engineering-ci"
        )
    other_cap = _capture_with_repo_url(
        run_id=7012, attempt=1, jobs=[j1], repo_url="https://github.com/other/repo"
    )
    with pytest.raises(cicd_telemetry.TelemetryError, match="run_repository_mismatch"):
        cicd_telemetry.reconcile_attempt_witness_capture(
            no_repo_witness,
            other_cap,
            repository_url="https://github.com/other/repo",
        )
    with pytest.raises(
        github_attempts.AttemptProviderError, match="run_repository_mismatch"
    ):
        github_attempts.validate_offline_attempt_snapshot(
            no_repo_witness, repository="dymzz/engineering-ci"
        )

    # Control 4: online exact-endpoint attribution still allows payload_repository=None.
    online_membership = github_attempts.validate_attempt_membership(
        no_repo_witness["attempt"],
        run_id=7012,
        run_attempt=1,
        repository="dymzz/engineering-ci",
    )
    assert online_membership.repository == "dymzz/engineering-ci"
    assert online_membership.payload_repository is None


def test_partial_pin_validation_enforced_for_validate_attempt_jobs_pages_and_fetch():
    """Review 6466378038 P3: partial pins (head_sha/run_id/run_attempt alone) are enforced."""
    job_conflict = _job(
        8901, run_id=9999, attempt=1, head_sha=OTHER_HEAD, status="completed"
    )
    pages = [{"total_count": 1, "jobs": [job_conflict]}]

    def api_get(_path: str):
        return pages[0]

    # Single head_sha pin rejects conflicting job head_sha on both offline and online.
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_head_sha_mismatch"
    ):
        github_attempts.validate_attempt_jobs_pages(pages, head_sha=HEAD)
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_head_sha_mismatch"
    ):
        github_attempts.fetch_attempt_jobs(
            api_get,
            "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
            head_sha=HEAD,
        )

    # Single run_id pin rejects conflicting job run_id on both offline and online.
    with pytest.raises(github_attempts.AttemptProviderError, match="job_run_mismatch"):
        github_attempts.validate_attempt_jobs_pages(pages, run_id=7011)
    with pytest.raises(github_attempts.AttemptProviderError, match="job_run_mismatch"):
        github_attempts.fetch_attempt_jobs(
            api_get,
            "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
            run_id=7011,
        )

    # Single run_attempt pin rejects conflicting job run_attempt on both offline and online.
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_attempt_mismatch"
    ):
        github_attempts.validate_attempt_jobs_pages(pages, run_attempt=2)
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_attempt_mismatch"
    ):
        github_attempts.fetch_attempt_jobs(
            api_get,
            "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
            run_attempt=2,
        )

    # Matching single pins succeed cleanly.
    ok_pages = [{"total_count": 1, "jobs": [_job(8901, run_id=7011, attempt=2)]}]
    assert (
        github_attempts.validate_attempt_jobs_pages(
            ok_pages, head_sha=HEAD
        ).completeness
        == "complete"
    )
    assert (
        github_attempts.validate_attempt_jobs_pages(ok_pages, run_id=7011).completeness
        == "complete"
    )
    assert (
        github_attempts.validate_attempt_jobs_pages(
            ok_pages, run_attempt=2
        ).completeness
        == "complete"
    )


@pytest.mark.parametrize(
    ("job_run_id", "job_run_attempt"),
    [
        (0, 1),
        (-1, 1),
        ("0", 1),
        ("-1", 1),
        (1, 0),
        (1, -1),
        (1, "0"),
        (1, "-1"),
        (0, -1),
        (None, 1),
        (1, None),
    ],
)
def test_unpinned_require_run_fields_rejects_nonpositive_and_missing_values(
    job_run_id, job_run_attempt
):
    """Review 6472375635 P3: unpinned require_run_fields=True rejects <= 0 and None."""
    job = _job(8902, run_id=job_run_id, attempt=job_run_attempt, status="completed")
    pages = [{"total_count": 1, "jobs": [job]}]

    def api_get(_path: str):
        return pages[0]

    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_membership_invalid"
    ):
        github_attempts.validate_job_membership(job, require_run_fields=True)
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_membership_invalid"
    ):
        github_attempts.validate_attempt_jobs_pages(pages, require_run_fields=True)
    with pytest.raises(
        github_attempts.AttemptProviderError, match="job_membership_invalid"
    ):
        github_attempts.fetch_attempt_jobs(
            api_get,
            "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
            require_run_fields=True,
        )


def test_require_run_fields_preserves_pinned_mismatch_codes_and_accepts_positive():
    """Review 6472375635 P3: positive unpinned values pass; pinned <= 0 keeps mismatch codes."""
    for valid_run, valid_attempt, exp_run, exp_attempt in (
        (1, 1, 1, 1),
        ("7011", "2", 7011, 2),
    ):
        job = _job(8903, run_id=valid_run, attempt=valid_attempt, status="completed")
        pages = [{"total_count": 1, "jobs": [job]}]
        member = github_attempts.validate_job_membership(job, require_run_fields=True)
        assert (member.run_id, member.run_attempt) == (exp_run, exp_attempt)
        snap_off = github_attempts.validate_attempt_jobs_pages(
            pages, require_run_fields=True
        )
        snap_on = github_attempts.fetch_attempt_jobs(
            lambda _path, p=pages[0]: p,
            "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
            require_run_fields=True,
        )
        assert snap_off.completeness == snap_on.completeness == "complete"
        assert snap_off.membership_status == snap_on.membership_status == "complete"

    cases = [
        # (job_run_id, job_run_attempt, pin_run_id, pin_attempt, expected_code)
        (0, 1, 7011, None, "job_run_mismatch"),
        (-1, 1, 7011, None, "job_run_mismatch"),
        (7011, 0, 7011, None, "job_membership_invalid"),
        (7011, 0, None, 2, "job_attempt_mismatch"),
        (7011, -1, None, 2, "job_attempt_mismatch"),
        (0, 2, None, 2, "job_membership_invalid"),
        (0, 2, 7011, 2, "job_run_mismatch"),
        (7011, -1, 7011, 2, "job_attempt_mismatch"),
    ]
    for job_run_id, job_attempt, pin_run, pin_attempt, expected_code in cases:
        job = _job(8904, run_id=job_run_id, attempt=job_attempt, status="completed")
        pages = [{"total_count": 1, "jobs": [job]}]
        with pytest.raises(github_attempts.AttemptProviderError, match=expected_code):
            github_attempts.validate_job_membership(
                job,
                run_id=pin_run,
                run_attempt=pin_attempt,
                require_run_fields=True,
            )
        with pytest.raises(github_attempts.AttemptProviderError, match=expected_code):
            github_attempts.validate_attempt_jobs_pages(
                pages,
                run_id=pin_run,
                run_attempt=pin_attempt,
                require_run_fields=True,
            )
        with pytest.raises(github_attempts.AttemptProviderError, match=expected_code):
            github_attempts.fetch_attempt_jobs(
                lambda _path, p=pages[0]: p,
                "repos/dymzz/engineering-ci/actions/runs/7011/attempts/2/jobs",
                run_id=pin_run,
                run_attempt=pin_attempt,
                require_run_fields=True,
            )
