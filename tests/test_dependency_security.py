"""Deterministic security tests need neither network nor an installed scanner."""

import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from engineering_ci import dependency_security as security

NOW = dt.datetime(2026, 10, 10, tzinfo=dt.UTC)
LOCK = """version = 1
[[package]]
name = "sample"
version = "0.1.0"
source = { virtual = "." }
[[package]]
name = "idna"
version = "3.11"
source = { registry = "https://pypi.org/simple" }
"""


def _lockfile_path(args, name):
    for arg in args:
        if not arg.startswith("--lockfile="):
            continue
        path = arg.split("=", 1)[1]
        if path.startswith("osv-scanner:"):
            path = path.removeprefix("osv-scanner:")
        if path.replace("\\", "/").rsplit("/", 1)[-1] == name:
            return path
    return None


def _bind_result_paths(result, args):
    """Point fixture groups at the lockfiles this scan actually passed."""
    bound = json.loads(json.dumps(result))
    for group in bound.get("results") or []:
        source = group.get("source")
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            continue
        name = source["path"].replace("\\", "/").rsplit("/", 1)[-1]
        actual = _lockfile_path(args, name)
        if actual:
            source["path"] = actual
    return bound


def native(*ids, package="idna", version="3.11"):
    vulnerabilities = [
        {
            "id": identifier,
            "affected": [
                {
                    "package": {"name": package, "ecosystem": "PyPI"},
                    "ranges": [
                        {
                            "type": "ECOSYSTEM",
                            "events": [{"introduced": "0"}, {"fixed": "3.12"}],
                        }
                    ],
                }
            ],
        }
        for identifier in ids
    ]
    return {
        "results": [
            {
                "source": {"path": "/private/temp/uv.lock", "type": "lockfile"},
                "packages": [
                    {
                        "package": {
                            "name": package,
                            "version": version,
                            "ecosystem": "PyPI",
                        },
                        "vulnerabilities": vulnerabilities,
                    }
                ],
            }
        ]
    }


class FakeRunner:
    def __init__(self, result=None, code=0, integrity_code=0, integrity_message=""):
        self.result = native() if result is None else result
        self.code = code
        self.integrity_code = integrity_code
        self.integrity_message = integrity_message
        self.calls = []
        self.config = None
        self.lock = None

    def __call__(self, args, cwd, timeout):
        self.calls.append(args)
        if "--check" in args:
            return subprocess.CompletedProcess(
                args, self.integrity_code, "", self.integrity_message
            )
        if "--version" in args:
            return subprocess.CompletedProcess(
                args, 0, "osv-scanner version: 2.6.0\n", ""
            )
        self.config = Path(
            next(x.split("=", 1)[1] for x in args if x.startswith("--config="))
        ).read_text(encoding="utf-8")
        lock_path = _lockfile_path(args, "uv.lock") or _lockfile_path(
            args, "osv-scanner.json"
        )
        self.lock = Path(lock_path).read_text(encoding="utf-8")
        self.lock_bytes = Path(lock_path).read_bytes()
        if self.code == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        output = Path(
            next(x.split("=", 1)[1] for x in args if x.startswith("--output-file="))
        )
        payload = self.result
        if not isinstance(payload, str):
            payload = json.dumps(_bind_result_paths(payload, args))
        output.write_text(payload)
        return subprocess.CompletedProcess(
            args, self.code, "", "token=DO_NOT_PERSIST secret-index-password"
        )


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\n'
    )
    (tmp_path / "uv.lock").write_text(LOCK)
    return tmp_path


def run(project, fake=None, **kwargs):
    fake = fake or FakeRunner()
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        report, raw = security.scan(
            project, runner=fake, now=NOW, mode=kwargs.pop("mode", "enforce"), **kwargs
        )
    return report, raw, fake


def test_off_does_not_read_project_install_tool_or_query(tmp_path):
    report, raw, fake = run(tmp_path / "absent", mode="off")
    assert report["status"] == "not_applicable" and report["gate"]["exit_code"] == 0
    assert fake.calls == [] and raw is None


def test_real_contract_clean_scan_and_integrity_are_separate(project):
    report, raw, fake = run(project)
    assert report["integrity"]["status"] == "passed"
    assert report["status"] == "passed" and report["scanner"]["status"] == "complete"
    assert report["dependencies_scanned"] == 1 and report["gate"]["exit_code"] == 0
    assert len(fake.calls) == 3
    assert "--all-packages" in fake.calls[-1]
    assert raw["results"][0]["source"]["path"] == "uv.lock"


@pytest.mark.parametrize("mode,exit_code", [("report", 0), ("enforce", 1)])
def test_vulnerability_is_not_lock_failure_and_modes_are_explicit(
    project, mode, exit_code
):
    report, _, _ = run(
        project, FakeRunner(native("GHSA-aaaa-bbbb-cccc"), code=1), mode=mode
    )
    assert report["integrity"]["status"] == "passed" and report["status"] == "failed"
    assert (
        report["scanner"]["exit_code"] == 1 and report["gate"]["exit_code"] == exit_code
    )
    assert report["vulnerabilities"][0]["fixed_versions"] == ["3.12"]


def test_multiple_packages_and_truncation_keep_full_native_evidence(project):
    with (project / "uv.lock").open("a") as stream:
        stream.write(
            '[[package]]\nname="other"\nversion="1.0"\nsource={registry="https://pypi.org/simple"}\n'
        )
    result = native("GHSA-aaaa-bbbb-cccc", "CVE-2026-12345")
    result["results"][0]["packages"] += native(
        "PYSEC-2026-12", package="other", version="1.0"
    )["results"][0]["packages"]
    report, raw, _ = run(project, FakeRunner(result, code=1), max_findings=1)
    assert report["dependencies_scanned"] == 2 and report["vulnerability_records"] == 3
    assert len(report["vulnerabilities"]) == 1 and report["omitted_findings"] == 2
    assert len(raw["results"][0]["packages"][0]["vulnerabilities"]) == 2


@pytest.mark.parametrize(
    "code,category",
    [
        (129, "vulnerability_database_unavailable"),
        (127, "scanner_execution_error"),
        (128, "scanner_no_packages"),
        (130, "scanner_config_error"),
        ("timeout", "execution_timeout"),
    ],
)
def test_scan_failures_never_mean_no_vulnerabilities(project, code, category):
    report, _, _ = run(project, FakeRunner(code=code))
    assert report["status"] == "error" and report["integrity"]["status"] == "passed"
    assert report["gate"]["exit_code"] == 1 and category in report["diagnostics"]
    assert "DO_NOT_PERSIST" not in json.dumps(report)


def test_report_mode_records_scanner_errors_without_blocking(project):
    report, _, _ = run(project, FakeRunner(code=129), mode="report")
    assert report["status"] == "error" and report["gate"]["passed"] is False
    assert report["gate"]["blocking"] is False and report["gate"]["exit_code"] == 0


@pytest.mark.parametrize(
    "result", ["not-json", '{"results":[],"results":[]}', {}, {"results": None}]
)
def test_bad_json_is_error(project, result):
    report, _, _ = run(project, FakeRunner(result))
    assert report["status"] == "error" and report["gate"]["exit_code"] == 1
    assert "scanner_response_invalid" in report["diagnostics"]


def test_lock_missing_and_format_errors_are_distinct(project):
    (project / "uv.lock").unlink()
    report, _, fake = run(project)
    assert report["diagnostics"] == ["lock_missing"] and fake.calls == []
    (project / "uv.lock").write_text("not TOML")
    report, _, fake = run(project)
    assert report["diagnostics"] == ["lock_format_invalid"] and fake.calls == []


def test_outdated_lock_prevents_scan(project):
    report, _, fake = run(
        project,
        FakeRunner(
            integrity_code=1, integrity_message="The lockfile needs to be updated"
        ),
    )
    assert report["integrity"]["status"] == "failed" and report["diagnostics"] == [
        "lock_outdated"
    ]
    assert len(fake.calls) == 1


def test_integrity_network_error_is_not_stale_lock_or_security_finding(project):
    report, _, _ = run(
        project, FakeRunner(integrity_code=2, integrity_message="connection failed")
    )
    assert report["integrity"]["status"] == "error" and report["diagnostics"] == [
        "integrity_check_error"
    ]


@pytest.mark.parametrize("mode", ["unknown", "", None, {}, ["enforce"], "token=SECRET"])
def test_invalid_mode_fails_without_network(project, mode):
    report, _, fake = run(project, mode=mode)
    assert report["status"] == "error" and report["gate"]["exit_code"] == 1
    assert report["gate"]["mode"] == "invalid" and "SECRET" not in json.dumps(report)
    assert fake.calls == []


def exception_file(
    project, expiry="2027-01-01", reason="Temporary compatibility exception"
):
    path = project / "exceptions.toml"
    path.write_text(
        f'[[IgnoredVulns]]\nid="GHSA-aaaa-bbbb-cccc"\nreason="{reason}"\nignoreUntil={expiry}\n',
        encoding="utf-8",
    )
    return path


def test_finite_exception_is_forwarded_to_native_scanner(project):
    report, _, fake = run(project, exceptions=exception_file(project))
    assert report["exceptions"][0]["active"] is True and report["status"] == "passed"
    assert (
        "GHSA-aaaa-bbbb-cccc" in fake.config
        and "2027-01-01T00:00:00+00:00" in fake.config
    )


def test_native_exception_supports_unicode_reason(project):
    reason = "临时兼容措施 🔒"
    report, _, fake = run(project, exceptions=exception_file(project, reason=reason))
    assert report["status"] == "passed"
    assert tomllib.loads(fake.config)["IgnoredVulns"][0]["reason"] == reason


def test_expired_exception_is_not_forwarded_and_vulnerability_blocks(project):
    report, _, fake = run(
        project,
        FakeRunner(native("GHSA-aaaa-bbbb-cccc"), code=1),
        exceptions=exception_file(project, "2026-01-01"),
    )
    assert (
        report["exceptions"][0]["active"] is False and report["gate"]["exit_code"] == 1
    )
    assert "GHSA-aaaa-bbbb-cccc" not in fake.config


@pytest.mark.parametrize(
    "content",
    [
        "[[PackageOverrides]]\nignore=true\n",
        '[[IgnoredVulns]]\nid="*"\nreason="all"\nignoreUntil=2027-01-01\n',
        '[[IgnoredVulns]]\nid="CVE-2026-12345"\nreason="temporary"\n',
    ],
)
def test_unbounded_or_broad_exceptions_are_rejected(project, content):
    path = project / "exceptions.toml"
    path.write_text(content)
    report, _, fake = run(project, exceptions=path)
    assert report["status"] == "error" and report["diagnostics"] == [
        "exceptions_invalid"
    ]
    assert len(fake.calls) == 1


def test_private_dependency_blocks_queries_and_records_coverage_gap(project):
    with (project / "uv.lock").open("a") as stream:
        stream.write(
            '[[package]]\nname="private"\nversion="1.0"\nsource={registry="https://token:secret@private.example/simple"}\n'
        )
    report, _, fake = run(project)
    assert report["status"] == "error" and report["diagnostics"] == [
        "scan_coverage_gap"
    ]
    assert report["unsupported_dependencies"][0]["package"] == "private"
    assert len(fake.calls) == 1 and "secret" not in json.dumps(report)


