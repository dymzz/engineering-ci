"""Release CLI semantics use fake GitHub facts; no real Workflow or publication."""

import base64
import hashlib
import io
import json
import zipfile

import pytest
from test_manual_release import FakeGitHub
from test_release_manifest import HEAD, REPOSITORY, TAG, make_manifest

from engineering_ci.cli import release as cli
from engineering_ci.github_cli import ApiError, BoundedCommandResult, GitHub
from engineering_ci.release import publishing, verification


class API(FakeGitHub):
    repository = REPOSITORY
    run_info = GitHub.run_info

    def __init__(self):
        super().__init__()
        self.run.update(status="completed", conclusion="success")
        self.versions = {
            name: "0.4.11"
            for name in (
                "pyproject.toml",
                "uv.lock",
                ".dagger/pyproject.toml",
                ".dagger/uv.lock",
            )
        }
        self.project_names = {".": "engineering-ci", ".dagger": "engineering-ci-module"}
        self.shared_version = "0.4.11"
        self.value = make_manifest(self, mode="validation")
        self.refresh()

    def refresh(self, name="release-manifest.json"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(name, json.dumps(self.value))
        self.archive = buffer.getvalue()
        self.item = {
            "id": 99,
            "name": "release-manifest",
            "expired": False,
            "size_in_bytes": len(self.archive),
            "digest": "sha256:" + hashlib.sha256(self.archive).hexdigest(),
            "workflow_run": {"id": 123, "head_sha": HEAD},
            "url": f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/99",
        }

    def __call__(self, path, method="GET", data=None):
        if path.startswith("contents/"):
            name = path[len("contents/") :].split("?", 1)[0]
            version = self.versions[name]
            project_name = self.project_names[
                ".dagger" if name.startswith(".dagger/") else "."
            ]
            if name.endswith("pyproject.toml"):
                text = f'[project]\nname="{project_name}"\nversion="{version}"\n'
                if name.startswith(".dagger/") and self.shared_version is not None:
                    text += (
                        'dependencies=["engineering-ci"]\n'
                        '[tool.uv.sources]\nengineering-ci={path=".."}\n'
                    )
            else:
                text = f'[[package]]\nname="{project_name}"\nversion="{version}"\n'
                if name.startswith(".dagger/") and self.shared_version is not None:
                    text += (
                        'dependencies=[{name="engineering-ci"}]\n'
                        "[package.metadata]\n"
                        'requires-dist=[{name="engineering-ci",directory="../"}]\n'
                        '[[package]]\nname="engineering-ci"\n'
                        f'version="{self.shared_version}"\n'
                        'source={directory="../"}\n'
                    )
            if name.startswith(".dagger/") and hasattr(self, "invalid_module"):
                if name.endswith("pyproject.toml"):
                    if self.invalid_module == "missing_dependency":
                        text = text.replace(
                            'dependencies=["engineering-ci"]', "dependencies=[]"
                        )
                    elif self.invalid_module == "wrong_source":
                        text = text.replace(
                            'engineering-ci={path=".."}',
                            'engineering-ci={path="../elsewhere"}',
                        )
                elif self.invalid_module == "missing_lock_link":
                    text = text.replace(
                        'dependencies=[{name="engineering-ci"}]', "dependencies=[]"
                    )
                elif self.invalid_module == "wrong_lock_source":
                    text = text.replace(
                        'source={directory="../"}',
                        'source={registry="https://example.invalid"}',
                    )
            result = {
                "path": name,
                "encoding": "base64",
                "content": base64.b64encode(text.encode()).decode(),
            }
        elif path in ("actions/runs/123", "actions/runs/123/attempts/2"):
            result = self.run
        elif path.startswith("actions/runs/123/attempts/2/jobs?"):
            result = {"jobs": self.jobs}
        elif path == "actions/artifacts/99":
            result = self.item
        else:
            return super().__call__(path, method, data)
        self.calls.append((path, method, data))
        assert method == "GET"
        return result

    def artifact_archive(self, asset_id):
        self.calls.append((f"actions/artifacts/{asset_id}/zip", "GET", None))
        assert asset_id == 99
        return self.archive


def identity():
    return {"version": "0.4.11", "tag": TAG, "commit_sha": HEAD, "ref": "main"}


def verify_args():
    return [
        "verify",
        "--version",
        "0.4.11",
        "--run",
        "123",
        "--repo",
        REPOSITORY,
        "--json",
    ]


def test_requested_version_is_checked_against_all_four_remote_fields():
    api = API()
    assert verification.target(api, "main", "0.4.11") == identity()
    assert not api.writes
    api.versions[".dagger/uv.lock"] = "0.4.9"
    with pytest.raises(ValueError, match="project metadata"):
        verification.target(api, "main", "0.4.11")


@pytest.mark.parametrize("entry", [".dagger/uv.lock", "shared_dependency"])
def test_remote_module_and_shared_dependency_versions_must_agree(entry):
    api = API()
    assert verification.target(api, "main", "0.4.11") == identity()
    if entry == "shared_dependency":
        api.shared_version = "0.4.9"
    else:
        api.versions[entry] = "0.4.9"
    with pytest.raises(ValueError, match="project metadata"):
        verification.target(api, "main", "0.4.11")


def test_historical_same_name_module_metadata_remains_readable():
    api = API()
    api.project_names[".dagger"] = "engineering-ci"
    api.shared_version = None
    assert verification.target(api, "main", "0.4.11") == identity()


@pytest.mark.parametrize(
    "invalid",
    ["missing_dependency", "wrong_source", "missing_lock_link", "wrong_lock_source"],
)
def test_remote_module_requires_local_shared_package(invalid):
    api = API()
    api.invalid_module = invalid
    with pytest.raises(ValueError, match="Remote version metadata"):
        verification.target(api, "main", "0.4.11")


def test_verify_checks_explicit_version_and_run_without_dispatching(
    monkeypatch, capsys
):
    api = API()
    monkeypatch.setattr(cli, "GitHub", lambda repo: api)
    assert cli.main(verify_args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["run"]["commit_sha"] == identity()["commit_sha"]
    assert result["validation"]["run_id"] == 123
    assert result["validation"]["status"] == "passed"
    assert result["publication"]["status"] == "not_published"
    assert "DO_NOT_RECORD" not in json.dumps(result)
    assert not api.writes


@pytest.mark.parametrize(
    "state,expected",
    [
        ("queued", "running"),
        ("in_progress", "running"),
        ("failure", "failed"),
        ("cancelled", "failed"),
    ],
)
def test_verify_reports_the_actual_existing_run_state(
    state, expected, monkeypatch, capsys
):
    api = API()
    if state in {"queued", "in_progress"}:
        api.run.update(status=state, conclusion=None)
    else:
        api.run["conclusion"] = state
    monkeypatch.setattr(cli, "GitHub", lambda repo: api)
    assert cli.main(verify_args()) in (1, 3)
    result = json.loads(capsys.readouterr().out)
    assert result["validation"]["status"] == expected and not api.writes
    if state in {"failure", "cancelled"}:
        assert result["validation"]["conclusion"] == state


@pytest.mark.parametrize(
    "field,value",
    [("path", ".github/workflows/ci.yml"), ("event", "pull_request"), ("id", 456)],
)
def test_lightweight_pr_or_foreign_run_cannot_be_release_evidence(
    field, value, monkeypatch, capsys
):
    api = API()
    api.run[field] = value
    monkeypatch.setattr(cli, "GitHub", lambda repo: api)
    assert cli.main(verify_args()) == 1
    assert json.loads(capsys.readouterr().out)["result"] == "unavailable"
    assert not api.writes


def test_invalid_remote_version_never_echoes_sensitive_content(monkeypatch, capsys):
    api = API()
    api.versions["uv.lock"] = "DO_NOT_RECORD"
    monkeypatch.setattr(cli, "GitHub", lambda repo: api)
    assert cli.main(verify_args()) == 1
    output = capsys.readouterr().out
    assert "DO_NOT_RECORD" not in output
    assert json.loads(output)["result"] == "unavailable"


def test_read_only_interruption_returns_130(monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "GitHub", interrupt)
    assert cli.main(verify_args()) == 130


@pytest.mark.parametrize("latest_conclusion", ["success", "failure"])
def test_published_evidence_keeps_original_attempt_after_run_retry(
    latest_conclusion, monkeypatch, capsys, tmp_path
):
    class History(API):
        def __call__(self, path, method="GET", data=None):
            if path == "actions/runs/123/attempts/1" and hasattr(self, "original"):
                self.calls.append((path, method, data))
                assert method == "GET"
                return self.original
            return super().__call__(path, method, data)

    api = History()
    value = make_manifest(api, mode="publication")
    publishing.publish_release(
        api, TAG, HEAD, value, tmp_path / "release-manifest.json"
    )
    api.original = dict(api.run)
    api.run.update(run_attempt=2, conclusion=latest_conclusion)
    api.calls.clear()
    monkeypatch.setattr(cli, "GitHub", lambda repo: api)
    assert cli.main(verify_args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["validation"]["run_attempt"] == 1
    assert result["publication"]["status"] == "published"
    assert not api.writes

    api.jobs[0]["conclusion"] = "failure"
    assert cli.main(verify_args()) == 1
    assert json.loads(capsys.readouterr().out)["result"] == "unavailable"
    assert not api.writes


@pytest.mark.parametrize(
    "verify", [verification.evidence, publishing.published_evidence]
)
def test_independent_release_verifier_rejects_old_artifact_id_from_same_run(verify):
    api = API()
    value = make_manifest(api, mode="publication")
    original = api.artifacts[0]
    stale_id = 999
    stale_url = (
        f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{stale_id}"
    )
    api.artifacts.append({**original, "id": stale_id, "url": stale_url})
    for item in value["artifacts"]:
        if item["id"] == original["id"]:
            item.update(id=stale_id, url=stale_url)
    with pytest.raises(ValueError, match="Artifact ID does not match the upload step"):
        verify(api, value, REPOSITORY, TAG, HEAD)
    assert not api.writes


@pytest.mark.parametrize(
    "args",
    [
        ["validate"],
        ["publish"],
        ["verify", "--version", "0.4.11"],
        ["publish", "--version", "0.4.11", "--new-run"],
    ],
)
def test_selection_must_be_explicit(args):
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize(
    "change",
    [
        "attempt",
        "expired",
        "digest",
        "wrong_run",
        "wrong_sha",
        "ambiguous_upload",
        "missing_upload",
        "jobs",
    ],
)
def test_verification_rejects_changed_or_ambiguous_evidence(change):
    api = API()
    if change == "attempt":
        api.run["run_attempt"] = 2
    elif change == "expired":
        api.item["expired"] = True
    elif change == "digest":
        api.item["digest"] = "sha256:" + "0" * 64
    elif change == "wrong_run":
        api.item["workflow_run"]["id"] = 321
    elif change == "wrong_sha":
        api.item["workflow_run"]["head_sha"] = "b" * 40
    elif change in {"ambiguous_upload", "missing_upload"}:
        original_step_log = api.job_step_log

        def step_log(job_id, step_number):
            original = original_step_log(job_id, step_number)
            if api.upload_ids[job_id, step_number][0] != "release-manifest":
                return original
            if change == "ambiguous_upload":
                return original + original.replace(
                    "Artifact ID is 99", "Artifact ID is 100"
                )
            return ""

        api.job_step_log = step_log
    elif change == "jobs":
        api.jobs[0]["conclusion"] = "failure"
    with pytest.raises(ValueError):
        verification.validation(api, REPOSITORY, identity(), 123)
    assert not api.writes


def test_archive_paths_and_oversize_never_write_files(tmp_path):
    api = API()
    api.refresh("../release-manifest.json")
    with pytest.raises(ValueError, match="layout"):
        verification.validation(api, REPOSITORY, identity(), 123)
    assert not list(tmp_path.iterdir())
    api.refresh()
    api.item["size_in_bytes"] = 3 * 1024 * 1024
    with pytest.raises(ValueError):
        verification.validation(api, REPOSITORY, identity(), 123)


@pytest.mark.parametrize("status", [403, 503, None])
def test_native_manifest_archive_error_is_redacted(status, monkeypatch):
    def run(args, **kwargs):
        return BoundedCommandResult(
            tuple(args),
            1,
            b"DO_NOT_RECORD",
            f"Token DO_NOT_RECORD HTTP {status}".encode(),
        )

    monkeypatch.setattr("engineering_ci.github_cli.run_bounded_command", run)
    with pytest.raises(ApiError) as error:
        GitHub(REPOSITORY).artifact_archive(99)
    assert error.value.status == status and "DO_NOT_RECORD" not in str(error.value)


def test_native_manifest_archive_uses_binary_gh_api(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return BoundedCommandResult(tuple(args), 0, b"PK\x00\xff", b"")

    monkeypatch.setattr("engineering_ci.github_cli.run_bounded_command", run)
    assert GitHub(REPOSITORY).artifact_archive(99) == b"PK\x00\xff"
    args, kwargs = calls[0]
    assert args == ["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/99/zip"]
    assert kwargs["timeout"] == 60 and kwargs.get("stdout_stream") is None


def test_read_published_release_verifies_readonly_assets_and_strict_archive():
    from engineering_ci.release import evidence as release_evidence

    class ReadOnlyAssetAPI(API):
        def __init__(self, manifest_value, extra_assets):
            super().__init__()
            self.tag = HEAD
            self.saved = manifest_value
            self.published = {
                "id": 10,
                "tag_name": TAG,
                "draft": False,
                "prerelease": False,
                "url": f"https://api.github.com/repos/{REPOSITORY}/releases/10",
                "html_url": f"https://github.com/{REPOSITORY}/releases/tag/{TAG}",
            }
            self.extra_assets = extra_assets

        def __call__(self, path, method="GET", data=None):
            result = super().__call__(path, method, data)
            if path.startswith("releases/10/assets?"):
                return result + [
                    {
                        "id": asset_id,
                        "name": name,
                        "size": len(raw),
                        "state": "uploaded",
                        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                    }
                    for asset_id, (name, raw) in self.extra_assets.items()
                ]
            return result

        def download_bytes(self, asset_id):
            self.calls.append((f"releases/assets/{asset_id}", "GET", None))
            return self.extra_assets[asset_id][1]

    pub_manifest = make_manifest(API(), mode="publication")
    pub_manifest["release"]["release_url"] = (
        f"https://api.github.com/repos/{REPOSITORY}/releases/10"
    )
    payload_bytes = b'{"hello":"world"}\n'
    api = ReadOnlyAssetAPI(pub_manifest, {31: ("extra.json", payload_bytes)})
    observed = release_evidence.read_published_release(
        api,
        REPOSITORY,
        TAG,
        head=HEAD,
        required_assets=("extra.json",),
        allow_draft=False,
    )
    assert observed is not None
    assert observed.status == "published"
    assert observed.release_id == 10
    assert observed.assets["extra.json"].raw_bytes == payload_bytes
    assert (
        observed.assets["extra.json"].sha256
        == hashlib.sha256(payload_bytes).hexdigest()
    )
    assert not api.writes

    with pytest.raises(release_evidence.ReleaseAssetTrustError, match="required asset"):
        release_evidence.read_published_release(
            api,
            REPOSITORY,
            TAG,
            head=HEAD,
            required_assets=("missing.json",),
            allow_draft=False,
        )

    api.published["draft"] = True
    with pytest.raises(release_evidence.ReleaseAssetTrustError, match="draft"):
        release_evidence.read_published_release(
            api, REPOSITORY, TAG, head=HEAD, allow_draft=False
        )

    # Validation manifest archive decoder rejects duplicate JSON keys strictly.
    dup_api = API()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "release-manifest.json", '{"schema_version": 1, "schema_version": 1}'
        )
    dup_api.archive = buf.getvalue()
    dup_api.item["size_in_bytes"] = len(dup_api.archive)
    dup_api.item["digest"] = "sha256:" + hashlib.sha256(dup_api.archive).hexdigest()
    with pytest.raises(ValueError, match="document_duplicate_key"):
        verification.manifest_artifact(dup_api, REPOSITORY, HEAD, 123, 99)


def test_validation_historical_attempt_single_fetch_rejects_drifting_responses():
    identity = {"commit_sha": HEAD, "tag": TAG, "ref": "main"}

    class DriftingValidationAPI(API):
        def __init__(self, responses):
            self._responses = None
            self.attempt_calls = 0
            super().__init__()
            self._responses = list(responses)
            self.attempt_calls = 0

        def __call__(self, path, method="GET", data=None):
            if path == "actions/runs/123/attempts/1" and self._responses is not None:
                self.attempt_calls += 1
                idx = min(self.attempt_calls - 1, len(self._responses) - 1)
                return self._responses[idx]
            return super().__call__(path, method, data)

    good = {
        **API()("actions/runs/123/attempts/1"),
        "status": "completed",
        "conclusion": "success",
    }
    attempt2_success = {**good, "run_attempt": 2}
    attempt1_failure = {**good, "run_attempt": 1, "conclusion": "failure"}

    drift_api = DriftingValidationAPI([attempt2_success, attempt1_failure])
    with pytest.raises(ValueError, match="verified release identity"):
        verification.validation(
            drift_api,
            REPOSITORY,
            identity,
            123,
            attempt=1,
            allow_historical_attempt=True,
        )
    assert drift_api.attempt_calls == 1

    good_api = DriftingValidationAPI([good])
    verified = verification.validation(
        good_api, REPOSITORY, identity, 123, attempt=1, allow_historical_attempt=True
    )
    assert verified["workflow"]["run_attempt"] == 1
    assert good_api.attempt_calls == 1