def test_partial_native_results_are_not_complete(project):
    report, _, _ = run(project, FakeRunner({"results": []}))
    assert report["status"] == "error" and report["diagnostics"] == [
        "scan_coverage_gap"
    ]


@pytest.mark.parametrize("result,code", [(native("CVE-2026-12345"), 0), (native(), 1)])
def test_exit_code_and_data_disagreement_is_error(project, result, code):
    report, _, _ = run(project, FakeRunner(result, code=code))
    assert report["diagnostics"] == ["scanner_exit_result_disagreement"]


def test_own_editable_node_excluded_without_changing_original_lock(project):
    before = LOCK.replace('virtual = "."', 'editable = "."')
    (project / "uv.lock").write_text(before)
    report, _, fake = run(project)
    assert report["status"] == "passed"
    assert 'source = { virtual = "." }' in fake.lock
    assert (project / "uv.lock").read_text() == before


def test_bundle_keeps_full_result_and_sanitized_diagnostics(project, tmp_path):
    report, raw, _ = run(project, FakeRunner(native("CVE-2026-12345"), code=1))
    output = tmp_path / "bundle"
    security.write_bundle(output, report, raw)
    assert {p.name for p in output.iterdir()} == {
        "report.json",
        "summary.md",
        "scanner.json",
        "diagnostics.json",
    }
    assert "CVE-2026-12345" in (output / "summary.md").read_text()
    assert "DO_NOT_PERSIST" not in "".join(p.read_text() for p in output.iterdir())


def test_wrong_scanner_digest_prevents_execution(project):
    path = project / "scanner"
    path.write_bytes(b"untrusted")
    report, _, fake = run(project, scanner=path)
    assert report["diagnostics"] == ["scanner_integrity_error"]
    assert len(fake.calls) == 1


def test_public_mirror_requires_explicit_disclosure_policy(project):
    mirror = "https://mirrors.aliyun.com/pypi/simple"
    (project / "uv.lock").write_text(LOCK.replace("https://pypi.org/simple", mirror))
    report, _, fake = run(project)
    assert report["diagnostics"] == ["scan_coverage_gap"] and len(fake.calls) == 1
    report, _, _ = run(project, public_indexes=[mirror])
    assert report["status"] == "passed" and mirror in report["public_registry_policy"]


@pytest.mark.parametrize(
    "index",
    [
        "*",
        "http://index.example/simple",
        "https://token:secret@index.example/simple",
        "https://index.example/simple?token=secret",
    ],
)
def test_public_index_policy_rejects_credentials_wildcards_and_insecure_urls(
    project, index
):
    report, _, fake = run(project, public_indexes=[index])
    assert report["diagnostics"] == ["public_index_config_invalid"] and fake.calls == []
    assert "secret" not in json.dumps(report)


def test_scanner_copy_preserves_windows_crlf(project):
    original = LOCK.replace("\n", "\r\n").encode("utf-8")
    (project / "uv.lock").write_bytes(original)
    report, _, fake = run(project)
    assert report["status"] == "passed"
    assert fake.lock_bytes == original
    assert (project / "uv.lock").read_bytes() == original


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nonstandard_json_numbers_are_rejected(project, constant):
    data = json.dumps(native()).replace(
        '"results":', '"untrusted": ' + constant + ', "results":'
    )
    report, _, _ = run(project, FakeRunner(data))
    assert report["diagnostics"] == ["scanner_response_invalid"]


@pytest.mark.parametrize("aliases", ["not-a-list", [123]])
def test_invalid_scanner_aliases_are_rejected(project, aliases):
    data = native("CVE-2026-12345")
    data["results"][0]["packages"][0]["vulnerabilities"][0]["aliases"] = aliases
    report, _, _ = run(project, FakeRunner(data, code=1))
    assert report["diagnostics"] == ["scanner_response_invalid"]


def test_project_outside_workflow_workspace_is_not_read(project):
    report, _, fake = run(project, workspace_root=project / "child")
    assert report["diagnostics"] == ["project_outside_workspace"] and fake.calls == []


def test_exception_outside_workflow_workspace_is_not_read(project):
    report, _, fake = run(
        project, workspace_root=project, exceptions=project.parent / "exceptions.toml"
    )
    assert (
        report["diagnostics"] == ["exceptions_outside_workspace"] and fake.calls == []
    )


def test_s2_bind_input_and_single_registry_policy_parse(project):
    exc = exception_file(project)
    helper_sha = "1" * 40
    bound = security.bind_dependency_scan_input(
        project,
        workspace_root=project,
        public_indexes=["https://mirrors.aliyun.com/pypi/simple"],
        exceptions_path=exc,
        now=NOW,
        helper_ref="v0.7.0",
        helper_commit=helper_sha,
    )
    assert bound.helper_ref == "v0.7.0"
    assert bound.helper_commit == helper_sha
    assert bound.disclosure.exceptions_sha256 is not None
    assert "https://mirrors.aliyun.com/pypi/simple" in bound.disclosure.public_indexes

    with pytest.raises(security.SecurityError) as bad_helper:
        security.bind_dependency_scan_input(project, helper_commit="not-a-sha")
    assert bad_helper.value.category == "helper_identity_invalid"

    # scan() must parse public_registry_policy only once per invocation.
    parse_calls = 0
    real_policy = security.public_registry_policy

    def counting_policy(additional=()):
        nonlocal parse_calls
        parse_calls += 1
        return real_policy(additional)

    with patch.object(security, "public_registry_policy", side_effect=counting_policy):
        report, _, _ = run(
            project,
            helper_ref="v0.7.0",
            helper_commit=helper_sha,
        )
    assert report["status"] == "passed"
    assert parse_calls == 1
    assert report["helper_identity"] == {"ref": "v0.7.0", "commit_sha": helper_sha}
    assert report["input_digests"]["lock_sha256"] == bound.lock_sha256
    assert report["input_digests"]["pyproject_sha256"] == bound.pyproject_sha256
    assert report["database"]["freshness_verified"] is False


def test_s2_inventory_keys_same_name_pypi_and_git_distinctly(project):
    repo = "https://github.com/kjd/idna.git"
    sha = "729225d8b0c58bc66bb38d1d0faf281a757ece59"
    (project / "uv.lock").write_text(
        LOCK
        + '[[package]]\nname = "idna"\nversion = "3.11"\n'
        + f'source = {{ git = "{repo}?rev={sha}#{sha}" }}\n',
        encoding="utf-8",
    )
    git_pol = project / "git-policy.toml"
    git_pol.write_text(
        f'schema_version = 1\n[[git_sources]]\npackage = "idna"\nrepository = "{repo}"\ncommit = "{sha}"\n',
        encoding="utf-8",
    )
    bound = security.bind_dependency_scan_input(
        project, git_policy_path=git_pol, now=NOW
    )
    inv = security.inventory_locked_dependencies(bound)
    assert inv.unsupported == ()
    assert ("PyPI", "idna", "3.11") in inv.by_identity
    assert ("GIT", repo, sha) in inv.by_identity
    assert inv.git_custom_lock_bytes is not None
    assert inv.git_custom_lock_sha256 is not None


def test_s2_parse_observation_rejects_input_key_collision_and_missing_group():
    # Normalized Windows path collision in source_inputs must fail closed.
    with pytest.raises(security.SecurityError) as col_err:
        security.parse_scanner_observation(
            json.dumps(native()).encode("utf-8"),
            {("idna", "3.11")},
            0,
            source_inputs={
                r"C:\Temp\uv.lock": "pypi",
                "c:/temp/uv.lock": "git",
            },
        )
    assert col_err.value.category == "scan_source_mismatch"

    # Missing group (seen != set(allowed)) must fail closed even when PyPI set matches.
    doc = native()
    doc["results"][0]["source"]["path"] = "/scan/uv.lock"
    with pytest.raises(security.SecurityError) as miss_err:
        security.parse_scanner_observation(
            json.dumps(doc).encode("utf-8"),
            {("idna", "3.11")},
            0,
            source_inputs={
                "/scan/uv.lock": "pypi",
                "/scan/osv-scanner.json": "git",
            },
        )
    assert miss_err.value.category == "scan_coverage_gap"


def test_s2_parse_observation_merges_findings_deterministically_and_binds_raw_digest():
    doc = {
        "results": [
            {
                "source": {"path": "/scan/uv.lock", "type": "lockfile"},
                "packages": [
                    {
                        "package": {
                            "name": "idna",
                            "version": "3.11",
                            "ecosystem": "PyPI",
                        },
                        "vulnerabilities": [
                            {
                                "id": "GHSA-aaaa-bbbb-cccc",
                                "aliases": ["CVE-2026-0001"],
                                "affected": [
                                    {
                                        "package": {
                                            "name": "idna",
                                            "ecosystem": "PyPI",
                                        },
                                        "ranges": [
                                            {
                                                "events": [
                                                    {"introduced": "0"},
                                                    {"fixed": "3.12"},
                                                ]
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "id": "GHSA-aaaa-bbbb-cccc",
                                "aliases": ["PYSEC-2026-99"],
                                "affected": [
                                    {
                                        "package": {
                                            "name": "idna",
                                            "ecosystem": "PyPI",
                                        },
                                        "ranges": [
                                            {
                                                "events": [
                                                    {"introduced": "0"},
                                                    {"fixed": "3.13"},
                                                ]
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    raw_bytes = json.dumps(doc).encode("utf-8")
    obs = security.parse_scanner_observation(
        raw_bytes,
        {("idna", "3.11")},
        1,
        source_inputs={"/scan/uv.lock": "pypi"},
    )
    assert obs.raw_sha256 == hashlib.sha256(raw_bytes).hexdigest()
    assert obs.vulnerability_records == 1
    finding = obs.vulnerabilities[0]
    assert finding["aliases"] == ["CVE-2026-0001", "PYSEC-2026-99"]
    assert finding["fixed_versions"] == ["3.12", "3.13"]
    # Sanitized projection replaces temp path with label while preserving raw digest domain.
    assert obs.sanitized_projection["results"][0]["source"]["path"] == "uv.lock"
    assert obs.groups[0]["label"] == "uv.lock"
    assert obs.groups[0]["package_count"] == 1


def test_s2_prepare_scanner_asset_uses_unique_temp_and_blocks_bad_hash(tmp_path):
    import io

    cache = tmp_path / "bin-cache"
    platform_key = ("Linux", "x86_64")
    expected_name, expected_sha = security.SCANNER_ASSETS[platform_key]

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    # Bad downloaded bytes must fail without leaving partial files or target binary.
    with (
        patch.object(
            security.urllib.request,
            "urlopen",
            return_value=_FakeResp(b"corrupt-binary"),
        ),
        pytest.raises(security.SecurityError) as err,
    ):
        security.prepare_scanner_asset(cache=cache, platform_key=platform_key)
    assert err.value.category == "scanner_integrity_error"
    assert list(cache.iterdir()) == []

    # Valid bytes install atomically, never claim admission_verified, and cache-hit re-verifies.
    payload = b"trusted-osv-binary"
    payload_sha = hashlib.sha256(payload).hexdigest()
    with (
        patch.dict(
            security.SCANNER_ASSETS, {platform_key: (expected_name, payload_sha)}
        ),
        patch.object(
            security.urllib.request, "urlopen", return_value=_FakeResp(payload)
        ),
    ):
        asset1 = security.prepare_scanner_asset(cache=cache, platform_key=platform_key)
        assert asset1.cache_hit is False
        assert asset1.admission_verified is False
        assert asset1.executable_sha256 == payload_sha
        asset2 = security.prepare_scanner_asset(cache=cache, platform_key=platform_key)
        assert asset2.cache_hit is True
        assert asset2.admission_verified is False

        # Tampering cached binary is caught on next prepare.
        Path(asset2.executable_path).write_bytes(b"tampered")
        with pytest.raises(security.SecurityError) as tamper_err:
            security.prepare_scanner_asset(cache=cache, platform_key=platform_key)
        assert tamper_err.value.category == "scanner_integrity_error"
        assert expected_sha != payload_sha


def test_s2_protected_per_launch_admission_blocks_each_stage(project):
    # 1. Deny uv lock --check before launch (0 subprocess calls).
    report_uv, _, fake_uv = run(
        project,
        admission_fn=lambda tool, access, ver, **_kw: {
            "decision": "deny",
            "allowed": tool != "uv",
            "reason": "matched_deny" if tool == "uv" else "matched_allow",
        },
    )
    assert report_uv["status"] == "error"
    assert report_uv["diagnostics"] == ["matched_deny"]
    assert fake_uv.calls == []

    # 2. Allow uv, deny osv-scanner before --version (1 call: uv only).
    report_ver, _, fake_ver = run(
        project,
        admission_fn=lambda tool, access, ver, **_kw: {
            "decision": "allow" if tool == "uv" else "deny",
            "allowed": tool == "uv",
            "reason": "matched_allow" if tool == "uv" else "matched_deny",
        },
    )
    assert report_ver["status"] == "error"
    assert report_ver["diagnostics"] == ["matched_deny"]
    assert len(fake_ver.calls) == 1

    # 3. Mid-flight revocation between --version and scan source (2 calls, 0 scan source).
    osv_checks = 0

    def revoke_before_scan(tool, access, ver, **kwargs):
        nonlocal osv_checks
        if tool == "osv-scanner":
            osv_checks += 1
            if osv_checks >= 2:
                return {
                    "decision": "unknown",
                    "allowed": False,
                    "reason": "policy_superseded",
                }
        return {"decision": "allow", "allowed": True, "reason": "matched_allow"}

    report_mid, _, fake_mid = run(project, admission_fn=revoke_before_scan)
    assert report_mid["status"] == "error"
    assert report_mid["diagnostics"] == ["policy_superseded"]
    assert len(fake_mid.calls) == 2
    assert not any("scan" in call for call in fake_mid.calls)


def test_s2_write_and_read_scan_bundle_verifies_members_and_separates_raw_projection(
    project, tmp_path
):
    fake = FakeRunner(native("CVE-2026-12345"), code=1)
    report, sanitized, _ = run(project, fake, mode="enforce")
    out_dir = tmp_path / "bundle"
    receipt = security.write_scan_bundle(
        out_dir, report, sanitized, invocation_id="inv-osv-001"
    )
    assert receipt.manifest_path is not None and receipt.manifest_path.is_file()
    assert receipt.scanner_projection_kind == "sanitized_projection"

    # Independent read verifies manifest, members, diagnostics and gate without rescanning.
    verified = security.read_scan_bundle(
        out_dir,
        expected_lock_sha256=report["lock_sha256"],
        require_manifest=True,
    )
    assert verified.invocation_id == "inv-osv-001"
    assert verified.raw_native_verified is False
    assert verified.limitations == ("sanitized_projection_only",)
    assert verified.report["vulnerability_records"] == 1

    # Tampering diagnostics.json breaks manifest digest check.
    diag_file = out_dir / "diagnostics.json"
    orig_diag = diag_file.read_bytes()
    diag_file.write_text('{"categories":["tampered"]}\n', encoding="utf-8")
    with pytest.raises(security.SecurityError) as tamper_err:
        security.read_scan_bundle(out_dir, require_manifest=True)
    assert tamper_err.value.category == "bundle_member_digest_mismatch"

    # Even without manifest, cross-file diagnostics mismatch is caught.
    (out_dir / "bundle-manifest.json").unlink()
    with pytest.raises(security.SecurityError) as mix_err:
        security.read_scan_bundle(out_dir)
    assert mix_err.value.category == "bundle_invocation_mismatch"
    diag_file.write_bytes(orig_diag)

    # Supplying mismatched raw bytes fails digest check; authentic raw bytes verify coverage.
    with pytest.raises(security.SecurityError) as raw_err:
        security.read_scan_bundle(
            out_dir,
            raw_native_bytes=b'{"results":[]}',
            source_inputs={"/private/temp/uv.lock": "pypi"},
            expected_pypi={("idna", "3.11")},
        )
    assert raw_err.value.category == "bundle_raw_digest_mismatch"

    # Fresh clean run capturing authentic raw bytes for full raw verification.
    captured_raw: list[bytes] = []
    captured_inputs: list[dict[str, str]] = []

    class CapturingRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            res = super().__call__(args, cwd, timeout)
            if "scan" in args:
                out_file = Path(
                    next(
                        x.split("=", 1)[1]
                        for x in args
                        if x.startswith("--output-file=")
                    )
                )
                captured_raw.append(out_file.read_bytes())
                lock_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--lockfile=")
                )
                captured_inputs.append({lock_arg: "pypi"})
            return res

    rep2, san2, _ = run(project, CapturingRunner(native(), code=0), mode="enforce")
    out2 = tmp_path / "bundle-clean"
    security.write_scan_bundle(out2, rep2, san2, invocation_id="inv-osv-002")
    verified_raw = security.read_scan_bundle(
        out2,
        expected_lock_sha256=rep2["lock_sha256"],
        raw_native_bytes=captured_raw[0],
        source_inputs=captured_inputs[0],
        expected_pypi={("idna", "3.11")},
        require_manifest=True,
    )
    assert verified_raw.raw_native_verified is True
    assert verified_raw.limitations == ()
    assert verified_raw.raw_observation is not None
    assert verified_raw.raw_observation.dependencies_scanned == 1

    # Forging gate exit_code=0 on enforce+failed report is rejected at write AND read.
    bad_dir = tmp_path / "bundle-forged"
    forged_report = json.loads(json.dumps(report))
    forged_report["gate"]["exit_code"] = 0
    with pytest.raises(security.SecurityError) as write_gate_err:
        security.write_scan_bundle(bad_dir, forged_report, sanitized)
    assert write_gate_err.value.category == "bundle_gate_inconsistent"
    # Tampering report.json on disk after a valid write is also rejected on read.
    security.write_scan_bundle(bad_dir, report, sanitized, write_manifest=False)
    (bad_dir / "report.json").write_text(
        json.dumps(forged_report, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(security.SecurityError) as gate_err:
        security.read_scan_bundle(bad_dir)
    assert gate_err.value.category == "bundle_gate_inconsistent"


def test_s2_no_third_party_deps_bundle_roundtrip_and_forged_not_applicable_rejected(
    project, tmp_path
):
    (project / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "sample"\nversion = "0.1.0"\nsource = { virtual = "." }\n',
        encoding="utf-8",
    )
    rep, san, fake = run(project, mode="enforce")
    assert rep["status"] == "not_applicable"
    assert rep["dependencies_scanned"] == 0
    assert rep["scanner"]["status"] == "not_applicable"
    assert len(fake.calls) == 1
    out = tmp_path / "empty-bundle"
    security.write_scan_bundle(out, rep, san)
    verified = security.read_scan_bundle(out, require_manifest=True)
    assert verified.scanner_projection_kind == "unavailable"
    assert verified.limitations == ("scanner_output_unavailable",)

    # Forging not_applicable with nonzero dependencies is rejected at write AND read.
    forged = json.loads(json.dumps(rep))
    forged["dependencies_scanned"] = 3
    bad = tmp_path / "forged-na"
    with pytest.raises(security.SecurityError) as write_na_err:
        security.write_scan_bundle(bad, forged, san)
    assert write_na_err.value.category == "bundle_report_inconsistent"
    security.write_scan_bundle(bad, rep, san, write_manifest=False)
    (bad / "report.json").write_text(
        json.dumps(forged, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(security.SecurityError) as na_err:
        security.read_scan_bundle(bad)
    assert na_err.value.category == "bundle_report_inconsistent"


def test_s2_real_osv_binary_prepare_and_version_verify():
    osv_bin = os.environ.get("OSV_SCANNER_BIN") or shutil.which("osv-scanner")
    if not osv_bin:
        pytest.skip("osv-scanner binary not installed on PATH")
    resolved_key = security._resolve_platform_key()
    if resolved_key is None:
        pytest.skip("unsupported platform for pinned OSV binary")
    expected_sha = security.SCANNER_ASSETS[resolved_key][1]
    if hashlib.sha256(Path(osv_bin).read_bytes()).hexdigest() != expected_sha:
        pytest.skip("installed osv-scanner binary does not match pinned 2.6.0 digest")
    prepared = security.prepare_scanner_asset(scanner=osv_bin, verify_version=True)
    assert prepared.version == security.SCANNER_VERSION
    assert prepared.executable_sha256 == expected_sha
    assert prepared.admission_verified is False

    # Contradictory/malformed S1 admission decisions block real OSV version probe with 0 launches.
    for bad in (
        {"decision": "deny", "allowed": True, "reason": "contradiction"},
        {"decision": "allow", "allowed": "false"},
        {"decision": "unknown", "allowed": True},
        {"allowed": True},
    ):
        with pytest.raises(security.SecurityError) as bad_err:
            security.prepare_scanner_asset(
                scanner=osv_bin,
                verify_version=True,
                admission_fn=lambda tool, access, ver, _b=bad, **_kw: _b,
            )
        assert bad_err.value.category == "policy_admission_invalid"

    admitted = security.prepare_scanner_asset(
        scanner=osv_bin,
        verify_version=True,
        admission_fn=lambda tool, access, ver, **_kw: {
            "decision": "allow",
            "allowed": True,
            "reason": "matched_allow",
        },
    )
    assert admitted.executable_sha256 == expected_sha


def test_s2_release_evidence_reader_consumes_read_scan_bundle_and_rejects_tamper(
    project, tmp_path
):
    from engineering_ci.release import evidence as release_evidence

    rep, san, _ = run(project, FakeRunner(native(), code=0), mode="enforce")
    ev_dir = tmp_path / "release-ev"
    sec_dir = ev_dir / "security"
    security.write_scan_bundle(sec_dir, rep, san, invocation_id="rel-osv-1")

    # Minimal valid pytest & core fixtures so read_release_inputs exercises security bundle path.
    pytest_dir = ev_dir / "pytest"
    pytest_dir.mkdir(parents=True)
    (pytest_dir / "exit-code.txt").write_text("0\n", encoding="utf-8")
    (pytest_dir / "fixture-invocations.txt").write_text("1\n", encoding="utf-8")
    (pytest_dir / "summary.md").write_text("# ok\n", encoding="utf-8")
    junit = '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0"><testcase classname="t" name="ok"/></testsuite></testsuites>'
    (pytest_dir / "junit.xml").write_text(junit, encoding="utf-8")
    (pytest_dir / "report.json").write_text(
        json.dumps(
            {
                "report_available": True,
                "status": "passed",
                "counts": {
                    "tests": 1,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "passed": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    core_dir = ev_dir / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "core-junit.xml").write_text(junit, encoding="utf-8")
    (core_dir / "core-coverage.json").write_text(
        json.dumps({"files": {"src/a.py": {}}}), encoding="utf-8"
    )
    (core_dir / "core-coverage.xml").write_text("<coverage/>", encoding="utf-8")

    verified = release_evidence.read_release_inputs(
        ev_dir, lock_sha256=rep["lock_sha256"]
    )
    assert verified.security_report["status"] == "passed"
    assert "security/diagnostics.json" in verified.file_digests

    # Tampering diagnostics.json inside the security bundle fails read_release_inputs closed.
    (sec_dir / "diagnostics.json").write_text(
        '{"categories":["tampered"]}\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="bundle_member_digest_mismatch"):
        release_evidence.read_release_inputs(ev_dir, lock_sha256=rep["lock_sha256"])


def _make_release_evidence_dir(
    tmp_path: Path, project: Path, *, mode: str = "enforce", fake=None
):
    rep, obs = security.scan_and_observe(
        project,
        mode=mode,
        runner=fake or FakeRunner(native(), code=0),
        now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )
    ev_dir = tmp_path / "release-ev"
    sec_dir = ev_dir / "security"
    security.write_scan_bundle(sec_dir, rep, observation=obs, invocation_id="rel-osv-1")

    pytest_dir = ev_dir / "pytest"
    pytest_dir.mkdir(parents=True)
    (pytest_dir / "exit-code.txt").write_text("0\n", encoding="utf-8")
    (pytest_dir / "fixture-invocations.txt").write_text("1\n", encoding="utf-8")
    (pytest_dir / "summary.md").write_text("# ok\n", encoding="utf-8")
    junit = '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0"><testcase classname="t" name="ok"/></testsuite></testsuites>'
    (pytest_dir / "junit.xml").write_text(junit, encoding="utf-8")
    (pytest_dir / "report.json").write_text(
        json.dumps(
            {
                "report_available": True,
                "status": "passed",
                "counts": {
                    "tests": 1,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "passed": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    core_dir = ev_dir / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "core-junit.xml").write_text(junit, encoding="utf-8")
    (core_dir / "core-coverage.json").write_text(
        json.dumps({"files": {"src/a.py": {}}}), encoding="utf-8"
    )
    (core_dir / "core-coverage.xml").write_text("<coverage/>", encoding="utf-8")
    return ev_dir, sec_dir, rep


def test_s2_partial_release_bundle_rejects_every_missing_member_and_combination(
    project, tmp_path
):
    from engineering_ci.release import evidence as release_evidence

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        ev_dir, sec_dir, rep = _make_release_evidence_dir(tmp_path, project)

    # Complete and consistent bundle passes both strict reader and Release.
    verified_bundle = security.read_scan_bundle(
        sec_dir, expected_lock_sha256=rep["lock_sha256"], require_manifest=True
    )
    assert verified_bundle.report["status"] == "passed"
    rel_ok = release_evidence.require_evidence(ev_dir, lock_sha256=rep["lock_sha256"])
    assert rel_ok.security_report["status"] == "passed"

    # Removing any single required member or manifest fails BOTH strict reader and Release.
    for missing_file, expected_err in (
        ("scanner.json", "bundle_member_missing"),
        ("diagnostics.json", "bundle_member_missing"),
        ("summary.md", "bundle_member_missing"),
        ("bundle-manifest.json", "bundle_manifest_missing"),
    ):
        target = sec_dir / missing_file
        saved = target.read_bytes()
        target.unlink()
        try:
            with pytest.raises(security.SecurityError) as bundle_err:
                security.read_scan_bundle(
                    sec_dir,
                    expected_lock_sha256=rep["lock_sha256"],
                    require_manifest=True,
                )
            assert bundle_err.value.category == expected_err
            with pytest.raises(ValueError, match=expected_err):
                release_evidence.require_evidence(
                    ev_dir, lock_sha256=rep["lock_sha256"]
                )
        finally:
            target.write_bytes(saved)

    # Tampered diagnostics.json combined with deleted summary.md MUST STILL be rejected.
    orig_diag = (sec_dir / "diagnostics.json").read_bytes()
    orig_sum = (sec_dir / "summary.md").read_bytes()
    (sec_dir / "diagnostics.json").write_text(
        '{"categories":["tampered"]}\n', encoding="utf-8"
    )
    (sec_dir / "summary.md").unlink()
    try:
        with pytest.raises(security.SecurityError):
            security.read_scan_bundle(
                sec_dir,
                expected_lock_sha256=rep["lock_sha256"],
                require_manifest=True,
            )
        with pytest.raises(ValueError):
            release_evidence.require_evidence(ev_dir, lock_sha256=rep["lock_sha256"])
    finally:
        (sec_dir / "diagnostics.json").write_bytes(orig_diag)
        (sec_dir / "summary.md").write_bytes(orig_sum)

    # Explicit legacy single-report format remains supported only when explicitly chosen.
    for extra in (
        "scanner.json",
        "diagnostics.json",
        "summary.md",
        "bundle-manifest.json",
    ):
        (sec_dir / extra).unlink()
    with pytest.raises(ValueError, match="bundle_member_missing"):
        release_evidence.require_evidence(ev_dir, lock_sha256=rep["lock_sha256"])
    legacy_ok = release_evidence.require_evidence(
        ev_dir,
        lock_sha256=rep["lock_sha256"],
        security_evidence_format="legacy_report_only",
    )
    assert legacy_ok.security_report["status"] == "passed"


def test_s2_projection_binding_rejects_cross_run_report_and_projection_mix(
    project, tmp_path
):
    from engineering_ci.release import evidence as release_evidence

    captured_raw: list[bytes] = []
    captured_inputs: list[dict[str, str]] = []

    class CapturingRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            res = super().__call__(args, cwd, timeout)
            if "scan" in args:
                out_file = Path(
                    next(
                        x.split("=", 1)[1]
                        for x in args
                        if x.startswith("--output-file=")
                    )
                )
                captured_raw.append(out_file.read_bytes())
                lock_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--lockfile=")
                )
                captured_inputs.append({lock_arg: "pypi"})
            return res

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep_pass, obs_pass = security.scan_and_observe(
            project,
            mode="enforce",
            runner=CapturingRunner(native(), code=0),
            now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
        )
        _rep_fail, obs_fail = security.scan_and_observe(
            project,
            mode="enforce",
            runner=FakeRunner(native("CVE-2026-99999"), code=1),
            now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
        )
    assert obs_pass is not None and obs_fail is not None

    # 1. Same-run observation roundtrip succeeds with and without authentic raw bytes.
    good_dir = tmp_path / "good"
    security.write_scan_bundle(
        good_dir, rep_pass, observation=obs_pass, invocation_id="inv-good"
    )
    v_proj = security.read_scan_bundle(
        good_dir, expected_lock_sha256=rep_pass["lock_sha256"], require_manifest=True
    )
    assert v_proj.raw_native_verified is False
    v_raw = security.read_scan_bundle(
        good_dir,
        expected_lock_sha256=rep_pass["lock_sha256"],
        raw_native_bytes=captured_raw[0],
        source_inputs=captured_inputs[0],
        expected_pypi={("idna", "3.11")},
        require_manifest=True,
    )
    assert v_raw.raw_native_verified is True

    # 2. Writer itself rejects passing passed report together with failed projection.
    with pytest.raises(security.SecurityError) as write_err:
        security.write_scan_bundle(
            tmp_path / "mix-write", rep_pass, obs_fail.sanitized_projection
        )
    assert write_err.value.category == "bundle_projection_mismatch"
    with pytest.raises(security.SecurityError) as obs_err:
        security.write_scan_bundle(tmp_path / "mix-obs", rep_pass, observation=obs_fail)
    assert obs_err.value.category == "bundle_projection_mismatch"

    # 3. Hand-crafted mixed bundle on disk with re-signed manifest is rejected by BOTH
    #    read_scan_bundle (with or without authentic Run A raw bytes) AND Release!
    ev_dir = tmp_path / "crafted-rel"
    sec_dir = ev_dir / "security"
    security.write_scan_bundle(
        sec_dir, rep_pass, observation=obs_pass, invocation_id="inv-mix"
    )
    mixed_proj_bytes = (
        (json.dumps(obs_fail.sanitized_projection, indent=2) + "\n")
        .replace("\n", os.linesep)
        .encode("utf-8")
    )
    (sec_dir / "scanner.json").write_bytes(mixed_proj_bytes)
    manifest = json.loads((sec_dir / "bundle-manifest.json").read_text("utf-8"))
    manifest["members"]["scanner.json"] = {
        "sha256": hashlib.sha256(mixed_proj_bytes).hexdigest(),
        "size": len(mixed_proj_bytes),
    }
    manifest["scanner_projection_sha256"] = security._canonical_json_sha256(
        obs_fail.sanitized_projection
    )
    (sec_dir / "bundle-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    with pytest.raises(security.SecurityError) as read_mix_err:
        security.read_scan_bundle(
            sec_dir,
            expected_lock_sha256=rep_pass["lock_sha256"],
            require_manifest=True,
        )
    assert read_mix_err.value.category == "bundle_projection_mismatch"

    with pytest.raises(security.SecurityError) as raw_mix_err:
        security.read_scan_bundle(
            sec_dir,
            expected_lock_sha256=rep_pass["lock_sha256"],
            raw_native_bytes=captured_raw[0],
            source_inputs=captured_inputs[0],
            expected_pypi={("idna", "3.11")},
            require_manifest=True,
        )
    assert raw_mix_err.value.category in {
        "bundle_projection_mismatch",
        "bundle_raw_projection_mismatch",
    }

    # Even if optional projection/package digest fields are stripped from report.json,
    # both semantic check and recomputed raw projection reject the forged mix.
    stripped = json.loads((sec_dir / "report.json").read_text("utf-8"))
    stripped["scanner"].pop("sanitized_projection_sha256", None)
    stripped["scanner"].pop("package_identities_sha256", None)
    stripped["scanner"].pop("groups", None)
    stripped_bytes = (
        (json.dumps(stripped, indent=2) + "\n")
        .replace("\n", os.linesep)
        .encode("utf-8")
    )
    (sec_dir / "report.json").write_bytes(stripped_bytes)
    diag = json.loads((sec_dir / "diagnostics.json").read_text("utf-8"))
    diag["scanner"] = stripped["scanner"]
    diag_bytes = (
        (json.dumps(diag, indent=2) + "\n").replace("\n", os.linesep).encode("utf-8")
    )
    (sec_dir / "diagnostics.json").write_bytes(diag_bytes)
    manifest["members"]["report.json"] = {
        "sha256": hashlib.sha256(stripped_bytes).hexdigest(),
        "size": len(stripped_bytes),
    }
    manifest["members"]["diagnostics.json"] = {
        "sha256": hashlib.sha256(diag_bytes).hexdigest(),
        "size": len(diag_bytes),
    }
    (sec_dir / "bundle-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(security.SecurityError):
        security.read_scan_bundle(
            sec_dir,
            expected_lock_sha256=rep_pass["lock_sha256"],
            raw_native_bytes=captured_raw[0],
            source_inputs=captured_inputs[0],
            expected_pypi={("idna", "3.11")},
            require_manifest=True,
        )

    # Release evidence reader also rejects the mixed bundle.
    pytest_dir = ev_dir / "pytest"
    pytest_dir.mkdir(parents=True)
    junit = '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0"><testcase classname="t" name="ok"/></testsuite></testsuites>'
    (pytest_dir / "exit-code.txt").write_text("0\n", encoding="utf-8")
    (pytest_dir / "fixture-invocations.txt").write_text("1\n", encoding="utf-8")
    (pytest_dir / "summary.md").write_text("# ok\n", encoding="utf-8")
    (pytest_dir / "junit.xml").write_text(junit, encoding="utf-8")
    (pytest_dir / "report.json").write_text(
        json.dumps(
            {
                "report_available": True,
                "status": "passed",
                "counts": {
                    "tests": 1,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "passed": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    core_dir = ev_dir / "core"
    core_dir.mkdir(parents=True)
    (core_dir / "core-junit.xml").write_text(junit, encoding="utf-8")
    (core_dir / "core-coverage.json").write_text(
        json.dumps({"files": {"src/a.py": {}}}), encoding="utf-8"
    )
    (core_dir / "core-coverage.xml").write_text("<coverage/>", encoding="utf-8")
    with pytest.raises(
        ValueError, match="bundle_projection_(?:binding_missing|mismatch)"
    ):
        release_evidence.require_evidence(ev_dir, lock_sha256=rep_pass["lock_sha256"])


@pytest.mark.parametrize(
    "bad_decision,expected_diag",
    [
        (
            {"decision": "deny", "allowed": False, "reason": "matched_deny"},
            "matched_deny",
        ),
        (
            {"decision": "deny", "allowed": True, "reason": "contradiction"},
            "policy_admission_invalid",
        ),
        (
            {"decision": "unknown", "allowed": True, "reason": "unknown_allow"},
            "policy_admission_invalid",
        ),
        ({"decision": "allow", "allowed": "false"}, "policy_admission_invalid"),
        ({"decision": "allow", "allowed": 1}, "policy_admission_invalid"),
        ({"allowed": True}, "policy_admission_invalid"),
        ({"decision": "allow"}, "policy_admission_invalid"),
        ({"decision": ["deny"], "allowed": False}, "policy_admission_invalid"),
        (
            {"decision": {"verdict": "deny"}, "allowed": False},
            "policy_admission_invalid",
        ),
        ({"decision": ["allow"], "allowed": True}, "policy_admission_invalid"),
        ({"decision": 123, "allowed": False}, "policy_admission_invalid"),
    ],
)
def test_s1_osv_admission_requires_exact_allow_and_bool_true(
    project, tmp_path, bad_decision, expected_diag
):
    report, _, fake = run(
        project,
        admission_fn=lambda tool, access, ver, **_kw: bad_decision,
    )
    assert report["status"] == "error"
    assert report["diagnostics"] == [expected_diag]
    assert fake.calls == []

    # prepare_scanner_asset also raises SecurityError (never TypeError) on unhashable decision types.
    fake_bin = tmp_path / "osv-fake"
    raw_bin = b"fake-osv-bin"
    fake_bin.write_bytes(raw_bin)
    key = security._resolve_platform_key()
    assert key is not None
    with patch.dict(
        security.SCANNER_ASSETS,
        {key: (fake_bin.name, hashlib.sha256(raw_bin).hexdigest())},
        clear=False,
    ):
        prep_calls: list[list[str]] = []
        with pytest.raises(security.SecurityError) as prep_err:
            security.prepare_scanner_asset(
                scanner=fake_bin,
                verify_version=True,
                runner=lambda argv, cwd, timeout: (
                    prep_calls.append(list(argv)),
                    subprocess.CompletedProcess(
                        argv,
                        0,
                        f"osv-scanner version: {security.SCANNER_VERSION}\n",
                        "",
                    ),
                )[1],
                admission_fn=lambda tool, access, ver, **_kw: bad_decision,
            )
        assert prep_err.value.category == expected_diag
        assert prep_calls == []

    # Valid allow + True executes normally.
    ok_report, _, ok_fake = run(
        project,
        admission_fn=lambda tool, access, ver, **_kw: {
            "decision": "allow",
            "allowed": True,
            "reason": "matched_allow",
        },
    )
    assert ok_report["status"] == "passed"
    assert len(ok_fake.calls) == 3


def test_s2_bound_scanner_recheck_blocks_midflight_binary_swap(project, tmp_path):
    fake_bin = tmp_path / "osv-scanner-pinned"
    orig_bytes = b"pinned-osv-scanner-2.6.0-bytes"
    fake_bin.write_bytes(orig_bytes)
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    key = security._resolve_platform_key()
    assert key is not None

    # 1. Unchanged binary executes both --version and scan source, binding sha to admission.
    seen_shas: list[str | None] = []
    with patch.dict(
        security.SCANNER_ASSETS, {key: (fake_bin.name, orig_sha)}, clear=False
    ):
        ok_fake = FakeRunner()
        ok_report, _ = security.scan(
            project,
            mode="enforce",
            scanner=fake_bin,
            runner=ok_fake,
            now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
            admission_fn=lambda tool, access, ver, **kw: (
                seen_shas.append(kw.get("launch_executable_sha256")),
                {"decision": "allow", "allowed": True, "reason": "ok"},
            )[1],
        )
    assert ok_report["status"] == "passed"
    assert seen_shas == [None, orig_sha, orig_sha]
    assert len(ok_fake.calls) == 3

    # 2. Mutating binary bytes AFTER --version blocks scan source with zero scan launch.
    class SwapAfterVersionRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            res = super().__call__(args, cwd, timeout)
            if "--version" in args:
                fake_bin.write_bytes(b"replaced-osv-binary-bytes")
            return res

    fake_bin.write_bytes(orig_bytes)
    with patch.dict(
        security.SCANNER_ASSETS, {key: (fake_bin.name, orig_sha)}, clear=False
    ):
        swap_runner = SwapAfterVersionRunner()
        swap_report, _ = security.scan(
            project,
            mode="enforce",
            scanner=fake_bin,
            runner=swap_runner,
            now=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
        )
    assert swap_report["status"] == "error"
    assert swap_report["diagnostics"] == ["scanner_integrity_error"]
    assert not any("scan" in call for call in swap_runner.calls)


def test_s2_config_bytes_hash_matches_on_disk_toml_across_defaults_exceptions_and_chinese(
    project, tmp_path
):
    captured_configs: list[bytes] = []
    captured_locks: list[bytes] = []

    class CaptureConfigRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            if "scan" in args:
                cfg_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--config=")
                )
                captured_configs.append(Path(cfg_arg).read_bytes())
                lock_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--lockfile=")
                )
                captured_locks.append(Path(lock_arg).read_bytes())
            return super().__call__(args, cwd, timeout)

    # 1. Default config (no exceptions file).
    rep_def, _, _ = run(project, CaptureConfigRunner())
    assert rep_def["status"] == "passed"
    assert b"\r\n" not in captured_configs[-1]
    assert (
        hashlib.sha256(captured_configs[-1]).hexdigest()
        == rep_def["input_digests"]["native_exceptions_config_sha256"]
    )
    assert (
        hashlib.sha256(captured_locks[-1]).hexdigest()
        == rep_def["input_digests"]["scanner_lock_sha256"]
    )

    # 2. Active finite exception with ASCII reason.
    exc_ascii = tmp_path / "exc-ascii.toml"
    exc_ascii.write_text(
        '[[IgnoredVulns]]\nid = "CVE-2026-12345"\nreason = "Waiting for upstream fix"\nignoreUntil = 2027-07-01T00:00:00Z\n',
        encoding="utf-8",
    )
    rep_ascii, _, _ = run(project, CaptureConfigRunner(), exceptions=exc_ascii)
    assert rep_ascii["status"] == "passed"
    assert b"\r\n" not in captured_configs[-1]
    assert b"Waiting for upstream fix" in captured_configs[-1]
    assert (
        hashlib.sha256(captured_configs[-1]).hexdigest()
        == rep_ascii["input_digests"]["native_exceptions_config_sha256"]
    )

    # 3. Active finite exception with Chinese UTF-8 reason.
    exc_zh = tmp_path / "exc-zh.toml"
    exc_zh.write_text(
        '[[IgnoredVulns]]\nid = "CVE-2026-12345"\nreason = "等待上游发布修复版本"\nignoreUntil = 2027-07-01T00:00:00Z\n',
        encoding="utf-8",
    )
    rep_zh, _, _ = run(project, CaptureConfigRunner(), exceptions=exc_zh)
    assert rep_zh["status"] == "passed"
    assert b"\r\n" not in captured_configs[-1]
    assert "等待上游发布修复版本".encode() in captured_configs[-1]
    assert (
        hashlib.sha256(captured_configs[-1]).hexdigest()
        == rep_zh["input_digests"]["native_exceptions_config_sha256"]
    )


def test_s2_current_bundle_rejects_stripped_bindings_conflicting_manifest_and_unknown_rule_version(
    project, tmp_path
):
    from engineering_ci.release import evidence as release_evidence

    # Build two distinct PASSED scans with same package count (1) but different package identities.
    other_proj = tmp_path / "other-proj"
    other_proj.mkdir()
    (other_proj / "pyproject.toml").write_text(
        '[project]\nname="sample"\nversion="0.1.0"\n', encoding="utf-8"
    )
    (other_proj / "uv.lock").write_text(
        LOCK.replace('name = "idna"', 'name = "otherfixture"').replace(
            'version = "3.11"', 'version = "2.0.0"'
        ),
        encoding="utf-8",
    )

    class OtherFakeRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            if "scan" in args:
                out = Path(
                    next(
                        x.split("=", 1)[1]
                        for x in args
                        if x.startswith("--output-file=")
                    )
                )
                lock_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--lockfile=")
                )
                payload = {
                    "results": [
                        {
                            "source": {"path": lock_arg, "type": "lockfile"},
                            "packages": [
                                {
                                    "package": {
                                        "ecosystem": "PyPI",
                                        "name": "otherfixture",
                                        "version": "2.0.0",
                                    },
                                    "vulnerabilities": [],
                                }
                            ],
                        }
                    ]
                }
                out.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            return super().__call__(args, cwd, timeout)

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep_idna, obs_idna = security.scan_and_observe(
            project, mode="enforce", runner=FakeRunner(native(), code=0), now=NOW
        )
        _rep_other, obs_other = security.scan_and_observe(
            other_proj, mode="enforce", runner=OtherFakeRunner(), now=NOW
        )
    assert obs_idna is not None and obs_other is not None

    # 1. Keeping binding digests -> different package rejected.
    with pytest.raises(security.SecurityError) as diff_err:
        security.write_scan_bundle(
            tmp_path / "diff-pkg", rep_idna, obs_other.sanitized_projection
        )
    assert diff_err.value.category == "bundle_projection_mismatch"

    # 2. Stripping package_identities_sha256 & sanitized_projection_sha256 from current report
    #    is rejected by writer, strict reader, AND Release!
    stripped_report = json.loads(json.dumps(rep_idna))
    stripped_report["scanner"].pop("package_identities_sha256", None)
    stripped_report["scanner"].pop("sanitized_projection_sha256", None)
    with pytest.raises(security.SecurityError) as strip_w_err:
        security.write_scan_bundle(
            tmp_path / "strip-w", stripped_report, obs_other.sanitized_projection
        )
    assert strip_w_err.value.category == "bundle_projection_binding_missing"

    # Build full release evidence dir with valid idna bundle, then mutate security dir.
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        ev_dir, sec_dir, _ = _make_release_evidence_dir(tmp_path, project)

    def _rewrite_bundle(rep_doc, proj_doc, manifest_override=None):
        diag_doc = {
            "categories": rep_doc["diagnostics"],
            "integrity": rep_doc["integrity"],
            "scanner": rep_doc["scanner"],
            "timings": rep_doc["timings"],
        }
        files = {
            "report.json": json.dumps(rep_doc, indent=2),
            "summary.md": security.summary(rep_doc),
            "diagnostics.json": json.dumps(diag_doc, indent=2),
            "scanner.json": json.dumps(proj_doc, indent=2),
        }
        members = {}
        for name, content in files.items():
            raw = (content + "\n").replace("\n", os.linesep).encode("utf-8")
            (sec_dir / name).write_bytes(raw)
            members[name] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
        man = {
            "schema_version": security.BUNDLE_MANIFEST_SCHEMA_VERSION,
            "kind": security.BUNDLE_MANIFEST_KIND,
            "invocation_id": "rel-osv-1",
            "delivery_status": "complete",
            "scanner_projection_kind": "sanitized_projection",
            "scanner_projection_sha256": security._canonical_json_sha256(proj_doc),
            "projection_rule_version": security.PROJECTION_RULE_VERSION,
            "raw_scanner_sha256": rep_doc["scanner"].get("raw_output_sha256"),
            "members": members,
        }
        if manifest_override:
            man.update(manifest_override)
        (sec_dir / "bundle-manifest.json").write_text(
            json.dumps(man, indent=2) + "\n", encoding="utf-8"
        )

    # 2b. Stripped report + otherfixture projection on disk -> rejected by strict reader & Release.
    _rewrite_bundle(stripped_report, obs_other.sanitized_projection)
    with pytest.raises(security.SecurityError) as strip_r_err:
        security.read_scan_bundle(
            sec_dir, expected_lock_sha256=rep_idna["lock_sha256"], require_manifest=True
        )
    assert strip_r_err.value.category == "bundle_projection_binding_missing"
    with pytest.raises(ValueError, match="bundle_projection_binding_missing"):
        release_evidence.require_evidence(ev_dir, lock_sha256=rep_idna["lock_sha256"])

    # 3. Conflicting manifest raw_scanner_sha256 (even without raw_native_bytes!) -> rejected.
    _rewrite_bundle(
        rep_idna,
        obs_idna.sanitized_projection,
        manifest_override={"raw_scanner_sha256": "0" * 64},
    )
    with pytest.raises(security.SecurityError) as raw_conflict_err:
        security.read_scan_bundle(
            sec_dir, expected_lock_sha256=rep_idna["lock_sha256"], require_manifest=True
        )
    assert raw_conflict_err.value.category == "bundle_raw_digest_mismatch"
    with pytest.raises(ValueError, match="bundle_raw_digest_mismatch"):
        release_evidence.require_evidence(ev_dir, lock_sha256=rep_idna["lock_sha256"])

    # 4. Unknown projection_rule_version in manifest -> rejected by strict reader & Release.
    for bad_ver in (99, True, "1"):
        _rewrite_bundle(
            rep_idna,
            obs_idna.sanitized_projection,
            manifest_override={"projection_rule_version": bad_ver},
        )
        with pytest.raises(security.SecurityError) as ver_err:
            security.read_scan_bundle(
                sec_dir,
                expected_lock_sha256=rep_idna["lock_sha256"],
                require_manifest=True,
            )
        assert ver_err.value.category == "bundle_projection_rule_unsupported"
        with pytest.raises(ValueError, match="bundle_projection_rule_unsupported"):
            release_evidence.require_evidence(
                ev_dir, lock_sha256=rep_idna["lock_sha256"]
            )

    # 5. Explicit legacy_v1 4-file bundle without S2 digest fields remains valid when explicitly chosen.
    legacy_dir = tmp_path / "legacy-v1-bundle"
    legacy_report = json.loads(json.dumps(rep_idna))
    for field_name in (
        "groups",
        "raw_output_sha256",
        "package_identities_sha256",
        "sanitized_projection_sha256",
        "sanitized_projection_rule_version",
    ):
        legacy_report["scanner"].pop(field_name, None)
    security.write_bundle(legacy_dir, legacy_report, obs_idna.sanitized_projection)
    with pytest.raises(security.SecurityError) as cur_rej:
        security.read_scan_bundle(legacy_dir)
    assert cur_rej.value.category == "bundle_projection_binding_missing"
    legacy_ok = security.read_scan_bundle(legacy_dir, bundle_format="legacy_v1")
    assert legacy_ok.report["status"] == "passed"


def test_s2_default_cache_path_uses_prepared_asset_and_blocks_post_prep_tamper(
    project, tmp_path
):
    key = security._resolve_platform_key()
    assert key is not None
    asset_name = f"osv-cache-test-{os.getpid()}"
    orig_bytes = b"pinned-cached-osv-2.6.0-binary"
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    cache_dir = tmp_path / "osv-cache"
    cache_dir.mkdir()
    cached_bin = cache_dir / asset_name
    cached_bin.write_bytes(orig_bytes)

    with patch.dict(
        security.SCANNER_ASSETS, {key: (asset_name, orig_sha)}, clear=False
    ):
        # 1. Normal cache: passes with matching artifact_sha256 and executable_sha256.
        ok_fake = FakeRunner()
        ok_rep, _ = security.scan(
            project, mode="enforce", cache=cache_dir, runner=ok_fake, now=NOW
        )
        assert ok_rep["status"] == "passed"
        assert ok_rep["scanner_binary_cache_hit"] is True
        assert ok_rep["scanner"]["artifact_sha256"] == orig_sha
        assert ok_rep["scanner"]["executable_sha256"] == orig_sha
        assert len(ok_fake.calls) == 3

        # 2. Mutating cached binary AFTER prepare_scanner_asset returns and BEFORE --version
        #    blocks --version AND scan source (0 scanner launches).
        real_prep = security.prepare_scanner_asset

        def prep_then_mutate(**kwargs):
            asset = real_prep(**kwargs)
            Path(asset.executable_path).write_bytes(b"swapped-after-cache-prep")
            return asset

        cached_bin.write_bytes(orig_bytes)
        tamper_fake = FakeRunner()
        with patch.object(
            security, "prepare_scanner_asset", side_effect=prep_then_mutate
        ):
            tamper_rep, _ = security.scan(
                project, mode="enforce", cache=cache_dir, runner=tamper_fake, now=NOW
            )
        assert tamper_rep["status"] == "error"
        assert tamper_rep["diagnostics"] == ["scanner_integrity_error"]
        assert not any(
            "--version" in call or "scan" in call for call in tamper_fake.calls
        )

        # 3. Mutating cached binary AFTER --version blocks scan source (0 scan launches).
        cached_bin.write_bytes(orig_bytes)

        class SwapAfterVer(FakeRunner):
            def __call__(self, args, cwd, timeout):
                res = super().__call__(args, cwd, timeout)
                if "--version" in args:
                    cached_bin.write_bytes(b"swapped-after-version")
                return res

        swap_ver_fake = SwapAfterVer()
        swap_ver_rep, _ = security.scan(
            project, mode="enforce", cache=cache_dir, runner=swap_ver_fake, now=NOW
        )
        assert swap_ver_rep["status"] == "error"
        assert swap_ver_rep["diagnostics"] == ["scanner_integrity_error"]
        assert not any("scan" in call for call in swap_ver_fake.calls)

        # 4. Explicit PreparedScannerAsset mutated after prepare is blocked before --version.
        cached_bin.write_bytes(orig_bytes)
        prepared = security.prepare_scanner_asset(cache=cache_dir)
        cached_bin.write_bytes(b"swapped-prepared-asset")
        prep_asset_fake = FakeRunner()
        prep_asset_rep, _ = security.scan(
            project, mode="enforce", scanner=prepared, runner=prep_asset_fake, now=NOW
        )
        assert prep_asset_rep["status"] == "error"
        assert prep_asset_rep["diagnostics"] == ["scanner_integrity_error"]
        assert not any(
            "--version" in call or "scan" in call for call in prep_asset_fake.calls
        )


def _write_tampered_bundle_with_valid_manifest(
    sec_dir: Path,
    rep_doc: dict,
    proj_doc: dict,
    *,
    projection_kind: str = "sanitized_projection",
    package_identities_sha256: str | None = None,
    manifest_override: dict | None = None,
) -> None:
    sec_dir.mkdir(parents=True, exist_ok=True)
    diag_doc = {
        "categories": rep_doc["diagnostics"],
        "integrity": rep_doc["integrity"],
        "scanner": rep_doc["scanner"],
        "timings": rep_doc["timings"],
    }
    files = {
        "report.json": json.dumps(rep_doc, indent=2),
        "summary.md": security.summary(rep_doc),
        "diagnostics.json": json.dumps(diag_doc, indent=2),
        "scanner.json": json.dumps(proj_doc, indent=2),
    }
    members = {}
    for name, content in files.items():
        raw = (content + "\n").replace("\n", os.linesep).encode("utf-8")
        (sec_dir / name).write_bytes(raw)
        members[name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
        }
    man = {
        "schema_version": security.BUNDLE_MANIFEST_SCHEMA_VERSION,
        "kind": security.BUNDLE_MANIFEST_KIND,
        "invocation_id": "rel-osv-tamper",
        "delivery_status": "complete",
        "scanner_projection_kind": projection_kind,
        "scanner_projection_sha256": security._canonical_json_sha256(proj_doc),
        "package_identities_sha256": package_identities_sha256,
        "projection_rule_version": security.PROJECTION_RULE_VERSION,
        "raw_scanner_sha256": rep_doc["scanner"].get("raw_output_sha256"),
        "members": members,
    }
    if manifest_override:
        man.update(manifest_override)
    (sec_dir / "bundle-manifest.json").write_text(
        json.dumps(man, indent=2) + "\n", encoding="utf-8"
    )


def test_s2_release_lock_rejects_top_vs_internal_input_lock_conflict(tmp_path):
    from engineering_ci.release import evidence as release_evidence

    proj_a = tmp_path / "proj-a"
    proj_a.mkdir()
    (proj_a / "pyproject.toml").write_text(
        '[project]\nname = "a"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (proj_a / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "idna"\nversion = "3.11"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    proj_b = tmp_path / "proj-b"
    proj_b.mkdir()
    (proj_b / "pyproject.toml").write_text(
        '[project]\nname = "b"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (proj_b / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "otherfixture"\nversion = "1.0.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    proj_editable = tmp_path / "proj-editable"
    proj_editable.mkdir()
    (proj_editable / "pyproject.toml").write_text(
        '[project]\nname = "ed"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (proj_editable / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "ed"\nversion = "0.1.0"\n'
        'source = { editable = "." }\n'
        '[[package]]\nname = "idna"\nversion = "3.11"\n'
        'source = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )

    def _clean_native(pkg_name: str, pkg_ver: str) -> dict:
        return {
            "results": [
                {
                    "source": {"path": "uv.lock", "type": "lockfile"},
                    "packages": [
                        {
                            "package": {
                                "ecosystem": "PyPI",
                                "name": pkg_name,
                                "version": pkg_ver,
                            },
                            "vulnerabilities": [],
                        }
                    ],
                }
            ]
        }

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        ev_a, sec_a, rep_a = _make_release_evidence_dir(
            tmp_path / "ev-a",
            proj_a,
            fake=FakeRunner(_clean_native("idna", "3.11"), code=0),
        )
        ev_b, sec_b, _ = _make_release_evidence_dir(
            tmp_path / "ev-b",
            proj_b,
            fake=FakeRunner(_clean_native("otherfixture", "1.0.0"), code=0),
        )
        rep_b, obs_b = security.scan_and_observe(
            proj_b,
            mode="enforce",
            runner=FakeRunner(_clean_native("otherfixture", "1.0.0"), code=0),
            now=NOW,
        )
        assert obs_b is not None
        security.write_scan_bundle(
            sec_b, rep_b, observation=obs_b, invocation_id="rel-osv-b"
        )
        ev_e, sec_e, rep_e = _make_release_evidence_dir(
            tmp_path / "ev-e",
            proj_editable,
            fake=FakeRunner(_clean_native("idna", "3.11"), code=0),
        )

    # 1. Same-project positive cases pass strict reader & Release (including editable root
    #    where scanner_lock_sha256 intentionally differs from lock_sha256).
    assert (
        rep_e["input_digests"]["scanner_lock_sha256"]
        != rep_e["input_digests"]["lock_sha256"]
    )
    for ev_dir, sec_dir, proj_dir, rep_doc in (
        (ev_a, sec_a, proj_a, rep_a),
        (ev_b, sec_b, proj_b, rep_b),
        (ev_e, sec_e, proj_editable, rep_e),
    ):
        v = security.read_scan_bundle(
            sec_dir, expected_lock_sha256=rep_doc["lock_sha256"], require_manifest=True
        )
        assert v.report["status"] == "passed"
        rel = release_evidence.require_evidence(ev_dir, root=proj_dir)
        assert rel.security_report["status"] == "passed"

    # 2. Unmodified B bundle against A fails both strict reader and Release.
    with pytest.raises(security.SecurityError) as cross_err:
        security.read_scan_bundle(
            sec_b, expected_lock_sha256=rep_a["lock_sha256"], require_manifest=True
        )
    assert cross_err.value.category == "bundle_lock_digest_mismatch"
    with pytest.raises(ValueError, match="bundle_lock_digest_mismatch"):
        release_evidence.require_evidence(ev_b, root=proj_a)

    # 3. Rewriting ONLY B's top-level lock_sha256 to A while keeping B's input_digests.lock_sha256,
    #    observation & projection MUST be rejected at write, strict read, AND Release!
    forged_b = json.loads(json.dumps(rep_b))
    forged_b["lock_sha256"] = rep_a["lock_sha256"]
    assert forged_b["input_digests"]["lock_sha256"] == rep_b["lock_sha256"]
    with pytest.raises(security.SecurityError) as w_err:
        security.write_scan_bundle(
            tmp_path / "forged-write", forged_b, observation=obs_b
        )
    assert w_err.value.category == "bundle_lock_digest_mismatch"

    _write_tampered_bundle_with_valid_manifest(
        sec_b,
        forged_b,
        obs_b.sanitized_projection,
        package_identities_sha256=obs_b.package_identities_sha256,
    )
    with pytest.raises(security.SecurityError) as r_err:
        security.read_scan_bundle(
            sec_b, expected_lock_sha256=rep_a["lock_sha256"], require_manifest=True
        )
    assert r_err.value.category == "bundle_lock_digest_mismatch"
    with pytest.raises(ValueError, match="bundle_lock_digest_mismatch"):
        release_evidence.require_evidence(ev_b, root=proj_a)

    # 4. Stripping input_digests in current format is also rejected at write, read, AND Release.
    no_inner = json.loads(json.dumps(rep_a))
    no_inner.pop("input_digests")
    with pytest.raises(security.SecurityError) as w_no_inner:
        security.write_scan_bundle(
            tmp_path / "no-inner-write", no_inner, obs_b.sanitized_projection
        )
    assert w_no_inner.value.category == "bundle_lock_digest_mismatch"
    _write_tampered_bundle_with_valid_manifest(
        sec_b,
        no_inner,
        json.loads((sec_a / "scanner.json").read_text(encoding="utf-8")),
        package_identities_sha256=rep_a["scanner"]["package_identities_sha256"],
    )
    with pytest.raises(security.SecurityError) as r_no_inner:
        security.read_scan_bundle(
            sec_b, expected_lock_sha256=rep_a["lock_sha256"], require_manifest=True
        )
    assert r_no_inner.value.category == "bundle_lock_digest_mismatch"
    with pytest.raises(ValueError, match="bundle_lock_digest_mismatch"):
        release_evidence.require_evidence(ev_b, root=proj_a)


def test_s2_native_exit_rejects_integrity_and_scanner_exit_conflicts_and_non_int_types(
    project, tmp_path
):
    from engineering_ci.release import evidence as release_evidence

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        ev_dir, sec_dir, _ = _make_release_evidence_dir(tmp_path / "ev-ok", project)
        rep_ok, obs_ok = security.scan_and_observe(
            project, mode="enforce", runner=FakeRunner(native(), code=0), now=NOW
        )
        assert obs_ok is not None
        security.write_scan_bundle(
            sec_dir, rep_ok, observation=obs_ok, invocation_id="rel-osv-ok"
        )

    def _mutate(fn):
        copy = json.loads(json.dumps(rep_ok))
        fn(copy)
        return copy

    counterexamples = [
        (
            "integrity-exit-1",
            _mutate(lambda r: r["integrity"].__setitem__("exit_code", 1)),
        ),
        ("integrity-exit-deleted", _mutate(lambda r: r["integrity"].pop("exit_code"))),
        (
            "integrity-exit-none",
            _mutate(lambda r: r["integrity"].__setitem__("exit_code", None)),
        ),
        (
            "integrity-exit-false",
            _mutate(lambda r: r["integrity"].__setitem__("exit_code", False)),
        ),
        (
            "integrity-exit-float",
            _mutate(lambda r: r["integrity"].__setitem__("exit_code", 0.0)),
        ),
        (
            "scanner-exit-false",
            _mutate(lambda r: r["scanner"].__setitem__("exit_code", False)),
        ),
        (
            "scanner-exit-float",
            _mutate(lambda r: r["scanner"].__setitem__("exit_code", 0.0)),
        ),
        (
            "scanner-exit-1-no-findings",
            _mutate(lambda r: r["scanner"].__setitem__("exit_code", 1)),
        ),
        (
            "gate-exit-false",
            _mutate(lambda r: r["gate"].__setitem__("exit_code", False)),
        ),
        ("gate-exit-float", _mutate(lambda r: r["gate"].__setitem__("exit_code", 0.0))),
        ("gate-passed-int", _mutate(lambda r: r["gate"].__setitem__("passed", 1))),
        (
            "gate-blocking-int",
            _mutate(lambda r: r["gate"].__setitem__("blocking", 1)),
        ),
        (
            "deps-scanned-bool",
            _mutate(lambda r: r.__setitem__("dependencies_scanned", True)),
        ),
        (
            "deps-scanned-float",
            _mutate(lambda r: r.__setitem__("dependencies_scanned", 1.0)),
        ),
    ]

    for label, bad_rep in counterexamples:
        with pytest.raises(security.SecurityError):
            security.write_scan_bundle(
                tmp_path / f"w-obs-{label}", bad_rep, observation=obs_ok
            )
        with pytest.raises(security.SecurityError):
            security.write_scan_bundle(
                tmp_path / f"w-raw-{label}", bad_rep, obs_ok.sanitized_projection
            )
        _write_tampered_bundle_with_valid_manifest(
            sec_dir,
            bad_rep,
            obs_ok.sanitized_projection,
            package_identities_sha256=obs_ok.package_identities_sha256,
        )
        with pytest.raises(security.SecurityError):
            security.read_scan_bundle(
                sec_dir,
                expected_lock_sha256=rep_ok["lock_sha256"],
                require_manifest=True,
            )
        with pytest.raises(ValueError):
            release_evidence.require_evidence(ev_dir, root=project)

    # Normal failed scan (exit_code=1, findings > 0) works in enforce & report,
    # while bool/float scanner exit_code (True / 1.0) is rejected.
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        for mode in ("enforce", "report"):
            rep_fail, obs_fail = security.scan_and_observe(
                project,
                mode=mode,
                runner=FakeRunner(native("GHSA-1234-5678-9012"), code=1),
                now=NOW,
            )
            assert obs_fail is not None
            out_fail = tmp_path / f"fail-{mode}"
            security.write_scan_bundle(out_fail, rep_fail, observation=obs_fail)
            v_fail = security.read_scan_bundle(
                out_fail,
                expected_lock_sha256=rep_fail["lock_sha256"],
                require_manifest=True,
            )
            assert v_fail.report["status"] == "failed"
            assert v_fail.report["scanner"]["exit_code"] == 1
            assert v_fail.report["gate"] == security.derive_gate_decision(
                "failed", mode
            )

            for bad_exit in (True, 1.0):
                bad_fail = json.loads(json.dumps(rep_fail))
                bad_fail["scanner"]["exit_code"] = bad_exit
                with pytest.raises(security.SecurityError):
                    security.write_scan_bundle(
                        tmp_path / f"fail-bad-{mode}-{type(bad_exit).__name__}",
                        bad_fail,
                        observation=obs_fail,
                    )

    # Mode "off" (unexecuted integrity & scanner) remains valid.
    rep_off, obs_off = security.scan_and_observe(project, mode="off", now=NOW)
    assert obs_off is None
    out_off = tmp_path / "off-bundle"
    security.write_scan_bundle(out_off, rep_off, None)
    v_off = security.read_scan_bundle(out_off, require_manifest=True)
    assert v_off.report["status"] == "not_applicable"
    assert v_off.report["integrity"]["exit_code"] is None
    assert v_off.report["scanner"]["exit_code"] is None


@pytest.mark.parametrize("scan_exit", [0, 1])
@pytest.mark.parametrize("mode", ["report", "enforce"])
def test_s2_late_failure_bundle_roundtrip_and_raw_conflict_rejection(
    project, tmp_path, scan_exit, mode
):
    captured_raw: list[bytes] = []
    captured_inputs: list[dict[str, str]] = []
    payload = native("GHSA-1234-5678-9012") if scan_exit == 1 else native()

    class MutateAfterScanRunner(FakeRunner):
        def __call__(self, args, cwd, timeout):
            res = super().__call__(args, cwd, timeout)
            if "scan" in args:
                out_file = Path(
                    next(
                        x.split("=", 1)[1]
                        for x in args
                        if x.startswith("--output-file=")
                    )
                )
                captured_raw.append(out_file.read_bytes())
                lock_arg = next(
                    x.split("=", 1)[1] for x in args if x.startswith("--lockfile=")
                )
                captured_inputs.append({lock_arg: "pypi"})
                # Mutate pyproject.toml after valid scanner output is produced.
                (project / "pyproject.toml").write_text(
                    '[project]\nname = "mutated"\nversion = "0.1.0"\n',
                    encoding="utf-8",
                )
            return res

    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep, obs = security.scan_and_observe(
            project,
            mode=mode,
            runner=MutateAfterScanRunner(payload, code=scan_exit),
            now=NOW,
        )
    assert obs is None
    assert rep["status"] == "error"
    assert rep["diagnostics"] == ["project_changed_during_scan"]
    assert rep["scanner"]["status"] == "error"
    assert rep["scanner"]["exit_code"] == scan_exit
    assert rep["scanner"]["native_output_status"] == "post_check_failed"
    assert (
        rep["scanner"]["raw_output_sha256"]
        == hashlib.sha256(captured_raw[0]).hexdigest()
    )
    for removed_key in (
        "groups",
        "sanitized_projection_sha256",
        "package_identities_sha256",
        "sanitized_projection_rule_version",
    ):
        assert removed_key not in rep["scanner"]
    assert rep["gate"] == security.derive_gate_decision("error", mode)

    out_dir = tmp_path / f"late-{scan_exit}-{mode}"
    receipt = security.write_scan_bundle(out_dir, rep, None, invocation_id="inv-late-1")
    assert receipt.delivery_status == "complete"
    assert receipt.scanner_projection_kind == "unavailable"
    assert receipt.raw_scanner_sha256 == rep["scanner"]["raw_output_sha256"]

    # Strict read-back succeeds without modifying any member and preserves attribution.
    verified = security.read_scan_bundle(
        out_dir, expected_lock_sha256=rep["lock_sha256"], require_manifest=True
    )
    assert verified.report["status"] == "error"
    assert verified.report["diagnostics"] == ["project_changed_during_scan"]
    assert verified.report["scanner"]["exit_code"] == scan_exit
    assert verified.report["scanner"]["native_output_status"] == "post_check_failed"
    assert verified.report["gate"] == rep["gate"]
    assert verified.scanner_projection_kind == "unavailable"
    assert verified.limitations == ("scanner_output_unavailable", "post_check_failed")

    # Raw native verification against authentic captured bytes also succeeds.
    verified_raw = security.read_scan_bundle(
        out_dir,
        expected_lock_sha256=rep["lock_sha256"],
        raw_native_bytes=captured_raw[0],
        source_inputs=captured_inputs[0],
        expected_pypi={("idna", "3.11")},
        require_manifest=True,
    )
    assert verified_raw.raw_native_verified is True
    assert verified_raw.limitations == ("post_check_failed",)

    # Tampering manifest raw_scanner_sha256 on the late-failure bundle is STILL rejected.
    manifest_file = out_dir / "bundle-manifest.json"
    orig_man = manifest_file.read_bytes()
    for bad_raw in ("0" * 64, None):
        tampered_man = json.loads(orig_man.decode("utf-8"))
        tampered_man["raw_scanner_sha256"] = bad_raw
        manifest_file.write_text(
            json.dumps(tampered_man, indent=2) + "\n", encoding="utf-8"
        )
        with pytest.raises(security.SecurityError) as raw_err:
            security.read_scan_bundle(
                out_dir, expected_lock_sha256=rep["lock_sha256"], require_manifest=True
            )
        assert raw_err.value.category == "bundle_raw_digest_mismatch"
    manifest_file.write_bytes(orig_man)

    # Genuine scanner service error (exit 129, no native output) still roundtrips cleanly
    # and rejects any non-None manifest raw_scanner_sha256.
    (project / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep_svc, obs_svc = security.scan_and_observe(
            project,
            mode=mode,
            runner=FakeRunner(None, code=129),
            now=NOW,
        )
    assert obs_svc is None
    assert rep_svc["status"] == "error"
    assert rep_svc["scanner"].get("native_output_status") is None
    assert rep_svc["scanner"].get("raw_output_sha256") is None
    svc_dir = tmp_path / f"svc-err-{scan_exit}-{mode}"
    security.write_scan_bundle(svc_dir, rep_svc, None, invocation_id="inv-svc-1")
    v_svc = security.read_scan_bundle(
        svc_dir, expected_lock_sha256=rep_svc["lock_sha256"], require_manifest=True
    )
    assert v_svc.report["status"] == "error"
    assert v_svc.limitations == ("scanner_output_unavailable",)
    svc_man_file = svc_dir / "bundle-manifest.json"
    svc_man = json.loads(svc_man_file.read_text(encoding="utf-8"))
    svc_man["raw_scanner_sha256"] = "a" * 64
    svc_man_file.write_text(json.dumps(svc_man, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(security.SecurityError) as svc_raw_err:
        security.read_scan_bundle(
            svc_dir, expected_lock_sha256=rep_svc["lock_sha256"], require_manifest=True
        )
    assert svc_raw_err.value.category == "bundle_raw_digest_mismatch"


def test_s2_current_format_rejects_missing_both_root_locks_without_expected_lock(
    project, tmp_path
):
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep_pass, obs_pass = security.scan_and_observe(
            project, mode="enforce", runner=FakeRunner(native(), code=0), now=NOW
        )
        rep_fail, obs_fail = security.scan_and_observe(
            project,
            mode="enforce",
            runner=FakeRunner(native("GHSA-1234-5678-9012"), code=1),
            now=NOW,
        )
    assert obs_pass is not None and obs_fail is not None

    for tag, rep_base, obs_base in (
        ("passed", rep_pass, obs_pass),
        ("failed", rep_fail, obs_fail),
    ):
        # Baseline intact bundle writes & reads back cleanly WITHOUT external expected_lock_sha256.
        ok_dir = tmp_path / f"ok-{tag}"
        receipt = security.write_scan_bundle(ok_dir, rep_base, observation=obs_base)
        assert receipt.delivery_status == "complete"
        verified = security.read_scan_bundle(ok_dir, require_manifest=True)
        assert verified.report["status"] == tag

        def _mut(fn, _base=rep_base):
            doc = json.loads(json.dumps(_base))
            fn(doc)
            return doc

        missing_cases = [
            ("only-top-deleted", _mut(lambda r: r.pop("lock_sha256"))),
            (
                "only-inner-deleted",
                _mut(lambda r: r["input_digests"].pop("lock_sha256")),
            ),
            (
                "both-deleted",
                _mut(
                    lambda r: (
                        r.pop("lock_sha256"),
                        r["input_digests"].pop("lock_sha256"),
                    )
                ),
            ),
            (
                "both-none",
                _mut(
                    lambda r: (
                        r.__setitem__("lock_sha256", None),
                        r["input_digests"].__setitem__("lock_sha256", None),
                    )
                ),
            ),
            (
                "top-and-input-digests-deleted",
                _mut(lambda r: (r.pop("lock_sha256"), r.pop("input_digests"))),
            ),
        ]

        for label, bad_rep in missing_cases:
            with pytest.raises(security.SecurityError) as w_obs_err:
                security.write_scan_bundle(
                    tmp_path / f"w-obs-{tag}-{label}", bad_rep, observation=obs_base
                )
            assert w_obs_err.value.category == "bundle_lock_digest_mismatch"

            with pytest.raises(security.SecurityError) as w_raw_err:
                security.write_scan_bundle(
                    tmp_path / f"w-raw-{tag}-{label}",
                    bad_rep,
                    obs_base.sanitized_projection,
                )
            assert w_raw_err.value.category == "bundle_lock_digest_mismatch"

            tamper_dir = tmp_path / f"tamper-{tag}-{label}"
            _write_tampered_bundle_with_valid_manifest(
                tamper_dir,
                bad_rep,
                obs_base.sanitized_projection,
                package_identities_sha256=obs_base.package_identities_sha256,
            )
            with pytest.raises(security.SecurityError) as r_strict_err:
                security.read_scan_bundle(tamper_dir, require_manifest=True)
            assert r_strict_err.value.category == "bundle_lock_digest_mismatch"
            with pytest.raises(security.SecurityError) as r_default_err:
                security.read_scan_bundle(tamper_dir)
            assert r_default_err.value.category == "bundle_lock_digest_mismatch"

    # Pre-lockfile errors (e.g. missing uv.lock) and mode="off" remain valid without root lock.
    no_lock_proj = tmp_path / "missing-lock-proj"
    no_lock_proj.mkdir()
    (no_lock_proj / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    rep_err, obs_err = security.scan_and_observe(no_lock_proj, mode="enforce", now=NOW)
    assert obs_err is None
    assert rep_err["status"] == "error"
    assert rep_err.get("lock_sha256") is None
    assert rep_err.get("input_digests") is None
    err_dir = tmp_path / "pre-lock-err-bundle"
    security.write_scan_bundle(err_dir, rep_err, None)
    v_err = security.read_scan_bundle(err_dir, require_manifest=True)
    assert v_err.report["status"] == "error"

    rep_off, obs_off = security.scan_and_observe(project, mode="off", now=NOW)
    assert obs_off is None
    off_dir = tmp_path / "off-no-lock-bundle"
    security.write_scan_bundle(off_dir, rep_off, None)
    v_off = security.read_scan_bundle(off_dir, require_manifest=True)
    assert v_off.report["status"] == "not_applicable"


def test_s2_legacy_v1_defaults_to_four_file_bundle_and_rejects_conflicting_manifest_options(
    project, tmp_path
):
    with patch.object(security, "install_scanner", return_value=("test-scanner", True)):
        rep, obs = security.scan_and_observe(
            project, mode="enforce", runner=FakeRunner(native(), code=0), now=NOW
        )
    assert obs is not None

    # Historical main@38302bf-style report without input_digests or S2 scanner digest fields.
    hist_report = json.loads(json.dumps(rep))
    hist_report.pop("input_digests", None)
    for field_name in (
        "groups",
        "raw_output_sha256",
        "package_identities_sha256",
        "sanitized_projection_sha256",
        "sanitized_projection_rule_version",
    ):
        hist_report["scanner"].pop(field_name, None)

    # 1. bundle_format="legacy_v1" alone defaults to 4 files (no manifest) and roundtrips cleanly.
    legacy_dir = tmp_path / "legacy-default-4file"
    receipt = security.write_scan_bundle(
        legacy_dir,
        hist_report,
        obs.sanitized_projection,
        bundle_format="legacy_v1",
    )
    assert receipt.delivery_status == "complete"
    assert receipt.manifest_path is None
    assert not (legacy_dir / "bundle-manifest.json").exists()
    v_legacy = security.read_scan_bundle(legacy_dir, bundle_format="legacy_v1")
    assert v_legacy.report["status"] == "passed"
    with pytest.raises(security.SecurityError):
        security.read_scan_bundle(legacy_dir)

    # 2. Explicit contradictory option bundle_format="legacy_v1" + write_manifest=True
    #    is rejected BEFORE touching disk.
    bad_dir = tmp_path / "legacy-with-manifest"
    with pytest.raises(security.SecurityError) as w_conflict:
        security.write_scan_bundle(
            bad_dir,
            hist_report,
            obs.sanitized_projection,
            write_manifest=True,
            bundle_format="legacy_v1",
        )
    assert w_conflict.value.category == "bundle_format_invalid"
    assert not bad_dir.exists()

    # 3. Symmetric reader contradiction bundle_format="legacy_v1" + require_manifest=True rejected.
    with pytest.raises(security.SecurityError) as r_conflict:
        security.read_scan_bundle(
            legacy_dir, require_manifest=True, bundle_format="legacy_v1"
        )
    assert r_conflict.value.category == "bundle_format_invalid"

    # 4. Backward-compatible write_bundle helper remains valid.
    compat_dir = tmp_path / "legacy-write-bundle"
    security.write_bundle(compat_dir, hist_report, obs.sanitized_projection)
    assert not (compat_dir / "bundle-manifest.json").exists()
    v_compat = security.read_scan_bundle(compat_dir, bundle_format="legacy_v1")
    assert v_compat.report["status"] == "passed"
